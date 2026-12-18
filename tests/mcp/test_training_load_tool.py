"""Tests for mcp_server/tools/training_load.py — the `strain` block and the unchanged fields."""

from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from api.routers.dashboard import training_strain
from data.db import Activity, User, Wellness, get_session
from mcp_server.tools.training_load import get_training_load

TODAY = date(2026, 12, 18)
LOAD_KEYS = {"date", "ctl", "atl", "tsb", "ramp_rate", "sport_ctl", "interpretation"}


@pytest.fixture(autouse=True)
def pinned_today():
    with (
        patch("mcp_server.tools.training_load.local_today", return_value=TODAY),
        patch("data.metrics.local_today", return_value=TODAY),
        patch("api.routers.dashboard.local_today", return_value=TODAY),
    ):
        yield


def _activity(days_ago: int, tss: float, user_id: int = 1) -> Activity:
    return Activity(
        id=f"u{user_id}-{days_ago}",
        user_id=user_id,
        start_date_local=(TODAY - timedelta(days=days_ago)).isoformat(),
        type="Run",
        moving_time=3600,
        icu_training_load=tss,
    )


def _wellness(days_ago: int, ctl: float, atl: float, user_id: int = 1) -> Wellness:
    return Wellness(
        user_id=user_id,
        date=(TODAY - timedelta(days=days_ago)).isoformat(),
        ctl=ctl,
        atl=atl,
        ramp_rate=3.0,
        sport_info=[{"type": "Run", "ctl": 18.6}],
    )


async def _seed(*rows) -> None:
    async with get_session() as session:
        session.add_all(rows)
        await session.commit()


async def _call(dt: date = TODAY, user_id: int = 1) -> dict:
    with patch("mcp_server.tools.training_load.get_current_user_id", return_value=user_id):
        return await get_training_load(date=dt.isoformat())


async def _card(user_id: int = 1) -> dict:
    return (await training_strain(period="1m", user=SimpleNamespace(id=user_id, role="athlete")))["current"]


async def test_block_matches_the_webapp_card():
    """Long history, a planned workout in today's row: both surfaces must ignore the plan."""
    history = [_activity(i + i // 5, 30.0 + (i * 37) % 90) for i in range(100)]
    await _seed(_wellness(1, 46.0, 57.7), _wellness(0, 99.0, 198.0), *history)

    block, card = (await _call())["strain"], await _card()
    assert block["zone_source"] == card["bands"]["source"] == "percentile"
    for key in ("strain", "monotony", "weekly_load", "weekly_load_delta", "zone", "acwr"):
        assert block[key] == card[key], key
    assert "acwr_status" not in block


async def test_previous_week_and_through_yesterday():
    load = {7: 90.0, 6: 40.0, 5: 90.0, 4: 40.0, 3: 90.0, 2: 40.0, 1: 90.0, 10: 100.0}
    await _seed(_wellness(1, 46.0, 57.7), _wellness(0, 46.0, 57.7), *(_activity(d, t) for d, t in load.items()))
    block = (await _call())["strain"]
    assert block["daily_load_7d"] == [40.0, 90.0, 40.0, 90.0, 40.0, 90.0, 0.0]
    assert block["previous_week"]["weekly_load"] == 190.0
    assert block["through_yesterday"] == {"monotony": 2.5, "weekly_load": 480.0, "zone": "overload"}
    assert block["zone"] == "building"


async def test_existing_fields_are_unchanged():
    await _seed(_wellness(1, 46.0, 57.7), _wellness(0, 99.0, 198.0), _activity(0, 68.0))
    result = await _call()
    assert set(result) == LOAD_KEYS | {"strain"}
    assert (result["date"], result["ctl"], result["atl"], result["tsb"]) == ("2026-12-18", 46.5, 59.1, -12.6)
    assert result["sport_ctl"]["run"] == 18.6
    assert result["interpretation"]["tsb_zone"] == "optimal"


async def test_no_load_in_the_last_week():
    await _seed(_wellness(1, 46.0, 57.7), _wellness(0, 46.0, 57.7), _activity(7, 80.0))
    result = await _call()
    assert result["strain"] is None
    assert set(result) == LOAD_KEYS | {"strain"}
    assert result["ctl"] is not None


async def test_no_wellness_row_is_still_an_error():
    await _seed(_activity(0, 80.0))
    assert await _call() == {"error": "No data for 2026-12-18"}


async def test_past_date_uses_its_own_row_and_window():
    """Later activities and loads must not change a block of the past."""
    dt = TODAY - timedelta(days=3)
    await _seed(_wellness(3, 50.0, 60.0), _wellness(1, 90.0, 10.0), _activity(4, 70.0), _activity(1, 200.0))
    result = await _call(dt)
    assert (result["ctl"], result["atl"], result["strain"]["acwr"]) == (50.0, 60.0, 1.2)
    assert result["strain"]["daily_load_7d"] == [0.0, 0.0, 0.0, 0.0, 0.0, 70.0, 0.0]


async def test_user_comes_from_the_context():
    await _seed(User(id=2, chat_id="other_user", role="athlete"))
    await _seed(_wellness(1, 46.0, 57.7), _wellness(0, 46.0, 57.7), _activity(1, 50.0))
    await _seed(_wellness(1, 30.0, 30.0, 2), _wellness(0, 30.0, 30.0, 2), _activity(1, 120.0, 2))
    assert (await _call(user_id=1))["strain"]["weekly_load"] == 50.0
    assert (await _call(user_id=2))["strain"]["weekly_load"] == 120.0
