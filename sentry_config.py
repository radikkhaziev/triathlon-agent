"""Sentry SDK initialization — single entry point for all components."""

import re

import sentry_sdk
from dramatiq.broker import MessageProxy
from sentry_sdk.integrations.dramatiq import DramatiqIntegration
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration

from config import settings

SENSITIVE_KEYS = {
    "api_key",
    "token",
    "secret",
    "password",
    "mcp_token",
    "encryption_key",
    "fernet",
    "jwt",
    "authorization",
    "cookie",
    # Long-term user memory body (USER_CONTEXT_SPEC §11.5): PII for
    # ``topic='health'`` / ``'family'``. Covers ``extra``, ``contexts`` and
    # breadcrumbs; request bodies and stackframe local vars are never sent.
    "fact",
}

# Keys that hold MCP tool arguments. Same event sections as SENSITIVE_KEYS.
# Matched exactly: as substrings these names would redact unrelated keys.
SENSITIVE_EXACT_KEYS = {
    "arguments",
    "kwargs",
    "note",
}

# Defence-in-depth for issue #147: scrub credential-shaped substrings inside
# free-form text fields (exception values, log messages, breadcrumb messages).
# These fire even if the structured-dict scrubber misses — e.g. when dramatiq
# serializes actor args via repr() into an exception string.
_REDACT = "[REDACTED]"
# Group 1 = key name + separator (preserved), group 2 = value (redacted).
# Matches quoted values with spaces via `'[^']*'` / `"[^"]*"`, and bare values
# via `[^'"\s,}\)\]]+`. Key alternation covers the credential shapes used in
# this repo — extend when adding new ones.
_SENSITIVE_KV = re.compile(
    r"""(['"]?(?:api[_-]?key|mcp[_-]?token|access[_-]?token|refresh[_-]?token|"""
    r"""bearer[_-]?token|auth[_-]?token|secret|password|passwd|"""
    r"""encryption[_-]?key|fernet[_-]?key|jwt)['"]?\s*[:=]\s*)"""
    r"""(?:'[^']*'|"[^"]*"|[^'"\s,}\)\]]+)""",
    re.IGNORECASE,
)
_SENSITIVE_BEARER = re.compile(
    r"(Authorization\s*:\s*Bearer\s+)[\w\-\.=+/]+",
    re.IGNORECASE,
)
# Telegram Bot API URLs embed the bot token as `/bot<id>:<35-char-auth>/`.
# Sentry's auto-issue integration pastes those URLs into issue titles + bodies
# verbatim (issue #266/#267/#268), so a single httpx error leaks the token to
# anyone with read access to the GitHub repo. Preserve the numeric bot id
# (public, useful for routing) and redact only the auth half.
_SENSITIVE_TG_BOT_TOKEN = re.compile(r"(bot\d+:)[A-Za-z0-9_-]{30,}")
# Pydantic's SecretStr already masks via repr(), but catch the rare case of a
# custom repr or manual unwrap leaking a SecretStr('realvalue') literal.
_SENSITIVE_SECRETSTR = re.compile(r"SecretStr\(\s*['\"][^'\"]+['\"]\s*\)")
# Pydantic puts the rejected input into the error text, e.g. a whole fact when
# Claude calls ``save_fact`` without ``topic``.
_PYDANTIC_INPUT = re.compile(r"input_value=.*?(?=, input_type=)", re.DOTALL)
# Database errors carry row values that ``hide_parameters`` does not cover (#539).
# The first two patterns cut to the end of the text, with the ``[SQL: ...]`` line of
# SQLAlchemy: a row value can hold the same marker, so it cannot be the end of the cut.
# DETAIL holds the failing row or key; HINT and CONTEXT follow it and are cut too.
_PG_DETAIL = re.compile(r"DETAIL:.*", re.DOTALL)
# asyncpg rejects a value before it sends the query and quotes the value.
_ASYNCPG_ARGUMENT = re.compile(r"(invalid input for query argument \$\d+[^:\n]*: ).*", re.DOTALL)
# psycopg2 puts the values into the query itself, and libpq quotes one line of that query.
_PG_QUERY_LINE = re.compile(r"(LINE \d+: ).*")

