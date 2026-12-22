"""``scripts/backfill_training_load_source.py`` updates stored rows only (issue #532)."""

import asyncio
from datetime import date
from unittest.mock import MagicMock

import httpx
import pytest

from data.db import Activity, User, get_session
from data.intervals.client import IntervalsCredsMissingError, IntervalsRateLimitError
from data.intervals.dto import ActivityDTO
from scripts import backfill_training_load_source as script


def _dto(activity_id: str, tss: float | None = 41, **loads) -> ActivityDTO:
    return ActivityDTO(id=activity_id, start_date_local=date(2026, 1, 1), icu_training_load=tss, **loads)


@pytest.fixture
async def rows(test_session):
    async with get_session() as session:
        session.add(User(id=2, chat_id="other_user", role="athlete"))
        await session.flush()
        for aid, user_id, dt, loads in [
            ("a1", 1, "2024-05-01", {}),
            ("a2", 1, "2026-01-01", {}),
            ("a3", 1, "2025-06-01", {"hr_load": 7}),
            ("b1", 2, "2026-01-01", {}),
        ]:
            session.add(Activity(id=aid, user_id=user_id, start_date_local=dt, icu_training_load=41, **loads))
        await session.commit()


@pytest.fixture
def run(monkeypatch, rows):
    """Run the script with one mocked client per user; returns the clients."""

    async def _run(user_id=None, **responses):
        clients = {uid: MagicMock() for uid in (1, 2)}
        for uid, client in clients.items():
            client.__enter__.return_value = client
            client.get_activities.side_effect = responses.get(f"user_{uid}", lambda **_: [])
        monkeypatch.setattr(script, "IntervalsSyncClient", MagicMock(for_user=clients.__getitem__))
        monkeypatch.setattr(script, "_PAUSE_SEC", 0)
        await asyncio.to_thread(script.backfill, user_id)
        return clients

    return _run


async def _loads() -> dict[str, tuple]:
    async with get_session() as session:
        found = {aid: await session.get(Activity, aid) for aid in ("a1", "a2", "a3", "b1", "new")}
    return {aid: (a.power_load, a.hr_load, a.icu_training_load) for aid, a in found.items() if a}


async def test_updates_only_own_stored_rows(run):
    answer = [
        _dto("a1", power_load=41),
        _dto("a2", tss=99),  # a stub: no loads
        _dto("a3", tss=8, hr_load=8),
        _dto("b1", hr_load=1),
        _dto("new", hr_load=1),
    ]
    await run(user_1=lambda **_: answer)

    assert await _loads() == {"a1": (41, None, 41), "a2": (None, None, 41), "a3": (None, 8, 8), "b1": (None, None, 41)}


async def test_requests_cover_the_period_without_gaps(run):
    clients = await run()

    windows = [(c.kwargs["oldest"], c.kwargs["newest"]) for c in clients[1].get_activities.call_args_list]
    assert (windows[0][0], windows[-1][1]) == (date(2024, 5, 1), date(2026, 1, 1))
    assert len(windows) == 2
    assert (windows[1][0] - windows[0][1]).days == 1


@pytest.mark.parametrize("error", [IntervalsCredsMissingError(1, "no token"), httpx.ReadTimeout("timeout")])
async def test_failed_user_does_not_stop_the_others(run, error):
    await run(user_1=error, user_2=lambda **_: [_dto("b1", hr_load=41)])

    assert (await _loads())["b1"] == (None, 41, 41)


async def test_rate_limit_stops_the_script(run):
    clients = await run(user_1=IntervalsRateLimitError(3600, method="GET", path="/activities"))

    clients[2].get_activities.assert_not_called()


async def test_one_user(run):
    clients = await run(user_id=2)

    clients[1].get_activities.assert_not_called()
    clients[2].get_activities.assert_called_once()


async def test_missing_tss_does_not_replace_the_stored_one(run):
    await run(user_1=lambda **_: [_dto("a1", tss=None, hr_load=40)])

    assert (await _loads())["a1"] == (None, 40, 41)


async def test_second_run_changes_nothing(run, capsys):
    def answer(oldest, newest):
        return [_dto("a1", tss=50, power_load=50), _dto("a2", power_load=41)] if newest == date(2026, 1, 1) else []

    await run(user_id=1, user_1=answer)
    await run(user_id=1, user_1=answer)

    assert capsys.readouterr().out.splitlines() == [
        "user 1: 2024-05-01..2026-01-01, updated 2, new TSS 1 (sum +9)",
        "user 1: 2024-05-01..2026-01-01, updated 0, new TSS 0 (sum +0)",
    ]
