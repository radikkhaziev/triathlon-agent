"""Long-term memory: the undo button after ``save_fact`` / ``deactivate_fact``."""

import logging

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from bot.decorator import athlete_required
from bot.handlers.buttons import _LAST_UNDOABLE_KEY, _UNDOABLE_TOOLS, _pop_undo_stash, _sync_keyboard
from bot.i18n import _
from bot.tools import MCPClient
from data.db import User

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Fact memory — inline undo after save_fact / deactivate_fact
# ---------------------------------------------------------------------------
#
# See USER_CONTEXT_SPEC §4. The mutating tool has already committed by the
# time we render the button; the callback invokes a compensating MCP tool
# (``deactivate_fact`` or ``reactivate_fact``) per mutation of the turn,
# without re-running Claude.
# Consume-on-read via ``pop`` prevents a duplicate tap from replaying.


@athlete_required
async def fact_undo(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> None:
    """Reverse all save_fact / deactivate_fact calls of the turn via direct MCP calls."""
    query = update.callback_query
    undoables = context.user_data.get(_LAST_UNDOABLE_KEY)
    _pop_undo_stash(context.user_data)

    # Ack first so Telegram doesn't show a spinner while MCP runs.
    await query.answer()
    try:
        # The message may also carry preview buttons, they stay while the draft is alive.
        await _sync_keyboard(context.bot, context.user_data, query.message.chat_id, query.message.message_id)
    except TelegramError:
        pass

    if not undoables:
        # TTL fired, user hit back on an old message, or we pre-consumed the
        # payload on the next chat turn — all legit, just no-op with a nudge.
        await query.message.reply_text(_("Нечего отменять — кнопка истекла."))
        return

    # Last mutation first: «save X → deactivate X» must end with X inactive.
    # Each undo is independent, so one failure doesn't stop the rest.
    mcp = MCPClient(token=user.mcp_token)
    results: list[dict | None] = []  # None = the call raised
    for item in reversed(undoables):
        cfg = _UNDOABLE_TOOLS[item["tool"]]
        try:
            results.append(await mcp.call_tool(cfg.undo_tool, cfg.undo_args(item["fact_id"])))
        except Exception:
            logger.exception("fact_undo: MCP call %s failed for fact_id=%s", cfg.undo_tool, item["fact_id"])
            results.append(None)

    await query.message.reply_text(_undo_reply(undoables, results))


def _undo_reply(undoables: list[dict], results: list[dict | None]) -> str:
    """User-facing outcome of ``fact_undo``. ``results`` holds None for a call that raised.

    The undo tools return ``{"fact_id": ..., "deactivated"/"reactivated": bool}``.
    A False flag means the row was already in the target state (second tap, or a
    save evicted by the topic cap later in the same turn), so it is not a failure.
    No flag at all is one: a tool that crashed comes back as ``{"text": "Error..."}``.
    Only the reply for several mutations tells the two apart.
    Report generically — no information disclosure (spec §3).
    """
    total = len(undoables)
    applied = any(r and (r.get("deactivated") or r.get("reactivated")) for r in results)

    if total == 1:
        if results[0] is None:
            return _("Не удалось отменить, попробуй ещё раз.")
        if not applied:
            return _("Кнопка уже сработала раньше.")
        return _("🗑 Факт удалён.") if undoables[0]["tool"] == "save_fact" else _("↩️ Факт восстановлен.")

    failed = sum(r is None or not ("deactivated" in r or "reactivated" in r) for r in results)
    if failed == total:
        return _("Не получилось отменить — попробуй написать в чате.")
    if failed:
        return _("Отменено {done} из {total}. Остальное попроси исправить текстом.").format(
            done=total - failed, total=total
        )
    if not applied:
        return _("Кнопка уже сработала раньше.")
    return _("↩️ Отменено изменений: {n}.").format(n=total)
