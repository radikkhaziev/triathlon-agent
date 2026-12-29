"""Inline buttons under a chat reply: the preview draft (send / cancel) and the undo.

Two registries live here. ``_PREVIEWABLE_TOOLS`` holds the tools with a dry-run
preview that a button replays as a real push. ``_UNDOABLE_TOOLS`` holds the tools
that already committed and that a button reverses. Both kinds of button can sit
under one message, so ``_sync_keyboard`` rebuilds the keyboard from ``user_data``.
"""

import asyncio
import copy
from typing import Callable, NamedTuple
from weakref import WeakValueDictionary

from telegram import Bot, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from bot.i18n import _


class PreviewableTool(NamedTuple):
    """Contract for tools that support a two-phase preview/push flow.

    is_preview(input) returns True if the tool invocation was a preview
    (safe to replay as a push). apply_push(input) mutates the input dict
    in place to flip whichever boolean flag turns preview into a real push.
    """

    is_preview: Callable[[dict], bool]
    apply_push: Callable[[dict], None]


def _suggest_workout_is_preview(inp: dict) -> bool:
    # suggest_workout: dry_run=True means preview, default False pushes.
    return inp.get("dry_run") is True


def _suggest_workout_apply_push(inp: dict) -> None:
    inp["dry_run"] = False


def _compose_workout_is_preview(inp: dict) -> bool:
    # compose_workout: push_to_intervals=False (or absent) means preview,
    # True pushes. Default in the tool signature is False.
    return inp.get("push_to_intervals") is not True


def _compose_workout_apply_push(inp: dict) -> None:
    inp["push_to_intervals"] = True


def _suggest_race_is_preview(inp: dict) -> bool:
    # suggest_race: dry_run=True means preview, default False pushes.
    return inp.get("dry_run") is True


def _suggest_race_apply_push(inp: dict) -> None:
    inp["dry_run"] = False


_PREVIEWABLE_TOOLS: dict[str, PreviewableTool] = {
    "suggest_workout": PreviewableTool(_suggest_workout_is_preview, _suggest_workout_apply_push),
    "compose_workout": PreviewableTool(_compose_workout_is_preview, _compose_workout_apply_push),
    "suggest_race": PreviewableTool(_suggest_race_is_preview, _suggest_race_apply_push),
}

_WORKOUT_TOOLS = {"suggest_workout", "compose_workout"}
_RACE_TOOLS = {"suggest_race"}


# ---------------------------------------------------------------------------
# Undoable tools — post-commit mutations that show an inline undo button.
# See USER_CONTEXT_SPEC §4. Differs from _PREVIEWABLE_TOOLS: there's no
# preview/confirm stage, the tool has already committed to the DB by the time
# we render the button. The button simply invokes a compensating tool.
# ---------------------------------------------------------------------------


class UndoableTool(NamedTuple):
    """Config for a tool whose mutation can be reversed by a single tap."""

    # result → fact_id for the undo, None when the tool changed nothing.
    extract_id: Callable[[dict], int | None]
    undo_tool: str  # MCP tool to call on tap
    undo_args: Callable[[int], dict]
    button_text: str  # Telegram button label


_UNDOABLE_TOOLS: dict[str, UndoableTool] = {
    "save_fact": UndoableTool(
        extract_id=lambda res: res.get("fact_id"),
        undo_tool="deactivate_fact",
        undo_args=lambda fid: {"fact_id": fid, "reason": "user_request"},
        button_text="🗑 Забудь это",
    ),
    "deactivate_fact": UndoableTool(
        # ``deactivated: False`` = the fact was inactive before this turn, so
        # an undo would revive a fact the turn never touched.
        extract_id=lambda res: res.get("fact_id") if res.get("deactivated") is True else None,
        undo_tool="reactivate_fact",
        undo_args=lambda fid: {"fact_id": fid},
        button_text="↩️ Вернуть",
    ),
}

_UNDOABLE_TOOL_NAMES: set[str] = set(_UNDOABLE_TOOLS.keys())

# Stash keys for the inline-undo state machine on context.user_data.
# - ``last_undoable``    : ``[{"fact_id": int, "tool": str}, ...]`` — all mutations
#                          of the turn in call order, payload for the callback
# - ``last_undo_msg_id`` : int — message id hosting the button, so the NEXT chat
#                                message can clear the markup before sending.
_LAST_UNDOABLE_KEY = "last_undoable"
_LAST_UNDO_MSG_ID_KEY = "last_undo_msg_id"
_UNDO_EXPIRE_SECONDS = 600  # 10 min fallback if user never sends another message
_UNDO_CALLBACK_DATA = "fact_undo"

