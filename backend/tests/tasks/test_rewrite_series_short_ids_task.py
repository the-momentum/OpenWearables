import json
from collections.abc import Callable
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from itertools import count
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from psycopg.errors import QueryCanceled
from pytest_mock import MockerFixture
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.integrations import redis_lock
from app.integrations.celery.tasks import rewrite_series_short_ids_task as task
from app.integrations.redis_client import get_redis_client
from app.models import DataSource, SeriesSample, User
from app.repositories.data_migration_repository import DataMigrationRepository
from app.repositories.data_point_series_repository import DataPointSeriesRepository
from app.repositories.series_short_id_repository import (
    BEFORE_FIRST,
    SampleKey,
    SeriesShortIdRepository,
)
from app.schemas.enums import SeriesType, get_series_type_id
from app.schemas.model_crud.activities import TimeSeriesSampleCreate
from tests.factories import UserFactory
from tests.utils.series_table import SeriesTable, turn_back

START = datetime(2099, 1, 1, tzinfo=timezone.utc)
STEPS = get_series_type_id(SeriesType.steps)


@pytest.fixture(autouse=True)
def old_table(db: Session) -> None:
    turn_back(db, SeriesTable.LONG)


@pytest.fixture(autouse=True)
def small_batches(mocker: MockerFixture) -> None:
    mocker.patch.object(task, "BATCH_ROWS", 2)
    mocker.patch.object(task, "REST_PER_BATCH", 0)


def stored_before_short_ids(db: Session, user: User, device: str, count: int) -> None:
    """Samples written, then stripped of their short ids as rows stored before the release are."""
    samples = [
        TimeSeriesSampleCreate(
            user_id=user.id,
            source="apple_health_sdk",
            device_model=device,
            recorded_at=START + timedelta(minutes=n),
            value=n,
            series_type=series_type,
        )
        for n in range(count)
        for series_type in (SeriesType.steps, SeriesType.heart_rate)
    ]
    DataPointSeriesRepository(SeriesSample).bulk_create(db, samples)
    db.execute(
        text("""
            UPDATE series_sample SET user_short_id = NULL, source_short_id = NULL, type_short_id = NULL
            WHERE data_source_id IN (SELECT id FROM data_source WHERE device_model = :device)
        """),
        {"device": device},
    )
    db.commit()


def mismatched(db: Session) -> int:
    return db.execute(
        text("""
            SELECT count(*) FROM series_sample s
            JOIN data_source d ON d.id = s.data_source_id JOIN "user" u ON u.id = d.user_id
            WHERE (s.user_short_id, s.source_short_id, s.type_short_id)
                IS DISTINCT FROM (u.short_id, d.short_id, s.series_type_definition_id::smallint)
        """)
    ).scalar_one()


def failing(
    mocker: MockerFixture,
    source_id: UUID,
    times: int | None = None,
    error: Exception | None = None,
) -> list[tuple[UUID, SampleKey, int]]:
    """Fail every batch of the source, or ``times`` batches after its first. Returns the batches tried, as they come."""
    fill_batch = SeriesShortIdRepository.fill_batch
    failures = count()
    tried: list[tuple[UUID, SampleKey, int]] = []

    def fill_or_fail(
        repo: SeriesShortIdRepository, db: Session, source: UUID, after: SampleKey, limit: int
    ) -> tuple[SampleKey | None, int]:
        tried.append((source, after, limit))
        if source == source_id and (times is None or (after != BEFORE_FIRST and next(failures) < times)):
            raise error or RuntimeError("lock timeout")
        return fill_batch(repo, db, source, after, limit)

    mocker.patch.object(SeriesShortIdRepository, "fill_batch", fill_or_fail)
    return tried


def timeout() -> OperationalError:
    return OperationalError("UPDATE", {}, QueryCanceled("statement timeout"))


def source_of(db: Session, device: str) -> UUID:
    return db.execute(select(DataSource.id).where(DataSource.device_model == device)).scalar_one()


def runs_until_finished(db: Session) -> int:
    for run in range(1, 20):
        if task.rewrite(db, budget_seconds=60)[1]:
            return run
    raise AssertionError("never finished")


def unfilled(db: Session) -> int:
    return db.execute(text("SELECT count(*) FROM series_sample WHERE user_short_id IS NULL")).scalar_one()


