"""Completed activities in the chat prompt (issue #487).

The chat model must see today's session without calling ``get_activities``.
"""

from datetime import timedelta
from unittest.mock import AsyncMock, patch

from bot.prompts import render_athlete_block
from data.db import Activity, User, UserFact
from data.db.common import get_session
from tasks.dto import local_today

HEADING_RU = "## Выполненные тренировки за 3 дня, включая сегодня"


async def _add_activity(activity_id: str, days_ago: int = 0, user_id: int = 1, **kw) -> str:
    dt = str(local_today() - timedelta(days=days_ago))
    values = {"type": "Run", "moving_time": 2524, "icu_training_load": 34.0, "average_hr": 130.0} | kw
    async with get_session() as session:
        session.add(Activity(id=activity_id, user_id=user_id, start_date_local=dt, **values))
        await session.commit()
    return dt


async def test_todays_run_is_rendered_next_to_a_running_ban(_test_db):
    dt = await _add_activity("a1")
    await UserFact.save_with_cap(user_id=1, topic="injury", fact="running is banned")

    block = await render_athlete_block(user_id=1, language="ru")

    assert f"{HEADING_RU}\n- {dt} Run: 42 мин, load 34, HR 130\n" in block
    assert "running is banned" in block


async def test_window_is_today_and_two_days_before(_test_db):
    inside = await _add_activity("a1", days_ago=2)
    outside = await _add_activity("a2", days_ago=3)

    block = await render_athlete_block(user_id=1, language="ru")

    assert f"- {inside} Run" in block
    assert f"- {outside} Run" not in block


async def test_other_users_activities_are_not_rendered(_test_db):
    async with get_session() as session:
        session.add(User(id=2, chat_id="test_user_2", role="athlete"))
        await session.commit()
    await _add_activity("foreign", user_id=2, type="Swim")

    block = await render_athlete_block(user_id=1, language="ru")

    assert f"{HEADING_RU}\n- нет синхронизированных\n" in block
    assert "Swim:" not in block


async def test_empty_window_in_english(_test_db):
    block = await render_athlete_block(user_id=1, language="en")

    assert "## Completed activities, last 3 days incl. today\n- none synced\n" in block


async def test_missing_metrics_are_omitted(_test_db):
    dt = await _add_activity("a1", type=None, moving_time=None, icu_training_load=None, average_hr=None)

    block = await render_athlete_block(user_id=1, language="en")

    assert f"## Completed activities, last 3 days incl. today\n- {dt} Other\n" in block


async def test_failed_fetch_hides_the_block_and_keeps_the_facts(_test_db):
    await UserFact.save_with_cap(user_id=1, topic="injury", fact="knee hurts")

    with patch("bot.prompts.Activity.get_range", new=AsyncMock(side_effect=RuntimeError("db down"))):
        block = await render_athlete_block(user_id=1, language="ru")

    assert "Выполненные тренировки" not in block
    assert "knee hurts" in block


async def test_facts_can_be_switched_off(_test_db):
    await _add_activity("a1")
    await UserFact.save_with_cap(user_id=1, topic="injury", fact="knee hurts")

    block = await render_athlete_block(user_id=1, language="ru", include_facts=False)

    assert HEADING_RU in block
    assert "knee hurts" not in block
