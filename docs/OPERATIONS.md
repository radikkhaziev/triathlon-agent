# Operations Guide

> Bot commands, API endpoints, CLI, migrations, onboarding, Docker.
> Operational reference — read on demand. The root `CLAUDE.md` keeps architecture, business rules, and patterns.

---

## Bot Commands (`bot/handlers/`)

`bot/main.py` builds the application and registers the handlers. Each handler lives in a module of `bot/handlers/`:

| Module | Contents |
|---|---|
| `account.py` | `/start`, `/dashboard`, `/lang`, `/web`, `/silent`, `whoami`, block / unblock (`my_chat_member`) |
| `chat.py` | free-form text and photo chat, the daily message cap |
| `workout.py` | the `/workout` dialog, the adapt / ramp-test / zone-update buttons |
| `race.py` | `/race`, the send / cancel buttons of a race preview |
| `facts.py` | the undo button of `save_fact` / `deactivate_fact` |
| `buttons.py` | `_PREVIEWABLE_TOOLS`, `_UNDOABLE_TOOLS`, drafts in `user_data`, `_sync_keyboard` |
| `activity.py` | the RPE scale of the post-activity notification |
| `donate.py` | `/donate`, pre-checkout, the payment record |
| `admin.py` | `/stick`, `/health` (owner) |
| `common.py` | the `ClaudeAgent` instance, `keep_typing` |

Commands use `@athlete_required` (needs `athlete_id`) or `@user_required` (any existing user, `athlete_id` not needed) decorator — resolves `User` from Telegram `chat_id`. Both reactivate a dormant `is_active=False` user on interaction.

```
/start      — welcome + create User in DB. Branches on `athlete_id`: new users get "🔗 Подключить Intervals.icu" WebApp button → /settings onboarding. Existing athletes get the generic dashboard entry.
/dashboard  — dashboard link (Mini App) — opens today's morning report in webapp
/workout    — interactive workout generation: sport picker → dry-run preview → "Отправить в Intervals" button
/race       — lightweight entry point for race creation: sends a priming message; user describes the race in free-form, preview+confirm via `suggest_race` MCP tool
/web        — one-time code for desktop login (5 min TTL)
/stick      — increment IQOS stick counter for today (owner only)
/health     — server diagnostics: system stats, DB/Redis/queues, per-athlete Intervals.icu OAuth token check, daily token usage per user, Anthropic (owner only)
/lang       — set language: /lang ru or /lang en (@user_required — works for viewers too)
/silent     — toggle silent mode (@user_required — works for viewers too)
/whoami     — show current user info (chat_id, role)
/donate     — voluntary support via Telegram Stars (XTR), 3 tiers (50/200/500)
<text>      — free-form AI chat (history of up to 3 exchanges from the last 15 minutes, tool-use via MCP, per-user token). Triggers `suggest_race` preview+confirm for race-creation requests.
<photo>     — AI chat with vision (base64 image + caption). Same `suggest_race` preview+confirm flow as `<text>`.
<reply>     — reply context included as "[В ответ на: ...]"
```

**Callback handlers:** `ramp_test:{sport}` — create ramp test, `update_zones` — update HR zones, `workout:{sport}` / `workout_push` / `workout_cancel` — `/workout` ConversationHandler states, `race_push` / `race_cancel` — suggest_race confirm/dismiss in free-form chat (standalone, not in a ConversationHandler), `rpe:{activity_id}:{value}` — single-shot RPE rating from post-activity notification (see `docs/RPE_SPEC.md`).

