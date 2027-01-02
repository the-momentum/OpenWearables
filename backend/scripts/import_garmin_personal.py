"""Import Garmin Personal API daily summaries for an existing Open Wearables user."""

import argparse
from datetime import date, timedelta
from getpass import getpass
from typing import Any
from uuid import UUID

import httpx

from app.database import SessionLocal
from app.models.user import User
from app.services.providers.garmin.strategy import GarminStrategy

BASE_URL = "https://personal.connectapi.garmin.com"


def to_garmin_daily(summary: dict[str, Any], day: date) -> dict[str, Any]:
    """Translate Personal API daily fields to the existing Garmin ingestion format."""
    return {
        "calendarDate": day.isoformat(),
        "steps": summary.get("totalSteps"),
        "distanceInMeters": summary.get("wellnessDistanceMeters"),
        "activeKilocalories": summary.get("activeKilocalories"),
        "bmrKilocalories": summary.get("bmrKilocalories"),
        "restingHeartRateInBeatsPerMinute": summary.get("restingHeartRate"),
        "floorsClimbed": summary.get("floorsAscended"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("user_id", type=UUID, help="Existing Open Wearables user UUID")
    parser.add_argument("--days", type=int, default=30, help="Days to import, including today (1–365)")
    args = parser.parse_args()
    if not 1 <= args.days <= 365:
        parser.error("--days must be between 1 and 365")
    with SessionLocal() as db:
        if db.get(User, args.user_id) is None:
            parser.error("User does not exist. Create a user in Open Wearables first.")

    key = getpass("Garmin Personal API key (input is hidden): ").strip()
    if not key:
        parser.error("A Garmin Personal API key is required")
    summaries = []
    with httpx.Client(base_url=BASE_URL, timeout=30) as client:
        response = client.post(
            "/personalapitoken-service/personal-api/personal-api-key/token",
            headers={"Authorization": f"ApiKey {key}"},
        )
        if response.is_error:
            raise SystemExit(f"Garmin authentication failed (HTTP {response.status_code}).")
        token = response.text.strip()
        for offset in range(args.days):
            day = date.today() - timedelta(days=offset)
            response = client.get(
                "/usersummary-service/usersummary/daily",
                params={"calendarDate": day.isoformat()},
                headers={"Authorization": f"Bearer {token}", "Accept": "*/*"},
            )
            if response.status_code == 204:
                continue
            if response.is_error:
                raise SystemExit(f"Garmin request failed for {day} (HTTP {response.status_code}); nothing imported.")
            data = response.json()
            if isinstance(data, dict) and data:
                summaries.append(to_garmin_daily(data, day))

    with SessionLocal() as db:
        handler = GarminStrategy().data_247
        counts = handler.process_items_batch(db, args.user_id, "dailies", summaries)
        db.commit()
    print(f"Imported {len(summaries)} daily summaries for user {args.user_id}. Result: {counts}")


if __name__ == "__main__":
    main()
