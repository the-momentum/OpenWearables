from enum import Enum
from typing import LiteralString
from uuid import UUID

from sqlalchemy import ColumnElement, and_, delete, select, text
from sqlalchemy.orm import InstrumentedAttribute

from app.database import DbSession
from app.models import DataSource, SeriesSample, User
from app.repositories.series_short_key_repository import SHORT_KEY_INDEX, SHORT_KEY_READY

_READY = text("""
    SELECT EXISTS (SELECT FROM data_migration WHERE name = :marker)
        AND EXISTS (SELECT FROM pg_index WHERE indexrelid = to_regclass(:index) AND indisvalid)
""")
_CACHED = "series_key"


class SeriesKey(Enum):
    """The columns a sample is found by: the long unique key, or the short one once its index is ready.

    The ``_sql`` methods return the same conditions for raw SQL, given the aliases or expressions to use.
    """

    LONG = "long"
    SHORT = "short"

    @property
    def type_id(self) -> InstrumentedAttribute:
        return SeriesSample.series_type_definition_id if self is SeriesKey.LONG else SeriesSample.type_short_id

    def of_source(self) -> ColumnElement[bool]:
        """The sample belongs to the query's ``DataSource`` row."""
        if self is SeriesKey.LONG:
            return SeriesSample.data_source_id == DataSource.id
        owner = select(User.short_id).where(User.id == DataSource.user_id).correlate(DataSource).scalar_subquery()
        return and_(SeriesSample.source_short_id == DataSource.short_id, SeriesSample.user_short_id == owner)

    def of_source_and_user(self) -> ColumnElement[bool]:
        """Like ``of_source``, for a query over the whole table that also joins the source's ``User``: it lets the
        planner read the table once instead of looking up every source."""
        if self is SeriesKey.LONG:
            return SeriesSample.data_source_id == DataSource.id
        return and_(SeriesSample.source_short_id == DataSource.short_id, SeriesSample.user_short_id == User.short_id)

    def of_source_id(self, source_id: UUID | ColumnElement[UUID]) -> ColumnElement[bool]:
        if self is SeriesKey.LONG:
            return SeriesSample.data_source_id == source_id
        source = select(DataSource.short_id).where(DataSource.id == source_id)
        owner = select(User.short_id).join(DataSource, DataSource.user_id == User.id).where(DataSource.id == source_id)
        return and_(
            SeriesSample.source_short_id == source.correlate_except(DataSource).scalar_subquery(),
            SeriesSample.user_short_id == owner.correlate_except(DataSource, User).scalar_subquery(),
        )

    def type_sql(self, sample: LiteralString) -> LiteralString:
        return f"{sample}.series_type_definition_id" if self is SeriesKey.LONG else f"{sample}.type_short_id"

    def every_type_sql(self, sample: LiteralString) -> LiteralString:
        """Every series type, spelled out: with it the unique index bounds a source's time range on PostgreSQL 17,
        which cannot skip over the type and would otherwise read the source's whole history."""
        return f"{self.type_sql(sample)} = ANY(ARRAY(SELECT id FROM series_type_definition))"

    def of_source_sql(self, sample: LiteralString, source: LiteralString) -> LiteralString:
        """The sample belongs to ``source``, a row with a data source's id, user_id and short_id."""
        if self is SeriesKey.LONG:
            return f"{sample}.data_source_id = {source}.id"
        return (
            f"({sample}.source_short_id = {source}.short_id"
            f' AND {sample}.user_short_id = (SELECT short_id FROM "user" WHERE id = {source}.user_id))'
        )

    def of_source_and_user_sql(
        self, sample: LiteralString, source: LiteralString, user: LiteralString
    ) -> LiteralString:
        if self is SeriesKey.LONG:
            return f"{sample}.data_source_id = {source}.id"
        return f"({sample}.source_short_id = {source}.short_id AND {sample}.user_short_id = {user}.short_id)"

    def of_source_id_sql(self, sample: LiteralString, source_id: LiteralString) -> LiteralString:
        if self is SeriesKey.LONG:
            return f"{sample}.data_source_id = {source_id}"
        return (
            f"({sample}.source_short_id = (SELECT short_id FROM data_source WHERE id = {source_id})"
            f' AND {sample}.user_short_id = (SELECT owner.short_id FROM "user" owner'
            f" JOIN data_source owned ON owned.user_id = owner.id WHERE owned.id = {source_id}))"
        )

    @property
    def unique_columns_sql(self) -> LiteralString:
        if self is SeriesKey.LONG:
            return "data_source_id, series_type_definition_id, recorded_at"
        return "user_short_id, source_short_id, type_short_id, recorded_at"


def series_key(db: DbSession) -> SeriesKey:
    """The key to use in this transaction, looked up once in each."""
    transaction, key = db.info.get(_CACHED, (None, None))
    if key is None or transaction is not db.get_transaction():
        ready = db.execute(_READY, {"marker": SHORT_KEY_READY, "index": SHORT_KEY_INDEX}).scalar_one()
        key = SeriesKey.SHORT if ready else SeriesKey.LONG
        db.info[_CACHED] = (db.get_transaction(), key)
    return key


def delete_samples_of(db: DbSession, *sources: ColumnElement[bool]) -> None:
    """Delete the samples of the matching data sources, which the caller is about to delete. The sources are locked
    first, in the order a cascade would lock them, so a sync writing to one can't deadlock with this."""
    db.execute(select(DataSource.id).where(*sources).order_by(DataSource.id).with_for_update())
    statement = delete(SeriesSample).where(series_key(db).of_source(), *sources)
    db.execute(statement.execution_options(synchronize_session=False))