**Ramp test post-activity flow:** `_actor_send_activity_notification` detects ramp-test activities via `_is_ramp_test_activity` (matches a `ScheduledWorkout` with `"Ramp Test"` in name on same date/sport) and routes to `build_ramp_test_message` (`tasks/formatter.py`) instead of the generic message. HRVT regression in `detect_hrv_thresholds` filters by WORK-segments from `activity_details.intervals` to exclude WU/CD/recovery noise. On detection failure `diagnose_hrv_thresholds` returns a structured `{code, ...}` dict localized in the formatter. The inline `Обновить зоны` button is shown when drift exceeds the per-metric absolute gate (`DRIFT_LTHR_BPM=3` / `DRIFT_PACE_SEC_PER_KM=5` / `DRIFT_FTP_WATTS=5`) AND `R²` lands in the medium tier (`0.70 ≤ R² < 0.85`). At `R² ≥ 0.85` (high tier) the actor auto-fires `actor_update_zones` without a button; at `R² < 0.70` (low tier) only a soft hint surfaces. Mirrors `User.detect_threshold_drift` so UI and backend never disagree. See `docs/ADAPTIVE_TRAINING_PLAN_SPEC.md` Фаза 4 + `docs/RAMP_TEST_BIKE_SPEC.md` §8 for the full protocol.

**`/workout` two-phase flow:** generation calls `suggest_workout` (or `compose_workout` for fitness) with `dry_run=True` / `push_to_intervals=False`. `bot/agent.py:chat()` returns `ChatResult(text, tool_calls, nudge_boundary, request_count)` — `tool_calls` holds every tool_use block Claude emitted (deep-copied), filtered via the `tool_calls_filter` param to `set(_PREVIEWABLE_TOOLS.keys())` to avoid copying unrelated large inputs. The handler stashes the last previewable call in `context.user_data["pending_workout"]`. On "✅ Отправить в Intervals" tap, `workout_push` pops the draft, flips the preview flag, and calls `MCPClient.call_tool` directly **without** re-invoking Claude — so what lands in Intervals.icu is bit-for-bit identical to the preview. Prevents prompt-injection on the state-mutating step and saves one inference round per push. See `bot/handlers/buttons.py:_PREVIEWABLE_TOOLS` for the flag-name mapping.

