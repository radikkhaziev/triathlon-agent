"""Tests for the inline undo of user_facts mutations in bot/handlers/.

One chat turn gets one button. The tap reverses every ``save_fact`` /
``deactivate_fact`` of the turn, last mutation first.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import InlineKeyboardMarkup
from telegram.error import TelegramError

from bot.agent import ChatResult
from bot.handlers.buttons import (
    _LAST_UNDO_MSG_ID_KEY,
    _LAST_UNDOABLE_KEY,
    _UNDO_CALLBACK_DATA,
    _UNDO_EXPIRE_SECONDS,
    _clear_prior_buttons,
    _expire_undo_button,
    _extract_turn_undoables,
    _stash_undo,
    _undo_row,
)
from bot.handlers.chat import handle_chat_message, handle_photo_message
from bot.handlers.facts import _undo_reply, fact_undo
from bot.handlers.race import race_cancel, race_push
from bot.handlers.workout import (
    workout_cancel,
    workout_cancel_command,
    workout_dialog_text,
    workout_push,
    workout_sport_chosen,
)
from bot.i18n import get_language, set_language

SAVED_1 = {"fact_id": 1, "tool": "save_fact"}
SAVED_2 = {"fact_id": 2, "tool": "save_fact"}
DEACTIVATED_1 = {"fact_id": 1, "tool": "deactivate_fact"}

WORKOUT_PREVIEW = ["workout_push", "workout_cancel"]
RACE_PREVIEW = ["race_push", "race_cancel"]


def _draft(tool: str = "suggest_race", message_id: int = 55) -> dict:
    return {"name": tool, "input": {"dry_run": True}, "message_id": message_id}


def _callbacks(markup: InlineKeyboardMarkup | None) -> list[str] | None:
    return None if markup is None else [b.callback_data for row in markup.inline_keyboard for b in row]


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

        assert ctx.user_data == {
            _LAST_UNDOABLE_KEY: [SAVED_1, SAVED_2],
            _LAST_UNDO_MSG_ID_KEY: 55,
        }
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

        assert ctx.user_data == {
            _LAST_UNDOABLE_KEY: [SAVED_2],
            _LAST_UNDO_MSG_ID_KEY: 77,
        }
        first_job_ctx.bot.edit_message_reply_markup.assert_not_awaited()

    @pytest.mark.parametrize(
        "draft_key, preview", [("pending_workout", WORKOUT_PREVIEW), ("pending_race", RACE_PREVIEW)]
    )
    async def test_live_preview_stays(self, draft_key, preview):
        draft = _draft()
        ctx = MagicMock(user_data={draft_key: draft})
        _stash_undo(ctx, self.SENT, 7, [SAVED_1])
        job_ctx = _expiry_context(ctx, 7)

        await _expire_undo_button(job_ctx)

        assert ctx.user_data == {draft_key: draft}
        job_ctx.bot.edit_message_reply_markup.assert_awaited_once()
        assert _callbacks(job_ctx.bot.edit_message_reply_markup.await_args.kwargs["reply_markup"]) == preview

    async def test_preview_without_a_draft_is_removed(self):
        """/workout shows the buttons even when the model made no workout."""
        ctx = MagicMock(user_data={})
        _stash_undo(ctx, self.SENT, 7, [SAVED_1])
        job_ctx = _expiry_context(ctx, 7)

        await _expire_undo_button(job_ctx)

        job_ctx.bot.edit_message_reply_markup.assert_awaited_once_with(chat_id=100, message_id=55, reply_markup=None)

    async def test_cancel_command_drops_the_preview(self):
        ctx = MagicMock(user_data={"pending_workout": _draft()})
        _stash_undo(ctx, self.SENT, 7, [SAVED_1])
        job_ctx = _expiry_context(ctx, 7)
        update = MagicMock()
        update.message.reply_text = AsyncMock()

        await workout_cancel_command(update, ctx)
        await _expire_undo_button(job_ctx)

        job_ctx.bot.edit_message_reply_markup.assert_awaited_once_with(chat_id=100, message_id=55, reply_markup=None)

    @pytest.mark.parametrize("clear", ["next message", "undo tap"])
    async def test_message_without_undo_button_is_not_edited(self, clear, monkeypatch):
        ctx = MagicMock(user_data={"pending_race": _draft()})
        ctx.bot.edit_message_reply_markup = AsyncMock()
        _stash_undo(ctx, self.SENT, 7, [SAVED_1])
        job_ctx = _expiry_context(ctx, 7)

        if clear == "next message":
            await _clear_prior_buttons(ctx, 100, "pending_race")
        else:
            await TestFactUndo._tap(monkeypatch, ctx, [OK], left=RACE_PREVIEW)
        await _expire_undo_button(job_ctx)

        job_ctx.bot.edit_message_reply_markup.assert_not_awaited()

    async def test_telegram_error_is_swallowed(self):
        ctx = MagicMock(user_data={})
        _stash_undo(ctx, self.SENT, 7, [SAVED_1])
        job_ctx = _expiry_context(ctx, 7)
        job_ctx.bot.edit_message_reply_markup.side_effect = TelegramError("Message is not modified")

        await _expire_undo_button(job_ctx)

        job_ctx.bot.edit_message_reply_markup.assert_awaited_once()
        assert ctx.user_data == {}


class TestPreviewButtonsKeepUndo:
    """Send / cancel remove their own rows. The undo button of the same message stays."""

    HANDLERS = [
        (workout_push, "pending_workout", "suggest_workout", WORKOUT_PREVIEW),
        (workout_cancel, "pending_workout", "suggest_workout", WORKOUT_PREVIEW),
        (race_push, "pending_race", "suggest_race", RACE_PREVIEW),
        (race_cancel, "pending_race", "suggest_race", RACE_PREVIEW),
    ]

    @staticmethod
    async def _tap(handler, ctx, monkeypatch, edit=None):
        """Tap a preview button of message 55. Returns (callbacks left, MCP call mock, reply mock)."""
        call_tool = AsyncMock(return_value={"text": "ok"})
        for module in ("workout", "race"):
            monkeypatch.setattr(
                f"bot.handlers.{module}.MCPClient", MagicMock(return_value=MagicMock(call_tool=call_tool))
            )
        ctx.bot.edit_message_reply_markup = edit = edit or AsyncMock()
        query = MagicMock(answer=AsyncMock())
        query.message.chat_id = 100
        query.message.message_id = 55
        query.message.reply_text = AsyncMock()
        query.message.chat.send_action = AsyncMock()

        await handler.__wrapped__(MagicMock(callback_query=query), ctx, user=SimpleNamespace(id=1, mcp_token="tok"))

        assert edit.await_args.kwargs["message_id"] == 55
        return _callbacks(edit.await_args.kwargs["reply_markup"]), call_tool, query.message.reply_text

    @pytest.mark.parametrize("handler, draft_key, tool, preview", HANDLERS)
    async def test_undo_stays_until_expiry(self, handler, draft_key, tool, preview, monkeypatch):
        ctx = MagicMock(user_data={draft_key: _draft(tool)})
        _stash_undo(ctx, SimpleNamespace(chat_id=100, message_id=55), 7, [SAVED_1])
        job_ctx = _expiry_context(ctx, 7)

        left, _, _ = await self._tap(handler, ctx, monkeypatch)

        assert left == [_UNDO_CALLBACK_DATA]
        assert ctx.user_data[_LAST_UNDOABLE_KEY] == [SAVED_1]
        assert ctx.user_data[_LAST_UNDO_MSG_ID_KEY] == 55

        # The draft is gone, so the expiry must not bring the preview back.
        await _expire_undo_button(job_ctx)
        job_ctx.bot.edit_message_reply_markup.assert_awaited_once_with(chat_id=100, message_id=55, reply_markup=None)

    @pytest.mark.parametrize("handler, draft_key, tool, preview", HANDLERS)
    async def test_preview_only_removes_the_keyboard(self, handler, draft_key, tool, preview, monkeypatch):
        ctx = MagicMock(user_data={draft_key: _draft(tool)})
        left, _, _ = await self._tap(handler, ctx, monkeypatch)
        assert left is None

    @pytest.mark.parametrize("handler, draft_key, tool, preview", [HANDLERS[0], HANDLERS[2]])
    async def test_draft_is_sent_after_undo(self, handler, draft_key, tool, preview, monkeypatch):
        ctx = MagicMock(user_data={draft_key: _draft(tool)})
        _stash_undo(ctx, SimpleNamespace(chat_id=100, message_id=55), 7, [SAVED_1])
        await TestFactUndo._tap(monkeypatch, ctx, [OK], left=preview)

        left, call_tool, _ = await self._tap(handler, ctx, monkeypatch)

        assert left is None
        call_tool.assert_awaited_once_with(tool, {"dry_run": False})

    @pytest.mark.parametrize("undo_first", [True, False], ids=["undo-first", "preview-first"])
    @pytest.mark.parametrize("handler, draft_key, tool, preview", HANDLERS)
    async def test_quick_taps_leave_no_dead_row(self, handler, draft_key, tool, preview, undo_first, monkeypatch):
        """The second edit must not restore the row that the first one removed."""
        ctx = MagicMock(user_data={draft_key: _draft(tool)})
        _stash_undo(ctx, SimpleNamespace(chat_id=100, message_id=55), 7, [SAVED_1])

        if undo_first:
            await TestFactUndo._tap(monkeypatch, ctx, [OK], left=preview)
            left, _, _ = await self._tap(handler, ctx, monkeypatch)
            assert left is None
        else:
            left, _, _ = await self._tap(handler, ctx, monkeypatch)
            assert left == [_UNDO_CALLBACK_DATA]
            await TestFactUndo._tap(monkeypatch, ctx, [OK], left=None)

    @pytest.mark.parametrize("handler, draft_key, tool, preview", HANDLERS)
    async def test_undo_of_another_message_is_removed(self, handler, draft_key, tool, preview, monkeypatch):
        ctx = MagicMock(user_data={draft_key: _draft(tool)})
        _stash_undo(ctx, SimpleNamespace(chat_id=100, message_id=77), 7, [SAVED_1])

        left, _, _ = await self._tap(handler, ctx, monkeypatch)

        assert left is None
        assert ctx.user_data[_LAST_UNDO_MSG_ID_KEY] == 77

    @pytest.mark.parametrize("handler, draft_key, tool, preview", [HANDLERS[0], HANDLERS[2]])
    async def test_failed_edit_does_not_lose_the_draft(self, handler, draft_key, tool, preview, monkeypatch):
        ctx = MagicMock(user_data={draft_key: _draft(tool)})
        edit = AsyncMock(side_effect=TelegramError("Timed out"))
        _, call_tool, _ = await self._tap(handler, ctx, monkeypatch, edit)
        call_tool.assert_awaited_once_with(tool, {"dry_run": False})

    @pytest.mark.parametrize("handler", [workout_push, race_push])
    async def test_duplicate_tap_sends_nothing(self, handler, monkeypatch):
        with pytest.raises(TelegramError):
            await self._tap(
                handler, MagicMock(user_data={}), monkeypatch, AsyncMock(side_effect=TelegramError("not modified"))
            )

    @pytest.mark.parametrize("handler, draft_key, tool, preview", HANDLERS)
    async def test_old_preview_does_not_touch_the_new_draft(self, handler, draft_key, tool, preview, monkeypatch):
        draft = _draft(tool, message_id=77)
        ctx = MagicMock(user_data={draft_key: draft})

        left, call_tool, reply = await self._tap(handler, ctx, monkeypatch)

        assert left is None
        call_tool.assert_not_awaited()
        assert ctx.user_data == {draft_key: draft}
        reply.assert_awaited_once_with("Это превью устарело. Используй кнопки под последним.")

    @staticmethod
    def _slow_first_edit():
        """Telegram edit whose first call takes longer. Returns (mock, keyboards in the order they were applied)."""
        applied = []
        delays = iter([0.05])

        async def edit(*, chat_id, message_id, reply_markup):
            await asyncio.sleep(next(delays, 0))
            applied.append(_callbacks(reply_markup))

        return AsyncMock(side_effect=edit), applied

    @pytest.mark.parametrize("handler, draft_key, tool, preview", HANDLERS)
    async def test_concurrent_undo_leaves_no_dead_row(self, handler, draft_key, tool, preview, monkeypatch):
        ctx = MagicMock(user_data={draft_key: _draft(tool)})
        _stash_undo(ctx, SimpleNamespace(chat_id=100, message_id=55), 7, [SAVED_1])
        edit, applied = self._slow_first_edit()
        query = MagicMock(answer=AsyncMock())
        query.message.chat_id = 100
        query.message.message_id = 55
        query.message.reply_text = AsyncMock()

        async def undo():
            await asyncio.sleep(0.01)  # the edit of the preview tap is already on its way
            await fact_undo.__wrapped__(
                MagicMock(callback_query=query), ctx, user=SimpleNamespace(id=1, mcp_token="tok")
            )

        await asyncio.gather(self._tap(handler, ctx, monkeypatch, edit), undo())

        assert applied == [[_UNDO_CALLBACK_DATA], None]

    @pytest.mark.parametrize("handler, draft_key, tool, preview", HANDLERS)
    async def test_concurrent_expiry_leaves_no_dead_row(self, handler, draft_key, tool, preview, monkeypatch):
        ctx = MagicMock(user_data={draft_key: _draft(tool)})
        _stash_undo(ctx, SimpleNamespace(chat_id=100, message_id=55), 7, [SAVED_1])
        edit, applied = self._slow_first_edit()
        job_ctx = _expiry_context(ctx, 7)
        job_ctx.bot.edit_message_reply_markup = edit

        async def tap():
            await asyncio.sleep(0.01)  # the edit of the expiry job is already on its way
            await self._tap(handler, ctx, monkeypatch, edit)

        await asyncio.gather(_expire_undo_button(job_ctx), tap())

        assert applied == [preview, None]


class TestClearPriorButtons:
    @staticmethod
    def _ctx(user_data, error=None):
        bot = MagicMock(edit_message_reply_markup=AsyncMock(side_effect=error))
        return MagicMock(user_data=user_data, bot=bot)

    async def test_clears_stash_and_prior_button(self):
        ctx = self._ctx(
            {_LAST_UNDOABLE_KEY: [SAVED_1], _LAST_UNDO_MSG_ID_KEY: 40, "pending_race": _draft(message_id=40)}
        )

        await _clear_prior_buttons(ctx, 100, "pending_race")

        assert ctx.user_data == {}
        ctx.bot.edit_message_reply_markup.assert_awaited_once_with(chat_id=100, message_id=40, reply_markup=None)

    async def test_clears_a_preview_without_undo_button(self):
        """The undo was used or expired, only the preview buttons are left."""
        ctx = self._ctx({"pending_race": _draft(message_id=40)})

        await _clear_prior_buttons(ctx, 100, "pending_race")

        assert ctx.user_data == {}
        ctx.bot.edit_message_reply_markup.assert_awaited_once_with(chat_id=100, message_id=40, reply_markup=None)

    async def test_other_draft_keeps_its_buttons(self):
        """/workout after a race preview: the race draft is alive, so its buttons stay."""
        race = _draft(message_id=40)
        ctx = self._ctx({_LAST_UNDOABLE_KEY: [SAVED_1], _LAST_UNDO_MSG_ID_KEY: 40, "pending_race": race})

        await _clear_prior_buttons(ctx, 100, "pending_workout")

        assert ctx.user_data == {"pending_race": race}
        ctx.bot.edit_message_reply_markup.assert_awaited_once()
        assert _callbacks(ctx.bot.edit_message_reply_markup.await_args.kwargs["reply_markup"]) == RACE_PREVIEW

    async def test_no_prior_button(self):
        ctx = self._ctx({})

        await _clear_prior_buttons(ctx, 100, "pending_race")

        ctx.bot.edit_message_reply_markup.assert_not_awaited()

    async def test_telegram_error_is_swallowed(self):
        ctx = self._ctx({_LAST_UNDOABLE_KEY: [SAVED_1], _LAST_UNDO_MSG_ID_KEY: 40}, TelegramError("Message not found"))

        await _clear_prior_buttons(ctx, 100, "pending_race")

        ctx.bot.edit_message_reply_markup.assert_awaited_once()
        assert ctx.user_data == {}


class TestHandlersShowTurnUndo:
    """All four chat surfaces render the button and stash the whole turn."""

    HANDLERS = [handle_chat_message, handle_photo_message, workout_sport_chosen, workout_dialog_text]

    @staticmethod
    async def _run_turn(handler, ctx, tool_calls, monkeypatch, tmp_path):
        """Run one chat turn. Returns (agent.chat mock, incoming message mock)."""
        # photo upload dir
        monkeypatch.setattr("bot.handlers.chat.__file__", str(tmp_path / "bot" / "handlers" / "chat.py"))
        chat = AsyncMock(return_value=ChatResult(text="ok", tool_calls=tool_calls))
        for module in ("chat", "workout"):
            monkeypatch.setattr(f"bot.handlers.{module}.agent", MagicMock(chat=chat))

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

    @pytest.mark.parametrize(
        "handler, draft_key, tool, preview",
        [
            (handle_chat_message, "pending_race", "suggest_race", RACE_PREVIEW),
            (handle_photo_message, "pending_race", "suggest_race", RACE_PREVIEW),
            (workout_sport_chosen, "pending_workout", "suggest_workout", WORKOUT_PREVIEW),
            (workout_dialog_text, "pending_workout", "suggest_workout", WORKOUT_PREVIEW),
        ],
    )
    async def test_preview_with_undo(self, handler, draft_key, tool, preview, monkeypatch, tmp_path):
        ctx = MagicMock(user_data={})
        draft = {"name": tool, "input": {"dry_run": True}, "result": {"text": "preview"}}

        _, message = await self._run_turn(handler, ctx, [draft, _save(1)], monkeypatch, tmp_path)

        markup = message.reply_text.await_args.kwargs["reply_markup"]
        assert _callbacks(markup) == [*preview, _UNDO_CALLBACK_DATA]
        assert ctx.user_data[draft_key] == _draft(tool)

    @pytest.mark.parametrize("handler", [handle_chat_message, handle_photo_message])
    async def test_chat_without_preview_has_no_draft(self, handler, monkeypatch, tmp_path):
        ctx = MagicMock(user_data={})

        _, message = await self._run_turn(handler, ctx, [_save(1)], monkeypatch, tmp_path)

        assert _callbacks(message.reply_text.await_args.kwargs["reply_markup"]) == [_UNDO_CALLBACK_DATA]
        assert "pending_race" not in ctx.user_data

    async def test_workout_dialog_asks_for_a_preview(self, monkeypatch, tmp_path):
        """``suggest_workout`` writes to the calendar by default, and the dialog confirms with a button."""
        ctx = MagicMock(user_data={"workout_sport": "Run"})

        chat, _ = await self._run_turn(workout_dialog_text, ctx, [], monkeypatch, tmp_path)

        prompt = chat.await_args.args[0]
        assert "dry_run=True" in prompt and "push_to_intervals=False" in prompt
        assert prompt.endswith("\n\nhi")

    async def test_photo_lands_in_project_static(self, monkeypatch, tmp_path):
        """The upload directory is ``static/uploads`` at the project root: the API serves it from there."""
        await self._run_turn(handle_photo_message, MagicMock(user_data={}), [], monkeypatch, tmp_path)

        assert [p.suffix for p in (tmp_path / "static" / "uploads").iterdir()] == [".jpg"]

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
    async def _tap(monkeypatch, ctx, outcomes, left=None):
        """Tap the undo button of message 55; the ``left`` buttons must remain.

        Returns (MCP calls in order, reply text).
        """
        client = MagicMock(call_tool=AsyncMock(side_effect=outcomes))
        monkeypatch.setattr("bot.handlers.facts.MCPClient", MagicMock(return_value=client))
        query = MagicMock()
        query.answer = AsyncMock()
        ctx.bot.edit_message_reply_markup = edit = AsyncMock()
        query.message.chat_id = 100
        query.message.message_id = 55
        query.message.reply_text = AsyncMock()

        await fact_undo.__wrapped__(MagicMock(callback_query=query), ctx, user=SimpleNamespace(id=1, mcp_token="tok"))

        query.answer.assert_awaited_once()
        edit.assert_awaited_once()
        assert _callbacks(edit.await_args.kwargs["reply_markup"]) == left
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

    @pytest.mark.parametrize("preview", [WORKOUT_PREVIEW, RACE_PREVIEW])
    async def test_preview_buttons_stay(self, monkeypatch, preview):
        ctx = self._ctx(SAVED_1)
        ctx.user_data["pending_" + preview[0].removesuffix("_push")] = _draft()
        calls, _ = await self._tap(monkeypatch, ctx, [OK], left=preview)
        assert calls == [_forget(1)]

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
        monkeypatch.setattr("bot.handlers.facts.MCPClient", MagicMock(return_value=client))
        query = MagicMock(answer=AsyncMock(side_effect=yield_to_loop))
        query.message.reply_text = AsyncMock()
        update = MagicMock(callback_query=query)
        ctx = self._ctx(SAVED_1, SAVED_2)
        ctx.bot.edit_message_reply_markup = AsyncMock(side_effect=yield_to_loop)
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
