"""Tests for MCP Phase 3: Free-form Telegram chat."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from data.db import ChatTurn, get_session

# ---------------------------------------------------------------------------
# ClaudeAgent.chat()
# ---------------------------------------------------------------------------


def _make_text_response(text):
    usage = SimpleNamespace(
        input_tokens=100, output_tokens=50, cache_read_input_tokens=0, cache_creation_input_tokens=0
    )
    return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=text)], usage=usage)


class TestClaudeAgentChat:
    @pytest.mark.asyncio
    async def test_simple_chat(self):
        """Direct answer without tools."""
        from bot.agent import ClaudeAgent

        agent = ClaudeAgent.__new__(ClaudeAgent)
        agent.model = "claude-sonnet-5-6"
        agent.client = MagicMock()

        text_response = _make_text_response("Z2 — это аэробная зона, 72-82% от LTHR.")
        agent.client.messages.create = AsyncMock(return_value=text_response)

        with (patch("bot.agent.MCPClient") as mock_mcp_cls,):
            mock_mcp = MagicMock()
            mock_mcp.list_tools = AsyncMock(return_value=[])
            mock_mcp_cls.return_value = mock_mcp

            result = await agent.chat("Как правильно бегать Z2?")

        assert "Z2" in result.text
        assert agent.client.messages.create.call_count == 1

    @pytest.mark.asyncio
    async def test_chat_request_shape(self):
        """Real ``__init__`` (not ``__new__``): the default model reaches ``messages.create``,
        and chat uses 4096 max_tokens, not the 8192 tool-loop default."""
        from bot.agent import ClaudeAgent

        agent = ClaudeAgent()
        agent.client = MagicMock()

        text_response = _make_text_response("Ответ")
        agent.client.messages.create = AsyncMock(return_value=text_response)

        with (patch("bot.agent.MCPClient") as mock_mcp_cls,):
            mock_mcp = MagicMock()
            mock_mcp.list_tools = AsyncMock(return_value=[])
            mock_mcp_cls.return_value = mock_mcp

            await agent.chat("Вопрос")

        call_kwargs = agent.client.messages.create.call_args.kwargs
        assert call_kwargs["model"] == "claude-sonnet-5-6"
        assert call_kwargs["max_tokens"] == 4096
        assert call_kwargs["output_config"] == {"effort": "medium"}
        assert "thinking" not in call_kwargs

    @pytest.mark.asyncio
    async def test_chat_empty_response(self):
        """Empty response returns fallback message."""
        from bot.agent import ClaudeAgent

        agent = ClaudeAgent.__new__(ClaudeAgent)
        agent.model = "claude-sonnet-5-6"
        agent.client = MagicMock()

        # Response with no text blocks
        usage = SimpleNamespace(
            input_tokens=10, output_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0
        )
        response = SimpleNamespace(stop_reason="end_turn", content=[], usage=usage)
        agent.client.messages.create = AsyncMock(return_value=response)

        with (patch("bot.agent.MCPClient") as mock_mcp_cls,):
            mock_mcp = MagicMock()
            mock_mcp.list_tools = AsyncMock(return_value=[])
            mock_mcp_cls.return_value = mock_mcp

            result = await agent.chat("Вопрос")
        assert result.text == "Не удалось обработать запрос."


# ---------------------------------------------------------------------------
# chat_turns — every exchange is stored for analysis
# ---------------------------------------------------------------------------


def _make_agent(*responses):
    from bot.agent import ClaudeAgent

    agent = ClaudeAgent.__new__(ClaudeAgent)
    agent.model = "claude-sonnet-5-6"
    agent.client = MagicMock()
    agent.client.messages.create = AsyncMock(side_effect=list(responses))
    return agent


def _mcp_patch(tool_result=None):
    mock_mcp = MagicMock()
    mock_mcp.list_tools = AsyncMock(return_value=[])
    mock_mcp.call_tool = AsyncMock(return_value=tool_result or {})
    return patch("bot.agent.MCPClient", return_value=mock_mcp)


async def _turns() -> list[ChatTurn]:
    async with get_session() as session:
        return list((await session.execute(select(ChatTurn).order_by(ChatTurn.id))).scalars())


class TestChatTurnLog:
    async def test_exchange_is_stored(self):
        agent = _make_agent(_make_text_response("Бегай в Z2."))

        with _mcp_patch():
            await agent.chat("Как бегать?", user_id=1, source="photo", image_data=b"jpg")

        (turn,) = await _turns()
        assert (turn.user_id, turn.source, turn.user_text, turn.bot_text) == (1, "photo", "Как бегать?", "Бегай в Z2.")
        assert turn.has_image is True
        assert (turn.input_tokens, turn.output_tokens, turn.stop_reason) == (100, 50, "end_turn")
        assert (turn.model, turn.tool_calls, turn.error) == ("claude-sonnet-5-6", [], None)
        assert len(turn.prompt_hash) == 12 and isinstance(turn.tool_groups, list)

    async def test_tool_calls_are_stored_past_the_caller_filter(self):
        """The log keeps every call; ``tool_calls_filter`` narrows only the replay list."""
        tool_use = SimpleNamespace(type="tool_use", id="t1", name="get_wellness", input={"target_date": "2026-12-22"})
        first = _make_text_response("")
        first.stop_reason, first.content = "tool_use", [tool_use]
        agent = _make_agent(first, _make_text_response("HRV в норме."))

        with _mcp_patch({"hrv": 60, "big": "x" * 1000}):
            result = await agent.chat("Как HRV?", user_id=1, tool_calls_filter=set())

        (turn,) = await _turns()
        assert result.tool_calls == []
        assert turn.tool_calls == [{"name": "get_wellness", "input": {"target_date": "2026-12-22"}}]
        assert (turn.input_tokens, turn.bot_text) == (200, "HRV в норме.")
        # Same effort on every iteration: a change inside the loop resets the messages cache.
        calls = agent.client.messages.create.call_args_list
        assert [c.kwargs["output_config"] for c in calls] == [{"effort": "medium"}] * 2

    async def test_failed_call_is_stored_with_the_error(self):
        agent = _make_agent(RuntimeError("overloaded"))

        with _mcp_patch(), pytest.raises(RuntimeError):
            await agent.chat("Вопрос", user_id=1)

        (turn,) = await _turns()
        assert (turn.user_text, turn.bot_text, turn.error) == ("Вопрос", None, "RuntimeError: overloaded")
        assert (turn.has_image, turn.input_tokens) == (False, None)

    async def test_failed_tool_is_stored_with_its_name(self):
        tool_use = SimpleNamespace(type="tool_use", id="t1", name="get_wellness", input={})
        first = _make_text_response("")
        first.stop_reason, first.content = "tool_use", [tool_use]
        agent = _make_agent(first)

        with _mcp_patch() as mcp_cls, pytest.raises(RuntimeError):
            mcp_cls.return_value.call_tool.side_effect = RuntimeError("timeout")
            await agent.chat("Как HRV?", user_id=1)

        (turn,) = await _turns()
        assert (turn.tool_calls, turn.error) == ([{"name": "get_wellness", "input": {}}], "RuntimeError: timeout")

    async def test_log_failure_does_not_break_the_chat(self):
        agent = _make_agent(_make_text_response("Ответ"))

        with _mcp_patch(), patch("bot.agent.ChatTurn.record", new=AsyncMock(side_effect=RuntimeError("DB down"))):
            result = await agent.chat("Вопрос", user_id=1)

        assert result.text == "Ответ"


# ---------------------------------------------------------------------------
# Conversation history — recent chat_turns go before the new message
# ---------------------------------------------------------------------------


async def _add_turn(minutes_ago, user_text, bot_text="Ответ", **fields):
    row = {
        "source": "text",
        "user_text": user_text,
        "has_image": False,
        "bot_text": bot_text,
        "tool_calls": [],
        "tool_groups": [],
        "model": "m",
        "prompt_hash": "h",
        "latency_ms": 1,
        "created_at": datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
    }
    await ChatTurn.record(1, **(row | fields))


def _capture_first_messages(agent) -> list:
    """The tool loop appends to the same list, so copy it at the first API call."""
    captured: list = []
    responses = agent.client.messages.create.side_effect

    async def _create(**kwargs):
        if not captured:
            captured.extend(kwargs["messages"])
        return next(responses)

    agent.client.messages.create = AsyncMock(side_effect=_create)
    return captured


_DRAFT = {
    "name": "suggest_workout",
    "input": {"sport": "Run", "target_date": "2027-01-02", "steps": [{"text": "Tempo", "duration": 1234}]},
}


class TestChatHistory:
    async def test_recent_exchanges_go_before_the_message(self):
        await _add_turn(10, "первый", "ответ 1")
        await _add_turn(5, "второй", "ответ 2")
        agent = _make_agent(_make_text_response("Ок"))
        messages = _capture_first_messages(agent)

        with _mcp_patch():
            await agent.chat("а если полегче?", user_id=1)

        assert [(m["role"], m["content"]) for m in messages] == [
            ("user", "первый"),
            ("assistant", "ответ 1"),
            ("user", "второй"),
            ("assistant", "ответ 2"),
            ("user", "а если полегче?"),
        ]

    async def test_old_failed_and_unanswered_exchanges_are_left_out(self):
        await _add_turn(16, "старый")
        await _add_turn(3, "ошибка", None, error="RuntimeError: overloaded")
        await _add_turn(2, "без ответа", None)
        agent = _make_agent(_make_text_response("Ок"))
        messages = _capture_first_messages(agent)

        with _mcp_patch():
            await agent.chat("Вопрос", user_id=1)

        assert messages == [{"role": "user", "content": "Вопрос"}]

    @pytest.mark.parametrize("source", ["text", "workout_dialog"])
    async def test_message_carries_the_steps_of_the_last_draft(self, source):
        await _add_turn(1, "дай бег", tool_calls=[_DRAFT])
        agent = _make_agent(_make_text_response("Ок"))
        messages = _capture_first_messages(agent)

        with _mcp_patch():
            await agent.chat("сделай полегче", user_id=1, source=source)

        assert '"duration": 1234' in messages[-1]["content"]
        assert messages[-1]["content"].endswith("\n\nсделай полегче")

    async def test_exchange_with_history_is_stored_without_it(self):
        """The log keeps the raw message and only the tools of this exchange."""
        await _add_turn(1, "дай бег", tool_calls=[_DRAFT])
        tool_use = SimpleNamespace(type="tool_use", id="t1", name="get_recovery", input={})
        first = _make_text_response("")
        first.stop_reason, first.content = "tool_use", [tool_use]
        agent = _make_agent(first, _make_text_response("Готово"))

        with _mcp_patch(), patch("bot.agent.select_tool_groups", return_value={"core"}) as select_groups:
            await agent.chat("сделай полегче", user_id=1)

        _, turn = await _turns()
        assert (turn.user_text, turn.bot_text) == ("сделай полегче", "Готово")
        assert turn.tool_calls == [{"name": "get_recovery", "input": {}}]
        select_groups.assert_called_once_with("сделай полегче")

    async def test_failed_exchange_with_history_is_stored(self):
        await _add_turn(1, "первый")
        agent = _make_agent(RuntimeError("overloaded"))

        with _mcp_patch(), pytest.raises(RuntimeError):
            await agent.chat("второй", user_id=1)

        _, turn = await _turns()
        assert (turn.user_text, turn.tool_calls, turn.error) == ("второй", [], "RuntimeError: overloaded")

    async def test_photo_message_keeps_the_draft_in_its_own_block(self):
        await _add_turn(1, "дай бег", tool_calls=[_DRAFT])
        agent = _make_agent(_make_text_response("Ок"))
        messages = _capture_first_messages(agent)

        with _mcp_patch():
            await agent.chat("вот так", user_id=1, image_data=b"jpg")

        note, image, text = messages[-1]["content"]
        assert (note["type"], image["type"], text["text"]) == ("text", "image", "вот так")
        assert '"duration": 1234' in note["text"]

    async def test_history_failure_does_not_break_the_chat(self):
        """The log line has no error text: a database error can quote the messages."""
        agent = _make_agent(_make_text_response("Ответ"))
        messages = _capture_first_messages(agent)
        failure = AsyncMock(side_effect=RuntimeError("private text"))

        with (
            _mcp_patch(),
            patch("bot.agent.ChatTurn.get_recent", new=failure),
            patch("bot.agent.logger.warning") as warning,
        ):
            result = await agent.chat("Вопрос", user_id=1)

        assert result.text == "Ответ"
        assert messages == [{"role": "user", "content": "Вопрос"}]
        warning.assert_called_once()
        assert "private text" not in str(warning.call_args)


# ---------------------------------------------------------------------------
# handle_chat_message
# ---------------------------------------------------------------------------


def _mock_user(chat_id: str = "12345"):
    """Return a mock User object for @athlete_required decorator bypass."""
    u = MagicMock()
    u.id = 1
    u.chat_id = chat_id
    u.is_active = True
    u.athlete_id = "i001"
    u.mcp_token = "test_token"
    u.role = "owner"
    u.language = "ru"
    # _is_donor compares last_donation_at against a datetime cutoff — keep
    # the default MagicMock (truthy + uncomparable) from triggering TypeError.
    u.last_donation_at = None
    return u


class TestHandleChatMessage:
    def _make_update(self, user_id: str, text: str):
        user = SimpleNamespace(id=int(user_id))
        chat = AsyncMock()
        message = AsyncMock()
        message.text = text
        message.chat = chat
        message.reply_text = AsyncMock()
        message.reply_to_message = None
        # ``handle_chat_message`` reads ``update.effective_chat.id`` when
        # clearing prior undo buttons. A SimpleNamespace with a chat_id-like
        # int works — tests don't care about the value.
        effective_chat = SimpleNamespace(id=int(user_id))
        update = SimpleNamespace(
            effective_user=user,
            effective_chat=effective_chat,
            message=message,
            callback_query=None,
        )
        return update

    def _make_context(self):
        """Real Telegram passes a ``ContextTypes.DEFAULT_TYPE`` with mutable
        ``user_data`` and a ``job_queue``. Mirror that shape with a
        SimpleNamespace so the chat handler's race-creation /
        undoable-tool branches don't AttributeError on ``None``."""
        return SimpleNamespace(user_data={}, job_queue=None)

    @pytest.mark.asyncio
    async def test_owner_gets_response(self):
        from bot.handlers.chat import handle_chat_message

        update = self._make_update("12345", "Как дела?")
        mock_db_user = _mock_user("12345")

        with (
            patch("bot.decorator.User.get_by_chat_id", new=AsyncMock(return_value=mock_db_user)),
            patch("bot.handlers.chat.agent") as mock_agent,
        ):
            from bot.agent import ChatResult

            mock_agent.chat = AsyncMock(return_value=ChatResult(text="Всё хорошо"))
            await handle_chat_message(update, self._make_context())

        update.message.reply_text.assert_called()
        first_call = update.message.reply_text.call_args_list[0]
        assert first_call.args[0] == "Всё хорошо"

    @pytest.mark.asyncio
    async def test_non_owner_no_access(self):
        """User not in DB or not active → 'Нет доступа.'"""
        from bot.handlers.chat import handle_chat_message

        update = self._make_update("99999", "Как дела?")

        with patch("bot.decorator.User.get_by_chat_id", new=AsyncMock(return_value=None)):
            await handle_chat_message(update, self._make_context())

        # The decorator replies with "Нет доступа."
        update.message.reply_text.assert_called_once_with("Нет доступа.")

    @pytest.mark.asyncio
    async def test_markdown_fallback(self):
        """If Markdown send fails, falls back to plain text."""
        from bot.handlers.chat import handle_chat_message

        update = self._make_update("12345", "Вопрос")
        mock_db_user = _mock_user("12345")
        # First reply_text call (Markdown) raises, second (plain) succeeds
        update.message.reply_text = AsyncMock(side_effect=[Exception("Bad Request: can't parse entities"), None])

        with (
            patch("bot.decorator.User.get_by_chat_id", new=AsyncMock(return_value=mock_db_user)),
            patch("bot.handlers.chat.agent") as mock_agent,
        ):
            from bot.agent import ChatResult

            mock_agent.chat = AsyncMock(return_value=ChatResult(text="*ответ*"))
            await handle_chat_message(update, self._make_context())

        assert update.message.reply_text.call_count == 2
        # Second call — plain text (no parse_mode)
        second_call = update.message.reply_text.call_args_list[1]
        assert "parse_mode" not in second_call.kwargs

    @pytest.mark.asyncio
    async def test_error_handling(self):
        """Claude error → user-friendly error message."""
        from bot.handlers.chat import handle_chat_message

        update = self._make_update("12345", "Вопрос")
        mock_db_user = _mock_user("12345")

        with (
            patch("bot.decorator.User.get_by_chat_id", new=AsyncMock(return_value=mock_db_user)),
            patch("bot.handlers.chat.agent") as mock_agent,
        ):
            mock_agent.chat = AsyncMock(side_effect=RuntimeError("API down"))
            await handle_chat_message(update, self._make_context())

        update.message.reply_text.assert_called_with("Ошибка при обработке. Попробуй ещё раз.")


