"""Conversation history of the chat: recent ``chat_turns`` rows as Claude messages."""

import json
from datetime import timedelta

from bot.prompts import HISTORY_DRAFTS_NOTE, HISTORY_PHOTO_NOTE, HISTORY_PREVIEW_NOTE
from data.db import ChatTurn

HISTORY_LIMIT = 3
HISTORY_WINDOW = timedelta(minutes=15)
MAX_TEXT_CHARS = 2000

# The steps of a draft are in the tool input, not in the answer text.
DRAFT_TOOLS = frozenset({"suggest_workout", "compose_workout", "suggest_race"})

# Only the /workout dialog has the "send" button of a workout preview. In the free chat a repeated
# preview flag would leave the calendar unchanged. A race preview has its button there, so its flag stays.
WORKOUT_PREVIEW_FLAGS = {"suggest_workout": "dry_run", "compose_workout": "push_to_intervals"}
PREVIEW_SOURCES = frozenset({"workout", "workout_dialog", "adapt"})


def build_history(turns: list[ChatTurn]) -> tuple[list[dict], str | None]:
    """Turn exchanges (oldest first) into ``user`` / ``assistant`` pairs and a note with the drafts.

    The note belongs in the new user message. Inside an assistant message the model
    could copy its form and write a tool call as text.
    """
    messages: list[dict] = []
    drafts: dict[tuple, str] = {}
    for turn in turns:
        user_text = _user_text(turn)
        bot_text = (turn.bot_text or "").strip()
        if not user_text or not bot_text:  # the API rejects empty text
            continue
        if len(bot_text) > MAX_TEXT_CHARS:
            bot_text = bot_text[:MAX_TEXT_CHARS] + "…"
        messages += [{"role": "user", "content": user_text}, {"role": "assistant", "content": bot_text}]

        for call in turn.tool_calls:
            if call["name"] not in DRAFT_TOOLS:
                continue
            flag = WORKOUT_PREVIEW_FLAGS.get(call["name"])
            args = {name: value for name, value in call["input"].items() if name != flag}
            # A new call for the same day and sport replaces the earlier draft.
            key = (call["name"], args.get("target_date") or args.get("dt"), args.get("sport"))
            drafts.pop(key, None)
            drafts[key] = f"- {call['name']}: {json.dumps(args, ensure_ascii=False)}"

    note = HISTORY_DRAFTS_NOTE.format(drafts="\n".join(drafts.values())) if drafts else None
    return messages, note


def _user_text(turn: ChatTurn) -> str:
    text = (turn.user_text or "").strip()
    if len(text) > MAX_TEXT_CHARS:
        # Keep the end: a reply quote comes first, the words of the athlete come last.
        text = "…" + text[-MAX_TEXT_CHARS:]
    if text and turn.source in PREVIEW_SOURCES:
        text = f"{HISTORY_PREVIEW_NOTE}\n{text}"
    if turn.has_image:
        text = f"{HISTORY_PHOTO_NOTE}\n{text}".strip()
    return text
