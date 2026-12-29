import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import NamedTuple
from uuid import UUID

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from psycopg.errors import QueryCanceled
from sqlalchemy import Connection, event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, SessionTransaction

from app.constants.celery_tasks import CeleryTask
from app.database import SessionLocal
from app.integrations import redis_lock
from app.integrations.redis_client import get_redis_client
from app.models import DataMigration
from app.repositories.data_migration_repository import DataMigrationRepository
from app.repositories.series_short_id_repository import BEFORE_FIRST, SampleKey, SeriesShortIdRepository
from app.utils.structured_logging import get_logger

logger = get_logger(__name__)

MIGRATION = "series_short_ids"
STARTED = f"{MIGRATION}:started"
_LOCK_KEY = f"{MIGRATION}:lock"
_STATE_KEY = f"{MIGRATION}:state"
# Extended after every batch, so it only runs out on a holder that stopped making progress.
_LOCK_TTL_SECONDS = 600
# Work per run; the task then queues the next one, so no single run holds a worker for long.
_BUDGET_SECONDS = 240
BATCH_ROWS = 10_000
MIN_BATCH_ROWS = 100
# A batch slower than this halves the next one; one at least twice as fast doubles it.
TARGET_BATCH_SECONDS = 5.0
# After each batch the run rests half as long as the batch took, leaving the database a third of its time.
REST_PER_BATCH = 0.5
# A batch that fails (most often a lock held by a sync) is tried again by the next run before its source is parked.
ATTEMPTS = 3
_FIRST = UUID(int=0)


class Place(NamedTuple):
    """A source and the last key done in it."""

    source: UUID
    key: SampleKey


