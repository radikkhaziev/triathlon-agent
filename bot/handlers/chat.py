"""Free-form AI chat: text and photo messages, and the daily message cap."""

import logging
import os
import uuid
from datetime import datetime, timedelta, timezone

import sentry_sdk
from telegram import InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from bot.decorator import athlete_required
from bot.donate_nudge import get_nudge_text, should_show_nudge
from bot.handlers.buttons import (
    _RACE_TOOLS,
    _UNDOABLE_TOOL_NAMES,
    _clear_prior_buttons,
    _extract_pending_preview,
    _extract_turn_undoables,
    _preview_rows,
    _stash_draft,
    _stash_undo,
    _undo_row,
)
from bot.handlers.common import agent, keep_typing
from bot.i18n import _
from bot.markdown import md_to_html
from config import settings
from data.db import ApiUsageDaily, User

logger = logging.getLogger(__name__)


def _is_donor(user: User) -> bool:
    """True if ``user.last_donation_at`` falls within the donor cap window.

    ``CHAT_DONOR_WINDOW_DAYS`` mirrors ``DONATE_NUDGE_SUPPRESS_DAYS`` so a
    single donation grants exactly one week of both perks (no nudge + higher
    cap), keeping the donor contract trivially explainable.

    Uses the same ``last_donation_at > cutoff`` shape as
    ``bot/donate_nudge.should_show_nudge`` — a continuous-time comparison,
    not a ``timedelta.days`` floor. The floor variant looks equivalent for
    the boundary case but breaks under clock skew (a future-dated
    ``last_donation_at`` from NTP slip / data import would yield a negative
    ``timedelta.days`` which still satisfies ``< 7`` and falsely promotes
    the user to donor tier).
    """
    if user.last_donation_at is None:
        return False
    cutoff = datetime.now(timezone.utc) - timedelta(days=settings.CHAT_DONOR_WINDOW_DAYS)
    return user.last_donation_at > cutoff


async def _enforce_chat_daily_cap(update: Update, user: User) -> bool:
    """Return True if the request should proceed, False if cap is exhausted.

    Reads ``ApiUsageDaily.request_count`` for today (incremented on every
    Claude call from ``bot/agent.py``). Two tiers:
      - non-donor: ``CHAT_DAILY_LIMIT`` (default 40)
      - donor (donated within ``CHAT_DONOR_WINDOW_DAYS``): ``CHAT_DAILY_LIMIT_DONOR``
        (default 100)
    A 0-value tier is treated as unlimited (gate disabled for that user).
    Cap applies to ALL roles including owner — anti-abuse, not a permission
    tier. A False return has already replied to the user; caller just returns.
    """
    is_donor = _is_donor(user)
    limit = settings.CHAT_DAILY_LIMIT_DONOR if is_donor else settings.CHAT_DAILY_LIMIT
    if limit <= 0:
        return True
    used = await ApiUsageDaily.get_today_request_count(user.id)
    if used < limit:
        return True
    donor_limit = settings.CHAT_DAILY_LIMIT_DONOR
    if is_donor:
        msg = _("Дневной лимит сообщений исчерпан ({used}/{limit}). Попробуй завтра.").format(
            used=used,
            limit=limit,
        )
    elif donor_limit <= 0:
        # Donor tier is unlimited — pitch that benefit explicitly instead of
        # rendering "лимит 0/день" which reads as the opposite.
        msg = _(
            "Дневной лимит сообщений исчерпан ({used}/{limit}). "
            "У донатеров лимит снят — /donate чтобы получить безлимит."
        ).format(used=used, limit=limit)
    else:
        msg = _(
            "Дневной лимит сообщений исчерпан ({used}/{limit}). "
            "У донатеров лимит {donor_limit}/день — /donate чтобы поднять."
        ).format(used=used, limit=limit, donor_limit=donor_limit)
    await update.message.reply_text(msg)
    return False


