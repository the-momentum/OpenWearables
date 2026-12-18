from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

from app.utils.dates import as_utc


@dataclass
class ParseMetric:
    processed: int = 0
    skipped: int = 0
    reasons: Counter[str] = field(default_factory=Counter)
    written_start: datetime | None = None
    written_end: datetime | None = None

    def mark_processed(self) -> None:
        self.processed += 1

    def skip(self, reason: str) -> None:
        self.skipped += 1
        self.reasons[reason] += 1

    def widen_span(self, start: datetime, end: datetime | None = None) -> None:
        start_utc = as_utc(start)
        end_utc = as_utc(end) if end is not None else start_utc
        if end_utc < start_utc:
            start_utc, end_utc = end_utc, start_utc
        if self.written_start is None or start_utc < self.written_start:
            self.written_start = start_utc
        if self.written_end is None or end_utc > self.written_end:
            self.written_end = end_utc


@dataclass
class SeriesWriteMetric:
    """Per-series-type write counts, skip reasons, and written span for an XML import."""

    inserted: int = 0
    updated: int = 0
    skipped: int = 0
    reasons: Counter[str] = field(default_factory=Counter)
    written_start: datetime | None = None
    written_end: datetime | None = None

    def record_written(
        self,
        *,
        inserted: int,
        updated: int,
        covered_start: datetime,
        covered_end: datetime,
    ) -> None:
        self.inserted += inserted
        self.updated += updated
        start_utc = as_utc(covered_start)
        end_utc = as_utc(covered_end)
        if end_utc < start_utc:
            start_utc, end_utc = end_utc, start_utc
        if self.written_start is None or start_utc < self.written_start:
            self.written_start = start_utc
        if self.written_end is None or end_utc > self.written_end:
            self.written_end = end_utc

    def skip(self, reason: str) -> None:
        self.skipped += 1
        self.reasons[reason] += 1


@dataclass
class XMLParseStats:
    """Statistics for XML parsing progress, written spans, and errors."""

    records: ParseMetric = field(default_factory=ParseMetric)
    workouts: ParseMetric = field(default_factory=ParseMetric)
    sleep: ParseMetric = field(default_factory=ParseMetric)
    series: dict[str, SeriesWriteMetric] = field(default_factory=dict)
    series_native_types: dict[str, set[str]] = field(default_factory=dict)
    unmapped_record_skips: Counter[str] = field(default_factory=Counter)
    workouts_saved: int | None = None
    sleep_saved: int | None = None

    def record_series_native_type(self, series_type: str, native_type: str | None) -> None:
        if native_type:
            self.series_native_types.setdefault(series_type, set()).add(native_type)

    def skip_record(
        self,
        reason: str,
        series_type: str | None = None,
        native_type: str | None = None,
    ) -> None:
        self.records.skip(reason)
        if series_type is not None:
            self.series.setdefault(series_type, SeriesWriteMetric()).skip(reason)
            self.record_series_native_type(series_type, native_type)
        else:
            self.unmapped_record_skips[reason] += 1

    def record_series_written(
        self,
        series_type: str,
        *,
        inserted: int,
        updated: int,
        covered_start: datetime,
        covered_end: datetime,
    ) -> None:
        self.series.setdefault(series_type, SeriesWriteMetric()).record_written(
            inserted=inserted,
            updated=updated,
            covered_start=covered_start,
            covered_end=covered_end,
        )
        self.records.widen_span(covered_start, covered_end)

    def record_workout_saved(self, start: datetime, end: datetime | None = None) -> None:
        self.workouts_saved = (self.workouts_saved or 0) + 1
        self.workouts.widen_span(start, end)

    def record_sleep_saved(self, start: datetime, end: datetime | None = None) -> None:
        self.sleep_saved = (self.sleep_saved or 0) + 1
        self.sleep.widen_span(start, end)

    def total_items_processed(self) -> int:
        return self.records.processed + self.workouts.processed + self.sleep.processed

    def any_skipped(self) -> bool:
        return self.records.skipped > 0 or self.workouts.skipped > 0 or self.sleep.skipped > 0

    def get_skip_summary(self) -> dict[str, str]:
        record_reasons = ", ".join(f"{reason}: {count}" for reason, count in sorted(self.records.reasons.items()))
        workout_reasons = ", ".join(f"{reason}: {count}" for reason, count in sorted(self.workouts.reasons.items()))
        sleep_reasons = ", ".join(f"{reason}: {count}" for reason, count in sorted(self.sleep.reasons.items()))
        return {"records": record_reasons, "workouts": workout_reasons, "sleep": sleep_reasons}
