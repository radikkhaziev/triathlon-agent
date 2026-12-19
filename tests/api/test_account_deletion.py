"""POST /api/account/delete-data and the reconnect guard around it."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import api.routers.account as account
import api.routers.intervals.oauth as oauth
from api.routers.account import delete_account_data
from api.routers.intervals.oauth import (
    _generate_oauth_state,
    intervals_oauth_callback,
    intervals_oauth_disconnect,
    intervals_oauth_init,
)
from data.db import User, get_session
from data.intervals.client import IntervalsAsyncClient, IntervalsAuthError

_OAUTH = "api.routers.intervals.oauth"


async def _athlete(**kw) -> User:
    values = {
        "id": 2,
        "chat_id": "222",
        "role": "athlete",
        "athlete_id": "i2",
        "display_name": "Name",
        "intervals_access_token_encrypted": "secret",
        "bot_chat_initialized": True,
    } | kw
    async with get_session() as session:
        session.add(User(**values))
        await session.commit()
    return await User.get_by_id(2)


def _intervals(disconnect: AsyncMock) -> MagicMock:
    client = MagicMock()
    client.return_value.__aenter__ = AsyncMock(return_value=MagicMock(disconnect_app=disconnect))
    client.return_value.__aexit__ = AsyncMock(return_value=False)
    return client


async def _delete(user: User, disconnect: AsyncMock, *, disconnected: bool = True) -> MagicMock:
    with (
        patch.object(IntervalsAsyncClient, "for_user", _intervals(disconnect)),
        patch.object(account, "actor_delete_user_data") as actor,
    ):
        result = await delete_account_data(user=user)
    assert result == {"status": "scheduled", "intervals_disconnected": disconnected}
    return actor


def test_anonymous_gets_401():
    app = FastAPI()
    app.include_router(account.router)
    assert TestClient(app).post("/api/account/delete-data").status_code == 401


async def test_demo_gets_403_and_the_owner_keeps_the_data():
    user = await _athlete()
    user.role = "demo"
    with patch.object(account, "actor_delete_user_data") as actor, pytest.raises(HTTPException) as exc:
        await delete_account_data(user=user)

    assert exc.value.status_code == 403
    actor.send_with_options.assert_not_called()
    assert (await User.get_by_id(2)).athlete_id == "i2"


async def test_disconnects_clears_the_user_and_schedules_the_actor():
    disconnect = AsyncMock()
    actor = await _delete(await _athlete(), disconnect)

    disconnect.assert_awaited_once()
    user = await User.get_by_id(2)
    assert (user.athlete_id, user.display_name, user.is_active) == (None, None, False)
    options = actor.send_with_options.call_args.kwargs
    assert options["delay"] == 60_000
    # The snapshot is older than the erasure, otherwise the confirmation is suppressed.
    assert options["kwargs"]["user"].bot_chat_initialized is True


async def test_failed_disconnect_does_not_stop_the_deletion():
    actor = await _delete(await _athlete(), AsyncMock(side_effect=RuntimeError("down")), disconnected=False)

    actor.send_with_options.assert_called_once()
    assert (await User.get_by_id(2)).athlete_id is None


async def test_athlete_without_a_token_must_disconnect_in_intervals():
    disconnect = AsyncMock()
    await _delete(await _athlete(intervals_access_token_encrypted=None), disconnect, disconnected=False)

    disconnect.assert_not_awaited()


async def test_slow_disconnect_is_cut_off(monkeypatch):
    monkeypatch.setattr(oauth, "_DISCONNECT_TIMEOUT_SEC", 0.01)

    async def hang():
        await asyncio.sleep(30)

    actor = await _delete(await _athlete(), AsyncMock(side_effect=hang), disconnected=False)

    actor.send_with_options.assert_called_once()


async def test_oauth_init_is_rejected_until_the_deletion_is_done():
    await _athlete()
    await User.erase_personal_data(2)
    await User.set_bot_chat_initialized("222", True)
    with patch(f"{_OAUTH}.actor_delete_user_data") as actor, pytest.raises(HTTPException) as exc:
        await intervals_oauth_init(user=await User.get_by_id(2))

    assert (exc.value.status_code, exc.value.detail) == (409, {"error": "data_deletion_in_progress"})
    actor.send_with_options.assert_called_once()


async def test_oauth_callback_is_rejected_until_the_deletion_is_done():
    await _athlete()
    await User.erase_personal_data(2)
    token = MagicMock(status_code=200)
    token.json.return_value = {"access_token": "t", "scope": "", "athlete": {"id": "i2"}}
    with patch(f"{_OAUTH}.httpx.AsyncClient") as client:
        client.return_value.__aenter__.return_value.post = AsyncMock(return_value=token)
        response = await intervals_oauth_callback(code="c", state=_generate_oauth_state(2))

    assert response.headers["location"].endswith("error=oauth_deletion_pending")
    assert (await User.get_by_id(2)).athlete_id is None


async def test_settings_disconnect_revokes_in_intervals_and_keeps_the_data():
    disconnect = AsyncMock()
    with patch.object(IntervalsAsyncClient, "for_user", _intervals(disconnect)):
        result = await intervals_oauth_disconnect(user=await _athlete())

    disconnect.assert_awaited_once()
    assert result == {"status": "disconnected", "intervals_disconnected": True}
    user = await User.get_by_id(2)
    assert (user.intervals_access_token_encrypted, user.athlete_id) == (None, "i2")


async def test_settings_disconnect_clears_the_token_when_the_revoke_fails():
    with patch.object(IntervalsAsyncClient, "for_user", _intervals(AsyncMock(side_effect=RuntimeError("down")))):
        result = await intervals_oauth_disconnect(user=await _athlete())

    assert result == {"status": "disconnected", "intervals_disconnected": False}
    assert (await User.get_by_id(2)).intervals_access_token_encrypted is None


async def test_settings_disconnect_treats_401_as_already_revoked():
    gone = AsyncMock(side_effect=IntervalsAuthError(2))
    with patch.object(IntervalsAsyncClient, "for_user", _intervals(gone)):
        result = await intervals_oauth_disconnect(user=await _athlete())

    assert result["intervals_disconnected"] is True


async def test_settings_disconnect_is_closed_for_demo():
    user = await _athlete()
    user.role = "demo"
    with pytest.raises(HTTPException) as exc:
        await intervals_oauth_disconnect(user=user)

    assert exc.value.status_code == 403
    assert (await User.get_by_id(2)).intervals_access_token_encrypted == "secret"