# ---------------------------------------------------------------------------
# ClaudeAgent.chat() — MCPClient wiring
# ---------------------------------------------------------------------------


class TestClaudeAgentMCPWiring:
    """ClaudeAgent.chat() creates MCPClient with correct token."""

    @pytest.mark.asyncio
    async def test_chat_creates_mcp_client_with_provided_token(self):
        """When mcp_token is provided, MCPClient receives it."""
        from bot.agent import ClaudeAgent

        agent = ClaudeAgent.__new__(ClaudeAgent)
        agent.model = "claude-sonnet-5-6"
        agent.client = MagicMock()

        text_resp = _make_text_response("Ответ")
        agent.client.messages.create = AsyncMock(return_value=text_resp)

        mock_mcp = MagicMock()
        mock_mcp.list_tools = AsyncMock(return_value=[])
        mock_mcp.call_tool = AsyncMock()

        with (patch("bot.agent.MCPClient", return_value=mock_mcp) as mock_cls,):
            await agent.chat("Вопрос", mcp_token="user_token_123")

        mock_cls.assert_called_once_with(token="user_token_123")

    @pytest.mark.asyncio
    async def test_chat_falls_back_to_default_token(self):
        """When mcp_token is None, MCPClient gets None (uses default)."""
        from bot.agent import ClaudeAgent

        agent = ClaudeAgent.__new__(ClaudeAgent)
        agent.model = "claude-sonnet-5-6"
        agent.client = MagicMock()

        text_resp = _make_text_response("Ответ")
        agent.client.messages.create = AsyncMock(return_value=text_resp)

        mock_mcp = MagicMock()
        mock_mcp.list_tools = AsyncMock(return_value=[])

        with (patch("bot.agent.MCPClient", return_value=mock_mcp) as mock_cls,):
            await agent.chat("Вопрос", mcp_token=None)

        mock_cls.assert_called_once_with(token=None)

    @pytest.mark.asyncio
    async def test_chat_passes_image_data(self):
        """When image_data is provided, message contains image block."""
        from bot.agent import ClaudeAgent

        agent = ClaudeAgent.__new__(ClaudeAgent)
        agent.model = "claude-sonnet-5-6"
        agent.client = MagicMock()

        text_resp = _make_text_response("Вижу скриншот")
        agent.client.messages.create = AsyncMock(return_value=text_resp)

        mock_mcp = MagicMock()
        mock_mcp.list_tools = AsyncMock(return_value=[])

        with (patch("bot.agent.MCPClient", return_value=mock_mcp),):
            result = await agent.chat(
                "Что тут?",
                image_data=b"\x89PNG",
                image_media_type="image/png",
            )

        call_kwargs = agent.client.messages.create.call_args.kwargs
        user_msg = call_kwargs["messages"][0]
        # Content is a list of blocks (image + text)
        assert isinstance(user_msg["content"], list)
        types = [b["type"] for b in user_msg["content"]]
        assert "image" in types
        assert "text" in types
        assert "Вижу скриншот" in result.text
