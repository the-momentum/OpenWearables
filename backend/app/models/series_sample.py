from datetime import datetime

from sqlalchemy import Index
from sqlalchemy.orm import Mapped

from app.database import BaseDbModel
from app.mappings import numeric_unbounded, smallint, str_10


class SeriesSample(BaseDbModel):
    """Unified time-series data points for device metrics (heart rate, steps, energy, etc.).

    The short ids are the ``short_id`` of the user and of the data source, and the series type's id. They have no
    foreign keys, which would cost a lookup per sample: the series merge locks the sources it writes to, and triggers
    on ``user`` and ``data_source`` delete the samples.
    """

    __tablename__ = "series_sample"
    __table_args__ = (
        Index(
            "uq_series_sample_short_key",
            "user_short_id",
            "source_short_id",
            "type_short_id",
            "recorded_at",
            unique=True,
        ),
    )
    # No primary key in the table: the unique key identifies a row, the ORM maps it as one.
    __mapper_args__ = {"primary_key": ("user_short_id", "source_short_id", "type_short_id", "recorded_at")}

    recorded_at: Mapped[datetime]
    zone_offset: Mapped[str_10 | None]
    window_seconds: Mapped[int | None]
    value: Mapped[numeric_unbounded]
    user_short_id: Mapped[int]
    source_short_id: Mapped[smallint]
    type_short_id: Mapped[smallint]
    created_at = None  # ty: ignore[invalid-assignment]
