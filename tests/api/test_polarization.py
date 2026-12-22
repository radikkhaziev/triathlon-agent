"""`GET /api/polarization` and the `get_polarization_index` MCP tool on seeded data."""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from api.routers.activities import polarization
from data.db import Activity, ActivityDetail, AthleteGoal, get_session
from data.polarization_service import get_polarization_multi_window
from mcp_server.context import set_current_user_id
from mcp_server.tools.polarization import get_polarization_index
from tasks.dto import local_today


async def _seed(*rows) -> None:
    async with get_session() as session:
        session.add_all(rows)
        await session.commit()


@pytest.fixture
async def runs():
    """An easy run today and a hard one 40 days ago, which only the 56-day window has."""
    today = local_today()
    for activity_id, days_ago in (("new", 0), ("old", 40)):
        dt = (today - timedelta(days=days_ago)).isoformat()
        await _seed(Activity(id=activity_id, user_id=1, start_date_local=dt, type="Run", moving_time=3600))
    await _seed(
        ActivityDetail(activity_id="new", hr_zone_times=[1800, 1080, 360, 360, 0]),
        ActivityDetail(activity_id="old", hr_zone_times=[0, 0, 0, 3600, 0]),
    )


async def test_window_covers_its_number_of_dates_with_today():
    """«7 days» is 7 dates: today and the 6 before it. The oldest window has the same rule (#534)."""
    today = local_today()
    for days_ago in (0, 6, 7, 55, 56):
        dt = (today - timedelta(days=days_ago)).isoformat()
        activity_id = f"d{days_ago}"
        await _seed(Activity(id=activity_id, user_id=1, start_date_local=dt, type="Run", moving_time=3600))
        await _seed(ActivityDetail(activity_id=activity_id, hr_zone_times=[1800, 1080, 360, 360, 0]))

    windows, _ = await get_polarization_multi_window(1, "run", today, phase="base")

    assert {days: w["n_activities"] for days, w in windows.items()} == {7: 2, 14: 3, 28: 3, 56: 4}


def _check_windows(windows: dict, phase: str) -> None:
    assert list(windows) == ["7", "14", "28", "56"]
    assert [w["n_activities"] for w in windows.values()] == [1, 1, 1, 2]
    assert (windows["28"]["low_pct"], windows["28"]["mid_pct"], windows["28"]["high_pct"]) == (80.0, 10.0, 10.0)
    assert {w["target"]["phase"] for w in windows.values()} == {phase}
    assert windows["56"]["delta"]["verdict"] == "too_much_hard"


@pytest.mark.parametrize(("days_to_race", "phase"), [(None, "base"), (7, "peak")])
async def test_callers_resolve_the_phase(runs, days_to_race, phase):
    if days_to_race is not None:
        race_date = local_today() + timedelta(days=days_to_race)
        await _seed(
            AthleteGoal(user_id=1, category="RACE_A", event_name="Race", event_date=race_date, sport_type="run")
        )

    card = await polarization(sport="run", days=28, user=SimpleNamespace(id=1, role="owner"))
    set_current_user_id(1)
    tool = await get_polarization_index(sport="run", days=28)

    assert set(card) == {"windows", "signals"}
    _check_windows(card["windows"], phase)
    assert tool["windows"] == card["windows"]
    assert tool["signals"] == card["signals"]
    assert (tool["sport"], tool["primary_window"], tool["low_pct"]) == ("run", 28, 80.0)
