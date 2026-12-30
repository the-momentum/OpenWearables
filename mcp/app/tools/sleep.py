"""Sleep statistics over complete date ranges and caller-sized detail responses."""

import heapq
import logging
from typing import Annotated, Any

from fastmcp import FastMCP
from pydantic import Field

from app.services.api_client import client
from app.services.exceptions import NotFoundError, OpenWearablesError
from app.utils import normalize_datetime

logger = logging.getLogger(__name__)

# Stop pathological queries without reporting partial statistics as a complete period.
_MAX_PAGES = 100
sleep_router = FastMCP(name="Sleep Tools")


@sleep_router.tool
async def get_sleep_summary(
    user_id: str,
    start_date: str,
    end_date: str,
    record_limit: Annotated[int, Field(ge=0, strict=True)] = 100,
) -> dict:
    """Get statistics for all nights in a date range, plus the latest requested detail records.

    Args:
        user_id: UUID discovered with get_users.
        start_date: First wake-up date, YYYY-MM-DD (inclusive).
        end_date: Last wake-up date, YYYY-MM-DD (inclusive).
        record_limit: Number of latest daily detail records to return, default 100.
            Set 0 for statistics only, or explicitly request more. This never limits
            the nights used in summary statistics. Large values consume more context.

    Returns:
        user, period, summary for all nights in the requested range, records ordered
        newest first, and truncated (true only when detail records were omitted).
        Each detail preserves backend metrics: stage totals in minutes, efficiency,
        overnight vitals, naps and sessions. Null means the provider did not report it.
        Source is the provider name; source_details retains the complete source object.
        start_datetime/end_datetime are normalized ISO timestamps. duration_minutes
        excludes naps and awake time, except backend sessions without stored sleep
        duration use their full start-to-end time. The summary dates a night by when
        it ended; use get_sleep_events for individual stage intervals, whose date
        filter instead uses session start. Narrow the range for older detail records.
        If backend pagination cannot finish safely, an error is returned rather than
        incomplete statistics.
    """
    if type(record_limit) is not int or record_limit < 0:
        return {"error": "record_limit must be a non-negative integer"}
    try:
        try:
            user_data = await client.get_user(user_id)
            user = {
                key: str(user_data.get(key)) if key == "id" else user_data.get(key)
                for key in ("id", "first_name", "last_name")
            }
        except NotFoundError as e:
            return {"error": f"User not found: {user_id}", "details": str(e)}

        latest: list[tuple[str, int, dict[str, Any]]] = []
        total_nights = 0
        duration_count = 0
        duration_sum = 0
        minimum = maximum = None
        cursor = None
        seen_cursors = set()
        for _ in range(_MAX_PAGES):
            response = await client.get_sleep_summaries(user_id, start_date, end_date, cursor=cursor)
            for record in response.get("data", []):
                total_nights += 1
                duration = record.get("duration_minutes")
                if duration is not None:
                    duration_count += 1
                    duration_sum += duration
                    minimum = duration if minimum is None else min(minimum, duration)
                    maximum = duration if maximum is None else max(maximum, duration)
                if record_limit:
                    date_key = str(record.get("date") or "")
                    item = (date_key, total_nights, record)
                    if len(latest) < record_limit:
                        heapq.heappush(latest, item)
                    else:
                        heapq.heappushpop(latest, item)
            pagination = response.get("pagination") or {}
            cursor = pagination.get("next_cursor")
            if not cursor:
                if pagination.get("has_more"):
                    raise OpenWearablesError("Sleep pagination reports more records but provides no next_cursor")
                break
            if cursor in seen_cursors:
                raise OpenWearablesError("Sleep pagination returned a repeated cursor")
            seen_cursors.add(cursor)
        else:
            raise OpenWearablesError("Sleep history exceeds the pagination safety limit; request a narrower date range")

        records = []
        for _, _, record in sorted(latest, key=lambda item: (item[0], item[1]), reverse=True):
            record_out = dict(record)
            source = record_out.pop("source", None)
            record_out["date"] = str(record_out.get("date"))
            record_out["start_datetime"] = normalize_datetime(record_out.pop("start_time", None))
            record_out["end_datetime"] = normalize_datetime(record_out.pop("end_time", None))
            record_out["source"] = source.get("provider") if isinstance(source, dict) else source
            record_out["source_details"] = source
            records.append(record_out)
        return {
            "user": user,
            "period": {"start": start_date, "end": end_date},
            "records": records,
            "summary": {
                "total_nights": total_nights,
                "nights_with_data": duration_count,
                "avg_duration_minutes": round(duration_sum / duration_count) if duration_count else None,
                "min_duration_minutes": minimum,
                "max_duration_minutes": maximum,
            },
            "truncated": total_nights > len(records),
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
    limit: Annotated[int, Field(ge=1, le=30, strict=True)] = 10,
    cursor: str | None = None,
) -> dict:
    """Read sleep sessions starting on/after start_date and ending before midnight following end_date.

    Args:
        user_id: UUID discovered with get_users.
        start_date: Lower bound on session start, YYYY-MM-DD (at or after midnight).
        end_date: Upper bound on session end, YYYY-MM-DD (strictly before the next midnight).
        include_stages: Include ordered awake/light/deep/REM intervals, default true.
        limit: Sessions per page, 1-30, default 10.
        cursor: pagination.next_cursor from the previous response; omit for page one.

    Returns the unmodified backend page including data, pagination and metadata.
    Sessions must start on or after start_date and end strictly before midnight
    following end_date; overlapping-window matching is not enabled. Summaries
    instead date nights by when they ended. A January 28-only query excludes a
    session starting January 28 at 23:00 and ending January 29 at 07:00; include
    January 29 as end_date to retrieve it. For an overnight session ending on a
    wake-up day, include its previous start day as start_date. Per-session source selection avoids counting
    overlapping recordings from multiple devices twice on backends that support it.
    Follow pagination.next_cursor until absent for further pages. Missing fields
    remain null. Stage intervals are wearable estimates, not measured sleep latency.
    """
    if type(limit) is not int or not 1 <= limit <= 30:
        return {"error": "limit must be between 1 and 30"}
    try:
        return await client.get_sleep_events(user_id, start_date, end_date, include_stages, limit, cursor)
    except OpenWearablesError as e:
        return {"error": str(e)}
    except Exception as e:
        logger.exception(f"Unexpected error in get_sleep_events: {e}")
        return {"error": f"Failed to fetch sleep events: {e}"}
