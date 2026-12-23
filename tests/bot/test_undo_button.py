"""Tests for the inline undo of user_facts mutations in bot/main.py.

One chat turn gets one button. The tap reverses every ``save_fact`` /
``deactivate_fact`` of the turn, last mutation first.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.error import TelegramError

from bot.agent import ChatResult
from bot.i18n import get_language, set_language
from bot.main import (
    _LAST_UNDO_MSG_ID_KEY,
    _LAST_UNDOABLE_KEY,
    _UNDO_CALLBACK_DATA,
    _UNDO_EXPIRE_SECONDS,
    _clear_prior_undo_button,
    _expire_undo_button,
    _extract_turn_undoables,
    _stash_undo,
    _undo_reply,
    _undo_row,
    fact_undo,
    handle_chat_message,
    handle_photo_message,
    workout_dialog_text,
    workout_sport_chosen,
)

SAVED_1 = {"fact_id": 1, "tool": "save_fact"}
SAVED_2 = {"fact_id": 2, "tool": "save_fact"}
DEACTIVATED_1 = {"fact_id": 1, "tool": "deactivate_fact"}


def _save(fact_id: int) -> dict:
    return {
        "name": "save_fact",
        "input": {"topic": "injury", "fact": "x"},
        "result": {"fact_id": fact_id, "evicted_ids": [], "warning": None},
    }


def _deactivate(fact_id: int, *, deactivated: bool = True) -> dict:
    return {
        "name": "deactivate_fact",
        "input": {"fact_id": fact_id, "reason": "contradicted"},
        "result": {"fact_id": fact_id, "deactivated": deactivated},
    }


class TestExtractTurnUndoables:
    def test_no_calls(self):
        assert _extract_turn_undoables([]) == []

    def test_single_save(self):
        assert _extract_turn_undoables([_save(1)]) == [{"fact_id": 1, "tool": "save_fact"}]

    def test_two_saves_keep_call_order(self):
        assert _extract_turn_undoables([_save(1), _save(2)]) == [
            {"fact_id": 1, "tool": "save_fact"},
            {"fact_id": 2, "tool": "save_fact"},
        ]

    def test_replacement_keeps_both_mutations(self):
        assert _extract_turn_undoables([_deactivate(1), _save(2)]) == [
            {"fact_id": 1, "tool": "deactivate_fact"},
            {"fact_id": 2, "tool": "save_fact"},
        ]

    def test_failed_save_is_skipped(self):
        failed = {"name": "save_fact", "input": {"topic": "injury"}, "result": {"error": "fact too long"}}
        assert _extract_turn_undoables([failed, _save(2)]) == [{"fact_id": 2, "tool": "save_fact"}]

    def test_deactivate_of_inactive_fact_is_skipped(self):
        assert _extract_turn_undoables([_deactivate(1, deactivated=False)]) == []

    def test_other_tools_and_empty_results_are_ignored(self):
        calls = [
            {"name": "suggest_race", "input": {"dry_run": True}, "result": {"fact_id": 9}},
            {"name": "save_fact", "input": {}, "result": None},
        ]
        assert _extract_turn_undoables(calls) == []


class TestUndoRow:
    def test_no_mutations_no_row(self):
        assert _undo_row([]) is None

    @pytest.mark.parametrize(
        "undoables, label",
        [
            ([SAVED_1], "🗑 Забудь это"),
            ([DEACTIVATED_1], "↩️ Вернуть"),
            ([SAVED_1, SAVED_2], "↩️ Отменить всё (2)"),
            ([DEACTIVATED_1, SAVED_2], "↩️ Отменить всё (2)"),
        ],
    )
    def test_one_button_per_turn(self, undoables, label):
        row = _undo_row(undoables)
        assert [(b.text, b.callback_data) for b in row] == [(label, _UNDO_CALLBACK_DATA)]


class TestStashUndo:
    SENT = SimpleNamespace(chat_id=100, message_id=55)

    def test_keeps_all_mutations_and_schedules_expiry(self):
        ctx = MagicMock(user_data={})

        _stash_undo(ctx, self.SENT, 7, [SAVED_1, SAVED_2])

        assert ctx.user_data == {_LAST_UNDOABLE_KEY: [SAVED_1, SAVED_2], _LAST_UNDO_MSG_ID_KEY: 55}
        ctx.job_queue.run_once.assert_called_once_with(
            _expire_undo_button,
            when=_UNDO_EXPIRE_SECONDS,
            data={"chat_id": 100, "message_id": 55, "tg_user_id": 7},
        )

    def test_nothing_to_undo(self):
        ctx = MagicMock(user_data={})

        _stash_undo(ctx, self.SENT, 7, [])

        assert ctx.user_data == {}
        ctx.job_queue.run_once.assert_not_called()

    def test_works_without_job_queue(self):
        ctx = MagicMock(user_data={}, job_queue=None)

        _stash_undo(ctx, self.SENT, 7, [SAVED_1])

        assert ctx.user_data[_LAST_UNDOABLE_KEY] == [SAVED_1]


def _expiry_context(ctx, tg_user_id: int):
    """Job context for the expiry that the latest ``_stash_undo`` scheduled on ``ctx``."""
    return MagicMock(
        job=SimpleNamespace(data=ctx.job_queue.run_once.call_args.kwargs["data"]),
        application=SimpleNamespace(user_data={tg_user_id: ctx.user_data}),
        bot=MagicMock(edit_message_reply_markup=AsyncMock()),
    )


class TestExpireUndoButton:
    SENT = SimpleNamespace(chat_id=100, message_id=55)

    async def test_clears_own_stash_and_button(self):
        ctx = MagicMock(user_data={})
        _stash_undo(ctx, self.SENT, 7, [SAVED_1, SAVED_2])
        job_ctx = _expiry_context(ctx, 7)

        await _expire_undo_button(job_ctx)

        assert ctx.user_data == {}
        job_ctx.bot.edit_message_reply_markup.assert_awaited_once_with(chat_id=100, message_id=55, reply_markup=None)

    async def test_keeps_stash_of_a_newer_message(self):
        ctx = MagicMock(user_data={})
        _stash_undo(ctx, self.SENT, 7, [SAVED_1])
        first_job_ctx = _expiry_context(ctx, 7)
        _stash_undo(ctx, SimpleNamespace(chat_id=100, message_id=77), 7, [SAVED_2])

        await _expire_undo_button(first_job_ctx)

        assert ctx.user_data == {_LAST_UNDOABLE_KEY: [SAVED_2], _LAST_UNDO_MSG_ID_KEY: 77}
        first_job_ctx.bot.edit_message_reply_markup.assert_awaited_once_with(
            chat_id=100, message_id=55, reply_markup=None
        )

    async def test_telegram_error_is_swallowed(self):
        ctx = MagicMock(user_data={})
        _stash_undo(ctx, self.SENT, 7, [SAVED_1])
        job_ctx = _expiry_context(ctx, 7)
        job_ctx.bot.edit_message_reply_markup.side_effect = TelegramError("Message is not modified")

        await _expire_undo_button(job_ctx)

        job_ctx.bot.edit_message_reply_markup.assert_awaited_once()
        assert ctx.user_data == {}


class TestClearPriorUndoButton:
    @staticmethod
    def _ctx(user_data, error=None):
        bot = MagicMock(edit_message_reply_markup=AsyncMock(side_effect=error))
        return MagicMock(user_data=user_data, bot=bot)

    async def test_clears_stash_and_prior_button(self):
        ctx = self._ctx({_LAST_UNDOABLE_KEY: [SAVED_1], _LAST_UNDO_MSG_ID_KEY: 40})

        await _clear_prior_undo_button(ctx, 100)

        assert ctx.user_data == {}
        ctx.bot.edit_message_reply_markup.assert_awaited_once_with(chat_id=100, message_id=40, reply_markup=None)

    async def test_no_prior_button(self):
        ctx = self._ctx({})

        await _clear_prior_undo_button(ctx, 100)

        ctx.bot.edit_message_reply_markup.assert_not_awaited()

    async def test_telegram_error_is_swallowed(self):
        ctx = self._ctx({_LAST_UNDOABLE_KEY: [SAVED_1], _LAST_UNDO_MSG_ID_KEY: 40}, TelegramError("Message not found"))

        await _clear_prior_undo_button(ctx, 100)

        ctx.bot.edit_message_reply_markup.assert_awaited_once()
        assert ctx.user_data == {}


class TestHandlersShowTurnUndo:
    """All four chat surfaces render the button and stash the whole turn."""

    HANDLERS = [handle_chat_message, handle_photo_message, workout_sport_chosen, workout_dialog_text]

    @staticmethod
    async def _run_turn(handler, ctx, tool_calls, monkeypatch, tmp_path):
        """Run one chat turn. Returns (agent.chat mock, incoming message mock)."""
        monkeypatch.setattr("bot.main.__file__", str(tmp_path / "bot" / "main.py"))  # photo upload dir
        chat = AsyncMock(return_value=ChatResult(text="ok", tool_calls=tool_calls))
        monkeypatch.setattr("bot.main.agent", MagicMock(chat=chat))

        message = MagicMock(text="hi", caption="hi", reply_to_message=None)
        message.chat_id = 100
        message.chat.send_action = AsyncMock()
        message.reply_text = AsyncMock(return_value=SimpleNamespace(chat_id=100, message_id=55))
        photo_file = MagicMock(file_size=3, download_as_bytearray=AsyncMock(return_value=bytearray(b"jpg")))
        message.photo = [MagicMock(get_file=AsyncMock(return_value=photo_file))]
        query = MagicMock(data="workout:Run", message=message)
        query.answer = AsyncMock()
        query.edit_message_reply_markup = AsyncMock()
        update = MagicMock(message=message, callback_query=query)
        update.effective_chat.id = 100
        update.effective_user.id = 7  # Telegram id, differs from the DB id in ``user``
        user = SimpleNamespace(id=1, mcp_token="tok", language="ru", role="athlete", last_donation_at=None)

        await handler.__wrapped__(update, ctx, user=user)
        return chat, message

    @pytest.mark.parametrize("handler", HANDLERS)
    async def test_replacement_turn(self, handler, monkeypatch, tmp_path):
        ctx = MagicMock(user_data={})

        chat, message = await self._run_turn(handler, ctx, [_deactivate(1), _save(2)], monkeypatch, tmp_path)

        assert {"save_fact", "deactivate_fact"} <= chat.await_args.kwargs["tool_calls_filter"]
        keyboard = message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
        assert [b.text for row in keyboard for b in row if b.callback_data == _UNDO_CALLBACK_DATA] == [
            "↩️ Отменить всё (2)"
        ]
        assert ctx.user_data[_LAST_UNDOABLE_KEY] == [DEACTIVATED_1, SAVED_2]
        assert ctx.user_data[_LAST_UNDO_MSG_ID_KEY] == 55
        assert ctx.job_queue.run_once.call_args.kwargs["data"] == {"chat_id": 100, "message_id": 55, "tg_user_id": 7}

    @pytest.mark.parametrize("handler", HANDLERS)
    async def test_next_turn_replaces_prior_button(self, handler, monkeypatch, tmp_path):
        ctx = MagicMock(user_data={_LAST_UNDOABLE_KEY: [SAVED_1], _LAST_UNDO_MSG_ID_KEY: 40})
        ctx.bot.edit_message_reply_markup = AsyncMock()

        await self._run_turn(handler, ctx, [_deactivate(1), _save(2)], monkeypatch, tmp_path)

        ctx.bot.edit_message_reply_markup.assert_awaited_once_with(chat_id=100, message_id=40, reply_markup=None)
        assert ctx.user_data[_LAST_UNDOABLE_KEY] == [DEACTIVATED_1, SAVED_2]
        assert ctx.user_data[_LAST_UNDO_MSG_ID_KEY] == 55

    @pytest.mark.parametrize("handler", HANDLERS)
    async def test_turn_without_mutations_clears_prior_button(self, handler, monkeypatch, tmp_path):
        ctx = MagicMock(user_data={_LAST_UNDOABLE_KEY: [SAVED_1], _LAST_UNDO_MSG_ID_KEY: 40})
        ctx.bot.edit_message_reply_markup = AsyncMock()

        await self._run_turn(handler, ctx, [], monkeypatch, tmp_path)

        ctx.bot.edit_message_reply_markup.assert_awaited_once_with(chat_id=100, message_id=40, reply_markup=None)
        assert ctx.user_data.keys().isdisjoint({_LAST_UNDOABLE_KEY, _LAST_UNDO_MSG_ID_KEY})


def _forget(fact_id: int) -> tuple[str, dict]:
    return "deactivate_fact", {"fact_id": fact_id, "reason": "user_request"}


def _restore(fact_id: int) -> tuple[str, dict]:
    return "reactivate_fact", {"fact_id": fact_id}


OK = {"deactivated": True}
RESTORED = {"reactivated": True}
NOOP = {"deactivated": False}
TOOL_ERROR = {"error": "boom"}
TOOL_CRASH = {"text": "Error executing tool deactivate_fact: boom"}
NETWORK = RuntimeError("network down")


class TestFactUndo:
    @staticmethod
    async def _tap(monkeypatch, ctx, outcomes):
        """Tap the button. Returns (MCP calls in order, reply text)."""
        client = MagicMock(call_tool=AsyncMock(side_effect=outcomes))
        monkeypatch.setattr("bot.main.MCPClient", MagicMock(return_value=client))
        query = MagicMock()
        query.answer = AsyncMock()
        query.edit_message_reply_markup = AsyncMock()
        query.message.reply_text = AsyncMock()

        await fact_undo.__wrapped__(MagicMock(callback_query=query), ctx, user=SimpleNamespace(id=1, mcp_token="tok"))

        query.answer.assert_awaited_once()
        query.edit_message_reply_markup.assert_awaited_once_with(reply_markup=None)
        query.message.reply_text.assert_awaited_once()
        return [c.args for c in client.call_tool.await_args_list], query.message.reply_text.await_args.args[0]

    @staticmethod
    def _ctx(*undoables):
        return MagicMock(user_data={_LAST_UNDOABLE_KEY: list(undoables), _LAST_UNDO_MSG_ID_KEY: 55})

    @pytest.mark.parametrize(
        "undoables, expected",
        [
            ([SAVED_1, SAVED_2], [_forget(2), _forget(1)]),
            ([DEACTIVATED_1, SAVED_2], [_forget(2), _restore(1)]),
            ([SAVED_1, DEACTIVATED_1], [_restore(1), _forget(1)]),
        ],
        ids=["two-saves", "replacement", "save-then-deactivate"],
    )
    async def test_reverses_the_turn_last_mutation_first(self, monkeypatch, undoables, expected):
        calls, reply = await self._tap(monkeypatch, self._ctx(*undoables), [OK, OK])
        assert calls == expected
        assert reply == "↩️ Отменено изменений: 2."

    @pytest.mark.parametrize(
        "outcomes, reply",
        [
            ([NETWORK, OK], "Отменено 1 из 2. Остальное попроси исправить текстом."),
            ([OK, TOOL_ERROR], "Отменено 1 из 2. Остальное попроси исправить текстом."),
            ([OK, TOOL_CRASH], "Отменено 1 из 2. Остальное попроси исправить текстом."),
            # Evicted by the topic cap later in the same turn: already inactive.
            ([OK, NOOP], "↩️ Отменено изменений: 2."),
            ([NOOP, NOOP], "Кнопка уже сработала раньше."),
            ([NETWORK, TOOL_ERROR], "Не получилось отменить — попробуй написать в чате."),
        ],
    )
    async def test_several_mutations_reply(self, monkeypatch, outcomes, reply):
        calls, actual = await self._tap(monkeypatch, self._ctx(SAVED_1, SAVED_2), outcomes)
        assert len(calls) == 2  # a failure doesn't stop the rest
        assert actual == reply

    async def test_replacement_when_old_fact_is_not_restored(self, monkeypatch):
        calls, reply = await self._tap(monkeypatch, self._ctx(DEACTIVATED_1, SAVED_2), [OK, NETWORK])
        assert calls == [_forget(2), _restore(1)]
        assert reply == "Отменено 1 из 2. Остальное попроси исправить текстом."

    @pytest.mark.parametrize(
        "undoable, outcome, call, reply",
        [
            (SAVED_1, OK, _forget(1), "🗑 Факт удалён."),
            (DEACTIVATED_1, RESTORED, _restore(1), "↩️ Факт восстановлен."),
            (SAVED_1, NOOP, _forget(1), "Кнопка уже сработала раньше."),
            (SAVED_1, TOOL_ERROR, _forget(1), "Кнопка уже сработала раньше."),
            (SAVED_1, NETWORK, _forget(1), "Не удалось отменить, попробуй ещё раз."),
        ],
    )
    async def test_single_mutation_reply(self, monkeypatch, undoable, outcome, call, reply):
        assert await self._tap(monkeypatch, self._ctx(undoable), [outcome]) == ([call], reply)

    async def test_expired_button(self, monkeypatch):
        calls, reply = await self._tap(monkeypatch, MagicMock(user_data={}), [])
        assert calls == []
        assert reply == "Нечего отменять — кнопка истекла."

    async def test_second_tap_does_nothing(self, monkeypatch):
        ctx = self._ctx(SAVED_1, SAVED_2)
        await self._tap(monkeypatch, ctx, [OK, OK])
        assert ctx.user_data == {}

        calls, reply = await self._tap(monkeypatch, ctx, [])
        assert calls == []
        assert reply == "Нечего отменять — кнопка истекла."

    async def test_concurrent_taps(self, monkeypatch):
        """The stash is read and removed in one go, so only one of two parallel taps gets it."""

        async def yield_to_loop(*args, **kwargs):
            await asyncio.sleep(0)
            return OK

        client = MagicMock(call_tool=AsyncMock(side_effect=yield_to_loop))
        monkeypatch.setattr("bot.main.MCPClient", MagicMock(return_value=client))
        query = MagicMock(
            answer=AsyncMock(side_effect=yield_to_loop),
            edit_message_reply_markup=AsyncMock(side_effect=yield_to_loop),
        )
        query.message.reply_text = AsyncMock()
        update = MagicMock(callback_query=query)
        ctx = self._ctx(SAVED_1, SAVED_2)
        user = SimpleNamespace(id=1, mcp_token="tok")

        await asyncio.gather(*(fact_undo.__wrapped__(update, ctx, user=user) for _ in range(2)))

        assert [c.args for c in client.call_tool.await_args_list] == [_forget(2), _forget(1)]
        assert sorted(c.args[0] for c in query.message.reply_text.await_args_list) == [
            "Нечего отменять — кнопка истекла.",
            "↩️ Отменено изменений: 2.",
        ]


class TestEnglish:
    @pytest.fixture(autouse=True)
    def _english(self):
        previous = get_language()
        set_language("en")
        yield
        set_language(previous)

    def test_button(self):
        assert _undo_row([SAVED_1, SAVED_2])[0].text == "↩️ Undo all (2)"

    @pytest.mark.parametrize(
        "undoables, results, reply",
        [
            ([SAVED_1, SAVED_2], [OK, OK], "↩️ Changes undone: 2."),
            ([SAVED_1, SAVED_2], [OK, None], "Undone 1 of 2. Ask me in the chat to fix the rest."),
            ([SAVED_1, SAVED_2], [None, None], "Couldn't undo — try asking in the chat."),
            ([SAVED_1], [None], "Couldn't undo, try again."),
            ([SAVED_1], [NOOP], "This button has already been used."),
        ],
    )
    def test_replies(self, undoables, results, reply):
        assert _undo_reply(undoables, results) == reply