# Drafts on context.user_data: ``{"name", "input", "message_id"}``. ``message_id``
# is the message that shows the preview, only its buttons may use the draft.
_DRAFT_KEYS = ("pending_workout", "pending_race")

# One lock per chat, see ``_sync_keyboard``. An entry lives while someone holds it.
_keyboard_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()


def _extract_turn_undoables(tool_calls: list[dict]) -> list[dict]:
    """Collect every undoable mutation of the turn, in call order.

    Returns ``[{"fact_id": int, "tool": str}, ...]``. Calls that failed or
    changed nothing are skipped: there is nothing to reverse.
    """
    undoables: list[dict] = []
    for call in tool_calls:
        cfg = _UNDOABLE_TOOLS.get(call.get("name"))
        if cfg is None:
            continue
        fact_id = cfg.extract_id(call.get("result") or {})
        if isinstance(fact_id, int):
            undoables.append({"fact_id": fact_id, "tool": call["name"]})
    return undoables


def _pop_undo_stash(user_data: dict) -> None:
    """Remove both undo stash keys together, so neither outlives the button."""
    for key in (_LAST_UNDOABLE_KEY, _LAST_UNDO_MSG_ID_KEY):
        user_data.pop(key, None)


def _stash_draft(user_data: dict, draft_key: str, draft: dict | None, sent: Message) -> None:
    """Store the draft together with the message that shows its preview."""
    if draft is not None:
        user_data[draft_key] = {**draft, "message_id": sent.message_id}


def _owns_draft(user_data: dict, draft_key: str, message_id: int) -> bool:
    draft = user_data.get(draft_key)
    return bool(draft) and draft["message_id"] == message_id


async def _sync_keyboard(bot: Bot, user_data: dict, chat_id: int, message_id: int) -> None:
    """Show only the buttons of the message that still work according to ``user_data``.

    Webhook updates and the expiry job run concurrently. The lock orders the edits
    and the rows are built inside it, so the last edit always shows the latest
    state. Change ``user_data`` before the call.
    """
    lock = _keyboard_locks.setdefault(chat_id, asyncio.Lock())
    async with lock:
        rows: list[list[InlineKeyboardButton]] = []
        for draft_key in _DRAFT_KEYS:
            if _owns_draft(user_data, draft_key, message_id):
                rows += _preview_rows(draft_key)
        if user_data.get(_LAST_UNDO_MSG_ID_KEY) == message_id:
            undo_row = _undo_row(user_data[_LAST_UNDOABLE_KEY])
            if undo_row is not None:
                rows.append(undo_row)
        await bot.edit_message_reply_markup(
            chat_id=chat_id, message_id=message_id, reply_markup=InlineKeyboardMarkup(rows) if rows else None
        )


async def _clear_prior_buttons(context: ContextTypes.DEFAULT_TYPE, chat_id: int, draft_key: str) -> None:
    """Drop the previous undo and the ``draft_key`` draft, and remove their buttons.

    Called before sending a new chat response so old undo buttons don't
    survive on stale messages where the user might tap them days later and
    silently lose a fact the bot has since cited in other contexts. The new
    response replaces the draft, so the buttons of the old preview go too.
    """
    draft = context.user_data.pop(draft_key, None)
    message_ids = {context.user_data.get(_LAST_UNDO_MSG_ID_KEY), draft["message_id"] if draft else None}
    _pop_undo_stash(context.user_data)
    for message_id in message_ids - {None}:
        try:
            await _sync_keyboard(context.bot, context.user_data, chat_id, message_id)
        except TelegramError:
            # Message may be older than 48h, deleted, or already cleared — ignore.
            pass


async def _reject_stale_preview(query: CallbackQuery, context: ContextTypes.DEFAULT_TYPE, draft_key: str) -> bool:
    """True if a newer message owns the draft: the tap must not send or cancel it."""
    message = query.message
    if not context.user_data.get(draft_key) or _owns_draft(context.user_data, draft_key, message.message_id):
        return False
    try:
        await _sync_keyboard(context.bot, context.user_data, message.chat_id, message.message_id)
    except TelegramError:
        pass
    await message.reply_text(_("Это превью устарело. Используй кнопки под последним."))
    return True


