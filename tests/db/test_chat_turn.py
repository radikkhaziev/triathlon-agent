"""Integration tests for ``ChatTurn.get_recent`` (real Postgres via test_session)."""

from datetime import datetime, timedelta, timezone

from data.db import ChatTurn, User, get_session

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
SINCE = NOW - timedelta(minutes=15)


async def _add(minutes_ago: float, text: str, user_id: int = 1, **fields) -> None:
    row = {
        "source": "text",
        "user_text": text,
        "has_image": False,
        "bot_text": f"re: {text}",
        "tool_calls": [],
        "tool_groups": [],
        "model": "m",
        "prompt_hash": "h",
        "latency_ms": 1,
        "created_at": NOW - timedelta(minutes=minutes_ago),
    }
    await ChatTurn.record(user_id, **(row | fields))


async def _recent(limit: int = 3) -> list[str]:
    return [turn.user_text for turn in await ChatTurn.get_recent(1, since=SINCE, limit=limit)]


async def test_returns_the_last_exchanges_oldest_first():
    for minutes_ago, text in [(2, "c"), (8, "a"), (1, "d"), (5, "b")]:
        await _add(minutes_ago, text)

    assert await _recent() == ["b", "c", "d"]


async def test_window_starts_at_since():
    await _add(15.1, "old")
    await _add(15, "edge")

    assert await _recent() == ["edge"]


async def test_skipped_rows_do_not_use_the_limit():
    await _add(4, "answered")
    await _add(3, "failed", bot_text=None, error="RuntimeError: overloaded")
    await _add(2, "failed with a text", error="RuntimeError: overloaded")
    await _add(1, "no answer", bot_text=None)

    assert await _recent(limit=1) == ["answered"]


async def test_other_user_is_not_returned():
    async with get_session() as session:
        session.add(User(id=2, chat_id="2", role="athlete"))
        await session.commit()
    await _add(1, "foreign", user_id=2)
    await _add(2, "own")

    assert await _recent() == ["own"]
