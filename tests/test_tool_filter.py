"""Tests for bot/tool_filter.py — tool group selection and filtering."""

import re

import pytest

from bot import tool_filter
from bot.prompts import get_static_system_prompt
from bot.tool_filter import ALWAYS_INCLUDE, TOOL_GROUPS, filter_tools, select_tool_groups


class TestSelectToolGroups:
    def test_plain_message_only_always_included(self):
        groups = select_tool_groups("как дела?")
        assert groups == ALWAYS_INCLUDE

    def test_empty_message(self):
        groups = select_tool_groups("")
        assert groups == ALWAYS_INCLUDE

    def test_analysis_always_included(self):
        assert "analysis" in select_tool_groups("привет")

    def test_admin_not_included_without_keywords(self):
        assert "admin" not in select_tool_groups("создай интервальную тренировку на завтра")

    def test_admin_issue(self):
        assert "admin" in select_tool_groups("создай issue про баг")

    def test_admin_github_case_insensitive(self):
        assert "admin" in select_tool_groups("GitHub issues")

    def test_admin_ramp(self):
        assert "admin" in select_tool_groups("нужен ramp тест")

    def test_admin_update_zones(self):
        assert "admin" in select_tool_groups("обнови зоны")

    @pytest.mark.parametrize(
        "message",
        [
            "разбери брик",
            "проанализируй сегодняшний брик: вело + бег",
            "какой был пульс и мощность на велосипеде?",
        ],
    )
    def test_activity_details_available_without_keywords(self, message):
        """#509: a session review needs HR / power / pace, whatever the wording."""
        tools = [{"name": "get_activities"}, {"name": "get_activity_details"}, {"name": "get_efficiency_trend"}]
        names = {t["name"] for t in filter_tools(tools, select_tool_groups(message))}
        assert {"get_activities", "get_activity_details"} <= names

    @pytest.mark.parametrize(
        "message, required_tool",
        [
            # The three messages of #549.
            ("создай интервальную тренировку на завтра", "get_efficiency_trend"),
            ("финишировал сегодня, 3 место", "tag_race"),
            ("удали старт в мае", "delete_race_goal"),
            # Other wordings without any old `analysis` keyword.
            ("сделай темповую на завтра", "get_efficiency_trend"),
            ("добавь старт 15 мая, категория A", "suggest_race"),
            ("как я выступил в прошлом году?", "get_races"),
            # The answer to a question of the bot has no keyword at all.
            ("да", "delete_race_goal"),
        ],
    )
    def test_prompt_tools_available_without_keywords(self, message, required_tool):
        """#549: the tool that the chat prompt requires passes the filter, whatever the wording."""
        tools = [{"name": name} for names in TOOL_GROUPS.values() for name in names]
        names = {t["name"] for t in filter_tools(tools, select_tool_groups(message))}
        assert required_tool in names


class TestFilterTools:
    def test_filters_to_core_only(self):
        all_tools = [{"name": "get_wellness"}, {"name": "get_efficiency_trend"}, {"name": "suggest_workout"}]
        filtered = filter_tools(all_tools, {"core"})
        assert len(filtered) == 1
        assert filtered[0]["name"] == "get_wellness"

    def test_multiple_groups(self):
        all_tools = [
            {"name": "get_wellness"},
            {"name": "get_efficiency_trend"},
            {"name": "suggest_workout"},
            {"name": "save_mood_checkin_tool"},
        ]
        filtered = filter_tools(all_tools, {"core", "analysis"})
        names = {t["name"] for t in filtered}
        assert "get_wellness" in names
        assert "get_efficiency_trend" in names
        assert "suggest_workout" not in names

    def test_empty_groups(self):
        all_tools = [{"name": "get_wellness"}]
        assert filter_tools(all_tools, set()) == []

    def test_unknown_group_ignored(self):
        all_tools = [{"name": "get_wellness"}]
        filtered = filter_tools(all_tools, {"nonexistent"})
        assert filtered == []


class TestToolGroupIntegrity:
    def test_all_tools_in_exactly_one_group(self):
        """No tool should appear in multiple groups."""
        seen: dict[str, str] = {}
        for group, tools in TOOL_GROUPS.items():
            for tool in tools:
                assert tool not in seen, f"{tool} in both {seen[tool]} and {group}"
                seen[tool] = group

    def test_total_tool_count(self):
        """All groups combined should cover expected tool count."""
        all_names: set[str] = set()
        for tools in TOOL_GROUPS.values():
            all_names.update(tools)
        # 52 tools total (8 core + 10 workouts + 7 tracking + 22 analysis + 5 admin).
        # `garmin` group removed — see CLAUDE.md changelog for the deletion.
        expected = sum(len(t) for t in TOOL_GROUPS.values())
        assert len(all_names) == expected == 52

    def test_core_has_essential_tools(self):
        core = set(TOOL_GROUPS["core"])
        assert "get_wellness" in core
        assert "get_recovery" in core
        assert "get_hrv_analysis" in core
        assert "get_scheduled_workouts" in core
        assert "get_activity_details" in core

    def test_keywords_point_to_keyword_gated_groups(self):
        """A keyword for a group that is always included, or that does not exist, is dead code."""
        gated = set(TOOL_GROUPS) - tool_filter.ALWAYS_INCLUDE
        for keyword, groups in tool_filter.KEYWORD_TO_GROUPS.items():
            assert set(groups) <= gated, f"keyword {keyword!r} points to {groups}, only {sorted(gated)} need keywords"


async def _registered_tool_names() -> set[str]:
    import mcp_server.server  # noqa: F401  (registers the tools)
    from mcp_server.app import mcp

    return {t.name for t in await mcp.list_tools()}


def _prompt_tools_behind_keywords(prompt: str, registered: set[str]) -> set[str]:
    """Registered MCP tools that ``prompt`` names and that the filter does not always send."""
    always = {name for group in tool_filter.ALWAYS_INCLUDE for name in TOOL_GROUPS[group]}
    mentioned = {name for name in registered if re.search(rf"\b{re.escape(name)}\b", prompt)}
    return mentioned - always


class TestChatPromptTools:
    """Guard against drift between ``_STATIC_PROMPT_CHAT`` and the tool filter (#549).

    If the chat prompt tells the model to call a tool, the filter must send that tool
    with each message. A tool behind keywords is not there when the wording has no keyword.
    """

    async def test_chat_prompt_tools_are_always_included(self):
        hidden = _prompt_tools_behind_keywords(get_static_system_prompt(), await _registered_tool_names())
        assert not hidden, (
            f"_STATIC_PROMPT_CHAT names tools that the filter does not always send: {sorted(hidden)}. "
            "Move them to a group of ALWAYS_INCLUDE or remove them from the prompt."
        )

    async def test_guard_reports_keyword_gated_tool(self):
        """The guard reports a tool behind keywords and passes a tool that is always sent."""
        registered = await _registered_tool_names()
        prompt = "Call `create_github_issue`, then get_wellness(). Not a tool: get_wellness_extra."
        assert _prompt_tools_behind_keywords(prompt, registered) == {"create_github_issue"}
