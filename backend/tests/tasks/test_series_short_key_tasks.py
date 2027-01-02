from collections.abc import Callable, Generator
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.operations import Operations
from pytest_mock import MockerFixture
from sqlalchemy import Engine, create_engine, make_url, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.database import BaseDbModel
from app.integrations.celery.tasks import drop_series_long_key_task as drop
from app.integrations.celery.tasks import index_series_short_key_task as task
from app.integrations.celery.tasks import rewrite_series_short_ids_task as rewrite
from app.integrations.redis_client import get_redis_client
from app.models import SeriesSample
from app.repositories.data_migration_repository import DataMigrationRepository
from app.repositories.data_point_series_repository import DataPointSeriesRepository
from app.repositories.series_key import SeriesKey, stored_key
from app.repositories.series_long_key_repository import SeriesLongKeyRepository
from app.repositories.series_short_key_repository import SHORT_KEY_INDEX, SeriesShortKeyRepository
from app.schemas.enums import SeriesType, get_series_type_id
from app.schemas.model_crud.activities import TimeSeriesSampleCreate
from tests.utils.migrations import create_triggers, load_migration
from tests.utils.series_table import drop_migration, has_old_columns, source_ids

START = datetime(2099, 1, 1, tzinfo=timezone.utc)
STEPS = get_series_type_id(SeriesType.steps)
HEART_RATE = get_series_type_id(SeriesType.heart_rate)
migration = load_migration("2026_12_28_1200-d3a81f5c7e24_series_short_key_index.py")


@pytest.fixture(scope="module")
def own_engine(_postgres_url: str) -> Generator[Engine]:
    """A database of its own: a concurrent build can't run in the transaction the shared one is tested in."""
    base = make_url(_postgres_url)
    name = f"{base.database}_short_key"
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    engine = create_engine(base.set(database=name))
    BaseDbModel.metadata.create_all(bind=engine)
    with engine.begin() as connection:
        create_triggers(connection)
        connection.execute(
            text("INSERT INTO series_type_definition (id, code, unit) VALUES (:steps, 'steps', 'c'), (:hr, 'hr', 'b')"),
            {"steps": STEPS, "hr": HEART_RATE},
        )
    with Session(engine) as session:
        migrate(session, drop_migration.downgrade)
        session.execute(text(f"DROP INDEX {SHORT_KEY_INDEX}"))
        session.commit()
    yield engine
    engine.dispose()
    with admin.connect() as connection:
        connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


@pytest.fixture
def stored(own_engine: Engine, mocker: MockerFixture) -> Generator[Session]:
    """Two sources with samples, the rewrite done, and the task pointed at their database."""
    mocker.patch.object(task, "SessionLocal", sessionmaker(own_engine))
    url = own_engine.url.render_as_string(hide_password=False)
    mocker.patch.object(task, "settings", SimpleNamespace(db_uri=url))
    get_redis_client().delete(task._PAUSED_KEY)
    with Session(own_engine) as session:
        for _ in range(2):
            write(session, new_user(session))
        DataMigrationRepository().mark_completed(session, rewrite.MIGRATION)
        enable(session, hours_ago=2)
        session.commit()
        yield session
        session.rollback()
        session.execute(text(f"DROP INDEX IF EXISTS {SHORT_KEY_INDEX}"))
        session.execute(text('TRUNCATE "user", data_migration CASCADE'))
        session.commit()
    get_redis_client().delete(task._PAUSED_KEY)


@pytest.fixture
def logged_error(mocker: MockerFixture) -> MagicMock:
    return mocker.patch.object(task.logger, "error")


def migrate(db: Session, step: Callable[[], None]) -> None:
    with Operations.context(MigrationContext.configure(connection=db.connection())):
        step()
    db.commit()


def new_user(db: Session) -> UUID:
    user_id = uuid4()
    db.execute(text('INSERT INTO "user" (id, created_at) VALUES (:id, now())'), {"id": user_id})
    return user_id


