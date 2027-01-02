from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from psycopg.errors import ForeignKeyViolation
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.models import DataSource, SeriesSample, User
from app.repositories.data_point_series_repository import DataPointSeriesRepository
from app.repositories.data_source_repository import DataSourceRepository
from app.repositories.data_type_coverage_repository import data_type_coverage_repository
from app.repositories.repositories import SourceRanking
from app.repositories.series_key import SeriesKey, series_key, stored_key
from app.repositories.series_reconcile_repository import SeriesReconcileRepository
from app.repositories.series_rollup_repository import SeriesRollupRepository
from app.repositories.series_short_key_repository import SHORT_KEY_INDEX, SHORT_KEY_READY
from app.repositories.telemetry_repository import TelemetryRepository
from app.repositories.user_repository import UserRepository
from app.schemas.enums import SERIES_TYPE_DEFINITIONS, ProviderName, SeriesType, get_series_type_id
from app.schemas.model_crud.activities import TimeSeriesQueryParams, TimeSeriesSampleCreate
from app.utils.exceptions import describe_integrity_error
from tests.factories import DataSourceFactory, UserFactory
from tests.utils.series_table import SeriesTable, turn_back

USER_MAX = 2**31 - 1
SOURCE_MAX = 2**15 - 1
STEPS = get_series_type_id(SeriesType.steps)


def issued_user_short_ids(db: Session) -> int:
    return db.execute(text("SELECT issued_user_short_ids FROM instance_settings WHERE id = 1")).scalar_one()


def set_issued_user_short_ids(db: Session, issued: int) -> None:
    UserFactory()
    db.execute(text("UPDATE instance_settings SET issued_user_short_ids = :issued WHERE id = 1"), {"issued": issued})


def set_issued_source_short_ids(db: Session, user: User, issued: int) -> None:
    db.execute(
        text('UPDATE "user" SET issued_source_short_ids = :issued WHERE id = :id'), {"issued": issued, "id": user.id}
    )


def user_numbered_apart_from_sources(db: Session) -> User:
    set_issued_user_short_ids(db, 7000)
    return UserFactory()


def steps(user: User, value: int = 10, **fields: str) -> TimeSeriesSampleCreate:
    return TimeSeriesSampleCreate(
        user_id=user.id,
        source=fields.pop("source", "oura"),
        recorded_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
        value=value,
        series_type=SeriesType.steps,
        **fields,
    )


class TestUserShortIds:
    def test_users_are_numbered_one_after_another(self, db: Session) -> None:
        first, second, third = UserFactory(), UserFactory(), UserFactory()

        assert [second.short_id - first.short_id, third.short_id - second.short_id] == [1, 1]
        assert issued_user_short_ids(db) == third.short_id + 1

    def test_a_rolled_back_user_returns_its_number(self, db: Session) -> None:
        before = UserFactory().short_id
        with db.begin_nested() as savepoint:
            UserFactory()
            savepoint.rollback()

        assert UserFactory().short_id == before + 1

    def test_numbers_continue_below_zero_after_the_maximum(self, db: Session) -> None:
        set_issued_user_short_ids(db, USER_MAX)

        assert [UserFactory().short_id for _ in range(3)] == [USER_MAX, -1, -2]

    def test_the_last_negative_number_is_handed_out_and_then_none(self, db: Session) -> None:
        set_issued_user_short_ids(db, 2 * USER_MAX + 1)
        assert UserFactory().short_id == -USER_MAX - 1

        with pytest.raises(DBAPIError, match="integer out of range"), db.begin_nested():
            UserFactory()

    def test_a_given_short_id_is_replaced_by_the_next_number(self, db: Session) -> None:
        before = UserFactory().short_id

        user = UserFactory(short_id=-1_000_000)
        db.refresh(user)

        assert user.short_id == before + 1


