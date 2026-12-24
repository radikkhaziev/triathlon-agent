"""Keep athlete data out of the container logs (#562, #572).

``sentry_config`` scrubs only what goes to Sentry. This module covers the log lines of the
webhook (``api``) and of a failed Dramatiq actor (``worker``).
"""

import logging
import re
import traceback

from pydantic import ValidationError
from sqlalchemy.exc import StatementError

# C0 and C1 control characters, the Unicode line separators, and lone surrogates (a JSON
# string can contain one, and the log stream cannot encode it).
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")

_CAUSE = "\nThe above exception was the direct cause of the following exception:\n\n"
_CONTEXT = "\nDuring handling of the above exception, another exception occurred:\n\n"


def escape_control(text: str) -> str:
    """Replace control characters with visible escapes, so that a value cannot start a new log line."""
    return _CONTROL.sub(lambda m: m.group().encode("unicode_escape").decode("ascii"), text)


def format_validation_errors(exc: ValidationError) -> list[str]:
    """Turn a Pydantic ``ValidationError`` into ``field.path:error_type`` strings, without values."""
    return [
        escape_control(f"{'.'.join(str(part) for part in err['loc']) or '<root>'}:{err['type']}")
        for err in exc.errors(include_input=False, include_context=False, include_url=False)
    ]


def describe_error(exc: BaseException) -> str:
    """Describe an exception without its text: the text can quote a value.

    The class name, plus the field paths of a ``ValidationError`` or the driver error class
    and the SQLSTATE of a database error.
    """
    name = type(exc).__name__
    if isinstance(exc, ValidationError):
        return f"{name}({', '.join(format_validation_errors(exc))})"
    if isinstance(exc, StatementError) and exc.orig is not None:
        # asyncpg has ``sqlstate``, psycopg2 has ``pgcode``.
        sqlstate = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
        return f"{name}({type(exc.orig).__name__}{f', SQLSTATE {sqlstate}' if sqlstate else ''})"
    return name


def safe_traceback(exc: BaseException) -> str:
    """Format like ``traceback.format_exception``, with ``describe_error`` in place of each exception text."""
    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    link = ""
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        frames = "".join(traceback.format_tb(current.__traceback__))
        header = "Traceback (most recent call last):\n" if frames else ""
        parts.append(f"{header}{frames}{describe_error(current)}\n{link}")
        if current.__cause__ is not None:
            current, link = current.__cause__, _CAUSE
        elif not current.__suppress_context__:
            current, link = current.__context__, _CONTEXT
        else:
            current = None
    return "".join(reversed(parts)).rstrip("\n")


class RedactingFilter(logging.Filter):
    """Escape the string arguments of a record and replace the text of its traceback.

    ``logging.Formatter`` prints ``exc_text`` when it is set. ``exc_info`` stays: Sentry builds
    the event from it, after the filters of the logger.

    A filter of a logger does not run for the records of its child loggers.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(escape_control(arg) if isinstance(arg, str) else arg for arg in record.args)
        if record.exc_info and record.exc_info[1] is not None:
            record.exc_text = safe_traceback(record.exc_info[1])
        return True


def actor_user_id(message) -> int | None:
    """User ID of a Dramatiq message, from the ``user`` or the ``user_id`` argument."""
    user = message.kwargs.get("user")
    return user.get("id") if isinstance(user, dict) else message.kwargs.get("user_id")


def actor_message_label(message) -> str:
    """Name a Dramatiq message without its arguments: ``actor [message_id] user_id=N``."""
    label = f"{message.actor_name} [{message.message_id}]"
    user_id = actor_user_id(message)
    return label if user_id is None else f"{label} user_id={user_id}"
