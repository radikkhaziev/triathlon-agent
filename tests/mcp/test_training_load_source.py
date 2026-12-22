"""``training_load_source`` in the activity MCP tools (issue #532)."""

import pytest

from data.db import Activity, AthleteSettings, User, get_session
from mcp_server.context import set_current_user_id
from mcp_server.tools.activities import get_activities
from mcp_server.tools.activity_details import get_activity_details

DT = "2026-12-20"
EXPECTED = {"i1": "hr", "i2": "power", "i3": "unknown", "i4": None}


@pytest.fixture(autouse=True)
async def activities(test_session):
    equal = {"icu_training_load": 41.0, "power_load": 41, "hr_load": 41, "hr_load_type": "HRSS"}
    async with get_session() as session:
        session.add(User(id=2, chat_id="other_user", role="athlete"))
        await session.flush()
        for aid, sport, fields in [
            ("i1", "Ride", equal),  # HR first in the settings of the sport
            ("i2", "Other", equal),  # no settings row: the default order
            ("i3", "Run", {"icu_training_load": 23.0}),  # an old row without the fields
            ("i4", "Run", {}),
        ]:
            session.add(Activity(id=aid, user_id=1, start_date_local=DT, type=sport, **fields))
        await session.commit()
    await AthleteSettings.upsert(user_id=1, sport="Ride", load_order="HR_POWER_PACE")
    await AthleteSettings.upsert(user_id=2, sport="Ride", load_order="POWER_HR_PACE")
    set_current_user_id(1)


async def test_get_activities_names_the_source():
    result = await get_activities(target_date=DT, days_back=1)

    assert {a["id"]: a["training_load_source"] for a in result["activities"]} == EXPECTED


@pytest.mark.parametrize(("activity_id", "expected"), EXPECTED.items())
async def test_details_name_the_same_source(activity_id, expected):
    assert (await get_activity_details(activity_id))["training_load_source"] == expected


async def test_details_return_the_raw_loads():
    details = await get_activity_details("i1")

    assert {name: details[name] for name in Activity.LOAD_SOURCE_FIELDS} == {
        "power_load": 41,
        "hr_load": 41,
        "pace_load": None,
        "hr_load_type": "HRSS",
        "pace_load_type": None,
    }