class TestRewrite:
    def test_every_stored_sample_gets_the_short_ids_of_its_user_source_and_type(self, db: Session) -> None:
        alice, bob = UserFactory(), UserFactory()
        stored_before_short_ids(db, alice, "Watch", 3)
        stored_before_short_ids(db, bob, "Ring", 4)

        state, finished = task.rewrite(db, budget_seconds=60)

        assert finished
        assert state.rows == 14
        assert mismatched(db) == 0

    def test_a_sample_written_with_short_ids_is_not_rewritten(self, db: Session) -> None:
        user = UserFactory()
        stored_before_short_ids(db, user, "Watch", 2)
        DataPointSeriesRepository(SeriesSample).bulk_create(
            db,
            [
                TimeSeriesSampleCreate(
                    user_id=user.id, source="oura", recorded_at=START, value=1, series_type=SeriesType.steps
                )
            ],
        )
        place = db.execute(text("SELECT ctid FROM series_sample WHERE user_short_id IS NOT NULL")).scalar_one()

        state, _ = task.rewrite(db, budget_seconds=60)

        assert state.rows == 4
        assert db.execute(text("SELECT count(*) FROM series_sample WHERE ctid = :place"), {"place": place}).scalar_one()

    def test_a_pass_cut_short_goes_on_where_it_stopped(self, db: Session) -> None:
        user = UserFactory()
        stored_before_short_ids(db, user, "Watch", 5)

        first, finished = task.rewrite(db, budget_seconds=0)
        assert not finished
        assert first.rows == 2
        assert unfilled(db) == 8

        state, finished = task.rewrite(db, budget_seconds=60)

        assert finished
        assert state.rows == 10
        assert unfilled(db) == 0

    def test_short_ids_renumbered_after_the_sources_were_listed_are_the_ones_written(
        self, db: Session, mocker: MockerFixture
    ) -> None:
        stored_before_short_ids(db, UserFactory(), "Watch", 3)
        next_source = SeriesShortIdRepository.next_source

        def list_then_renumber(repo: SeriesShortIdRepository, db: Session, after: UUID) -> UUID | None:
            listed = next_source(repo, db, after)
            if listed:
                db.execute(text('UPDATE "user" SET short_id = short_id + 100'))
                db.execute(text("UPDATE data_source SET short_id = short_id + 100"))
            return listed

        mocker.patch.object(SeriesShortIdRepository, "next_source", list_then_renumber)

        task.rewrite(db, budget_seconds=60)

        assert unfilled(db) == 0
        assert mismatched(db) == 0

    def test_a_failed_batch_is_tried_again_by_the_next_run(self, db: Session, mocker: MockerFixture) -> None:
        alice, bob = UserFactory(), UserFactory()
        stored_before_short_ids(db, alice, "Watch", 3)
        stored_before_short_ids(db, bob, "Ring", 3)
        failing(mocker, source_of(db, "Watch"), times=1)
        _, finished = task.rewrite(db, budget_seconds=60)
        assert not finished

        state, finished = task.rewrite(db, budget_seconds=60)

        assert finished
        assert (state.rows, state.parked) == (12, ())
        assert unfilled(db) == 0

    def test_a_source_that_keeps_failing_is_parked_and_retried_alone_from_its_place(
        self, db: Session, mocker: MockerFixture
    ) -> None:
        stored_before_short_ids(db, UserFactory(), "Watch", 3)
        stored_before_short_ids(db, UserFactory(), "Ring", 3)
        watch = source_of(db, "Watch")
        tried = failing(mocker, watch, times=2 * task.ATTEMPTS)

        assert runs_until_finished(db) == 2 * task.ATTEMPTS
        state = task.RewriteState.loads(get_redis_client().get(task._STATE_KEY))
        assert [place.source for place in state.parked] == [watch]
        assert unfilled(db) == 4

        tried.clear()
        assert runs_until_finished(db) == 1
        assert {source for source, *_ in tried} == {watch}
        assert BEFORE_FIRST not in [after for _, after, _ in tried]
        assert unfilled(db) == 0
        assert mismatched(db) == 0

    def test_a_parked_source_that_fails_again_lets_the_next_one_go_first(
        self, db: Session, mocker: MockerFixture
    ) -> None:
        stored_before_short_ids(db, UserFactory(), "Watch", 1)
        stored_before_short_ids(db, UserFactory(), "Ring", 1)
        watch, ring = source_of(db, "Watch"), source_of(db, "Ring")
        parked = task.RewriteState(
            source=UUID(int=2**128 - 1),
            parked=(task.Place(watch, BEFORE_FIRST), task.Place(ring, BEFORE_FIRST)),
        )
        get_redis_client().set(task._STATE_KEY, parked.dumps())
        failing(mocker, watch)

        runs_until_finished(db)
        state, _ = task.rewrite(db, budget_seconds=60)

        assert [place.source for place in state.parked] == [watch]
        assert unfilled(db) == 2

    def test_a_timed_out_batch_is_tried_again_smaller_and_loses_no_rows(
        self, db: Session, mocker: MockerFixture
    ) -> None:
        mocker.patch.object(task, "BATCH_ROWS", 8)
        mocker.patch.object(task, "MIN_BATCH_ROWS", 1)
        stored_before_short_ids(db, UserFactory(), "Watch", 10)
        tried = failing(mocker, source_of(db, "Watch"), times=1, error=timeout())

        runs = runs_until_finished(db)

        assert runs == 2
        (_, _, first), (_, failed_at, failed), (_, retried_at, retried), *_ = tried
        assert (first, failed, retried) == (8, 8, 2)
        assert failed_at == retried_at
        assert [limit for *_, limit in tried[2:5]] == [2, 4, 8]
        assert unfilled(db) == 0

    def test_a_batch_that_times_out_at_the_smallest_size_parks_its_source(
        self, db: Session, mocker: MockerFixture
    ) -> None:
        mocker.patch.object(task, "BATCH_ROWS", 8)
        mocker.patch.object(task, "MIN_BATCH_ROWS", 1)
        stored_before_short_ids(db, UserFactory(), "Watch", 2)
        tried = failing(mocker, source_of(db, "Watch"), error=timeout())

        runs_until_finished(db)

        # Shrinks to the smallest size, is parked, and is tried as often again
        assert [limit for *_, limit in tried] == [8, 2] + [1] * (2 * task.ATTEMPTS)


