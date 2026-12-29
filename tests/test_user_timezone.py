"""The day boundary for two users in different time zones, at each entry point (#588).

The moment is 2026-12-28 17:00 UTC: 18:00 on the same day in Belgrade (server time
zone), 21:00 in Dubai, 02:00 on the next day in Tokyo.
"""

import asyncio
import json
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from mcp.server.fastmcp import FastMCP
from sqlalchemy import select

from api.routers.dashboard import endurance_score
from api.routers.wellness import router as wellness_router
from api.server import MCPAuthMiddleware
from bot.agent import ChatResult
from bot.handlers.workout import workout_sport_chosen
from data.db import (
    Activity,
    AiWorkout,
    AthleteGoal,
    EnduranceScore,
    IqosDaily,
    MoodCheckin,
    User,
    UserDTO,
    WeeklyReport,
    Wellness,
    get_sync_session,
)
from mcp_server.app import mcp as production_mcp
from mcp_server.context import set_current_user_id
from mcp_server.tools.iqos import get_iqos_sticks
from mcp_server.tools.weekly_summary import get_weekly_summary
from tasks.actors.activities import _actor_send_activity_notification
from tasks.actors.reports import actor_compose_weekly_report
from tasks.actors.wellness import _actor_dispatch_morning_report_after_wait
from tasks.dto import local_today, use_timezone
from tasks.tools import MCPTool

_MOMENT = datetime(2026, 12, 28, 17, 0, tzinfo=timezone.utc)
_BELGRADE_DAY = date(2026, 12, 28)
_TOKYO_DAY = date(2026, 12, 29)

_BELGRADE_ID, _TOKYO_ID, _DUBAI_ID = 1, 2, 3


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return _MOMENT.astimezone(tz)


@pytest.fixture(autouse=True)
def _frozen_clock():
    with patch("tasks.dto._dt", SimpleNamespace(datetime=_FrozenDatetime)):
        yield


@pytest.fixture(autouse=True)
def users(test_session):
    with get_sync_session() as session:
        belgrade = session.get(User, _BELGRADE_ID)
        belgrade.athlete_id, belgrade.mcp_token = "i1", "token-belgrade"
        session.add(User(id=2, chat_id="222", athlete_id="i2", mcp_token="token-tokyo", timezone="Asia/Tokyo"))
        session.add(User(id=3, chat_id="333", athlete_id="i3", timezone="Asia/Dubai"))
        session.commit()


def _user_dto(user_id: int) -> UserDTO:
    with get_sync_session() as session:
        return UserDTO.model_validate(session.get(User, user_id))


class TestMcp:
    @staticmethod
    async def _call_day(client: httpx.AsyncClient, token: str, **headers) -> str:
        resp = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "day", "arguments": {}}},
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream", **headers},
        )
        assert resp.status_code == 200, resp.text
        data = next(line[6:] for line in resp.text.splitlines() if line.startswith("data: "))
        return json.loads(data)["result"]["content"][0]["text"]

    @pytest.fixture
    async def call_day(self):
        """A server of the same kind as in production: the tool runs in another task than the middleware."""
        server = FastMCP(
            "test",
            stateless_http=production_mcp.settings.stateless_http,
            transport_security=production_mcp.settings.transport_security,
        )
        server.tool(name="day")(lambda: local_today().isoformat())
        app = server.streamable_http_app()
        transport = httpx.ASGITransport(app=MCPAuthMiddleware(app))
        started, stop = asyncio.Event(), asyncio.Event()

        # The lifespan must start and stop in one task; fixture setup and teardown can be two.
        async def _serve():
            async with app.router.lifespan_context(app):
                started.set()
                await stop.wait()

        serving = asyncio.create_task(_serve())
        await started.wait()
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield lambda token, **headers: self._call_day(client, token, **headers)
        stop.set()
        await serving

    async def test_day_of_the_token_owner(self, call_day):
        days = await asyncio.gather(call_day("token-tokyo"), call_day("token-belgrade"))
        assert days == [_TOKYO_DAY.isoformat(), _BELGRADE_DAY.isoformat()]

    async def test_header_wins(self, call_day):
        assert await call_day("token-tokyo", **{"X-Timezone": "Europe/Belgrade"}) == _BELGRADE_DAY.isoformat()

    @pytest.mark.parametrize("value", ["", "Mars/Base", "../etc/passwd"])
    async def test_unusable_header_is_ignored(self, call_day, value):
        assert await call_day("token-tokyo", **{"X-Timezone": value}) == _TOKYO_DAY.isoformat()


