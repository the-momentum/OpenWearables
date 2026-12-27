"""MCP tools for querying sleep records."""

import logging

from fastmcp import FastMCP

from app.services.api_client import client
from app.services.exceptions import NotFoundError, OpenWearablesError
from app.utils import normalize_datetime

logger = logging.getLogger(__name__)

# Bound each summary response to 1,000 daily records. Callers can resume with the cursor.
_MAX_PAGES = 10

# Create router for sleep-related tools
sleep_router = FastMCP(name="Sleep Tools")


@sleep_router.tool
async def get_sleep_summary(
    user_id: str,
    start_date: str,
    end_date: str,
    cursor: str | None = None,
) -> dict:
    """
    Get daily sleep summaries for a user within a date range.

    This tool retrieves daily sleep summaries including start time, end time,
    duration, and per-night sleep-stage totals (awake, light, deep, and REM
    minutes), plus the other per-day metrics the backend returns. `stages` is
    null when the wearable does not report sleep stages.

    Args:
        user_id: UUID of the user. Use get_users to discover available users.
        start_date: Start date in YYYY-MM-DD format.
                    Example: "2026-01-01"
        end_date: End date in YYYY-MM-DD format.
                  Example: "2026-01-07"
        cursor: Resume a truncated response using its next_cursor. Omit to start at the first page.

    Returns:
        A dictionary containing:
        - user: Information about the user (id, first_name, last_name)
        - period: The date range queried (start, end)
        - records: List of sleep records, one per day, carrying every field the
          backend returns (stages, efficiency_percent, time_in_bed_minutes,
          total_duration_minutes, sessions, naps, HRV/SpO2, ...). See the values
          passed through below; fields the provider does not report are null.
        - summary: Aggregate statistics (avg_duration, total_nights, etc.)
        - truncated: Whether more records remain. Statistics cover only the returned records.
        - next_cursor: Pass this back as cursor to continue a truncated result.

    Example response:
        {
            "user": {"id": "uuid-1", "first_name": "John", "last_name": "Doe"},
            "period": {"start": "2026-01-05", "end": "2026-01-12"},
            "records": [
                {
                    "date": "2026-01-11",
                    "start_datetime": "2026-01-11T23:15:00+00:00",
                    "end_datetime": "2026-01-12T07:30:00+00:00",
                    "zone_offset": "+00:00",
                    "duration_minutes": 465,
                    "total_duration_minutes": 490,
                    "time_in_bed_minutes": 495,
                    "efficiency_percent": 93.9,
                    "stages": {
                        "awake_minutes": 30,
                        "light_minutes": 235,
                        "deep_minutes": 90,
                        "rem_minutes": 140
                    },
                    "interruptions_count": 3,
                    "nap_count": 1,
                    "nap_duration_minutes": 25,
                    "sessions": [{"start_time": "...", "end_time": "...", "duration_minutes": 465, "is_nap": false}],
                    "avg_heart_rate_bpm": 58,
                    "avg_hrv_sdnn_ms": 45.2,
                    "avg_spo2_percent": 96.5,
                    "source": "whoop"
                }
            ],
            "summary": {
                "total_nights": 7,
                "nights_with_data": 6,
                "avg_duration_minutes": 465,
                "min_duration_minutes": 360,
                "max_duration_minutes": 540
            }
        }

    Notes for LLMs:
        - Call get_users first to get the user_id.
        - Calculate dates based on user queries:
          "last week" → start_date = 7 days ago, end_date = today
          "January 2026" → start_date = "2026-01-01", end_date = "2026-01-31"
        - duration_minutes is time asleep in the main sleep, in minutes, naps excluded. Awake time
          is excluded too, except for sessions with no stored time asleep, which count with their
          full start-to-end time.
        - The 'date' field is based on end_datetime (when the user woke up), not when they fell asleep.
        - start_datetime and end_datetime are full ISO 8601 timestamps. Sleep typically
          spans midnight, so end_datetime is often the day after start_datetime.
        - 'stages' holds the night's totals in minutes when the wearable reports sleep
          stages; it is null for providers that do not. Use it to answer deep/REM/light
          questions.
        - For the individual stage segments (the order the stages occurred in) use the
          sleep-stage intervals from the events API; this tool returns per-day totals only.
        - The 'source' field indicates which wearable provided the data (whoop, garmin, etc.)
    """
    try:
        # Fetch user details
        try:
            user_data = await client.get_user(user_id)
            user = {
                "id": str(user_data.get("id")),
                "first_name": user_data.get("first_name"),
                "last_name": user_data.get("last_name"),
            }
        except NotFoundError as e:
            return {"error": f"User not found: {user_id}", "details": str(e)}

        records_data = []
        seen_cursors = {cursor} if cursor else set()
        for _ in range(_MAX_PAGES):
            sleep_response = await client.get_sleep_summaries(
                user_id=user_id,
                start_date=start_date,
                end_date=end_date,
                cursor=cursor,
            )
            records_data.extend(sleep_response.get("data", []))
            pagination = sleep_response.get("pagination") or {}
            cursor = pagination.get("next_cursor") or None
            if not cursor:
                if pagination.get("has_more"):
                    raise OpenWearablesError("Sleep pagination reports more records but provides no next_cursor")
                break
            if cursor in seen_cursors:
                raise OpenWearablesError("Sleep pagination returned a repeated cursor")
            seen_cursors.add(cursor)

        # Transform records
        records = []
        durations = []

        for record in records_data:
            duration = record.get("duration_minutes")
            if duration is not None:
                durations.append(duration)

            # Carry the whole summary through instead of listing fields: the endpoint
            # already returns the stage totals and the other per-day metrics, and
            # rebuilding the record here is what silently dropped them.
            record_out = dict(record)
            source = record_out.pop("source", None)
            record_out["date"] = str(record_out.get("date"))
            record_out["start_datetime"] = normalize_datetime(record_out.pop("start_time", None))
            record_out["end_datetime"] = normalize_datetime(record_out.pop("end_time", None))
            record_out["source"] = source.get("provider") if isinstance(source, dict) else source
            record_out["source_details"] = source
            records.append(record_out)

        # Calculate summary statistics
        summary = {
            "total_nights": len(records),
            "nights_with_data": len(durations),
            "avg_duration_minutes": None,
            "min_duration_minutes": None,
            "max_duration_minutes": None,
        }

        if durations:
            avg = sum(durations) / len(durations)
            summary.update(
                {
                    "avg_duration_minutes": round(avg),
                    "min_duration_minutes": min(durations),
                    "max_duration_minutes": max(durations),
                }
            )

        return {
            "user": user,
            "period": {"start": start_date, "end": end_date},
            "records": records,
            "summary": summary,
            "truncated": cursor is not None,
            "next_cursor": cursor,
        }

    except OpenWearablesError as e:
        logger.error(f"API error in get_sleep_summary: {e}")
        return {"error": str(e)}
    except Exception as e:
        logger.exception(f"Unexpected error in get_sleep_summary: {e}")
        return {"error": f"Failed to fetch sleep summary: {e}"}


