# Triathlon AI Agent — Project Specification

> Architecture, stack, structure, and business logic.

---

## What We're Building

Personal AI agent for a triathlete: syncs wellness/HRV/training from Intervals.icu, evaluates recovery and planned workouts, sends morning reports via Telegram Bot, exposes data via MCP server, and provides an interactive dashboard via Telegram Mini App.

---

## Tech Stack

| Component         | Technology                                                            |
| ----------------- | --------------------------------------------------------------------- |
| Language          | Python 3.12+                                                          |
| Package Manager   | Poetry                                                                |
| Data Source       | Intervals.icu API                                                     |
| AI Analysis       | Anthropic Claude API (`claude-sonnet-5-6`)                            |
| Telegram Bot      | `python-telegram-bot` v21+                                            |
| Scheduler         | `APScheduler`                                                         |
| Database          | PostgreSQL 16 + `SQLAlchemy` (async) + Alembic                        |
| API Server        | `FastAPI` + `uvicorn`                                                 |
| Mini App Frontend | React 18 + TypeScript + Vite + Tailwind CSS + inline SVG charts       |
| Backend Hosting   | Docker Compose on VPS                                                 |
| Error Monitoring  | Sentry (`sentry-sdk[fastapi,dramatiq]`)                               |
| Config            | `pydantic-settings` + `.env`                                          |

---

## Project Structure

```
triathlon-agent/
├── config.py / sentry_config.py / cli.py
├── bot/          # Telegram bot: main.py (app builder, handler registration), handlers/ (one module per area), agent.py (ClaudeAgent), tools.py (MCPClient), prompts.py, scheduler.py
├── tasks/        # Dramatiq actors: broker.py, actors/ (wellness, activities, training_log, reports, workout)
├── data/         # Domain: metrics.py, hrv_activity.py, workout_adapter.py, ramp_tests.py, crypto.py
│   ├── intervals/  # Intervals.icu client + DTOs
│   ├── garmin/     # Garmin GDPR parser + importer
│   └── db/         # SQLAlchemy ORM (@dual sync/async), all models, decorators
├── api/          # FastAPI: server.py, auth.py, deps.py, routers/ (wellness, activities, workouts, jobs, auth)
├── mcp_server/   # 54 MCP tools + 3 resources, context.py (user_id contextvars), sentry.py
├── webapp/       # React 18 SPA (Vite + TypeScript + Tailwind)
├── migrations/ / templates/ / static/ / locale/ / docs/ / tests/
```

---

## Database Schema

40 tables. Full column specs in `data/db/`. Key tables:

**Core:** `users` (multi-tenant, chat_id, role, mcp_token, is_active, last_donation_at, `last_action_at` — bumped by every authenticated Telegram/webapp interaction, drives the daily `User.deactivate_stale(30)` cron that flips dormant accounts to `is_active=False` to stop morning-report token spend, `timezone` — IANA name from the Intervals.icu profile, NULL = `settings.TIMEZONE` — + Intervals.icu OAuth: `intervals_access_token_encrypted` / `intervals_oauth_scope` (kept across revoke for future scope-validation UX) — see `api/routers/intervals/oauth.py`; `data_erasure_requested_at` — open data-deletion request, blocks Intervals.icu reconnect until `actor_delete_user_data` clears it), `athlete_settings` (per-sport thresholds + `load_order` — which load Intervals.icu prefers as the TSS), `athlete_goals` (race goals + CTL targets), `wellness` (daily Intervals.icu data + recovery score + AI recommendations).

**Analysis:** `hrv_analysis` (dual-algorithm baselines), `rhr_analysis` (RHR baselines, inverted), `activity_details` (zones, intervals, EF, decoupling), `activity_hrv` (DFA a1, Ra/Da), `activity_weather` (per-activity weather snapshot), `pa_baseline` (14d rolling), `fitness_projection` (CTL/ATL/rampRate decay curve from `FITNESS_UPDATED` webhook, dates can be future), `activity_achievements` (per-activity PRs from `ACTIVITY_ACHIEVEMENTS` webhook — power PRs / FTP changes / future milestone types; raw payload preserved in `extra` JSON; UNIQUE on user+activity+achievement_id), `endurance_scores` (daily 0..8000 composite endurance score per `docs/ENDURANCE_SCORE_SPEC.md` — `vo2max_composite` Numeric(5,1) + components JSONB with per_sport+badge; UNIQUE(user_id, snapshot_date) for idempotent multi-fire from Level-1 hooks + Level-2 cron; ON CONFLICT DO UPDATE; populated by `actor_snapshot_endurance_scores`).

**Training:** `scheduled_workouts` (incl. `icu_intensity` — 0-100 percent, NOT 0-1; `icu_training_load` — TSS-equivalent; both top-level on Intervals event, `workout_doc.strain_score` is always null for planned. `distance` in METERS native — divided by 1000 in API responses), `activities` (incl. `source`/`device_name`, `is_race`/`sub_type`/`rpe` — Borg CR-10 1-10 with `CHECK` constraint, `power_load`/`hr_load`/`pace_load` + `hr_load_type`/`pace_load_type` — the TSS source is derived from them by `data/utils.py:training_load_source`), `ai_workouts`, `training_log` (pre/actual/post + compliance + `race_id` FK; one row per activity — partial UNIQUE on `(user_id, actual_activity_id)`, one row with a plan source per planned workout — `actor_fill_training_log`), `exercise_cards`, `workout_cards`, `races` (name, distance, finish/goal time, placement, surface/weather, RPE, notes, race-day CTL/ATL/TSB/HRV/recovery snapshot, `carbs_consumed_g` for fueling-compliance metric).

**Race execution plans (PR1+PR2+PR3, see `docs/RACE_PLAN_SPEC.md`):** `race_plans` (per-goal AI-generated execution plan in JSONB — warmup / per-leg pacing corridors / fueling / contingencies / `confidence_tier` / `regen_count_today` / `pushed_for_race_date`; partial UNIQUE on `(goal_id, UTC day)` — idempotent same-day generation; `ondelete='SET NULL'` on `goal_id` + inline `payload.race` block as goal snapshot), `race_plan_compliance` (per-leg post-race metrics: HR-corridor / pace-power-band / fueling compliance — Phase 3 schema, writer-stub via `data/race_plan_compliance_service.py:compute_compliance`).

