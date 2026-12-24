"""Tests for sentry_config — before_send scrubbing, traces_sampler, init guard."""

import json
import logging
import sys
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import anthropic
import pytest
import sentry_sdk
from dramatiq import Message
from dramatiq.broker import MessageProxy
from sentry_sdk.integrations.logging import EventHandler
from sentry_sdk.integrations.mcp import _set_span_input_data
from sentry_sdk.transport import Transport

from bot.agent import ClaudeAgent
from log_redaction import RedactingFilter
from sentry_config import _before_send, _before_send_transaction, _scrub_dict, _scrub_text, _traces_sampler, init_sentry


class TestScrubDict:
    def test_redacts_sensitive_keys(self):
        d = {"api_key": "secret123", "name": "test"}
        _scrub_dict(d)
        assert d["api_key"] == "[REDACTED]"
        assert d["name"] == "test"

    def test_redacts_case_insensitive(self):
        d = {"MCP_TOKEN": "tok", "Authorization": "Bearer x"}
        _scrub_dict(d)
        assert d["MCP_TOKEN"] == "[REDACTED]"
        assert d["Authorization"] == "[REDACTED]"

    def test_redacts_nested(self):
        d = {"outer": {"api_key": "secret", "safe": "ok"}}
        _scrub_dict(d)
        assert d["outer"]["api_key"] == "[REDACTED]"
        assert d["outer"]["safe"] == "ok"

    def test_redacts_partial_match(self):
        d = {"intervals_api_key_encrypted": "val", "fernet_key": "val2"}
        _scrub_dict(d)
        assert d["intervals_api_key_encrypted"] == "[REDACTED]"
        assert d["fernet_key"] == "[REDACTED]"

    def test_redacts_list_of_dicts(self):
        d = {"users": [{"token": "secret", "name": "ok"}]}
        _scrub_dict(d)
        assert d["users"][0]["token"] == "[REDACTED]"
        assert d["users"][0]["name"] == "ok"

    def test_empty_dict(self):
        d = {}
        _scrub_dict(d)
        assert d == {}


class TestBeforeSend:
    def test_scrubs_extra(self):
        event = {"extra": {"api_key": "secret", "count": 5}}
        result = _before_send(event, {})
        assert result["extra"]["api_key"] == "[REDACTED]"
        assert result["extra"]["count"] == 5

    def test_scrubs_request_headers(self):
        event = {"request": {"headers": {"authorization": "Bearer tok123"}}}
        result = _before_send(event, {})
        assert result["request"]["headers"]["authorization"] == "[REDACTED]"

    def test_drops_request_body_and_query_string(self):
        """In webhook mode the body is the Telegram update with the athlete's message (#520)."""
        event = {
            "request": {
                "url": "https://bot.example/telegram/webhook",
                "method": "POST",
                "query_string": "code=oauth-code",
                "data": {"message": {"text": "my knee hurts", "from": {"first_name": "Ann"}}},
            }
        }
        assert _before_send(event, {})["request"] == {"url": "https://bot.example/telegram/webhook", "method": "POST"}

    def test_scrubs_breadcrumbs(self):
        event = {
            "breadcrumbs": {
                "values": [
                    {"data": {"mcp_token": "tok"}},
                    {"data": {"query": "SELECT 1"}},
                ]
            }
        }
        result = _before_send(event, {})
        assert result["breadcrumbs"]["values"][0]["data"]["mcp_token"] == "[REDACTED]"
        assert result["breadcrumbs"]["values"][1]["data"]["query"] == "SELECT 1"

    def test_returns_event(self):
        event = {"message": "test"}
        assert _before_send(event, {}) is event

    def test_handles_missing_sections(self):
        event = {}
        result = _before_send(event, {})
        assert result == {}


class TestScrubText:
    """Defence-in-depth regex scrubbing for issue #147.

    Dramatiq serializes actor args via repr() into exception messages. The
    structured-dict scrubber doesn't see those strings, so regex catches them.
    """

    def test_redacts_api_key_dict_repr(self):
        text = "_actor_foo(user={'id': 1, 'api_key': '1h545g8e229f27ewxdv23z8h'})"
        scrubbed = _scrub_text(text)
        assert "1h545g8e229f27ewxdv23z8h" not in scrubbed
        assert "[REDACTED]" in scrubbed
        assert "'id': 1" in scrubbed

    def test_redacts_mcp_token_dict_repr(self):
        text = "args: {'mcp_token': 'WGcaMeXA35bfNvSrg4v7sWl-1jebW2Ne'}"
        assert "WGcaMeXA35bfNvSrg4v7sWl-1jebW2Ne" not in _scrub_text(text)

    def test_redacts_equals_form(self):
        text = "foo(api_key=abc123, count=5)"
        scrubbed = _scrub_text(text)
        assert "abc123" not in scrubbed
        assert "count=5" in scrubbed

    def test_redacts_bearer_token(self):
        text = "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.xyz"
        scrubbed = _scrub_text(text)
        assert "eyJhbGciOiJIUzI1NiJ9.xyz" not in scrubbed
        assert "Authorization" in scrubbed

    def test_redacts_secretstr_literal(self):
        text = "SecretStr('leaked-value')"
        assert "leaked-value" not in _scrub_text(text)

    def test_preserves_non_sensitive_text(self):
        text = "Normal error message with no secrets"
        assert _scrub_text(text) == text

    def test_handles_none(self):
        assert _scrub_text(None) is None

    def test_handles_empty(self):
        assert _scrub_text("") == ""