def enable(db: Session, hours_ago: int) -> None:
    migrate(db, migration.upgrade)
    age(db, task.ENABLED, hours_ago)


def age(db: Session, marker: str, hours_ago: int) -> None:
    db.execute(
        text("UPDATE data_migration SET created_at = now() - make_interval(hours => :hours) WHERE name = :name"),
        {"hours": hours_ago, "name": marker},
    )
    db.commit()


def write(db: Session, user_id: UUID, value: int = 1) -> None:
    samples = [
        TimeSeriesSampleCreate(
            user_id=user_id,
            source="apple_health_sdk",
            device_model="Watch",
            recorded_at=START + timedelta(minutes=minute),
            value=value,
            series_type=series_type,
        )
        for minute in range(5)
        for series_type in (SeriesType.steps, SeriesType.heart_rate)
    ]
    DataPointSeriesRepository(SeriesSample).bulk_create(db, samples)
    db.commit()


def index_is_valid(db: Session) -> bool | None:
    statement = text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:index)")
    valid = db.execute(statement, {"index": SHORT_KEY_INDEX}).scalar_one_or_none()
    db.commit()
    return valid


def is_done(db: Session) -> bool:
    db.expire_all()
    done = DataMigrationRepository().is_completed(db, task.MIGRATION)
    db.commit()
    return done


def change(db: Session, assignment: str) -> None:
    """Change the newest sample of one source, past the triggers that number samples."""
    db.execute(text("SET LOCAL session_replication_role = replica"))
    db.execute(
        text(f"""
            UPDATE series_sample SET {assignment}
            WHERE ctid = (SELECT ctid FROM series_sample ORDER BY recorded_at DESC, data_source_id LIMIT 1)
        """)
    )
    db.commit()


