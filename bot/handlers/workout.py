"""Workout flows: the /workout dialog, and the adapt / ramp-test / zone-update buttons."""

import asyncio
import logging
from datetime import timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes, ConversationHandler

from bot.decorator import athlete_required
from bot.handlers.buttons import (
    _PREVIEWABLE_TOOLS,
    _UNDOABLE_TOOL_NAMES,
    _WORKOUT_TOOLS,
    _apply_push_flag,
    _clear_prior_buttons,
    _extract_pending_preview,
    _extract_turn_undoables,
    _preview_rows,
    _reject_stale_preview,
    _stash_draft,
    _stash_undo,
    _sync_keyboard,
    _undo_row,
)
from bot.handlers.common import agent, keep_typing
from bot.i18n import _
from bot.markdown import md_to_html
from bot.tools import MCPClient
from data.db import User, UserDTO
from tasks.actors import actor_update_zones
from tasks.dto import local_now
from tasks.utils import RampTrainingSuggestion

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# /workout — ConversationHandler
# ---------------------------------------------------------------------------

WORKOUT_CHOOSE_SPORT, WORKOUT_DIALOG = range(2)


@athlete_required
async def workout_start(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> int:
    """Entry point: /workout → show sport selection."""
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("💪 Фитнес", callback_data="workout:WeightTraining"),
                InlineKeyboardButton("🏃 Run", callback_data="workout:Run"),
            ],
            [
                InlineKeyboardButton("🏊 Swim", callback_data="workout:Swim"),
                InlineKeyboardButton("🚴 Ride", callback_data="workout:Ride"),
            ],
        ]
    )
    await update.message.reply_text(_("Выбери вид тренировки:"), reply_markup=keyboard)
    return WORKOUT_CHOOSE_SPORT


@athlete_required
async def workout_sport_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> int:
    """Sport selected → ask Claude to generate first workout variant."""
    query = update.callback_query
    await query.answer()

    sport = query.data.split(":", 1)[1]
    await query.edit_message_reply_markup(reply_markup=None)

    context.user_data["workout_sport"] = sport
    context.user_data["workout_messages"] = []

    now_local = local_now()
    target_date = now_local.date() + timedelta(days=1) if now_local.hour >= 19 else now_local.date()
    target_date_iso = target_date.isoformat()
    day_label = "завтра" if target_date != now_local.date() else "сегодня"
    context.user_data["workout_target_date"] = target_date_iso

    prompt = (
        f"Сгенерируй тренировку на {day_label} ({target_date_iso}). Вид спорта: {sport}. "
        f"Перед генерацией вызови get_activities для target_date={target_date_iso}, "
        f"чтобы учесть активности, уже выполненные в этот день, в rationale и оценке нагрузки. "
        f"Затем используй suggest_workout с target_date={target_date_iso} и dry_run=True "
        f"(только превью, не отправляй)."
    )
    if sport == "WeightTraining":
        prompt = (
            f"Сгенерируй фитнес-тренировку на {day_label} ({target_date_iso}). "
            f"Сначала вызови get_activities для target_date={target_date_iso}, чтобы учесть "
            "активности, уже выполненные в этот день. Затем get_animation_guidelines и "
            f"list_exercise_cards, и собери тренировку через compose_workout с "
            f"target_date={target_date_iso} и push_to_intervals=False "
            "(preview-режим, пользователь подтвердит через кнопку)."
        )

    response_text = ""
    tool_calls: list[dict] = []
    try:
        async with keep_typing(query.message.chat):
            result = await agent.chat(
                prompt,
                mcp_token=user.mcp_token,
                user_id=user.id,
                tool_calls_filter=set(_PREVIEWABLE_TOOLS.keys()) | _UNDOABLE_TOOL_NAMES,
                source="workout",
            )
        response_text = result.text
        tool_calls = result.tool_calls
        context.user_data["workout_messages"].append({"role": "assistant", "content": response_text})
    except Exception:
        logger.exception("Workout generation failed")
        response_text = "Ошибка при генерации. Попробуй ещё раз или /cancel."

    pending_workout = _extract_pending_preview(tool_calls, _WORKOUT_TOOLS)

    undoables = _extract_turn_undoables(tool_calls)
    # Unconditional: next-message TTL for undo must fire whether or not
    # THIS turn produced a new undoable. Otherwise a previous turn's undo
    # button hangs around forever if the user keeps advancing the dialog.
    # The previous draft goes too, even if this turn produced none.
    await _clear_prior_buttons(context, query.message.chat_id, "pending_workout")

    keyboard_rows = _preview_rows("pending_workout")
    undo_row = _undo_row(undoables)
    if undo_row is not None:
        keyboard_rows.append(undo_row)
    keyboard = InlineKeyboardMarkup(keyboard_rows)

    try:
        sent = await query.message.reply_text(md_to_html(response_text), reply_markup=keyboard, parse_mode="HTML")
    except Exception:
        logger.warning("HTML render failed, falling back to plain text", exc_info=True)
        sent = await query.message.reply_text(response_text, reply_markup=keyboard)

    _stash_draft(context.user_data, "pending_workout", pending_workout, sent)
    _stash_undo(context, sent, update.effective_user.id, undoables)

    return WORKOUT_DIALOG


