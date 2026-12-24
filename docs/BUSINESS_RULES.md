# Business Rules & Thresholds

> Full implementations are in `data/metrics.py`. This section documents the **design decisions** only.

## TSS by Sport

- **Running**: hrTSS (heart rate based) — `IF = (avg_hr - resting_hr) / (lthr - resting_hr)`
- **Cycling**: power-based TSS — `IF = normalized_power / ftp`
- **Swimming**: ssTSS — `IF = css_per_100m / pace_per_100m`

## CTL / ATL / TSB

**All CTL/ATL/TSB/ramp rate values come directly from the Intervals.icu API.** We do NOT recalculate them — Intervals.icu applies its own impulse-response model (τ_CTL=42d, τ_ATL=7d) and sport-specific TSS formulas. This is important because TrainingPeaks PMC uses different normalization coefficients, so the same athlete's TSB can differ by 5-15 points between platforms. All thresholds in this project are calibrated for Intervals.icu values.

- CTL = 42-day EMA of TSS ("fitness"), ATL = 7-day EMA ("fatigue"), TSB = CTL - ATL ("form")
- TSB zones (5-band, PMC-style; source of truth: `webapp/src/pages/LoadDetail.tsx::TSB_ZONES`, mirrored in `data/utils.py:tsb_zone`):
  - `< −30`: **risk** (high risk) — Z2-cap on adapted workouts, 🔴 warning in morning report
  - `−30..−10`: **optimal** — productive training zone, no warning
  - `−10..+5`: **gray** — neutral / maintenance
  - `+5..+25`: **fresh** — well-rested
  - `≥ +25`: **transition** — under-training / peaked

## HRV Recovery — Flatt & Esco baseline

Stored in `hrv_analysis`. Compares the **3-day-smoothed RMSSD** against a 7-day baseline of the days BEFORE the smoothing window (so today's noise doesn't leak into the comparator), with asymmetric bounds (−1 SD lower / +0.5 SD upper). Fast response — detects acute changes within 1–2 days. The smoothed value is exposed as `rmssd_today_smoothed`; the recency `rmssd_7d` (last 7 days inclusive) is reported separately for delta calculations and is **not** the comparator the bounds use. Minimum 14 days of data required; below that the recovery score falls back to the readiness signal.

The AIEndurance algorithm (7d mean vs 60d mean, symmetric ±0.5 SD) was retired in #307 — historical `algorithm='ai_endurance'` rows in `hrv_analysis` are preserved but never read; the `algorithm` column stays in the PK so existing data remains addressable.

**Status interpretation:**
- `green` (above upper_bound) → train at full load
- `yellow` (between bounds) → train as planned, monitor
- `red` (below lower_bound) → reduce intensity or rest
- `insufficient_data` (< 14 days) → use readiness fallback

**SWC (Smallest Worthwhile Change):** 0.5 × SD_60d. Verdict: within noise / significant improvement / significant decline.

**CV:** < 5% very stable, 5-10% normal, > 10% unreliable (stress/illness/travel)

## Resting HR Analysis

Stored in `rhr_analysis` table. **Status classification** compares the 3-day-smoothed RHR (`rhr_today_smoothed`) against a 30-day baseline of the days BEFORE the smoothing window, ±0.5 SD. The raw last reading is preserved as `rhr_today`. Additional recency windows reported for context:
- **7-day** — short-term state + CV + trend
- **30-day** — recency mean (`rhr_30d` — inclusive, may differ from the shifted baseline used for bounds)
- **60-day** — long-term context

Inverted vs RMSSD: elevated smoothed RHR = under-recovered (red), low = well-recovered (green).

## ESS (External Stress Score)

Banister TRIMP-based, normalised so 1 hour at LTHR ≈ 100. Sport-agnostic.

## Banister Recovery Model

`R(t+1) = R(t) + (100 - R(t)) * (1 - exp(-1/τ)) - k * ESS(t)` — defaults: k=0.1, τ=2.0 (conservative).
Re-calibrate every 4-6 weeks via `scipy.optimize.minimize` against actual RMSSD.

## Combined Recovery Score (0-100)

**Weights:**
- RMSSD status 35% | Banister R(t) 25% | RHR status 20% | Sleep 20%
- Without a Banister value or a sleep score, the other weights are renormalised (no sleep score: 44 / 31 / 25)

