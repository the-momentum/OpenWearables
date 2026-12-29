from typing import cast
from uuid import UUID

from sqlalchemy import CursorResult, text

from app.database import DbSession

SHORT_KEY_INDEX = "uq_series_sample_short_key"
# The data_migration row that says the index is ready
SHORT_KEY_READY = "series_short_key"

_VALID = text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:index)")
_DROP = text(f"DROP INDEX CONCURRENTLY IF EXISTS {SHORT_KEY_INDEX}")
_CREATE = text(f"""
    CREATE UNIQUE INDEX CONCURRENTLY {SHORT_KEY_INDEX}
    ON series_sample (user_short_id, source_short_id, type_short_id, recorded_at)
""")
_HAS_EMPTY = text("SELECT EXISTS (SELECT FROM series_sample WHERE user_short_id IS NULL)")
_SIZE = text("SELECT pg_relation_size(to_regclass(:index))")

# Found through the new index, so looking for them costs nothing when there are none.
_FILL_EMPTY = text("""
    WITH batch AS (
        SELECT ctid FROM series_sample WHERE user_short_id IS NULL
        ORDER BY data_source_id, series_type_definition_id, recorded_at LIMIT :limit FOR UPDATE
    )
    UPDATE series_sample
    SET user_short_id = owner.short_id, source_short_id = source.short_id, type_short_id = series_type_definition_id
    FROM data_source source JOIN "user" owner ON owner.id = source.user_id
    WHERE series_sample.ctid = ANY(ARRAY(SELECT ctid FROM batch)) AND series_sample.user_short_id IS NULL
        AND source.id = series_sample.data_source_id
""")

# The oldest and newest sample of every type of a source, read off the old unique index. Empty short ids are filled
# after the build.
_MISASSIGNED = text("""
    SELECT DISTINCT source.id
    FROM data_source source
    JOIN "user" owner ON owner.id = source.user_id
    CROSS JOIN series_type_definition type
    CROSS JOIN LATERAL (
        (SELECT user_short_id, source_short_id, type_short_id FROM series_sample
         WHERE data_source_id = source.id AND series_type_definition_id = type.id
         ORDER BY recorded_at LIMIT 1)
        UNION ALL
        (SELECT user_short_id, source_short_id, type_short_id FROM series_sample
         WHERE data_source_id = source.id AND series_type_definition_id = type.id
         ORDER BY recorded_at DESC LIMIT 1)
    ) sample
    WHERE sample.user_short_id IS NOT NULL AND (sample.user_short_id, sample.source_short_id, sample.type_short_id)
        IS DISTINCT FROM (owner.short_id, source.short_id, type.id)
    LIMIT :limit
""")


class SeriesShortKeyRepository:
    """The unique index on the short key. Its DDL runs concurrently, so the session has to be in autocommit."""

    def build_index(self, db: DbSession) -> bool:
        """Build the index unless a valid one is there; an interrupted build leaves an invalid one, which is replaced.
        True if it was built."""
        valid = db.execute(_VALID, {"index": SHORT_KEY_INDEX}).scalar_one_or_none()
        if valid:
            return False
        if valid is not None:
            self.drop_index(db)
        db.execute(_CREATE)
        return True

    def drop_index(self, db: DbSession) -> None:
        db.execute(_DROP)

    def index_bytes(self, db: DbSession) -> int:
        return db.execute(_SIZE, {"index": SHORT_KEY_INDEX}).scalar_one()

    def analyze(self, db: DbSession) -> None:
        db.execute(text("ANALYZE series_sample"))

    def has_empty(self, db: DbSession) -> bool:
        return db.execute(_HAS_EMPTY).scalar_one()

    def fill_empty(self, db: DbSession, limit: int) -> int:
        """Fill the short ids of up to ``limit`` samples that have none. Returns how many it filled."""
        return cast(CursorResult, db.execute(_FILL_EMPTY, {"limit": limit})).rowcount

    def misassigned_sources(self, db: DbSession, limit: int) -> list[UUID]:
        """Sources with a sample carrying another user's, source's or type's short id, among a few samples of each."""
        return list(db.execute(_MISASSIGNED, {"limit": limit}).scalars())