@sleep_router.tool
async def get_sleep_events(
    user_id: str,
    start_date: str,
    end_date: str,
    include_stages: bool = True,
    limit: int = 10,
    cursor: str | None = None,
) -> dict:
    """Get one unmodified page of detailed sleep sessions and optional sleep-stage intervals.

    Use get_sleep_summary for daily comparisons. Use this tool for the actual ordered
    awake/light/deep/REM segments, naps, timestamps, source details, and other fields
    stored on each session. Missing provider fields remain null; they are not inferred.
    Date-only start_date/end_date values include both boundary days, as defined by
    the backend. Limit is 1-100 sessions (default 10) to bound timeline response size.
    Follow pagination.next_cursor until absent to read every page. Multiple sources
    can report the same session: inspect source details before counting sessions.
    Raw stage intervals are wearable estimates, not a diagnosis or a measured sleep latency.
    """
    if not 1 <= limit <= 100:
        return {"error": "limit must be between 1 and 100"}
    try:
        return await client.get_sleep_events(user_id, start_date, end_date, include_stages, limit, cursor)
    except OpenWearablesError as e:
        return {"error": str(e)}
    except Exception as e:
        logger.exception(f"Unexpected error in get_sleep_events: {e}")
        return {"error": f"Failed to fetch sleep events: {e}"}