**Status → score:** green=100, yellow=65, red=20, insufficient_data=50

**Modifiers:** CV>15% −5, RMSSD declining → flag only

**Categories:** excellent >85, good 70-85, moderate 40-70, low <40

**Recommendations:** excellent/good → zone2_ok, moderate → zone1_long, low → zone1_short, red RMSSD → skip (overrides)

**Readiness:** derived from recovery — excellent/good → green, moderate → yellow, low → red.

## Trend Analysis

Linear regression on rolling window. Per-metric thresholds in `TREND_THRESHOLDS` dict.
Directions: rising_fast/rising/stable/declining/declining_fast. Show only if r² ≥ 0.3.

## HR / Power Zones

Zones come from Intervals.icu sport-settings (`athlete_settings.{hr,power,pace}_zones`) —
per-user, typically 5-7 zones. `hr_zones` = absolute bpm, the last bound is the max HR; `power_zones` = **%FTP**
(pre-normalized by Intervals, not watts); `pace_zones` = %threshold (100.0 = threshold).

The chat prompt renders these straight into the athlete block via
`bot/prompts._zones_block()` so workout generation always uses the athlete's own zones.

Friel fallbacks (applied only when Intervals.icu hasn't been synced yet):

```
Run  (HR %LTHR):    Z1 0-84%, Z2 85-89%, Z3 90-94%, Z4 95-99%, Z5 100-103%, Z6 103-106%, Z7 106-120%
Bike (HR %LTHR):    Z1 0-68%, Z2 68-83%, Z3 83-94%, Z4 94-105%, Z5 105-120%
Ride (power %FTP):  Z1 0-55%, Z2 55-75%, Z3 75-90%, Z4 90-105%, Z5 105-120%
```

## Race Priority (RACE_A / RACE_B / RACE_C)

One active goal per category per athlete, stored in `athlete_goals`. Dedupe
key for `suggest_race` is `(user_id, category)` — a new date on the same
category updates the existing row, doesn't create a second one.

| Category | Role | Typical taper | Planning focus |
|---|---|---|---|
| **RACE_A** | Season goal. The one race everything is built around. | Full taper (10-14 days). `ctl_target` is the peak CTL you aim to reach **on race day**, after which ATL drops and TSB turns positive. | Primary input to periodization — all blocks aim at peak CTL minus taper decay. |
| **RACE_B** | Tune-up / important race, but you race through it — not the main event. | Short taper (3-5 days). Fitness shouldn't take a hit from it. | Race-specific intensity check, pacing rehearsal. CTL continues up or plateaus after. |
| **RACE_C** | Fitness check / training race. Hard effort, no special tapering. | No taper — train through. | Pure feedback: lactate threshold, race nutrition, pacing strategy. |

`ctl_target` is **local-only** — it does not sync to Intervals.icu (Intervals has
no such field on events). Set via chat (`suggest_race` with `ctl_target=...`)
or via Settings UI (`PATCH /api/athlete/goal/{id}`). The
`actor_sync_athlete_goals` actor (runs on the `CALENDAR_UPDATED` webhook)
deliberately never overwrites it so user input survives Intervals syncs.

MCP surface in `mcp_server/tools/races.py`: `suggest_race` (create / move),
`get_races`, `tag_race` (mark past activity as race), `update_race` (edit
already-tagged race), `delete_race_goal` (remove future race from
Intervals + soft-delete local row).

## Morning Report — Workout Suggestion Rules

| Condition | Allowed Training |
|---|---|
| Recovery = `excellent` + TSB > 0 (zones `gray`/`fresh`/`transition`) | Any intensity, key workout (Z3-Z4, intervals) |
| Recovery = `good`, TSB −10..+25 (zones `gray`/`fresh`) | Z2 full volume |
| Recovery = `moderate` or sleep < 50 | Z1-Z2 only, 45-60 min |
| Recovery = `low` or RMSSD = `red` | Rest or Z1 ≤30 min |
| TSB < −30 (zone `risk`) | Z1-Z2 cap, flag high risk |
| HRV delta < −15% | Z1-Z2 max |
| Ramp rate > 7 TSS/week | Flag risk, low-stress session |