class TestDataSourceShortIds:
    def test_sources_are_numbered_per_user_from_zero(self, db: Session) -> None:
        alice, bob = UserFactory(), UserFactory()

        alice_sources = [DataSourceFactory(user=alice).short_id for _ in range(3)]
        bob_sources = [DataSourceFactory(user=bob).short_id for _ in range(2)]

        assert alice_sources == [0, 1, 2]
        assert bob_sources == [0, 1]

    def test_a_deleted_source_number_is_not_reused(self, db: Session) -> None:
        user = UserFactory()
        DataSourceFactory(user=user)
        db.delete(DataSourceFactory(user=user))
        db.flush()

        assert DataSourceFactory(user=user).short_id == 2

    def test_a_rolled_back_source_returns_its_number(self, db: Session) -> None:
        user = UserFactory()
        with db.begin_nested() as savepoint:
            DataSourceFactory(user=user)
            savepoint.rollback()

        assert DataSourceFactory(user=user).short_id == 0

    def test_numbers_continue_below_zero_after_the_maximum(self, db: Session) -> None:
        user = UserFactory()
        set_issued_source_short_ids(db, user, SOURCE_MAX)

        assert [DataSourceFactory(user=user).short_id for _ in range(3)] == [SOURCE_MAX, -1, -2]

    def test_a_user_out_of_numbers_gets_no_new_source(self, db: Session) -> None:
        user = UserFactory()
        set_issued_source_short_ids(db, user, 2 * SOURCE_MAX + 1)
        assert DataSourceFactory(user=user).short_id == -SOURCE_MAX - 1

        with pytest.raises(DBAPIError, match="smallint out of range"), db.begin_nested():
            DataSourceFactory(user=user)

    def test_a_source_of_a_user_deleted_meanwhile_fails_its_foreign_key(self, db: Session) -> None:
        with pytest.raises(IntegrityError) as failure, db.begin_nested():
            db.execute(
                text("INSERT INTO data_source (id, user_id, provider) VALUES (:id, :id, 'oura')"), {"id": uuid4()}
            )

        assert describe_integrity_error(failure.value) == ("ForeignKeyViolation", "data_source_user_id_fkey")

    def test_sources_created_in_one_batch_get_distinct_numbers(self, db: Session) -> None:
        user = UserFactory()
        samples = [steps(user, n, source="apple_health_sdk", device_model=f"Watch{n}") for n in range(3)]

        DataPointSeriesRepository(SeriesSample).bulk_create(db, samples)

        assert sorted(db.scalars(select(DataSource.short_id).where(DataSource.user_id == user.id))) == [0, 1, 2]


class TestSeriesSampleShortIds:
    def test_a_written_sample_carries_the_short_ids_of_its_user_source_and_type(self, db: Session) -> None:
        user = user_numbered_apart_from_sources(db)
        DataSourceFactory(user=user)

        DataPointSeriesRepository(SeriesSample).bulk_create(db, [steps(user)])

        row = db.query(SeriesSample).one()
        assert (row.user_short_id, row.source_short_id, row.type_short_id) == (user.short_id, 1, STEPS)

    def test_an_update_fills_the_short_ids_of_a_row_written_before_them(self, db: Session) -> None:
        user = user_numbered_apart_from_sources(db)
        repo = DataPointSeriesRepository(SeriesSample)
        turn_back(db, SeriesTable.LONG)
        repo.bulk_create(db, [steps(user)])
        db.execute(text("UPDATE series_sample SET user_short_id = NULL, source_short_id = NULL, type_short_id = NULL"))

        repo.bulk_create(db, [steps(user, 11)])

        row = db.query(SeriesSample).populate_existing().one()
        assert (row.user_short_id, row.source_short_id, row.type_short_id) == (user.short_id, 0, STEPS)

    def test_a_sample_moved_to_another_source_or_type_takes_its_short_ids(self, db: Session) -> None:
        user = user_numbered_apart_from_sources(db)
        turn_back(db, SeriesTable.BOTH)
        DataPointSeriesRepository(SeriesSample).bulk_create(db, [steps(user)])
        target = DataSourceFactory(user=user)
        heart_rate = get_series_type_id(SeriesType.heart_rate)

        db.execute(
            text("UPDATE series_sample SET data_source_id = :target, series_type_definition_id = :type"),
            {"target": target.id, "type": heart_rate},
        )

        row = db.query(SeriesSample).populate_existing().one()
        assert (row.user_short_id, row.source_short_id, row.type_short_id) == (user.short_id, 1, heart_rate)

    def test_a_sample_of_a_source_deleted_meanwhile_fails_instead_of_vanishing(self, db: Session) -> None:
        repo = DataPointSeriesRepository(SeriesSample)
        row = repo._StagingRow(
            data_source_id=uuid4(),
            recorded_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
            zone_offset=None,
            window_seconds=None,
            value=1,
            series_type_definition_id=STEPS,
        )

        with pytest.raises(ForeignKeyViolation), db.begin_nested():
            repo._insert_data_points(db, [row], {})

    def test_every_series_type_id_fits_the_smallint_type_column(self) -> None:
        assert all(0 <= type_id <= SOURCE_MAX for type_id, _, _ in SERIES_TYPE_DEFINITIONS)