@athlete_required
async def workout_dialog_text(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> int:
    """User sends text to refine the workout."""
    user_text = update.message.text
    context.user_data.setdefault("workout_messages", [])

    sport = context.user_data.get("workout_sport", "Run")
    prompt = f"[Контекст: создаём тренировку {sport}]\n\n{user_text}"

    response_text = ""
    tool_calls: list[dict] = []
    try:
        async with keep_typing(update.message.chat):
            result = await agent.chat(
                prompt,
                mcp_token=user.mcp_token,
                user_id=user.id,
                tool_calls_filter=set(_PREVIEWABLE_TOOLS.keys()) | _UNDOABLE_TOOL_NAMES,
                source="workout_dialog",
            )
        response_text = result.text
        tool_calls = result.tool_calls
        context.user_data["workout_messages"].append({"role": "assistant", "content": response_text})
    except Exception:
        logger.exception("Workout dialog error")
        response_text = "Ошибка. Попробуй ещё раз или /cancel."

    pending_workout = _extract_pending_preview(tool_calls, _WORKOUT_TOOLS)

    undoables = _extract_turn_undoables(tool_calls)
    # Unconditional: see workout_sport_chosen for rationale (next-message
    # TTL for undo must fire whether or not THIS turn produced a new undoable).
    await _clear_prior_buttons(context, update.effective_chat.id, "pending_workout")

    keyboard_rows = _preview_rows("pending_workout")
    undo_row = _undo_row(undoables)
    if undo_row is not None:
        keyboard_rows.append(undo_row)
    keyboard = InlineKeyboardMarkup(keyboard_rows)

    try:
        sent = await update.message.reply_text(md_to_html(response_text), reply_markup=keyboard, parse_mode="HTML")
    except Exception:
        logger.warning("HTML render failed, falling back to plain text", exc_info=True)
        sent = await update.message.reply_text(response_text, reply_markup=keyboard)

    _stash_draft(context.user_data, "pending_workout", pending_workout, sent)
    _stash_undo(context, sent, update.effective_user.id, undoables)

    return WORKOUT_DIALOG


@athlete_required
async def workout_push(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> int:
    """Push the cached dry-run workout to Intervals.icu via direct MCP call.

    Replays the exact tool invocation Claude made during the dry-run with
    ``dry_run=False`` — no second Claude inference pass, so the workout that
    reaches Intervals.icu is bit-for-bit what the user saw in the preview.
    """
    query = update.callback_query
    await query.answer()
    if await _reject_stale_preview(query, context, "pending_workout"):
        return WORKOUT_DIALOG

    # Consume-on-read: pop immediately so a duplicate tap (or a follow-up
    # tap from an older message's inline button) cannot replay the draft.
    pending = context.user_data.pop("pending_workout", None)
    try:
        await _sync_keyboard(context.bot, context.user_data, query.message.chat_id, query.message.message_id)
    except TelegramError:
        # The draft is already popped, so a failed edit must not stop the push.
        # Without a draft this is a duplicate tap ("message is not modified").
        if not pending:
            raise

    if not pending:
        await query.message.reply_text("Не нашёл черновик тренировки — сгенерируй её заново через /workout.")
        context.user_data.pop("workout_sport", None)
        context.user_data.pop("workout_messages", None)
        return ConversationHandler.END

    tool_name = pending["name"]
    try:
        _apply_push_flag(pending)  # flip dry_run / push_to_intervals in place
    except KeyError:
        logger.error("workout_push: unknown tool %s cached in pending_workout", tool_name)
        await query.message.reply_text(
            "Не могу отправить: внутренняя ошибка (неизвестный тип тренировки). " "Сгенерируй заново через /workout."
        )
        context.user_data.pop("workout_sport", None)
        context.user_data.pop("workout_messages", None)
        return ConversationHandler.END

    try:
        async with keep_typing(query.message.chat):
            mcp = MCPClient(token=user.mcp_token)
            result = await mcp.call_tool(tool_name, pending["input"])
        # MCPClient.call_tool returns a dict. Tools that respond with plain
        # text get wrapped as {"text": "..."}. JSON-RPC errors → {"error": "..."}.
        if isinstance(result, dict) and result.get("error"):
            logger.warning("MCP tool %s returned error: %s", tool_name, result["error"])
            response = f"Ошибка при отправке: {result['error']}"
        elif isinstance(result, dict) and result.get("text"):
            response = result["text"]
        else:
            response = "Тренировка отправлена в Intervals.icu."
    except Exception:
        logger.exception("Workout push failed (tool=%s)", tool_name)
        response = "Ошибка при отправке в Intervals.icu. Попробуй ещё раз или /cancel."

    # No parse_mode: the response comes straight from an MCP tool and may
    # contain user-controlled strings (workout name, rationale, upstream
    # error payloads) with Markdown special chars like _ * [ ] ( ). Sending
    # as plain text avoids broken formatting and fake clickable links.
    await query.message.reply_text(response)

    context.user_data.pop("workout_sport", None)
    context.user_data.pop("workout_messages", None)
    return ConversationHandler.END


@athlete_required
async def workout_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> int:
    """Cancel workout creation."""
    query = update.callback_query
    await query.answer()
    if await _reject_stale_preview(query, context, "pending_workout"):
        return WORKOUT_DIALOG

    context.user_data.pop("pending_workout", None)
    await _sync_keyboard(context.bot, context.user_data, query.message.chat_id, query.message.message_id)
    await query.message.reply_text(_("Отменено."))

    context.user_data.pop("workout_sport", None)
    context.user_data.pop("workout_messages", None)
    return ConversationHandler.END


async def workout_cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Cancel via /cancel command."""
    await update.message.reply_text(_("Создание тренировки отменено."))
    context.user_data.pop("workout_sport", None)
    context.user_data.pop("workout_messages", None)
    context.user_data.pop("pending_workout", None)
    return ConversationHandler.END


@athlete_required
async def handle_adapt_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> None:
    """Handle 'Адаптировать' button from morning report → start workout dialog."""
    query = update.callback_query
    await query.answer()

    workout_id = query.data.split(":", 1)[1]
    await query.edit_message_reply_markup(reply_markup=None)

    prompt = (
        f"Тренировка (id={workout_id}) требует адаптации под текущее состояние атлета. "
        f"Получи данные о тренировке через get_scheduled_workouts, "
        f"оцени текущее восстановление через get_recovery, "
        f"и предложи адаптированную версию через suggest_workout с dry_run=True."
    )

    try:
        async with keep_typing(query.message.chat):
            result = await agent.chat(
                prompt, mcp_token=user.mcp_token, user_id=user.id, tool_calls_filter=set(), source="adapt"
            )
        response = result.text
    except Exception:
        logger.exception("Adapt workout failed")
        response = "Ошибка при адаптации. Попробуй через /workout."
        try:
            await query.message.reply_text(response)
        except Exception:
            pass
        return

    keyboard = InlineKeyboardMarkup(_preview_rows("pending_workout"))

    try:
        await query.message.reply_text(md_to_html(response), reply_markup=keyboard, parse_mode="HTML")
    except Exception:
        logger.warning("HTML render failed, falling back to plain text", exc_info=True)
        await query.message.reply_text(response, reply_markup=keyboard)


@athlete_required
async def handle_ramp_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> None:
    """Handle 'Создать Ramp Test' inline button press."""
    query = update.callback_query
    await query.answer()

    sport = query.data.split(":", 1)[1] if ":" in query.data else "Run"
    await query.edit_message_reply_markup(reply_markup=None)

    ramp = RampTrainingSuggestion(user=UserDTO.model_validate(user), wellness=None)
    msg = await asyncio.to_thread(ramp.plan_ramp, sport=sport)
    await query.message.reply_text(f"⚡ {msg}")


@athlete_required
async def handle_update_zones_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> None:
    """Handle 'Обновить зоны' inline button press — dispatch actor."""
    query = update.callback_query
    await query.answer()
    await query.edit_message_reply_markup(reply_markup=None)

    actor_update_zones.send(user=UserDTO.model_validate(user))
    await query.message.reply_text("⚡ Обновление зон запущено")
