"""Apple Health XML import preserves zone_offset so daily summaries bucket by local day."""

from io import BytesIO
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.integrations.celery.tasks.process_xml_upload_task import _import_xml_data
from app.models import DataSource, EventRecord
from app.schemas.enums import EventCategory, SeriesType
from app.services.providers.apple.apple_xml.xml_service import XMLService
from tests.factories import ApiKeyFactory, SeriesTypeDefinitionFactory, UserFactory, roll_up_everything
from tests.utils import api_key_headers


def _record(record_type: str, start_date: str, end_date: str, value: str, unit: str) -> dict[str, Any]:
    return {
        "type": record_type,
        "sourceName": "iPhone",
        "startDate": start_date,
        "endDate": end_date,
        "value": value,
        "unit": unit,
    }


class TestAppleXmlZoneOffsetParsing:
    """Unit tests verifying XMLService extracts ISO zone_offset on records, workouts, and sleep."""

    @pytest.fixture
    def service(self) -> XMLService:
        return XMLService(Path("export.xml"))

    @pytest.mark.parametrize(
        ("xml_offset", "expected_offset"),
        [
            ("+0530", "+05:30"),
            ("+0800", "+08:00"),
            ("-0400", "-04:00"),
            ("-0330", "-03:30"),
            ("+0000", "+00:00"),
        ],
    )
    @pytest.mark.parametrize(
        ("record_type", "unit", "value"),
        [
            ("HKQuantityTypeIdentifierStepCount", "count", "350"),
            ("HKQuantityTypeIdentifierHeartRate", "count/min", "72"),
            ("HKQuantityTypeIdentifierActiveEnergyBurned", "kcal", "12.5"),
        ],
    )
    def test_create_record_sets_zone_offset(
        self,
        service: XMLService,
        xml_offset: str,
        expected_offset: str,
        record_type: str,
        unit: str,
        value: str,
    ) -> None:
        doc = _record(
            record_type,
            f"2026-09-22 00:30:00 {xml_offset}",
            f"2026-09-22 00:35:00 {xml_offset}",
            value,
            unit,
        )
        sample = service._create_record(doc, uuid4())

        assert sample is not None
        assert sample.zone_offset == expected_offset

    @pytest.mark.parametrize(
        ("xml_offset", "expected_offset"),
        [("+0530", "+05:30"), ("-0400", "-04:00"), ("+0000", "+00:00")],
    )
    def test_create_workout_sets_zone_offset(
        self,
        service: XMLService,
        xml_offset: str,
        expected_offset: str,
    ) -> None:
        doc = {
            "workoutActivityType": "HKWorkoutActivityTypeRunning",
            "duration": "30",
            "durationUnit": "min",
            "sourceName": "Apple Watch",
            "startDate": f"2026-09-22 00:30:00 {xml_offset}",
            "endDate": f"2026-09-22 01:00:00 {xml_offset}",
        }
        record, _ = service._create_workout(doc, uuid4())

        assert record.zone_offset == expected_offset

    @pytest.mark.parametrize(
        ("xml_offset", "expected_offset"),
        [("+0530", "+05:30"), ("-0400", "-04:00"), ("+0000", "+00:00")],
    )
    def test_normalize_sleep_record_sets_zone_offset(
        self,
        service: XMLService,
        xml_offset: str,
        expected_offset: str,
    ) -> None:
        doc = {
            "type": "HKCategoryTypeIdentifierSleepAnalysis",
            "sourceName": "Apple Watch",
            "startDate": f"2026-09-22 00:30:00 {xml_offset}",
            "endDate": f"2026-09-22 01:30:00 {xml_offset}",
            "value": "HKCategoryValueSleepAnalysisAsleepDeep",
        }
        sleep_record = service._normalize_sleep_record(doc)

        assert sleep_record is not None
        assert sleep_record.zoneOffset == expected_offset

    def test_parse_xml_preserves_zone_offset_across_all_collections(self) -> None:
        export_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<HealthData locale="en_IN">
 <Record type="HKQuantityTypeIdentifierStepCount" sourceName="iPhone" unit="count"
  startDate="2026-09-22 00:30:00 +0530" endDate="2026-09-22 00:40:00 +0530" value="400"/>
 <Record type="HKCategoryTypeIdentifierSleepAnalysis" sourceName="Apple Watch"
  startDate="2026-09-21 23:15:00 +0530" endDate="2026-09-22 01:00:00 +0530"
  value="HKCategoryValueSleepAnalysisAsleepCore"/>
 <Workout workoutActivityType="HKWorkoutActivityTypeRunning" duration="30" durationUnit="min" sourceName="Apple Watch"
  startDate="2026-09-22 06:00:00 +0530" endDate="2026-09-22 06:30:00 +0530"/>
