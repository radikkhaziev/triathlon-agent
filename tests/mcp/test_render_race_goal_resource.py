"""Unit tests for `render_race_goal_resource` — body of the `athlete://goal`
MCP resource. Pure renderer over `list[AthleteGoalDTO]` — no DB, no MCP.

Closes Copilot review #325 finding: previous `if g.ctl_target:` truthy check
silently dropped legitimate `CTL=0` values (full taper / injury recovery
target). Now uses `is not None` so `0` renders.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from unittest.mock import patch

from mcp.server.fastmcp import FastMCP

from bot.prompts import _render_goals_block
from data.db import AthleteGoal
from data.db.dto import AthleteGoalDTO
from mcp_server.resources.athlete_profile import register_resources, render_race_goal_resource
from tasks.dto import local_today


def _dto(
    *,
    name: str = "Marathon",
    dt: date = date(2026, 9, 1),
    sport: str = "run",
    ctl_target: float | None = None,
    per_sport_targets: dict | None = None,
    category: str = "RACE_A",
) -> AthleteGoalDTO:
    return AthleteGoalDTO(
        event_name=name,
        event_date=dt,
        sport_type=sport,
        ctl_target=ctl_target,
        per_sport_targets=per_sport_targets,
        category=category,
    )


_THREE_GOALS = [
    _dto(name="Olympic", dt=date(2027, 6, 1), sport="triathlon", ctl_target=60.0, category="RACE_B"),
    _dto(
        name="Ironman 70.3",
        dt=date(2027, 9, 15),
        sport="triathlon",
        ctl_target=80.0,
        per_sport_targets={"swim": 0, "ride": 44},
    ),
    _dto(name="Oceanlava", dt=date(2027, 10, 10), sport="triathlon", ctl_target=85.0),
]


class TestRenderRaceGoalResource:
    def test_no_goals(self) -> None:
        assert render_race_goal_resource([]) == "No active goal set."

    def test_single_goal_minimal(self) -> None:
        out = render_race_goal_resource([_dto()])
        assert "Marathon" in out
        assert "Date: 2026-09-01" in out
        assert "Sport: run" in out
        # No CTL line when ctl_target is None
        assert "CTL Target" not in out

    def test_ctl_zero_renders(self) -> None:
        """The Copilot-flagged regression: `CTL=0` MUST appear in output.
        Truthy check `if g.ctl_target:` skipped it; `is not None` renders it."""
        out = render_race_goal_resource([_dto(ctl_target=0)])
        assert "CTL Target (total): 0" in out

    def test_per_sport_zero_dropped(self) -> None:
        """Per-sport ``target=0`` means «sport not in this race's plan» (project
        convention — see Dashboard endpoint at api/routers/dashboard.py for the
        same rule). Drop, don't render. Differs from the OVERALL ctl_target
        which renders 0 as legit full-taper."""
        out = render_race_goal_resource([_dto(per_sport_targets={"swim": 0, "ride": 35.0, "run": 25.0})])
        assert "CTL Target (swim)" not in out
        assert "CTL Target (ride): 35.0" in out
        assert "CTL Target (run): 25.0" in out

    def test_per_sport_none_skipped(self) -> None:
        """`None` per-sport target — same drop, same reason as `0`."""
        out = render_race_goal_resource([_dto(per_sport_targets={"swim": None, "ride": 35.0})])
        assert "CTL Target (swim)" not in out
        assert "CTL Target (ride): 35.0" in out

    def test_several_goals_render_a_block_each(self) -> None:
        out = render_race_goal_resource(_THREE_GOALS)
        assert out.split("\n\n") == [
            "RACE_B: Olympic\n  Date: 2027-06-01\n  Sport: triathlon\n  CTL Target (total): 60.0",
            "RACE_A: Ironman 70.3 (focus)\n  Date: 2027-09-15\n  Sport: triathlon\n"
            "  CTL Target (total): 80.0\n  CTL Target (ride): 44",
            "RACE_A: Oceanlava\n  Date: 2027-10-10\n  Sport: triathlon\n  CTL Target (total): 85.0",
        ]

    def test_same_goals_and_focus_as_system_prompt(self) -> None:
        """AC of #537: the resource and the prompt show the same goals in the same order."""
        resource = re.findall(r"^(RACE_[ABC]): (.+?)( \(focus\))?$", render_race_goal_resource(_THREE_GOALS), re.M)
        prompt = re.findall(r"^  - (RACE_[ABC]): (.+?) \(.+?\)( \[focus\])?$", _render_goals_block(_THREE_GOALS), re.M)
        assert len(resource) == 3
        assert [(c, n, bool(f)) for c, n, f in resource] == [(c, n, bool(f)) for c, n, f in prompt]

    def test_ctl_positive_renders(self) -> None:
        out = render_race_goal_resource([_dto(ctl_target=80.0)])
        assert "CTL Target (total): 80.0" in out


class TestRaceGoalResource:
    async def test_reads_every_active_goal_from_db(self, _test_db) -> None:
        """`athlete://goal` end to end: the handler returns all future goals, not a subset (#537)."""
        for category, days in (("RACE_B", 20), ("RACE_A", 30), ("RACE_A", 60)):
            await AthleteGoal.upsert_from_intervals(
                user_id=1,
                category=category,
                event_name=f"Race +{days}",
                event_date=local_today() + timedelta(days=days),
                intervals_event_id=days,
                sport_type="triathlon",
            )
        server = FastMCP("test")
        register_resources(server)
        with patch("mcp_server.resources.athlete_profile.get_current_user_id", return_value=1):
            [resource] = await server.read_resource("athlete://goal")

        titles = [line for line in resource.content.splitlines() if line.startswith("RACE_")]
        assert titles == ["RACE_B: Race +20", "RACE_A: Race +30 (focus)", "RACE_A: Race +60"]