async def _expire_undo_button(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Job-queue callback: strip the undo button after ``_UNDO_EXPIRE_SECONDS``.

    If the stash no longer points at this message, its undo button is already
    gone and the message is left alone. Otherwise the preview buttons stay while
    their draft is alive.

    Looks up the PTB user_data dict via ``context.application.user_data[tg_user_id]``
    rather than carrying a live reference in ``job.data`` — a live reference
    would be pickled by a persistent JobStore (RedisJobStore / SQLAlchemyJobStore)
    and either crash or snapshot the whole user_data. This keeps the job data
    to 3 ints which are portable across process boundaries.
    """
    job = context.job
    data = job.data or {}
    chat_id = data.get("chat_id")
    message_id = data.get("message_id")
    tg_user_id = data.get("tg_user_id")
    if not (chat_id and message_id and tg_user_id):
        return
    user_data = context.application.user_data.get(tg_user_id)
    if user_data is None or user_data.get(_LAST_UNDO_MSG_ID_KEY) != message_id:
        return
    _pop_undo_stash(user_data)
    try:
        await _sync_keyboard(context.bot, user_data, chat_id, message_id)
    except TelegramError:
        pass


def _preview_rows(draft_key: str) -> list[list[InlineKeyboardButton]]:
    """Send / cancel rows for the draft in ``user_data[draft_key]``.

    The labels are not wrapped in ``_()``. If they get translated, the expiry job
    must set the user's language before it rebuilds the rows.
    """
    prefix = draft_key.removeprefix("pending_")
    return [
        [InlineKeyboardButton("✅ Отправить в Intervals", callback_data=f"{prefix}_push")],
        [InlineKeyboardButton("❌ Отмена", callback_data=f"{prefix}_cancel")],
    ]


def _undo_row(undoables: list[dict]) -> list[InlineKeyboardButton] | None:
    """Keyboard row with the undo button of the turn, None if nothing to undo.

    One button per turn: it reverses all mutations at once, so a replaced fact
    (deactivate + save) comes back with a single tap.
    """
    if not undoables:
        return None
    if len(undoables) == 1:
        # ``button_text`` is a Russian source string evaluated at import time,
        # before any language is set — translate at render time. The msgids
        # must be mirrored verbatim in ``locale/*/messages.po``.
        label = _(_UNDOABLE_TOOLS[undoables[0]["tool"]].button_text)
    else:
        label = _("↩️ Отменить всё ({n})").format(n=len(undoables))
    return [InlineKeyboardButton(label, callback_data=_UNDO_CALLBACK_DATA)]


def _stash_undo(context: ContextTypes.DEFAULT_TYPE, sent: Message, tg_user_id: int, undoables: list[dict]) -> None:
    """Remember the turn's mutations for ``fact_undo`` and schedule the button expiry."""
    if not undoables:
        return
    context.user_data[_LAST_UNDOABLE_KEY] = undoables
    context.user_data[_LAST_UNDO_MSG_ID_KEY] = sent.message_id
    if context.job_queue is not None:
        context.job_queue.run_once(
            _expire_undo_button,
            when=_UNDO_EXPIRE_SECONDS,
            data={"chat_id": sent.chat_id, "message_id": sent.message_id, "tg_user_id": tg_user_id},
        )


def _extract_pending_preview(tool_calls: list[dict], tool_filter: set[str] | None = None) -> dict | None:
    """Find the most recent previewed tool call (optionally filtered by tool name)
    that can be replayed as a push.

    Scans in reverse order so that if Claude revised the workout/race twice in
    one turn, we pick the final version. Returns ``{"name", "input"}`` where
    ``input`` is a fresh deep copy — safe to mutate without touching the
    agent's tool-use history.

    ``tool_filter`` restricts the scan to specific tool names (e.g. only
    ``{"suggest_race"}`` when extracting a race draft); None = all previewable tools.
    """
    for call in reversed(tool_calls):
        name = call.get("name")
        if not isinstance(name, str):
            continue
        if tool_filter is not None and name not in tool_filter:
            continue
        tool_cfg = _PREVIEWABLE_TOOLS.get(name)
        if tool_cfg is None:
            continue
        if tool_cfg.is_preview(call.get("input", {})):
            return {"name": name, "input": copy.deepcopy(call.get("input", {}))}
    return None


def _apply_push_flag(pending: dict) -> None:
    """Flip the preview flag in place so the tool executes as a real push.

    Raises KeyError if the pending draft references a tool we don't know how
    to push. This should not happen in practice because
    :func:`_extract_pending_preview` only stores tools from
    ``_PREVIEWABLE_TOOLS``, but the guard prevents a silent no-op in which
    the caller would re-run the tool still in preview mode and show a
    misleading success message to the user.
    """
    name = pending["name"]
    tool_cfg = _PREVIEWABLE_TOOLS.get(name)
    if tool_cfg is None:
        raise KeyError(f"No push flag config for tool {name!r}")
    tool_cfg.apply_push(pending["input"])