class TestApi:
    async def test_wellness_day_uses_the_day_of_the_session_user(self):
        app = FastAPI()
        app.include_router(wellness_router)
        transport = httpx.ASGITransport(app=app)
        with patch("api.deps.verify_jwt", side_effect=lambda token: (token, None)):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

                async def _get(chat_id: str) -> tuple[str, bool]:
                    resp = await client.get(
                        "/api/wellness-day",
                        params={"date": _TOKYO_DAY.isoformat()},
                        headers={"Authorization": f"Bearer {chat_id}"},
                    )
                    return resp.json()["date"], resp.json()["is_today"]

                tokyo, belgrade = await _get("222"), await _get("test_user")

        assert tokyo == (_TOKYO_DAY.isoformat(), True)
        # A future date becomes the current day, so the same request gives another date.
        assert belgrade == (_BELGRADE_DAY.isoformat(), True)

    async def test_endurance_score_reads_the_day_of_the_snapshot(self, monkeypatch):
        """18:00 on the 28th in Los Angeles: the actor has already written the row of the 29th."""
        monkeypatch.setattr(f"{__name__}._MOMENT", datetime(2026, 12, 29, 2, 0, tzinfo=timezone.utc))
        with get_sync_session() as session:
            for day, score in ((28, 4000), (29, 5000)):
                session.add(
                    EnduranceScore(user_id=_TOKYO_ID, snapshot_date=date(2026, 12, day), score=score, components={})
                )
            session.commit()

        with use_timezone("America/Los_Angeles"):
            result = await endurance_score(period="1m", user=await User.get_by_id(_TOKYO_ID))
            assert local_today() == date(2026, 12, 28)  # only this date is of the server

        assert result["current"]["score"] == 5000


class TestBot:
    @pytest.mark.parametrize(
        "chat_id, target",
        [
            ("333", date(2026, 12, 29)),  # Dubai, 21:00: too late for today
            ("222", _TOKYO_DAY),  # Tokyo, 02:00 of the new day
        ],
    )
    async def test_workout_date(self, monkeypatch, chat_id, target):
        chat = AsyncMock(return_value=ChatResult(text="ok", tool_calls=[]))
        monkeypatch.setattr("bot.handlers.workout.agent", MagicMock(chat=chat))
        message = MagicMock(chat_id=100)
        message.chat.send_action = AsyncMock()
        message.reply_text = AsyncMock(return_value=SimpleNamespace(chat_id=100, message_id=55))
        query = MagicMock(data="workout:Run", message=message)
        query.answer = AsyncMock()
        query.edit_message_reply_markup = AsyncMock()
        update = MagicMock(message=message, callback_query=query)
        update.effective_user.id = int(chat_id)
        context = MagicMock(user_data={})

        await workout_sport_chosen(update, context)

        assert context.user_data["workout_target_date"] == target.isoformat()
        assert local_today() == _BELGRADE_DAY  # the next update starts without a user time zone


class TestActors:
    @pytest.mark.parametrize("user_id, is_sent", [(_TOKYO_ID, True), (_BELGRADE_ID, False)])
    def test_morning_report_gate(self, user_id, is_sent):
        """The row of the new day opens the gate only for the user whose day has started."""
        with get_sync_session() as session:
            session.add(
                Wellness(
                    user_id=user_id,
                    date=_TOKYO_DAY.isoformat(),
                    recovery_score=70,
                    sleep_score=80,
                    sleep_secs=28000,
                    hrv=60,
                    resting_hr=48,
                )
            )
            session.commit()

        with patch("tasks.actors.reports.actor_compose_user_morning_report.send_with_options") as send:
            _actor_dispatch_morning_report_after_wait(user=_user_dto(user_id), dt=_TOKYO_DAY)

        assert send.called is is_sent
        assert local_today() == _BELGRADE_DAY  # the thread takes the next message

    @pytest.mark.parametrize("user_id, is_sent", [(_TOKYO_ID, True), (_BELGRADE_ID, False)])
    def test_user_is_not_the_first_argument(self, user_id, is_sent):
        with get_sync_session() as session:
            session.add(
                Activity(id="a1", user_id=user_id, start_date_local=_TOKYO_DAY.isoformat(), type="Run", moving_time=60)
            )
            session.commit()

        with patch("tasks.actors.activities.TelegramTool") as telegram:
            _actor_send_activity_notification(None, _user_dto(user_id), "a1")

        assert telegram.called is is_sent