class TestState:
    @pytest.fixture(autouse=True)
    def large_batches(self, small_batches: None, mocker: MockerFixture) -> None:
        mocker.patch.object(task, "BATCH_ROWS", 10_000)

    def test_a_slow_batch_halves_the_next_and_a_quick_one_doubles_it(self) -> None:
        state = task.RewriteState(batch_rows=400)
        key = SampleKey(STEPS, START)
        slow, fine, quick = task.TARGET_BATCH_SECONDS + 1, task.TARGET_BATCH_SECONDS - 1, 0.1

        assert state.after_batch(UUID(int=1), key, 400, slow).batch_rows == 200
        assert state.after_batch(UUID(int=1), key, 400, fine).batch_rows == 400
        assert state.after_batch(UUID(int=1), key, 400, quick).batch_rows == 800
        assert state.after_batch(UUID(int=1), None, 3, quick).batch_rows == 400

    def test_a_batch_stays_within_its_limits(self) -> None:
        key = SampleKey(STEPS, START)
        smallest = task.RewriteState(batch_rows=task.MIN_BATCH_ROWS)
        largest = task.RewriteState(batch_rows=task.BATCH_ROWS)

        assert smallest.after_batch(UUID(int=1), key, 1, task.TARGET_BATCH_SECONDS + 1) == task.RewriteState(
            UUID(int=1), key, 1, batch_rows=task.MIN_BATCH_ROWS
        )
        assert smallest.after_timeout().batch_rows == task.MIN_BATCH_ROWS
        assert largest.after_batch(UUID(int=1), key, 1, 0).batch_rows == task.BATCH_ROWS

    def test_a_state_survives_redis(self) -> None:
        place = task.Place(UUID(int=2), BEFORE_FIRST)
        state = task.RewriteState(UUID(int=3), SampleKey(STEPS, START), 5, (place,), 200, 1)

        assert task.RewriteState.loads(state.dumps()) == state

    def test_a_worker_of_the_first_version_can_read_the_state(self) -> None:
        state = task.RewriteState(UUID(int=3), None, 5, (task.Place(UUID(int=2), BEFORE_FIRST),))

        raw = json.loads(state.dumps())

        assert [raw[name] for name in ("source", "key", "rows", "failed", "attempts")] == [
            str(UUID(int=3)),
            None,
            5,
            1,
            0,
        ]

    @pytest.mark.parametrize("failed", [0, 1])
    def test_a_state_of_the_first_version_goes_on_unless_it_skipped_a_source(self, failed: int) -> None:
        raw = {
            "source": str(UUID(int=3)),
            "key": [STEPS, START.isoformat()],
            "rows": 5,
            "failed": failed,
            "attempts": 0,
        }

        state = task.RewriteState.loads(json.dumps(raw))

        assert state == (task.RewriteState() if failed else task.RewriteState(UUID(int=3), SampleKey(STEPS, START), 5))


@pytest.fixture
def queued(db: Session, mocker: MockerFixture) -> MagicMock:
    mocker.patch.object(task, "SessionLocal", return_value=nullcontext(db))
    return mocker.patch.object(task.rewrite_series_short_ids, "apply_async")


