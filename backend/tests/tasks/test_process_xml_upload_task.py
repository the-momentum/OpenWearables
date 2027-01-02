"""
Tests for process_xml_upload Celery task.

Tests how the task stores the uploaded XML before importing it.
"""

import os
import tempfile
import threading
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from app.config import settings
from app.integrations.celery.tasks.process_xml_upload_task import process_xml_upload
from app.repositories.data_point_series_repository import TypeCounts, WriteCounts
from app.schemas.providers.apple.apple_xml import XMLParseStats
from app.schemas.sync_status import DataTypeKind, DataTypeOutcome, SyncScope, SyncStatus
from app.schemas.webhooks.event_types import WebhookEventType
from app.services.providers.apple.apple_xml.outcomes import build_xml_outcomes, record_series_chunk
from tests.factories import UserFactory

_TASK = "app.integrations.celery.tasks.process_xml_upload_task"


class _InlineThread:
    """Run sync webhook dispatch inline so assertions do not race the daemon thread."""

    def __init__(
        self,
        target: Callable[..., None],
        args: tuple[object, ...] = (),
        kwargs: dict[str, object] | None = None,
        **_ignored: object,
    ) -> None:
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self) -> None:
        self._target(*self._args, **self._kwargs)


_SAMPLE_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<HealthData locale="en_US">
  <Record type="HKQuantityTypeIdentifierHeartRate" sourceName="Apple Watch" unit="count/min"
          startDate="2026-01-10 08:00:00 +0000" endDate="2026-01-10 08:00:00 +0000" value="62"/>
  <Record type="HKQuantityTypeIdentifierHeartRate" sourceName="Apple Watch" unit="count/min"
          startDate="2026-01-15 18:30:00 +0000" endDate="2026-01-15 18:30:00 +0000" value="78"/>
  <Record type="HKQuantityTypeIdentifierStepCount" sourceName="iPhone" unit="count"
          startDate="2026-01-12 09:00:00 +0000" endDate="2026-01-12 09:05:00 +0000" value="250"/>
  <Record type="HKCategoryTypeIdentifierSleepAnalysis" sourceName="Apple Watch"
          startDate="2026-01-11 23:00:00 +0000" endDate="2026-01-12 06:30:00 +0000"
          value="HKCategoryValueSleepAnalysisAsleepCore"/>
  <Workout workoutActivityType="HKWorkoutActivityTypeRunning" duration="30" durationUnit="min"
           sourceName="Apple Watch"
           startDate="2026-01-14 07:00:00 +0000" endDate="2026-01-14 07:30:00 +0000"/>