# Cheap pre-check: if none of these markers appear anywhere in the serialized
# event, there is no credential-shaped substring to redact and we can skip the
# recursive walk entirely. Every pattern in `_scrub_text` needs a marker here,
# otherwise the walk does not start for it. Case-insensitive via lowercasing the
# haystack before the `in` checks, so markers are lower case.
_CREDENTIAL_MARKERS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "api-key",
    "mcp_token",
    "mcptoken",
    "mcp-token",
    "access_token",
    "accesstoken",
    "access-token",
    "refresh_token",
    "refreshtoken",
    "refresh-token",
    "bearer",
    "secret",
    "password",
    "passwd",
    "encryption_key",
    "encryptionkey",
    "encryption-key",
    "fernet",
    "jwt",
    "secretstr(",
    "api.telegram.org",
    "input_value=",
    "detail:",
    "invalid input for query argument",
    r"\nline ",  # the haystack is a ``repr``, so a line break is two characters there
)


def _scrub_text(text):
    """Redact credential-shaped substrings. Passes through non-strings untouched."""
    if not isinstance(text, str) or not text:
        return text
    # Database patterns go first: a quoted value in ``_SENSITIVE_KV`` can span a line
    # break and remove the ``DETAIL:`` or ``LINE 1:`` prefix they look for.
    text = _PG_DETAIL.sub(f"DETAIL: {_REDACT}", text)
    text = _ASYNCPG_ARGUMENT.sub(rf"\1{_REDACT}", text)
    text = _PG_QUERY_LINE.sub(rf"\1{_REDACT}", text)
    text = _SENSITIVE_KV.sub(rf"\1{_REDACT}", text)
    text = _SENSITIVE_BEARER.sub(rf"\1{_REDACT}", text)
    text = _SENSITIVE_TG_BOT_TOKEN.sub(rf"\1{_REDACT}", text)
    text = _SENSITIVE_SECRETSTR.sub(f"SecretStr({_REDACT})", text)
    text = _PYDANTIC_INPUT.sub(f"input_value={_REDACT}", text)
    return text


def _before_send(event, hint):
    """Scrub sensitive data from Sentry events.

    Two complementary passes:
      1. Key-based dict scrubber (`_scrub_dict`) — redacts by key name.
      2. Regex string scrubber (`_walk_strings` + `_scrub_text`) — redacts by
         value shape (e.g. `api_key='real'`). Catches secrets embedded inside
         exception messages, log strings, and free-form text fields where
         the key-based pass can't see.

    Performance: the regex walk is skipped entirely when a cheap substring
    probe over a serialized event finds no credential markers — the common
    case for application errors that carry no secrets.
    """
    _drop_request_content(event)
    _drop_actor_arguments(event, hint)
    if _event_has_credential_markers(event):
        _walk_strings(event)
    _drop_mcp_arguments(event)

    for section in ("extra", "contexts"):
        data = event.get(section, {})
        if isinstance(data, dict):
            _scrub_dict(data)

    for crumb in event.get("breadcrumbs", {}).get("values", []):
        _scrub_dict(crumb.get("data", {}))

    return event


# sentry-sdk's MCPIntegration (auto-enabled) copies every tool argument into
# span data, even with ``send_default_pii=False``.
_MCP_ARGUMENT_PREFIX = "mcp.request.argument."


def _drop_mcp_arguments(event) -> None:
    trace = event.get("contexts", {}).get("trace", {})
    for node in (trace, *event.get("spans", [])):
        data = node.get("data")
        if isinstance(data, dict):
            for key in [k for k in data if k.startswith(_MCP_ARGUMENT_PREFIX)]:
                del data[key]


def _drop_request_content(event) -> None:
    """Remove the body (chat messages, wellness webhooks) and the query string (OAuth
    ``code``). The FastAPI integration sends both even with ``send_default_pii=False``.
    """
    request = event.get("request", {})
    request.pop("data", None)
    request.pop("query_string", None)
    _scrub_dict(request.get("headers", {}))


