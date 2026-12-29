from enum import Enum
from uuid import UUID

from sqlalchemy import Connection, select, text
from sqlalchemy.orm import Session

from app.models import DataSource, SeriesSample
from app.repositories.series_key import SeriesKey
from app.repositories.series_long_key_repository import SeriesLongKeyRepository
from app.repositories.series_short_key_repository import SHORT_KEY_INDEX, SHORT_KEY_READY
from tests.utils.migrations import load_migration

drop_migration = load_migration("2026_12_30_1200-5c1e7a90b3d2_series_sample_drop_long_key.py")

# The tests insert samples by the model, which has no old columns to fill
_FILL_OLD_COLUMNS = (
    """
    CREATE FUNCTION fill_old_columns() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        SELECT d.id INTO NEW.data_source_id FROM data_source d JOIN "user" u ON u.id = d.user_id
        WHERE u.short_id = NEW.user_short_id AND d.short_id = NEW.source_short_id;
        NEW.series_type_definition_id := NEW.type_short_id;
        RETURN NEW;
    END $$
    """,
    """
    CREATE TRIGGER fill_old_columns BEFORE INSERT ON series_sample
    FOR EACH ROW WHEN (NEW.data_source_id IS NULL) EXECUTE FUNCTION fill_old_columns()
    """,
)


class SeriesTable(Enum):
    """What ``series_sample`` goes through after the upgrade; a new database starts with SHORT."""

    LONG = "the old columns and their index"
    BOTH = "the index on the short key too"
    SHORT = "the old columns gone"


def turn_back(db: Session | Connection, table: SeriesTable) -> None:
    """Take the table from its final state, or between the two others, to an earlier one."""
    if table is SeriesTable.SHORT:
        return
    if not db.execute(text("SELECT to_regproc('fill_old_columns') IS NOT NULL")).scalar_one():
        for statement in (*drop_migration.RESTORE_SQL, *_FILL_OLD_COLUMNS):
            db.execute(text(statement))
    if table is SeriesTable.LONG:
        db.execute(text("DELETE FROM data_migration WHERE name = :name"), {"name": SHORT_KEY_READY})
        db.execute(text(f"DROP INDEX IF EXISTS {SHORT_KEY_INDEX}"))
    else:
        db.execute(
            text(
                f"CREATE UNIQUE INDEX IF NOT EXISTS {SHORT_KEY_INDEX}"
                " ON series_sample (user_short_id, source_short_id, type_short_id, recorded_at)"
            )
        )
        db.execute(
            text("INSERT INTO data_migration (name, created_at) VALUES (:name, now()) ON CONFLICT (name) DO NOTHING"),
            {"name": SHORT_KEY_READY},
        )
    db.commit()


def has_old_columns(db: Session) -> bool:
    return SeriesLongKeyRepository().columns_exist(db)


def source_ids(db: Session) -> list[UUID]:
    """The data source of every stored sample."""
    statement = select(DataSource.id).select_from(SeriesSample).join(DataSource, SeriesKey.SHORT.of_source())
    return list(db.scalars(statement.order_by(DataSource.id)))
