"""Tests for GET /widget.json — payload on seeded data, then the public route."""

import asyncio
import json
import zoneinfo
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from api.routers import widget as widget_router
from api.routers.dashboard import training_strain
from api.routes import router as api_router
from config import settings
from data import widget_service
from data.db import Activity, ActivityDetail, AthleteGoal, ScheduledWorkout, User, Wellness, get_session
from data.widget_service import build_widget_payload

NOW = datetime(2026, 12, 18, 13, 11, 55, tzinfo=zoneinfo.ZoneInfo("Europe/Belgrade"))
PLAN = {
    "goal": {"name": "Jajce Half", "date": "2027-05-30", "ctl": 90},
    "shares": {"ride": 0.55, "run": 0.30, "swim": 0.15},
    "weeks": [{"sunday": "2026-12-20", "ctl": 47.1, "ride": 25.9, "run": 14.1, "swim": 7.1}],
}


@pytest.fixture(autouse=True)
def plan_path(tmp_path, monkeypatch):
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(PLAN), encoding="utf-8")
    monkeypatch.setattr(widget_service, "PLAN_PATH", path)
    return path


def _wellness(day: int, *, ctl: float | None = None, atl: float | None = None, **sport_ctl: float) -> Wellness:
    return Wellness(
        user_id=1,
        date=date(2026, 12, day).isoformat(),
        ctl=ctl,
        atl=atl,
        sport_info=[{"type": sport.capitalize(), "ctl": value} for sport, value in sport_ctl.items()],
    )


def _activity(activity_id: str, day: int, sport: str, seconds: int, tss: float | None, paired: int | None = None):
    return Activity(
        id=activity_id,
        user_id=1,
        start_date_local=date(2026, 12, day).isoformat(),
        type=sport,
        moving_time=seconds,
        icu_training_load=tss,
        paired_event_id=paired,
    )


def _workout(workout_id: int, day: int, sport: str, tss: int | None) -> ScheduledWorkout:
    return ScheduledWorkout(
        id=workout_id,
        user_id=1,
        start_date_local=date(2026, 12, day).isoformat(),
        category="WORKOUT",
        type=sport,
        icu_training_load=tss,
    )


def _goal(event_date: date, user_id: int = 1) -> AthleteGoal:
    return AthleteGoal(
        user_id=user_id, category="RACE_A", event_name="Race", event_date=event_date, sport_type="triathlon"
    )


async def _seed(*rows) -> None:
    async with get_session() as session:
        session.add_all(rows)
        await session.commit()


async def _seed_contract_day() -> None:
    """The contract example: Friday 2026-12-18, one ride is done today."""
    await _seed(
        _wellness(11, ctl=43.0, atl=40.0),
        _wellness(17, ctl=46.0, atl=57.7, ride=19.0, run=19.0, swim=6.7),
        # Intervals.icu values of today include the plan and must not be used;
        # swim is missing today, so its last known value is taken.
        _wellness(18, ctl=99.0, atl=99.0, ride=20.2, run=18.6),
        _activity("swim", 13, "Swim", 2123, 40),
        _activity("ride1", 15, "Ride", 10000, 255),
        _activity("run", 16, "Run", 4859, 88),
        _activity("ride2", 18, "Ride", 3870, 68, paired=1),
        _activity("too-old", 11, "Run", 3600, 500),
        _workout(1, 18, "Ride", 70),  # done: paired with "ride2"
        _workout(2, 19, "Swim", 98),
        _workout(3, 19, "Run", 77),
        _workout(4, 20, "Run", 48),
        _workout(5, 20, "Ride", 94),
        _workout(6, 20, "Other", None),
        _workout(7, 21, "Ride", 300),  # after the target Sunday
    )
    await _seed(
        ActivityDetail(activity_id="swim", distance=1700.0, hr_zone_times=[0, 0, 2000, 0, 0]),
        ActivityDetail(activity_id="ride1", distance=70000.0, hr_zone_times=[5000, 2500, 2000, 500, 0]),
        ActivityDetail(activity_id="ride2", distance=25010.0),
        ActivityDetail(activity_id="run", distance=12480.0, hr_zone_times=[2000, 1900, 100, 0, 0]),
    )


