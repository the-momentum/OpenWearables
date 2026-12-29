from typing import NamedTuple
from uuid import UUID

from sqlalchemy import text

from app.database import DbSession

_CHECK = "ck_series_sample_short_ids"

_COLUMNS_EXIST = text("""
    SELECT EXISTS (
        SELECT FROM pg_attribute WHERE attrelid = to_regclass('series_sample') AND attname = 'data_source_id'
    )
""")
_PAGES = text("SELECT pg_relation_size('series_sample') / current_setting('block_size')::bigint")

# A range of the table's pages, read in the order they are stored.
_MISASSIGNED = text("""
    SELECT DISTINCT sample.data_source_id
    FROM series_sample sample
    LEFT JOIN data_source source ON source.id = sample.data_source_id
    LEFT JOIN "user" owner ON owner.id = source.user_id
    WHERE sample.ctid >= CAST(:first AS tid) AND sample.ctid < CAST(:end AS tid)
        AND (sample.user_short_id, sample.source_short_id, sample.type_short_id)
            IS DISTINCT FROM (owner.short_id, source.short_id, sample.series_type_definition_id)
    LIMIT :limit
""")

_CHECK_STATE = text("SELECT convalidated FROM pg_constraint WHERE conname = :name")
_ADD_CHECK = text(f"""
    ALTER TABLE series_sample ADD CONSTRAINT {_CHECK}
    CHECK (user_short_id IS NOT NULL AND source_short_id IS NOT NULL AND type_short_id IS NOT NULL) NOT VALID
""")
_VALIDATE_CHECK = text(f"ALTER TABLE series_sample VALIDATE CONSTRAINT {_CHECK}")

# Everyone who starts meanwhile waits behind this, so it gives up soon.
_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '500ms'"
# Waits only for data_source, which a transaction locks before series_sample (see the lookup in series_key): once
# those are through, the others are free. NOWAIT, since waiting while holding a lock could deadlock with a sync.
_LOCK_TABLES = (
    _LOCK_TIMEOUT,
    "LOCK TABLE data_source IN ACCESS EXCLUSIVE MODE",
    "LOCK TABLE series_sample, series_type_definition IN ACCESS EXCLUSIVE MODE NOWAIT",
    'LOCK TABLE "user" IN SHARE ROW EXCLUSIVE MODE NOWAIT',
)
# Migration 5c1e7a90b3d2 does the same to an empty database. NOT NULL costs no scan with the validated check there.
_DROP = (
    "DROP TRIGGER fill_short_ids ON series_sample",
    "DROP TRIGGER restamp_short_ids ON series_sample",
    "DROP FUNCTION restamp_series_sample_short_ids()",
    """
    ALTER TABLE series_sample
        DROP COLUMN data_source_id,
        DROP COLUMN series_type_definition_id,
        ALTER COLUMN user_short_id SET NOT NULL,
        ALTER COLUMN source_short_id SET NOT NULL,
        ALTER COLUMN type_short_id SET NOT NULL
    """,
    f"ALTER TABLE series_sample DROP CONSTRAINT {_CHECK}",
    """
    CREATE FUNCTION delete_user_samples() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        PERFORM FROM data_source WHERE user_id = OLD.id ORDER BY id FOR UPDATE;
        DELETE FROM series_sample WHERE user_short_id = OLD.short_id;
        RETURN OLD;
    END $$
    """,
    """
    CREATE FUNCTION delete_data_source_samples() RETURNS trigger LANGUAGE plpgsql AS $$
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


class PageRange(NamedTuple):
    first: int
    end: int


class SeriesLongKeyRepository:
    """The columns ``series_sample`` was keyed by before the short ids, and what depends on them."""

    def columns_exist(self, db: DbSession) -> bool:
        return db.execute(_COLUMNS_EXIST).scalar_one()

    def pages(self, db: DbSession) -> int:
        return db.execute(_PAGES).scalar_one()

    def misassigned_sources(self, db: DbSession, pages: PageRange, limit: int) -> list[UUID]:
        """Sources with a sample on these pages whose short ids don't name its user, source and type."""
        params = {"first": f"({pages.first},0)", "end": f"({pages.end},0)", "limit": limit}
        return list(db.execute(_MISASSIGNED, params).scalars())

    def short_ids_required(self, db: DbSession) -> bool | None:
        """Whether every sample is known to have its short ids; None before ``require_short_ids``."""
        return db.execute(_CHECK_STATE, {"name": _CHECK}).scalar_one_or_none()

    def require_short_ids(self, db: DbSession) -> None:
        """Refuse new samples without short ids. Fails when the table stays in use; the caller commits."""
        db.execute(text(_LOCK_TIMEOUT))
        db.execute(_ADD_CHECK)

    def validate_short_ids(self, db: DbSession) -> None:
        """Read the whole table for samples without short ids, without blocking writes; fails when there are any."""
        db.execute(_VALIDATE_CHECK)

    def drop_columns(self, db: DbSession) -> None:
        """Drop the old columns, and with them the old unique index and foreign keys, and let triggers delete a
        user's or source's samples from now on. Changes the catalog only. Fails when the tables stay in use; the
        caller commits."""
        for statement in (*_LOCK_TABLES, *_DROP):
            db.execute(text(statement))