@dataclass(frozen=True)
class RewriteState:
    """Where the rewrite is: the source it works on or finished last, the last key done in it (None once the source is
    done), the sources that kept failing, how large the next batch is and how often it failed."""

    source: UUID = _FIRST
    key: SampleKey | None = None
    rows: int = 0
    parked: tuple[Place, ...] = ()
    batch_rows: int = field(default_factory=lambda: BATCH_ROWS)
    attempts: int = 0

    def dumps(self) -> str:
        return json.dumps(
            {
                "source": str(self.source),
                "key": _dump_key(self.key) if self.key else None,
                "rows": self.rows,
                "parked": [[str(place.source), _dump_key(place.key)] for place in self.parked],
                # Read by a worker still on the first version, which then starts over for the parked sources
                "failed": len(self.parked),
                "batch_rows": self.batch_rows,
                "attempts": self.attempts,
            }
        )

    @classmethod
    def loads(cls, raw: str | bytes | None) -> "RewriteState":
        if not raw:
            return cls()
        data = json.loads(raw)
        key = _load_key(data["key"]) if data["key"] else None
        if "parked" not in data:
            # Written by the first version, which counted the sources it skipped but not which they were
            return cls() if data["failed"] else cls(UUID(data["source"]), key, data["rows"])
        parked = tuple(Place(UUID(source), _load_key(at)) for source, at in data["parked"])
        return cls(UUID(data["source"]), key, data["rows"], parked, data["batch_rows"], data["attempts"])

    def retries(self, source: UUID) -> bool:
        return bool(self.parked) and self.parked[0].source == source

    def after_batch(self, source: UUID, key: SampleKey | None, rows: int, seconds: float) -> "RewriteState":
        batch_rows = self.batch_rows
        if seconds > TARGET_BATCH_SECONDS:
            batch_rows = max(MIN_BATCH_ROWS, batch_rows // 2)
        elif key and seconds < TARGET_BATCH_SECONDS / 2:
            batch_rows = min(BATCH_ROWS, batch_rows * 2)
        state = replace(self, rows=self.rows + rows, batch_rows=batch_rows, attempts=0)
        if self.retries(source):
            left = (Place(source, key),) if key else ()
            return replace(state, parked=left + self.parked[1:])
        return replace(state, source=source, key=key)

    def after_timeout(self) -> "RewriteState":
        return replace(self, batch_rows=max(MIN_BATCH_ROWS, self.batch_rows // 4))

    def park(self, place: Place) -> "RewriteState":
        if self.retries(place.source):
            return replace(self, parked=(*self.parked[1:], place), attempts=0)
        return replace(self, source=place.source, key=None, parked=(*self.parked, place), attempts=0)


@shared_task(name=CeleryTask.REWRITE_SERIES_SHORT_IDS, soft_time_limit=330, time_limit=360)
def rewrite_series_short_ids() -> dict:
    """Fill short ids for a few minutes, then queue the next run until every source is done. Beat queues it every
    15 minutes too, so a lost run picks up again; one run at a time."""
    token = redis_lock.acquire(_LOCK_KEY, _LOCK_TTL_SECONDS)
    if token is None:
        return {"skipped": "previous_run_in_progress"}
    try:
        with SessionLocal() as db:
            bound_statements(db)
            migrations = DataMigrationRepository()
            if migrations.is_completed(db, MIGRATION):
                return {"skipped": "done"}
            if not migrations.is_completed(db, STARTED):
                # A checkpoint left from before a downgrade would skip rows the new pass has to fill
                get_redis_client().delete(_STATE_KEY)
                migrations.mark_completed(db, STARTED)
                db.commit()
            state, finished = rewrite(
                db, _BUDGET_SECONDS, keep_alive=lambda: redis_lock.extend(_LOCK_KEY, token, _LOCK_TTL_SECONDS)
            )
            if finished and not state.parked:
                _finish(db, state)
    finally:
        redis_lock.release(_LOCK_KEY, token)
    if not finished:
        rewrite_series_short_ids.apply_async(countdown=5)
    return {"finished": finished, "rows": state.rows, "failed": len(state.parked)}


def rewrite(
    db: Session, budget_seconds: float, keep_alive: Callable[[], bool] = lambda: True
) -> tuple[RewriteState, bool]:
    """Fill samples batch by batch, one source after another and then the parked ones, until the budget is spent, the
    lock is lost or a batch fails. True when no run should follow right away: every source is done, or a parked one
    failed ATTEMPTS times again and waits for beat."""
    deadline = time.monotonic() + budget_seconds
    redis = get_redis_client()
    state = RewriteState.loads(redis.get(_STATE_KEY))
    repo = SeriesShortIdRepository()
    started_rows = state.rows

    while place := _next_place(db, repo, state):
        began = time.monotonic()
        try:
            key, rows = repo.fill_batch(db, place.source, place.key, state.batch_rows)
            db.commit()
        except SoftTimeLimitExceeded:
            raise
        except Exception as exc:
            db.rollback()
            state, finished = _after_failure(state, place, exc)
            redis.set(_STATE_KEY, state.dumps())
            _log_run(state, started_rows, finished)
            return state, finished
        now = time.monotonic()
        state = state.after_batch(place.source, key, rows, now - began)
        redis.set(_STATE_KEY, state.dumps())
        time.sleep(max(0.0, min((now - began) * REST_PER_BATCH, deadline - now)))
        if time.monotonic() >= deadline or not keep_alive():
            _log_run(state, started_rows, finished=False)
            return state, False
    _log_run(state, started_rows, finished=True)
    return state, True


def _next_place(db: Session, repo: SeriesShortIdRepository, state: RewriteState) -> Place | None:
    if state.key:
        return Place(state.source, state.key)
    if source := repo.next_source(db, state.source):
        return Place(source, BEFORE_FIRST)
    return state.parked[0] if state.parked else None


def _after_failure(state: RewriteState, place: Place, exc: Exception) -> tuple[RewriteState, bool]:
    """A timed out batch gets smaller. Any other failure, or a timeout at the smallest size, counts as an attempt."""
    source = str(place.source)
    timed_out = isinstance(exc, DBAPIError) and isinstance(exc.orig, QueryCanceled)
    if timed_out and state.batch_rows > MIN_BATCH_ROWS:
        logger.warning("Short id rewrite: a batch timed out", batch_rows=state.batch_rows, data_source_id=source)
        return state.after_timeout(), False
    if state.attempts + 1 < ATTEMPTS:
        logger.warning("Short id rewrite: a batch failed", exc_info=exc, data_source_id=source)
        return replace(state, attempts=state.attempts + 1), False
    logger.error("Short id rewrite: a data source parked", exc_info=exc, data_source_id=source)
    return state.park(place), state.retries(place.source)


def _finish(db: Session, state: RewriteState) -> None:
    # Locked, so a downgrade deleting it meanwhile either comes first or also deletes the marker written here
    started = db.get(DataMigration, STARTED, with_for_update={"read": True})
    if started is None:
        db.rollback()
        return
    DataMigrationRepository().mark_completed(db, MIGRATION)
    db.commit()
    get_redis_client().delete(_STATE_KEY)
    size = db.execute(text("SELECT pg_total_relation_size('series_sample')")).scalar()
    logger.info(
        "Short id rewrite: done",
        rows=state.rows,
        hours=round((time.time() - started.created_at.timestamp()) / 3600, 2),
        series_sample_bytes=size,
    )


def _log_run(state: RewriteState, started_rows: int, finished: bool) -> None:
    logger.info(
        "Short id rewrite: run ended",
        finished=finished,
        rows=state.rows - started_rows,
        total_rows=state.rows,
        failed=len(state.parked),
        batch_rows=state.batch_rows,
        data_source_id=str(state.source),
    )


def _dump_key(key: SampleKey) -> list:
    return [key.series_type_definition_id, key.recorded_at.isoformat()]


def _load_key(data: list) -> SampleKey:
    return SampleKey(data[0], datetime.fromisoformat(data[1]))


def bound_statements(db: Session) -> None:
    """A batch waiting on a live sync or a slow disk fails and is tried again instead of stalling the run."""

    @event.listens_for(db, "after_begin")
    def _set_limits(_session: Session, _transaction: SessionTransaction, connection: Connection) -> None:
        connection.exec_driver_sql("SET LOCAL lock_timeout = '10s'")
        connection.exec_driver_sql("SET LOCAL statement_timeout = '30s'")
