"""Tests for ``build_history``: ``chat_turns`` rows → Claude messages."""

import json

import pytest

from bot.chat_history import DRAFT_TOOLS, HISTORY_WINDOW, MAX_TEXT_CHARS, build_history
from bot.handlers.buttons import _PREVIEWABLE_TOOLS
from bot.i18n import set_language
from bot.prompts import HISTORY_PHOTO_NOTE, HISTORY_PREVIEW_NOTE
from data.db import ChatTurn
from tasks.formatter import build_onboarding_hey_message


def _turn(user_text="Вопрос", bot_text="Ответ", tool_calls=(), has_image=False, source="text") -> ChatTurn:
    return ChatTurn(
        user_text=user_text, bot_text=bot_text, tool_calls=list(tool_calls), has_image=has_image, source=source
    )


def _workout(dt="2027-01-02", sport="Run", name="Easy", tool="suggest_workout") -> dict:
    steps = [{"text": "Main", "duration": 1800, "hr": {"units": "%lthr", "start": 70, "end": 80}}]
    return {"name": tool, "input": {"sport": sport, "name": name, "steps": steps, "target_date": dt}}


def test_exchanges_become_pairs():
    messages, note = build_history([_turn("a", "b"), _turn("c", "d")])

    assert [(m["role"], m["content"]) for m in messages] == [
        ("user", "a"),
        ("assistant", "b"),
        ("user", "c"),
        ("assistant", "d"),
    ]
    assert note is None


def test_no_exchanges():
    assert build_history([]) == ([], None)


def test_long_texts_are_cut_from_different_ends():
    """The answer keeps its start. The message keeps its end: a reply quote comes before the words of the athlete."""
    quote = "[В ответ на: " + "x" * MAX_TEXT_CHARS + "]\n\n"
    (user, assistant), _ = build_history([_turn(quote + "сделай полегче", "Начало" + "y" * MAX_TEXT_CHARS)])

    assert user["content"].startswith("…") and user["content"].endswith("сделай полегче")
    assert assistant["content"].startswith("Начало") and assistant["content"].endswith("…")
    assert len(user["content"]) == len(assistant["content"]) == MAX_TEXT_CHARS + 1


def test_photo_is_marked():
    messages, _ = build_history([_turn("Что тут?", has_image=True), _turn("", has_image=True)])

    assert messages[0]["content"] == f"{HISTORY_PHOTO_NOTE}\nЧто тут?"
    assert messages[2]["content"] == HISTORY_PHOTO_NOTE


def test_exchange_with_an_empty_text_is_skipped():
    """The API rejects a message with an empty text."""
    turns = [_turn(""), _turn(None), _turn("a", " \n"), _turn("b", None)]
    assert build_history(turns) == ([], None)


def test_draft_note_has_the_whole_input():
    call = _workout(name="Лёгкий бег {Z2}")
    _, note = build_history([_turn(tool_calls=[call])])

    assert json.dumps(call["input"], ensure_ascii=False) in note


@pytest.mark.parametrize(
    ("tool", "flag", "kept"),
    [
        ("suggest_workout", {"dry_run": True}, False),
        ("suggest_workout", {"dry_run": False}, True),
        ("compose_workout", {"push_to_intervals": False}, False),
        ("compose_workout", {"push_to_intervals": True}, True),
        ("suggest_race", {"dry_run": True}, True),
    ],
)
def test_workout_preview_flag_is_left_out(tool, flag, kept):
    """The free chat has no "send" button for a workout preview, only for a race. A pushed workout keeps its flag."""
    call = {"name": tool, "input": {"name": "Easy", **flag}}
    _, note = build_history([_turn(tool_calls=[call])])

    assert '"name": "Easy"' in note
    assert (next(iter(flag)) in note) is kept
    assert call["input"] == {"name": "Easy", **flag}


@pytest.mark.parametrize("source", ["workout", "workout_dialog", "adapt"])
def test_preview_request_of_a_handler_is_marked(source):
    (user, _), _ = build_history([_turn("Сгенерируй с dry_run=True", source=source)])
    assert user["content"] == f"{HISTORY_PREVIEW_NOTE}\nСгенерируй с dry_run=True"


def test_later_draft_replaces_the_same_day_and_sport():
    first = _turn(tool_calls=[_workout(name="Hard"), _workout(name="Bike", sport="Ride")])
    second = _turn(tool_calls=[_workout(name="Easier")])
    _, note = build_history([first, second])

    assert "Hard" not in note
    assert note.index("Bike") < note.index("Easier")


def test_composed_workouts_of_one_day_differ_by_name():
    """The calendar event of ``compose_workout`` is found by the day and the name."""
    first = _turn(tool_calls=[_workout(name="Core", tool="compose_workout", sport="Other")])
    second = _turn(tool_calls=[_workout(name="Mobility", tool="compose_workout", sport="Other")])
    _, note = build_history([first, second, first])

    assert note.count("- compose_workout: ") == 2
    assert note.index("Mobility") < note.index("Core")


def test_suggested_sport_ignores_the_case():
    turns = [_turn(tool_calls=[_workout(name="Hard", sport="Run"), _workout(name="Easier", sport="run")])]
    assert "Hard" not in build_history(turns)[1]


def test_races_of_one_day_differ_by_category():
    races = [
        {"name": "suggest_race", "input": {"name": "Relay", "dt": "2027-05-01", "sport": "Run", "category": category}}
        for category in ("RACE_A", "RACE_B", "RACE_B")
    ]
    assert build_history([_turn(tool_calls=races)])[1].count("- suggest_race: ") == 2


def test_week_plan_stays_whole():
    days = [f"2027-01-0{day}" for day in range(4, 9)]
    _, note = build_history([_turn(tool_calls=[_workout(dt) for dt in days])])

    assert note.count("- suggest_workout: ") == 5
    assert all(dt in note for dt in days)


def test_races_on_different_days_both_stay():
    """``suggest_race`` has its date in ``dt``, not in ``target_date``."""
    races = [
        {"name": "suggest_race", "input": {"name": n, "dt": dt}} for n, dt in [("A", "2027-05-01"), ("B", "2027-06-01")]
    ]
    _, note = build_history([_turn(tool_calls=races)])

    assert note.count("- suggest_race: ") == 2


def test_other_tools_are_not_in_the_note():
    call = {"name": "get_wellness", "input": {"target_date": "2027-01-01"}}
    assert build_history([_turn(tool_calls=[call])])[1] is None
    assert "get_wellness" not in build_history([_turn(tool_calls=[call, _workout()])])[1]


@pytest.mark.parametrize(("language", "window"), [("ru", "{} минут"), ("en", "{} minutes")])
def test_welcome_message_names_the_window(language, window):
    set_language(language)
    try:
        text = build_onboarding_hey_message()
    finally:
        set_language("ru")
    assert window.format(int(HISTORY_WINDOW.total_seconds() // 60)) in text


def test_draft_tools_match_the_preview_buttons():
    assert DRAFT_TOOLS == set(_PREVIEWABLE_TOOLS)
