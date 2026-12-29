"""Tests for mcp_server/tools/bike_readiness.py — same numbers as the endpoint, one athlete only."""

from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import mcp_server.server  # noqa: F401  (registers the tools)
from api.routers.dashboard import bike_readiness
from data.db import Activity, ActivityDetail, AthleteSettings, User, Wellness, get_session
from mcp_server.app import mcp
from mcp_server.tools.bike_readiness import get_bike_readiness

TODAY = date(2026, 12, 17)  # Thursday
SUNDAY = date(2026, 12, 13)


@pytest.fixture(autouse=True)
def pinned_today():
    with (
        patch("mcp_server.tools.bike_readiness.local_today", return_value=TODAY),
        patch("data.progress_service.local_today", return_value=TODAY),
        patch("api.routers.dashboard.local_today", return_value=TODAY),
    ):
        yield


async def _seed(user_id: int, *, ctl: float, hours: float, drift: float, ctl_dt: date = SUNDAY) -> None:
    """Bike CTL, thresholds and two valid Z2 rides in different weeks; the older one is the longest."""
    await AthleteSettings.upsert(user_id=user_id, sport="Ride", lthr=153)
    async with get_session() as session:
        session.add(Wellness(user_id=user_id, date=ctl_dt.isoformat(), sport_info=[{"type": "Ride", "ctl": ctl}]))
        for days_ago, secs, ef in ((3, 3600, 2.2), (12, int(hours * 3600), 2.0)):
            aid = f"u{user_id}-{days_ago}"
            session.add(
                Activity(
                    id=aid,
                    user_id=user_id,
                    start_date_local=(TODAY - timedelta(days=days_ago)).isoformat(),
                    type="Ride",
                    moving_time=secs,
                    average_hr=115.0,
                    is_race=False,
                )
            )
            await session.flush()
            session.add(
                ActivityDetail(
                    activity_id=aid,
                    variability_index=1.02,
                    efficiency_factor=ef,
                    decoupling=drift,
                    hr_zone_times=[1200, 2400, 400, 150, 50],
                )
            )
        await session.commit()


async def _call(user_id: int = 1, **kwargs) -> dict:
    with patch("mcp_server.tools.bike_readiness.get_current_user_id", return_value=user_id):
        return await get_bike_readiness(**kwargs)


def _components(result: dict) -> dict:
    """The tool answer in the shape of `current_components` of the endpoint."""
    volume, long_ride, durability = result["volume"], result["long_ride"], result["durability"]
    return {
        "ctl_bike": volume["ctl_bike"],
        "longest_ride_hours": long_ride["longest_ride_hours"],
        "longest_ride_date": long_ride["longest_ride_date"],
        "decoupling_median_pct": durability["decoupling_median_pct"],
        "decoupling_status": durability["signal"] if durability["decoupling_n"] else None,
        "decoupling_n": durability["decoupling_n"],
        "ef_trend_pct": result["ef_trend_pct"],
    }


@pytest.mark.parametrize("seeded", [True, False])
async def test_same_numbers_as_the_endpoint(seeded):
    if seeded:
        await _seed(1, ctl=45.0, hours=2.25, drift=4.0)
    card = await bike_readiness(weeks=12, user=SimpleNamespace(id=1, role="athlete"))
    result = await _call()
    assert _components(result) == card["current_components"]
    # Without this check the test would also pass on two empty answers.
    assert (result["volume"]["ctl_bike"] == 45.0) is seeded
    assert (result["ef_trend_pct"] == 10.0) is seeded


async def test_answer_for_the_default_distance():
    await _seed(1, ctl=45.0, hours=2.25, drift=4.0)
    result = await _call()
    assert result == await _call(distance="70.3")
    assert (result["distance"], result["verdict"]) == ("70.3", "building")
    assert (result["signals_on_track"], result["signals_available"]) == (2, 3)
    assert [result[k]["signal"] for k in ("volume", "long_ride", "durability")] == ["yellow", "red", "green"]
    assert (result["volume"]["target_ctl"], result["volume"]["pct_of_target"]) == (50, 90)
    assert (result["long_ride"]["target_hours"], result["long_ride"]["pct_of_target"]) == (3.0, 75)


async def test_distance_changes_targets_and_not_the_numbers():
    await _seed(1, ctl=45.0, hours=2.25, drift=4.0)
    olympic, ironman = await _call(distance="Olympic"), await _call(distance="IM")
    assert (olympic["verdict"], ironman["verdict"]) == ("ready", "building")
    assert _components(olympic) == _components(ironman)


async def test_ctl_date_is_the_day_of_the_value():
    """No row on Sunday: the value comes from an earlier day, and the answer says from which."""
    await _seed(1, ctl=45.0, hours=2.25, drift=4.0, ctl_dt=SUNDAY - timedelta(days=5))
    assert (await _call())["volume"]["ctl_date"] == "2026-12-08"


async def test_no_data():
    result = await _call()
    assert (result["verdict"], result["signals_on_track"], result["signals_available"]) == (
        "insufficient_data",
        None,
        0,
    )
    assert result["volume"]["ctl_date"] is None


async def test_unknown_distance():
    assert await _call(distance="Sprint") == {"error": "Unknown distance 'Sprint'. Use one of: Olympic, 70.3, IM"}


async def test_user_comes_from_the_context():
    async with get_session() as session:
        session.add(User(id=2, chat_id="other_user", role="athlete"))
        await session.commit()
    await _seed(1, ctl=45.0, hours=2.25, drift=4.0)
    await _seed(2, ctl=80.0, hours=5.0, drift=12.0)
    first, second = await _call(user_id=1), await _call(user_id=2)
    assert (first["volume"]["ctl_bike"], first["long_ride"]["longest_ride_hours"]) == (45.0, 2.25)
    assert (first["durability"]["decoupling_median_pct"], first["durability"]["decoupling_n"]) == (4.0, 2)
    assert (second["volume"]["ctl_bike"], second["long_ride"]["longest_ride_hours"]) == (80.0, 5.0)
    assert (second["durability"]["decoupling_median_pct"], second["durability"]["decoupling_n"]) == (12.0, 2)


async def test_registered_without_a_user_id_parameter():
    tool = next(t for t in await mcp.list_tools() if t.name == "get_bike_readiness")
    assert set(tool.inputSchema["properties"]) == {"distance"}
