"""Full-range sleep statistics with caller-selected detail budgets."""

from collections.abc import Awaitable, Callable
from datetime import date, timedelta

import pytest
from fastmcp import Client
from pytest_httpx import HTTPXMock

from app.tools import sleep
from app.tools.coverage import get_data_coverage
from app.tools.sleep import get_sleep_events, get_sleep_summary

USER_ID = "00000000-0000-0000-0000-000000000000"
USER_URL = f"https://api.test.com/api/v1/users/{USER_ID}"
START, END = "2020-01-01", "2060-12-31"
DATES = f"start_date={START}&end_date={END}"


def add_user(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(method="GET", url=USER_URL, json={"id": USER_ID})


def nights(count: int) -> list[dict]:
    return [
        {
            "date": (date(2025, 1, 1) + timedelta(days=i)).isoformat(),
            "duration_minutes": 400 + i,
            "stages": {"rem_minutes": 90},
        }
        for i in range(count)
    ]


def add_pages(httpx_mock: HTTPXMock, records: list[dict]) -> None:
    add_user(httpx_mock)
    for offset in range(0, max(1, len(records)), 100):
        cursor = f"&cursor=page{offset // 100 + 1}" if offset else ""
        next_cursor = f"page{offset // 100 + 2}" if offset + 100 < len(records) else None
        httpx_mock.add_response(
            method="GET",
            url=f"{USER_URL}/summaries/sleep?{DATES}&limit=100{cursor}",
            json={"data": records[offset : offset + 100], "pagination": {"next_cursor": next_cursor}},
        )


async def test_default_returns_latest_100_but_statistics_cover_400_nights(httpx_mock: HTTPXMock) -> None:
    records = nights(400)
    add_pages(httpx_mock, records)
    result = await get_sleep_summary(USER_ID, START, END)
    assert [r["date"] for r in result["records"]] == [r["date"] for r in records[-100:][::-1]]
    assert result["summary"] == {
        "total_nights": 400,
        "nights_with_data": 400,
        "avg_duration_minutes": 600,
        "min_duration_minutes": 400,
        "max_duration_minutes": 799,
    }
    assert result["truncated"] is True
    assert "next_cursor" not in result


@pytest.mark.parametrize("record_limit", [0, 1, 7, 101, 500])
async def test_caller_can_select_details_without_changing_statistics(record_limit: int, httpx_mock: HTTPXMock) -> None:
    records = nights(150)
    add_pages(httpx_mock, records)
    result = await get_sleep_summary(USER_ID, START, END, record_limit=record_limit)
    assert len(result["records"]) == min(record_limit, 150)
    assert result["summary"]["total_nights"] == 150
    assert result["summary"]["min_duration_minutes"] == 400
    assert result["summary"]["max_duration_minutes"] == 549
    assert result["summary"]["avg_duration_minutes"] == 474
    assert result["truncated"] is (record_limit < 150)
    if result["records"]:
        assert result["records"][0]["date"] == records[-1]["date"]
        assert result["records"][0]["stages"] == records[-1]["stages"]


async def test_latest_selection_does_not_depend_on_backend_page_order(httpx_mock: HTTPXMock) -> None:
    records = nights(150)
    add_pages(httpx_mock, list(reversed(records)))
    result = await get_sleep_summary(USER_ID, START, END, record_limit=3)
    assert [r["date"] for r in result["records"]] == [r["date"] for r in records[-3:][::-1]]


async def test_default_pagination_budget_reads_all_pages_before_statistics(httpx_mock: HTTPXMock) -> None:
    add_pages(httpx_mock, nights(10000))
    result = await get_sleep_summary(USER_ID, START, END, record_limit=0)
    assert result["records"] == []
    assert result["summary"]["total_nights"] == 10000
    assert result["summary"]["max_duration_minutes"] == 10399
    assert result["truncated"] is True


@pytest.mark.parametrize("record_limit", [-1, True, 2.5])
async def test_invalid_detail_limit_does_not_make_requests(record_limit: int, httpx_mock: HTTPXMock) -> None:
    result = await get_sleep_summary(USER_ID, START, END, record_limit=record_limit)
    assert "record_limit" in result["error"]
    assert httpx_mock.get_requests() == []


async def test_backend_page_ceiling_never_returns_partial_statistics(
    httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sleep, "_MAX_PAGES", 1)
    add_user(httpx_mock)
    httpx_mock.add_response(method="GET", json={"data": nights(1), "pagination": {"next_cursor": "page2"}})
    result = await get_sleep_summary(USER_ID, START, END)
    assert "narrower date range" in result["error"]
    assert "summary" not in result


async def test_summary_rejects_repeated_cursors(httpx_mock: HTTPXMock) -> None:
    add_user(httpx_mock)
    for suffix in ("", "&cursor=repeated"):
        httpx_mock.add_response(
            method="GET",
            url=f"{USER_URL}/summaries/sleep?{DATES}&limit=100{suffix}",
            json={"data": [], "pagination": {"next_cursor": "repeated"}},
        )
    result = await get_sleep_summary(USER_ID, START, END)
    assert "repeated cursor" in result["error"]
    assert "records" not in result


async def test_summary_rejects_missing_continuation(httpx_mock: HTTPXMock) -> None:
    add_user(httpx_mock)
    httpx_mock.add_response(method="GET", json={"data": [], "pagination": {"has_more": True}})
    result = await get_sleep_summary(USER_ID, START, END)
    assert "no next_cursor" in result["error"]


async def test_empty_summary_is_complete(httpx_mock: HTTPXMock) -> None:
    add_pages(httpx_mock, [])
    result = await get_sleep_summary(USER_ID, START, END)
    assert result["records"] == []
    assert result["summary"]["avg_duration_minutes"] is None
    assert result["truncated"] is False


async def test_later_page_failure_does_not_return_partial_history(httpx_mock: HTTPXMock) -> None:
    add_user(httpx_mock)
    httpx_mock.add_response(
        method="GET",
        url=f"{USER_URL}/summaries/sleep?{DATES}&limit=100",
        json={"data": nights(1), "pagination": {"next_cursor": "page2"}},
    )
    httpx_mock.add_response(
        method="GET", url=f"{USER_URL}/summaries/sleep?{DATES}&limit=100&cursor=page2", status_code=401
    )
    result = await get_sleep_summary(USER_ID, START, END)
    assert "Invalid API key" in result["error"]
    assert "summary" not in result


async def test_missing_durations_are_excluded_from_statistics(httpx_mock: HTTPXMock) -> None:
    add_pages(
        httpx_mock, [{"date": "2025-01-01", "duration_minutes": None}, {"date": "2025-01-02", "duration_minutes": 0}]
    )
    result = await get_sleep_summary(USER_ID, START, END, record_limit=0)
    assert result["summary"]["total_nights"] == 2
    assert result["summary"]["nights_with_data"] == 1
    assert result["summary"]["avg_duration_minutes"] == 0


async def test_sleep_events_preserve_raw_stages_sources_and_cursor(httpx_mock: HTTPXMock) -> None:
    response = {
        "data": [
            {
                "id": "session-1",
                "source": {"provider": "health_connect", "device_id": "fixture"},
                "sleep_stage_intervals": [{"stage": "rem", "start_time": "2026-01-02T01:00:00Z"}],
                "future_field": {"unknown": None},
            }
        ],
        "pagination": {"next_cursor": "next", "has_more": True},
        "metadata": {"sample_count": 1},
    }
    httpx_mock.add_response(
        method="GET",
        url=f"{USER_URL}/events/sleep?{DATES}&limit=10&source_selection=per_session&include=stages&cursor=previous",
        json=response,
    )
    result = await get_sleep_events(USER_ID, START, END, cursor="previous")
    assert result == response


async def test_sleep_event_timeline_can_be_omitted(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        method="GET",
        url=f"{USER_URL}/events/sleep?{DATES}&limit=30&source_selection=per_session",
        json={"data": [], "pagination": {}},
    )
    result = await get_sleep_events(USER_ID, START, END, include_stages=False, limit=30)
    assert result["data"] == []


@pytest.mark.parametrize("limit", [0, 31])
async def test_sleep_events_reject_large_pages(limit: int, httpx_mock: HTTPXMock) -> None:
    result = await get_sleep_events(USER_ID, START, END, limit=limit)
    assert "1 and 30" in result["error"]
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize("dates", [False, True])
async def test_coverage_preserves_backend_counts(dates: bool, httpx_mock: HTTPXMock) -> None:
    suffix = f"?{DATES}" if dates else ""
    response = {"data_points": 42, "series_types": [{"code": "heart_rate", "count": 42}]}
    httpx_mock.add_response(method="GET", url=f"{USER_URL}/summaries/data{suffix}", json=response)
    result = await get_data_coverage(USER_ID, START if dates else None, END if dates else None)
    assert result == response


@pytest.mark.parametrize("tool", [get_data_coverage, get_sleep_events])
async def test_new_read_tools_propagate_authentication_errors(
    tool: Callable[..., Awaitable[dict]], httpx_mock: HTTPXMock
) -> None:
    httpx_mock.add_response(method="GET", status_code=401)
    result = await tool(user_id=USER_ID, start_date=START, end_date=END)
    assert "Invalid API key" in result["error"]


async def test_mcp_schema_exposes_the_callers_detail_budget() -> None:
    async with Client(sleep.sleep_router) as client:
        tools = {tool.name: tool.model_dump(by_alias=True) for tool in await client.list_tools()}
    summary = tools["get_sleep_summary"]
    summary_schema = summary.get("inputSchema") or summary["input_schema"]
    budget = summary_schema["properties"]["record_limit"]
    assert budget["default"] == 100
    assert budget["minimum"] == 0
    assert "maximum" not in budget
    assert "record_limit" not in summary_schema["required"]
    assert "cursor" not in summary_schema["properties"]
    events = tools["get_sleep_events"]
    event_schema = events.get("inputSchema") or events["input_schema"]
    assert event_schema["properties"]["limit"]["maximum"] == 30
    assert "starting on/after start_date" in events["description"]
    assert "ending before midnight following end_date" in events["description"]
