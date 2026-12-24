"""Race goals in the prompts: `_render_goals_block`, the morning-report rule and
the three prompts end to end (#323 Strand D, #537)."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from bot.prompts import (
    SYSTEM_PROMPT_V2,
    SYSTEM_PROMPT_WEEKLY,
    _render_goals_block,
    get_system_prompt_v2,
    get_system_prompt_weekly,
    render_athlete_block,
)
from data.db import AthleteGoal
from data.db.dto import AthleteGoalDTO
from tasks.dto import local_today


def _dto(name: str, dt: date, sport: str = "triathlon", category: str = "RACE_A") -> AthleteGoalDTO:
    return AthleteGoalDTO(event_name=name, event_date=dt, sport_type=sport, category=category)


class TestRenderGoalsBlock:
    def test_no_goals_renders_default_line(self) -> None:
        out = _render_goals_block([])
        assert out == "- Goal: не задана"

    def test_single_goal_renders_one_liner(self) -> None:
        out = _render_goals_block([_dto("Marathon", date(2026, 9, 1), "run")])
        assert out == "- Goal: Marathon (2026-09-01, run)"

    def test_sport_type_renders_in_one_liner(self) -> None:
        """sport_type pinned in the rendered string — verifies Strand D
        actually surfaces the new field to Claude (the whole reason for D)."""
        out = _render_goals_block([_dto("Half Marathon", date(2026, 7, 1), "run")])
        assert ", run)" in out

    def test_two_race_a_goals_are_both_listed(self) -> None:
        """The #537 incident: the second RACE_A must be visible to Claude."""
        out = _render_goals_block(
            [
                _dto("Ironman 70.3", date(2027, 9, 15)),
                _dto("Oceanlava", date(2027, 10, 10)),
            ]
        )
        assert out.splitlines()[1:] == [
            "  - RACE_A: Ironman 70.3 (2027-09-15, triathlon) [focus]",
            "  - RACE_A: Oceanlava (2027-10-10, triathlon)",
        ]

    def test_three_goals_keep_date_order_with_one_focus(self) -> None:
        out = _render_goals_block(
            [
                _dto("Tune-up 10K", date(2027, 5, 1), "run", category="RACE_C"),
                _dto("Olympic", date(2027, 6, 1), category="RACE_B"),
                _dto("Ironman 70.3", date(2027, 9, 15)),
            ]
        )
        assert out.splitlines()[1:] == [
            "  - RACE_C: Tune-up 10K (2027-05-01, run)",
            "  - RACE_B: Olympic (2027-06-01, triathlon)",
            "  - RACE_A: Ironman 70.3 (2027-09-15, triathlon) [focus]",
        ]

    def test_focus_without_race_a(self) -> None:
        out = _render_goals_block(
            [
                _dto("Tune-up 10K", date(2027, 5, 1), "run", category="RACE_C"),
                _dto("Olympic", date(2027, 6, 1), category="RACE_B"),
            ]
        )
        assert "RACE_B: Olympic (2027-06-01, triathlon) [focus]" in out
        assert "RACE_A" not in out


class TestMorningPromptSleepRule:
    def test_missing_sleep_score_is_not_mentioned(self) -> None:
        """AC of #553: `get_recovery` leaves out an empty sleep score, and the report must not write about it."""
        assert "Нет sleep_score в ответе → не упоминай оценку сна" in SYSTEM_PROMPT_V2


class TestWeeklyPromptSleepRule:
    def test_missing_sleep_score_is_not_mentioned(self) -> None:
        """AC of #565: `get_weekly_summary` leaves out an empty sleep score, and the report must not write about it."""
        assert "Нет sleep_avg_score в ответе → не упоминай оценку сна" in SYSTEM_PROMPT_WEEKLY


class TestMorningPromptGoalRule:
    def test_states_which_goal_to_report(self) -> None:
        """AC of #537: several goals in `get_goal_progress` → one named goal in the report."""
        assert "Если целей несколько — в отчёте одна: ближайшая RACE_A" in SYSTEM_PROMPT_V2

    def test_no_ctl_prediction_without_target(self) -> None:
        """Goals synced from Intervals.icu have no CTL target, and `predict_ctl` rejects null."""
        assert "overall.target_ctl идёт в predict_ctl (null → не вызывай)" in SYSTEM_PROMPT_V2


def _two_race_a() -> list[dict]:
    """`upsert_from_intervals` kwargs for two future RACE_A goals of user 1."""
    return [
        dict(
            user_id=1,
            category="RACE_A",
            event_name=name,
            event_date=local_today() + timedelta(days=days),
            intervals_event_id=days,
            sport_type="triathlon",
        )
        for name, days in (("Ironman 70.3", 30), ("Oceanlava", 60))
    ]


class TestPromptsNameEveryGoal:
    """DB → rendered prompt: both RACE_A goals reach Claude (#537)."""

    async def test_chat(self, _test_db) -> None:
        for goal in _two_race_a():
            await AthleteGoal.upsert_from_intervals(**goal)
        out = await render_athlete_block(user_id=1, language="ru")
        assert "RACE_A: Ironman 70.3" in out
        assert "RACE_A: Oceanlava" in out

    @pytest.mark.parametrize("build_prompt", [get_system_prompt_v2, get_system_prompt_weekly])
    def test_reports(self, build_prompt) -> None:
        for goal in _two_race_a():
            AthleteGoal.upsert_from_intervals(**goal)
        out = build_prompt(user_id=1, language="ru")
        assert "RACE_A: Ironman 70.3" in out
        assert "RACE_A: Oceanlava" in out
