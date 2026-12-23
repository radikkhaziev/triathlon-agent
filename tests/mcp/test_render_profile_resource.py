"""Unit tests for `render_profile_resource` — body of the `athlete://profile` MCP resource."""

from data.db import AthleteSettings
from data.db.dto import AthleteThresholdsDTO
from mcp_server.resources.athlete_profile import render_profile_resource


def test_synced_zones_replace_the_calculated_ones():
    run = AthleteSettings(
        sport="Run",
        lthr=182,
        hr_zones=[153, 162, 171, 181, 186, 191, 200],
        hr_zone_names=["Recovery", "Aerobic", "Tempo", "SubThreshold", "SuperThreshold", "Capacity", "Anaerobic"],
    )
    ride = AthleteSettings(sport="Ride", lthr=170, hr_zones=[120, 140, 155, 170, 190])
    out = render_profile_resource(AthleteThresholdsDTO(age=40, lthr_run=182, lthr_bike=170), [ride, run])
    run_block, bike_block = out.split("\n\n")[1:]
    assert run_block.splitlines() == [
        "HR Zones (Run, bpm, source: intervals.icu):",
        "  Z1 Recovery: 0-153",
        "  Z2 Aerobic: 154-162",
        "  Z3 Tempo: 163-171",
        "  Z4 SubThreshold: 172-181",
        "  Z5 SuperThreshold: 182-186",
        "  Z6 Capacity: 187-191",
        "  Z7 Anaerobic: 192+",
    ]
    assert bike_block.splitlines()[0] == "HR Zones (Bike, bpm, source: intervals.icu):"
    assert bike_block.splitlines()[-1] == "  Z5: 171+"


def test_fallback_zones_are_the_ones_of_get_zones():
    settings = [AthleteSettings(sport="Run", lthr=170), AthleteSettings(sport="Ride", lthr=160)]
    out = render_profile_resource(AthleteThresholdsDTO(lthr_run=170, lthr_bike=160), settings)
    assert "HR Zones (Run, bpm, source: calculated):" in out
    assert "  Z2 Aerobic: 144-151" in out
    assert "HR Zones (Bike, bpm, source: calculated):" in out
    assert "  Z2 Endurance: 108-132" in out


def test_no_zones_without_lthr():
    out = render_profile_resource(AthleteThresholdsDTO(), [AthleteSettings(sport="Run")])
    assert out.splitlines() == ["Age: —", "Resting HR: dynamic (from daily wellness sync)"]