class TestDefaultDates:
    """ORM methods and MCP tools without a date argument."""

    async def test_upcoming_workouts_and_goal(self):
        with get_sync_session() as session:
            session.add(AiWorkout(user_id=_TOKYO_ID, date="2026-12-28", sport="Run", name="Old", external_id="w1"))
            session.add(AiWorkout(user_id=_TOKYO_ID, date="2026-12-29", sport="Run", name="New", external_id="w2"))
            session.add(
                AthleteGoal(
                    user_id=_TOKYO_ID, category="RACE_A", event_name="HM", event_date=_BELGRADE_DAY, sport_type="run"
                )
            )
            session.commit()

        assert [w.name for w in await AiWorkout.get_upcoming(_TOKYO_ID, days_ahead=0)] == ["Old"]
        assert await AthleteGoal.get_goal_dto(_TOKYO_ID) is not None
        with use_timezone("Asia/Tokyo"):
            assert [w.name for w in await AiWorkout.get_upcoming(_TOKYO_ID, days_ahead=0)] == ["New"]
            assert await AthleteGoal.get_goal_dto(_TOKYO_ID) is None

    async def test_mcp_tool(self):
        await IqosDaily.increment(_TOKYO_ID, _TOKYO_DAY)
        set_current_user_id(_TOKYO_ID)

        with use_timezone("Asia/Tokyo"):
            assert await get_iqos_sticks() == {"date": _TOKYO_DAY.isoformat(), "count": 1}
        assert await get_iqos_sticks() == {"date": _BELGRADE_DAY.isoformat(), "count": 0}

    async def test_mood_of_the_local_day(self):
        """In Los Angeles the evening of the 28th is already the 29th in UTC."""
        with get_sync_session() as session:
            for day, hour, note in ((28, 5, "evening of the 27th"), (29, 3, "evening of the 28th")):
                moment = datetime(2026, 12, day, hour, tzinfo=timezone.utc)
                session.add(MoodCheckin(user_id=_TOKYO_ID, timestamp=moment, energy=3, note=note))
            session.commit()

        with use_timezone("America/Los_Angeles"):
            rows = await MoodCheckin.get_range(_TOKYO_ID, days_back=1)

        assert [row.note for row in rows] == ["evening of the 28th"]

    async def test_mood_of_the_local_week(self):
        """Sunday evening in Los Angeles is Monday in UTC."""
        with get_sync_session() as session:
            for day, mood in ((21, 1), (28, 5)):  # 18:00 on Sunday the 20th and on Sunday the 27th
                moment = datetime(2026, 12, day, 2, tzinfo=timezone.utc)
                session.add(MoodCheckin(user_id=_TOKYO_ID, timestamp=moment, mood=mood))
            session.commit()
        set_current_user_id(_TOKYO_ID)

        with use_timezone("America/Los_Angeles"):
            summary = await get_weekly_summary("2026-12-21")

        assert (summary["mood"]["checkins"], summary["mood"]["mood_avg"]) == (1, 5)


class TestWeeklyReport:
    def test_runs_in_the_server_time_zone(self, monkeypatch):
        """Sunday 19:00 in Belgrade, the time of the cron, is Monday of the next week in Tokyo."""
        monkeypatch.setattr(f"{__name__}._MOMENT", datetime(2026, 12, 27, 18, 0, tzinfo=timezone.utc))
        with patch("tasks.actors.reports.MCPTool") as mcp_tool, patch("tasks.actors.reports.TelegramTool"):
            mcp_tool.return_value.generate_weekly_report_via_mcp.return_value = "text"
            mcp_tool.WEEKLY_MODEL = "m"
            actor_compose_weekly_report(_user_dto(_TOKYO_ID))

        with get_sync_session() as session:
            assert session.scalars(select(WeeklyReport.week_start)).all() == [date(2026, 12, 21)]
        assert mcp_tool.call_args.kwargs["timezone"] == "Europe/Belgrade"

    def test_header_only_with_a_time_zone(self):
        assert MCPTool(token="t", timezone="Europe/Belgrade").headers["X-Timezone"] == "Europe/Belgrade"
        assert "X-Timezone" not in MCPTool(token="t").headers
