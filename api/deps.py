"""Shared FastAPI dependencies for auth and role checks."""

import hashlib
import hmac
import json
import time
from urllib.parse import parse_qs

import sentry_sdk
from fastapi import Depends, Header, HTTPException

from api.auth import secrets_match, verify_jwt
from config import settings
from data.db import User
from tasks.dto import set_request_timezone


async def get_current_user(authorization: str | None = Header(default=None)) -> User | None:
    """Resolve current user from Telegram initData or JWT Bearer token.

    On a successful Telegram initData handshake for an unknown chat_id we
    auto-create a `viewer` row — same behaviour as `/start` and the Login
    Widget. This makes Mini App deep-links self-onboarding.

    Returns User object or None (anonymous).
    """
    if not authorization:
        return None

    chat_id: str | None = None
    tg_username: str | None = None
    tg_display_name: str | None = None
    tg_language_code: str | None = None
    from_init_data = False
    is_demo_token = False

    if authorization.startswith("Bearer "):
        jwt_token = authorization[7:]
        chat_id, purpose = verify_jwt(jwt_token)
        # Session auth accepts only plain session JWTs (no purpose) and demo
        # tokens. Other purposes share the signing secret but are NOT sessions
        # (e.g. "intervals_oauth" state JWTs transit through redirect URLs and
        # browser history) — reject them here so a leaked state token can
        # never be replayed as a login.
        if purpose not in (None, "demo"):
            return None
        is_demo_token = purpose == "demo"
        # Instant kill switch: flipping DEMO_ENABLED off invalidates
        # already-minted demo tokens at verification time — no waiting out
        # the 24h TTL when the door must close NOW.
        if is_demo_token and not settings.DEMO_ENABLED:
            return None
    else:
        bot_token = settings.TELEGRAM_BOT_TOKEN.get_secret_value()
        if bot_token:
            parsed = _verify_and_parse_init_data(authorization, bot_token)
            if parsed:
                user_json = parsed.get("user", [None])[0]
                if user_json:
                    try:
                        user_data = json.loads(user_json)
                        raw_id = user_data.get("id")
                        if raw_id is not None:
                            chat_id = str(raw_id)
                            tg_username = user_data.get("username")
                            first = user_data.get("first_name") or ""
                            last = user_data.get("last_name") or ""
                            tg_display_name = f"{first} {last}".strip() or None
                            tg_language_code = user_data.get("language_code")
                            from_init_data = True
                    except (json.JSONDecodeError, TypeError):
                        pass

    if not chat_id:
        return None

    if from_init_data:
        user = await User.get_or_create_from_telegram(
            chat_id=chat_id,
            username=tg_username,
            display_name=tg_display_name,
            language_code=tg_language_code,
        )
    else:
        # `include_inactive=True` so a stale-deactivated user opening the webapp
        # via JWT cookie is found here (instead of a silent 401) and woken up
        # below. initData path already uses include_inactive=True via
        # get_or_create_from_telegram.
        user = await User.get_by_chat_id(chat_id, include_inactive=True)

    if user:
        # Each request runs in its own context, so there is nothing to reset.
        set_request_timezone(user.timezone)
        if is_demo_token:
            # Demo tokens grant read-only access to owner's data.
            # Set a virtual role that frontend and deps can check.
            user.role = "demo"  # type: ignore[assignment]  # virtual, not persisted
        elif user.is_active:
            # Bump last_action_at on every authenticated webapp request so the
            # daily stale-deactivation cron sees real interaction. Demo users
            # skip — touching the owner's row from someone else's demo session
            # would falsely keep the owner "alive". Inactive users also skip —
            # the webapp is NOT a re-engagement signal (a user who blocked the
            # bot may still have a valid JWT cookie open); reactivation is the
            # bot-side responsibility (see bot/decorator.py:_wake_user). They
            # bounce off `require_athlete`/`require_owner` with 403, and
            # /api/auth/me returns the row read-only so the frontend can show
            # the "account paused" message instead of acting on stale state.
            await User.touch_last_action(user.id)
        sentry_sdk.set_user(
            {
                "id": str(user.id),
                "username": f"athlete_{user.athlete_id}" if user.athlete_id else f"user_{user.id}",
                "role": user.role,
            }
        )
    return user


def _verify_and_parse_init_data(init_data: str, bot_token: str) -> dict | None:
    """Verify Telegram initData HMAC + auth_date freshness, return parsed fields or None."""
    parsed = parse_qs(init_data)
    received_hash = parsed.pop("hash", [None])[0]
    if not received_hash:
        return None

    data_check_string = "\n".join(f"{k}={v[0]}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    computed_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not secrets_match(received_hash, computed_hash):
        return None

    # Reject stale initData (>15 min) to prevent replay attacks
    auth_date_str = parsed.get("auth_date", [None])[0]
    if auth_date_str:
        try:
            if time.time() - int(auth_date_str) > 900:
                return None
        except (ValueError, TypeError):
            return None

    return parsed


def is_demo(user: User | None) -> bool:
    """True when the session is a read-only public demo.

    The demo JWT (`purpose="demo"`) resolves to the OWNER's User row with a
    virtual `role="demo"` set in `get_current_user`. Every endpoint-level
    demo branch (write rejection, PII scrub, AI-text stub) must go through
    this predicate — see docs/DEMO_PUBLIC_ACCESS_SPEC.md Phase 1.
    """
    return user is not None and user.role == "demo"


async def require_viewer(user: User | None = Depends(get_current_user)) -> User:
    """Require authenticated user. Returns User object.

    Active athletes see their own data.
    Viewers without athlete_id see owner data (read-only).
    """
    if not user:
        raise HTTPException(status_code=401, detail="Telegram authorization required")
    return user


def get_data_user_id(user: User) -> int:
    """Resolve which user_id to query data for.

    Always returns user.id. Demo tokens are minted with the owner's
    chat_id, so the resolved User object is already the owner — no
    special-casing needed here. Users without athlete_id see empty
    data (frontend gates them to OnboardingPrompt).
    """
    return user.id


async def require_athlete(user: User | None = Depends(get_current_user)) -> User:
    """Require active athlete with Intervals.icu credentials configured."""
    if not user:
        raise HTTPException(status_code=401, detail="Telegram authorization required")
    if is_demo(user):
        raise HTTPException(status_code=403, detail="Read-only demo mode")
    if not user.is_active:
        raise HTTPException(status_code=403, detail="Account is deactivated")
    if not user.athlete_id:
        raise HTTPException(status_code=403, detail="Athlete profile not configured")
    return user


async def require_owner(user: User | None = Depends(get_current_user)) -> User:
    """Require owner role."""
    if not user:
        raise HTTPException(status_code=401, detail="Telegram authorization required")
    if user.role != "owner":
        raise HTTPException(status_code=403, detail="Owner access required")
    return user
