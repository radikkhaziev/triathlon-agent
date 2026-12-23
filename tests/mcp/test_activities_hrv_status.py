"""``hrv_status`` in the activity MCP tools (issue #497)."""

import pytest

from data.db import Activity, ActivityHrv, User, get_session
from mcp_server.context import set_current_user_id
from mcp_server.tools.activities import get_activities
from mcp_server.tools.activity_details import get_activity_details
from mcp_server.tools.activity_hrv import get_activity_hrv

DT = "2026-12-20"
EXPECTED = {"i1": "processed", "i2": "no_rr_data", "i3": "not_processed", "i4": "unsupported_type", "i5": "error"}


@pytest.fixture(autouse=True)
async def activities(test_session):
    async with get_session() as session:
        session.add(User(id=2, chat_id="other_user", role="athlete"))
        await session.flush()
        for aid, sport, user_id in [
            ("i1", "Run", 1),
            ("i2", "Run", 1),
            ("i3", "Ride", 1),
            ("i4", "Other", 1),
            ("i5", "Run", 1),
            ("i9", "Run", 2),
        ]:
            session.add(Activity(id=aid, user_id=user_id, start_date_local=DT, type=sport, moving_time=3600))
        await session.flush()
        for aid, status in [("i1", "processed"), ("i2", "no_rr_data"), ("i5", "error"), ("i9", "processed")]:
            session.add(ActivityHrv(activity_id=aid, activity_type="Run", processing_status=status))
        await session.commit()
    set_current_user_id(1)


async def test_get_activities_names_the_reason():
    result = await get_activities(target_date=DT, days_back=1)

    assert {a["id"]: a["hrv_status"] for a in result["activities"]} == EXPECTED
    assert {a["id"] for a in result["activities"] if a["has_hrv_analysis"]} == {"i1"}


@pytest.mark.parametrize(("activity_id", "expected"), EXPECTED.items())
async def test_single_activity_tools_return_the_same_status(activity_id, expected):
    details = await get_activity_details(activity_id)
    hrv = await get_activity_hrv(activity_id)

    assert (details["hrv_status"], hrv["hrv_status"]) == (expected, expected)
    assert (details["hrv"] is not None) == (expected == "processed")
    assert "error" not in hrv
    assert "processing_status" not in hrv


async def test_foreign_activity_stays_hidden():
    not_found = {"error": "Activity i9 not found."}

    assert await get_activity_details("i9") == not_found
    assert await get_activity_hrv("i9") == not_found
