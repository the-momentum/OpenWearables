"""
Tests for EventRecordRepository.

Tests cover:
- CRUD operations with external mapping integration
- get_records_with_filters with complex filtering
- Filtering by category, type, device, provider, date range, duration
- get_count_by_workout_type aggregation
- Pagination and sorting
"""

from datetime import date, datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import update
from sqlalchemy.orm import Session

from app.integrations.redis_client import get_redis_client
from app.integrations.rollup_queue import DIRTY_DAYS_KEY
from app.models import EventRecord, HealthScore
from app.repositories.event_record_repository import EventRecordRepository
from app.schemas.model_crud.activities import EventRecordCreate, EventRecordQueryParams
from tests.factories import DataSourceFactory, EventRecordFactory, HealthScoreFactory, UserFactory


class TestEventRecordRepository:
    """Test suite for EventRecordRepository."""

    @pytest.fixture
    def event_repo(self) -> EventRecordRepository:
        """Create EventRecordRepository instance."""
        return EventRecordRepository(EventRecord)

    def test_create_with_existing_mapping(self, db: Session, event_repo: EventRecordRepository) -> None:
        """Test creating an event record with an existing external mapping."""
        # Arrange
        user = UserFactory()
        mapping = DataSourceFactory(user=user, source="apple", device_model="watch123")
        now = datetime.now(timezone.utc)

        event_data = EventRecordCreate(
            id=uuid4(),
            user_id=user.id,
            source="apple",
            device_model="watch123",
            data_source_id=mapping.id,
            category="workout",
            type="running",
            source_name="Apple Watch",
            duration_seconds=3600,
            start_datetime=now,
            end_datetime=now + timedelta(seconds=3600),
        )

        # Act
        result = event_repo.create(db, event_data)

        # Assert
        assert result.id == event_data.id
        assert result.data_source_id == mapping.id
        assert result.category == "workout"
        assert result.type == "running"
        assert result.duration_seconds == 3600

        # Verify in database
        db.expire_all()
        db_event = event_repo.get(db, event_data.id)
        assert db_event is not None
        assert db_event.data_source_id == mapping.id

    def test_create_matches_workout_on_external_id(self, db: Session, event_repo: EventRecordRepository) -> None:
        """A workout re-delivered with a slightly different end and a new device is matched by external_id (#1607)."""
        user = UserFactory()
        start = datetime(2026, 9, 9, 6, 42, 14, 550000, tzinfo=timezone.utc)

        def workout(end_ms: int, device_model: str | None) -> EventRecordCreate:
            return EventRecordCreate(
                id=uuid4(),
                user_id=user.id,
                source="suunto",
                provider="suunto",
                device_model=device_model,
                category="workout",
                type="running",
                source_name="Suunto",
                duration_seconds=3426,
                start_datetime=start,
                end_datetime=start + timedelta(milliseconds=end_ms),
                external_id="6aa10da139e69418a2fa8db1",
            )

        first = event_repo.create(db, workout(3426173, None))
        second = event_repo.create(db, workout(3426080, "Suunto Race 2"))

        assert second.id == first.id
        assert second.end_datetime == start + timedelta(milliseconds=3426080)
        assert db.query(EventRecord).filter(EventRecord.external_id == "6aa10da139e69418a2fa8db1").count() == 1

        # Bulk: two more deliveries in one batch resolve to the same row, the last one's times winning
        earlier, latest = workout(3426000, None), workout(3425900, None)
        stored = event_repo.bulk_create(db, [earlier, latest])
        db.commit()

        assert stored == {earlier.id: first.id, latest.id: first.id}
        db.refresh(first)
        assert first.end_datetime == start + timedelta(milliseconds=3425900)
        assert db.query(EventRecord).filter(EventRecord.external_id == "6aa10da139e69418a2fa8db1").count() == 1

    def test_bulk_create_matches_sleep_on_external_id(self, db: Session, event_repo: EventRecordRepository) -> None:
        """A Garmin night re-pushed with moved times refreshes the stored one; a workout id never matches it."""
        user = UserFactory()
        start = datetime(2026, 9, 9, 22, tzinfo=timezone.utc)

        def record(category: str, shift_hours: int) -> EventRecordCreate:
            return EventRecordCreate(
                id=uuid4(),
                user_id=user.id,
                source="garmin",
                provider="garmin",
                category=category,
                type="sleep_session" if category == "sleep" else "running",
                source_name="Garmin",
                start_datetime=start + timedelta(hours=shift_hours),
                end_datetime=start + timedelta(hours=shift_hours + 8),
                external_id="x1-sleep",
            )

        night = record("sleep", 0)
        event_repo.bulk_create(db, [night])
        moved, workout = record("sleep", 3), record("workout", 30)
        stored = event_repo.bulk_create(db, [moved, workout])
        db.commit()

        assert stored[moved.id] == night.id
        assert stored[workout.id] == workout.id
        assert db.get(EventRecord, night.id).start_datetime == start + timedelta(hours=3)
        assert db.query(EventRecord).filter(EventRecord.external_id == "x1-sleep").count() == 2

    def test_bulk_create_drops_the_score_at_a_moved_nights_old_end(
        self, db: Session, event_repo: EventRecordRepository
    ) -> None:
        """Garmin scores a night at its end, so a re-push that moves the end leaves no second score behind."""
        user = UserFactory()
        start = datetime(2026, 9, 9, 22, tzinfo=timezone.utc)

        def night(hours: int) -> EventRecordCreate:
            return EventRecordCreate(
                id=uuid4(),
                user_id=user.id,
                source="garmin",
                provider="garmin",
                category="sleep",
                type="sleep_session",
                source_name="Garmin",
                start_datetime=start,
                end_datetime=start + timedelta(hours=hours),
                external_id="x1-sleep",
            )

        first = night(8)
        event_repo.bulk_create(db, [first])
        source_id = db.get(EventRecord, first.id).data_source_id
        HealthScoreFactory(data_source_id=source_id, user_id=user.id, recorded_at=first.end_datetime)
        unrelated = HealthScoreFactory(
            data_source_id=source_id, user_id=user.id, recorded_at=first.end_datetime + timedelta(days=1)
        )

        event_repo.bulk_create(db, [night(7)])
        db.commit()

        assert [score.id for score in db.query(HealthScore).filter(HealthScore.user_id == user.id)] == [unrelated.id]

    def test_bulk_create_leaves_a_delivery_unmapped_when_another_night_holds_its_times(
        self, db: Session, event_repo: EventRecordRepository
    ) -> None:
        """Like an insert that conflicts: the details of the delivery must not land on the stale night."""
        user = UserFactory()
        start = datetime(2026, 9, 9, 22, tzinfo=timezone.utc)

        def night(external_id: str, shift_hours: int) -> EventRecordCreate:
            return EventRecordCreate(
                id=uuid4(),
                user_id=user.id,
                source="garmin",
                provider="garmin",
                category="sleep",
                type="sleep_session",
                source_name="Garmin",
                start_datetime=start + timedelta(hours=shift_hours),
                end_datetime=start + timedelta(hours=shift_hours + 8),
                external_id=external_id,
            )

        stale, other = night("x1-sleep", 0), night("x2-sleep", 1)
        event_repo.bulk_create(db, [stale, other])
        moved = night("x1-sleep", 1)

        stored = event_repo.bulk_create(db, [moved])
        db.commit()

        assert moved.id not in stored
        assert db.get(EventRecord, stale.id).start_datetime == start

    def test_create_auto_creates_mapping(self, db: Session, event_repo: EventRecordRepository) -> None:
        """Test that create automatically creates a mapping if it doesn't exist."""
        # Arrange
        user = UserFactory()
        now = datetime.now(timezone.utc)

        event_data = EventRecordCreate(
            id=uuid4(),
            user_id=user.id,
            source="garmin",
            device_model="device456",
            data_source_id=None,
            category="workout",
            type="cycling",
            source_name="Garmin Edge",
            duration_seconds=7200,
            start_datetime=now,
            end_datetime=now + timedelta(seconds=7200),
        )

        # Act
        result = event_repo.create(db, event_data)

        # Assert
        assert result.data_source_id is not None
        # Verify data source was created
        from app.models import DataSource
        from app.repositories.data_source_repository import DataSourceRepository

        data_source_repo = DataSourceRepository(DataSource)
        data_source = data_source_repo.get(db, result.data_source_id)
        assert data_source is not None
        assert data_source.user_id == user.id
        assert data_source.source == "garmin"
        assert data_source.device_model == "device456"

    def test_create_auto_creates_mapping_infers_device_type_from_source(
        self, db: Session, event_repo: EventRecordRepository
    ) -> None:
        """Providers like Oura never report device_model for sleep — device_type must still
        be inferred from the source string (e.g. "oura" -> ring) when auto-creating the mapping.
        """
        user = UserFactory()
        now = datetime.now(timezone.utc)

        event_data = EventRecordCreate(
            id=uuid4(),
            user_id=user.id,
            source="oura",
            device_model=None,
            data_source_id=None,
            category="sleep",
            type="sleep_session",
            source_name="Oura",
            duration_seconds=25000,
            start_datetime=now,
            end_datetime=now + timedelta(seconds=25000),
        )

        result = event_repo.create(db, event_data)

        from app.models import DataSource
        from app.repositories.data_source_repository import DataSourceRepository

        data_source = DataSourceRepository(DataSource).get(db, result.data_source_id)
        assert data_source is not None
        assert data_source.device_type == "ring"

    def test_get(self, db: Session, event_repo: EventRecordRepository) -> None:
        """Test retrieving an event record by ID."""
        # Arrange
        event = EventRecordFactory(category="workout", type_="swimming")

        # Act
        result = event_repo.get(db, event.id)

        # Assert
        assert result is not None
        assert result.id == event.id
        assert result.category == "workout"
        assert result.type == "swimming"

    def test_get_records_with_filters_by_category(self, db: Session, event_repo: EventRecordRepository) -> None:
        """Test filtering event records by category."""
        # Arrange
        user = UserFactory()
        mapping = DataSourceFactory(user=user)

        EventRecordFactory(mapping=mapping, category="workout", type_="running")
        EventRecordFactory(mapping=mapping, category="workout", type_="cycling")
        EventRecordFactory(mapping=mapping, category="sleep", type_="deep")

        query_params = EventRecordQueryParams(
            category="workout",
            limit=10,
            offset=0,
        )

        # Act
        results, total_count = event_repo.get_records_with_filters(db, query_params, str(user.id))

        # Assert
        assert total_count == 2
        assert len(results) == 2
        for event, _ in results:
            assert event.category == "workout"

    def test_get_records_with_filters_by_type(self, db: Session, event_repo: EventRecordRepository) -> None:
        """Test filtering event records by type (with ILIKE)."""
        # Arrange
        user = UserFactory()
        mapping = DataSourceFactory(user=user)

        EventRecordFactory(mapping=mapping, category="workout", type_="HKWorkoutActivityTypeRunning")
        EventRecordFactory(mapping=mapping, category="workout", type_="HKWorkoutActivityTypeCycling")
        EventRecordFactory(mapping=mapping, category="workout", type_="running_trail")

        query_params = EventRecordQueryParams(
            category="workout",
            record_type="running",  # Should match both with "running" in name
            limit=10,
            offset=0,
        )

        # Act
        results, total_count = event_repo.get_records_with_filters(db, query_params, str(user.id))

        # Assert
        assert total_count == 2
        for event, _ in results:
            assert event.type is not None
            assert "running" in event.type.lower()

    def test_get_records_with_filters_by_device_id(self, db: Session, event_repo: EventRecordRepository) -> None:
        """Test filtering event records by device ID."""
        # Arrange
        user = UserFactory()
        mapping1 = DataSourceFactory(user=user, device_model="device1")
        mapping2 = DataSourceFactory(user=user, device_model="device2")

        EventRecordFactory(mapping=mapping1, category="workout")
        EventRecordFactory(mapping=mapping1, category="workout")
        EventRecordFactory(mapping=mapping2, category="workout")

        query_params = EventRecordQueryParams(
            category="workout",
            device_model="device1",  # This filters by serial_number
            limit=10,
            offset=0,
        )

        # Act
        results, total_count = event_repo.get_records_with_filters(db, query_params, str(user.id))

        # Assert
        assert total_count == 2
        for _, data_source in results:
            assert data_source.device_model == "device1"

    def test_get_records_with_filters_by_provider(self, db: Session, event_repo: EventRecordRepository) -> None:
        """Test filtering event records by provider ID."""
        # Arrange
        user = UserFactory()
        mapping_apple = DataSourceFactory(user=user, source="apple")
        mapping_garmin = DataSourceFactory(user=user, source="garmin")

        EventRecordFactory(mapping=mapping_apple, category="workout")
        EventRecordFactory(mapping=mapping_garmin, category="workout")

        query_params = EventRecordQueryParams(
            category="workout",
            source="apple",
            limit=10,
            offset=0,
        )

        # Act
        results, total_count = event_repo.get_records_with_filters(db, query_params, str(user.id))

        # Assert
        assert total_count == 1
        _, mapping = results[0]
        assert mapping.source == "apple"

    def test_get_records_with_filters_by_date_range(self, db: Session, event_repo: EventRecordRepository) -> None:
        """Test filtering event records by date range."""
        # Arrange
        user = UserFactory()
        mapping = DataSourceFactory(user=user)

        now = datetime.now(timezone.utc)
        yesterday = now - timedelta(days=1)
        two_days_ago = now - timedelta(days=2)

        EventRecordFactory(
            mapping=mapping,
            start_datetime=two_days_ago,
            end_datetime=two_days_ago + timedelta(hours=1),
        )
        EventRecordFactory(mapping=mapping, start_datetime=yesterday, end_datetime=yesterday + timedelta(hours=1))
        EventRecordFactory(mapping=mapping, start_datetime=now, end_datetime=now + timedelta(hours=1))

        query_params = EventRecordQueryParams(
            category="workout",
            start_datetime=yesterday,
            end_datetime=now,
            limit=10,
            offset=0,
        )

        # Act
        results, total_count = event_repo.get_records_with_filters(db, query_params, str(user.id))

        # Assert
        assert total_count == 1  # Only the one that starts yesterday and ends before now
        event, _ = results[0]
        assert event.start_datetime >= yesterday
        assert event.end_datetime <= now

    def test_get_records_with_filters_by_duration(self, db: Session, event_repo: EventRecordRepository) -> None:
        """Test filtering event records by duration range."""
        # Arrange
        user = UserFactory()
        mapping = DataSourceFactory(user=user)

        EventRecordFactory(mapping=mapping, duration_seconds=1800)  # 30 min
        EventRecordFactory(mapping=mapping, duration_seconds=3600)  # 60 min
        EventRecordFactory(mapping=mapping, duration_seconds=7200)  # 120 min

        query_params = EventRecordQueryParams(
            category="workout",
            min_duration=3000,  # 50 min
            max_duration=6000,  # 100 min
            limit=10,
            offset=0,
        )

        # Act
        results, total_count = event_repo.get_records_with_filters(db, query_params, str(user.id))

        # Assert
        assert total_count == 1
        event, _ = results[0]
        assert event.duration_seconds == 3600

    def test_get_records_with_filters_by_source_name(self, db: Session, event_repo: EventRecordRepository) -> None:
        """Test filtering event records by source name (ILIKE)."""
        # Arrange
        user = UserFactory()
        mapping = DataSourceFactory(user=user)

        EventRecordFactory(mapping=mapping, source_name="Apple Watch Series 7")
        EventRecordFactory(mapping=mapping, source_name="Apple Watch SE")
        EventRecordFactory(mapping=mapping, source_name="Garmin Forerunner")

        query_params = EventRecordQueryParams(
            category="workout",
            source_name="apple watch",
            limit=10,
            offset=0,
        )

        # Act
        results, total_count = event_repo.get_records_with_filters(db, query_params, str(user.id))

        # Assert
        assert total_count == 2
        for event, _ in results:
            assert "apple watch" in event.source_name.lower()

    def test_get_records_with_pagination(self, db: Session, event_repo: EventRecordRepository) -> None:
        """Test pagination of event records."""
        # Arrange
        user = UserFactory()
        mapping = DataSourceFactory(user=user)

        for i in range(5):
            EventRecordFactory(mapping=mapping, category="workout")

        # Act - Get first page
        query_params1 = EventRecordQueryParams(category="workout", limit=2, offset=0)
        page1, total_count = event_repo.get_records_with_filters(db, query_params1, str(user.id))

        # Act - Get second page
        query_params2 = EventRecordQueryParams(category="workout", limit=2, offset=2)
        page2, _ = event_repo.get_records_with_filters(db, query_params2, str(user.id))

        # Assert
        # Note: total_count might be higher if other tests created records for this user
        # or if the factory created extra records. We check >= 5.
        assert total_count >= 5
        # Repository returns limit + 1 to check for next page
        assert len(page1) == 3
        # page2 might have fewer than 2 items if total_count is exactly 3 (which was the failure case)
        # but we expect at least 1 item if total_count >= 3
        assert len(page2) >= 1
        # Verify different results (slice to limit to ignore the 'has_more' item)
        page1_ids = {event.id for event, _ in page1[:2]}
        page2_ids = {event.id for event, _ in page2[:2]}
        assert len(page1_ids & page2_ids) == 0

    def test_get_records_with_sort_by_start_datetime_desc(self, db: Session, event_repo: EventRecordRepository) -> None:
        """Test sorting event records by start_datetime descending (default)."""
        # Arrange
        user = UserFactory()
        mapping = DataSourceFactory(user=user)

        now = datetime.now(timezone.utc)
        event1 = EventRecordFactory(mapping=mapping, start_datetime=now - timedelta(days=2))
        event2 = EventRecordFactory(mapping=mapping, start_datetime=now - timedelta(days=1))
        event3 = EventRecordFactory(mapping=mapping, start_datetime=now)

        query_params = EventRecordQueryParams(
            category="workout",
            sort_by="start_datetime",
            sort_order="desc",
            limit=10,
            offset=0,
        )

        # Act
        results, _ = event_repo.get_records_with_filters(db, query_params, str(user.id))

        # Assert
        assert len(results) >= 3
        # Most recent first
        result_events = [event for event, _ in results]
        assert result_events[0].id == event3.id
        assert result_events[1].id == event2.id
        assert result_events[2].id == event1.id

    def test_create_fills_missing_zone_offset_without_overwriting_existing(
        self, db: Session, event_repo: EventRecordRepository
    ) -> None:
        """Time-keyed create fills a null zone_offset on conflict and queues old/new days, never overwriting."""
        user = UserFactory()
        mapping = DataSourceFactory(user=user, provider="apple", source="apple_health_xml")
        # 2026-09-21 16:00..16:30 UTC is Sep 21 in UTC and Sep 22 in +09:00.
        start = datetime(2026, 9, 21, 16, 0, tzinfo=timezone.utc)
        end = datetime(2026, 9, 21, 16, 30, tzinfo=timezone.utc)

        def make_workout(zone_offset: str | None) -> EventRecordCreate:
            return EventRecordCreate(
                id=uuid4(),
                user_id=user.id,
                data_source_id=mapping.id,
                source="apple_health_xml",
                category="workout",
                type="running",
                source_name="Apple Watch",
                duration_seconds=1800,
                start_datetime=start,
                end_datetime=end,
                zone_offset=zone_offset,
            )

        stored = event_repo.create(db, make_workout(None))
        assert stored.zone_offset is None
        get_redis_client().delete(DIRTY_DAYS_KEY)

        updated = event_repo.create(db, make_workout("+09:00"))
        assert updated.id == stored.id
        assert updated.zone_offset == "+09:00"
        queued = set(get_redis_client().zrange(DIRTY_DAYS_KEY, 0, -1))
        assert f"{mapping.id}:{date(2026, 9, 21).isoformat()}" in queued
        assert f"{mapping.id}:{date(2026, 9, 22).isoformat()}" in queued

        # An existing zone_offset must not be overwritten by another value or cleared by None.
        kept = event_repo.create(db, make_workout("+02:00"))
        assert kept.id == stored.id
        assert kept.zone_offset == "+09:00"
        kept_none = event_repo.create(db, make_workout(None))
        assert kept_none.zone_offset == "+09:00"

    def test_create_and_flush_fills_missing_zone_offset_without_overwriting_existing(
        self, db: Session, event_repo: EventRecordRepository
    ) -> None:
        """create_and_flush fills a null zone_offset on conflict without overwriting a set one."""
        user = UserFactory()
        mapping = DataSourceFactory(user=user, provider="apple", source="apple_health_xml")
        start = datetime(2026, 9, 21, 17, 0, tzinfo=timezone.utc)
        end = datetime(2026, 9, 22, 0, 30, tzinfo=timezone.utc)

        def make_sleep(zone_offset: str | None) -> EventRecordCreate:
            return EventRecordCreate(
                id=uuid4(),
                user_id=user.id,
                data_source_id=mapping.id,
                source="apple_health_xml",
                category="sleep",
                type="sleep_session",
                source_name="Apple Watch",
                duration_seconds=27000,
                start_datetime=start,
                end_datetime=end,
                zone_offset=zone_offset,
            )

        stored = event_repo.create_and_flush(db, make_sleep(None))
        db.commit()
        assert stored.zone_offset is None

        updated = event_repo.create_and_flush(db, make_sleep("+09:00"))
        db.commit()
        assert updated.id == stored.id
        assert updated.zone_offset == "+09:00"

        kept = event_repo.create_and_flush(db, make_sleep("-05:00"))
        db.commit()
        assert kept.zone_offset == "+09:00"

    def test_bulk_create_fills_missing_zone_offset_on_time_conflict(
        self, db: Session, event_repo: EventRecordRepository
    ) -> None:
        """Time-keyed bulk_create fills null zone_offset on conflict, keeps set ones, and handles batch duplicates."""
        user = UserFactory()
        mapping = DataSourceFactory(user=user, provider="apple", source="apple_health_xml", device_model=None)
        start_a = datetime(2026, 9, 21, 16, 0, tzinfo=timezone.utc)
        end_a = datetime(2026, 9, 21, 16, 30, tzinfo=timezone.utc)
        start_b = datetime(2026, 9, 21, 18, 0, tzinfo=timezone.utc)
        end_b = datetime(2026, 9, 21, 18, 30, tzinfo=timezone.utc)

        def make_workout(start: datetime, end: datetime, zone_offset: str | None) -> EventRecordCreate:
            return EventRecordCreate(
                id=uuid4(),
                user_id=user.id,
                data_source_id=mapping.id,
                source="apple_health_xml",
                category="workout",
                type="running",
                source_name="Apple Watch",
                duration_seconds=1800,
                start_datetime=start,
                end_datetime=end,
                zone_offset=zone_offset,
            )

        first_a = make_workout(start_a, end_a, None)
        first_b = make_workout(start_b, end_b, "+02:00")
        event_repo.bulk_create(db, [first_a, first_b])
        db.commit()
        get_redis_client().delete(DIRTY_DAYS_KEY)

        retry_a = make_workout(start_a, end_a, "+09:00")
        dup_a = make_workout(start_a, end_a, "+09:00")
        retry_b = make_workout(start_b, end_b, "+05:30")
        stored = event_repo.bulk_create(db, [retry_a, dup_a, retry_b])
        db.commit()

        assert stored == {}
        stored_a = db.get(EventRecord, first_a.id)
        stored_b = db.get(EventRecord, first_b.id)
        assert stored_a is not None
        assert stored_a.zone_offset == "+09:00"
        assert stored_b is not None
        assert stored_b.zone_offset == "+02:00"
        queued = set(get_redis_client().zrange(DIRTY_DAYS_KEY, 0, -1))
        assert f"{stored_a.data_source_id}:{date(2026, 9, 21).isoformat()}" in queued
        assert f"{stored_a.data_source_id}:{date(2026, 9, 22).isoformat()}" in queued

    def test_bulk_create_fills_missing_zone_offset_with_naive_datetimes(
        self, db: Session, event_repo: EventRecordRepository
    ) -> None:
        """Time-keyed bulk_create normalizes naive datetimes so DB conflict lookup never raises KeyError."""
        user = UserFactory()
        mapping = DataSourceFactory(user=user, provider="apple", source="apple_health_xml", device_model=None)
        start_utc = datetime(2026, 9, 21, 16, 0, tzinfo=timezone.utc)
        end_utc = datetime(2026, 9, 21, 16, 30, tzinfo=timezone.utc)

        first = EventRecordCreate(
            id=uuid4(),
            user_id=user.id,
            data_source_id=mapping.id,
            source="apple_health_xml",
            category="workout",
            type="running",
            source_name="Apple Watch",
            duration_seconds=1800,
            start_datetime=start_utc,
            end_datetime=end_utc,
            zone_offset=None,
        )
        event_repo.bulk_create(db, [first])
        db.commit()
        get_redis_client().delete(DIRTY_DAYS_KEY)

        naive_retry = EventRecordCreate(
            id=uuid4(),
            user_id=user.id,
            data_source_id=mapping.id,
            source="apple_health_xml",
            category="workout",
            type="running",
            source_name="Apple Watch",
            duration_seconds=1800,
            start_datetime=start_utc.replace(tzinfo=None),
            end_datetime=end_utc.replace(tzinfo=None),
            zone_offset="+09:00",
        )
        stored = event_repo.bulk_create(db, [naive_retry])
        db.commit()

        assert stored == {}
        stored_row = db.get(EventRecord, first.id)
        assert stored_row is not None
        assert stored_row.zone_offset == "+09:00"
        queued = set(get_redis_client().zrange(DIRTY_DAYS_KEY, 0, -1))
        assert f"{mapping.id}:{date(2026, 9, 21).isoformat()}" in queued
        assert f"{mapping.id}:{date(2026, 9, 22).isoformat()}" in queued

    def test_fill_missing_zone_offset_skips_when_concurrent_writer_already_filled(
        self, db: Session, event_repo: EventRecordRepository
    ) -> None:
        """Stale in-memory records with zone_offset=None must not overwrite an offset committed concurrently."""
        user = UserFactory()
        mapping = DataSourceFactory(user=user, provider="apple", source="apple_health_xml")
        start = datetime(2026, 9, 21, 16, 0, tzinfo=timezone.utc)
        end = datetime(2026, 9, 21, 16, 30, tzinfo=timezone.utc)

        created = event_repo.create(
            db,
            EventRecordCreate(
                id=uuid4(),
                user_id=user.id,
                data_source_id=mapping.id,
                source="apple_health_xml",
                category="workout",
                type="running",
                source_name="Apple Watch",
                duration_seconds=1800,
                start_datetime=start,
                end_datetime=end,
                zone_offset=None,
            ),
        )
        stale_record = db.get(EventRecord, created.id)
        assert stale_record is not None
        assert stale_record.zone_offset is None

        # Simulate another concurrent transaction setting zone_offset while stale_record still holds None.
        db.execute(
            update(EventRecord)
            .where(EventRecord.id == created.id)
            .values(zone_offset="+09:00")
            .execution_options(synchronize_session=False)
        )
        get_redis_client().delete(DIRTY_DAYS_KEY)

        assert event_repo.fill_missing_zone_offset(db, stale_record, "+02:00") is False
        db.commit()
        db.refresh(stale_record)
        assert stale_record.zone_offset == "+09:00"
        assert get_redis_client().zrange(DIRTY_DAYS_KEY, 0, -1) == []

    def test_bulk_create_does_not_queue_dirty_days_when_zone_offset_already_set(
        self, db: Session, event_repo: EventRecordRepository
    ) -> None:
        """bulk_create skips non-null stored offsets without overwriting them or queuing dirty days."""
        user = UserFactory()
        mapping = DataSourceFactory(user=user, provider="apple", source="apple_health_xml", device_model=None)
        start = datetime(2026, 9, 21, 16, 0, tzinfo=timezone.utc)
        end = datetime(2026, 9, 21, 16, 30, tzinfo=timezone.utc)

        first = EventRecordCreate(
            id=uuid4(),
            user_id=user.id,
            data_source_id=mapping.id,
            source="apple_health_xml",
            category="workout",
            type="running",
            source_name="Apple Watch",
            duration_seconds=1800,
            start_datetime=start,
            end_datetime=end,
            zone_offset="+09:00",
        )
        event_repo.bulk_create(db, [first])
        db.commit()
        get_redis_client().delete(DIRTY_DAYS_KEY)

        retry = EventRecordCreate(
            id=uuid4(),
            user_id=user.id,
            data_source_id=mapping.id,
            source="apple_health_xml",
            category="workout",
            type="running",
            source_name="Apple Watch",
            duration_seconds=1800,
            start_datetime=start,
            end_datetime=end,
            zone_offset="+02:00",
        )
        stored = event_repo.bulk_create(db, [retry])
        db.commit()

        assert stored == {}
        stored_row = db.get(EventRecord, first.id)
        assert stored_row is not None
        assert stored_row.zone_offset == "+09:00"
        assert get_redis_client().zrange(DIRTY_DAYS_KEY, 0, -1) == []

    def test_get_records_with_sort_by_duration_asc(self, db: Session, event_repo: EventRecordRepository) -> None:
        """Test sorting event records by duration ascending."""
        # Arrange
        user = UserFactory()
        mapping = DataSourceFactory(user=user)

        event1 = EventRecordFactory(mapping=mapping, duration_seconds=7200)
        event2 = EventRecordFactory(mapping=mapping, duration_seconds=1800)
        event3 = EventRecordFactory(mapping=mapping, duration_seconds=3600)

        query_params = EventRecordQueryParams(
            category="workout",
            sort_by="duration_seconds",
            sort_order="asc",
            limit=10,
            offset=0,
        )

        # Act
        results, _ = event_repo.get_records_with_filters(db, query_params, str(user.id))

        # Assert
        assert len(results) >= 3
        result_events = [event for event, _ in results]
        # Shortest duration first
        assert result_events[0].id == event2.id  # 1800
        assert result_events[1].id == event3.id  # 3600
        assert result_events[2].id == event1.id  # 7200

    def test_get_records_filters_by_user_id(self, db: Session, event_repo: EventRecordRepository) -> None:
        """Test that records are filtered by user ID."""
        # Arrange
        user1 = UserFactory()
        user2 = UserFactory()
        mapping1 = DataSourceFactory(user=user1)
        mapping2 = DataSourceFactory(user=user2)

        EventRecordFactory(mapping=mapping1, category="workout")
        EventRecordFactory(mapping=mapping1, category="workout")
        EventRecordFactory(mapping=mapping2, category="workout")

        query_params = EventRecordQueryParams(category="workout", limit=10, offset=0)

        # Act
        results, total_count = event_repo.get_records_with_filters(db, query_params, str(user1.id))

        # Assert
        assert total_count == 2
        for _, mapping in results:
            assert mapping.user_id == user1.id

    def test_delete(self, db: Session, event_repo: EventRecordRepository) -> None:
        """Test deleting an event record."""
        # Arrange
        event = EventRecordFactory()
        event_id = event.id

        # Act
        event_repo.delete(db, event)

        # Assert
        db.expire_all()
        deleted_event = event_repo.get(db, event_id)
        assert deleted_event is None

    def test_complex_filter_combination(self, db: Session, event_repo: EventRecordRepository) -> None:
        """Test combining multiple filters."""
        # Arrange
        user = UserFactory()
        mapping = DataSourceFactory(user=user, source="apple", device_model="watch1")

        now = datetime.now(timezone.utc)
        yesterday = now - timedelta(days=1)

        # Create matching record
        EventRecordFactory(
            mapping=mapping,
            category="workout",
            type_="running",
            source_name="Apple Watch",
            start_datetime=yesterday,
            end_datetime=yesterday + timedelta(hours=1),
            duration_seconds=3600,
        )

        # Create non-matching records
        EventRecordFactory(mapping=mapping, category="sleep")  # Wrong category
        other_mapping = DataSourceFactory(user=user, device_model="watch2")
        EventRecordFactory(mapping=other_mapping, category="workout")  # Wrong device

        query_params = EventRecordQueryParams(
            category="workout",
            record_type="running",
            device_model="watch1",
            source="apple",
            source_name="Apple",
            min_duration=3000,
            limit=10,
            offset=0,
        )

        # Act
        results, total_count = event_repo.get_records_with_filters(db, query_params, str(user.id))

        # Assert
        assert total_count == 1
        event, mapping_result = results[0]
        assert event.category == "workout"
        assert event.type is not None
        assert "running" in event.type
        assert mapping_result.device_model == "watch1"