**Tracking:** `mood_checkins` (1-5 scales), `iqos_daily`, `api_usage_daily`, `chat_turns` (one row per chat exchange, written by `ClaudeAgent.chat` for offline analysis; the app reads only the last exchanges, as the chat history — `ChatTurn.get_recent`: `source` `text`/`photo`/`workout_dialog` typed by the athlete and `workout`/`adapt` built by a handler, `user_text`, `bot_text`, `tool_calls` JSONB with names + inputs and no results, `tool_groups`, `prompt_hash`, `stop_reason`, `latency_ms`, tokens, `error`; no retention limit, erased by the data deletion request), `wellness_log` (history of the night fields of a `wellness` row, never read by the app: `event='update'` for each change from `actor_user_wellness`, `event='report'` when the morning report takes the row, `event='inactive'` for the webhook record of an inactive athlete, who gets no `wellness` row; for #580 and #586), `star_transactions` (Telegram Stars donation ledger, `UNIQUE(charge_id)` for webhook idempotency, `refunded_at` nullable), `user_backfill_state` (1 row/user, cursor-based bootstrap progress: `oldest_dt`/`newest_dt`/`cursor_dt`/`chunks_done`/`status`+`last_error` + `hey_message` (datetime?) — post-onboarding nudge timestamp, see `docs/OAUTH_BOOTSTRAP_SYNC_SPEC.md`), `user_facts` (long-term memory: free-text traits per `topic` with `fact_language` (BCP-47), `source` (`tool`/`extractor`/`user`), `expires_at`, and soft-delete `deactivated_at`+`deactivated_reason` (`user_request`/`topic_cap`/`hard_cap`/`expired`/`contradicted`) — see `docs/USER_CONTEXT_SPEC.md`), `weekly_reports` (Sun 19:00 cron output: per-`(user_id, week_start)` markdown archive served by `/api/weekly-reports` history; UNIQUE `(user_id, week_start)` makes upsert idempotent under cron-coalesce / manual rerun).

**Garmin (9 tables):** `garmin_sleep`, `garmin_daily_summary`, `garmin_training_readiness`, `garmin_health_status`, `garmin_training_load`, `garmin_fitness_metrics`, `garmin_race_predictions`, `garmin_bio_metrics`, `garmin_abnormal_hr_events`.

---

## Implementation Status

All core modules done. Multi-tenant Phase 1.3, Intervals.icu OAuth Phase 2, OAuth bootstrap backfill, Webhook data capture, User-memory facts Phase 1, ATP Phase 3, race execution plans, weekly changelog + report archive, HumanGo workout enrichment, **Endurance Score Phase 1+2** (composite 0..8000 metric across all sports, daily snapshots, period-filtered trend, milestone badges with cooldown — drift −2% vs Garmin), **Public demo access** (passwordless `POST /api/auth/demo` gated by `DEMO_ENABLED`, 24h tokens + instant kill switch at verification, `is_demo()` predicate in `api/deps.py`, AI free-text stubbed for demo (`demo_stub`) with hand-written English samples on the frontend — see `docs/DEMO_PUBLIC_ACCESS_SPEC.md`) — all live.

> **`docs/IMPLEMENTATION_STATUS.md`** — feature-by-feature changelog with rationale, schemas, migration IDs, tests, and deviations. Read it for any «when / why / how» context on what's already shipped. **This file (`CLAUDE.md`) is for architecture / stack / business rules / operational pointers only — not a changelog.**

**Active pending** (see `## Next Steps` below for triggers): user-memory Phase 2 extractor; race-plan PR4 + Phase 3 actor/dashboards; DFA H1+H2 (sigmoid + per-step averaging); HumanGo backfill CLI; Multi-Tenant Phase 2 + 3 — deferred с audit + punch-list в `docs/MULTI_TENANT_SECURITY_SPEC.md` §9.

**Key patterns:** ORM uses `@dual` (auto sync/async dispatch), `@with_session`/`@with_sync_session`. `AthleteSettings.get_thresholds()` + `AthleteGoal.get_goal_dto()`. MCP tools use `get_current_user_id()` from contextvars. Sentry with `@sentry_tool` for MCP. Bot decorators: `@athlete_required` (needs `athlete_id`), `@user_required` (any existing user, `athlete_id` not needed — for `/lang`, `/silent`, `/donate`); both reactivate a dormant `is_active=False` user. API DTOs in `api/dto.py`.

---

## Environment Variables (.env)

See `.env.example` for full list. Key vars: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME` (for Login Widget), `TELEGRAM_WEBHOOK_URL` (empty=polling), `ANTHROPIC_API_KEY`, `DATABASE_URL`, `REDIS_URL`, `API_BASE_URL` (single URL for API + webapp + static + CORS origin), `INTERVALS_OAUTH_CLIENT_ID`/`INTERVALS_OAUTH_CLIENT_SECRET`/`INTERVALS_OAUTH_REDIRECT_URI` (per-user OAuth), `INTERVALS_WEBHOOK_SECRET` (shared secret for webhook verification), `TIMEZONE=Europe/Belgrade`, `MCP_AUTH_TOKEN`, `FIELD_ENCRYPTION_KEY` (Fernet), `DEMO_ENABLED` (public passwordless read-only demo, 24h tokens, false=disabled), `WIDGET_ENABLED` (public no-auth `GET /widget.json` with owner aggregates, false=404), `SENTRY_DSN` (empty=disabled).

**Telegram Login Widget setup** (one-time, for web login): in `@BotFather` run `/setdomain` → choose your bot → enter `bot.endurai.me` (no protocol, no path). Widget will only render on that domain. Set `TELEGRAM_BOT_USERNAME` in `.env` to the bot username (without `@`). See `api/auth.py:verify_telegram_widget_auth` for the HMAC-SHA256 verification logic (`docs/MULTI_TENANT_SECURITY_SPEC.md` threat T3 scope).

---

## Business Rules & Thresholds

> Full implementations in `data/metrics.py`.

**CTL/ATL/TSB** — Overall values from Intervals.icu API (τ_CTL=42d, τ_ATL=7d). NOT recalculated. Thresholds calibrated for Intervals.icu, not TrainingPeaks.
**Per-sport CTL/ATL** (`wellness.sport_info[].ctl/.atl`) — calculated by us from the stored Swim/Ride/Run activities (Intervals.icu has no such values). Strava and other sports are not included, so the sum can be below the overall CTL. The only writer is `actor_recalc_sport_load(user, from_dt)`: code that adds, changes or deletes an activity sends it from the activity's day, and it recalculates up to today. See `docs/PER_SPORT_LOAD_SPEC.md`.
TSB zones (5-band, mirrors frontend `LoadDetail.tsx::TSB_ZONES`): `<−30 risk (high risk) | −30..−10 optimal (productive) | −10..+5 gray | +5..+25 fresh | ≥+25 transition`. Source of truth lives on the frontend; `data/utils.py:tsb_zone` returns the same five ids (`risk`/`optimal`/`gray`/`fresh`/`transition`). Only the «risk» zone produces a user-facing warning; the other four are informational. Reversal of the 2026-05-17 conform-to-4-zones decision — see `docs/WEBAPP_HALO_REDESIGN_SPEC.md` Decisions log 2026-05-23.

**HRV — Flatt & Esco** baseline (3-day-smoothed RMSSD vs 7-day baseline, asymmetric bounds −1/+0.5 SD). The baseline window is shifted by the smoothing length (`history[-(7+smooth):-smooth]`) so today's noise doesn't leak into the comparator. DTO exposes `rmssd_today_smoothed` for status explanations — raw `today` in `rmssd_7d` may sit in-band while the smoothed value drifts. Status: green (full load) / yellow (monitor) / red (reduce) / insufficient_data (<14 days). The AIEndurance algorithm was retired in #307 — historical `algorithm='ai_endurance'` rows in `hrv_analysis` are preserved but never read; `algorithm` column kept in PK so the schema stays addressable.

**RHR** — Inverted vs HRV: elevated RHR = red. 3-day-smoothed RHR vs 30-day baseline (also shifted by the smoothing length), ±0.5 SD. DTO exposes `rhr_today_smoothed` alongside raw `rhr_today` so dashboards can show "smoothed 62 (raw 70)" when classifying.

**Recovery Score (0-100)** — Weights: RMSSD 35%, Banister 25%, RHR 20%, Sleep 20%. Without a Banister value or a sleep score, the other weights are renormalised (`data/metrics.py:recovery_score_weights`).
Categories: excellent >85, good 70-85, moderate 40-70, low <40.
Recommendations: zone2_ok / zone1_long / zone1_short / skip.

**Cardiac Drift (Decoupling)** — Pa:Hr from Intervals.icu, not recalculated.
Filter: `is_valid_for_decoupling()` — VI <= 1.10, >70% Z1+Z2, bike >= 60min / run >= 45min, swim excluded.
Traffic light: green (<5%) / yellow (5-10%) / red (>10%). Uses abs() for negative drift.
Trend: last-5 median via `get_efficiency_trend(strict_filter=True)`. Theory: `docs/knowledge/decoupling.md`.

**HR / Power / Pace Zones** — synced from Intervals.icu sport-settings into `athlete_settings.{hr,power,pace}_zones` (source of truth). Zone count varies per user (typically 5-7 zones). **Units contract** (see `data/db/athlete.py:33`): `hr_zones` are absolute bpm (N bounds = N zones, the last bound is the max HR), `power_zones` are **%FTP** (not watts — Intervals stores them pre-normalized), `pace_zones` are %threshold where 100.0 = threshold. Top zone opens upward, often stored with a `999` sentinel.

Three consumers read these zones. The heart rate fallbacks are shared: `FRIEL_RUN_HR_ZONES` and `FALLBACK_BIKE_HR_ZONES` in `data/utils.py`.
- **`get_zones` MCP tool** (`mcp_server/tools/zones.py`) — sport-tagged response (`hr_zones_bike` / `hr_zones_run` / `hr_zones_swim`, `power_zones_bike` / `power_zones_run`, `pace_zones_run` / `pace_zones_swim`). Power and pace zone objects carry **dual units**: raw `min_pct/max_pct` (the values stored in DB) **and** absolute `min_w/max_w` (or `min_sec_per_km`/`min_sec_per_100m`). Sentinel boundary `999` collapses to «no upper bound». Fallbacks: Run 7-zone Z1 0-84%…Z7 106%+, Bike 5-zone Z1 0-68%…Z5 105-120%.
- **`render_athlete_block` / `get_static_system_prompt`** (`bot/prompts.py`) — chat system prompt is assembled in two cache segments: `_STATIC_PROMPT_CHAT` (invariant) + `render_athlete_block(user)` (per-user, includes `{zones_block}`). `_zones_block` writes the athlete's own Run/Ride/Swim boundaries so workout generation uses real zones rather than a hardcoded model. Treats `power_zones` / `pace_zones` as percentages directly (no dual-unit transform — Claude works fine with %). Fallbacks: Run Z1 0-84%…Z7 106%+ (`FRIEL_RUN_HR_ZONES`), Bike HR (`FALLBACK_BIKE_HR_ZONES`) Z1 0-68%…Z5 105-120%, Ride power `_FALLBACK_RIDE_POWER_PCT` Z1 0-55%…Z5 105-120%. Each rendered branch always emits a concrete Example Z2 JSON step so Claude never invents the target shape.
- **Adaptation check of the morning report** (`data/workout_adapter.py:estimate_step_zone`) — the zone of a planned step by the middle of its target. Heart rate uses the synced zones, then the shared fallback (Run and Ride only). Power uses its own 5-zone %FTP table. The day limit 5 means «no limit».

---

## AI Architecture

### MCP as Unified Data Layer

All AI tool calls go through MCP server via HTTP — no direct DB access from AI code.

```
Telegram text → ClaudeAgent (bot/agent.py)
  → MCPClient.list_tools() → HTTP /mcp tools/list (Streamable HTTP, SSE)
  → Claude API (claude-sonnet-5-6, tools from MCP)
  → tool_use? → MCPClient.call_tool() → HTTP /mcp tools/call
  → final text → Telegram
```

**ClaudeAgent** (`bot/agent.py`): thin async client. No business logic. Per-user `mcp_token` passed to `MCPClient` per call.

**MCPClient** (`bot/tools.py`): async MCP Streamable HTTP client. Tool list cached at class level. Session per-instance (per-token).

**MCPTool** (`tasks/tools.py`): sync MCP client for dramatiq actors (morning report generation).

### Morning Report (via Dramatiq)

Generated by `actor_compose_user_morning_report` → `MCPTool.generate_morning_report_via_mcp()` → sync Claude API + MCP tool loop → saves `ai_recommendation` to wellness row.

### Telegram Chat

Each message: `agent.chat(text, mcp_token=user.mcp_token)` → Claude + MCP tools → response. Reply context included when replying to a message.

**Short history** (`bot/chat_history.py`): up to 3 exchanges not older than 15 minutes go from `chat_turns` into `messages` before the new message, for every `source`. The inputs of `suggest_workout` / `compose_workout` / `suggest_race` from these exchanges go as a service note in the new user message, so «сделай полегче» has the steps to change. The history goes after the cached system prompt; the automatic breakpoint at the end of `messages` caches it together with the tool results inside one tool loop. `chat_turns.user_text` and the keyword filter get the raw message.

**Distance-based workouts:** `WorkoutStep` supports `distance` (meters) as alternative to `duration` (seconds). Mutually exclusive. `target: "PACE"` set for Swim/Run.

**Intensity target mandate:** `PlannedWorkoutDTO._check_steps_have_targets` rejects any terminal (non-repeat-group) step without `hr` / `power` / `pace`. Garmin/Wahoo watches only alert on the target corridor when a numeric target is present, so text-only steps (`"Z2" label + duration`) are forbidden. **Exceptions:** (1) sport `Other` (yoga, stretching, mobility) skips this validation — watches don't need intensity targets for these activities; (2) terminal step labelled `Rest` / `Recovery` (case+whitespace-insensitive match against `_NO_TARGET_STEP_LABELS`) — Intervals.icu renders these as a real pool-side / between-set pause (flat chart gap); a fake low-Z target would render as «slow swimming» instead. See `docs/WORKOUT_ABSOLUTE_TARGETS_SPEC.md` §14. Per-sport convention: Run → `hr` with `%lthr` units, Ride → `power` with `%ftp`, Swim → `pace` with `%pace`. Use **`start`** (low) + `end` (high) for a corridor — NOT `value` (Intervals' FIT export routes `{value, end}` as «Lap HR / zone-mapped» which Garmin clamps to its own zones; `{start, end}` becomes proper Instant-HR corridor, watch displays exact bpm). Empirically discovered 2026-05-12; see `docs/WORKOUT_ABSOLUTE_TARGETS_SPEC.md` §12 «Attempt 3b». The `suggest_workout` MCP tool docstring and `_STATIC_PROMPT_CHAT` workout-generation section both enforce this contract — the validator is the backstop if the model forgets.

**Native-format description for Intervals UI (2026-05-12):** `PlannedWorkoutDTO.to_intervals_event` now renders the step list into Intervals.icu's structured-workout text grammar and sets it as the event's top-level `description`. Without this the web/mobile UI shows only the workout's name and total duration — steps stay invisible (FIT export to watches always worked via `workout_doc.steps`). The renderer lives in `data/intervals/dto.py` (`_render_native_description`, `_sanitize_label`, etc.) and skips sports in `_NO_TARGET_SPORTS` (currently `Other` — `workout_cards.py` sets its own URL-bearing description for those). Grammar + parser quirks (`m` means minutes, distance must be `mtr`/`km`, `Z\d+` resolves to power zones, leading digits in labels confuse the parser) documented in `docs/INTERVALS_NATIVE_WORKOUT_FORMAT.md`. AI rationale stays in `workout_doc.description` (Garmin Connect surfaces it as the workout note). Backfill of pre-existing events: `scripts/repush_ai_workouts_with_native_desc.py`.

**Strava source filter:** Intervals.icu returns 422 `Cannot read Strava activities via the API` for `source == STRAVA` activities (licensing). `actor_fetch_user_activities` drops them **before** `Activity.save_bulk` so they never enter the DB or trigger downstream pipelines. `ActivityDTO.source` carries `GARMIN_CONNECT` / `OAUTH_CLIENT` / `STRAVA` / etc. from Intervals.icu.

---

## Operations

> Bot commands, API endpoints, webapp routes, CLI, migrations, onboarding, Docker — full reference in **`docs/OPERATIONS.md`**.

**Quick orientation:**

- **Bot commands** (`bot/handlers/`, registered in `bot/main.py:build_application`) — `/start`, `/dashboard`, `/workout`, `/race`, `/web`, `/donate`, `/lang`, `/silent`, `/whoami`, `/health` (owner), `/stick` (owner). Free-form `<text>`/`<photo>` go to AI chat. Decorators: `@athlete_required` vs `@user_required`.
- **API** (`api/routers/`) — `/api/wellness-day`, `/api/scheduled-workouts`, `/api/scheduled-workout/{id}` (single workout + per-sport thresholds for `%`→absolute conversion, drives `/workout/:id` page), `/api/activities-week`, `/api/activity/{id}/details`, `/api/progress`, `/api/polarization`, `/api/taper-plan` (taper-budget overlay on LoadDetail; same envelope as `get_taper_plan` MCP tool via shared `data/taper_service.py`), `/api/race-plan` (GET/POST/inheritable-conditions — see `docs/RACE_PLAN_SPEC.md`), `/api/athlete/goals` (GET, list active future races, `require_viewer`) + `/api/athlete/goal/{id}` (PATCH `ctl_target`/`per_sport_targets`/`sport_type`, `require_athlete`) + `/api/athlete/profile` (PATCH `age`, `require_athlete`), `/api/training-strain`, `/api/account/delete-data` (POST, `require_viewer`, demo 403 — athlete data deletion, table lists in `data/account_deletion.py`), dashboard routes, `/widget.json` (public, no auth, `WIDGET_ENABLED` — iPhone widget, see `docs/OPERATIONS.md`), `/api/auth/*`, `/api/intervals/{auth,webhook}`, `/api/jobs/refresh-wellness`, `/health`, `/mcp`. Auth: Telegram initData or `Bearer <jwt>`; deps `require_viewer` / `require_athlete` / `require_owner`.
- **Webapp** (`webapp/`) — React 18 SPA, routes `/wellness` (home + detail screens), `/calendar`, `/workout/:id` (structured steps + `%`→absolute target conversion), `/activity/:id`, `/trends`, `/weekly`, `/coach`, `/settings`, `/login`, `/privacy` (public); `/plan`, `/activities`, `/dashboard` are redirects (full list in `docs/OPERATIONS.md`). Global auth gate: no `athlete_id` → `<OnboardingPrompt/>`.
- **CLI** (`cli.py`) — `shell`, `sync-{settings,wellness,activities,training-log}`, `import-garmin`, `backfill-races`, `bootstrap-sync`, `broadcast-migration`. Period formats: `2025Q4` / `2025-11` / `2025-01-01:2025-03-31`.
- **Migrations** — `alembic upgrade head`, `alembic revision --autogenerate -m "..."`. Auto-applied on deploy via `migrate` compose service.
- **Onboarding** — default path is automatic OAuth (user `/start` → connect Intervals.icu → fast-path + slow-path bootstrap). Manual CLI path exists for legacy/admin use.
- **Docker** — `docker compose up -d` (full stack); `docker compose run --rm api python -m cli ...` for CLI in container.

**Two-phase mutation flows:** `/workout` and free-form race creation use a **dry-run preview → inline-button confirm** pattern. The handler stores Claude's `tool_use` block from the first call and replays it directly via `MCPClient.call_tool` on confirm — no re-inference, bit-for-bit identical to preview, prevents prompt-injection on the state-mutating step. See `bot/handlers/buttons.py:_PREVIEWABLE_TOOLS` and the relevant section of `docs/OPERATIONS.md`.

---

## Key Implementation Notes

- **Intervals.icu API** — wellness/workouts/activities/goals sync is webhook-driven (`WELLNESS_UPDATED` / `CALENDAR_UPDATED` / `ACTIVITY_UPLOADED` / etc.); the legacy hourly polling crons were retired with api_key auth (migration `a8b9c0d1e2f3`). DFA a1 has no cron: the FIT pipeline starts from the activity webhooks, and `data/utils.py:hrv_analysis_status` names the result or the reason why there is none. Evening report Mon–Sat 19:00 (`misfire_grace_time=3600, coalesce=True` — Sunday slot taken by weekly), weekly report Sunday 19:00 (`misfire_grace_time=7200, coalesce=True`, replaces Sunday evening report — contains the weekly summary + next week's load vs the 4-week background, not a day-by-day plan), **stale-user deactivation daily 04:00 Belgrade** (`misfire_grace_time=7200, coalesce=True` — flips `is_active=False` for users whose `last_action_at` is >30d behind; reversible via `/start`), **lapsed user-facts marking daily 04:15 Belgrade** (`misfire_grace_time=7200, coalesce=True` — `UserFact.expire_lapsed` sets `deactivated_reason='expired'`, audit only), overdue data deletions re-sent every 10 min (`scheduler_resend_data_erasures`), **24h pre-race plan push daily 08:00 Belgrade** (`misfire_grace_time=7200, coalesce=True` — fires when any active goal has `event_date == tomorrow`; idempotent via `payload.pushed_for_race_date`), **weekly changelog publisher Sunday 15:00 Belgrade** (`misfire_grace_time=7200, coalesce=True, max_retries=0` — 4h buffer до weekly report даёт окно поправить Discussion вручную). Misfire grace covers restart/deploy within the cron-tick window — without it APScheduler's default `misfire_grace_time=1` silently drops the user-facing report
- **HRV** uses Flatt & Esco baseline (single algo since #307 retired AIEndurance)
- **Claude API** once per day to minimize costs (morning report). Chat uses per-request calls. Prompt caching: **two `cache_control: ephemeral` segments** — `get_static_system_prompt()` (instructions, never changes) and `render_athlete_block(...)` (today + profile + goal + zones + facts + language). `save_fact` / goal update invalidates only the ~240-tok tail; the ~780-tok static prefix stays hot on Anthropic's prefix cache (see USER_CONTEXT_SPEC §6). A third, automatic breakpoint (top-level `cache_control`) follows the end of `messages` in the chat loop and in the report loop, so a later call of the same tool loop reads the earlier tool results at the cache-read price. Tool filtering (`bot/tool_filter.py`): 5 groups; core+tracking+workouts+analysis are always sent, so the tool set (part of the cached prefix) stays the same between messages unless a message has an `admin` keyword; only `admin` is behind keywords. A tool that `_STATIC_PROMPT_CHAT` names must be in an always-sent group (a test checks it)
- **All timestamps** UTC in DB, local timezone for display. "Today" always goes through `tasks.dto.local_today()`, **not** `date.today()` (the container drifts to UTC if `TZ` env is unset). It is the day in `users.timezone` where one of the four entry points set it: `MCPAuthMiddleware`, `get_current_user` (API), `athlete_required` / `user_required` (bot), `@user_local_day` (actors that a webhook or the user starts). Everywhere else it is the day in `settings.TIMEZONE`: the scheduled jobs (evening and weekly report, Endurance Score snapshot, pre-race push) run at Belgrade time and count the Belgrade day. A new actor started by a webhook or the user that needs "today" gets `@user_local_day` under `@validate_call`. In actors and the bot set the time zone only with `use_timezone` (it resets the value; threads and tasks are reused). The API usage counters (`api_usage_daily`) stay on the server date. The api/worker containers export `TZ=${TIMEZONE:-Europe/Belgrade}` plus the `tzdata` package in the Dockerfile, so `date.today()` is also Belgrade — but `local_today()` remains the canonical choice for new code.
- **Telegram bot** — polling (local dev, `TELEGRAM_WEBHOOK_URL` empty) or webhook (production)
- **Frontend** — React SPA via Vite; dev proxies /api to FastAPI; production serves from webapp/dist/
- **i18n** — Backend: gettext (contextvars `_()`, `locale/` .po/.mo). Frontend: react-i18next (`webapp/src/i18n/` .json). User.language field, `"Respond in {response_language}"` in Claude prompts
- **Task queue** — Dramatiq + Redis. Scheduler dispatches groups per-user. Jobs endpoints dispatch directly. Actor time limits (30 min for FIT processing). `--force` flag for re-processing unchanged data
- **ORM** — `@dual` decorator creates `DualMethod` descriptor: auto-dispatches sync/async by detecting event loop. One method name works in both contexts: `Activity.get_for_date()` (sync) and `await Activity.get_for_date()` (async)
- **DTOs** — organized by domain: `data/dto.py` (metrics), `data/db/dto.py` (DB models), `data/intervals/dto.py` (API), `tasks/dto.py` (processing)
- **Sentry** — single init via `sentry_config.py`, called from `tasks/broker.py` (workers), `api/server.py` (API), `bot/main.py` (polling). Empty `SENTRY_DSN` = disabled. Data scrubbing: request headers, `extra`, `contexts`, breadcrumbs. Request bodies, query strings, actor arguments and stackframe local vars are not sent. SQL parameters are hidden on the engines (`hide_parameters=True` in `data/db/common.py`); the Postgres `DETAIL`, the query fragment in `LINE N:` and the value in the asyncpg `invalid input for query argument` error are redacted. `@sentry_tool` decorator for MCP tools with spans. Intervals.icu client has spans + retry breadcrumbs. The container logs have their own filter, `log_redaction.py`: the lines about a failed webhook handler or actor hold no exception text, and `str(message)` of Dramatiq holds no actor arguments

### Telegram Bot — Webhook Lifecycle

Startup: `initialize()` → `post_init()` (scheduler + Redis) → `start()` → `set_webhook()`.
Shutdown: `delete_webhook()` → `stop()` → `shutdown()` → `post_shutdown()`.
Auth: `X-Telegram-Bot-Api-Secret-Token` header (SHA256 of bot token, first 32 hex).

### Multi-Tenant Data Flow

```
WELLNESS_UPDATED webhook → actor_user_wellness (per-user) → RHR/HRV group
  → completion callback _actor_update_recovery_score(dispatch_report=True)
  → today + night_data_ready (recovery_score + sleep_score; sleep_secs if no sleep_score in 14 days) + free slot
  → no HRV / resting HR of today, but the user had it in the last 14 days (today_vitals_missing):
    wait — the next webhook, or _actor_dispatch_morning_report_after_wait after 30 min
  → `__scheduled__` sentinel
  → actor_compose_user_morning_report.send_with_options(delay=10 min)
  → Dramatiq actor (sync) → MCPTool (sync HTTP to /mcp)
  → MCPAuthMiddleware → User.get_by_mcp_token → set_current_user_id
  → MCP tools → get_current_user_id() → user-scoped queries
```

---

## MCP Server (54 tools + 3 resources)

Run: `python -m mcp_server`. Production: mounted at `/mcp` (Streamable HTTP, per-user Bearer auth via `User.mcp_token`).

**Auth:** `MCPAuthMiddleware` resolves user by `User.get_by_mcp_token(token)` → sets `user_id` in `contextvars`. All tools call `get_current_user_id()` — user cannot manipulate `user_id` via tool parameters.

**54 tools** covering: wellness, HRV/RHR analysis, activities, training load/recovery (`get_training_load` also returns the `strain` block — Foster monotony/strain, zone, ACWR — via `data/training_strain_service.py`, shared with `GET /api/training-strain`), workouts (suggest/adapt/remove), training log, exercise/workout cards, mood/IQOS tracking, efficiency trends, polarization index, goal progress, zones, races (`get_races`/`tag_race`/`update_race`/`suggest_race` for future-race creation with dry-run preview/`delete_race_goal` for removal), **taper planner** (`get_taper_plan(goal_id?, race_date?, race_distance_class?)` — thin wrapper over `data/taper_service.py:get_taper_plan_for_user` (core calc in `data/metrics.py:build_taper_plan`, service shared with `GET /api/taper-plan`); deterministic daily TSS targets + race-day form projection, read-only; `confidence="early"` >21d out withholds targets/projection; see `docs/TAPER_PLANNER_SPEC.md`), **bike readiness** (`get_bike_readiness(distance?)` — bike leg of a triathlon: signals + verdict via `data/bike_readiness_service.py`, shared with `GET /api/bike-readiness`; targets and verdict in `data/bike_readiness.py` mirror `BikeReadinessCard`), **race execution plans** (`generate_race_plan(goal_id?, dry_run, force_regen)` — thin wrapper over `data/race_plan_service.py:build_race_plan`; AI-generated structured plan from 6w training + race history + zones + race-day projection; idempotent same-day, regen 1/day rate-limit, dry_run 5/day per-user Redis cap; see `docs/RACE_PLAN_SPEC.md`), **long-term user memory** (`save_fact`/`list_facts`/`deactivate_fact`/`reactivate_fact`/`get_fact_metrics` — see `docs/USER_CONTEXT_SPEC.md`), GitHub issues (`create_github_issue` available to athletes, sliding-window cap 5/24h per user, attribution in body — `user_id` only, no `@username`/`athlete_id`, `title ≤ 200` / `body ≤ 8000` cap; see `docs/MULTI_TENANT_SECURITY_SPEC.md` §13), API usage. **3 resources:** `athlete://profile`, `athlete://goal`, `athlete://thresholds`.

**Key constraint:** CTL/ATL/TSB come from Intervals.icu, not TrainingPeaks.

---

## Mood, IQOS & Long-term Memory

**Mood:** Via MCP only. Claude notices emotional context → `save_mood_checkin_tool`. Scales 1-5: energy, mood, anxiety, social + note. Transient — one check-in per moment.
**IQOS:** `/stick` command increments daily counter. MCP tool `get_iqos_sticks(target_date, days_back)` for trends.
**Long-term memory (`user_facts`):** Claude calls `save_fact(topic, fact, expires_at?)` when the athlete reveals a LASTING trait (injury, schedule, family, preference, equipment, travel, job, health — something still relevant in 2+ weeks). Active facts are injected into the system prompt via `render_athlete_block`. Undo: each mutation ships with an inline button (`🗑 Забудь это` / `↩️ Вернуть`) that invokes the compensating MCP tool (`deactivate_fact` / `reactivate_fact`) directly without re-inference; a turn with several mutations gets one button (`↩️ Отменить всё (N)`) that reverses them all, last first; TTL is next-message cleanup + 10-min `job_queue.run_once` fallback. Phase 2 async extractor is gated on `get_fact_metrics().tool_facts_per_100_msgs_30d < 3` with `chat_msgs ≥ 100`. Full spec: `docs/USER_CONTEXT_SPEC.md`.

---

## Intervals.icu Auth — OAuth only

Per-user Intervals.icu credentials are OAuth-only. The legacy `api_key` mode (HTTP Basic against `/api/v1/`) was retired after the last api_key user was migrated; the matching `users.api_key_encrypted` / `intervals_auth_method` columns were dropped in migration `a8b9c0d1e2f3`. `intervals_oauth_scope` is kept across `clear_oauth_tokens()` so future scope-validation UX can tell the user "we couldn't update your zones because you didn't grant SETTINGS:WRITE".

**OAuth flow** (`api/routers/intervals/oauth.py`): frontend XHR `POST /api/intervals/auth/init` (auth header attached by `apiFetch`) → signed JWT state (`purpose='intervals_oauth'`, 15-min TTL) → returns `{authorize_url}` → `window.location.assign(authorize_url)` → `intervals.icu/oauth/authorize` → consent → `GET /api/intervals/auth/callback?code=&state=` (validates state, no auth header needed) → server-side POST to `intervals.icu/api/oauth/token` → response has `{access_token, token_type: "Bearer", scope, athlete: {id, name}}` (**no** refresh_token, **no** expires_in) → `User.set_oauth_tokens()` → 302 redirect to `/settings?connected=intervals`. Why init is POST and not GET: a full-page `<a href>` doesn't send the Authorization header from localStorage, so a GET endpoint with `require_viewer` would 401. POST+XHR+JSON sidesteps that.

**Scopes:** `ACTIVITY:WRITE,WELLNESS:READ,CALENDAR:WRITE,SETTINGS:WRITE` — `:WRITE` implies `:READ` per Intervals.icu docs, and listing the same area twice produces `"Duplicate scope"` error. `ACTIVITY:WRITE` for rename/update, `SETTINGS:WRITE` for `actor_update_zones` (ramp-test LTHR + Run threshold_pace push — pace converted from sec/km in our DB to m/s for the API).

**Client** (`data/intervals/client.py`): `IntervalsClient(*, athlete_id, access_token)`. `_resolve_credentials(user)` raises `IntervalsCredsMissingError` if either `athlete_id` is missing or `intervals_access_token` is empty (post-revoke / never connected). Bearer-token auth header on every request. `for_user()` factories (async + sync) delegate to `_resolve_credentials`. 401 path clears the token via `User.clear_oauth_tokens()` and raises `IntervalsAuthError`.

**Rate limits (app-wide, not per-athlete):** 100 req/day per authorized athlete (min 5000) + 1/8 of that per rolling 15 min (min 2500) + 10 req/s per IP. Every response carries `X-RateLimit-Remaining: <15m>,<day>` → `client.quota` (`QuotaSnapshot`). A 429 whose `Retry-After` exceeds 60 s raises `IntervalsRateLimitError` (subclass of `dramatiq.Retry`, **not** of `IntervalsAccessError`) instead of sleep-retrying; `tasks.middleware.QuotaAwareRetries` re-enqueues the actor message after `Retry-After` without consuming a retry slot. Sport settings sync via API only when `AthleteSettings.is_stale(..., 24h)` — the `SPORT_SETTINGS_UPDATED` webhook is the primary source. The request is `GET /athlete/{id}`: it answers with our scopes and brings `sportSettings` (same shape as `/sport-settings`) and `timezone` (IANA name, e.g. `Europe/Belgrade`; checked on production 2026-12-28 with one profile). There is no webhook for the time zone, and each `SPORT_SETTINGS_UPDATED` moves the next read 24 h later. Bootstrap backfill pauses a chunk until the 00:00 UTC reset when `remaining_day < BOOTSTRAP_DAILY_RESERVE (1500) + 3 × chunk activities`, stamping `QUOTA_PAUSED:<iso>` into `user_backfill_state.last_error` so the watchdog leaves it alone. Numbers and outage post-mortem: `docs/OAUTH_BOOTSTRAP_SYNC_SPEC.md` «Intervals.icu rate limits».

**Webhook receiver** (`POST /api/intervals/webhook`): verifies `body.secret` via `hmac.compare_digest`, resolves tenant by `athlete_id`, parses records into typed DTOs for drift detection (errors go to app logs, not Sentry). 5 delivery patterns documented: `records[]`, `activity`, `sportSettings[]`, top-level fields, empty notification. See `docs/INTERVALS_WEBHOOKS_RESEARCH.md` for full payload samples (10/10 event types researched).

**Onboarding routing:** `bot/handlers/account.py:start` branches on `user.athlete_id` — new users get "🔗 Подключить Intervals.icu" WebApp button → `/settings`. `webapp/src/pages/Login.tsx:routeAfterLogin` sends users without `athlete_id` to `/settings`. Global auth gate in `App.tsx` blocks all data routes for unauthenticated users or users without `athlete_id` (issue #185 fix).

---

## Documentation

Specs and plans in `docs/`. Key references:

- **`IMPLEMENTATION_STATUS.md`** — feature-by-feature changelog, what's done / pending.
- **`OPERATIONS.md`** — bot commands, API endpoints, webapp routes, CLI, migrations, onboarding, Docker.
- **`ADAPTIVE_TRAINING_PLAN_SPEC.md`**, **`MULTI_TENANT_SECURITY_SPEC.md`**, **`INTERVALS_WEBHOOKS_RESEARCH.md`** (10 event-type payload samples), **`INTERVALS_NATIVE_WORKOUT_FORMAT.md`** (description-field grammar + parser quirks), **`WORKOUT_ABSOLUTE_TARGETS_SPEC.md`** (HR corridor `start`/`end` schema discovery + FIT-export mode switching), **`HUMANGO_ENRICHMENT_SPEC.md`** (HumanGo shared-calendar enrichment — detection, round-trip math, actor flow), **`OAUTH_BOOTSTRAP_SYNC_SPEC.md`**, **`USER_CONTEXT_SPEC.md`**, **`WEBHOOK_DATA_CAPTURE_SPEC.md`**, **`RACE_PLAN_SPEC.md`**, **`TRAINING_PROGRESSION_SPEC.md`** / **`ML_RACE_PROJECTION_SPEC.md`** (retired 2026-12, code removed), **`ML_HRV_PREDICTION_SPEC.md`** (retired 2026-12, never implemented), **`TAPER_PLANNER_SPEC.md`** (✅ Phases 1–5 — `build_taper_plan` core + `get_taper_plan` MCP tool + `GET /api/taper-plan` webapp overlay + deterministic `taper` block in race-plan JSONB + morning-report line; shared resolver `data/taper_service.py` with sync twin for the report actor; methodology `knowledge/taper.md`), **`INTENSITY_DISTRIBUTION_SPEC.md`** (✅ Phase 0-2 — polarization target 80/12/8 + PI>2.0 + auto-phase + webapp/bot surface; methodology `knowledge/intensity-distribution.md`), **`DEMO_PUBLIC_ACCESS_SPEC.md`** (✅ Phase 1-3 — passwordless public demo, AI-text stub + frontend samples, decisions log incl. rejected dual-write EN storage) — feature specs.
- **`MODEL_BILLING_SPEC.md`** (📋 spec only, not implemented) — prepaid Telegram Stars balance, per-request billing, model choice via `/model`.
- **`PAPERCLIP_SETUP_SPEC.md`** (paperclip orchestration: git flow, agent roles, PR review chain) + **`paperclip-install.md`** (Ubuntu server install — PostgreSQL, Caddy, systemd) — retired 2026-12, `.paperclip/` package removed; kept as historical reference.
- **`intervals_icu_openapi.json`** — Intervals.icu API reference. **`knowledge/`** — training methodology.

---

## Next Steps

1. **Webhook dispatchers** — all done: `WELLNESS_UPDATED` ✓, `CALENDAR_UPDATED` ✓, `SPORT_SETTINGS_UPDATED` ✓, `FITNESS_UPDATED` ✓, `APP_SCOPE_CHANGED` ✓, `ACTIVITY_ACHIEVEMENTS` ✓, `ACTIVITY_UPLOADED` ✓, `ACTIVITY_UPDATED` ✓, `ACTIVITY_ANALYZED` ✓ (fires on manual TSS edit / re-analyze — same path as UPDATED: save + per-sport load recalculation when date, type or load changed). `ACTIVITY_DELETED` ✓ (our copy is deleted, #519).
2. **OAuth** — ✅ disconnect endpoint, ✅ lazy 401 handling, ✅ bootstrap Phase 1+2 (watchdog cron, retry endpoint, HRV ordering fix, progress UI, last_error allowlist), ✅ api_key auth retired (migration `a8b9c0d1e2f3`). When scaling to multi-worker uvicorn, migrate `_retry_backfill_last_success` and `_mcp_config_last_access` to Redis INCR+EXPIRE
3. **Multi-Tenant Phase 2** — JWT upgrade (tenant_id, role, scope claims), bot middleware (resolve_tenant). See `docs/MULTI_TENANT_SECURITY_SPEC.md`
4. **Taper Planner** — ✅ COMPLETE (Phases 1–5): `build_taper_plan` core + tests, `get_taper_plan` MCP tool, `GET /api/taper-plan` + LoadDetail overlay (stepped budget line / window tint / RACE flag / race-day TSB dot), deterministic `taper` block in race-plan JSONB (`build_race_plan`, not LLM-generated), morning-report taper line (`_taper_report_line` via sync-twin resolver `get_taper_plan_for_user_sync`). All surfaces resolve through `data/taper_service.py`. See `docs/TAPER_PLANNER_SPEC.md`
5. **Intensity Distribution target** — ✅ COMPLETE (Phase 0-2): polarization is target-driven (PI index, sport/phase-calibrated `target`+`delta` in `data/metrics.py`, auto-phase from race date, webapp target marker + verdict chip, proactive bot prompt). Phase 3 (full periodization) deliberately not built — base=build=pyramidal makes it a no-op. See `docs/INTENSITY_DISTRIBUTION_SPEC.md`

---

## Contributing

- Follow existing module structure
- DTOs: `api/dto.py` (API request/response), `data/dto.py` (metrics), `data/db/dto.py` (DB), `data/intervals/dto.py` (Intervals.icu API), `tasks/dto.py` (processing)
- ORM methods: use `@with_session` (async), `@with_sync_session` (sync), or `@dual` (both). `user_id` always first param after `cls`
- New MCP tools: add to `mcp_server/tools/`, use `get_current_user_id()` from `mcp_server.context`, never accept `user_id` as tool parameter
- New data tools: add only to MCP, not to `TOOL_HANDLERS` (deprecated)
- Actors calling Intervals.icu: never swallow `IntervalsRateLimitError` in a broad `except Exception` — add `except IntervalsRateLimitError: raise` first so `QuotaAwareRetries` can defer the message. `data/intervals/client.py` intentionally imports `dramatiq.Retry` for this (documented exception to keeping `data/` framework-agnostic)
- New table with athlete data: add it to `ERASED_BY_USER`, `ERASED_BY_ACTIVITY` or `KEPT` in `data/account_deletion.py` (a test fails otherwise) and check that the privacy policy (`privacy` in `webapp/src/i18n/*.json`) is still true
- Write deterministic tests for metric calculations
- Keep prompts in `bot/prompts.py`
- i18n: wrap user-facing bot strings in `_()` from `bot.i18n`. Add translations to `locale/en/LC_MESSAGES/messages.po`, run `pybabel compile -d locale`. Webapp: add keys to `webapp/src/i18n/ru.json` + `en.json`
- Document new env vars in `.env.example`
- When closing GitHub issues, follow the workflow in `~/.claude/skills/github-workflow/SKILL.md` — add a closing comment with "What was done" + "How to verify" before closing
