"""Tests for log_redaction — no athlete data in the container logs (#572)."""

import logging
from uuid import uuid4

import pytest
from dramatiq import Message
from pydantic import BaseModel, ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, StatementError

from data.db.common import get_session, get_sync_session
from log_redaction import RedactingFilter, actor_message_label, describe_error, escape_control, safe_traceback


class _Model(BaseModel):
    weight: float


def _validation_error(value: str) -> ValidationError:
    with pytest.raises(ValidationError) as exc_info:
        _Model.model_validate({"weight": value})
    return exc_info.value


def _format(msg: str, *args, exc: BaseException | None = None) -> tuple[str, logging.LogRecord]:
    """Pass a record through the filter and the stock formatter, like the loggers do."""
    exc_info = (type(exc), exc, exc.__traceback__) if exc else None
    record = logging.LogRecord("x", logging.ERROR, __file__, 1, msg, args, exc_info)
    assert RedactingFilter().filter(record)
    return logging.Formatter("%(message)s").format(record), record


class TestDescribeError:
    def test_validation_error_keeps_path_and_type(self):
        mark = uuid4().hex
        exc = _validation_error(mark)
        assert mark in str(exc)
        assert describe_error(exc) == "ValidationError(weight:float_parsing)"

    async def test_asyncpg_error_keeps_class_and_sqlstate(self):
        mark = uuid4().hex
        with pytest.raises(DBAPIError) as exc_info:
            async with get_session() as session:
                await session.execute(text(f"SELECT '{mark}'::text::int"))
        assert mark in str(exc_info.value)
        assert describe_error(exc_info.value).endswith(", SQLSTATE 22P02)")
        assert mark not in safe_traceback(exc_info.value)

    def test_psycopg2_error_keeps_class_and_sqlstate(self):
        """The actors use the sync engine."""
        mark = uuid4().hex
        with pytest.raises(DBAPIError) as exc_info, get_sync_session() as session:
            session.execute(text(f"SELECT '{mark}'::text::int"))
        assert mark in str(exc_info.value)
        assert describe_error(exc_info.value) == "DataError(InvalidTextRepresentation, SQLSTATE 22P02)"

    def test_statement_error_without_sqlstate(self):
        exc = StatementError("text", "SELECT 1", {}, ValueError("private"))
        assert describe_error(exc) == "StatementError(ValueError)"

    def test_other_errors_keep_only_the_class(self):
        assert describe_error(RuntimeError("private")) == "RuntimeError"


class TestSafeTraceback:
    @staticmethod
    def _raise_chain(mark: str, *, explicit: bool, suppress: bool = False):
        try:
            _Model.model_validate({"weight": mark})
        except ValidationError as e:
            error = RuntimeError(f"wrapped {mark}")
            if suppress:
                raise error from None
            if explicit:
                raise error from e
            raise error

    @pytest.mark.parametrize(
        ("explicit", "link"),
        [(True, "was the direct cause of"), (False, "During handling of the above exception")],
    )
    def test_chain_keeps_frames_and_order_without_texts(self, explicit, link):
        mark = uuid4().hex
        with pytest.raises(RuntimeError) as exc_info:
            self._raise_chain(mark, explicit=explicit)

        output, record = _format("Failed", exc=exc_info.value)

        assert mark not in output
        assert "in _raise_chain" in output
        assert output.index("ValidationError(weight:float_parsing)") < output.index(link)
        assert output.index(link) < output.rindex("RuntimeError")
        assert output.endswith("\nRuntimeError")
        assert record.exc_info[1] is exc_info.value  # Sentry reads it

    def test_suppressed_context_is_not_printed(self):
        with pytest.raises(RuntimeError) as exc_info:
            self._raise_chain("x", explicit=False, suppress=True)
        assert "ValidationError" not in safe_traceback(exc_info.value)

    def test_cycle_ends(self):
        first, second = RuntimeError(), ValueError()
        first.__cause__, second.__cause__ = second, first
        assert safe_traceback(first).count("RuntimeError") == 1


class TestEscapeControl:
    @pytest.mark.parametrize("char", ["\n", "\r", "\x1b", "\x85", "\u2028", "\u2029", "\ud800"])
    def test_value_stays_on_one_line_and_can_be_written(self, char):
        output, _ = _format("type=%s user_id=%d", f"A{char}B", 7)
        assert char not in output
        assert len(output.splitlines()) == 1
        output.encode("utf-8")

    def test_other_text_is_unchanged(self):
        assert escape_control("Бег: Zone 2 — ok") == "Бег: Zone 2 — ok"

    def test_field_name_in_error_path(self):
        class Strict(BaseModel, extra="forbid"):
            pass

        with pytest.raises(ValidationError) as exc_info:
            Strict.model_validate({"a\nb": 1})
        assert describe_error(exc_info.value) == r"ValidationError(a\nb:extra_forbidden)"


@pytest.mark.parametrize(
    ("kwargs", "suffix"),
    [({"user": {"id": 7, "username": "x"}}, " user_id=7"), ({"user_id": 7}, " user_id=7"), ({"text": "x"}, "")],
)
def test_actor_message_label(kwargs, suffix):
    message = Message("default", "actor_x", ("private",), kwargs, {})
    assert actor_message_label(message) == f"actor_x [{message.message_id}]{suffix}"