class TestBeforeSendTextScrubbing:
    """Issue #147: the actual leak in #146 was the exception.value string."""

    def test_scrubs_exception_value(self):
        event = {
            "exception": {
                "values": [
                    {
                        "value": "Failed to process message _actor_foo("
                        "user={'id': 1, 'api_key': 'real-secret-key-123'})",
                    }
                ]
            }
        }
        result = _before_send(event, {})
        assert "real-secret-key-123" not in result["exception"]["values"][0]["value"]

    def test_scrubs_event_message(self):
        event = {"message": "Login with mcp_token='tok-abcdef'"}
        result = _before_send(event, {})
        assert "tok-abcdef" not in result["message"]

    def test_scrubs_breadcrumb_message(self):
        event = {"breadcrumbs": {"values": [{"message": "Calling API with api_key='xyz999'"}]}}
        result = _before_send(event, {})
        assert "xyz999" not in result["breadcrumbs"]["values"][0]["message"]

    def test_scrubs_extra_string_values(self):
        """String values under non-sensitive keys are still scrubbed by the tree walker."""
        event = {"extra": {"context": "called foo(api_key='leaked-123')"}}
        result = _before_send(event, {})
        assert "leaked-123" not in result["extra"]["context"]

    def test_scrubs_telegram_bot_token_in_exception_value(self):
        """Issue #266/#267/#268: httpx HTTPStatusError leaks bot token via URL in exception.value."""
        leaked = "AAFmjQKLJzQWII3eRcPyzJUai4Bi38DhTuI"
        event = {
            "exception": {
                "values": [
                    {
                        "value": (
                            f"Client error '400 Bad Request' for url "
                            f"'https://api.telegram.org/bot8598544740:{leaked}/sendMessage'"
                        ),
                    }
                ]
            }
        }
        result = _before_send(event, {})
        scrubbed = result["exception"]["values"][0]["value"]
        assert leaked not in scrubbed
        assert "[REDACTED]" in scrubbed

    def test_scrubs_quoted_value_with_spaces(self):
        """Quoted value containing spaces must be fully redacted, not truncated at first space."""
        text = "password='hunter 2 with spaces'"
        event = {"exception": {"values": [{"value": text}]}}
        result = _before_send(event, {})
        scrubbed = result["exception"]["values"][0]["value"]
        assert "hunter" not in scrubbed
        assert "spaces" not in scrubbed


class TestBeforeSendMcpArguments:
    """Tool arguments in error events: containers by key, span data, pydantic messages."""

    def test_redacts_argument_containers_by_exact_name(self):
        data = {"arguments": {"note": "private"}, "kwargs": {"x": "private"}, "note": "private", "notes_count": 3}
        _before_send({"extra": data}, {})
        assert data == {
            "arguments": "[REDACTED]",
            "kwargs": "[REDACTED]",
            "note": "[REDACTED]",
            "notes_count": 3,
        }

    def test_redacts_pydantic_input_value(self):
        text = "topic\n  Field required [type=missing, input_value={'fact': 'a, b\nc'}, input_type=dict]"
        event = {"exception": {"values": [{"value": text}]}}
        value = _before_send(event, {})["exception"]["values"][0]["value"]
        assert value == "topic\n  Field required [type=missing, input_value=[REDACTED], input_type=dict]"

    def test_drops_mcp_arguments_from_trace_context(self):
        event = {"contexts": {"trace": {"data": {"mcp.request.argument.note": "private"}}}}
        assert _before_send(event, {})["contexts"]["trace"]["data"] == {}


