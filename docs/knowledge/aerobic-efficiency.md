# Aerobic Efficiency Metrics — EF, Pace Trends, SWOLF

Tracking aerobic progress across the three triathlon disciplines. The guiding principle: at the same relative effort (HR), a fitter athlete produces more power / covers more distance / swims with fewer strokes. Different sports require different proxies because the signals we can measure in each environment are different.

---

## Bike — Efficiency Factor (EF)

```
EF = Normalized Power (NP) / Average HR
```

- **Rising EF** = progress (more watts at the same HR).
- Example: EF 1.52 → 1.61 over 8 weeks = growing aerobic base.
- **Comparison filter:** see [How the project calculates the EF trend](#how-the-project-calculates-the-ef-trend).
- Alternative framing: *HR at fixed power* (e.g. average HR at 150 W) — easier to interpret, same information.

EF is computed upstream by Intervals.icu as `icu_efficiency_factor`. A ride without power has no EF, see [below](#where-ef-comes-from).

---

## Run — Efficiency Factor (EF)

```
EF = Speed (m/min) / Average HR
```

- Speed is GAP (grade-adjusted pace) if present, otherwise pace. Usual values are about 1.0–1.5.
- Example: 3.0 m/s at 150 bpm → 3.0 × 60 / 150 = 1.2.
- **Rising EF** = progress (faster at the same HR).
- Alternative framing: *HR at fixed pace* (e.g. average HR at 6:00/km).
- **Comparison filter:** see [How the project calculates the EF trend](#how-the-project-calculates-the-ef-trend).
- Also informative: aerobic decoupling (Pa:Hr drift) — see [decoupling.md](decoupling.md). Decoupling < 5% on a Z2 run means the underlying aerobic base is sound at that intensity.

---

## How the project calculates the EF trend

Code: `mcp_server/tools/progress.py:compute_efficiency_trend`, `data/db/activity.py:ActivityDetail.save`.

### Where EF comes from

`ActivityDetail.save` stores one unit per sport. The trend only reads the stored value.

| Sport | Stored EF | Unit |
|---|---|---|
| Ride | `icu_efficiency_factor` from Intervals.icu, as is. Without power: empty | `W/bpm` |
| Run | `run_efficiency_factor`: speed × 60 / average HR, speed is GAP or else pace | `m/min/bpm` |
| Swim, Other | empty | — |

- **A ride without power has no EF.** It is not in the EF trend, but its decoupling still counts in the drift trend. Speed on a bike depends on wind, drafting and terrain, and speed / HR is another unit (about 3.6 at 30 km/h and 140 bpm, against about 1.5 with power).
- **A run with power uses the same formula as other runs.** For it Intervals.icu gives NP / HR, about 2.0, which cannot be averaged with m/min per beat. Running power also differs between devices.
- **Pauses** are handled by Intervals.icu, in the power value as well as in speed and HR. The project does not exclude them itself.
- **Rows stored before #534** can hold a value in the other unit until `scripts/fix_ef_units.py --apply` is run on the database. Until then the trend and the comparison with similar activities can mix units.

### Weekly aggregation

- The weekly value is a **simple mean** over the sessions of an ISO week. A 30-minute run weighs as much as a 2-hour run.
- The trend is the change from the **first** week with data to the **last** one. More than +1% is `rising`, less than −1% is `falling`. One unusual first or last week can change the result.

### Which sessions are included

| | Default | `strict_filter=True` |
|---|---|---|
| Races | excluded | excluded |
| Minimum duration | bike 30 min, run 20 min | bike 60 min, run 45 min |
| Average HR in Z2 | not checked | bike 68–83% LTHR, run 72–89% LTHR |
| Variability index | not checked | ≤ 1.10 (skipped if absent) |
| Time in HR zones 1 + 2 | not checked | ≥ 70% (skipped if absent) |
| Decoupling value | not required | required |
| EF value | required only if there is no decoupling | not required |

The Z2 bounds are constants in the code (`_Z2_BIKE`, `_Z2_RUN`), not the athlete's own zones. The lower run bound is below Z2 of the Friel table (85%) on purpose: the filter means "an aerobic session, not a walk". With 85% it keeps only 389 of 1,686 runs (2026-12-24, #557). If LTHR is not set for a sport, `strict_filter` returns no sessions for it. By default interval sessions **are** included, so a week of intervals and a week of easy runs are not directly comparable.

### Limits of comparability

- **Terrain.** GAP corrects runs for hills. A run without GAP uses plain pace, so compare similar routes.
- **Intensity.** EF depends on intensity. Use `strict_filter` to compare aerobic sessions only.
- **Walking and trail.** Walking is not separated. It lowers speed more than HR, so EF drops without a loss of fitness.
- **Heat, fatigue and HR sensor errors** change HR at the same speed. No filter corrects for them.

---

## Swim — Pace and SWOLF

> **Implementation status:** SWOLF + pace trend are live (`mcp_server/tools/progress.py:_calc_swolf` / `get_efficiency_trend` Swim branch). CSS value is stored as `athlete_settings.threshold_pace` for Swim (exposed as `css` in `AthleteThresholdsDTO`, `data/db/athlete.py:get_thresholds`) and updated manually. **Automated CSS test protocol** (400 m + 200 m all-out → derived CSS, drift detection, zone push to Intervals) is pending `RAMP_TEST_SWIM_SPEC` Phase 2.

HR in water is unreliable (even with a chest strap under a wetsuit), and there is no power meter, so EF is not applicable. Instead we track stroke economy and raw pace.

### Pace trend

Pace over 100 m (stored as `pace` m/s in `activity_details`). Falling time per 100 m at the same perceived effort = progress.

### SWOLF — Swim Golf

SWOLF combines time and stroke count per pool length. Lower is better: either you got faster, or you took fewer strokes, or both.

```
SWOLF (per length) = time_per_length_seconds + strokes_per_length
```

At the activity level we can reconstruct SWOLF from what Intervals.icu already gives us:

```
time_per_length    = pool_length / pace               (seconds)
strokes_per_length = pool_length / average_stride     (strokes)
SWOLF              = time_per_length + strokes_per_length
```

Where `pace` is m/s and `average_stride` is meters per stroke — both are present in `activity_details`. Only `pool_length` has to be known separately (25 m or 50 m).

**Worked example** (25 m pool, stride 0.99 m/stroke, pace 0.74 m/s):

- `time_per_length = 25 / 0.74 ≈ 33.8 s`
- `strokes_per_length = 25 / 0.99 ≈ 25.3 strokes`
- `SWOLF ≈ 59`

### SWOLF at the interval level (more precise)

Each WORK interval in the Intervals.icu `intervals` JSON has its own `average_stride`, `distance` and `moving_time`:

```
time_per_length    = moving_time * pool_length / distance
strokes_per_length = pool_length / average_stride
SWOLF              = time_per_length + strokes_per_length
```

This lets you track SWOLF per set within a session and compare like-with-like across sessions (e.g. the main 100 m sets), which is more meaningful than a session average that mixes drills, easy swim, and the main set.

### CSS — Critical Swim Speed

Periodic test (400 m + 200 m all-out) yields CSS — an estimate of the swim lactate threshold expressed as seconds per 100 m. A falling CSS is a direct indicator of aerobic threshold improvement and is the swim analogue of FTP or LTHR.

### Pace consistency

Spread of splits inside a main set. The tighter the splits, the better the pacing control and the better the aerobic durability at that pace.

---

## Why these three metrics instead of CTL / DFA / HRV

- **CTL trend** shows whether training load is rising, not whether the athlete is getting more efficient at that load.
- **HRVT1 (DFA α1)** pinpoints the aerobic threshold but requires a ramp-style workout and clean RR data — not something every Z2 session can give you.
- **EF / SWOLF / pace** are the only metrics that can be computed from *ordinary easy sessions*, which dominate training volume. That makes them the right tool for continuous progress tracking.
- **Recovery score + EF trend** together give the full picture: recovery on the rest side, adaptation on the training side.
- **Decoupling** complements EF: an EF that looks high but with decoupling > 10% means the athlete can hit the number briefly but can't sustain it — the aerobic base is thinner than the EF alone suggests.

---

## Comparability filters (for trend analysis)

General methodology. What the code applies is in [Which sessions are included](#which-sessions-are-included).
For a trend in EF or SWOLF to be meaningful, compare only sessions that are actually comparable:

1. **Minimum duration:** bike ≥ 30 min, run ≥ 20 min, swim ≥ 15 min.
2. **Steady-state Z2 only:** average HR inside the Z2 band from LTHR. The code uses fixed bounds: bike 68–83%, run 72–89% of LTHR, only with `strict_filter`. The run band is wider than Friel Z2 (85–89%) on purpose, see above.
3. **Exclude:** interval sessions, races, brick sessions.
4. Optional stricter filter: `variability_index < 1.05` to exclude interval sessions, `decoupling < 10 %` to exclude sessions with severe cardiac drift.
