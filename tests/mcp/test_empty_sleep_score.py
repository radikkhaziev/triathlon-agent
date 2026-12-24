"""The MCP tools of the morning report leave out an empty sleep score (#553).

With a null in the answer Claude writes "no sleep score" in the report.
"""

from datetime import timedelta
from unittest.mock import patch

import pytest

from data.db import TrainingLog, Wellness, get_session
from mcp_server.tools.recovery import get_recovery
from mcp_server.tools.training_log import get_training_log
from mcp_server.tools.wellness import get_wellness, get_wellness_range
from tasks.dto import local_today

# Yesterday: today's row gets the CTL/ATL override, which is not a part of this test.
DT = (local_today() - timedelta(days=1)).isoformat()


@pytest.fixture(autouse=True)
def current_user():
    with (
        patch("mcp_server.tools.recovery.get_current_user_id", return_value=1),
        patch("mcp_server.tools.wellness.get_current_user_id", return_value=1),
        patch("mcp_server.tools.training_log.get_current_user_id", return_value=1),
    ):
        yield


async def _seed(row) -> None:
    async with get_session() as session:
        session.add(row)
        await session.commit()


async def _wellness_answers(sleep_score: float | None) -> list[dict]:
    await _seed(Wellness(user_id=1, date=DT, recovery_score=57.0, sleep_secs=28080, sleep_score=sleep_score))
    return [
        await get_recovery(date=DT),
        await get_wellness(date=DT),
        (await get_wellness_range(from_date=DT, to_date=DT))["data"][0],
    ]


async def test_wellness_tools_return_sleep_score():
    assert [a["sleep_score"] for a in await _wellness_answers(68.0)] == [68.0] * 3


async def test_wellness_tools_leave_out_empty_sleep_score():
    recovery, wellness, day = await _wellness_answers(None)
    for answer in (recovery, wellness, day):
        assert "sleep_score" not in answer
    assert recovery["sleep_duration"] == "7h 48m"
    assert wellness["sleep_secs"] == day["sleep_secs"] == 28080


async def _log_entry(**fields) -> dict:
    await _seed(TrainingLog(user_id=1, date=DT, sport="Run", source="humango", post_recovery_score=60.0, **fields))
    return (await get_training_log(days_back=7))["entries"][0]


async def test_training_log_returns_sleep_score():
    entry = await _log_entry(pre_sleep_score=68.0, post_sleep_score=71.0)
    assert (entry["pre"]["sleep"], entry["post"]["sleep"]) == (68.0, 71.0)


async def test_training_log_leaves_out_empty_sleep_score():
    entry = await _log_entry()
    assert "sleep" not in entry["pre"]
    assert "sleep" not in entry["post"]
    assert entry["post"]["recovery"] == 60.0