class TestIndexSeriesShortKey:
    def test_the_index_is_built_and_recorded_once(self, stored: Session) -> None:
        assert task.index_series_short_key() == {"ready": True}
        assert index_is_valid(stored)
        assert is_done(stored)
        assert task.index_series_short_key() == {"skipped": "done"}

    def test_it_waits_for_the_rewrite(self, stored: Session) -> None:
        stored.execute(text("DELETE FROM data_migration"))
        stored.commit()

        assert task.index_series_short_key() == {"skipped": "rewrite_in_progress"}
        assert index_is_valid(stored) is None

    def test_it_leaves_an_hour_to_replace_the_earlier_workers(self, stored: Session) -> None:
        enable(stored, hours_ago=0)

        assert task.index_series_short_key() == {"skipped": "not_enabled_yet"}
        assert index_is_valid(stored) is None

    def test_one_build_runs_at_a_time(self, stored: Session) -> None:
        assert DataMigrationRepository().try_lock(stored, task.MIGRATION)
        try:
            assert task.index_series_short_key() == {"skipped": "previous_run_in_progress"}
        finally:
            DataMigrationRepository().unlock(stored, task.MIGRATION)
            stored.commit()

    def test_a_downgrade_between_the_check_and_the_lock_stops_the_build(
        self, stored: Session, mocker: MockerFixture
    ) -> None:
        try_lock = DataMigrationRepository.try_lock

        def downgrade_then_lock(repo: DataMigrationRepository, db: Session, name: str) -> bool:
            migrate(stored, migration.downgrade)
            return try_lock(repo, db, name)

        mocker.patch.object(DataMigrationRepository, "try_lock", downgrade_then_lock)

        assert task.index_series_short_key() == {"skipped": "not_enabled_yet"}
        assert index_is_valid(stored) is None

    def test_an_index_left_by_an_interrupted_build_is_replaced(self, stored: Session) -> None:
        stored.execute(text(f"CREATE INDEX {SHORT_KEY_INDEX} ON series_sample (user_short_id)"))
        stored.execute(
            text("UPDATE pg_index SET indisvalid = false WHERE indexrelid = to_regclass(:index)"),
            {"index": SHORT_KEY_INDEX},
        )
        stored.commit()

        assert task.index_series_short_key() == {"ready": True}
        assert index_is_valid(stored)
        definition = stored.execute(text(f"SELECT pg_get_indexdef('{SHORT_KEY_INDEX}'::regclass)")).scalar_one()
        assert "UNIQUE" in definition
        assert "(user_short_id, source_short_id, type_short_id, recorded_at)" in definition

    def test_a_sample_the_rewrite_missed_is_filled(self, stored: Session) -> None:
        change(stored, "user_short_id = NULL, source_short_id = NULL, type_short_id = NULL")

        assert task.index_series_short_key() == {"ready": True}
        assert not SeriesShortKeyRepository().has_empty(stored)
        assert SeriesShortKeyRepository().misassigned_sources(stored, 10) == []

    @pytest.mark.parametrize("column", ["user_short_id", "source_short_id", "type_short_id"])
    def test_a_sample_with_a_foreign_short_id_blocks_the_build(
        self, stored: Session, logged_error: MagicMock, column: str
    ) -> None:
        change(stored, f"{column} = 999")

        assert task.index_series_short_key() == {"ready": False}
        assert not is_done(stored)
        assert index_is_valid(stored) is None
        assert logged_error.call_args.kwargs["alert"] is True
        assert len(logged_error.call_args.kwargs["data_source_ids"]) == 1
        assert task.index_series_short_key() == {"skipped": "paused_after_failure"}

    @pytest.mark.usefixtures("logged_error")
    def test_an_index_from_an_earlier_run_is_dropped_when_a_short_id_is_wrong(self, stored: Session) -> None:
        task.index_series_short_key()
        stored.execute(text("DELETE FROM data_migration WHERE name = :name"), {"name": task.MIGRATION})
        change(stored, "source_short_id = 999")

        assert task.index_series_short_key() == {"ready": False}
        assert index_is_valid(stored) is None

    def test_a_downgrade_waits_for_a_running_build(self, stored: Session, own_engine: Engine) -> None:
        with Session(own_engine) as builder:
            assert DataMigrationRepository().try_lock(builder, task.MIGRATION)
            with (
                Operations.context(MigrationContext.configure(connection=stored.connection())),
                pytest.raises(RuntimeError, match="is being built"),
            ):
                migration.downgrade()
            DataMigrationRepository().unlock(builder, task.MIGRATION)
        assert stored.execute(
            text("SELECT EXISTS (SELECT FROM data_migration WHERE name = :name)"), {"name": task.ENABLED}
        ).scalar_one()

    def test_a_failed_build_is_removed_and_not_tried_again_right_away(
        self, stored: Session, mocker: MockerFixture
    ) -> None:
        change(
            stored,
            "(user_short_id, source_short_id) = (SELECT user_short_id, source_short_id FROM series_sample"
            " ORDER BY data_source_id DESC LIMIT 1)",
        )

        mocker.patch.object(SeriesShortKeyRepository, "misassigned_sources", return_value=[])

        with pytest.raises(IntegrityError):
            task.index_series_short_key()

        assert index_is_valid(stored) is None
        assert not is_done(stored)
        assert task.index_series_short_key() == {"skipped": "paused_after_failure"}

    def test_a_downgrade_removes_the_index_and_an_upgrade_builds_it_again(self, stored: Session) -> None:
        task.index_series_short_key()

        migrate(stored, migration.downgrade)

        assert index_is_valid(stored) is None
        assert not is_done(stored)
        assert task.index_series_short_key() == {"skipped": "not_enabled_yet"}
        enable(stored, hours_ago=2)
        assert task.index_series_short_key() == {"ready": True}


