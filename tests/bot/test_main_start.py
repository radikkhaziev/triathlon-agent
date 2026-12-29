"""Tests for bot/handlers/account.py:start — focuses on the i18n contract.

``/start`` is the only handler not wrapped in ``@user_required`` /
``@athlete_required``, so it's the only one that has to call
``set_language`` itself. Forgetting that call (regression: existing
en-locale users got Russian welcome text on every ``/start``) is the bug
this test exists to prevent.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _make_update(
    chat_id: int,
    *,
    full_name: str = "Test User",
    username: str | None = "tester",
    language_code: str | None = None,
):
    """Build a minimal ``Update`` stand-in with the fields ``start()`` reads."""
    tg_user = SimpleNamespace(
        id=chat_id,
        username=username,
        full_name=full_name,
        language_code=language_code,
    )
    message = SimpleNamespace(reply_text=AsyncMock())
    return SimpleNamespace(effective_user=tg_user, message=message)


def _make_user(*, language: str, athlete_id: str | None = None):
    """Stand-in for the ``User`` ORM row that ``start()`` operates on."""
    return SimpleNamespace(
        id=1,
        chat_id="999",
        language=language,
        athlete_id=athlete_id,
        display_name="Test User",
        is_active=True,
        bot_chat_initialized=True,
    )


class TestStartLanguageContract:
    @pytest.mark.asyncio
    async def test_existing_en_user_gets_set_language_called(self):
        """Existing user with ``language='en'`` must end up with the chat
        contextvar set to ``'en'`` — otherwise the welcome text falls back
        to the contextvar default ('ru')."""
        from bot.handlers.account import start

        update = _make_update(chat_id=999)
        user = _make_user(language="en", athlete_id="i123")

        with (
            patch("bot.handlers.account.User.get_or_create_from_telegram", new=AsyncMock(return_value=user)),
            patch("bot.handlers.account._set_lang") as mock_set_lang,
        ):
            await start(update, MagicMock())

        mock_set_lang.assert_called_once_with("en")

    @pytest.mark.asyncio
    async def test_missing_language_falls_back_to_ru(self):
        """A null ``user.language`` should pin contextvar to 'ru' explicitly,
        not leave it at whatever leaked from a previous task — contextvars
        in PTB tasks inherit from the parent dispatcher context."""
        from bot.handlers.account import start

        update = _make_update(chat_id=999)
        user = _make_user(language=None, athlete_id="i123")

        with (
            patch("bot.handlers.account.User.get_or_create_from_telegram", new=AsyncMock(return_value=user)),
            patch("bot.handlers.account._set_lang") as mock_set_lang,
        ):
            await start(update, MagicMock())

        mock_set_lang.assert_called_once_with("ru")

    @pytest.mark.asyncio
    async def test_set_language_runs_before_first_translation_call(self):
        """Order matters: ``_set_lang`` must run before the first ``_(...)``,
        otherwise the welcome strings get translated against the previous
        contextvar and the user sees the wrong locale. The earlier version
        of this test asserted ordering relative to ``reply_text``, which is
        too late — strings are translated when the message is built (one or
        more ``_()`` calls), and that happens before ``reply_text`` is
        awaited. Patch ``bot.handlers.account._`` directly and assert ``_set_lang`` ran
        first.
        """
        from bot.handlers.account import start

        update = _make_update(chat_id=999)
        user = _make_user(language="en", athlete_id=None)  # new-user branch

        order: list[str] = []

        def _record_set_lang(lang):
            order.append(f"set_lang:{lang}")

        def _record_translate(text):
            order.append("translate")
            return text

        with (
            patch("bot.handlers.account.User.get_or_create_from_telegram", new=AsyncMock(return_value=user)),
            patch("bot.handlers.account._set_lang", side_effect=_record_set_lang),
            patch("bot.handlers.account._", side_effect=_record_translate),
        ):
            await start(update, MagicMock())

        # _set_lang fires exactly once, BEFORE any _() call. If a future edit
        # moves the assignment below the first translation, this assertion
        # catches it on the first ``_()`` invocation.
        assert order, "neither _set_lang nor _ was invoked"
        assert order[0] == "set_lang:en", f"first event must be set_lang:en, got {order[0]!r} (full order: {order})"
        assert "translate" in order, "expected at least one _() call after set_lang"


class TestStartLanguageCodePropagation:
    """``/start`` must forward Telegram's ``language_code`` to
    ``get_or_create_from_telegram`` — that's how a new English-speaking user
    gets the English welcome on their very first interaction (instead of being
    pinned to the schema-level ``ru`` default until they tap ``/lang``)."""

    @pytest.mark.asyncio
    async def test_passes_telegram_language_code_to_get_or_create(self):
        from bot.handlers.account import start

        update = _make_update(chat_id=999, language_code="en-US")
        user = _make_user(language="en", athlete_id="i123")

        get_or_create = AsyncMock(return_value=user)
        with (
            patch("bot.handlers.account.User.get_or_create_from_telegram", new=get_or_create),
            patch("bot.handlers.account._set_lang"),
        ):
            await start(update, MagicMock())

        kwargs = get_or_create.call_args.kwargs
        assert kwargs["language_code"] == "en-US", f"expected language_code='en-US', got {kwargs!r}"

    @pytest.mark.asyncio
    async def test_passes_none_when_telegram_omits_language_code(self):
        """Telegram clients may omit ``language_code`` entirely (old clients,
        some Web app contexts). Forwarded as ``None`` — DB-side normaliser
        falls back to ``en`` (international default, not the owner's ``ru``)."""
        from bot.handlers.account import start

        update = _make_update(chat_id=999, language_code=None)
        user = _make_user(language="ru", athlete_id="i123")

        get_or_create = AsyncMock(return_value=user)
        with (
            patch("bot.handlers.account.User.get_or_create_from_telegram", new=get_or_create),
            patch("bot.handlers.account._set_lang"),
        ):
            await start(update, MagicMock())

        kwargs = get_or_create.call_args.kwargs
        assert kwargs["language_code"] is None


class TestNamesAfterDataDeletion:
    @pytest.mark.parametrize(("stored", "calls"), [(None, 1), ("Old Name", 0)])
    async def test_names_are_filled_only_when_empty(self, stored, calls):
        from bot.handlers.account import start

        user = _make_user(language="en")
        user.display_name = stored
        with (
            patch("bot.handlers.account.User.get_or_create_from_telegram", new=AsyncMock(return_value=user)),
            patch("bot.handlers.account.User.set_telegram_names", new=AsyncMock()) as set_names,
        ):
            await start(_make_update(chat_id=999), MagicMock())

        assert set_names.await_count == calls
        if calls:
            set_names.assert_awaited_once_with(1, "tester", "Test User")