</HealthData>
"""
        service = XMLService(BytesIO(export_xml))
        chunks = list(service.parse_xml(str(uuid4())))

        records = [r for ts, _, _ in chunks for r in ts]
        workouts = [w for _, ws, _ in chunks for w in ws]
        sleep_records = [s for _, _, req in chunks for s in req.data.sleep]

        assert len(records) == 1
        assert records[0].series_type == SeriesType.steps
        assert records[0].zone_offset == "+05:30"

        assert len(workouts) == 1
        assert workouts[0][0].zone_offset == "+05:30"

        assert len(sleep_records) == 1
        assert sleep_records[0].zoneOffset == "+05:30"


class TestAppleXmlZoneOffsetSummaries:
    """End-to-end DB + API tests verifying XML imports bucket daily summaries by local day."""

    def test_positive_offset_after_local_midnight_counts_on_local_day(
        self,
        client: TestClient,
        db: Session,
        tmp_path: Path,
    ) -> None:
        """Issue #1712 repro: steps at 2026-09-22 00:30 +0530 (2026-09-21 19:00 UTC) must land on Sep 22."""
        SeriesTypeDefinitionFactory.get_or_create_steps()
        user = UserFactory()
        api_key = ApiKeyFactory()

        # Include a second sleep session the next night so the first session finalizes via gap detection.
        xml_file = tmp_path / "export_plus_0530.xml"
        xml_file.write_bytes(
            b"""<?xml version="1.0" encoding="UTF-8"?>
<HealthData locale="en_IN">
 <Record type="HKQuantityTypeIdentifierStepCount" sourceName="iPhone" unit="count"
  startDate="2026-09-22 00:30:00 +0530" endDate="2026-09-22 00:40:00 +0530" value="450"/>
 <Record type="HKCategoryTypeIdentifierSleepAnalysis" sourceName="Apple Watch"
  startDate="2026-09-21 23:00:00 +0530" endDate="2026-09-22 06:30:00 +0530"
  value="HKCategoryValueSleepAnalysisAsleepCore"/>
 <Record type="HKCategoryTypeIdentifierSleepAnalysis" sourceName="Apple Watch"
  startDate="2026-09-22 23:00:00 +0530" endDate="2026-09-23 06:30:00 +0530"
  value="HKCategoryValueSleepAnalysisAsleepCore"/>
 <Workout workoutActivityType="HKWorkoutActivityTypeRunning" duration="30" durationUnit="min" sourceName="Apple Watch"
  startDate="2026-09-22 01:00:00 +0530" endDate="2026-09-22 01:30:00 +0530"/>
</HealthData>
"""
        )

        _import_xml_data(db, str(xml_file), str(user.id))
        roll_up_everything(db)

        response = client.get(
            f"/api/v1/users/{user.id}/summaries/activity",
            headers=api_key_headers(api_key.plain_key),
            params={"start_date": "2026-09-21", "end_date": "2026-09-22"},
        )
        assert response.status_code == 200
        by_date = {row["date"]: row for row in response.json()["data"]}
        assert "2026-09-22" in by_date
        assert by_date["2026-09-22"]["steps"] == 450
        assert "2026-09-21" not in by_date

        # Persisted workout and sleep EventRecords both retain "+05:30".
        events = (
            db.query(EventRecord)
            .join(DataSource, EventRecord.data_source_id == DataSource.id)
            .filter(DataSource.user_id == user.id)
            .all()
        )
        workouts = [e for e in events if e.category == EventCategory.WORKOUT]
        sleeps = [e for e in events if e.category == EventCategory.SLEEP]
        assert len(workouts) == 1
        assert workouts[0].zone_offset == "+05:30"
        assert len(sleeps) >= 1
        assert all(s.zone_offset == "+05:30" for s in sleeps)

    def test_negative_offset_before_local_midnight_counts_on_local_day(
        self,
        client: TestClient,
        db: Session,
        tmp_path: Path,
    ) -> None:
        """Evening steps at 2026-09-21 22:30 -0400 (2026-09-22 02:30 UTC) must stay on Sep 21."""
        SeriesTypeDefinitionFactory.get_or_create_steps()
        user = UserFactory()
        api_key = ApiKeyFactory()

        xml_file = tmp_path / "export_minus_0400.xml"
        xml_file.write_bytes(
            b"""<?xml version="1.0" encoding="UTF-8"?>
<HealthData locale="en_US">
 <Record type="HKQuantityTypeIdentifierStepCount" sourceName="iPhone" unit="count"
  startDate="2026-09-21 22:30:00 -0400" endDate="2026-09-21 22:45:00 -0400" value="600"/>
</HealthData>
"""
        )

        _import_xml_data(db, str(xml_file), str(user.id))
        roll_up_everything(db)

        response = client.get(
            f"/api/v1/users/{user.id}/summaries/activity",
            headers=api_key_headers(api_key.plain_key),
            params={"start_date": "2026-09-21", "end_date": "2026-09-22"},
        )
        assert response.status_code == 200
        by_date = {row["date"]: row for row in response.json()["data"]}
        assert "2026-09-21" in by_date
        assert by_date["2026-09-21"]["steps"] == 600
        assert "2026-09-22" not in by_date

    def test_reimport_fills_missing_zone_offset_on_workout_and_sleep(
        self,
        client: TestClient,
        db: Session,
        tmp_path: Path,
    ) -> None:
        """Issue #2257 repro: re-importing an XML fills null zone_offset on stored workouts and sleep."""
        from app.models import SeriesSample

        SeriesTypeDefinitionFactory.get_or_create_steps()
        user = UserFactory()
        api_key = ApiKeyFactory()

        # 2026-09-22 07:00 +0900 == 2026-09-21 22:00 UTC: without zone_offset it buckets onto Sep 21.
        xml_file = tmp_path / "export_japan.xml"
        xml_file.write_bytes(
            b"""<?xml version="1.0" encoding="UTF-8"?>
<HealthData locale="ja_JP">
 <Record type="HKQuantityTypeIdentifierStepCount" sourceName="iPhone" unit="count"
  startDate="2026-09-22 00:30:00 +0900" endDate="2026-09-22 00:40:00 +0900" value="500"/>
 <Record type="HKCategoryTypeIdentifierSleepAnalysis" sourceName="Apple Watch"
  startDate="2026-09-21 23:00:00 +0900" endDate="2026-09-22 07:00:00 +0900"
  value="HKCategoryValueSleepAnalysisAsleepCore"/>
 <Workout workoutActivityType="HKWorkoutActivityTypeRunning" duration="30" durationUnit="min" sourceName="Apple Watch"
  startDate="2026-09-22 01:00:00 +0900" endDate="2026-09-22 01:30:00 +0900"/>
</HealthData>
"""
        )

        # First import, then clear zone_offset to simulate records imported before #2200.
        _import_xml_data(db, str(xml_file), str(user.id))
        source_ids = [s.id for s in db.query(DataSource).filter(DataSource.user_id == user.id).all()]
        db.query(EventRecord).filter(EventRecord.data_source_id.in_(source_ids)).update(
            {"zone_offset": None}, synchronize_session=False
        )
        db.query(SeriesSample).filter(SeriesSample.user_short_id == user.short_id).update(
            {"zone_offset": None}, synchronize_session=False
        )
        db.commit()
        db.expire_all()
        roll_up_everything(db)

        pre_sleep = client.get(
            f"/api/v1/users/{user.id}/summaries/sleep",
            headers=api_key_headers(api_key.plain_key),
            params={"start_date": "2026-09-21", "end_date": "2026-09-22"},
        )
        assert pre_sleep.status_code == 200
        assert [row["date"] for row in pre_sleep.json()["data"]] == ["2026-09-21"]

        # Re-importing the same XML must populate zone_offset="+09:00" on workout and sleep too.
        _import_xml_data(db, str(xml_file), str(user.id))
        roll_up_everything(db)

        events = (
            db.query(EventRecord)
            .join(DataSource, EventRecord.data_source_id == DataSource.id)
            .filter(DataSource.user_id == user.id)
            .all()
        )
        workouts = [e for e in events if e.category == EventCategory.WORKOUT]
        sleeps = [e for e in events if e.category == EventCategory.SLEEP]
        assert len(workouts) == 1
        assert workouts[0].zone_offset == "+09:00"
        assert len(sleeps) == 1
        assert sleeps[0].zone_offset == "+09:00"

        post_sleep = client.get(
            f"/api/v1/users/{user.id}/summaries/sleep",
            headers=api_key_headers(api_key.plain_key),
            params={"start_date": "2026-09-21", "end_date": "2026-09-22"},
        )
        assert post_sleep.status_code == 200
        assert [row["date"] for row in post_sleep.json()["data"]] == ["2026-09-22"]

        post_activity = client.get(
            f"/api/v1/users/{user.id}/summaries/activity",
            headers=api_key_headers(api_key.plain_key),
            params={"start_date": "2026-09-21", "end_date": "2026-09-22"},
        )
        assert post_activity.status_code == 200
        by_date = {row["date"]: row for row in post_activity.json()["data"]}
        assert "2026-09-22" in by_date
        assert by_date["2026-09-22"]["steps"] == 500
        assert "2026-09-21" not in by_date

    def test_reimport_with_device_tag_fills_null_and_preserves_existing_offset(
        self,
        db: Session,
        tmp_path: Path,
    ) -> None:
        """Re-importing XML with device metadata fills null zone_offset and never overwrites a set offset."""
        user = UserFactory()
        device = (
            "&lt;&lt;HKDevice: 0x1&gt;, name:Apple Watch, manufacturer:Apple Inc., "
            "model:Watch, hardware:Watch6,12, software:26.2&gt;"
        )

        def write_export(name: str, offset: str) -> Path:
            p = tmp_path / name
            p.write_bytes(
                f"""<?xml version="1.0" encoding="UTF-8"?>
<HealthData locale="ja_JP">
 <Record type="HKCategoryTypeIdentifierSleepAnalysis" sourceName="Apple Watch" device="{device}"
  startDate="2026-09-21 23:00:00 {offset}" endDate="2026-09-22 07:00:00 {offset}"
  value="HKCategoryValueSleepAnalysisAsleepCore"/>
 <Workout workoutActivityType="HKWorkoutActivityTypeRunning" duration="30" durationUnit="min"
  sourceName="Apple Watch" device="{device}"
  startDate="2026-09-22 01:00:00 {offset}" endDate="2026-09-22 01:30:00 {offset}"/>
</HealthData>
""".encode()
            )
            return p

        export_plus_09 = write_export("export_0900.xml", "+0900")
        _import_xml_data(db, str(export_plus_09), str(user.id))
        source_ids = [s.id for s in db.query(DataSource).filter(DataSource.user_id == user.id).all()]
        db.query(EventRecord).filter(EventRecord.data_source_id.in_(source_ids)).update(
            {"zone_offset": None}, synchronize_session=False
        )
        db.commit()
        db.expire_all()

        _import_xml_data(db, str(export_plus_09), str(user.id))
        events = (
            db.query(EventRecord)
            .join(DataSource, EventRecord.data_source_id == DataSource.id)
            .filter(DataSource.user_id == user.id)
            .all()
        )
        assert len(events) == 2
        assert all(e.zone_offset == "+09:00" for e in events)

        # Re-importing the same UTC instants with a different offset must not overwrite "+09:00".
        export_same_utc_other_tz = tmp_path / "export_0200.xml"
        export_same_utc_other_tz.write_bytes(
            f"""<?xml version="1.0" encoding="UTF-8"?>
<HealthData locale="en_US">
 <Record type="HKCategoryTypeIdentifierSleepAnalysis" sourceName="Apple Watch" device="{device}"
  startDate="2026-09-21 16:00:00 +0200" endDate="2026-09-22 00:00:00 +0200"
  value="HKCategoryValueSleepAnalysisAsleepCore"/>
 <Workout workoutActivityType="HKWorkoutActivityTypeRunning" duration="30" durationUnit="min"
  sourceName="Apple Watch" device="{device}"
  startDate="2026-09-21 18:00:00 +0200" endDate="2026-09-21 18:30:00 +0200"/>
</HealthData>
""".encode()
        )
        _import_xml_data(db, str(export_same_utc_other_tz), str(user.id))
        db.expire_all()
        events = (
            db.query(EventRecord)
            .join(DataSource, EventRecord.data_source_id == DataSource.id)
            .filter(DataSource.user_id == user.id)
            .all()
        )
        assert len(events) == 2
        assert all(e.zone_offset == "+09:00" for e in events)
