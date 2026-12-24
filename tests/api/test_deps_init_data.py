"""Tests for the Telegram initData signature check in ``api/deps.py``."""

import hashlib
import hmac
import time
from urllib.parse import urlencode

from api.deps import _verify_and_parse_init_data

BOT_TOKEN = "123456:TEST-BOT-TOKEN-FOR-UNIT-TESTS"


def _init_data(received_hash: str | None = None) -> str:
    """Fresh initData, signed as Telegram does unless ``received_hash`` is given."""
    fields = {"auth_date": str(int(time.time())), "user": '{"id": 42}'}
    data_check_string = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    signature = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    return urlencode({**fields, "hash": signature if received_hash is None else received_hash})


def test_valid_signature_returns_fields():
    parsed = _verify_and_parse_init_data(_init_data(), BOT_TOKEN)

    assert parsed is not None
    assert parsed["user"] == ['{"id": 42}']


def test_wrong_hash_is_rejected():
    assert _verify_and_parse_init_data(_init_data("0" * 64), BOT_TOKEN) is None


def test_non_ascii_hash_is_rejected():
    init_data = _init_data("é")

    assert "hash=%C3%A9" in init_data
    assert _verify_and_parse_init_data(init_data, BOT_TOKEN) is None