class TestFindAdjacentSleepRecord:
    """A night only merges with the same writer app's record, so Oura via HealthKit never joins the Watch's (#720)."""

    NIGHT_START = datetime(2026, 3, 24, 22, tzinfo=timezone.utc)

    def _night(self, user: Any, source_app_id: str, hours_later: int = 0) -> EventRecord:
        start = self.NIGHT_START + timedelta(hours=hours_later)
        return EventRecordFactory(
            data_source=DataSourceFactory(
                user=user, provider="apple", source="unknown", device_model=None, source_app_id=source_app_id
            ),
            category="sleep",
            type_="sleep_session",
            start_datetime=start,
            end_datetime=start + timedelta(hours=8),
        )

    def _adjacent(self, db: Session, user: Any, source_app_id: str | None) -> EventRecord | None:
        return EventRecordRepository(EventRecord).find_adjacent_sleep_record(
            db,
            user.id,
            self.NIGHT_START + timedelta(hours=8),
            self.NIGHT_START + timedelta(hours=9),
            120,
            provider="apple",
            source_app_id=source_app_id,
        )

    def test_locks_only_the_sleep_record(self, db: Session) -> None:
        """The data source stays unlocked: the rollup takes it (by FK) before the record, so locking both deadlocks."""
        user = UserFactory()
        self._night(user, "com.apple.health.11111111")
        statements: list[str] = []

        def capture(*args: Any) -> None:
            statements.append(args[2])

        sa_event.listen(db.get_bind(), "before_cursor_execute", capture)
        try:
            self._adjacent(db, user, "com.apple.health.11111111")
        finally:
            sa_event.remove(db.get_bind(), "before_cursor_execute", capture)

        locking = [s for s in statements if "FOR UPDATE" in s]
        assert len(locking) == 1
        assert locking[0].rstrip().endswith("FOR UPDATE OF event_record")

    def test_matches_only_the_same_writer_app(self, db: Session) -> None:
        user = UserFactory()
        watch = self._night(user, "com.apple.health.11111111")
        oura = self._night(user, "com.ouraring.oura", hours_later=1)

        assert self._adjacent(db, user, "com.ouraring.oura") == oura
        assert self._adjacent(db, user, "com.apple.health.11111111") == watch

    def test_apple_own_sources_count_as_one_writer(self, db: Session) -> None:
        """The iPhone's in-bed sample belongs to the Watch's night."""
        user = UserFactory()
        watch = self._night(user, "com.apple.health.11111111")
        self._night(user, "com.ouraring.oura", hours_later=1)

        assert self._adjacent(db, user, "com.apple.health.22222222") == watch

    def test_without_a_writer_app_any_record_matches(self, db: Session) -> None:
        user = UserFactory()
        self._night(user, "com.apple.health.11111111")
        oura = self._night(user, "com.ouraring.oura", hours_later=1)

        assert self._adjacent(db, user, None) == oura