@athlete_required
async def handle_chat_message(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> None:
    """Handle free-form text messages — AI chat via tool-use."""
    # PTB's `filters.TEXT` matches `effective_message`, so edited messages also
    # route here with `update.message is None` (text lives on `edited_message`).
    # Re-running the AI chat on an edit would double-bill the user and confuse
    # the conversation, so we ignore edits outright.
    if update.message is None:
        return
    user_text = update.message.text
    if not user_text or not user_text.strip():
        return
    if not await _enforce_chat_daily_cap(update, user):
        return

    # Include reply context if replying to a message
    reply = update.message.reply_to_message
    if reply and reply.text:
        user_text = f"[В ответ на: {reply.text}]\n\n{user_text}"

    try:
        # Free-form chat watches race-creation previews + memory mutations.
        # Workout previews come through the /workout ConversationHandler, not
        # here. Filtering narrowly keeps tool_calls deep-copy cost minimal.
        async with keep_typing(update.message.chat):
            result = await agent.chat(
                user_text,
                mcp_token=user.mcp_token,
                user_id=user.id,
                language=user.language,
                tool_calls_filter=_RACE_TOOLS | _UNDOABLE_TOOL_NAMES,
            )

        pending_race = _extract_pending_preview(result.tool_calls, _RACE_TOOLS)

        undoables = _extract_turn_undoables(result.tool_calls)

        # Next-message TTL: clear the previous buttons before sending the
        # new response so stale buttons don't linger across turns.
        await _clear_prior_buttons(context, update.effective_chat.id, "pending_race")

        rows = _preview_rows("pending_race") if pending_race is not None else []
        undo_row = _undo_row(undoables)
        if undo_row is not None:
            rows.append(undo_row)
        reply_markup = InlineKeyboardMarkup(rows) if rows else None

        try:
            sent = await update.message.reply_text(
                md_to_html(result.text), parse_mode="HTML", reply_markup=reply_markup
            )
        except Exception:
            logger.warning("HTML render failed, falling back to plain text", exc_info=True)
            sent = await update.message.reply_text(result.text, reply_markup=reply_markup)

        _stash_draft(context.user_data, "pending_race", pending_race, sent)
        _stash_undo(context, sent, update.effective_user.id, undoables)

        if should_show_nudge(user, result.nudge_boundary, result.request_count):
            # Nudge send is best-effort — never let it surface an outer error
            # after the main response was already delivered.
            nudge_text = get_nudge_text()
            try:
                await update.message.reply_text(md_to_html(nudge_text), parse_mode="HTML")
            except Exception:
                try:
                    await update.message.reply_text(nudge_text)
                except Exception:
                    logger.warning("Failed to send donate nudge", exc_info=True)
    except Exception as e:
        sentry_sdk.capture_exception(e)
        logger.error("Chat error: %s", e, exc_info=True)
        await update.message.reply_text(_("Ошибка при обработке. Попробуй ещё раз."))


@athlete_required
async def handle_photo_message(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> None:
    """Handle photo messages — download, save locally, pass to AI chat with vision."""
    # Same edit-update guard as `handle_chat_message`: `filters.PHOTO` matches
    # edited photos too, and `update.message` is None on those.
    if update.message is None:
        return
    if not await _enforce_chat_daily_cap(update, user):
        return

    photo = update.message.photo[-1]  # highest resolution
    caption = update.message.caption or ""

    try:
        # Download photo from Telegram
        file = await photo.get_file()
        if file.file_size and file.file_size > 5 * 1024 * 1024:  # 5 MB limit
            await update.message.reply_text(_("Фото слишком большое (макс 5 МБ)."))
            return
        photo_bytes = await file.download_as_bytearray()

        # Save to static/uploads/
        project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        uploads_dir = os.path.join(project_root, "static", "uploads")
        os.makedirs(uploads_dir, exist_ok=True)
        filename = f"{uuid.uuid4().hex}.jpg"
        filepath = os.path.join(uploads_dir, filename)
        with open(filepath, "wb") as f:
            f.write(photo_bytes)

        image_url = f"{settings.API_BASE_URL}/static/uploads/{filename}"

        async with keep_typing(update.message.chat):
            result = await agent.chat(
                user_message=caption,
                mcp_token=user.mcp_token,
                user_id=user.id,
                language=user.language,
                image_data=bytes(photo_bytes),
                image_url=image_url,
                tool_calls_filter=_RACE_TOOLS | _UNDOABLE_TOOL_NAMES,
                source="photo",
            )

        pending_race = _extract_pending_preview(result.tool_calls, _RACE_TOOLS)

        undoables = _extract_turn_undoables(result.tool_calls)
        await _clear_prior_buttons(context, update.effective_chat.id, "pending_race")

        rows = _preview_rows("pending_race") if pending_race is not None else []
        undo_row = _undo_row(undoables)
        if undo_row is not None:
            rows.append(undo_row)
        reply_markup = InlineKeyboardMarkup(rows) if rows else None

        try:
            sent = await update.message.reply_text(
                md_to_html(result.text), parse_mode="HTML", reply_markup=reply_markup
            )
        except Exception:
            logger.warning("HTML render failed, falling back to plain text", exc_info=True)
            sent = await update.message.reply_text(result.text, reply_markup=reply_markup)

        _stash_draft(context.user_data, "pending_race", pending_race, sent)
        _stash_undo(context, sent, update.effective_user.id, undoables)

        if should_show_nudge(user, result.nudge_boundary, result.request_count):
            nudge_text = get_nudge_text()
            try:
                await update.message.reply_text(md_to_html(nudge_text), parse_mode="HTML")
            except Exception:
                try:
                    await update.message.reply_text(nudge_text)
                except Exception:
                    logger.warning("Failed to send donate nudge", exc_info=True)
    except Exception as e:
        sentry_sdk.capture_exception(e)
        logger.error("Photo chat error: %s", e, exc_info=True)
        await update.message.reply_text(_("Ошибка при обработке фото. Попробуй ещё раз."))
