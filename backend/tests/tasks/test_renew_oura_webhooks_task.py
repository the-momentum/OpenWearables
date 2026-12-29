"""Tests for the monthly Oura webhook renewal task."""

import asyncio
from unittest.mock import MagicMock, patch

import httpx
import pytest
from celery.exceptions import Retry
from pytest_mock import MockerFixture

from app.integrations.celery.tasks.renew_oura_webhooks_task import renew_oura_webhooks
from app.services.providers.oura import webhook_service as webhook_service_module
from app.services.providers.oura.webhook_service import OuraWebhookService

TASK_MODULE = "app.integrations.celery.tasks.renew_oura_webhooks_task"
LIST_URL = "https://api.ouraring.com/v2/webhook/subscription"


def _status_error(status_code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", LIST_URL)
    return httpx.HTTPStatusError("boom", request=request, response=httpx.Response(status_code, request=request))


@pytest.fixture
def mock_service(mocker: MockerFixture) -> MagicMock:
    return mocker.patch(f"{TASK_MODULE}.oura_webhook_service", autospec=True)


@pytest.fixture
def mock_provider(mocker: MockerFixture) -> MagicMock:
    strategy = mocker.patch(f"{TASK_MODULE}.ProviderFactory").return_value.get_provider.return_value
    strategy.credentials_configured = True
    return strategy


class TestRenewOuraWebhooks:
    def test_skips_without_oura_credentials(self, mock_service: MagicMock, mock_provider: MagicMock) -> None:
        mock_provider.credentials_configured = False

        result = renew_oura_webhooks()

        assert result == {"renewed": 0, "errors": 0, "skipped": "not_configured"}
        mock_service.renew_subscriptions.assert_not_called()

    def test_skips_when_oura_rejects_the_credentials(self, mock_service: MagicMock, mock_provider: MagicMock) -> None:
        mock_service.renew_subscriptions.side_effect = _status_error(401)

        with patch.object(renew_oura_webhooks, "retry", autospec=True, side_effect=Retry()) as mock_retry:
            result = renew_oura_webhooks()

        assert result == {"renewed": 0, "errors": 0, "skipped": "credentials_rejected"}
        mock_retry.assert_not_called()

    def test_counts_renewed_and_failed_subscriptions(self, mock_service: MagicMock, mock_provider: MagicMock) -> None:
        mock_service.renew_subscriptions.return_value = [
            {"id": "sub_1", "status": "renewed"},
            {"id": "sub_2", "status": "error", "error": "timeout"},
        ]

        result = renew_oura_webhooks()

        assert result == {"renewed": 1, "errors": 1}

    def test_retries_on_transient_oura_failure(self, mock_service: MagicMock, mock_provider: MagicMock) -> None:
        mock_service.renew_subscriptions.side_effect = _status_error(503)

        with (
            patch.object(renew_oura_webhooks, "retry", autospec=True, side_effect=Retry()) as mock_retry,
            pytest.raises(Retry),
        ):
            renew_oura_webhooks()

        mock_retry.assert_called_once()

    def test_retries_only_the_subscriptions_that_failed_transiently(
        self, mock_service: MagicMock, mock_provider: MagicMock
    ) -> None:
        mock_service.renew_subscriptions.return_value = [
            {"id": "sub_1", "status": "renewed"},
            {"id": "sub_2", "status": "error", "error": "429", "retryable": True},
        ]

        with (
            patch.object(renew_oura_webhooks, "retry", autospec=True, side_effect=Retry()) as mock_retry,
            pytest.raises(Retry),
        ):
            renew_oura_webhooks()

        mock_retry.assert_called_once_with(kwargs={"subscription_ids": ["sub_2"], "renewed": 1, "errors": 0})

    def test_counts_a_transient_failure_on_the_final_attempt(
        self, mock_service: MagicMock, mock_provider: MagicMock
    ) -> None:
        mock_service.renew_subscriptions.return_value = [
            {"id": "sub_1", "status": "renewed"},
            {"id": "sub_2", "status": "error", "error": "429", "retryable": True},
        ]
        renew_oura_webhooks.push_request(retries=renew_oura_webhooks.max_retries)
        try:
            with (
                patch.object(renew_oura_webhooks, "retry", autospec=True, side_effect=Retry()) as mock_retry,
                pytest.raises(Retry),
            ):
                renew_oura_webhooks()
        finally:
            renew_oura_webhooks.pop_request()

        mock_retry.assert_called_once_with(kwargs={"subscription_ids": ["sub_2"], "renewed": 1, "errors": 1})

    def test_retry_carries_counts_from_earlier_attempts(
        self, mock_service: MagicMock, mock_provider: MagicMock
    ) -> None:
        mock_service.renew_subscriptions.return_value = [
            {"id": "sub_1", "status": "renewed"},
            {"id": "sub_2", "status": "error", "error": "429", "retryable": True},
            {"id": "sub_3", "status": "error", "error": "400", "retryable": False},
        ]

        with (
            patch.object(renew_oura_webhooks, "retry", autospec=True, side_effect=Retry()) as mock_retry,
            pytest.raises(Retry),
        ):
            renew_oura_webhooks()

        mock_retry.assert_called_once_with(kwargs={"subscription_ids": ["sub_2"], "renewed": 1, "errors": 1})

        mock_service.renew_subscriptions.return_value = [{"id": "sub_2", "status": "renewed"}]
        result = renew_oura_webhooks(subscription_ids=["sub_2"], renewed=1, errors=1)

        assert result == {"renewed": 2, "errors": 1}

    def test_does_not_retry_a_subscription_oura_rejected(
        self, mock_service: MagicMock, mock_provider: MagicMock
    ) -> None:
        mock_service.renew_subscriptions.return_value = [
            {"id": "sub_1", "status": "renewed"},
            {"id": "sub_2", "status": "error", "error": "400", "retryable": False},
        ]

        with patch.object(renew_oura_webhooks, "retry", autospec=True) as mock_retry:
            result = renew_oura_webhooks()

        assert result == {"renewed": 1, "errors": 1}
        mock_retry.assert_not_called()


class _FakeResponse:
    def __init__(self, payload: object, parse_error: bool = False) -> None:
        self._payload = payload
        self._parse_error = parse_error

    def raise_for_status(self) -> None:
        return None

    def json(self) -> object:
        if self._parse_error:
            raise ValueError("response body is not JSON")
        return self._payload


class _FakeClient:
    def __init__(
        self,
        subscriptions: list[dict],
        failures: dict[str, Exception] | None = None,
        unparseable: set[str] | None = None,
    ) -> None:
        self.subscriptions = subscriptions
        self.failures = failures or {}
        self.unparseable = unparseable or set()
        self.renewed: list[str] = []

    async def __aenter__(self) -> "_FakeClient":
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False

    async def get(self, url: str, **kwargs: object) -> _FakeResponse:
        return _FakeResponse(self.subscriptions)

    async def put(self, url: str, **kwargs: object) -> _FakeResponse:
        sub_id = url.rsplit("/", 1)[-1]
        if sub_id in self.failures:
            raise self.failures[sub_id]
        self.renewed.append(sub_id)
        if sub_id in self.unparseable:
            return _FakeResponse(None, parse_error=True)
        return _FakeResponse({"ok": True})


def _service_with_client(monkeypatch: pytest.MonkeyPatch, client: _FakeClient) -> OuraWebhookService:
    monkeypatch.setattr(webhook_service_module.httpx, "AsyncClient", lambda: client)
    service = OuraWebhookService()
    monkeypatch.setattr(service, "_get_client_headers", lambda: {})
    return service


class TestRenewSubscriptions:
    def test_marks_transient_failures_retryable_and_client_errors_not(self, monkeypatch: pytest.MonkeyPatch) -> None:
        request = httpx.Request("PUT", f"{LIST_URL}/renew/sub_429")
        failures: dict[str, Exception] = {
            "sub_429": httpx.HTTPStatusError("429", request=request, response=httpx.Response(429, request=request)),
            "sub_400": httpx.HTTPStatusError("400", request=request, response=httpx.Response(400, request=request)),
            "sub_timeout": httpx.ReadTimeout("timed out", request=request),
        }
        client = _FakeClient([{"id": sub_id} for sub_id in failures], failures)

        results = asyncio.run(_service_with_client(monkeypatch, client).renew_subscriptions())

        assert {r["id"]: r["retryable"] for r in results} == {
            "sub_429": True,
            "sub_400": False,
            "sub_timeout": True,
        }

    def test_keeps_a_renewal_when_the_response_body_cannot_be_parsed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeClient([{"id": "sub_1"}], unparseable={"sub_1"})

        results = asyncio.run(_service_with_client(monkeypatch, client).renew_subscriptions())

        assert results == [{"id": "sub_1", "status": "renewed", "response": None}]

    def test_reports_requested_subscriptions_missing_from_the_listing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeClient([{"id": "sub_1"}])

        results = asyncio.run(_service_with_client(monkeypatch, client).renew_subscriptions(["sub_2"]))

        assert results == [
            {"id": "sub_2", "status": "error", "error": "subscription missing from listing", "retryable": False}
        ]
        assert client.renewed == []

    def test_renews_only_the_requested_subscriptions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeClient([{"id": "sub_1"}, {"id": "sub_2"}])

        results = asyncio.run(_service_with_client(monkeypatch, client).renew_subscriptions(["sub_2"]))

        assert [r["id"] for r in results] == ["sub_2"]
        assert client.renewed == ["sub_2"]
