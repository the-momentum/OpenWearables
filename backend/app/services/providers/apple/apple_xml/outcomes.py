from collections import Counter
from collections.abc import Sequence
from datetime import datetime

from app.repositories.data_point_series_repository import WriteCounts
from app.schemas.model_crud.activities import EventRecordCreate
from app.schemas.providers.apple.apple_xml import XMLParseStats
from app.schemas.providers.mobile_sdk import SleepRecord
from app.schemas.sync_status import DataTypeKind, DataTypeOutcome, SyncStatus


def _format_reasons(reasons: Counter[str]) -> str | None:
    return ", ".join(f"{reason}: {count}" for reason, count in reasons.most_common(3)) or None


def _outcome_status(written: int, skipped: int) -> SyncStatus:
    match (bool(written), bool(skipped)):
        case (False, _):
            return SyncStatus.FAILED
        case (_, True):
            return SyncStatus.PARTIAL
        case _:
            return SyncStatus.SUCCESS


def record_series_chunk(stats: XMLParseStats, counts: object) -> None:
    """Fold a bulk-upsert WriteCounts result into the running XML parse stats."""
    if not isinstance(counts, WriteCounts):
        return
    for series_type, type_counts in counts.by_type.items():
        stats.record_series_written(
            series_type,
            inserted=type_counts.inserted,
            updated=type_counts.updated,
            covered_start=type_counts.covered_start,
            covered_end=type_counts.covered_end,
        )


def record_workout_saved(stats: XMLParseStats, record: EventRecordCreate) -> None:
    """Record one saved workout and widen the workout written span."""
    start = getattr(record, "start_datetime", None)
    end = getattr(record, "end_datetime", None)
    if isinstance(start, datetime):
        stats.record_workout_saved(start, end if isinstance(end, datetime) else None)
    else:
        stats.workouts_saved = (stats.workouts_saved or 0) + 1


def record_sleep_chunk_saved(stats: XMLParseStats, segments: Sequence[SleepRecord]) -> None:
    """Record saved sleep segments and widen the sleep written span."""
    for segment in segments:
        start = getattr(segment, "startDate", None)
        end = getattr(segment, "endDate", None)
        if isinstance(start, datetime):
            stats.record_sleep_saved(start, end if isinstance(end, datetime) else None)
        else:
            stats.sleep_saved = (stats.sleep_saved or 0) + 1


def build_xml_outcomes(stats: XMLParseStats) -> list[DataTypeOutcome]:
    """Build per-data-type outcomes (with written spans) for an Apple Health XML import.

    Series records are reported per canonical series type with ``DataTypeKind.SERIES``
    when the write path produced per-type counts/spans (matching cloud 24/7 and SDK
    syncs), falling back to a ``records`` ``TASK`` outcome if only collection-level
    counts or unmapped parse errors were recorded. Workouts and sleep are reported as
    ``DataTypeKind.EVENT`` with their min/max written timestamps.
    """
    outcomes: list[DataTypeOutcome] = []

    if stats.series:
        for series_type, metric in stats.series.items():
            written = metric.inserted + metric.updated
            if not written and not metric.skipped:
                continue
            native_types = stats.series_native_types.get(series_type, set())
            native_type = next(iter(native_types)) if len(native_types) == 1 else None
            outcomes.append(
                DataTypeOutcome(
                    data_type=series_type,
                    kind=DataTypeKind.SERIES,
                    native_type=native_type,
                    status=_outcome_status(written, metric.skipped),
                    items_inserted=metric.inserted,
                    items_updated=metric.updated,
                    reported_records=written,
                    covered_start=metric.written_start,
                    covered_end=metric.written_end,
                    error=_format_reasons(metric.reasons),
                )
            )
        if stats.unmapped_record_skips:
            outcomes.append(
                DataTypeOutcome(
                    data_type="records",
                    kind=DataTypeKind.TASK,
                    native_type="records",
                    status=SyncStatus.FAILED,
                    reported_records=0,
                    error=_format_reasons(stats.unmapped_record_skips),
                )
            )
    elif stats.records.processed or stats.records.skipped:
        outcomes.append(
            DataTypeOutcome(
                data_type="records",
                kind=DataTypeKind.TASK,
                native_type="records",
                status=_outcome_status(stats.records.processed, stats.records.skipped),
                reported_records=stats.records.processed,
                covered_start=stats.records.written_start,
                covered_end=stats.records.written_end,
                error=_format_reasons(stats.records.reasons),
            )
        )

    workouts_written = stats.workouts_saved if stats.workouts_saved is not None else stats.workouts.processed
    if workouts_written or stats.workouts.skipped:
        outcomes.append(
            DataTypeOutcome(
                data_type="workouts",
                kind=DataTypeKind.EVENT,
                native_type="workouts",
                status=_outcome_status(workouts_written, stats.workouts.skipped),
                items_inserted=workouts_written,
                reported_records=workouts_written,
                covered_start=stats.workouts.written_start,
                covered_end=stats.workouts.written_end,
                error=_format_reasons(stats.workouts.reasons),
            )
        )

    sleep_written = stats.sleep_saved if stats.sleep_saved is not None else stats.sleep.processed
    if sleep_written or stats.sleep.skipped:
        outcomes.append(
            DataTypeOutcome(
                data_type="sleep",
                kind=DataTypeKind.EVENT,
                native_type="sleep",
                status=_outcome_status(sleep_written, stats.sleep.skipped),
                items_inserted=sleep_written,
                reported_records=sleep_written,
                covered_start=stats.sleep.written_start,
                covered_end=stats.sleep.written_end,
                error=_format_reasons(stats.sleep.reasons),
            )
        )

    return outcomes