def _drop_actor_arguments(event, hint) -> None:
    """Remove Dramatiq actor arguments: user DTOs, wellness data, report text (#538).

    A failed actor reaches Sentry through the worker's own ERROR log, which formats
    the whole message with its arguments. Only the actor name, the message id and the
    ``user_id`` tag stay.
    """
    event.get("contexts", {}).get("dramatiq", {}).pop("data", None)

    record = hint.get("log_record")
    if record is None or not isinstance(record.args, tuple):
        return
    message = next((arg for arg in record.args if isinstance(arg, MessageProxy)), None)
    if message is None:
        return
    params = [f"{a.actor_name} [{a.message_id}]" if isinstance(a, MessageProxy) else a for a in record.args]
    event["logentry"] = {
        "message": record.msg,
        "formatted": record.msg % tuple(params),
        "params": [str(param) for param in params],
    }
    user = message.kwargs.get("user")
    user_id = user.get("id") if isinstance(user, dict) else message.kwargs.get("user_id")
    if user_id is not None:
        event.setdefault("tags", {})["user_id"] = user_id


def _before_send_transaction(event, hint):
    """Scrub traces. Sentry does not pass transactions through ``before_send``.

    A trace needs timings, not content: request bodies, query strings, actor
    arguments and MCP tool arguments are dropped. Credentials are redacted in headers, span
    descriptions and URLs, e.g. the bot token in ``api.telegram.org`` calls.
    """
    _drop_request_content(event)
    event.get("contexts", {}).get("dramatiq", {}).pop("data", None)
    _drop_mcp_arguments(event)

    if _event_has_credential_markers(event):
        _walk_strings(event)
    return event


def _event_has_credential_markers(event) -> bool:
    """Cheap gate before running the recursive regex walk.

    `repr(event)` over a Sentry event dict is a single C-level string build;
    scanning the result for a handful of literal substrings is O(n) with a
    tiny constant. If none match, there is nothing the regex could redact and
    we skip the walk entirely — the hot path for errors that carry no secrets.
    """
    try:
        blob = repr(event).lower()
    except Exception:
        return True  # if repr fails for some reason, err on the safe side
    return any(marker in blob for marker in _CREDENTIAL_MARKERS)


def _walk_strings(node) -> None:
    """Recursively rewrite every string leaf in the event tree through `_scrub_text`.

    Covers exception.values[*].value, event.message, logentry.message,
    breadcrumb messages, extra dict values — every leak path at once, instead
    of hand-listing known keys that decay as Sentry evolves.
    """
    if isinstance(node, dict):
        for k, v in node.items():
            if isinstance(v, str):
                node[k] = _scrub_text(v)
            elif isinstance(v, (dict, list)):
                _walk_strings(v)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            if isinstance(v, str):
                node[i] = _scrub_text(v)
            elif isinstance(v, (dict, list)):
                _walk_strings(v)


def _scrub_dict(d: dict):
    """Redact values whose keys match sensitive patterns."""
    for key in list(d.keys()):
        if key in SENSITIVE_EXACT_KEYS or any(s in key.lower() for s in SENSITIVE_KEYS):
            d[key] = "[REDACTED]"
        elif isinstance(d[key], dict):
            _scrub_dict(d[key])
        elif isinstance(d[key], list):
            for item in d[key]:
                if isinstance(item, dict):
                    _scrub_dict(item)


def _traces_sampler(sampling_context):
    """Custom sampler: skip health checks, sample everything else."""
    tx_name = sampling_context.get("transaction_context", {}).get("name", "")
    if tx_name in ("GET /health", "GET /health/"):
        return 0.0
    return settings.SENTRY_TRACES_SAMPLE_RATE


def init_sentry():
    """Initialize Sentry SDK. No-op if SENTRY_DSN is empty."""
    if not settings.SENTRY_DSN:
        return

    sentry_sdk.init(
        dsn=settings.SENTRY_DSN,
        environment=settings.SENTRY_ENVIRONMENT,
        release=settings.SENTRY_RELEASE or None,
        traces_sampler=_traces_sampler,
        before_send=_before_send,
        before_send_transaction=_before_send_transaction,
        integrations=[
            StarletteIntegration(),
            FastApiIntegration(transaction_style="endpoint"),
            DramatiqIntegration(),
            LoggingIntegration(
                level=None,
                event_level="ERROR",
            ),
        ],
        send_default_pii=False,
        # Frames hold the chat prompt, facts and messages under names we cannot list
        # (``options`` in anthropic, ``update`` in PTB), so no local vars at all (#520).
        include_local_variables=False,
        traces_sample_rate=0.01,
        auto_session_tracking=False,
    )
