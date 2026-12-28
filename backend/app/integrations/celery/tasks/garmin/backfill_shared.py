"""Shared Garmin backfill primary lock release and secondary notification."""

from uuid import UUID

from app.integrations.redis_client import get_redis_client
from app.schemas.sync_status import SyncScope, SyncSource, SyncStatus
from app.services.providers.garmin.backfill_state import _get_key, get_trace_id
from app.services.sync_coordination import (
    clear_secondaries,
    get_secondary_user_ids,
    release_primary_for_user,
)
from app.services.sync_status_service import emit_sync_completed, emit_sync_failed
from app.utils.structured_logging import get_logger

logger = get_logger(__name__)


def _release_shared_backfill_primary(
    user_id: str,
    *,
    overall_status: SyncStatus = SyncStatus.SUCCESS,
    error: str | None = None,
) -> None:
    """Release the shared primary lock, notify secondaries, and clear state when backfill ends."""
    raw = get_redis_client().get(_get_key(user_id, "shared_provider_user_id"))
    if not raw:
        return
    provider_user_id = raw if isinstance(raw, str) else raw.decode()

    # Emit the closing event to every secondary before clearing them.
    # Wrapped in try/except so a notification failure never blocks lock release.
    try:
        secondary_ids = get_secondary_user_ids("garmin", provider_user_id, scope="backfill")
        for secondary_id in secondary_ids:
            secondary_trace_id = get_trace_id(str(secondary_id))
            sec_run_id = (
                f"garmin_backfill_{secondary_id}_{secondary_trace_id}"
                if secondary_trace_id
                else f"garmin_backfill_{secondary_id}"
            )
            if error is None:
                emit_sync_completed(
                    secondary_id,
                    "garmin",
                    SyncSource.LINKED_ACCOUNT,
                    run_id=sec_run_id,
                    scope=SyncScope.HISTORICAL,
                    status=overall_status,
                    message="Garmin backfill complete (data synced via linked profile)",
                    primary_user_id=UUID(user_id),
                )
            else:
                emit_sync_failed(
                    secondary_id,
                    "garmin",
                    SyncSource.LINKED_ACCOUNT,
                    run_id=sec_run_id,
                    scope=SyncScope.HISTORICAL,
                    error=error,
                    message="Garmin backfill failed (via linked profile)",
                    primary_user_id=UUID(user_id),
                )
    except Exception as exc:
        logger.error(
            "Failed to notify backfill secondaries; proceeding with lock release",
            provider="garmin",
            user_id=user_id,
            error=str(exc),
        )

    release_primary_for_user("garmin", provider_user_id, UUID(user_id), scope="backfill")
    clear_secondaries("garmin", provider_user_id, scope="backfill")
    get_redis_client().delete(_get_key(user_id, "shared_provider_user_id"))
