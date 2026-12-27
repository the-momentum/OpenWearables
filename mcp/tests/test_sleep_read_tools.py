"""Complete sleep summaries and lossless, bounded reads of detailed records."""

from collections.abc import Awaitable, Callable

import pytest
from pytest_httpx import HTTPXMock

from app.tools import sleep
from app.tools.coverage import get_data_coverage
from app.tools.sleep import get_sleep_events, get_sleep_summary

USER_ID = "00000000-0000-0000-0000-000000000000"
USER_URL = f"https://api.test.com/api/v1/users/{USER_ID}"
DATES = "start_date=2026-01-01&end_date=2026-12-31"


def add_user(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(method="GET", url=USER_URL, json={"id": USER_ID})


async def test_summary_reads_past_the_first_hundred_nights(httpx_mock: HTTPXMock) -> None:
    add_user(httpx_mock)
    first = [{"date": f"night-{i}", "duration_minutes": 400} for i in range(100)]
    last = {"date": "last-night", "duration_minutes": 501, "stages": {"rem_minutes": 90}}
    httpx_mock.add_response(
        method="GET",
        url=f"{USER_URL}/summaries/sleep?{DATES}&limit=100",
        json={"data": first, "pagination": {"next_cursor": "page2", "has_more": True}},
    )
    httpx_mock.add_response(
        method="GET",
        url=f"{USER_URL}/summaries/sleep?{DATES}&limit=100&cursor=page2",
        json={"data": [last], "pagination": {"next_cursor": None, "has_more": False}},
    )

    result = await get_sleep_summary(USER_ID, "2026-01-01", "2026-12-31")

    assert len(result["records"]) == 101
    assert result["records"][-1]["stages"] == last["stages"]
    assert result["summary"]["total_nights"] == 101
    assert result["summary"]["max_duration_minutes"] == 501
    assert result["summary"]["avg_duration_minutes"] == 401
    assert result["truncated"] is False
    assert result["next_cursor"] is None


async def test_summary_ceiling_returns_a_resumable_cursor(
    httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sleep, "_MAX_PAGES", 1)
    add_user(httpx_mock)
    httpx_mock.add_response(
        method="GET",
        url=f"{USER_URL}/summaries/sleep?{DATES}&limit=100",
        json={"data": [{"date": "first", "duration_minutes": 400}], "pagination": {"next_cursor": "resume"}},
    )
    first = await get_sleep_summary(USER_ID, "2026-01-01", "2026-12-31")
    assert first["truncated"] is True
    assert first["next_cursor"] == "resume"
    assert first["summary"]["total_nights"] == 1

    add_user(httpx_mock)
    httpx_mock.add_response(
        method="GET",
        url=f"{USER_URL}/summaries/sleep?{DATES}&limit=100&cursor=resume",
        json={"data": [{"date": "last", "duration_minutes": 500}], "pagination": {"next_cursor": None}},
    )
    last = await get_sleep_summary(USER_ID, "2026-01-01", "2026-12-31", cursor=first["next_cursor"])
    assert last["truncated"] is False
    assert last["records"][0]["date"] == "last"


async def test_summary_rejects_repeated_cursors(httpx_mock: HTTPXMock) -> None:
    add_user(httpx_mock)
    for suffix in ("", "&cursor=repeated"):
        httpx_mock.add_response(
            method="GET",
            url=f"{USER_URL}/summaries/sleep?{DATES}&limit=100{suffix}",
            json={"data": [], "pagination": {"next_cursor": "repeated"}},
        )
    result = await get_sleep_summary(USER_ID, "2026-01-01", "2026-12-31")
    assert "repeated cursor" in result["error"]
    assert "records" not in result


async def test_summary_does_not_claim_complete_when_next_cursor_is_missing(httpx_mock: HTTPXMock) -> None:
    add_user(httpx_mock)
    httpx_mock.add_response(
        method="GET",
        url=f"{USER_URL}/summaries/sleep?{DATES}&limit=100",
        json={"data": [], "pagination": {"has_more": True}},
    )
    result = await get_sleep_summary(USER_ID, "2026-01-01", "2026-12-31")
    assert "no next_cursor" in result["error"]


async def test_summary_empty_result_is_complete(httpx_mock: HTTPXMock) -> None:
    add_user(httpx_mock)
    httpx_mock.add_response(method="GET", json={"data": [], "pagination": {"next_cursor": None}})
    result = await get_sleep_summary(USER_ID, "2026-01-01", "2026-12-31")
    assert result["records"] == []
    assert result["summary"]["avg_duration_minutes"] is None
    assert result["truncated"] is False


async def test_later_page_failure_is_not_reported_as_complete_history(httpx_mock: HTTPXMock) -> None:
    add_user(httpx_mock)
    httpx_mock.add_response(
        method="GET",
        url=f"{USER_URL}/summaries/sleep?{DATES}&limit=100",
        json={"data": [{"date": "first"}], "pagination": {"next_cursor": "page2"}},
    )
    httpx_mock.add_response(
        method="GET", url=f"{USER_URL}/summaries/sleep?{DATES}&limit=100&cursor=page2", status_code=401
    )
    result = await get_sleep_summary(USER_ID, "2026-01-01", "2026-12-31")
    assert "Invalid API key" in result["error"]
    assert "records" not in result


async def test_sleep_events_preserve_raw_stages_sources_and_pagination(httpx_mock: HTTPXMock) -> None:
    response = {
        "data": [
            {
                "id": "session-1",
                "source": {"provider": "health_connect", "source": "fixture", "device_id": "fixture-device"},
                "sleep_duration_seconds": 24000,
                "stages": {"rem_minutes": 75},
                "sleep_stage_intervals": [{"stage": "rem", "start_time": "2026-01-02T01:00:00Z"}],
                "future_field": {"unknown": None},
            }
        ],
        "pagination": {"next_cursor": "next", "has_more": True},
        "metadata": {"sample_count": 1},
    }
    httpx_mock.add_response(
        method="GET", url=f"{USER_URL}/events/sleep?{DATES}&limit=10&include=stages&cursor=previous", json=response
    )
    result = await get_sleep_events(USER_ID, "2026-01-01", "2026-12-31", cursor="previous")
    assert result == response


async def test_sleep_event_timeline_can_be_omitted(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        method="GET", url=f"{USER_URL}/events/sleep?{DATES}&limit=5", json={"data": [], "pagination": {}}
    )
    result = await get_sleep_events(USER_ID, "2026-01-01", "2026-12-31", include_stages=False, limit=5)
    assert result["data"] == []


@pytest.mark.parametrize("limit", [0, 101])
async def test_sleep_events_refuse_unbounded_page_sizes(limit: int, httpx_mock: HTTPXMock) -> None:
    result = await get_sleep_events(USER_ID, "2026-01-01", "2026-12-31", limit=limit)
    assert "limit" in result["error"]
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize("dates", [False, True])
async def test_coverage_preserves_backend_inventory(dates: bool, httpx_mock: HTTPXMock) -> None:
    suffix = f"?{DATES}" if dates else ""
    response = {"fixture": {"metric": "heart_rate", "records": 42, "future_field": None}}
    httpx_mock.add_response(method="GET", url=f"{USER_URL}/summaries/data{suffix}", json=response)
    result = await get_data_coverage(USER_ID, "2026-01-01" if dates else None, "2026-12-31" if dates else None)
    assert result == response


@pytest.mark.parametrize("tool", [get_data_coverage, get_sleep_events])
async def test_new_read_tools_propagate_authentication_errors(
    tool: Callable[..., Awaitable[dict]], httpx_mock: HTTPXMock
) -> None:
    httpx_mock.add_response(method="GET", status_code=401)
    result = await tool(user_id=USER_ID, start_date="2026-01-01", end_date="2026-12-31")
    assert "Invalid API key" in result["error"]
