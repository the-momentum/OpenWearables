import time
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from celery import shared_task
from sqlalchemy import NullPool, create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.config import settings
from app.constants.celery_tasks import CeleryTask
from app.database import SessionLocal
from app.integrations.celery.tasks import rewrite_series_short_ids_task as rewrite
from app.integrations.redis_client import get_redis_client
from app.models import DataMigration
from app.repositories.data_migration_repository import DataMigrationRepository
from app.repositories.series_short_key_repository import SHORT_KEY_READY, SeriesShortKeyRepository
from app.utils.structured_logging import get_logger

logger = get_logger(__name__)

MIGRATION = SHORT_KEY_READY
# Written by the migration and deleted by its downgrade, so a newer worker still running doesn't build the index again.
ENABLED = f"{MIGRATION}:enabled"
# Lets a rolling deploy replace the workers that don't retry a write meeting the second unique index.
_DEPLOY_TIME = timedelta(hours=1)
_PAUSED_KEY = f"{MIGRATION}:paused"
# A build that failed, for example on a full disk, would fail again and load the database each time.
_PAUSE_SECONDS = 24 * 3600
_FILL_ROWS = 10_000
_REPORTED_SOURCES = 20


@shared_task(name=CeleryTask.INDEX_SERIES_SHORT_KEY)
def index_series_short_key() -> dict:
    """Once every sample has its short ids, build the unique index on them and record that it can be used. No time
    limit: the build takes as long as the table needs, and PostgreSQL finishes it even if this worker stops."""
    with SessionLocal() as db:
        if skipped := _why_not_now(db):
            return {"skipped": skipped}
    with autocommit_session() as db:
        # Held by the connection that builds, so it also covers a build that outlived its worker
        if not DataMigrationRepository().try_lock(db, MIGRATION):
            return {"skipped": "previous_run_in_progress"}
        # Again under the lock: another run or a downgrade may have finished meanwhile
        if skipped := _why_not_now(db):
            return {"skipped": skipped}
        return {"ready": prepare(db)}


def _why_not_now(db: Session) -> str | None:
    migrations = DataMigrationRepository()
    if migrations.is_completed(db, MIGRATION):
        return "done"
    if not migrations.is_completed(db, rewrite.MIGRATION):
        return "rewrite_in_progress"
    enabled = db.get(DataMigration, ENABLED)
    if enabled is None or enabled.created_at > datetime.now(timezone.utc) - _DEPLOY_TIME:
        return "not_enabled_yet"
    return "paused_after_failure" if get_redis_client().exists(_PAUSED_KEY) else None


def prepare(db: Session) -> bool:
    repo = SeriesShortKeyRepository()
    # Checked before the build: with a wrong short id in it, the index would refuse another source's samples. An
    # earlier run may have built it and stopped before it was ready.
    if misassigned := repo.misassigned_sources(db, _REPORTED_SOURCES):
        logger.error(
            "Series short key: samples carry short ids of another source",
            alert=True,
            data_source_ids=[str(source) for source in misassigned],
        )
        repo.drop_index(db)
        _pause()
        return False

    began = time.monotonic()
    try:
        built = repo.build_index(db)
    except DBAPIError as exc:
        # With the connection gone the next run cleans up and builds again
        if not exc.connection_invalidated:
            repo.drop_index(db)
            _pause()
        raise
    if built:
        logger.info(
            "Series short key: index built",
            minutes=round((time.monotonic() - began) / 60, 1),
            index_bytes=repo.index_bytes(db),
        )
    repo.analyze(db)

    filled = 0
    while rows := repo.fill_empty(db, _FILL_ROWS):
        filled += rows
    if filled:
        logger.warning("Series short key: filled samples the rewrite had missed", rows=filled)
    if repo.has_empty(db):
        return False

    DataMigrationRepository().mark_completed(db, MIGRATION)
    logger.info("Series short key: ready", minutes=round((time.monotonic() - began) / 60, 1))
    return True


def _pause() -> None:
    get_redis_client().set(_PAUSED_KEY, "1", ex=_PAUSE_SECONDS)


@contextmanager
def autocommit_session() -> Generator[Session]:
    """A session on a connection of its own: concurrent DDL can't run in a transaction, and a silent connection needs
    keepalives to survive hours behind a NAT."""
    engine = create_engine(
        settings.db_uri,
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
        connect_args={"keepalives_idle": 60, "keepalives_interval": 10, "keepalives_count": 3},
    )
    with engine.connect() as connection, Session(bind=connection, autoflush=False) as db:
        db.execute(text("SET statement_timeout = 0"))
        db.execute(text("SET lock_timeout = 0"))
        yield db