class TestBeforeSendDatabaseErrors:
    """Issue #539: row values in database errors.

    Except in the last test, the texts hold no credential marker, so each test also
    proves that the new marker starts the string walk.
    """

    @staticmethod
    def _scrub(*texts: str) -> list[str]:
        event = {"exception": {"values": [{"value": text} for text in texts]}}
        return [exc["value"] for exc in _before_send(event, {})["exception"]["values"]]

    def test_redacts_failing_row_to_the_end(self):
        text = (
            'null value in column "topic" violates not-null constraint\n'
            "DETAIL:  Failing row contains (1, null, asthma (mild)\nsince 2019, ru).\n"
            "HINT:  asthma\n"
            "[SQL: INSERT INTO user_facts (topic) VALUES ($1)]"
        )
        assert self._scrub(text) == ['null value in column "topic" violates not-null constraint\nDETAIL: [REDACTED]']

    def test_redacts_key_in_wrapped_and_driver_errors(self):
        """The driver error is a separate exception in the chain and has no ``[SQL:`` line."""
        driver = "duplicate key value\nDETAIL:  Key (chat_id)=(123456789) already exists."
        assert self._scrub(driver, f"{driver}\n[SQL: INSERT INTO users]") == [
            "duplicate key value\nDETAIL: [REDACTED]",
            "duplicate key value\nDETAIL: [REDACTED]",
        ]

    @pytest.mark.parametrize("position", ["$2", "$2 in element #3 of executemany() sequence"])
    def test_redacts_asyncpg_argument(self, position):
        prefix = f"invalid input for query argument {position}: "
        text = f"{prefix}'asthma: mild\nsince 2019' (expected str, got 'asthma')"
        assert self._scrub(text, f"{text}\n[SQL: SELECT $2]") == [
            f"{prefix}[REDACTED]",
            f"{prefix}[REDACTED]",
        ]

    @pytest.mark.parametrize(
        "prefix",
        ["DETAIL:  Failing row contains (1, ", "invalid input for query argument $1: '"],
    )
    @pytest.mark.parametrize("tail", ["", "\n[SQL: SELECT $1]"])
    def test_sql_marker_inside_a_value_does_not_end_the_cut(self, prefix, tail):
        """A message of the athlete can hold the text that SQLAlchemy adds after the error."""
        (scrubbed,) = self._scrub(f"{prefix}asthma\n[SQL: PRIVATE_VALUE{tail}")
        assert scrubbed.endswith("[REDACTED]")
        assert "asthma" not in scrubbed
        assert "PRIVATE_VALUE" not in scrubbed

    def test_redacts_query_line_and_keeps_hint(self):
        """psycopg2 sends the query with the values already in it."""
        text = (
            "operator does not exist: integer = text\n"
            "LINE 1: SELECT 1 FROM user_facts WHERE fact = 'asthma' AND id = 'x'\n"
            "                                                              ^\n"
            "HINT:  You might need to add explicit type casts.\n\n"
            "[SQL: SELECT 1 FROM user_facts WHERE fact = %(fact)s AND id = %(id)s]"
        )
        assert self._scrub(text) == [
            "operator does not exist: integer = text\n"
            "LINE 1: [REDACTED]\n"
            "                                                              ^\n"
            "HINT:  You might need to add explicit type casts.\n\n"
            "[SQL: SELECT 1 FROM user_facts WHERE fact = %(fact)s AND id = %(id)s]"
        ]

    @pytest.mark.parametrize(
        ("tail", "expected"),
        [
            ("LINE 1: VALUES ('password:', 'has \"severe\" asthma')", "LINE 1: [REDACTED]"),
            ('DETAIL:  Failing row contains ("severe" asthma).', "DETAIL: [REDACTED]"),
        ],
    )
    def test_quoted_credential_name_does_not_hide_the_prefix(self, tail, expected):
        """The credential pattern takes a quoted value across the line break."""
        message = 'invalid input syntax for type integer: "password:"\n'
        assert self._scrub(message + tail) == [message + expected]


