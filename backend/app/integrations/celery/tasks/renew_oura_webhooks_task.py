"""Celery task for renewing Oura webhook subscriptions.

Oura subscriptions expire after 90 days. This task runs monthly to renew
all active subscriptions well before they expire.
"""

import asyncio

import httpx
from celery import Task, shared_task

from app.constants.celery_tasks import CeleryTask
from app.services.providers.factory import ProviderFactory
from app.services.providers.oura.webhook_service import oura_webhook_service
from app.utils.structured_logging import get_logger

logger = get_logger(__name__)


@shared_task(
    name=CeleryTask.RENEW_OURA_WEBHOOKS,
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    max_retries=3,
    default_retry_delay=3600,  # retry after 1 hour on failure
)
def renew_oura_webhooks(
    self: Task, subscription_ids: list[str] | None = None, renewed: int = 0, errors: int = 0
) -> dict:
    """Renew all active Oura webhook subscriptions, or only `subscription_ids` on a retry.

    `renewed` and `errors` carry the counts of the earlier attempts into a retry.
    """
    if not ProviderFactory().get_provider("oura").credentials_configured:
        logger.warning(
            "Skipping Oura webhook renewal: Oura credentials are not configured",
            action="renew_oura_webhooks_skipped",
            reason="not_configured",
        )
        return {"renewed": renewed, "errors": errors, "skipped": "not_configured"}

    try:
        results = asyncio.run(oura_webhook_service.renew_subscriptions(subscription_ids))
    except Exception as exc:
        # Oura answers bad or rotated credentials with 401/403; retrying the same credentials cannot succeed.
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 403):
            logger.warning(
                "Skipping Oura webhook renewal: Oura rejected the configured credentials",
                action="renew_oura_webhooks_skipped",
                reason="credentials_rejected",
                status_code=exc.response.status_code,
            )
            return {"renewed": renewed, "errors": errors, "skipped": "credentials_rejected"}
        logger.error(
            "Oura webhook renewal task failed, scheduling retry",
            error=str(exc),
            attempt=self.request.retries,
            max_retries=self.max_retries,
        )
        raise self.retry(exc=exc)

    renewed += sum(1 for r in results if r.get("status") == "renewed")
    retryable = [r["id"] for r in results if r.get("status") == "error" and r.get("retryable")]
    # a transient failure stays out of errors only while another retry is available
    will_retry = bool(retryable) and self.request.retries < self.max_retries
    errors += sum(1 for r in results if r.get("status") == "error" and not (r.get("retryable") and will_retry))
    logger.info(
        "Oura webhook subscriptions renewed",
        action="renew_oura_webhooks_complete",
        renewed=renewed,
        errors=errors,
        retryable=len(retryable),
    )
    if retryable:
        # a per-subscription failure never raised, so the task-level retry never saw it
        if will_retry:
            logger.warning(
                "Retrying Oura webhook renewal for the failed subscriptions",
                action="renew_oura_webhooks_retry",
                subscription_ids=retryable,
                attempt=self.request.retries,
                max_retries=self.max_retries,
            )
        raise self.retry(kwargs={"subscription_ids": retryable, "renewed": renewed, "errors": errors})
    return {"renewed": renewed, "errors": errors}