class TestWritesWithTwoUniqueIndexes:
    @pytest.fixture
    def violations(self, stored: Session) -> Generator[None]:
        """The first two inserts fail as when another sync stores the same sample at the same moment. A sequence
        counts them, since a rollback doesn't take its numbers back."""
        stored.execute(text("CREATE SEQUENCE insert_attempts"))
        stored.execute(
            text("""
                CREATE FUNCTION fail_first_inserts() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF nextval('insert_attempts') <= 2 THEN RAISE unique_violation; END IF;
                    RETURN NEW;
                END $$
            """)
        )
        stored.execute(
            text("""
                CREATE TRIGGER fail_first_inserts BEFORE INSERT ON series_sample
                FOR EACH ROW EXECUTE FUNCTION fail_first_inserts()
            """)
        )
        stored.commit()
        yield
        stored.rollback()
        stored.execute(text("DROP FUNCTION fail_first_inserts CASCADE"))
        stored.execute(text("DROP SEQUENCE insert_attempts"))
        stored.commit()

    @pytest.mark.usefixtures("violations")
    def test_a_write_that_meets_the_other_index_is_tried_again(self, stored: Session) -> None:
        user_id = new_user(stored)

        write(stored, user_id, value=7)

        values = stored.execute(
            text("""
                SELECT value FROM series_sample s JOIN data_source d ON d.id = s.data_source_id
                WHERE d.user_id = :user
            """),
            {"user": user_id},
        ).scalars()
        assert [int(value) for value in values] == [7] * 10

    def test_a_repeated_write_updates_the_samples_with_the_index_in_place(self, stored: Session) -> None:
        user_id = new_user(stored)
        write(stored, user_id)
        task.index_series_short_key()

        write(stored, user_id, value=9)

        assert stored.execute(text("SELECT count(*) FROM series_sample WHERE value = 9")).scalar_one() == 10


@pytest.fixture
def ready(stored: Session, own_engine: Engine, mocker: MockerFixture) -> Generator[Session]:
    """Samples found by the short key, and the old columns allowed to go."""
    mocker.patch.object(drop, "SessionLocal", sessionmaker(own_engine))
    mocker.patch.object(drop, "LOCK_SECONDS", 0.3)
    get_redis_client().delete(drop._PAUSED_KEY, drop._CHECKED_KEY)
    task.index_series_short_key()
    migrate(stored, drop_migration.upgrade)
    age(stored, drop.ENABLED, hours_ago=2)
    yield stored
    stored.rollback()
    migrate(stored, drop_migration.downgrade)
    get_redis_client().delete(drop._PAUSED_KEY, drop._CHECKED_KEY)


@pytest.fixture
def drop_error(mocker: MockerFixture) -> MagicMock:
    return mocker.patch.object(drop.logger, "error")