</HealthData>
"""


@dataclass
class FakeImport:
    """Stands in for the XML import, recording each temp file it was given."""

    files: list[tuple[str, bytes]] = field(default_factory=list)
    error: Exception | None = None

    def __call__(self, _db: Session, xml_path: str, _user_id: str) -> XMLParseStats:
        self.files.append((xml_path, Path(xml_path).read_bytes()))
        if self.error is not None:
            raise self.error
        return XMLParseStats()


@pytest.fixture
def fake_import(db: Session) -> Generator[FakeImport, None, None]:
    fake = FakeImport()
    with (
        patch(f"{_TASK}.SessionLocal", autospec=True) as mock_session_local,
        patch(f"{_TASK}._import_xml_data", autospec=True, side_effect=fake),
        patch(f"{_TASK}.emit_sync_started", autospec=True),
        patch(f"{_TASK}.emit_sync_completed", autospec=True),
        patch(f"{_TASK}.emit_sync_failed", autospec=True),
        patch(f"{_TASK}.try_record_data_types", autospec=True),
    ):
        mock_session_local.return_value.__enter__ = MagicMock(return_value=db)
        mock_session_local.return_value.__exit__ = MagicMock(return_value=None)
        yield fake


class TestProcessXMLUploadTempFile:
    def test_uploads_with_the_same_filename_get_separate_files(self, fake_import: FakeImport) -> None:
        process_xml_upload(file_contents=b"<A/>", filename="export.xml", user_id=str(uuid4()))
        process_xml_upload(file_contents=b"<B/>", filename="export.xml", user_id=str(uuid4()))

        (path_a, content_a), (path_b, content_b) = fake_import.files
        assert path_a != path_b
        assert (content_a, content_b) == (b"<A/>", b"<B/>")

    def test_temp_file_name_ignores_client_filename_and_is_removed(self, fake_import: FakeImport) -> None:
        process_xml_upload(file_contents=b"<A/>", filename="../../evil.xml", user_id=str(uuid4()))

        ((path, _),) = fake_import.files
        assert os.path.dirname(path) == tempfile.gettempdir()
        assert "evil" not in os.path.basename(path)
        assert not os.path.exists(path)

    def test_temp_file_is_removed_when_import_fails(self, fake_import: FakeImport) -> None:
        fake_import.error = RuntimeError("parse failed")

        with pytest.raises(RuntimeError, match="parse failed"):
            process_xml_upload(file_contents=b"<A/>", filename="export.xml", user_id=str(uuid4()))

        ((path, _),) = fake_import.files
        assert not os.path.exists(path)


class TestBuildXMLOutcomes:
    def test_merges_series_spans_across_chunks_and_reports_partial_skips(self) -> None:
        stats = XMLParseStats()
        t1 = datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)
        t3 = datetime(2026, 1, 10, 18, 0, tzinfo=timezone.utc)

        record_series_chunk(stats, WriteCounts(2, 0, {"heart_rate": TypeCounts(2, 0, t1, t2)}))
        record_series_chunk(stats, WriteCounts(1, 1, {"heart_rate": TypeCounts(1, 1, t2, t3)}))
        stats.record_series_native_type("heart_rate", "HKQuantityTypeIdentifierHeartRate")
        stats.skip_record(
            "invalid_value:HKQuantityTypeIdentifierHeartRate",
            series_type="heart_rate",
            native_type="HKQuantityTypeIdentifierHeartRate",
        )
        stats.skip_record(
            "invalid_value:HKQuantityTypeIdentifierStepCount",
            series_type="steps",
            native_type="HKQuantityTypeIdentifierStepCount",
        )

        outcomes = {o.data_type: o for o in build_xml_outcomes(stats)}

        hr = outcomes["heart_rate"]
        assert hr.kind == DataTypeKind.SERIES
        assert hr.native_type == "HKQuantityTypeIdentifierHeartRate"
        assert hr.status == SyncStatus.PARTIAL
        assert hr.items_inserted == 3
        assert hr.items_updated == 1
        assert hr.covered_start == t1
        assert hr.covered_end == t3
        assert hr.error == "invalid_value:HKQuantityTypeIdentifierHeartRate: 1"

        steps = outcomes["steps"]
        assert steps.kind == DataTypeKind.SERIES
        assert steps.native_type == "HKQuantityTypeIdentifierStepCount"
        assert steps.status == SyncStatus.FAILED
        assert steps.items_inserted == 0
        assert steps.covered_start is None
        assert steps.covered_end is None

    def test_clears_native_type_when_multiple_healthkit_types_map_to_one_series(self) -> None:
        stats = XMLParseStats()
        t1 = datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc)
        record_series_chunk(stats, WriteCounts(2, 0, {"exercise_time": TypeCounts(2, 0, t1, t1)}))
        stats.record_series_native_type("exercise_time", "HKQuantityTypeIdentifierAppleExerciseTime")
        stats.record_series_native_type("exercise_time", "HKQuantityTypeIdentifierAppleMoveTime")

        (outcome,) = build_xml_outcomes(stats)
        assert outcome.data_type == "exercise_time"
        assert outcome.native_type is None

    def test_unmapped_record_skips_emit_failed_records_task_outcome(self) -> None:
        stats = XMLParseStats()
        t1 = datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc)
        record_series_chunk(stats, WriteCounts(1, 0, {"heart_rate": TypeCounts(1, 0, t1, t1)}))
        stats.skip_record("unexpected_error:ValueError", series_type=None)

        by_type = {o.data_type: o for o in build_xml_outcomes(stats)}
        assert set(by_type) == {"heart_rate", "records"}
        assert by_type["records"].kind == DataTypeKind.TASK
        assert by_type["records"].status == SyncStatus.FAILED
        assert by_type["records"].error == "unexpected_error:ValueError: 1"

    def test_failed_workout_save_reports_failed_not_partial(self) -> None:
        stats = XMLParseStats()
        stats.workouts.mark_processed()
        stats.workouts_saved = 0
        stats.workouts.skip("db_error:RuntimeError")

        outcomes = build_xml_outcomes(stats)
        assert len(outcomes) == 1
        assert outcomes[0].data_type == "workouts"
        assert outcomes[0].kind == DataTypeKind.EVENT
        assert outcomes[0].status == SyncStatus.FAILED
        assert outcomes[0].covered_start is None
        assert outcomes[0].covered_end is None


class TestProcessXMLUploadOutcomes:
    def test_direct_upload_records_written_spans_per_data_type(self, db: Session) -> None:
        user = UserFactory()
        db.commit()
        recorded: list[tuple[str, list[DataTypeOutcome], SyncScope]] = []

        def _capture(run_key: str, outcomes: list[DataTypeOutcome], *, scope: SyncScope | str) -> None:
            recorded.append((run_key, outcomes, SyncScope(scope)))

        with (
            patch(f"{_TASK}.SessionLocal", autospec=True) as mock_session_local,
            patch(f"{_TASK}.emit_sync_started", autospec=True),
            patch(f"{_TASK}.emit_sync_completed", autospec=True) as mock_completed,
            patch(f"{_TASK}.try_record_data_types", autospec=True, side_effect=_capture),
            patch(f"{_TASK}.save_sleep", autospec=True, return_value=True),
        ):
            mock_session_local.return_value.__enter__ = MagicMock(return_value=db)
            mock_session_local.return_value.__exit__ = MagicMock(return_value=None)

            result = process_xml_upload(file_contents=_SAMPLE_XML, filename="export.xml", user_id=str(user.id))

        assert result["status"] == "success"
        mock_completed.assert_called_once()
        assert len(recorded) == 1
        _, outcomes, scope = recorded[0]
        assert scope == SyncScope.HISTORICAL

        by_type = {o.data_type: o for o in outcomes}
        assert set(by_type) == {"heart_rate", "steps", "workouts", "sleep"}

        assert by_type["heart_rate"].kind == DataTypeKind.SERIES
        assert by_type["heart_rate"].native_type == "HKQuantityTypeIdentifierHeartRate"
        assert by_type["heart_rate"].covered_start == datetime(2026, 1, 10, 8, 0, tzinfo=timezone.utc)
        assert by_type["heart_rate"].covered_end == datetime(2026, 1, 15, 18, 30, tzinfo=timezone.utc)
        assert by_type["heart_rate"].items_inserted == 2

        assert by_type["steps"].kind == DataTypeKind.SERIES
        assert by_type["steps"].native_type == "HKQuantityTypeIdentifierStepCount"
        assert by_type["steps"].covered_start == datetime(2026, 1, 12, 9, 0, tzinfo=timezone.utc)
        assert by_type["steps"].covered_end == datetime(2026, 1, 12, 9, 0, tzinfo=timezone.utc)

        assert by_type["workouts"].kind == DataTypeKind.EVENT
        assert by_type["workouts"].covered_start == datetime(2026, 1, 14, 7, 0, tzinfo=timezone.utc)
        assert by_type["workouts"].covered_end == datetime(2026, 1, 14, 7, 30, tzinfo=timezone.utc)

        assert by_type["sleep"].kind == DataTypeKind.EVENT
        assert by_type["sleep"].covered_start == datetime(2026, 1, 11, 23, 0, tzinfo=timezone.utc)
        assert by_type["sleep"].covered_end == datetime(2026, 1, 12, 6, 30, tzinfo=timezone.utc)

    def test_direct_upload_merges_spans_across_chunks_and_omits_deferred_sleep(
        self, db: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "xml_chunk_size", 1)
        user = UserFactory()
        db.commit()
        recorded: list[list[DataTypeOutcome]] = []

        def _capture(_run_key: str, outcomes: list[DataTypeOutcome], *, scope: SyncScope | str) -> None:
            recorded.append(outcomes)

        with (
            patch(f"{_TASK}.SessionLocal", autospec=True) as mock_session_local,
            patch(f"{_TASK}.emit_sync_started", autospec=True),
            patch(f"{_TASK}.emit_sync_completed", autospec=True),
            patch(f"{_TASK}.try_record_data_types", autospec=True, side_effect=_capture),
            patch(f"{_TASK}.save_sleep", autospec=True, return_value=False),
        ):
            mock_session_local.return_value.__enter__ = MagicMock(return_value=db)
            mock_session_local.return_value.__exit__ = MagicMock(return_value=None)

            process_xml_upload(file_contents=_SAMPLE_XML, filename="export.xml", user_id=str(user.id))

        assert len(recorded) == 1
        by_type = {o.data_type: o for o in recorded[0]}
        assert set(by_type) == {"heart_rate", "steps", "workouts"}
        assert by_type["heart_rate"].covered_start == datetime(2026, 1, 10, 8, 0, tzinfo=timezone.utc)
        assert by_type["heart_rate"].covered_end == datetime(2026, 1, 15, 18, 30, tzinfo=timezone.utc)
        assert by_type["heart_rate"].items_inserted == 2

    def test_direct_upload_dispatches_sync_data_type_completed_webhooks_with_written_spans(self, db: Session) -> None:
        user = UserFactory()
        db.commit()
        dispatched: list[tuple[str, dict[str, Any]]] = []

        def _capture_dispatch(event_type: str, payload: dict[str, Any], **_kwargs: Any) -> None:
            dispatched.append((str(event_type), payload))

        with (
            patch(f"{_TASK}.SessionLocal", autospec=True) as task_session,
            patch("app.services.sync_status_service.SessionLocal", autospec=True) as status_session,
            patch(
                "app.services.sync_status_service.threading",
                SimpleNamespace(Thread=_InlineThread, Event=threading.Event),
            ),
            patch("app.services.outgoing_webhooks.events._dispatch", side_effect=_capture_dispatch),
        ):
            task_session.return_value.__enter__ = MagicMock(return_value=db)
            task_session.return_value.__exit__ = MagicMock(return_value=None)
            status_session.return_value.__enter__ = MagicMock(return_value=db)
            status_session.return_value.__exit__ = MagicMock(return_value=None)

            process_xml_upload(file_contents=_SAMPLE_XML, filename="export.xml", user_id=str(user.id))

        event_types = [et for et, _ in dispatched]
        dt_events = [
            payload["data"] for et, payload in dispatched if et == str(WebhookEventType.SYNC_DATA_TYPE_COMPLETED)
        ]
        by_type = {item["data_type"]: item for item in dt_events}

        assert set(by_type) == {"heart_rate", "steps", "workouts", "sleep"}
        assert by_type["heart_rate"]["kind"] == "series"
        assert by_type["heart_rate"]["native_data_type"] == "HKQuantityTypeIdentifierHeartRate"
        assert by_type["heart_rate"]["written"] == {
            "start": "2026-01-10T08:00:00+00:00",
            "end": "2026-01-15T18:30:00+00:00",
        }
        assert by_type["heart_rate"]["coverage"] == {
            "start": "2026-01-10T08:00:00+00:00",
            "end": "2026-01-15T18:30:00+00:00",
        }
        assert by_type["workouts"]["kind"] == "event"
        assert by_type["workouts"]["written"] == {
            "start": "2026-01-14T07:00:00+00:00",
            "end": "2026-01-14T07:30:00+00:00",
        }
        assert by_type["sleep"]["kind"] == "event"
        assert by_type["sleep"]["written"] == {
            "start": "2026-01-11T23:00:00+00:00",
            "end": "2026-01-12T06:30:00+00:00",
        }
        # Per-type completion events fire before sync.completed
        last_dt_idx = max(i for i, et in enumerate(event_types) if et == str(WebhookEventType.SYNC_DATA_TYPE_COMPLETED))
        completed_idx = event_types.index(str(WebhookEventType.SYNC_COMPLETED))
        assert last_dt_idx < completed_idx

    def test_reimporting_same_xml_still_reports_written_spans_as_updated(self, db: Session) -> None:
        user = UserFactory()
        db.commit()
        recorded: list[list[DataTypeOutcome]] = []

        def _capture(_run_key: str, outcomes: list[DataTypeOutcome], *, scope: SyncScope | str) -> None:
            recorded.append(outcomes)

        with (
            patch(f"{_TASK}.SessionLocal", autospec=True) as mock_session_local,
            patch(f"{_TASK}.emit_sync_started", autospec=True),
            patch(f"{_TASK}.emit_sync_completed", autospec=True),
            patch(f"{_TASK}.try_record_data_types", autospec=True, side_effect=_capture),
        ):
            mock_session_local.return_value.__enter__ = MagicMock(return_value=db)
            mock_session_local.return_value.__exit__ = MagicMock(return_value=None)

            process_xml_upload(file_contents=_SAMPLE_XML, filename="export.xml", user_id=str(user.id))
            process_xml_upload(file_contents=_SAMPLE_XML, filename="export.xml", user_id=str(user.id))

        assert len(recorded) == 2
        second_by_type = {o.data_type: o for o in recorded[1]}
        hr = second_by_type["heart_rate"]
        assert hr.status == SyncStatus.SUCCESS
        assert hr.items_inserted == 0
        assert hr.items_updated == 2
        assert hr.covered_start == datetime(2026, 1, 10, 8, 0, tzinfo=timezone.utc)
        assert hr.covered_end == datetime(2026, 1, 15, 18, 30, tzinfo=timezone.utc)
