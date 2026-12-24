"""Tests for the secret token check of the Telegram webhook."""

import hashlib
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from api.telegram_webhook import router
from config import settings

BOT_TOKEN = "123456:TEST-BOT-TOKEN-FOR-UNIT-TESTS"
SECRET_TOKEN = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()[:32]


@pytest.fixture
def tg_app(monkeypatch) -> MagicMock:
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", SecretStr(BOT_TOKEN))
    return MagicMock(process_update=AsyncMock())


def _post(tg_app: MagicMock, secret_token: bytes) -> int:
    app = FastAPI()
    app.include_router(router)
    app.state.tg_app = tg_app
    headers = {b"X-Telegram-Bot-Api-Secret-Token": secret_token}
    return TestClient(app).post("/telegram/webhook", json={"update_id": 1}, headers=headers).status_code


def test_valid_token_processes_update(tg_app):
    assert _post(tg_app, SECRET_TOKEN.encode()) == 200
    tg_app.process_update.assert_awaited_once()


@pytest.mark.parametrize("secret_token", [b"wrong", b"\xe9"], ids=["ascii", "non-ascii"])
def test_wrong_token_is_rejected(tg_app, secret_token):
    assert _post(tg_app, secret_token) == 403
    tg_app.process_update.assert_not_called()
