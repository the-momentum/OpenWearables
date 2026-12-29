"""series sample drop long key

Revision ID: 5c1e7a90b3d2
Revises: 3f9a6c21d8b4

series_sample is keyed by the short ids; data_source_id and series_type_definition_id go, with the old unique index
and foreign keys. Where there are samples, a background task drops them (drop_series_long_key_task) once the samples
are rewritten, the index on the short key is there and every sample was checked. This revision only allows that; a
database without users gets the final table right here.

A data source added for a user deleted meanwhile fails its foreign key again: without the user the numbering trigger
left short_id empty, and the write failed as a NOT NULL violation, which callers take for a bug.

The downgrade brings the columns back from the short ids. That rewrites the whole table and blocks it meanwhile, so
on a large database it takes long and needs the table's size in free disk space.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "5c1e7a90b3d2"
down_revision: Union[str, None] = "3f9a6c21d8b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# A user's and a source's samples went with them by foreign key before
DELETE_SAMPLES_SQL = (
    """
    CREATE OR REPLACE FUNCTION delete_user_samples() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        PERFORM FROM data_source WHERE user_id = OLD.id ORDER BY id FOR UPDATE;
        DELETE FROM series_sample WHERE user_short_id = OLD.short_id;
        RETURN OLD;
    END $$
    """,
    """
    CREATE OR REPLACE FUNCTION delete_data_source_samples() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        DELETE FROM series_sample
        WHERE user_short_id = (SELECT short_id FROM "user" WHERE id = OLD.user_id) AND source_short_id = OLD.short_id;
        RETURN OLD;
    END $$
    """,
    """
    CREATE TRIGGER delete_samples BEFORE DELETE ON "user" FOR EACH ROW EXECUTE FUNCTION delete_user_samples()
    """,
    """
    CREATE TRIGGER delete_samples BEFORE DELETE ON data_source
    FOR EACH ROW EXECUTE FUNCTION delete_data_source_samples()
    """,
)

ASSIGN_DATA_SOURCE_SHORT_ID_SQL = """
    CREATE OR REPLACE FUNCTION assign_data_source_short_id() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        UPDATE "user" SET issued_source_short_ids = issued_source_short_ids + 1 WHERE id = NEW.user_id
        RETURNING nth_short_id(issued_source_short_ids - 1, 32767) INTO NEW.short_id;
        IF NOT FOUND THEN
            RAISE foreign_key_violation USING
                MESSAGE = 'the user of this data source does not exist',
                TABLE = 'data_source', CONSTRAINT = 'data_source_user_id_fkey';
        END IF;
        RETURN NEW;
    END $$
"""
_FORMER_ASSIGN_DATA_SOURCE_SHORT_ID_SQL = """
    CREATE OR REPLACE FUNCTION assign_data_source_short_id() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        UPDATE "user" SET issued_source_short_ids = issued_source_short_ids + 1 WHERE id = NEW.user_id
        RETURNING nth_short_id(issued_source_short_ids - 1, 32767) INTO NEW.short_id;
        RETURN NEW;
    END $$
"""

RESTORE_SQL = (
    "DROP TRIGGER delete_samples ON data_source",
    'DROP TRIGGER delete_samples ON "user"',
    "DROP FUNCTION delete_data_source_samples()",
    "DROP FUNCTION delete_user_samples()",
    """
    ALTER TABLE series_sample
        ADD COLUMN series_type_definition_id integer,
        ADD COLUMN data_source_id uuid,
        ALTER COLUMN user_short_id DROP NOT NULL,
        ALTER COLUMN source_short_id DROP NOT NULL,
        ALTER COLUMN type_short_id DROP NOT NULL
    """,
    """
    UPDATE series_sample SET data_source_id = source.id, series_type_definition_id = type_short_id
    FROM data_source source JOIN "user" owner ON owner.id = source.user_id
    WHERE series_sample.user_short_id = owner.short_id AND series_sample.source_short_id = source.short_id
    """,
    """
    ALTER TABLE series_sample
        ALTER COLUMN series_type_definition_id SET NOT NULL,
        ALTER COLUMN data_source_id SET NOT NULL,
        ADD CONSTRAINT uq_series_sample_source_type_time
            UNIQUE (data_source_id, series_type_definition_id, recorded_at),
        ADD CONSTRAINT series_sample_data_source_id_fkey
            FOREIGN KEY (data_source_id) REFERENCES data_source (id) ON DELETE CASCADE,
        ADD CONSTRAINT series_sample_series_type_definition_id_fkey
            FOREIGN KEY (series_type_definition_id) REFERENCES series_type_definition (id) ON DELETE RESTRICT
    """,
    """
    CREATE FUNCTION restamp_series_sample_short_ids() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        SELECT u.short_id, d.short_id INTO NEW.user_short_id, NEW.source_short_id
        FROM data_source d JOIN "user" u ON u.id = d.user_id WHERE d.id = NEW.data_source_id;
        NEW.type_short_id := NEW.series_type_definition_id;
        RETURN NEW;
    END $$
    """,
    """
    CREATE TRIGGER restamp_short_ids BEFORE UPDATE OF data_source_id, series_type_definition_id ON series_sample
    FOR EACH ROW EXECUTE FUNCTION restamp_series_sample_short_ids()
    """,
    """
    CREATE TRIGGER fill_short_ids BEFORE INSERT ON series_sample
    FOR EACH ROW WHEN (NEW.user_short_id IS NULL) EXECUTE FUNCTION restamp_series_sample_short_ids()
    """,
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(ASSIGN_DATA_SOURCE_SHORT_ID_SQL)
    # Not now(), which is when the first of the pending revisions began
    op.execute(
        "INSERT INTO data_migration (name, created_at) VALUES ('series_long_key:drop_enabled', clock_timestamp())"
    )
    if op.get_bind().execute(sa.text('SELECT EXISTS (SELECT FROM "user")')).scalar():
        return
    op.execute("DROP TRIGGER fill_short_ids ON series_sample")
    op.execute("DROP TRIGGER restamp_short_ids ON series_sample")
    op.execute("DROP FUNCTION restamp_series_sample_short_ids()")
    op.drop_column("series_sample", "data_source_id")
    op.drop_column("series_sample", "series_type_definition_id")
    for column in ("user_short_id", "source_short_id", "type_short_id"):
        op.alter_column("series_sample", column, nullable=False)
    # An interrupted build of the background task leaves an invalid one
    op.execute("DROP INDEX IF EXISTS uq_series_sample_short_key")
    op.create_index(
        "uq_series_sample_short_key",
        "series_sample",
        ["user_short_id", "source_short_id", "type_short_id", "recorded_at"],
        unique=True,
    )
    for statement in DELETE_SAMPLES_SQL:
        op.execute(statement)
    op.execute("""
        INSERT INTO data_migration (name, created_at)
        VALUES ('series_short_ids', clock_timestamp()), ('series_short_key', clock_timestamp())
        ON CONFLICT (name) DO NOTHING
    """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(_FORMER_ASSIGN_DATA_SOURCE_SHORT_ID_SQL)
    # Before the look at the columns: a task dropping the columns right now holds this row until they are gone
    op.execute("DELETE FROM data_migration WHERE name = 'series_long_key:drop_enabled'")
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("series_sample")}
    if "data_source_id" in columns:
        op.execute("ALTER TABLE series_sample DROP CONSTRAINT IF EXISTS ck_series_sample_short_ids")
        return
    for statement in RESTORE_SQL:
        op.execute(statement)