class TestDropSeriesLongKey:
    def test_the_table_ends_up_as_the_model_describes_it(self, ready: Session) -> None:
        assert has_old_columns(ready)

        assert drop.drop_series_long_key() == {"dropped": True}

        assert not has_old_columns(ready)
        assert stored_key(ready) is SeriesKey.SHORT
        context = MigrationContext.configure(connection=ready.connection())
        assert [difference for difference in compare_metadata(context, BaseDbModel.metadata) if difference] == []
        assert not ready.execute(text("SELECT to_regproc('restamp_series_sample_short_ids') IS NOT NULL")).scalar_one()
        assert drop.drop_series_long_key() == {"skipped": "done"}

    def test_samples_are_written_updated_and_deleted_without_the_old_columns(self, ready: Session) -> None:
        kept = set(source_ids(ready))
        ready.commit()
        assert drop.drop_series_long_key() == {"dropped": True}
        user_id = new_user(ready)

        write(ready, user_id)
        write(ready, user_id, value=9)

        assert ready.execute(text("SELECT count(*) FROM series_sample WHERE value = 9")).scalar_one() == 10
        ready.execute(text('DELETE FROM "user" WHERE id = :id'), {"id": user_id})
        assert ready.execute(text("SELECT count(*) FROM series_sample")).scalar_one() == 20
        assert set(source_ids(ready)) == kept

    def test_it_waits_for_the_index_and_for_the_earlier_containers_to_go(self, ready: Session) -> None:
        age(ready, drop.ENABLED, hours_ago=0)
        assert drop.drop_series_long_key() == {"skipped": "not_enabled_yet"}

        ready.execute(text("DELETE FROM data_migration WHERE name = :name"), {"name": task.MIGRATION})
        ready.commit()
        assert drop.drop_series_long_key() == {"skipped": "index_in_progress"}
        assert has_old_columns(ready)

    @pytest.mark.parametrize("column", ["user_short_id", "source_short_id", "type_short_id"])
    @pytest.mark.parametrize("value", ["999", "NULL"])
    def test_one_wrong_or_missing_short_id_keeps_the_old_columns(
        self, ready: Session, drop_error: MagicMock, column: str, value: str
    ) -> None:
        change(ready, f"{column} = {value}")

        assert drop.drop_series_long_key() == {"dropped": False}

        assert has_old_columns(ready)
        assert drop_error.call_args.kwargs["alert"] is True
        assert len(drop_error.call_args.kwargs["data_source_ids"]) == 1
        assert drop.drop_series_long_key() == {"skipped": "paused_after_failure"}

    def test_a_missing_short_id_the_comparison_did_not_see_keeps_the_old_columns(
        self, ready: Session, drop_error: MagicMock, mocker: MockerFixture
    ) -> None:
        change(ready, "source_short_id = NULL")
        mocker.patch.object(SeriesLongKeyRepository, "misassigned_sources", return_value=[])

        assert drop.drop_series_long_key() == {"dropped": False}

        assert has_old_columns(ready)
        assert drop_error.call_args.kwargs["alert"] is True

    def test_a_transaction_that_reads_by_the_old_columns_is_let_finish(self, ready: Session) -> None:
        assert stored_key(ready) is SeriesKey.LONG

        assert drop.drop_series_long_key() == {"dropped": False}

        assert ready.execute(text("SELECT count(data_source_id) FROM series_sample")).scalar_one() == 20
        ready.commit()
        assert drop.drop_series_long_key() == {"dropped": True}

    def test_a_downgrade_during_the_check_stops_the_drop(
        self, ready: Session, own_engine: Engine, mocker: MockerFixture
    ) -> None:
        validate = SeriesLongKeyRepository.validate_short_ids

        def validate_then_downgrade(repo: SeriesLongKeyRepository, db: Session) -> None:
            validate(repo, db)
            with Session(own_engine) as other:
                migrate(other, drop_migration.downgrade)

        mocker.patch.object(SeriesLongKeyRepository, "validate_short_ids", validate_then_downgrade)

        assert drop.drop_series_long_key() == {"dropped": False}
        assert has_old_columns(ready)
        assert SeriesLongKeyRepository().short_ids_required(ready) is None

    def test_the_check_goes_on_where_a_stopped_run_left_off(self, ready: Session, mocker: MockerFixture) -> None:
        mocker.patch.object(drop, "PAGES", 1)
        mocker.patch.object(SeriesLongKeyRepository, "pages", return_value=5)
        checked = mocker.patch.object(SeriesLongKeyRepository, "misassigned_sources", return_value=[])
        get_redis_client().set(drop._CHECKED_KEY, 3)

        drop.drop_series_long_key()

        assert [call.args[1].first for call in checked.call_args_list] == [3, 4]

    def test_a_downgrade_brings_the_old_columns_back(self, ready: Session) -> None:
        rows = text("""
            SELECT data_source_id, series_type_definition_id, recorded_at, value, user_short_id, source_short_id
            FROM series_sample ORDER BY 1, 2, 3
        """)
        before = ready.execute(rows).all()
        ready.commit()
        drop.drop_series_long_key()

        migrate(ready, drop_migration.downgrade)

        assert ready.execute(rows).all() == before
        write(ready, new_user(ready))
        assert ready.execute(text("SELECT count(data_source_id) FROM series_sample")).scalar_one() == 30
