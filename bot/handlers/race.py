"""Race creation: the /race hint and the send / cancel buttons of a race preview."""

import logging

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from bot.decorator import athlete_required
from bot.handlers.buttons import _apply_push_flag, _reject_stale_preview, _sync_keyboard
from bot.handlers.common import keep_typing
from bot.i18n import _
from bot.tools import MCPClient
from data.db import User

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# /race — free-form chat → suggest_race preview → confirm button
# ---------------------------------------------------------------------------
#
# Unlike /workout, race creation has no ConversationHandler — Claude collects
# the fields through normal chat, then renders a confirm button tied to the
# single `pending_race` draft in context.user_data. race_push / race_cancel
# are registered as standalone CallbackQueryHandlers.


@athlete_required
async def race_push(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> None:
    """Replay the cached dry-run suggest_race with dry_run=False via direct MCP call.

    Mirrors workout_push (bot/handlers/workout.py) — no second Claude inference, so the event
    that reaches Intervals.icu is bit-for-bit what the user saw in the preview.
    """
    query = update.callback_query
    await query.answer()
    if await _reject_stale_preview(query, context, "pending_race"):
        return

    # Consume-on-read: pop immediately so a duplicate tap cannot replay the draft.
    pending = context.user_data.pop("pending_race", None)
    try:
        await _sync_keyboard(context.bot, context.user_data, query.message.chat_id, query.message.message_id)
    except TelegramError:
        # The draft is already popped, so a failed edit must not stop the push.
        # Without a draft this is a duplicate tap ("message is not modified").
        if not pending:
            raise

    if not pending:
        await query.message.reply_text("Не нашёл черновик гонки — опиши её снова в чате.")
        return

    tool_name = pending["name"]
    try:
        _apply_push_flag(pending)
    except KeyError:
        logger.error("race_push: unknown tool %s cached in pending_race", tool_name)
        await query.message.reply_text(
            "Не могу отправить: внутренняя ошибка (неизвестный тип). Попробуй снова описать гонку."
        )
        return

    try:
        async with keep_typing(query.message.chat):
            mcp = MCPClient(token=user.mcp_token)
            result = await mcp.call_tool(tool_name, pending["input"])
        if isinstance(result, dict) and result.get("error"):
            logger.warning("MCP tool %s returned error: %s", tool_name, result["error"])
            response = f"Ошибка при отправке: {result['error']}"
        elif isinstance(result, dict) and result.get("text"):
            response = result["text"]
        else:
            response = "Гонка отправлена в Intervals.icu."
    except Exception:
        logger.exception("Race push failed (tool=%s)", tool_name)
        response = "Ошибка при отправке в Intervals.icu. Попробуй ещё раз."

    # Plain text — response may contain URLs / names with Markdown metachars.
    await query.message.reply_text(response)


@athlete_required
async def race_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> None:
    """Discard the pending race draft."""
    query = update.callback_query
    await query.answer()
    if await _reject_stale_preview(query, context, "pending_race"):
        return

    context.user_data.pop("pending_race", None)
    await _sync_keyboard(context.bot, context.user_data, query.message.chat_id, query.message.message_id)
    await query.message.reply_text(_("Отменено."))


@athlete_required
async def race_command(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> None:
    """`/race` — lightweight entry point into race creation/edit via chat.

    Sends a priming message so the athlete knows exactly what to provide, then
    leaves the heavy lifting to the existing free-form chat flow (which already
    catches `suggest_race(dry_run=True)` and renders the confirm button).
    No ConversationHandler state — free-form chat is the state.
    """
    await update.message.reply_text(
        _(
            "🏁 Опиши гонку одним сообщением: название, приоритет (A/B/C), дату, "
            "опционально вид (Run / Ride / Swim / Triathlon), дистанцию и target CTL.\n\n"
            "Пример: «Ironman 70.3 Belgrade 15 сентября, RACE A, триатлон, "
            "CTL target 75».\n\n"
            "Чтобы удалить гонку — напиши «удали RACE_A» (или B / C)."
        )
    )
