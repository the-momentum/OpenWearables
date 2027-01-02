import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from celery import shared_task
from psycopg.errors import CheckViolation, LockNotAvailable
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.constants.celery_tasks import CeleryTask
from app.database import SessionLocal
from app.integrations.celery.tasks import index_series_short_key_task as index
from app.integrations.redis_client import get_redis_client
from app.models import DataMigration
from app.repositories.data_migration_repository import DataMigrationRepository
from app.repositories.series_long_key_repository import PageRange, SeriesLongKeyRepository
from app.utils.structured_logging import get_logger

logger = get_logger(__name__)

MIGRATION = "series_long_key"
# Written by the migration and deleted by its downgrade, so a newer worker still running doesn't drop them again.
ENABLED = f"{MIGRATION}:drop_enabled"
# Lets a rolling deploy replace the containers that still write the old columns.
_DEPLOY_TIME = timedelta(hours=1)
_CHECKED_KEY = f"{MIGRATION}:checked_pages"
_PAUSED_KEY = f"{MIGRATION}:paused"
_PAUSE_SECONDS = 24 * 3600
PAGES = 20_000
# After each range the check rests half as long as the range took, leaving the disk a third of its time.
REST_PER_RANGE = 0.5
_REPORTED_SOURCES = 20
# How long a run keeps trying to find the tables free before beat starts the next one, and the rest after a try, which
# holds up syncs for up to half a second.
LOCK_SECONDS = 300.0
_LOCK_REST_SECONDS = 2.0


@shared_task(name=CeleryTask.DROP_SERIES_LONG_KEY)
def drop_series_long_key() -> dict:
    """Once samples are found by the short key, check every one against the old columns and drop those. No time limit:
    the check reads the whole table."""
    with SessionLocal() as db:
        if skipped := _why_not_now(db):
            return {"skipped": skipped}
    with index.autocommit_session() as db:
        if not DataMigrationRepository().try_lock(db, MIGRATION):
            return {"skipped": "previous_run_in_progress"}
        # Again under the lock: another run or a downgrade may have finished meanwhile
        if skipped := _why_not_now(db):
            return {"skipped": skipped}
        with SessionLocal() as ddl:
            return {"dropped": drop(db, ddl)}


def _why_not_now(db: Session) -> str | None:
    migrations = DataMigrationRepository()
    if not SeriesLongKeyRepository().columns_exist(db):
        return "done"
    if not migrations.is_completed(db, index.MIGRATION):
        return "index_in_progress"
    enabled = db.get(DataMigration, ENABLED)
    if enabled is None or enabled.created_at > datetime.now(timezone.utc) - _DEPLOY_TIME:
        return "not_enabled_yet"
    return "paused_after_failure" if get_redis_client().exists(_PAUSED_KEY) else None


def drop(db: Session, ddl: Session) -> bool:
    """``db`` is in autocommit and reads; ``ddl`` changes the table in short transactions."""
    repo = SeriesLongKeyRepository()
    began = time.monotonic()
    if repo.short_ids_required(db) is None and not _in_quiet_moment(ddl, repo.require_short_ids):
        return False
    if misassigned := _misassigned_sources(db, repo):
        logger.error(
            "Series long key: samples carry short ids of another source; the old columns stay",
            alert=True,
            data_source_ids=[str(source) for source in misassigned],
        )
        _pause()
        return False
    try:
        repo.validate_short_ids(db)
    except DBAPIError as exc:
        if isinstance(exc.orig, CheckViolation):
            logger.error("Series long key: samples have no short ids; the old columns stay", alert=True)
            _pause()
            return False
        raise
    if not _in_quiet_moment(ddl, repo.drop_columns):
        return False
    get_redis_client().delete(_CHECKED_KEY)
    logger.info("Series long key: dropped", minutes=round((time.monotonic() - began) / 60, 1))
    return True


def _misassigned_sources(db: Session, repo: SeriesLongKeyRepository) -> list:
    """Check the table range by range, from where a stopped run left off. Later writes fill the short ids from the same
    rows the check compares them with, so what is behind it stays right."""
    redis = get_redis_client()
    first = int(redis.get(_CHECKED_KEY) or 0)
    while first < repo.pages(db):
        began = time.monotonic()
        checked = PageRange(first, first + PAGES)
        if misassigned := repo.misassigned_sources(db, checked, _REPORTED_SOURCES):
            redis.delete(_CHECKED_KEY)
            return misassigned
        first = checked.end
        redis.set(_CHECKED_KEY, first)
        time.sleep((time.monotonic() - began) * REST_PER_RANGE)
    return []


def _in_quiet_moment(db: Session, change: Callable[[Session], None]) -> bool:
    """Run the change once no transaction uses its tables; False when that moment didn't come, or a downgrade took the
    permission back."""
    deadline = time.monotonic() + LOCK_SECONDS
    while time.monotonic() < deadline:
        try:
            # Locked, so a downgrade deleting it either comes first or waits for the change
            if db.get(DataMigration, ENABLED, with_for_update={"read": True}, populate_existing=True) is None:
                db.rollback()
                return False
            change(db)
            db.commit()
            return True
        except DBAPIError as exc:
            db.rollback()
            if not isinstance(exc.orig, LockNotAvailable):
                raise
        time.sleep(_LOCK_REST_SECONDS)
    logger.warning("Series long key: the tables were busy the whole time, trying again later")
    return False


def _pause() -> None:
    get_redis_client().set(_PAUSED_KEY, "1", ex=_PAUSE_SECONDS)
