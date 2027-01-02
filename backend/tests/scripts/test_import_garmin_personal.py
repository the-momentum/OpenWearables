from datetime import date
from uuid import uuid4

from app.services.providers.garmin.strategy import GarminStrategy
from scripts.import_garmin_personal import to_garmin_daily


def test_personal_daily_maps_to_existing_garmin_samples() -> None:
    user_id = uuid4()
    payload = {
        "totalSteps": 8300,
        "wellnessDistanceMeters": 6200,
        "activeKilocalories": 345,
        "bmrKilocalories": 1450,
        "restingHeartRate": 55,
        "floorsAscended": 4,
    }
    handler = GarminStrategy().data_247
    normalized, _ = handler.normalize_dailies(to_garmin_daily(payload, date(2026, 12, 20)), user_id)
    samples = handler._build_dailies_samples(user_id, normalized)
    values = {sample.series_type.value: float(sample.value) for sample in samples}
    assert values == {
        "steps": 8300,
        "distance_walking_running": 6200,
        "active_energy": 345,
        "basal_energy": 1450,
        "resting_heart_rate": 55,
        "flights_climbed": 4,
    }
