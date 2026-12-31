"""Discover which health data actually exists before interpreting an empty query."""

import logging

from fastmcp import FastMCP

from app.services.api_client import client
from app.services.exceptions import OpenWearablesError

logger = logging.getLogger(__name__)
coverage_router = FastMCP(name="Data Coverage Tools")


@coverage_router.tool
async def get_data_coverage(
    user_id: str,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict:
    """Get metric and provider counts within an optional date window.

    Omit dates to inspect all stored history, or supply start_date/end_date to inspect
    a period. The response has counts, not earliest/latest dates or historical date
    bounds. Check this before claiming a metric has never synced. Then read sleep
    summaries/events or get_timeseries for the actual records. For HRV, resting heart
    rate, respiratory rate and other daily metrics, try timeseries resolution='1day'
    before treating an empty raw query as missing data. Coverage describes the backend,
    not everything still on the phone or in the wearable vendor's application.
    The response is passed through without dropping provider or metric details.
    """
    try:
        return await client.get_data_coverage(user_id, start_date, end_date)
    except OpenWearablesError as e:
        return {"error": str(e)}
    except Exception as e:
        logger.exception(f"Unexpected error in get_data_coverage: {e}")
        return {"error": f"Failed to fetch data coverage: {e}"}