class TestTask:
    def test_a_finished_pass_is_recorded_and_not_queued_again(self, db: Session, queued: MagicMock) -> None:
        stored_before_short_ids(db, UserFactory(), "Watch", 2)

        result = task.rewrite_series_short_ids()

        assert result == {"finished": True, "rows": 4, "failed": 0}
        assert not queued.called
        migrations = DataMigrationRepository()
        assert migrations.is_completed(db, task.MIGRATION)
        assert migrations.is_completed(db, task.STARTED)
        assert task.rewrite_series_short_ids() == {"skipped": "done"}

    def test_a_rewrite_with_a_parked_source_is_not_recorded_and_waits_for_beat(
        self, db: Session, queued: MagicMock, mocker: MockerFixture
    ) -> None:
        stored_before_short_ids(db, UserFactory(), "Watch", 2)
        broken = mocker.patch.object(SeriesShortIdRepository, "fill_batch", side_effect=RuntimeError("lock timeout"))

        results = [task.rewrite_series_short_ids() for _ in range(2 * task.ATTEMPTS)]
        mocker.stop(broken)

        assert results[-1] == {"finished": True, "rows": 0, "failed": 1}
        assert queued.call_count == 2 * task.ATTEMPTS - 1
        assert not DataMigrationRepository().is_completed(db, task.MIGRATION)
        assert task.rewrite_series_short_ids() == {"finished": True, "rows": 4, "failed": 0}
        assert DataMigrationRepository().is_completed(db, task.MIGRATION)

    def test_an_unfinished_run_queues_the_next(self, db: Session, queued: MagicMock, mocker: MockerFixture) -> None:
        stored_before_short_ids(db, UserFactory(), "Watch", 5)
        mocker.patch.object(task, "_BUDGET_SECONDS", 0)

        result = task.rewrite_series_short_ids()

        assert result["finished"] is False
        queued.assert_called_once_with(countdown=5)

    def test_a_checkpoint_from_before_the_pass_started_is_dropped(self, db: Session, queued: MagicMock) -> None:
        stored_before_short_ids(db, UserFactory(), "Watch", 2)
        past_every_source = task.RewriteState(source=UUID(int=2**128 - 1))
        get_redis_client().set(task._STATE_KEY, past_every_source.dumps())

        result = task.rewrite_series_short_ids()

        assert result == {"finished": True, "rows": 4, "failed": 0}
        assert unfilled(db) == 0

    @pytest.mark.usefixtures("queued")
    def test_a_pass_reset_by_a_downgrade_meanwhile_is_not_recorded(self, db: Session, mocker: MockerFixture) -> None:
        stored_before_short_ids(db, UserFactory(), "Watch", 2)
        rewrite = task.rewrite

        def rewrite_then_downgrade(
            db: Session, budget_seconds: float, keep_alive: Callable[[], bool]
        ) -> tuple[task.RewriteState, bool]:
            result = rewrite(db, budget_seconds, keep_alive)
            db.execute(text("DELETE FROM data_migration WHERE name = :name"), {"name": task.STARTED})
            return result

        mocker.patch.object(task, "rewrite", rewrite_then_downgrade)

        assert task.rewrite_series_short_ids()["finished"] is True
        assert not DataMigrationRepository().is_completed(db, task.MIGRATION)

    @pytest.mark.usefixtures("queued")
    def test_a_second_run_waits_for_the_first(self) -> None:
        holder = redis_lock.acquire(task._LOCK_KEY, 60)
        try:
            assert task.rewrite_series_short_ids() == {"skipped": "previous_run_in_progress"}
        finally:
            redis_lock.release(task._LOCK_KEY, holder)


class TestInsertWithoutShortIds:
    def test_a_sample_inserted_without_short_ids_gets_them_from_its_source(self, db: Session) -> None:
        user = UserFactory()
        stored_before_short_ids(db, user, "Watch", 1)
        source = db.query(DataSource).filter(DataSource.device_model == "Watch").one()

        db.execute(
            text("""
                INSERT INTO series_sample (data_source_id, recorded_at, value, series_type_definition_id)
                VALUES (:source, :at, 1, :steps)
            """),
            {"source": source.id, "at": START - timedelta(days=1), "steps": STEPS},
        )

        row = db.execute(
            text("SELECT user_short_id, source_short_id, type_short_id FROM series_sample WHERE recorded_at = :at"),
            {"at": START - timedelta(days=1)},
        ).one()
        assert tuple(row) == (user.short_id, source.short_id, STEPS)