class TestBeforeSendTransaction:
    """Traces bypass ``before_send``, so they need their own scrubber."""

    def test_drops_mcp_arguments_from_root_and_child_spans(self):
        def data():
            return {"mcp.tool.name": "save_fact", "mcp.request.argument.fact": "knee injury"}

        event = {"contexts": {"trace": {"data": data()}}, "spans": [{"data": data()}]}
        result = _before_send_transaction(event, {})
        assert result["contexts"]["trace"]["data"] == {"mcp.tool.name": "save_fact"}
        assert result["spans"][0]["data"] == {"mcp.tool.name": "save_fact"}

    def test_argument_prefix_matches_installed_sdk(self):
        """Fails if an SDK upgrade renames the span key we drop."""
        data = {}
        span = SimpleNamespace(set_data=data.__setitem__)
        _set_span_input_data(span, "save_fact", "mcp.tool.name", "tools/call", {"fact": "PRIVATE"}, None, None, "http")
        event = {"contexts": {"trace": {"data": data}}}
        assert "PRIVATE" in repr(data)
        _before_send_transaction(event, {})
        assert not [key for key in data if key.endswith(".fact")]

    def test_drops_request_content_and_actor_args(self):
        event = {
            "request": {
                "url": "https://bot.example/telegram/webhook",
                "query_string": "code=oauth-code",
                "data": {"message": {"text": "private chat"}},
                "headers": {"x-telegram-bot-api-secret-token": "s3cr3t", "user-agent": "tg"},
            },
            "contexts": {"dramatiq": {"type": "dramatiq", "data": {"args": ["private wellness"]}}},
        }
        result = _before_send_transaction(event, {})
        assert result["request"] == {
            "url": "https://bot.example/telegram/webhook",
            "headers": {"x-telegram-bot-api-secret-token": "[REDACTED]", "user-agent": "tg"},
        }
        assert result["contexts"] == {"dramatiq": {"type": "dramatiq"}}

    def test_redacts_telegram_token_in_http_span(self):
        token = "A" * 35
        url = f"https://api.telegram.org/bot123456:{token}/sendMessage"
        event = {"spans": [{"description": f"POST {url}", "data": {"url": url}}]}
        result = _before_send_transaction(event, {})
        assert token not in repr(result)
        assert "api.telegram.org/bot123456:" in result["spans"][0]["description"]

    def test_handles_missing_sections(self):
        assert _before_send_transaction({}, {}) == {}
        assert _before_send_transaction({"spans": [{"op": "db"}]}, {}) == {"spans": [{"op": "db"}]}


class TestTracesSampler:
    def test_skips_health_check(self):
        ctx = {"transaction_context": {"name": "GET /health"}}
        assert _traces_sampler(ctx) == 0.0

    def test_skips_health_check_trailing_slash(self):
        ctx = {"transaction_context": {"name": "GET /health/"}}
        assert _traces_sampler(ctx) == 0.0

    def test_samples_other_transactions(self):
        ctx = {"transaction_context": {"name": "GET /api/wellness-day"}}
        assert _traces_sampler(ctx) == 0.1  # default from settings

    def test_samples_empty_context(self):
        ctx = {}
        assert _traces_sampler(ctx) == 0.1


def _init_kwargs() -> dict:
    """Arguments ``init_sentry`` passes to ``sentry_sdk.init`` when the DSN is set."""
    with (
        patch("sentry_config.settings") as mock_settings,
        patch("sentry_config.sentry_sdk.init") as mock_init,
    ):
        mock_settings.SENTRY_DSN = "https://key@sentry.io/123"
        mock_settings.SENTRY_ENVIRONMENT = "test"
        mock_settings.SENTRY_TRACES_SAMPLE_RATE = 0.5
        mock_settings.SENTRY_RELEASE = "v1.0"
        init_sentry()
    mock_init.assert_called_once()
    return mock_init.call_args.kwargs


class TestInitSentry:
    def test_noop_when_dsn_empty(self):
        """init_sentry should not call sentry_sdk.init when DSN is empty."""
        with (
            patch("sentry_config.settings") as mock_settings,
            patch("sentry_config.sentry_sdk.init") as mock_init,
        ):
            mock_settings.SENTRY_DSN = ""
            init_sentry()
            mock_init.assert_not_called()

    def test_calls_init_when_dsn_set(self):
        """init_sentry should call sentry_sdk.init when DSN is configured."""
        call_kwargs = _init_kwargs()
        assert call_kwargs["dsn"] == "https://key@sentry.io/123"
        assert call_kwargs["environment"] == "test"
        assert call_kwargs["release"] == "v1.0"
        assert call_kwargs["before_send_transaction"] is _before_send_transaction
        assert call_kwargs["include_local_variables"] is False


class _RecordingTransport(Transport):
    """Keeps events in memory: nothing leaves the process."""

    def __init__(self):
        super().__init__()
        self.events = []

    def capture_envelope(self, envelope):
        event = envelope.get_event()
        if event is not None:
            self.events.append(event)


@contextmanager
def _recorded_events():
    """Events the real SDK builds from the real ``init_sentry`` options.

    The integrations are off because their setup patches the whole process.
    """
    transport = _RecordingTransport()
    options = _init_kwargs() | {"integrations": [], "default_integrations": False, "transport": transport}
    with sentry_sdk.isolation_scope() as scope:
        scope.set_client(sentry_sdk.Client(**options))
        yield transport.events