**Race creation via chat:** same preview/confirm pattern as workouts, for future races. In free-form chat (`handle_chat_message` / `handle_photo_message`) `tool_calls_filter=_RACE_TOOLS` catches `suggest_race(dry_run=True)`, renders a confirm button, and `race_push` replays with `dry_run=False` via direct MCP call — no re-inference, bit-for-bit same event goes to Intervals.icu. Idempotency by `(user_id, category)` — one active RACE_A/B/C per athlete; new date on same category triggers `update_event`, not create. `ctl_target` is local-only (Intervals doesn't store it) — written via `AthleteGoal.set_ctl_target`, which `upsert_from_intervals` deliberately leaves alone so the 30-min sync actor can't overwrite user input. Editable also via Settings UI: `PATCH /api/athlete/goal/{goal_id}` with `ctl_target` / `per_sport_targets` (local-only fields), sentinel-based partial update — see `api/routers/athlete.py`. Deletion via `delete_race_goal(category)` MCP tool (removes event from Intervals + soft-deletes local row).

**Donate nudge:** after every N-th chat request (default N=5), free-form handlers (`handle_chat_message`, `handle_photo_message`) append a nudge as a **separate** Telegram message via `bot/donate_nudge.py:get_nudge_text()`. Policy lives in `should_show_nudge(user, nudge_boundary, request_count)` — agent only reports the raw `nudge_boundary` signal, all suppression rules (owner opt-out, recent donation, daily cap) apply in the handler. `/workout` handlers deliberately skip the nudge (rating limit counted, but not shown — see `DONATE_SPEC.md` §11.6). Suppression after a donation: `User.last_donation_at` is set in `successful_payment_callback` via `User.mark_donation`, and `should_show_nudge` skips for `DONATE_NUDGE_SUPPRESS_DAYS` (default 7 days).

---

## API Endpoints

```
GET  /api/wellness-day?date=YYYY-MM-DD  — wellness for any date (today by default; navigable). A day without a `wellness` row: same shape, the values of the day and `updated_at` are null
GET  /api/scheduled-workouts?week_offset=0 — weekly plan (Mon-Sun)
GET  /api/scheduled-workout/{id}        — one planned workout + per-sport thresholds (`%` → absolute targets, drives `/workout/:id`)
GET  /api/activities-week?week_offset=0 — weekly activities
GET  /api/activity/{id}/details         — full activity stats + zones + DFA
GET  /api/progress?sport=bike&days=90   — aerobic efficiency trend (EF/SWOLF/pace)
GET  /api/polarization?sport=run&days=28 — zone distribution (Low/Mid/High) + multi-window + signals
GET  /api/training-strain?period=3m     — Foster strain/monotony + ACWR (1m/3m/6m/1y trend; zone always from a full year). ACWR excludes today's planned workouts. Same numbers as the `strain` block of `get_training_load`. `forecast`: points in the shape of `trend`, from tomorrow to the last planned workout with a TSS, `[]` without a plan
GET  /api/endurance-score?period=3m     — Endurance Score (0..8000) + daily trend (1m/3m/6m/1y). Computed on the fly if today's snapshot is missing. See `docs/ENDURANCE_SCORE_SPEC.md`
GET  /api/taper-plan                    — deterministic taper plan for the LoadDetail overlay, same envelope as the `get_taper_plan` MCP tool; `{available: false, reason}` without a future race or data
GET  /api/marathon-shape?weeks=12       — weekly Marathon Shape %, Trends → Load (1-24 weeks)
GET  /api/bike-readiness?weeks=12       — weekly bike CTL + current readiness signals: longest ride, decoupling, EF trend (1-24 weeks). Same service as the `get_bike_readiness` MCP tool, which adds targets and a verdict
GET  /api/sleep-trend?days=90           — sleep duration + score trend (1-365 days)
GET  /api/body-trend?days=90            — weight / body fat / VO2max / steps trend (1-365 days)
GET  /api/race-plan?goal_id=            — latest race execution plan of the goal, 404 if none. See `docs/RACE_PLAN_SPEC.md`
GET  /api/race-plan/inheritable-conditions?goal_id= — up to 5 past races of the same sport to pre-fill the conditions form
POST /api/race-plan/generate            — generate a race plan, synchronous Claude call (20-25 s, twice that with a retry). `require_athlete`
GET  /api/weekly-reports?limit=20&before= — weekly report archive, newest first, cursor `next_before`. `require_athlete`
GET  /api/weekly-reports/{week_start}   — full markdown of one week (Monday date) or 404. `require_athlete`
POST /api/jobs/refresh-wellness         — re-sync today's wellness (Dramatiq, fire-and-forget). 60 s per-user cooldown → 429. `require_athlete`
POST /api/auth/verify-code              — verify one-time code → JWT
POST /api/auth/telegram-widget          — Telegram Login Widget callback (HMAC-SHA256, `auth_date` < 24h) → JWT; creates a `viewer` for a new user
GET  /api/auth/telegram-widget-config   — bot username for the Login Widget (public)
POST /api/auth/demo                     — passwordless demo mint (gated by DEMO_ENABLED, 24h TTL) → JWT with role=demo (read-only owner data)
GET  /api/auth/me                       — auth status + language + intervals connection + profile (incl. `timezone`, null = server time zone)/goal
GET  /api/auth/mcp-config                — per-user MCP config (rate-limited, audit-logged)
PUT  /api/auth/language                 — update user language (ru/en)
PUT  /api/auth/sports                   — save the sport selection (`swim` / `ride` / `run`, at least one); releases the SportsPicker gate
GET  /api/auth/avatar                   — cached Telegram avatar of the session user; 404 for demo
GET  /api/athlete/goals                 — active future race goals, nearest first
GET  /api/athlete/measured-thresholds   — our own DFA a1 ramp-test thresholds (HRVT2 per sport), next to the Intervals.icu-synced ones in Settings
PATCH /api/athlete/profile              — update the local profile overlay (`age`). `require_athlete`
PATCH /api/athlete/goal/{goal_id}        — update local-only overlay (ctl_target, per_sport_targets); sentinel-partial
POST /api/account/delete-data           — erase the athlete's data: revokes Intervals.icu access and clears the personal fields at once, rows and files go in `actor_delete_user_data` 60 s later. Until that is done `/auth/init` answers 409. Demo → 403. Table lists: `data/account_deletion.py`
POST /api/intervals/auth/init            — initiate OAuth (authenticated XHR) → {authorize_url}
GET  /api/intervals/auth/callback        — OAuth callback: code → token → DB → redirect
POST /api/intervals/auth/disconnect      — revoke access in Intervals.icu (`DELETE /disconnect-app`, 10 s cap) + clear OAuth tokens; `intervals_disconnected=false` → athlete must disconnect in Intervals.icu
POST /api/intervals/webhook              — Intervals.icu push webhooks: secret verification, DTO parsing, Sentry monitoring. 10/10 event types researched (see docs/INTERVALS_WEBHOOKS_RESEARCH.md)
GET  /api/auth/backfill-status           — cursor-based progress of the OAuth bootstrap backfill (status/cursor_dt/progress_pct/chunks_done), tenant-scoped. `last_error` is sanitized to an allowlist (EMPTY_INTERVALS / watchdog_exhausted / OAuth revoked / internal)
POST /api/auth/retry-backfill            — manual re-run of OAuth bootstrap. Dual cooldown: 7d after completed+data, 1h after EMPTY_INTERVALS, immediate for failed; plus 1h per-user anti-spam rate limit. 409 if already running, 429 with Retry-After on cooldown/rate-limit
GET  /api/changelog/latest               — latest weekly Discussion (`{url, title, published_at}` or 404). 1h in-process cache (200 + 404). 503+`Retry-After:300` on GitHub-side failure. `require_viewer` (demo can read). See `docs/WEEKLY_CHANGELOG_SPEC.md`
GET  /widget.json                        — public, no auth: owner's load, week target/forecast, 7-day recap, training strain, 28-day polarization (run, ride), plan for the iPhone widget. 5-min in-process cache. 404 if `WIDGET_ENABLED=false`, 503 (not cached) without an owner or yesterday's CTL/ATL
GET  /health
POST /telegram/webhook                  — webhook mode only
POST /mcp                               — MCP (Streamable HTTP, Bearer auth)
GET  /static/exercises/{id}.html        — generated exercise card HTML (StaticFiles)
GET  /static/workouts/{date}-{slug}.html — generated workout HTML (StaticFiles)
```

**Dashboard API** (real per-user, in `api/routers/dashboard.py`): `/api/training-load`, `/api/activities`, `/api/recovery-trend`, `/api/goal` (`{has_goal: false}` when no active race; React hides the Goal tab in that case). `/api/activities` drops sports that don't normalize to Swim/Ride/Run (yoga, hike, weights → not on the chart and excluded from week TSS).

**Auth:** Two methods in `Authorization` header — Telegram initData (HMAC-SHA256, 15-min freshness) or `Bearer <jwt>`. Demo mode: `POST /api/auth/demo` (public passwordless mint, gated by `DEMO_ENABLED`, per-IP rate limit, 24h TTL) → JWT with `purpose=demo` claim, resolved to owner's User with virtual `role="demo"` (read-only, mutation endpoints blocked via `require_athlete`). Resolves to `User` object via `get_current_user()`. Dependencies: `require_viewer` (any authenticated user), `require_athlete` (active + athlete_id, blocks demo), `require_owner`. `get_data_user_id(user)` always returns `user.id`. API DTOs centralized in `api/dto.py`.

**iPhone widget** (`GET /widget.json`, `api/routers/widget.py` + `data/widget_service.py`): weekly CTL targets come only from a hand-edited file on the `static_data` volume, `/app/static/widget/plan.json` (`goal`, `shares`, `weeks[]` with `sunday` + `ctl` / `ride` / `run` / `swim`). The file survives a deploy, is returned as is in `plan`, and is also public at `/static/widget/plan.json`. `WIDGET_ENABLED=false` closes only the route: to hide the plan too, delete the file. To add or replace it:

```bash
python3 -m json.tool plan.json > /dev/null   # a broken file gives plan: null and tss_per_day: null
docker exec src-api-1 mkdir -p /app/static/widget
docker cp plan.json src-api-1:/app/static/widget/plan.json
curl https://bot.endurai.me/widget.json       # the change is visible within 5 minutes
```

---

## Webapp (`webapp/`) — React SPA

React 18 + TypeScript + Vite 8 + React Router v7 + Tailwind CSS v3 + inline SVG charts + React Context. Light theme, Inter font, mobile-first, Telegram Mini App compatible.

**Routes** (`webapp/src/App.tsx`): `/` → `/wellness` for authenticated users, Landing for guests. `/wellness` (home) with detail screens `/wellness/{recovery,sleep,body,load,strain,history}` and `/wellness/:metric`; `/calendar` (week plan + activities), `/workout/:id`, `/activity/:id`; `/trends` (tabs Goal / Load / Recap: no Goal without an active race, no Recap for demo), `/trends/endurance`; `/weekly`, `/weekly/:weekStart`; `/coach`; `/settings`, `/settings/personal/edit`; `/login`; `/privacy` (public privacy policy). Legacy redirects: `/plan` and `/activities` → `/calendar`, `/dashboard` → `/trends`, `/report` → `/wellness`, `/wellness/endurance` → `/trends/endurance`. Data refresh is automatic via cron + Intervals.icu webhooks; the Wellness page also has a manual refresh button (`POST /api/jobs/refresh-wellness`).

**Auth:** `AuthProvider` (React Context): Telegram initData → JWT fallback → anonymous. `useAuth()` hook. Desktop: `/web` → 6-digit code → JWT. **Global auth gate** in `App.tsx`: fetches `/api/auth/me` on login, checks `intervals.athlete_id`. If missing → all data routes render `<OnboardingPrompt />` (issue #185). Settings and Login always accessible for OAuth onboarding.

**i18n:** `react-i18next` with `ru.json` / `en.json`. Backend sends localized strings for wellness verdicts (`_cv_verdict`, `_swc_verdict`, `_format_sleep_duration`) and recovery categories (`get_category_display`, `get_recommendation_text`) based on `user.language`. Frontend `StatusBadge` uses i18n keys.

**Build:** Dev: `cd webapp && npm run dev` (:5173, proxies /api → :8000). Prod: Docker multi-stage Node 20 → Python 3.12.

---

## CLI (`cli.py`)

```bash
python -m cli shell                                              # interactive Python shell with app context
python -m cli sync-settings <user_id>                            # sync athlete settings & goals from Intervals.icu
python -m cli sync-wellness <user_id> [period]                   # force re-sync wellness + HRV/RHR/recovery day by day
python -m cli broadcast-migration [--dry-run]                    # notify active athletes about bot migration (one-time)
python -m cli sync-activities <user_id> [period] [--force]       # force re-sync activities day by day
python -m cli prune-deleted-activities [--user-id N] [--days 90] [--apply]  # activities that are gone from the Intervals.icu list but still stored (#519, #554); lists only without --apply; the window ends today, raise --days for an old period; without --user-id only active athletes, an inactive one needs --user-id; run it without --apply one time each month (#585): a row dated after 2026-12-24 means that a scheduled check is necessary, decision 26 in PER_SPORT_LOAD_SPEC.md
python -m cli recalc-sport-load [--user-id N] [--days N] [--dry-run]  # per-sport CTL/ATL from stored activities up to today, no API requests (#486); default: all users, from the first activity
python -m cli sync-training-log <user_id> [period]               # recalculate training log from existing activities
python -m cli import-garmin <user_id> <source> [--types] [--period] [--force] [--dry-run]  # import Garmin GDPR export
python -m cli backfill-races <user_id> [period]                  # create Race records for historical race activities
python -m cli bootstrap-sync <user_id> [--period 365] [--force]  # chunk-recursive OAuth bootstrap backfill (wellness + activities)
python -m cli reprocess-ramp-test <user_id> <activity_id> [--push]  # back-fill hrvt2_pace (Run) / hrvt2_power (Ride) on one ramp test (post v2c3d4e5f6a7 / w3d4e5f6a7b8)
python -m cli publish-changelog [--force]                        # manually trigger the weekly changelog (idempotent by week; --force overrides)
python -m cli backfill-endurance-scores [--user-id N] [--days 365] [--force] [--dry-run]  # daily ES snapshots, default all active × 365d (docs/ENDURANCE_SCORE_SPEC.md §7.3). Phase 2 ✅
```

### `publish-changelog`

Manual trigger for the weekly changelog publisher (`docs/WEEKLY_CHANGELOG_SPEC.md`). Same code path as the Sun 15:00 cron — fetches merged PRs from the last 7 days, runs the pre-filter, asks Claude for a 3-7-bullet summary, publishes a GitHub Discussion in `Announcements`.

Idempotent by week: if a Discussion was created within the last 7 days 12 hours (the padded window — see spec §13), the actor returns `skipped_already_published` and does NOT publish a duplicate. So a Wed manual trigger naturally blocks the next Sun cron from double-posting.

`--force` skips the idempotency check — use only when you really want a second digest in the same week (e.g., a major mid-week feature launch). Cron always runs without `--force`.

```bash
# Smoke test on prod after deploy: publishes a real Discussion
docker compose run --rm api python -m cli publish-changelog
```

### `reprocess-ramp-test`

Re-runs `detect_hrv_thresholds` on a stored ramp test's `dfa_timeseries` to populate the HRVT2-derived columns: `activity_hrv.hrvt2_pace` (Run, added by migration `v2c3d4e5f6a7`, 2026-05-08) and `activity_hrv.hrvt2_power` (Ride, added by `w3d4e5f6a7b8`, 2026-05-08; both NULL on pre-migration rows). Patches **only** the HRVT2-derived fields — other threshold fields (HRVT1/2 HR, R², confidence) stay untouched, since re-running the detector can produce slightly different float-rounded values that we don't want to perturb.

With `--push`, also dispatches `actor_update_zones` after patching so the drift detector picks up the freshly-populated HRVT2 fields and pushes the corrected `lthr` + `threshold_pace` (Run) or `ftp` (Ride) to Intervals.icu in one shot. The user gets a Telegram «✅ Зоны обновлены» notification.

Refuses `--push` if the activity is **not** the latest valid ramp for its sport — drift detector reads `LIMIT 1 ORDER BY date DESC`, so pushing a back-filled older activity has no effect on the next dispatch and would mislead the user.

Idempotent — repeated runs overwrite the same recomputed values.

```bash
# Dry-run: just back-fill hrvt2_pace / hrvt2_power
docker compose exec api python -m cli reprocess-ramp-test 1 i146377549

# Full path: patch + push to Intervals.icu + notify the user
docker compose exec api python -m cli reprocess-ramp-test 1 i146377549 --push
```

### Period formats for `sync-wellness` and `sync-activities`

| Format                    | Example                  | Result                         |
| ------------------------- | ------------------------ | ------------------------------ |
| (none)                    | `sync-activities 2`      | Last 180 days                  |
| Quarter                   | `sync-activities 2 2025Q4`| 2025-10-01 → 2025-12-31      |
| Month                     | `sync-activities 2 2025-11`| 2025-11-01 → 2025-11-30     |
| Date range                | `sync-activities 2 2025-01-01:2025-03-31` | Explicit range |

All sync commands dispatch dramatiq tasks with 20s delay between days. Requires a running worker (`dramatiq tasks.actors --queues default`) and Redis.

---

## Database Migrations (Alembic)

```bash
# Apply all pending migrations
alembic upgrade head

# Create a new migration (auto-detect model changes)
alembic revision --autogenerate -m "description"

# Show current revision
alembic current

# Show migration history
alembic history

# In Docker
docker compose run --rm api alembic upgrade head
```

Migrations run automatically on deploy via the `migrate` service in `docker-compose.yml`.

---

## Onboarding a New User

### Automatic OAuth onboarding (default path — public users)

1. User sends `/start` to the bot → `User` row created with `role=viewer`, no `athlete_id`.
2. `/start` returns a WebApp button "🔗 Подключить Intervals.icu" → opens `/settings` page.
3. User taps "Connect Intervals.icu" → frontend XHR `POST /api/intervals/auth/init` → redirect to Intervals.icu consent.
4. OAuth callback (`GET /api/intervals/auth/callback`): stores OAuth token, promotes viewer → athlete, generates `mcp_token`, then **auto-dispatches**:
   - **Fast-path (<2s, non-blocking):** `actor_sync_athlete_settings` + `actor_sync_athlete_goals` + `actor_user_wellness(today)` + `actor_fetch_user_activities(today, today)` + `actor_user_scheduled_workouts` + Telegram start notification. Webapp shows non-empty state within ~30s.
   - **Slow-path:** `actor_bootstrap_step(cursor_dt=oldest, period_days=365)` — chunk-recursive backfill of 1 year of wellness + activities. Chunks of 30 days, ~3-5 min wall-clock. Progress visible via `GET /api/auth/backfill-status` (polls every 5s when `status='running'`). Telegram sends completion notification with final counts after +60s delay (allows last chunk's wellness fan-out to drain).
5. State lives in `user_backfill_state` (1 row/user, cursor-based: `oldest_dt`/`newest_dt`/`cursor_dt`/`chunks_done`/`status`). Idempotency: 7-day cooldown on `completed`, 1-hour cooldown on empty-import (`last_error='EMPTY_INTERVALS'`). See `docs/OAUTH_BOOTSTRAP_SYNC_SPEC.md`.
6. **Post-onboarding nudge** — 24-48h after `finished_at`, `scheduler_onboarding_hey_job` (hourly 09:00–21:00 in `settings.TIMEZONE`) sends a friendly «hey, you can chat» Telegram message via `actor_send_onboarding_hey`. Idempotent via `user_backfill_state.hey_message` timestamp + `RETURNING`-guarded mark-first. `start()` (`--force` retry) resets `hey_message` to NULL — combined with the `status='completed'` filter, a re-run only re-nudges after the new bootstrap finishes. Issue #258.

### Manual CLI onboarding (legacy / admin path)

Used for existing athletes migrated from api-key, or to pre-seed an account before user connects.

#### Step 1: User sends /start to the bot

The bot creates a `User` row with `role=viewer`, no `athlete_id`.

#### Step 2: Owner configures user credentials via shell

```bash
python -m cli shell
```

```python
from data.db import User
from data.db.common import get_sync_session

with get_sync_session() as s:
    user = s.get(User, 2)  # user_id
    user.role = "athlete"
    user.athlete_id = "i543070"       # Intervals.icu athlete ID
    # OAuth-only: drive the athlete through /api/intervals/auth/init from the
    # webapp Settings page — that writes intervals_access_token_encrypted +
    # intervals_oauth_scope. There is no plaintext set-api-key path anymore.
    user.mcp_token = "generated-token"
    user.age = 30
    user.sports = ["swim", "ride", "run"]   # subset of {"swim","ride","run"}; null=picker on next webapp open
    s.commit()
```

#### Step 3: Sync athlete settings from Intervals.icu

```bash
python -m cli sync-settings 2
```

Pulls sport-specific thresholds (LTHR, FTP, max HR, threshold pace) and race goals (RACE_A/B/C events) from Intervals.icu into `athlete_settings` and `athlete_goals` tables.

#### Step 4: Sync historical data

```bash
python -m cli sync-wellness 2               # 1. wellness + training log POST
python -m cli sync-activities 2             # 2. activities + training log PRE/ACTUAL
```

For each day: fetches wellness data (HRV, CTL, sleep) and activities from Intervals.icu, computes HRV/RHR baselines, Banister/ESS, recovery scores, and syncs activity details.

#### Step 5 (optional): Set CTL targets for goals via shell

#### Quick onboard (alternative to Steps 3-4)

```bash
python -m bot.cli onboard <user_id> --days 180
```

### Re-run the automatic OAuth bootstrap manually

For existing athletes whose row in `user_backfill_state` is stale or failed:

```bash
python -m cli bootstrap-sync <user_id> [--period 365] [--force]
```

`--force` resets the state row (cursor → oldest, status → running) so the actor's `status != 'running'` guard fires on a fresh row. Without `--force` and an existing `completed` row, the actor short-circuits with a log line.

Runs sequentially: sync wellness → sync activities → sync details → sync workouts.

---

## Leaked keys

Intervals.icu API Terms §8.3: report a leak that concerns their API to support@intervals.icu without delay, within 24 hours where possible. Say what leaked, when, and which athletes are affected.

Replace the leaked value in `/opt/triatlon-bot/.env.triathlon` on the server, then run the Deploy workflow again: it copies the file and recreates the containers.

| Key | Where to replace it | What breaks |
| --- | --- | --- |
| `INTERVALS_OAUTH_CLIENT_SECRET` | Intervals.icu → Settings → Apps → Manage App | New connections fail until the deploy |
| `INTERVALS_WEBHOOK_SECRET` | The same page, Webhook Secret | Webhooks that arrive before both sides match are lost (see below) |
| `FIELD_ENCRYPTION_KEY` | Generate a new Fernet key | Stored Intervals.icu tokens cannot be read. Clear them (below), athletes connect again |
| `TELEGRAM_BOT_TOKEN` | `@BotFather` → `/revoke` | The bot is silent until the deploy. Web sessions end if `JWT_SECRET` is empty |
| `JWT_SECRET` | Generate a random string | All web sessions end |
| `ANTHROPIC_API_KEY` | Claude Console → API keys | Reports and chat fail until the deploy |
| `MCP_AUTH_TOKEN` | Generate a random string | Clients that use the global token |
| `GITHUB_TOKEN` | GitHub → Settings → Developer settings | Issue creation, weekly changelog |

Before you change the Webhook Secret in Intervals.icu, stop the `api` container. If the secrets do not match, we drop the event but answer 200, so Intervals.icu does not send it again. If `api` is stopped, the answer is an error and Intervals.icu repeats the event later.

Server logs count as a leak too. `api` logs written before #562 hold every webhook body in full, with `INTERVALS_WEBHOOK_SECRET` and wellness data inside. The normal lines of later `api` logs hold no secret and no health values. They hold the names of the fields, the day of a wellness record, `user_id`, `athlete_id`, activity IDs, the time of the event and the OAuth scope. The error lines of the webhook (`api`) and of a failed actor (`worker`) hold the class of the error, the stack, the field paths of a validation error and the SQLSTATE of a database error, but no exception text and no actor arguments (#572, `log_redaction.py`). If `SENTRY_DSN` is set, the full text goes to Sentry, after the scrubber. An actor that catches an error and logs it itself still writes the exception text, which can hold wellness data. Error lines written before #572 can hold wellness data too, and the `worker` lines also hold the actor arguments.

If the database leaked, or `FIELD_ENCRYPTION_KEY` did, revoke the per-user keys too. Both statements affect every user:

```sql
UPDATE users SET intervals_access_token_encrypted = NULL;  -- every athlete connects Intervals.icu again
UPDATE users SET mcp_token = encode(sha256(gen_random_uuid()::text::bytea), 'hex') WHERE mcp_token IS NOT NULL;  -- personal MCP clients need the new token
```

---

## Docker

```bash
docker compose up -d db                  # PostgreSQL only
docker compose up -d                     # all (includes React build, bot via webhook in api)
docker compose run --rm api python -m cli sync-settings 2   # CLI in Docker
docker compose run --rm api python -m cli sync-wellness 2   # CLI in Docker
docker compose run --rm api python -m cli sync-activities 2     # CLI in Docker
```

Multi-stage build: Node 20 → React SPA, Python 3.12 → serves built assets. No Node in final image.