class TestSeriesKey:
    def test_the_short_key_needs_both_the_marker_and_the_index(self, db: Session) -> None:
        turn_back(db, SeriesTable.BOTH)
        assert series_key(db) is SeriesKey.SHORT

        with db.begin_nested() as savepoint:
            db.execute(text("DELETE FROM data_migration WHERE name = :name"), {"name": SHORT_KEY_READY})
            db.info.clear()
            assert series_key(db) is SeriesKey.LONG
            savepoint.rollback()

        db.execute(text(f"DROP INDEX {SHORT_KEY_INDEX}"))
        db.commit()
        assert series_key(db) is SeriesKey.LONG

    def test_samples_are_stored_by_the_old_columns_until_they_are_gone(self, db: Session) -> None:
        turn_back(db, SeriesTable.BOTH)

        assert stored_key(db) is SeriesKey.LONG

    def test_the_key_is_looked_up_once_per_transaction(self, db: Session) -> None:
        lookups: list[str] = []

        def count(_conn: object, _cursor: object, statement: str, *_: object) -> None:
            lookups.extend([statement] if "indisvalid" in statement else [])

        event.listen(db.get_bind(), "before_cursor_execute", count)
        try:
            assert series_key(db) is series_key(db)
            assert len(lookups) == 1
            db.commit()
            series_key(db)
            assert len(lookups) == 2
        finally:
            event.remove(db.get_bind(), "before_cursor_execute", count)

    @pytest.mark.parametrize("table", SeriesTable)
    def test_a_sample_sent_again_replaces_the_stored_one(self, db: Session, table: SeriesTable) -> None:
        user = user_numbered_apart_from_sources(db)
        repo = DataPointSeriesRepository(SeriesSample)
        turn_back(db, table)

        repo.bulk_create(db, [steps(user)])
        repo.bulk_create(db, [steps(user, 11), steps(user, 12, source="garmin")])

        assert sorted(db.scalars(select(SeriesSample.value))) == [11, 12]

    def test_reads_return_the_same_before_and_after_the_old_columns_go(self, db: Session) -> None:
        # The other user's sources carry the same numbers
        user, other = user_numbered_apart_from_sources(db), UserFactory()
        repo = DataPointSeriesRepository(SeriesSample)
        for owner, value in ((user, 10), (other, 500)):
            repo.bulk_create(db, [steps(owner, value), steps(owner, value + 5, source="garmin")])
        source_id = db.scalars(
            select(DataSource.id).where(DataSource.user_id == user.id, DataSource.short_id == 0)
        ).one()
        start = datetime(2099, 1, 1, tzinfo=timezone.utc)
        end = start + timedelta(days=1)
        week = TimeSeriesQueryParams(start_datetime=start, end_datetime=end, limit=10)
        ranking = SourceRanking({}, {})

        reads: dict[str, Callable[[], object]] = {
            "samples": lambda: [
                (sample.value, sample.series_type_definition_id, sample.data_source.id)
                for sample in repo.get_samples(db, week, [SeriesType.steps], user.id)[0]
            ],
            "one source": lambda: [
                sample.value
                for sample in repo.get_samples(
                    db, week.model_copy(update={"data_source_id": source_id}), [SeriesType.steps], user.id
                )[0]
            ],
            "best source": lambda: repo.winning_source_by_series_type(db, week, [SeriesType.steps], user.id, ranking),
            "counts": lambda: repo.get_user_counts_by_provider_and_type(db, user.id),
            "all counts": lambda: sorted(repo.get_count_by_source(db), key=str),
            "telemetry": lambda: TelemetryRepository().count_data_points_by_provider(db),
            "latest": lambda: repo.get_latest_values_for_types(db, user.id, end, [SeriesType.steps]),
            "days": lambda: SeriesRollupRepository().days_before(db, source_id, end.date()),
            "sources of a day": lambda: SeriesReconcileRepository().sources_with_samples(
                db, [source_id], [start.date()]
            ),
            "coverage": lambda: data_type_coverage_repository.backfill_from_held_data(db, dry_run=True),
        }
        results = {}
        for table in reversed(SeriesTable):
            turn_back(db, table)
            results[table] = {name: read() for name, read in reads.items()}

        assert results[SeriesTable.SHORT] == results[SeriesTable.BOTH] == results[SeriesTable.LONG]
        assert all(results[SeriesTable.SHORT].values())
        assert {value for value, *_ in reads["samples"]()} == {10, 15}  # ty: ignore[not-iterable]

    @pytest.mark.parametrize("table", SeriesTable)
    @pytest.mark.parametrize("whole_user", [True, False])
    def test_deleting_a_user_or_a_provider_deletes_its_samples(
        self, db: Session, table: SeriesTable, whole_user: bool
    ) -> None:
        user, other = user_numbered_apart_from_sources(db), UserFactory()
        for owner in (user, other):
            DataPointSeriesRepository(SeriesSample).bulk_create(db, [steps(owner), steps(owner, 20, source="garmin")])
        turn_back(db, table)

        if whole_user:
            UserRepository(User).delete(db, user)
        else:
            DataSourceRepository().delete_user_provider_data(db, user.id, ProviderName.OURA)

        left = dict(
            db.execute(select(SeriesSample.user_short_id, func.count()).group_by(SeriesSample.user_short_id)).all()
        )
        assert left == ({other.short_id: 2} if whole_user else {other.short_id: 2, user.short_id: 1})

    def test_deleting_a_user_or_a_source_by_hand_deletes_its_samples(self, db: Session) -> None:
        user, other = user_numbered_apart_from_sources(db), UserFactory()
        for owner in (user, other):
            DataPointSeriesRepository(SeriesSample).bulk_create(db, [steps(owner), steps(owner, 20, source="garmin")])

        db.execute(text("DELETE FROM data_source WHERE user_id = :user AND short_id = 0"), {"user": user.id})
        assert sorted(db.scalars(select(SeriesSample.value))) == [10, 20, 20]

        db.execute(text('DELETE FROM "user" WHERE id = :user'), {"user": user.id})
        assert sorted(db.scalars(select(SeriesSample.value))) == [10, 20]