class TestActorErrorEvent:
    """Issue #538: actor arguments must not reach error events."""

    @pytest.mark.parametrize(
        ("kwargs", "tags"),
        [
            ({"user": {"id": 7, "username": "KWARG-MARK"}}, {"user_id": 7}),
            ({"user_id": 7, "text": "KWARG-MARK"}, {"user_id": 7}),
            ({"text": "KWARG-MARK"}, None),
        ],
    )
    def test_worker_log_keeps_only_actor_name_and_ids(self, kwargs, tags):
        """Dramatiq's worker logs a failed message with the message object in the record."""
        message = Message("default", "actor_x", ("ARG-MARK",), kwargs, {"traceback": "OPTION-MARK"})
        record = logging.makeLogRecord(
            {
                "name": "dramatiq.worker.WorkerThread",
                "levelno": logging.ERROR,
                "levelname": "ERROR",
                "msg": "Failed to process message %s with unhandled exception.",
                "args": (MessageProxy(message),),
            }
        )
        assert "ARG-MARK" in repr(record.args)

        with _recorded_events() as events:
            EventHandler().handle(record)

        (event,) = events
        assert "MARK" not in json.dumps(event, default=str)
        assert event.get("tags") == tags
        name = f"actor_x [{message.message_id}]" + (" user_id=7" if tags else "")
        assert event["logentry"] == {
            "message": "Failed to process message %s with unhandled exception.",
            "formatted": f"Failed to process message {name} with unhandled exception.",
            "params": [name],
        }

    def test_event_survives_the_log_filter(self):
        """Issue #572: the filter cleans the container log, and Sentry still gets the exception and the user."""
        message = Message("default", "actor_x", (), {"user_id": 7}, {})
        try:
            raise RuntimeError("actor failed")
        except RuntimeError:
            exc_info = sys.exc_info()
        record = logging.makeLogRecord(
            {
                "name": "dramatiq.worker.WorkerThread",
                "levelno": logging.ERROR,
                "levelname": "ERROR",
                "msg": "Failed to process message %s with unhandled exception.",
                "args": (MessageProxy(message),),
                "exc_info": exc_info,
            }
        )
        assert RedactingFilter().filter(record)

        with _recorded_events() as events:
            EventHandler().handle(record)

        (event,) = events
        (exception,) = event["exception"]["values"]
        assert (exception["type"], exception["value"]) == ("RuntimeError", "actor failed")
        assert exception["stacktrace"]["frames"]
        assert event["tags"] == {"user_id": 7}

    def test_other_logs_are_unchanged(self):
        record = logging.makeLogRecord(
            {"name": "x", "levelno": logging.ERROR, "levelname": "ERROR", "msg": "Failed for user %d", "args": (7,)}
        )
        with _recorded_events() as events:
            EventHandler().handle(record)
        assert events[0]["logentry"] == {
            "message": "Failed for user %d",
            "formatted": "Failed for user 7",
            "params": [7],
        }

    def test_drops_dramatiq_context_data(self):
        event = {"contexts": {"dramatiq": {"type": "dramatiq", "data": {"args": ["private"], "kwargs": {}}}}}
        assert _before_send(event, {})["contexts"] == {"dramatiq": {"type": "dramatiq"}}


class TestChatErrorEvent:
    async def test_prompt_and_message_are_not_sent(self):
        """Issue #520: a failed chat call must not carry the prompt in stackframe local vars."""
        # Random marks: the event carries source lines, so a literal would match itself.
        fact, message = uuid4().hex, uuid4().hex
        agent = ClaudeAgent()
        # Port 9 refuses the connection, so the error comes from inside the anthropic client.
        agent.client = anthropic.AsyncAnthropic(api_key="x", base_url="http://127.0.0.1:9", max_retries=0, timeout=2)

        with (
            _recorded_events() as events,
            patch("bot.agent.render_athlete_block", new=AsyncMock(return_value=f"health: {fact}")),
            patch("bot.agent.MCPClient.list_tools", new=AsyncMock(return_value=[])),
            patch("bot.agent.ChatTurn.record", new=AsyncMock()),
        ):
            with pytest.raises(anthropic.APIConnectionError) as exc_info:
                await agent.chat(message, mcp_token="tok", user_id=1)
            sentry_sdk.capture_exception(exc_info.value)

        (event,) = events
        frames = [frame for exc in event["exception"]["values"] for frame in exc["stacktrace"]["frames"]]
        assert "_run_tool_use_loop" in {frame["function"] for frame in frames}
        assert not [frame["function"] for frame in frames if "vars" in frame]
        payload = json.dumps(event, default=str)
        assert fact not in payload
        assert message not in payload
