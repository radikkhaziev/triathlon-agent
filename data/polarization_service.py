"""Polarization (HR zone time distribution) of an athlete over several windows.

Shared by the MCP tool, `GET /api/polarization` and the public `GET /widget.json`.
The formulas are in `data/metrics.py`.
"""

from datetime import date, timedelta

from data.db import Activity, ActivityDetail, AthleteGoal
from data.metrics import compute_polarization, compute_polarization_trends, delta_vs_target, target_distribution

_WINDOWS = (7, 14, 28, 56)
_SPORT_MAP = {"run": "Run", "ride": "Ride"}
# ≤14 days to the nearest race → polarized peak/taper; otherwise pyramidal base.
# Deliberate local mirror of tasks.utils.PEAK_TAPER_DAYS: importing that module would
# pull tasks.actors.workout (Dramatiq actor registration as an import side-effect) into
# this module. Same race-week semantics, so keep the two in sync if either changes.
_PEAK_TAPER_DAYS = 14


def _phase_from_upcoming(goals: list, today: date) -> str:
    """Pure phase rule: ≤14d to the nearest active future race → "peak", else "base".

    Picks the NEAREST upcoming active goal (not category-first), so «RACE_A in 200d +
    RACE_B in 7d» correctly enters peak for the close B-race — mirrors tasks/utils.py.
    """
    upcoming = [g for g in goals if g.is_active and g.event_date and g.event_date >= today]
    if not upcoming:
        return "base"
    nearest = min(upcoming, key=lambda g: g.event_date)
    return "peak" if (nearest.event_date - today).days <= _PEAK_TAPER_DAYS else "base"


async def resolve_training_phase(user_id: int, today: date) -> str:
    """Derive TID phase from the nearest upcoming active race (DB wrapper over the
    pure :func:`_phase_from_upcoming`). Phase 3 may refine this further."""
    goals = await AthleteGoal.get_all(user_id=user_id)
    return _phase_from_upcoming(goals, today)


async def get_polarization_multi_window(
    user_id: int,
    sport: str,
    today: date,
    phase: str | None = None,
) -> tuple[dict[int, dict], list[str]]:
    """Fetch zone times once (56d) and compute polarization for all windows.

    Each populated window also carries the sport/phase `target` band and `delta` gaps
    vs that target. `phase=None` auto-resolves from the nearest race (peak/base);
    pass an explicit phase to override. Returns (windows_dict, signals).
    """
    # No-data paths share one `empty` dict across windows — safe because they return
    # BEFORE _attach_targets (which would otherwise mutate the aliased object 4×).
    target = _SPORT_MAP.get(sport.lower())
    if not target:
        empty = compute_polarization([])
        return {w: empty for w in _WINDOWS}, []

    since = today - timedelta(days=max(_WINDOWS) - 1)
    activities, _ = await Activity.get_range(user_id, since, today)
    filtered = [(a.id, a.start_date_local) for a in activities if a.type == target]

    if not filtered:
        empty = compute_polarization([])
        return {w: empty for w in _WINDOWS}, []

    details = await ActivityDetail.get_bulk([aid for aid, _ in filtered])

    # Build (date_str, hr_zone_times) pairs
    dated_zt = []
    for aid, dt in filtered:
        d = details.get(aid)
        if d and d.hr_zone_times:
            dated_zt.append((str(dt)[:10], d.hr_zone_times))

    windows: dict[int, dict] = {}
    for w in _WINDOWS:
        cutoff = str(today - timedelta(days=w - 1))  # w dates, today included
        zt_window = [zt for dt_str, zt in dated_zt if dt_str >= cutoff]
        windows[w] = compute_polarization(zt_window)

    if phase is None:
        phase = await resolve_training_phase(user_id, today)
    _attach_targets(windows, sport, phase)
    signals = compute_polarization_trends(windows)
    return windows, signals


def _attach_targets(windows: dict[int, dict], sport: str, phase: str) -> None:
    """Annotate each populated window with the resolved target band + delta-vs-target."""
    target = target_distribution(sport, phase)
    for res in windows.values():
        res["target"] = target
        if res["pattern"] == "insufficient_data":
            continue
        res["delta"] = delta_vs_target(res["low_pct"], res["mid_pct"], res["high_pct"], target)
