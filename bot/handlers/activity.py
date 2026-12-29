"""Buttons of the post-activity notification: the RPE scale."""

import logging

from sqlalchemy import update as sa_update
from telegram import InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from bot.decorator import athlete_required
from bot.i18n import _
from data.db import Activity, User, get_session
from tasks.formatter import rpe_label_with_emoji

logger = logging.getLogger(__name__)


@athlete_required
async def handle_rpe_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> None:
    """Handle Borg CR-10 RPE rating from post-activity notification.

    Single-shot: the first successful tap writes the value, removes the
    inline keyboard, and appends ``RPE: N 🔥`` to the message text. Any
    subsequent callback for the same activity gets a silent ``Уже оценено``
    answer with no DB change. See docs/RPE_SPEC.md.
    """
    query = update.callback_query
    parts = query.data.split(":")
    if len(parts) != 3:
        await query.answer()
        return
    _prefix, activity_id, raw_value = parts
    try:
        value = int(raw_value)
    except ValueError:
        await query.answer()
        return
    if not 1 <= value <= 10:
        await query.answer()
        return

    # Atomic compare-and-swap: the single UPDATE combines three checks into
    # one statement — activity exists, belongs to this user, and is still
    # unrated. Two tenants / two concurrent taps / race-between-read-and-
    # write all collapse into a single winner (the row that matches all three
    # predicates). If rowcount is 0, we can't tell which check failed, but
    # from the user's perspective the answer is always "already rated" —
    # non-ownership is impossible in practice because notifications only go
    # to the activity owner.
    async with get_session() as session:
        result = await session.execute(
            sa_update(Activity)
            .where(
                Activity.id == activity_id,
                Activity.user_id == user.id,
                Activity.rpe.is_(None),
            )
            .values(rpe=value)
        )
        await session.commit()

    # Strip the RPE-scale rows from the current markup, keeping any other
    # buttons (📸 Card, etc.) intact — issue #230: tapping RPE removed the Card
    # button too because we used to pass ``reply_markup=None``.
    remaining_markup = _strip_rows_with_prefix(query.message.reply_markup if query.message else None, "rpe:")

    if result.rowcount == 0:
        await query.answer(_("Уже оценено"))
        # Best-effort: clear the stale RPE scale so repeat taps become no-ops.
        # Keep the rest of the keyboard (e.g. 📸 Card) so it remains usable.
        try:
            await query.edit_message_reply_markup(reply_markup=remaining_markup)
        except TelegramError:
            pass
        return

    await query.answer()
    # Prefer a single round-trip: update the text AND swap the keyboard in
    # one call. Fall back to `edit_message_reply_markup` only when there's
    # no text to update (shouldn't happen — the notification always has a
    # body — but defensive).
    new_text = None
    if query.message and query.message.text:
        new_text = f"{query.message.text}\nRPE: {rpe_label_with_emoji(value)}"
    try:
        if new_text is not None:
            await query.edit_message_text(new_text, reply_markup=remaining_markup)
        else:
            await query.edit_message_reply_markup(reply_markup=remaining_markup)
    except TelegramError:
        logger.warning("handle_rpe_callback: failed to update message", exc_info=True)


def _strip_rows_with_prefix(markup: InlineKeyboardMarkup | None, callback_prefix: str) -> InlineKeyboardMarkup | None:
    """Return a new markup with rows containing a matching callback removed.

    A row is dropped if **any** button in it has ``callback_data`` starting
    with ``callback_prefix``. Used by the post-activity notification to take
    a one-shot button out of circulation (RPE 1-10 scale, 📸 Card) without
    wiping the rest of the keyboard — issue #230 originally conflated the two.
    Returns ``None`` when nothing is left so Telegram drops the keyboard.
    """
    if markup is None or not markup.inline_keyboard:
        return None
    kept = [
        row
        for row in markup.inline_keyboard
        if not any((btn.callback_data or "").startswith(callback_prefix) for btn in row)
    ]
    return InlineKeyboardMarkup(kept) if kept else None