class TestPayload:
    async def test_contract_example(self):
        await _seed_contract_day()
        assert await build_widget_payload(1, NOW) == {
            "at": "2026-12-18T13:11:55+01:00",
            "load": {"ctl": 46.5, "atl": 59.1, "tsb": -12.6},
            "sports": {"ride": 20.2, "run": 18.6, "swim": 6.7},
            "week": {
                "sunday": "2026-12-20",
                "days": 2,
                "tss_per_day": 59,
                "forecast": {
                    "ctl": 51.7,
                    "atl": 83.5,
                    "tsb": -31.8,
                    "sports": {"ride": 21.5, "run": 20.6, "swim": 8.6},
                },
            },
            "recap7d": {
                "seconds": 20852,
                "tss": 451,
                "ramp": 3.5,
                "sports": [
                    {"sport": "swim", "seconds": 2123, "km": 1.7, "tss": 40},
                    {"sport": "ride", "seconds": 13870, "km": 95.0, "tss": 323},
                    {"sport": "run", "seconds": 4859, "km": 12.5, "tss": 88},
                ],
            },
            "strain": {
                "zone": "calm",
                "gauge": {"source": "monotony", "value": 0.76, "lo": 1.5, "hi": 2.0, "max": 2.5},
                "week_tss": 451,
                "week_delta": -49,  # 500 TSS on 2026-12-11
                "monotony": 0.76,
                "acwr": 1.27,
                "acwr_status": "sweet",
            },
            # "ride2" and "too-old" have no zone data; swim is not in the block.
            "polarization": {
                "days": 28,
                "phase": "base",
                "run": {
                    "low_pct": 97.5,
                    "mid_pct": 2.5,
                    "high_pct": 0,
                    "total_hours": 1.1,
                    "n_activities": 1,
                    "pattern": "too_easy",
                    "polarization_index": None,
                    "verdict": "on_target",
                    "target": {
                        "model": "pyramidal",
                        "low_pct_target": 84.0,
                        "mid_pct_max": 14.0,
                        "high_pct_target": 6.0,
                        "high_pct_max": 10.0,
                        "pi_target_min": None,
                    },
                },
                "ride": {
                    "low_pct": 75.0,
                    "mid_pct": 20.0,
                    "high_pct": 5.0,
                    "total_hours": 2.8,
                    "n_activities": 1,
                    "pattern": "pyramidal",
                    "polarization_index": 1.27,
                    "verdict": "on_target",
                    "target": {
                        "model": "pyramidal",
                        "low_pct_target": 72.0,
                        "mid_pct_max": 32.0,
                        "high_pct_target": 6.0,
                        "high_pct_max": 10.0,
                        "pi_target_min": None,
                    },
                },
            },
            "plan": PLAN,
        }

    async def test_no_load_data(self):
        """Today's row alone is not enough, and older rows are not a fallback."""
        await _seed(_wellness(16, ctl=46.0, atl=57.0), _wellness(18, ctl=47.0, atl=58.0))
        assert await build_widget_payload(1, NOW) is None

    async def test_minimal_data_gives_nulls_only_where_allowed(self, plan_path):
        plan_path.unlink()
        await _seed(_wellness(17, ctl=46.0, atl=57.7, run=18.6))
        payload = await build_widget_payload(1, NOW)

        assert payload["plan"] is None
        assert payload["strain"] is None
        assert payload["polarization"] == {"days": 28, "phase": "base", "run": None, "ride": None}
        assert payload["week"]["tss_per_day"] is None
        assert payload["sports"] == {"swim": None, "ride": None, "run": 18.6}
        assert payload["recap7d"] == {"seconds": 0, "tss": 0, "ramp": None, "sports": []}
        forecast = payload["week"]["forecast"]
        assert forecast["sports"]["swim"] is None
        assert forecast["sports"]["run"] is not None
        assert None not in (forecast["ctl"], forecast["atl"], forecast["tsb"])
        assert None not in payload["load"].values()

    async def test_no_plan_row_for_the_sunday(self, plan_path):
        plan = {**PLAN, "weeks": [{"sunday": "2026-12-27", "ctl": 51.2}]}
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        await _seed(_wellness(17, ctl=46.0, atl=57.7))
        payload = await build_widget_payload(1, NOW)
        assert payload["week"]["tss_per_day"] is None
        assert payload["plan"] == plan

    async def test_unpaired_workout_today_counts_as_done_in_the_forecast_only(self):
        await _seed(_wellness(17, ctl=46.0, atl=57.7, run=18.0))
        before = await build_widget_payload(1, NOW)
        await _seed(_workout(1, 18, "Run", 100))
        after = await build_widget_payload(1, NOW)

        assert after["load"] == before["load"]
        assert after["week"]["tss_per_day"] < before["week"]["tss_per_day"]
        assert after["week"]["forecast"]["ctl"] > before["week"]["forecast"]["ctl"]
        assert after["week"]["forecast"]["sports"]["run"] > before["week"]["forecast"]["sports"]["run"]

    async def test_sunday_rest_ignores_the_remaining_plan(self):
        """On the target Sunday `tss_per_day` uses completed work only; the forecast uses the plan."""
        await _seed(_wellness(19, ctl=47.0, atl=60.0))
        sunday = NOW.replace(day=20)
        before = await build_widget_payload(1, sunday)
        await _seed(_workout(1, 20, "Run", 100))
        after = await build_widget_payload(1, sunday)

        assert after["week"]["days"] == 0
        assert after["week"]["tss_per_day"] == before["week"]["tss_per_day"]
        assert after["week"]["forecast"]["ctl"] > before["week"]["forecast"]["ctl"]

    async def test_sunday_after_the_cutoff_drops_the_missed_workout(self):
        """From 19:00 the next week is shown and a workout not done today no longer counts."""
        await _seed(_wellness(19, ctl=47.0, atl=60.0))
        evening = NOW.replace(day=20, hour=19, minute=0)
        before = await build_widget_payload(1, evening)
        await _seed(_workout(1, 20, "Run", 100))
        assert await build_widget_payload(1, evening) == before
        assert (before["week"]["sunday"], before["week"]["days"]) == ("2026-12-27", 7)

        await _seed(_workout(2, 21, "Run", 100))
        after = await build_widget_payload(1, evening)
        assert after["week"]["forecast"]["ctl"] > before["week"]["forecast"]["ctl"]

    async def test_missed_workout_of_yesterday_is_not_in_the_forecast(self):
        await _seed(_wellness(17, ctl=46.0, atl=57.7))
        before = await build_widget_payload(1, NOW)
        await _seed(_workout(1, 17, "Run", 100))
        assert await build_widget_payload(1, NOW) == before

    async def test_recap_window_starts_six_days_ago(self):
        await _seed(
            _wellness(17, ctl=46.0, atl=57.7),
            _activity("in", 12, "Run", 1800, 30),
            _activity("out", 11, "Run", 3600, 60),
        )
        recap = (await build_widget_payload(1, NOW))["recap7d"]
        assert (recap["seconds"], recap["tss"]) == (1800, 30)

    async def test_other_user_data_does_not_leak(self):
        await _seed(User(id=2, chat_id="other_user", role="athlete"))
        await _seed(_wellness(17, ctl=46.0, atl=57.7, run=18.6))
        before = await build_widget_payload(1, NOW)

        foreign = [
            _wellness(11, ctl=10.0, atl=10.0),
            _wellness(17, ctl=90.0, atl=90.0, ride=80.0),
            _wellness(18, ctl=90.0, atl=90.0, run=80.0),
            _activity("foreign", 18, "Ride", 3600, 200),
            _workout(1, 18, "Run", 100),
            _workout(2, 19, "Run", 100),
            _goal(date(2026, 12, 25)),
        ]
        for row in foreign:
            row.user_id = 2
        await _seed(*foreign)
        await _seed(ActivityDetail(activity_id="foreign", hr_zone_times=[600, 600, 600, 600, 600]))
        assert await build_widget_payload(1, NOW) == before

    async def test_strain_matches_the_webapp_card(self):
        """Same zone, bands, volume and ACWR as `/api/training-strain` on a long history."""
        activities = []
        for i in range(100):
            activity = _activity(f"a{i}", 18, "Run" if i % 2 else "Other", 3600, 30.0 + (i * 37) % 90)
            activity.start_date_local = (NOW.date() - timedelta(days=i + i // 5)).isoformat()
            activities.append(activity)
        await _seed(_wellness(17, ctl=46.0, atl=57.7), *activities)

        payload = await build_widget_payload(1, NOW)
        with patch("api.routers.dashboard.local_today", return_value=NOW.date()):
            card = (await training_strain(period="1m", user=SimpleNamespace(id=1, role="owner")))["current"]

        strain = payload["strain"]
        assert card["bands"]["source"] == "percentile"
        assert strain["gauge"]["source"] == "strain"
        assert strain["zone"] == card["zone"]
        assert strain["monotony"] == card["monotony"]
        assert (strain["acwr"], strain["acwr_status"]) == (card["acwr"], card["acwr_status"])
        assert (strain["gauge"]["value"], strain["gauge"]["lo"], strain["gauge"]["hi"]) == (
            card["strain"],
            card["bands"]["calm_max"],
            card["bands"]["hard_min"],
        )
        assert strain["week_tss"] == round(card["weekly_load"]) == payload["recap7d"]["tss"]
        assert strain["week_delta"] == round(card["weekly_load_delta"])

    async def test_polarization_window_includes_the_day_28_days_ago(self):
        await _seed(_wellness(17, ctl=46.0, atl=57.7))
        for days_ago, zone_times in ((28, [3600, 0, 0, 0, 0]), (29, [0, 0, 0, 3600, 0])):
            activity = _activity(f"d{days_ago}", 18, "Run", 3600, 50)
            activity.start_date_local = (NOW.date() - timedelta(days=days_ago)).isoformat()
            await _seed(activity)
            await _seed(ActivityDetail(activity_id=activity.id, hr_zone_times=zone_times))
        run = (await build_widget_payload(1, NOW))["polarization"]["run"]
        assert (run["n_activities"], run["low_pct"]) == (1, 100.0)

    @pytest.mark.parametrize(("days_to_race", "phase", "model"), [(14, "peak", "polarized"), (15, "base", "pyramidal")])
    async def test_polarization_phase_comes_from_the_nearest_race(self, days_to_race, phase, model):
        await _seed_contract_day()
        await _seed(_goal(NOW.date() + timedelta(days=days_to_race)))
        block = (await build_widget_payload(1, NOW))["polarization"]
        assert block["phase"] == phase
        assert block["run"]["target"]["model"] == block["ride"]["target"]["model"] == model

    async def test_other_sport_is_in_the_totals_only(self):
        await _seed(_wellness(17, ctl=46.0, atl=57.7), _activity("gym", 17, "Other", 1800, 20))
        payload = await build_widget_payload(1, NOW)
        assert payload["recap7d"]["seconds"] == 1800
        assert payload["recap7d"]["tss"] == 20
        assert payload["recap7d"]["sports"] == []


@pytest.fixture
async def client(monkeypatch):
    monkeypatch.setattr(settings, "WIDGET_ENABLED", True)
    monkeypatch.setattr(widget_router, "_CACHE", {"payload": None, "expires_at": 0.0})
    # A fresh lock per test: a contended asyncio.Lock stays bound to its event loop.
    monkeypatch.setattr(widget_router, "_CACHE_REFRESH_LOCK", asyncio.Lock())
    app = FastAPI()
    app.include_router(api_router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


class TestRoute:
    async def test_public_and_built_for_the_owner(self, client):
        """No auth headers; the owner comes from the database, `now` is timezone-aware."""
        payload = {"load": {"ctl": 46.5}}
        with patch("api.routers.widget.build_widget_payload", AsyncMock(return_value=payload)) as build:
            resp = await client.get("/widget.json")
        assert resp.status_code == 200
        assert resp.json() == payload
        user_id, now = build.await_args.args
        assert user_id == 1
        assert now.utcoffset() is not None

    async def test_503_without_load_data_is_not_cached(self, client):
        assert (await client.get("/widget.json")).status_code == 503
        with patch("api.routers.widget.build_widget_payload", AsyncMock(return_value={"ok": True})):
            assert (await client.get("/widget.json")).status_code == 200

    async def test_503_without_owner(self, client):
        with patch("api.routers.widget.User.get_owner", AsyncMock(return_value=None)):
            assert (await client.get("/widget.json")).status_code == 503

    async def test_cached_until_the_ttl(self, client):
        build = AsyncMock(side_effect=[{"n": 1}, {"n": 2}])
        with patch("api.routers.widget.build_widget_payload", build):
            assert (await client.get("/widget.json")).json() == {"n": 1}
            assert (await client.get("/widget.json")).json() == {"n": 1}
            widget_router._CACHE["expires_at"] -= widget_router.CACHE_TTL_SEC
            assert (await client.get("/widget.json")).json() == {"n": 2}

    async def test_concurrent_requests_build_once(self, client):
        async def slow_build(*_):
            await asyncio.sleep(0.05)
            return {"ok": True}

        build = AsyncMock(side_effect=slow_build)
        with patch("api.routers.widget.build_widget_payload", build):
            responses = await asyncio.gather(*(client.get("/widget.json") for _ in range(5)))
        assert [r.status_code for r in responses] == [200] * 5
        assert build.await_count == 1

    async def test_disabled_flag_404s_even_with_a_filled_cache(self, client, monkeypatch):
        with patch("api.routers.widget.build_widget_payload", AsyncMock(return_value={"ok": True})):
            assert (await client.get("/widget.json")).status_code == 200
            monkeypatch.setattr(settings, "WIDGET_ENABLED", False)
            assert (await client.get("/widget.json")).status_code == 404
