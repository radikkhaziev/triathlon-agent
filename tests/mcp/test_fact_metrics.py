"""Tests for ``get_fact_metrics`` — active totals and the expired / cap counters."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from data.db import ApiUsageDaily, User, UserFact, get_session
from mcp_server.tools.user_facts import get_fact_metrics

NOW = datetime.now(timezone.utc)


def _fact(topic: str = "travel", user_id: int = 1, **kwargs) -> UserFact:
    defaults = {"fact": "x", "source": "tool", "created_at": NOW - timedelta(days=60)}
    return UserFact(user_id=user_id, topic=topic, **{**defaults, **kwargs})


def _deactivated(reason: str, days_ago: int, user_id: int = 1) -> UserFact:
    return _fact(user_id=user_id, deactivated_at=NOW - timedelta(days=days_ago), deactivated_reason=reason)


async def _seed(*rows) -> None:
    async with get_session() as session:
        session.add_all(rows)
        await session.commit()


async def _metrics() -> dict:
    with patch("mcp_server.tools.user_facts.get_current_user_id", return_value=1):
        return await get_fact_metrics()


async def test_active_totals_match_list_active():
    """Not active: a lapsed fact the cron has not marked yet, another user's fact."""
    await _seed(User(id=2, chat_id="222", role="athlete"))
    await _seed(
        _fact("injury"),
        _fact("travel", expires_at=NOW + timedelta(days=5)),
        _fact("travel", expires_at=NOW - timedelta(hours=1)),
        _fact("job", expires_at=NOW - timedelta(hours=1)),
        _deactivated("user_request", days_ago=1),
        _fact("family", user_id=2),
    )

    metrics = await _metrics()

    assert metrics["active_total"] == len(await UserFact.list_active(user_id=1)) == 2
    assert metrics["active_by_topic"] == {"injury": 1, "travel": 1}
    assert metrics["expired_7d"] == 0


async def test_expired_and_cap_evictions_are_counted_apart():
    await _seed(User(id=2, chat_id="222", role="athlete"))
    await _seed(
        _deactivated("expired", days_ago=1),
        _deactivated("expired", days_ago=6),
        _deactivated("expired", days_ago=8),
        _deactivated("expired", days_ago=1, user_id=2),
        _deactivated("topic_cap", days_ago=1),
        _deactivated("hard_cap", days_ago=1),
        _deactivated("contradicted", days_ago=1),
    )

    metrics = await _metrics()

    assert metrics["expired_7d"] == 2
    assert metrics["cap_evictions_7d"] == 2


async def test_cache_hit_rate_is_a_share_of_all_prompt_tokens():
    """Cached tail leaves almost no ``input_tokens``; the rate must stay within 0..1."""
    await _seed(
        ApiUsageDaily(
            user_id=1,
            date=NOW.date().isoformat(),
            input_tokens=8,
            output_tokens=500,
            cache_read_tokens=60_000,
            cache_creation_tokens=20_000,
            request_count=3,
        )
    )

    metrics = await _metrics()

    assert metrics["cache_hit_rate_chat_7d"] == round(60_000 / 80_008, 3)


async def test_cache_hit_rate_is_none_without_usage():
    assert (await _metrics())["cache_hit_rate_chat_7d"] is None
