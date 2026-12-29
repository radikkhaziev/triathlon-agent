"""Bike Readiness — distance targets, signal status and verdict (no DB).

Python mirror of the logic of `BikeReadinessCard` in
`webapp/src/pages/DashboardLoadTab.tsx` (`BR_TARGETS`, `ratioToSignal`, the verdict).
Change both together. See `docs/BIKE_READINESS_SPEC.md` §3.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BikeTargets:
    ctl: float
    long_ride_hours: float


# Bike leg of a triathlon, for a solid age-group athlete. Not for pure bike races.
BIKE_TARGETS: dict[str, BikeTargets] = {
    "Olympic": BikeTargets(ctl=35, long_ride_hours=1.5),
    "70.3": BikeTargets(ctl=50, long_ride_hours=3.0),
    "IM": BikeTargets(ctl=80, long_ride_hours=5.0),
}
DEFAULT_DISTANCE = "70.3"

RATIO_GREEN = 1.0
RATIO_YELLOW = 0.8


@dataclass(frozen=True)
class BikeReadiness:
    """Signals are `green` / `yellow` / `red` / `insufficient`."""

    targets: BikeTargets
    volume_ratio: float | None
    long_ride_ratio: float | None
    volume: str
    long_ride: str
    durability: str
    verdict: str  # ready / almost / building / insufficient_data
    signals_on_track: int | None  # None without a verdict
    signals_available: int


def ratio_signal(ratio: float | None) -> str:
    """Status of actual / target. Takes the unrounded ratio: 0.996 is still yellow."""
    if ratio is None:
        return "insufficient"
    if ratio >= RATIO_GREEN:
        return "green"
    if ratio >= RATIO_YELLOW:
        return "yellow"
    return "red"


def assess_bike_readiness(
    distance: str,
    *,
    ctl_bike: float | None,
    longest_ride_hours: float | None,
    decoupling_status: str | None,
    decoupling_n: int,
) -> BikeReadiness:
    """Status of the three signals and the verdict for a key of `BIKE_TARGETS`."""
    targets = BIKE_TARGETS[distance]
    volume_ratio = ctl_bike / targets.ctl if ctl_bike is not None else None
    long_ride_ratio = longest_ride_hours / targets.long_ride_hours if longest_ride_hours is not None else None

    volume = ratio_signal(volume_ratio)
    long_ride = ratio_signal(long_ride_ratio)
    durability = decoupling_status if decoupling_status is not None and decoupling_n > 0 else "insufficient"

    signals = [volume, long_ride, durability]
    greens, reds = signals.count("green"), signals.count("red")
    available = len(signals) - signals.count("insufficient")

    on_track: int | None
    if available <= 1:
        verdict, on_track = "insufficient_data", None
    elif reds:
        verdict, on_track = "building", available - reds
    elif greens == available:
        verdict, on_track = "ready", available
    else:
        verdict, on_track = "almost", greens

    return BikeReadiness(
        targets=targets,
        volume_ratio=volume_ratio,
        long_ride_ratio=long_ride_ratio,
        volume=volume,
        long_ride=long_ride,
        durability=durability,
        verdict=verdict,
        signals_on_track=on_track,
        signals_available=available,
    )
