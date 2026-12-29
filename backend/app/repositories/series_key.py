from enum import Enum
from typing import LiteralString
from uuid import UUID

from sqlalchemy import ColumnElement, Integer, Uuid, and_, column, select, text
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.elements import ColumnClause
from sqlalchemy.types import TypeEngine

from app.database import DbSession
from app.models import DataSource, SeriesSample, User
from app.repositories.series_short_key_repository import SHORT_KEY_INDEX, SHORT_KEY_READY

# Naming the tables locks them until the transaction ends, so the old columns can't be dropped under the answer; in
# this order, as every sync does, so the drop can wait for them without a deadlock.
_STATE = text("""
    SELECT EXISTS (SELECT FROM data_migration WHERE name = :marker)
            AND EXISTS (SELECT FROM pg_index WHERE indexrelid = to_regclass(:index) AND indisvalid),
        EXISTS (SELECT FROM pg_attribute WHERE attrelid = to_regclass('series_sample') AND attname = 'data_source_id'),
        (SELECT count(*) FROM (SELECT FROM data_source, series_sample LIMIT 0) locked)
""")
_CACHED = "series_key"


def _old_column[T](name: str, type_: TypeEngine[T]) -> ColumnClause[T]:
    """A column of ``series_sample`` the model no longer has."""
    old = column(name, type_)
    old.table = SeriesSample.__table__
    return old


# TODO: Remove with SeriesKey.LONG once every instance has dropped them (drop_series_long_key_task).
_data_source_id = _old_column("data_source_id", Uuid())
_series_type_definition_id = _old_column("series_type_definition_id", Integer())


class SeriesKey(Enum):
    """The columns a sample is found by: the long unique key, or the short one once its index is ready.

    The ``_sql`` methods return the same conditions for raw SQL, given the aliases or expressions to use.
    """

    LONG = "long"
    SHORT = "short"

    @property
    def type_id(self) -> ColumnClause[int] | InstrumentedAttribute[int]:
        return _series_type_definition_id if self is SeriesKey.LONG else SeriesSample.type_short_id

    def of_source(self) -> ColumnElement[bool]:
        """The sample belongs to the query's ``DataSource`` row."""
        if self is SeriesKey.LONG:
            return _data_source_id == DataSource.id
        owner = select(User.short_id).where(User.id == DataSource.user_id).correlate(DataSource).scalar_subquery()
        return and_(SeriesSample.source_short_id == DataSource.short_id, SeriesSample.user_short_id == owner)

    def of_source_and_user(self) -> ColumnElement[bool]:
        """Like ``of_source``, for a query over the whole table that also joins the source's ``User``: it lets the
        planner read the table once instead of looking up every source."""
        if self is SeriesKey.LONG:
            return _data_source_id == DataSource.id
        return and_(SeriesSample.source_short_id == DataSource.short_id, SeriesSample.user_short_id == User.short_id)

    def of_source_id(self, source_id: UUID | ColumnElement[UUID]) -> ColumnElement[bool]:
        if self is SeriesKey.LONG:
            return _data_source_id == source_id
        source = select(DataSource.short_id).where(DataSource.id == source_id)
        owner = select(User.short_id).join(DataSource, DataSource.user_id == User.id).where(DataSource.id == source_id)
        return and_(
            SeriesSample.source_short_id == source.correlate_except(DataSource).scalar_subquery(),
            SeriesSample.user_short_id == owner.correlate_except(DataSource, User).scalar_subquery(),
        )

    @property
    def type_column(self) -> LiteralString:
        return "series_type_definition_id" if self is SeriesKey.LONG else "type_short_id"

    def type_sql(self, sample: LiteralString) -> LiteralString:
        return f"{sample}.{self.type_column}"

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

    def same_source_sql(self, sample: LiteralString, other: LiteralString) -> LiteralString:
        """Both samples belong to one source."""
        if self is SeriesKey.LONG:
            return f"{sample}.data_source_id = {other}.data_source_id"
        return (
            f"({sample}.user_short_id = {other}.user_short_id AND {sample}.source_short_id = {other}.source_short_id)"
        )

    @property
    def unique_columns_sql(self) -> LiteralString:
        if self is SeriesKey.LONG:
            return "data_source_id, series_type_definition_id, recorded_at"
        return "user_short_id, source_short_id, type_short_id, recorded_at"


def series_key(db: DbSession) -> SeriesKey:
    """The key to find samples by in this transaction."""
    return _state(db)[0]


def stored_key(db: DbSession) -> SeriesKey:
    """The key whose columns say which source and type a sample belongs to: the long one as long as its columns are
    there. A statement that writes them, or moves a sample to another source or type, sets these."""
    return SeriesKey.LONG if _state(db)[1] else SeriesKey.SHORT


def _state(db: DbSession) -> tuple[SeriesKey, bool]:
    """The key to find samples by and whether the old columns are there, looked up once in each transaction."""
    transaction, state = db.info.get(_CACHED, (None, None))
    if state is None or transaction is not db.get_transaction():
        ready, old_columns, _ = db.execute(_STATE, {"marker": SHORT_KEY_READY, "index": SHORT_KEY_INDEX}).one()
        state = (SeriesKey.SHORT if ready else SeriesKey.LONG, old_columns)
        db.info[_CACHED] = (db.get_transaction(), state)
    return state
