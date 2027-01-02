# Implementation Status

> Live snapshot of what's done and what's pending across the project.
> Read this when you need historical context for a feature; the root `CLAUDE.md` keeps only the headline summary.

---

## Headline

All core modules done. Multi-tenant Phase 1.3 complete (per-user MCP auth, contextvars, scheduler). Intervals.icu OAuth Phase 2 complete (Bearer auth, lazy 401 handling, disconnect endpoint, viewer→athlete promotion + mcp_token + auto-sync, rate limit on `/auth/init`). ATP Phase 3 prompt enrichment complete (no cron deviation, see below). Ramp-test protocols rebuilt 2026-05-08 against `docs/RAMP_TEST_BIKE_SPEC.md`: Run pace-driven 8-step `80→115%`, Bike power-driven 11+1 step `60→110% + 1×120%` push-to-failure. Phase-aware test cadence (peak/taper/base/build cadence varies by nearest race). Drift detection: HRVT2 → Intervals' `lthr`/`threshold_pace`/`ftp` (was HRVT1 — concept bug, FTP added 2026-05-08 per issue #313), absolute-unit gates (3 bpm / 5 s/km / 5 W) + R² 3-tier (high → auto-fire, medium → button, low → soft hint). DFA detector: slope-sign sanity check, power-bound WARN logging, per-threshold confidence (n_local × R²) — see `docs/DFA_REGRESSION_METHODOLOGY_SPEC.md` for deferred sigmoid rewrite. `get_zones` MCP tool reshape: sport-tagged keys, dual-unit zone objects (issue #313). New CLI: `reprocess-ramp-test` for back-filling `hrvt2_pace`/`hrvt2_power` after migrations `v2c3d4e5f6a7` / `w3d4e5f6a7b8`. New schema: `x4e5f6a7b8c9` adds `hrvt1_confidence`/`hrvt2_confidence`. **Post-activity card rewrite (2026-05-11):** Telegram notification expanded with distance/elevation header, sport-specific HR/power/pace summary, EF/decoupling/VI block, weather, polarization (≥60 min), CTL/ATL/TSB snapshot, achievement priority sort, and Unicode zone bars padded to full width; webapp Activity detail page replaced narrow chart.js `ZoneChart` with full-width 7-zone labelled `ZoneBar size="detail"`; explicit tenant guard added to the actor.

---

## Short conversation history in the chat (#591, 2027-01-01)

- **What changed** — before the new message, `ClaudeAgent.chat` sends up to 3 exchanges that are not older than 15 minutes, as `user` / `assistant` pairs. All five callers get the history: text, photo, `workout`, `workout_dialog`, `adapt`.
- **Why 3 and 15** — production, 2026-12-22 to 2026-12-30: 68 exchanges of 6 users. The next message came within 15 minutes in 37 of them, and 26 of these 37 were not replies, so they had no context. The sample is small.
- **Source** — `ChatTurn.get_recent` reads `chat_turns`. Exchanges with an `error` or without a `bot_text` are left out. No migration.
- **Drafts** — the steps of a workout are in the tool input, not in the answer. The inputs of `suggest_workout`, `compose_workout` and `suggest_race` go as one service note in the new user message; the last call wins for the same calendar event: day and sport for `suggest_workout`, day and name for `compose_workout`, day and category for `suggest_race`.
- **Limits** — 2000 characters for each text. The answer keeps its start, the message keeps its end, because a reply quote comes first. The JSON of a draft is not cut.
- **Preview flags** — `dry_run=True` and `push_to_intervals=False` of a workout are not in the note (`push_to_intervals=True` stays: the workout is in the calendar), and a message from `/workout` or from the adapt button has a mark that its preview request applies only to that message. The free chat has no «Отправить» button for a workout, so a repeated flag would leave the calendar unchanged. The `/workout` dialog now asks for a preview in each message.
- **Photo** — the history has a note instead of the photo: `chat_turns` has no image.
- **Log** — `chat_turns.user_text` and the keyword filter get the raw message. `_record_turn` gets only the messages of the current exchange.
- **Failure** — if the history cannot be read, the chat answers without it and logs one line without the error text.
- **Cost** — the history goes with each API call of the tool loop. The top-level `cache_control` in `bot/agent.py` caches it with the tool results: the first call writes it, the next calls of the same loop read it. These tokens move from `input_tokens` to `cache_creation_tokens` and `cache_read_tokens`, so `input_tokens` alone falls even when a turn costs more. Compare the weighted input of a turn in `chat_turns` before and after the deploy: `input_tokens + 1.25 × cache_creation_tokens + 0.05 × cache_read_tokens` (Sonnet 5.6 rates).
- **Known limits** — a reply to the previous answer sends that answer twice. The note shows inputs, not results: a rejected, sent or cancelled draft looks the same. Two messages sent at the same time do not see each other. The keyword filter reads only the new message: after «создай ramp тест» the answer «на завтра» has no `admin` tools.
- **Removed** — `context.user_data["workout_messages"]`: it was written and never read.
- **Texts** — the welcome message after the onboarding said that the context is not kept; now it names the 15 minutes. The privacy policy names the conversation in three places: what we store, why, and what the deletion erases. The delete button in the settings and the summary before the Intervals.icu connection name it too.
- **Tests** — `tests/db/test_chat_turn.py`, `tests/bot/test_chat_history.py`, `tests/ai/test_chat.py::TestChatHistory`, `tests/bot/test_undo_button.py::TestHandlersShowTurnUndo::test_workout_dialog_asks_for_a_preview`.

---

## MCP tool `get_bike_readiness` (#594, 2026-12-29)

- **Tool** — `get_bike_readiness(distance)` answers «am I ready for the bike leg» in the chat. `distance` is `Olympic`, `70.3` (default) or `IM`. The answer has the current numbers, the targets, the status of each signal and the verdict.
- **One service** — `data/bike_readiness_service.py` reads the data for the tool and for `GET /api/bike-readiness`. The response of the endpoint did not change.
- **Targets and verdict** — `data/bike_readiness.py` is a Python mirror of `BikeReadinessCard`. A test compares the targets and the thresholds with the TypeScript source. The verdict logic has no common test.
- **CTL target** — the table value, as on the card. The CTL target of the athlete stays in `get_goal_progress`.
- **CTL date** — the bike CTL is the value of the last Sunday, as on the card. It can differ from `get_training_load`, so the answer has `ctl_date`.
- **Moved** — `compute_efficiency_trend` and `compute_activity_comparison` (with its sync twin) are now in `data/progress_service.py`. The code did not change. `mcp_server/tools/progress.py` keeps only the tool.
- **Chat** — the tool is in the `analysis` group, which the chat always gets. The «Race time forecast» section of the chat prompt names it.
- **Not changed** — the morning and weekly reports, the webapp card.
- **Spec** — `docs/BIKE_READINESS_SPEC.md` agrees with the code after the Halo redesign: `/trends`, `BikeReadinessCard`, a new §6.
- **Tests** — `tests/data/test_bike_readiness.py`, `tests/mcp/test_bike_readiness_tool.py`, `tests/api/test_dashboard.py::TestBikeReadiness`.

---

## `bot/main.py` split into `bot/handlers/` (2026-12-29)

- **What moved** — the 1903 lines of `bot/main.py` are now 10 modules in `bot/handlers/` (the table is in `docs/OPERATIONS.md` «Bot Commands»). `bot/main.py` keeps `build_application`, the scheduler start and stop, and the polling entry point.
- **No change in behaviour** — the function bodies were copied by line range, and `build_application` registers the same handlers in the same order.
- **One line changed** — the photo upload directory in `handle_photo_message` is counted from `__file__`. The module is one directory deeper now, so the path has one more `dirname`. `TestHandlersShowTurnUndo::test_photo_lands_in_project_static` checks it.
- **Logger names** — the handler log lines come from `bot.handlers.<module>`, not from `bot.main`.
- **Tests** — the patch targets follow the handlers: a test patches `agent`, `MCPClient` or `User` in the module of the handler that it calls.

---

## Deploy builds the images before it stops the services (2026-12-29)

- **Before** — `.github/workflows/deploy.yml` stopped `api` and `worker`, then ran `docker compose up --build`. The bot, the API and the webhooks were down for the whole build.
- **Now** — `docker compose build` runs first, while the old containers serve. Then the workflow stops the services and starts the new ones. The downtime is the migration plus the restart.
- **Failed build** — the job stops before the «Stop services» step, and the old containers keep running.
- **Not changed** — `api` and `worker` still stop before `migrate`, so the old code never runs against the new schema.

---

## Strain forecast from the planned workouts (2026-12-29)

- **Chart** — the trend chart on `/wellness/strain` continues after today: a dashed line in the colour of the zone, a tint and a «today» line, as on `/wellness/load`. A line under the title gives the end date of the plan. The scrubber marks a forecast point with «planned».
- **Calculation** — the same Foster formulas over the completed activities up to today plus `scheduled_workouts.icu_training_load` after today. The horizon is the last planned workout with a TSS. Without such a workout there is no forecast, and the chart looks as before.
- **Today** — only completed activities count. In the morning today is 0 TSS, and this zero is in the first 6 forecast points until the session is done.
- **Workout without a TSS** — it counts as 0 and does not move the horizon, the same as in `GET /api/training-load`.
- **Zones** — the forecast points use the personal bands of the past year. The plan does not change the bands.
- **No load in the last 7 days** — with a plan, the page shows the «no load» text, the chart with the forecast and the zone legend without a current zone. The card on the home screen shows the same text and opens the page. Without a plan both look as before.
- **API** — `GET /api/training-strain` has a new field, `forecast`. It is separate from `trend`, because `to_compact_block` reads `trend` from the end and takes the last item as today.
- **One selection rule** — `ScheduledWorkout.get_planned_tss_after` gives the plan to both forecasts. `GET /api/training-load` had its own two queries before; its answer did not change.
- **Removed** — `ScheduledWorkout.get_last_scheduled_date`: only its tests called it.
- **Known limits** — athletes complete about two thirds of the plan, so the forecast is usually higher than the later fact. With a period of 6 months or 1 year, a plan of 5–14 days is only a few percent of the width.
- **Not changed** — the `strain` block of `get_training_load`, the reports and the iPhone widget.
- **Tests** — `tests/data/test_training_strain_service.py::TestForecast`, `tests/db/test_scheduled_workouts.py::TestGetPlannedTssAfter`, `tests/api/test_dashboard.py::TestTrainingStrain`, `webapp/src/utils/strain.test.ts`. The chart geometry has no automatic test.

---

## Time zone of the user (#588, 2026-12-28)

- **Problem** — "today" was the Belgrade day for all users. A user in the east got no morning report until midnight in Belgrade: the gate compares the date of the wellness row with "today".
- **Source** — only the Intervals.icu profile. `actor_sync_athlete_settings` calls `GET /athlete/{id}` in place of `GET /athlete/{id}/sport-settings`: the same number of requests, and the answer has `timezone`. It runs after the OAuth connect and in the daily settings sync. An empty or unknown name is stored as NULL with a warning in the log.
- **Storage** — `users.timezone` (migration `b5c6d7e8f9a0`), NULL = `settings.TIMEZONE`. A data-deletion request clears it, and `User.set_timezone` writes nothing without `athlete_id`, so a sync that was already running cannot bring it back.
- **"Today"** — `local_today()` has the same signature and reads a contextvar. Four entry points set it: `MCPAuthMiddleware`, `get_current_user`, `athlete_required` / `user_required`, `@user_local_day` on 13 actors. `UserDTO` did not change, so a rollback does not reject queued messages.
- **Rejected** — `local_today(user)`: the time zone would go as an argument through `data/metrics.py`, `data/taper_service.py`, `tasks/utils.py` and the ORM methods, which have only `user_id`.
- **Not changed** — the schedule. The evening and weekly reports, the Endurance Score snapshot, the onboarding nudge and the pre-race push run at Belgrade time with the Belgrade day. The weekly report reads its data through MCP, so `MCPTool` sends `X-Timezone: settings.TIMEZONE` and the tools count the same week as the actor. `GET /api/endurance-score` also reads the Belgrade day, because the snapshot is written on that day.
- **Mood check-ins** — `MoodCheckin.get_range` and `get_weekly_summary` compared the local days with UTC bounds. The bounds are now local, also for a user without a time zone.
- **Settings** — `profile.timezone` in `GET /api/auth/me`, a read-only row in the Personal card, hidden when NULL.
- **Wellness screen of a day without a row** — the usual cards with `--` replace the "Waiting for sync" screen, for today and for a past day. `GET /api/wellness-day` gives the full response with null values and `updated_at: null`; `has_data` is always true. The load of today comes from the row of yesterday.
- **Known limits** — the first sync after the OAuth connect asks for the UTC day (`api/routers/intervals/oauth.py`, not changed), and "today" is the Belgrade day until the settings sync stores the time zone. A change of the profile arrives with the next daily settings sync, and each `SPORT_SETTINGS_UPDATED` webhook moves that sync 24 h later. Until then the old value is used. The browser counts "today" with its own clock.
- **Tests** — `tests/test_user_timezone.py` (each entry point on the day boundary), `tests/tasks/test_dto.py`, `tests/tasks/test_athlete_actors.py`, `tests/api/test_wellness_day.py::TestDayWithoutRow`.

---

## Night data of inactive athletes in `wellness_log` (#586, 2026-12-28)

- **Problem** — on 2026-12-28, `wellness_log` had no rows for users 59 (Huawei) and 48 (Suunto). They are inactive from 2026-12-19, and `actor_user_wellness` stops for an inactive athlete before it saves the record. So the cause of the partial night could not be found for these watches.
- **`event='inactive'`** — for an inactive athlete, `actor_user_wellness` now adds the webhook record to `wellness_log` and does nothing else: no `wellness` row, no calculation, no API request. A record with the same `updated` as the last row of the day adds nothing. The values are the payload: a value that the record does not have is empty.
- **No `report` row** — an inactive athlete gets no report. For the analysis, the report would start 10 minutes after the first row that has a sleep score, plus the wait of #564.
- **Only webhooks** — a call without a record (the refresh button, the OAuth callback) adds nothing, because it needs an API request.
- **Data deletion** — without `athlete_id` nothing is added: `User.erase_personal_data` clears it, so a message that was in the queue adds no row. `WellnessLog.add_inactive` takes the `KEY SHARE` lock of the `users` row, as `UserFact.save_with_cap` does. The table is in `ERASED_BY_USER`.
- **A failed insert does not stop the actor** — `tasks/actors/common.py:log_inactive_wellness`, the same rule as `log_wellness`.
- **Privacy policy** — its text did not change. It says that the reports pause after 30 days and the data stays.
- **Found on 2026-12-28 without these rows** (production, the nights of 2026-12-25 to 2026-12-28):
  - 7 Garmin users, 26 nights: the report row is 10 minutes after the first sleep score in each night. The duration in the report is the final duration in 24 nights. This is the base for «a Garmin user gets the report at the same time as before».
  - User 80 (Garmin fenix 8): the first record has only the sleep score. The full record came 5, 16, 98 and 114 minutes later. In 2 of 4 mornings the report started before it: 311 minutes in the report and 476 in the final row, and no duration in the report and 489 in the final row. The duration grew by 165 minutes in 99 minutes, so the provider sent a partial value. The 30 minutes of `VITALS_WAIT_SEC` were not enough on these mornings.
  - The time zone of an athlete is in the Intervals.icu profile: `GET /athlete/{id}` answers with our scopes. The client has no method for it.
- **Not changed** — `night_data_ready`, `VITALS_WAIT_SEC` and the time of the reports.
- **Next** — after 7 full days with `inactive` rows of users 59 and 48, run the query of the section «History of the night data in `wellness_log`» with `user_id IN (59, 48, 80)` and the query below. Write the cause and the decision in #586.
- **Tests** — `tests/tasks/test_wellness_log.py::TestInactive`.

Each changed record, in the order of arrival. The night values can be the same in two rows, because a record also changes with the load or the weight. If the duration grows more than the time that passed, the provider sent a partial value.

```sql
SELECT user_id, date, event, created_at, updated, sleep_secs / 60 AS sleep_min, sleep_score, hrv, resting_hr
FROM wellness_log
WHERE user_id IN (59, 48, 80)
ORDER BY user_id, date, id;
```

---

## Removal of the activities that Intervals.icu no longer lists, inactive athletes (#585, 2026-12-28)

- **Problem** — 13 inactive athletes had 188 stored activities that are not in the Intervals.icu activity list. Before #519 (2026-12-18), the webhook did not process `ACTIVITY_DELETED`. Without `--user-id`, `prune-deleted-activities` reads only active athletes, so the cleanup of 2026-12-24 did not include these rows.
- **Done** — `prune-deleted-activities --user-id N --days 365 --apply` for users 16, 20, 24, 39, 43, 53, 59, 62, 71, 76, 79, 84 and 121. The worker deleted 183 rows and recalculated the per-sport load. A second dry run found only the 5 rows below.
- **5 rows stay** — 4 of user 20 and 1 of user 59. Intervals.icu does not confirm their deletion (decision 25 in `PER_SPORT_LOAD_SPEC.md`). They do not change the per-sport load: 4 have a load of 0, and 1 has the type `Other`.
- **No scheduled check** — decision 26 in `PER_SPORT_LOAD_SPEC.md`. Run the command without `--apply` one time each month, see `OPERATIONS.md`. The code did not change.

---

## A race record gets the distance that comes later (#579, 2026-12-24)

- **Problem** — a race record created before the activity details stayed without a distance and an average pace. On production, 17 of 63 records had no distance, and the details of 13 of them have it: 10 from the bootstrap of new athletes, 3 from `tag_race` without `distance_m`.
- **Now** — `actor_fill_training_log` also fills the records of the day that have no distance. It finds them by activity, because a record from `tag_race` has no link to a training log row. This also works for a day without a wellness row. Without `distance_m`, `tag_race` takes the distance from the activity details.
- **Only an empty distance is filled** — `Race.fill_distance` holds this rule for the actor and the script. A distance from `tag_race` or `update_race` stays, also when it differs from the details.
- **Not changed** — the pace still uses the moving time. `backfill-races` and `update_race` are the same. The race notification can still go out before the distance is there.
- **After the deploy** — make a backup, then run `python -m scripts.fill_race_distance` (13 records are expected) and keep the report. Then run it with `--apply`. To undo it, clear `distance_m` and `avg_pace_sec_km` of the records in the report. Four records stay empty: 3 have no details, 1 has no distance in the details. To check the actor, use the bootstrap of a new athlete.
- **Tests** — `tests/tasks/test_training_log_actors.py::TestRaceDistance`, `tests/mcp/test_races.py::TestTagRace`, `tests/db/test_race_history.py::TestFillDistance`, `tests/db/test_fill_race_distance.py`.

---

## History of the night data in `wellness_log` (#580, stage A, 2026-12-24)

- **Problem** — for Huawei (user 59) and Suunto (user 48) the morning report often uses a part of the night. The cause is not known: a `wellness` row keeps only the last values, and the time of a report was not stored.
- **Table** — `WellnessLog` (`data/db/wellness.py`, migration `a4b5c6d7e8f9`): `sleep_secs`, `sleep_score`, `sleep_quality`, `hrv`, `resting_hr`, the `updated` time from Intervals.icu and our `created_at` (UTC). The app does not read it.
- **`event='update'`** — `actor_user_wellness` adds a row each time the `wellness` row changes. A record with the same `updated` adds nothing. The values are the state of the row after the change, not the payload: a value that Intervals.icu clears stays in the row. The bootstrap of a new athlete adds nothing.
- **`event='report'`** — `actor_compose_user_morning_report` adds a row when it takes the slot. Claude reads the values through MCP a short time later, so an `update` row directly after the `report` row can also be in the text. If the generation fails and the report starts again, the day has more than one `report` row: use the last one. If the generation fails and does not start again, the day has a `report` row, but the athlete got no report: use only the days with `has_text` in the query.
- **A failed insert does not stop the actor** — `tasks/actors/common.py:log_wellness` sends the error to Sentry. The log line has the class of the error and no values.
- **All active athletes** — the Garmin users are the comparison, and the `report` rows are the base for «a Garmin user gets the report at the same time as before».
- **Retention** — no limit. The table is in `ERASED_BY_USER`. The privacy policy already names this data, its text did not change.
- **Not changed** — `night_data_ready` and the time of the reports.
- **Next** — see «Night data of inactive athletes in `wellness_log`» (#586) above: users 59 and 48 were inactive, so the first days have no rows for them. The holidays can make the first days unusual: extend to 14 days if the result is not clear.
- **Tests** — `tests/tasks/test_wellness_log.py`, `tests/db/test_wellness.py::TestWellnessLog`, `tests/db/test_account_deletion.py`.

One line per night: the first score, the report, the last change of the duration, the final value, and if the text of the report was saved.

```sql
WITH log AS (
    SELECT *, sleep_secs IS DISTINCT FROM lag(sleep_secs) OVER (PARTITION BY user_id, date ORDER BY id) AS is_new_duration
    FROM wellness_log
    WHERE user_id IN (59, 48, 102, 14, 1)
)
SELECT user_id, date,
       min(created_at) FILTER (WHERE sleep_score IS NOT NULL) AS first_score_at,
       (array_agg(sleep_secs ORDER BY id) FILTER (WHERE sleep_score IS NOT NULL))[1] / 60 AS first_score_min,
       max(created_at) FILTER (WHERE event = 'report') AS report_at,
       (array_agg(sleep_secs ORDER BY id DESC) FILTER (WHERE event = 'report'))[1] / 60 AS report_min,
       max(created_at) FILTER (WHERE is_new_duration) AS last_change_at,
       (array_agg(sleep_secs ORDER BY id DESC))[1] / 60 AS final_min,
       count(*) FILTER (WHERE is_new_duration) AS durations,
       (SELECT w.ai_recommendation IS NOT NULL AND NOT starts_with(w.ai_recommendation, '__')
        FROM wellness w
        WHERE w.user_id = log.user_id AND w.date = log.date) AS has_text
FROM log
GROUP BY user_id, date
ORDER BY user_id, date;
```

If `final_min - report_min` is about the same as the time from `report_at` to `last_change_at`, the athlete was still asleep: the report started in the night. If the duration grew by a jump, or hours after the athlete got up, the provider changed the value.

---

## Recovery card shows the real weights (#563, 2026-12-24)

- **API** — `/api/wellness-day` returns `recovery.weights`: whole percent, only for the components that the score uses. Without a score the field is `null`.
- **Source of the weights** — `data/metrics.py:recovery_score_weights`. `combined_recovery_score` uses the same function. The weights are not stored: the API derives them from the `wellness` row of the day.
- **Card** — no sleep score: 44 / 31 / 25. No sleep score and no Banister value: 64 / 36. HRV and RHR are always in the list, also when the value is «—». Without a score the card has no list of weights.
- **`breakdown_note`** — the text does not mention the «late sleep» modifier, because the backend no longer has it (removed on 2026-03-31, `dead5ff`).
- **Known limit** — if the Banister value arrives after the score, the score is not calculated again, so the card can show a component that the score did not use (6 rows in 90 days).
- **Tests** — `tests/metrics/test_metrics.py::TestRecoveryScoreWeights`, `tests/api/test_wellness_day.py::TestRecoveryWeights`.

---

## Error lines in the container logs hold no athlete data (#572, 2026-12-24)

- **Problem** — a failed webhook handler (`api`) and a failed actor (`worker`) wrote the text of the exception, which can quote a value from the payload. Dramatiq also wrote all arguments of the actor.
- **Exceptions** — `log_redaction.py:RedactingFilter` keeps the class of each exception in the chain and the stack. A `ValidationError` keeps the field paths and the error types, a database error keeps the SQLSTATE. The filter is on the loggers of the webhook, `dramatiq.worker.WorkerThread` and `dramatiq.broker.RedisBroker`. `ThreadCrashLog` does the same for a worker thread that stops: Python prints that traceback past the loggers.
- **Actor messages** — `str(message)` of Dramatiq is now `actor [message_id] user_id=N`. The user comes from the `user` or `user_id` keyword argument, so send the user as a keyword. An actor without a user has no `user_id`.
- **Line breaks** — the filter escapes control characters in the string arguments of a log line, so a payload value cannot start a new line.
- **Sentry** — still gets the exception and the `user_id` tag: the filter does not change `exc_info` or the message object. The log message in the event of a failed actor now also names the user (`user_id=N`).
- **Not changed** — an actor that catches an error and logs it itself still writes the exception text. The dead-letter queue in Redis still holds the arguments and the traceback.
- **Tests** — `tests/test_log_redaction.py`, `tests/tasks/test_worker_error_log.py`, `tests/api/test_webhook_dispatch.py::TestWebhookErrorLog`, `tests/test_sentry_config.py::TestActorErrorEvent`.

---

## The zone label of a training log row follows the zone times (#559, 2026-12-24)

- **Problem** — a row created before the zone times of its activity kept an empty `actual_max_zone_time`. In the personal patterns it goes to the group `unknown`. This was mostly the bootstrap of new athletes: 34% of the rows created later than 2 days after the activity, and 0.6% of the others. Most of the empty labels in the daily flow came from the old algorithm, which #533 replaced.
- **Now** — `actor_fill_training_log` also updates the label of the rows that exist. Each change of the activity details already started this actor. The runs for one day go one after another, so the last run sees both the row and the zone times.
- **Not changed** — the plan, the compliance and the PRE and POST fields of the row. Without usable zone times the row keeps its label, as in `scripts/recalc_max_zone.py`.
- **Known limit** — `ACTIVITY_UPDATED` and `ACTIVITY_ANALYZED` do not load the details again. Changed zone times come only with a repeated `ACTIVITY_UPLOADED`, `sync-activities --force` or the bootstrap.
- **After the deploy** — make a backup, then run `python -m scripts.recalc_max_zone`. If it reports changes, run it with `--apply`. To check the fix, use the bootstrap of a new athlete: the daily flow shows almost no empty labels without the fix too.
- **Tests** — `tests/tasks/test_training_log_actors.py::TestZoneLabel`.

---

## Weekly report does not mention a missing sleep score (#565, 2026-12-24)

- **Problem** — for an athlete whose watch sends no sleep score (COROS), the weekly report could say that there is no score. `get_weekly_summary` returned `sleep_avg_score: null`, and the weekly prompt always asked for the average score.
- **Now** — `get_weekly_summary` leaves out `sleep_avg_score` when the week has no sleep score (also in the chat). The weekly prompt tells Claude to use `sleep_avg_hours` and not to mention the score.
- **Not changed** — if only some days have a score, the average uses those days. The saved reports in `weekly_reports` keep their text.
- **Tests** — `tests/mcp/test_empty_sleep_score.py`, `tests/bot/test_render_goals_block.py::TestWeeklyPromptSleepRule`.

---

## A non-ASCII secret no longer causes a 500 response (#573, 2026-12-24)

- **Problem** — `hmac.compare_digest` raises `TypeError` for a string with non-ASCII characters. A request without a correct secret could cause a 500 response, a traceback in the log and an error in Sentry.
- **Fix** — `api/auth.py:secrets_match` compares bytes. Three checks use it: the secret of the Intervals.icu webhook, the `hash` of the Telegram `initData` and the secret token of the Telegram webhook.
- **Response now** — the same as for a usual wrong value: 200 and the `secret mismatch` line for the Intervals.icu webhook, an anonymous user for the `initData`, 403 for the Telegram webhook.
- **Tests** — `tests/api/test_secrets_match.py`, `tests/api/test_deps_init_data.py`, `tests/api/test_telegram_webhook.py`, `tests/api/test_webhook_dispatch.py::TestWebhookEndpointLogging`.

---

## Adaptation check uses the zones of the athlete (#557, 2026-12-24)

- **Source of the steps** — the morning report reads `workout_doc.steps`. The HumanGo text is the fallback. Since June 2026 the check skipped all Run and Ride workouts, because the enrichment replaces the HumanGo text in `description`.
- **Zone of a step** — heart rate targets use the synced zones of the sport, the same as `get_zones`. Without synced zones, Run and Ride use the shared tables in `data/utils.py`. The old table of 5 zones is removed. The 5-zone power table did not change.
- **Targets** — `%lthr`, `%hr`, `hr_zone`, `bpm`, `%ftp`, `w`, `power_zone`, as a range or as one value. The middle of the range counts, rounded to a whole bpm, because the zone limits in `get_zones` are whole bpm.
- **No threshold** — the step is skipped. The hardcoded LTHR 153 and FTP 233 are removed.
- **Day limit 5** means «no limit», so Z6 and Z7 give no warning.
- **Known limits** — a pace-only step counts as Z2; the peak of a ramp step is not used; the synced power zones are not used; for custom schemes with 5 zones the limits 2 and 3 have no single meaning.
- **`_Z2_RUN`** — the lower limit of 72% is intentional and has a comment with the reason.
- **Dry run on production data** (30 days, 2026-12-24) — 138 workouts of 11 athletes: 0 warnings before, 14 after, at most one a day for each athlete. The 7 active athletes get 5 of them.
- **Tests** — `tests/bot/test_workout_adapter.py`, `tests/tasks/test_activity_actors.py::TestActorSendUserMorningReport`.

---

## Claude model migration — Sonnet 5.5 → Sonnet 5.6 (2026-12-24)

- **Model** — all Claude calls use `claude-sonnet-5-6` (`config.CLAUDE_MODEL`). The price for each token is the same.
- **Thinking** — Sonnet 5.6 cannot turn thinking off: `between_tools` returns a 400. `config.CLAUDE_NO_THINKING` is removed.
- **Effort** — each call sets `output_config.effort`, because the API default changed from `high` to `medium`. The chat, the morning report and the weekly report use `CLAUDE_EFFORT_AGENT = "medium"`. The activity signature, the changelog and the race plan use `CLAUDE_EFFORT_SINGLE_SHOT = "low"`.
- **Token limits** — thinking counts toward `max_tokens`, so the single calls have more room: signature 220 → 2000, changelog 800 → 4096, race plan 4096 → 8192. The prompts still set the length of the text.
- **Race plan** — the service reads the plan only when `stop_reason` is `tool_use`. The new stop reason `schema_enforcement_failed` gets one retry. `RACE_PLAN_MODEL_VERSION` is `v4-2026-12-24`.
- **If the report quality drops** — set `CLAUDE_EFFORT_AGENT` to `"high"`.
- **Incomplete replies** — the changelog and the signature reject a reply when `stop_reason` is not `end_turn`. The changelog is not published, and the signature uses the template. The log names the stop reason.
- **Rollback** — set `CLAUDE_MODEL` back to `claude-sonnet-5-5`, change `RACE_PLAN_MODEL_VERSION` to a new value (`docs/RACE_PLAN_SPEC.md` §12) and change the model name in the tests. The other changes also work with Sonnet 5.5.
- **Tests** — `tests/mcp/test_races.py::TestGenerateRacePlanDryRun`, `tests/db/test_race_plan_integration.py`, `tests/ai/test_chat.py`, `tests/tasks/test_tools.py`, `tests/tasks/test_activity_signature.py`, `tests/tasks/test_weekly_changelog.py::TestCallClaude`.

---

## Strain trend chart: full width, ranges in the zone legend (2026-12-24)

- **Chart** — the trend chart on `/wellness/strain` takes the full width of its card and has no y-axis. The threshold values moved to the «Zones» card, next to the zone names.
- **Shared boundaries** — the ranges are `< 694`, `694 – 950`, `950+`, not `694 – 949`. Strain is fractional: the page shows 949.6 as 950, but its zone is still «Hard build».
- **Baseline mode** — with fewer than 56 days of non-zero strain in the past year (`bands.source = monotony_fallback`) the chart shows monotony with bands at 1.5 / 2.0, and the legend shows the same values. Before, the line showed strain, but its colour came from monotony.
- **Zone of a point** — each item of `trend` in `GET /api/training-strain` has a new field, `zone`, from the unrounded values. Before, the webapp calculated it again from the rounded values: monotony 1.997 came as 2.00, so the line was red while the current zone was «Hard build».
- **Zone descriptions** — they are hidden in baseline mode, because they compare strain with the usual level of the athlete.
- **Chart width on the dev server** — `useMeasuredWidth` has no effect cleanup now. StrictMode ran it after each mount, for example after a change of the period, so a chart could stay at the default width. The production build did not have this problem.
- **Not changed** — the `strain` block of `get_training_load`, the iPhone widget and the card on the home screen.
- **Tests** — `webapp/src/utils/strain.test.ts`, `tests/data/test_training_strain_service.py::TestCardPayload`. The chart geometry has no automatic test.

---

## The webhook body is no longer in the application log (#562, 2026-12-24)

- **Problem** — `intervals_webhook` wrote the full body of each request to the `api` log, before the check of the secret. The body holds the shared webhook secret and the wellness values of the athletes.
- **Log now** — the `raw body` line is removed. The event summary line has a new part, `fields=`: the names of the top-level fields that have a value, with no values. A `;` separates the records, and the line shows the first 5. For `WELLNESS_UPDATED` the day of the record goes first: `fields=2026-04-15:hrv,id`. The line for an unknown event type has `fields=` too, and `event_fields=`: the names of the event keys that our model does not know.
- **Why the names stay** — they show which fields came for which day (#564 needs this) and a change of the payload format.
- **Not changed** — the traceback of a failed handler, the text of a database error in the webhook dispatchers and the `worker` log of a failed actor can still hold values from the payload. The secret is not there. Fixed in #572.
- **After the deploy** — stop the `api` container, change the webhook secret in Intervals.icu and `INTERVALS_WEBHOOK_SECRET` in `.env.triathlon`, then run the Deploy workflow again («Leaked keys» in `docs/OPERATIONS.md`). A plain start of the container keeps the old secret. Then rename an activity: the log must show the summary line, with no `secret mismatch` and no `INTERVALS_WEBHOOK_SECRET is not set`.
- **Tests** — `tests/api/test_webhook_dispatch.py::TestWebhookEndpointLogging`, `::TestEventFieldNames`.

---

## The sweet spot is not stored as a power zone (#556, 2026-12-24)

- **Problem** — Intervals.icu adds the sweet spot to `icu_zone_times` as the item `SS`. Its time is already counted in the zones. We stored it as one more value of `activity_details.power_zone_times`, so the Telegram report showed "Z8", and the activity page showed "Z6" for 5 zones. The totals and the shares of the zones were wrong.
- **Save** — `ActivityDetail.save` keeps only the items with an `id` of the form `Z<number>`. All readers now get only the zones: the Telegram report, the activity page, the API, `get_activity_details` and `dominant_zone`, which no longer ignores the last value.
- **Old rows** — `python -m scripts.strip_sweet_spot`, then with `--apply`. It removes the last value if the array is one longer than `power_zones`. On production on 2026-12-24 this was true for all 4,464 rows with power zone times.
- **After the deploy** — make a backup and run the script immediately. Until then `dominant_zone` can take the sweet spot of an old row for a zone, so do not run `scripts.recalc_max_zone` before it. After it, the dry run of `scripts.recalc_max_zone` must report 0 changes.
- **Not changed** — if an activity has no zone times, the activity page shows the zone limits as times (#569).
- **Tests** — `tests/db/test_activity_detail.py::TestPowerZoneTimes`, `tests/db/test_strip_sweet_spot.py`, `tests/metrics/test_max_zone.py`, `tests/db/test_recalc_max_zone.py`.

---

## `get_workout_compliance` compares the activity with its own planned workout (#547, 2026-12-24)

- **Problem** — the tool took the first scheduled workout of the sport on that day, in no defined order. On a day with two workouts of one sport, `planned` and `training_log_compliance` could describe different workouts.
- **Order now** — the workout that Intervals.icu paired with the activity (`activities.paired_event_id`), then the plan copy in the `training_log` row, then, only without a log row, the workout of the sport with the lowest ID.
- **The pairing always wins** — also when the log row has `source = 'none'` or another workout. The webapp and `intervals_compliance` already use the paired workout. So `training_log_compliance` can be `unplanned` next to a `planned` workout, for example for the second part of a ride.
- **Adapted workouts** — the original and its adaptation are two events, and the log row covers both. If the activity is paired with one of them and its duration fits the other, `planned` and `training_log_compliance` refer to different variants: a 1 h ride paired with the 2 h original has `overall = partial` and `followed_adapted`. The docstring says so.
- **Log row** — `source = 'none'` gives `planned = null`, also when the day has a workout of the sport. For `source = 'adapted'` the tool takes the adaptation, or the original if `compliance = 'followed_original'`.
- **No power target from a cut description** — the log keeps the first 500 characters of `original_description` (`TrainingLog.ORIGINAL_DESCRIPTION_MAX_LEN`). A cut text gives a wrong range, so `power_target` is null.
- **Tests** — `tests/mcp/test_weight_compliance.py::TestGetWorkoutCompliancePlannedWorkout`, `tests/tasks/test_training_log_actors.py`.

---

## Morning report waits for the HRV and resting HR of today (#564, 2026-12-24)

- **Problem** — Intervals.icu can send the sleep score before HRV and resting HR. The gate did not check them, and `recovery_score` exists without them, because it uses the history. On 2026-12-24 a report was sent 20 minutes before the HRV of that day arrived.
- **Measured** — production, 2026-09-25 to 2026-12-24, 1570 reports of 22 athletes. In 27 reports the text says that the HRV of today is missing, but the final row has it: user 59 (Huawei) 18 of 85, user 80 (Garmin) 5 of 91, users 57, 78, 84 and 111 (Garmin) 1 each. This is a minimum, because a report does not always mention a missing HRV. The order of the webhooks is not known: each deploy removes the logs.
- **Condition** — `tasks/actors/common.py:today_vitals_missing`: today has no HRV, but the athlete had one in the last 14 days (`NIGHT_DATA_LOOKBACK_DAYS`). The same rule applies to the resting HR, with its own history. A watch that sends no HRV does not delay the report.
- **Wait** — the slot stays free. The webhook with the values schedules the report immediately. If they do not arrive in 30 minutes (`VITALS_WAIT_SEC`), `_actor_dispatch_morning_report_after_wait` schedules it without them. The compose delay of 10 minutes comes after that.
- **Why a time limit** — user 59 gets HRV only on some days. Without a limit this athlete loses 3 to 28 of 85 reports, for each history rule that we checked.
- **Known limits** — 30 minutes come from one case (31 minutes). The compose actor does not check HRV again. The text of a sent report does not change when HRV arrives later. If the first night data arrive after about 23:20 without HRV, the wait and the compose delay end after midnight and the day gets no report. The partial sleep duration of Huawei and Suunto is #580.
- **After the deploy** — the worker log shows `has_hrv`, `has_rhr` and `after_wait` for each scheduled report. This is the state before the compose delay: values that arrive in those 10 minutes are in the report. After 2 weeks, repeat the measurement from the database (the text of the report against the final row), because the logs do not last.
- **Tests** — `tests/tasks/test_night_data_ready.py`, `tests/tasks/test_morning_report_sentinel.py::TestDispatchAfterRecoveryScore`.

---

## Morning report for athletes without a sleep score (#553, 2026-12-24)

- **Problem** — the report started only when today's wellness row had a `sleep_score`. A COROS watch sends the sleep duration, HRV and resting HR, but no score, so the athlete never got a report.
- **Condition** — `tasks/actors/common.py:night_data_ready`, the same for the dispatch gate and the compose actor: `recovery_score`, and a `sleep_score` or `sleep_secs > 0`. The duration counts only if the athlete has no sleep score in the last 14 days (`NIGHT_DATA_LOOKBACK_DAYS`).
- **Why not "score or duration" for all** — Garmin can send a partial duration in the night, before the score. On 2026-12-24 two athletes had 2.5 h and 1.5 h of sleep in the first record.
- **Text of the report** — `get_recovery`, `get_wellness`, `get_wellness_range` and `get_training_log` leave out the sleep score when it is empty (also in the chat), and the morning prompt tells Claude to use `sleep_duration`.
- **Not changed** — an athlete with no sleep data gets no report. Missed reports are not sent later.
- **Accepted risk** — one sleep score (a manual entry in Intervals.icu, or a change from Garmin to COROS) stops the reports of an athlete without scores for 14 days.
- **After the deploy** — for 3–4 mornings check in the worker log that the report of the COROS athlete is scheduled with the full night in `sleepSecs`.
- **Tests** — `tests/tasks/test_night_data_ready.py`, `tests/tasks/test_morning_report_sentinel.py`, `tests/tasks/test_activity_actors.py::TestActorComposeMorningReport`, `tests/mcp/test_empty_sleep_score.py`, `tests/bot/test_render_goals_block.py`.

---

## Preview buttons and the fact undo button are independent (#540, 2026-12-23)

Тап по кнопке отмены факта и её истечение через 10 минут снимали всю клавиатуру, и черновик тренировки или гонки оставался без кнопки отправки. Миграций нет.

- **`fact_undo`** — снимает только строку `fact_undo`.
- **`_expire_undo_button`** — оставляет кнопки превью, пока жив черновик этого сообщения. После отправки или отмены черновика кнопки не возвращаются. Сообщение, на котором кнопки undo уже нет, job не правит.
- **«Отправить» и «Отмена»** (`workout_push`, `workout_cancel`, `race_push`, `race_cancel`) — снимают только свои строки, undo остаётся до тапа, следующего сообщения или истечения.
- **Черновик принадлежит сообщению** — `pending_workout` / `pending_race` хранят `message_id` превью. «Отправить» и «Отмена» под старым превью не трогают новый черновик и отвечают, что превью устарело.
- **`_sync_keyboard`** — единственное место, где правится клавиатура: строки собираются из `user_data` под блокировкой чата. Webhook-апдейты и job идут параллельно, и без неё поздняя правка возвращала мёртвые кнопки.
- **`_clear_prior_buttons`** — следующее сообщение снимает кнопку undo и превью, черновик которого оно заменяет, даже если undo уже использован. Превью другого типа (гонка при `/workout`) остаётся рабочим.
- **Tests:** `tests/bot/test_undo_button.py`.

---

## Activities with a GPX, TCX or unreadable FIT file get an HRV status (#529, 2026-12-23)

- **Problem** — `GET /activity/{id}/file` returns the original upload. For some activities it is GPX or TCX. The pipeline saved it as `<id>.fit`, could not open it, and wrote no `activity_hrv` row. On production, 21 Run/Ride activities from 2026-07-01 had this cause.
- **Not a FIT file** — `_actor_download_fit_file` checks the `.FIT` signature. Without it, the file is not saved and the status is `no_fit_file`, as for the answers 404 and 422. In all three cases `fit_file_path` is cleared and a non-FIT copy on the disk is deleted. An existing analysis row and a stored FIT file are kept.
- **Unreadable FIT file** — if nothing can be read from the file, the status is `error`, with a text in the webapp. If a part was read, the status is still `low_quality`. Parse errors still do not go to Sentry.
- **Logs** — an INFO line names the reason when the activity card is not sent (no activity row, not today) and when unchanged details do not start the pipeline.
- **Second attempt** — still only `cli sync-activities <user> <period> --force`.
- **After the deploy** — run this command for the days of the activities that have `fit_file_path` and no `activity_hrv` row.
- **Tests** — `tests/tasks/test_activity_actors.py::TestHrvRowWrites`, `::TestSilentExitsAreLogged`, `tests/tasks/test_actors.py`, `tests/mcp/test_activities_hrv_status.py`, `tests/data/test_hrv_analysis_status.py`.

---

## Heart rate zones of athletes with 7 zones (#533, 2026-12-23)

Ошибки, которые проявлялись при 7 зонах. Миграций схемы нет; старые метки `training_log` правит разовый скрипт.

- **Поляризация** — при 7 зонах Mid = Z3+Z4, High = Z5+; Z4 там ещё ниже порога. Раскладка по каждой тренировке до суммирования. Для другого числа зон без изменений. Пределы не менялись, вердикты части атлетов изменятся. Сигнал «Too much Z3» → «Too much gray zone», утренний промпт обновлён вместе с ним.
- **Номер зоны** — `data/metrics.py:dominant_zone`: метка `actual_max_zone_time` равна номеру зоны атлета, Z1–Z7. Раньше при 6 и более элементах первая зона отбрасывалась, а sweet spot считался зоной; с #556 он не хранится в `power_zone_times`. `hr_zone_distribution` в `get_workout_compliance` показывает все зоны.
- **Старые метки** — `python -m scripts.recalc_max_zone`, запись с `--apply`. Запустить сразу после деплоя, перед этим сделать резервную копию.
- **Запасные зоны бега** — одна таблица из 7 зон, `data/utils.py:FRIEL_RUN_HR_ZONES`, для `get_zones`, промпта чата и `athlete://profile`. Ресурс профиля показывает синхронизированные зоны, а не всегда запасные.
- **Лишняя зона** — последняя граница `hr_zones` это максимальный пульс, а не начало ещё одной зоны: `get_zones` и промпт чата показывали Z8 при 7 зонах. На production это верно для всех 159 настроек.
- **Tests:** `tests/metrics/test_polarization.py`, `tests/metrics/test_max_zone.py`, `tests/bot/test_prompts_zones.py`, `tests/mcp/test_zones.py`, `tests/mcp/test_weight_compliance.py`, `tests/mcp/test_render_profile_resource.py`, `tests/db/test_recalc_max_zone.py`.

---

## Races deleted in Intervals.icu deactivate their goals (#544, 2026-12-23)

- **Problem** — `actor_sync_athlete_goals` only added and updated rows. A race that was deleted in Intervals.icu, or changed to a non-race category, stayed an active goal until its date: in the prompts, as the focus goal, in the taper plan and in the 24h race-plan push.
- **Fix** — the actor gets RACE_A, RACE_B and RACE_C in one request (`category` takes a comma-separated list, checked on the live API on 2026-12-23). With a request per category, a race that changed its category between two requests was in no answer. `AthleteGoal.deactivate_missing` sets `is_active = false` for the active goals of the requested period (today + 2 years) that are not in the answer. If the request fails, no goal changes.
- **Empty answer** — a successful empty answer deactivates all goals of the period: the athlete deleted the last race. The empty lists seen on 2026-04-20 were not an API error: without `newest` the API returns only `oldest` + 6 days.
- **Not changed** — past goals and goals without `intervals_event_id`.
- **Parallel syncs** — `athlete_goals.synced_at` is the start time of the sync that wrote the row, or the time of the change for `suggest_race` and `delete_race_goal`. A sync does not change a row with a later `synced_at`: it cannot deactivate a race that `suggest_race` just created, or bring back a race that was deleted after its request. Accepted risk: if a race is created and deleted while a slow sync runs, that sync can still add it. The next sync deactivates it.
- **Return** — a race with the same event id reactivates the same row with its CTL targets. A race that is created again has a new event id and gets a new row without targets.
- **After the deploy** — goals have no cron. A stale goal is deactivated by the next `CALENDAR_UPDATED` of the athlete or by a manual run of the actor. Inactive users are skipped until they return.
- **Not in this change** — a Telegram message about a deactivated goal.
- **Tests** — `tests/db/test_athlete_goal.py::TestDeactivateMissing`, `tests/tasks/test_athlete_actors.py::TestActorSyncAthleteGoalsDeactivation`.

## Per-sport CTL is recalculated forward (#486, 2026-12-23)

- **Problem** — `sport_ctl` of a day was calculated once, from the activities stored at that moment. An activity that arrived, changed or was deleted later corrected its own day only. After the first connection today's row stayed near zero (swim 0.7 / ride 0.2 / run 0.0 with an overall CTL of 31.9): it was calculated before the history was imported.
- **Fix** — `actor_recalc_sport_load(user, from_dt)` recalculates each day from the activity's day up to today. Triggers: `ACTIVITY_UPLOADED`, `ACTIVITY_UPDATED` / `ACTIVITY_ANALYZED` (only when the stored date, type or load changed), activity sync, activity deletion, end of bootstrap. It replaces `_actor_enrich_wellness_sport_info` and `Wellness.update_sport_load`.
- **CLI** — `recalc-sport-load` works from the stored activities without Intervals.icu requests, for all users with activities. Default start: the first activity of the user.
- **Texts for the model** — the `get_training_load` descriptions and `bot/prompts.py` said that per-sport CTL comes from Intervals.icu. It is our own calculation without Strava and other sports.
- **After the deploy** — run `recalc-sport-load` once, then `backfill-endurance-scores --force`: the stored scores used the old values.
- **Not in this change** — `null` instead of zeros, days without a wellness row.
- **Tests** — `tests/tasks/test_sport_load_recalc.py`, `tests/test_sport_load.py`, `tests/db/test_wellness.py`, `tests/api/test_webhook_dispatch.py`. Decisions: `docs/PER_SPORT_LOAD_SPEC.md`.

## Chat always has the `analysis` tools (#549, 2026-12-24)

- **Problem** — `_STATIC_PROMPT_CHAT` tells the model to call 8 tools (`get_efficiency_trend`, `tag_race`, `get_races`, `suggest_race`, `delete_race_goal`, `get_goal_progress`, `get_taper_plan`, `generate_race_plan`) that the keyword filter sent only when the message matched a word of the `analysis` group. "создай интервальную тренировку на завтра", "финишировал сегодня, 3 место" and "удали старт в мае" matched no keyword, so the model could not follow the prompt. The same defect as #509.
- **Fix** — the full `analysis` group (22 tools) is in `ALWAYS_INCLUDE`, not the 8 tools one by one: `update_race` was already the next candidate, and the answer of the athlete to a question of the bot ("да") never has a keyword. Only `admin` (5 tools, not named in the prompt) stays behind keywords.
- **Keywords** — 65 of 77 removed: the words of `analysis`, and the words of `workouts` and `tracking` that had no effect before this change. 12 `admin` words stay.
- **Cost** — the cached prefix (tools + static prompt) grows from about 10,800 to about 18,100 tokens. The tool set changes only when a message has an `admin` keyword, so the prefix is written to the cache less often: in the production sample one athlete sent 3 messages in 5 minutes with different tool sets, and each message wrote the prefix again. Estimate: +$0.3 to +$11 each month at 208–778 chat messages. The sample is 7 turns; count the cache hits in `chat_turns` again after two weeks.
- **Side effect** — `chat_turns.tool_groups` always has `analysis` from this change; use `tool_calls` to see which tools a message needed.
- **Not in this change** — the chat has no history, so the confirmation of `delete_race_goal` in a second message has no context without Reply. `bot/prompts.py` is not changed (`prompt_hash` stays the same).
- **Tests** — `tests/test_tool_filter.py::TestChatPromptTools` (each registered MCP tool that the chat prompt names is in an always-sent group; the guard is checked on a synthetic prompt with an `admin` tool), `::test_prompt_tools_available_without_keywords`, `::test_keywords_point_to_keyword_gated_groups`.

## Chat always has `get_activity_details` (#509, 2026-12-23)

- **Problem** — the chat keyword filter (`bot/tool_filter.py`) sent `get_activity_details` to the model only when the message matched a word of the `analysis` group. "разбери брик", "какой был пульс и мощность на велосипеде?" and "какой темп был на пробежке?" matched no `analysis` keyword, so the model had no tool with power, pace or intervals (`get_activities` gives load + duration) and asked the athlete to send HR / power / pace by hand.
- **Fix** — `get_activity_details` moved from `analysis` to `core` (always included). The other 22 `analysis` tools stay behind keywords.
- **Prompts** — `_STATIC_PROMPT_CHAT`: one rule (call the details for each activity of a session; when the details are empty, say they are not loaded yet and do not ask the athlete for the numbers). The `get_activities` docstring now points to `get_activity_details`; external MCP clients see this too.
- **Not proven** — the chat log of 2026-10-31 does not exist (`chat_turns` started on 2026-12-22), so the report in #509 is matched to this cause by reproduction of the filter, not by the original exchange.
- **Not in this change** — a "details not loaded yet" state of `get_activity_details` and a second read of the details on `ACTIVITY_ANALYZED`. The morning report (`MORNING_TOOLS`) still has no `get_activity_details`: it usually runs before the day's sessions, but its trigger has no time-of-day check (`_dispatch_morning_report_if_ready`), so it is not ruled out as the source of the text in #509.
- **Tests** — `tests/test_tool_filter.py::test_activity_details_available_without_keywords`.

## Training log: one row per activity and per planned workout (#536, 2026-12-22)

В `training_log` один плановый воркаут давал несколько плановых строк, а одна активность — несколько строк (с 2026-09-22: 70 случаев, 164 строки). Дубли считали `get_training_log` и `get_personal_patterns`.

- **Сопоставление** (`tasks/actors/training_log.py`) — планы дня это «слоты»: событие календаря вместе с AI-воркаутом, который в него отправлен (`AiWorkout.intervals_id`), или AI-воркаут без события. Слоты, занятые существующими строками, вычитаются (по спорту и имени: id события лог не хранит). AI-воркаут, событие которого перенесли на другой день, в старом дне слота не даёт. Если события больше нет в синхронизируемых датах (удалили или перенесли дальше 14 дней), `ScheduledWorkout.save_bulk` отменяет и его AI-воркаут. Адаптация — отдельное событие рядом с оригиналом, вместе они один слот.
- **Кто получает план** — активность, спаренная в Intervals.icu (`paired_event_id`), затем самая длинная. Активность, спаренная с событием этого дня, может занять только его: вторая часть поездки не забирает другой план того же спорта.
- **Перенос активности на другой день** — строка остаётся на старой дате; `get_workout_compliance` ищет её по активности (`TrainingLog.get_by_activity`).
- **План не переносится** — кто получил его первым, тот и держит, даже если спаренная активность пришла в следующем запуске. Исключение прежнее: удаление активности (#519).
- **Гонка** — запуски по одному дню идут по очереди: актор блокирует строку `wellness` (`FOR UPDATE`) и пишет все строки дня одной транзакцией. Второе соединение для записи нельзя: взаимную блокировку с `erase_user_data` Postgres тогда не видит. `delete_for_user` ждёт конца запуска (`FOR KEY SHARE` на активностях). Сама `delete_for_user` тоже блокирует строку `users` первой (`FOR KEY SHARE`), как `erase_user_data`, поэтому идёт с ним строго по очереди (#568).
- **Миграция `f3a4b5c6d7e8`** — удаляет повторы одной активности (остаётся плановая строка, затем строка с POST, с меньшим id; ссылка на гонку и POST того же дня переходят к ней) и создаёт partial unique index `uq_training_log_user_activity`. `downgrade` строки не возвращает.
- **Старые строки с общим планом** не исправляются: лишняя строка с планом видна в `get_training_log` и меняет доли compliance в `get_personal_patterns`. Из окон по умолчанию (14 и 90 дней) они выходят сами, при большем `days_back` остаются. Новым строкам они не мешают.
- **Вне рамок:** сумма частей одной поездки; такое же сопоставление «первый воркаут того же спорта» в `get_workout_compliance` (исправлено в #547).
- **Tests:** `tests/tasks/test_training_log_actors.py`, `tests/db/test_training_log.py`.

---

## All active race goals in the prompts and `athlete://goal` (#537, 2026-12-22)

Атлет с двумя RACE_A видел в промпте одну гонку, и модель могла сказать, что вторая не зарегистрирована. Теперь чат, утренний и недельный промпты и ресурс `athlete://goal` показывают все активные будущие цели. Миграций нет.

- **Один источник** — `AthleteGoal.get_goals_for_settings`, тот же, что у `get_goal_progress`. `get_goals_for_prompt` удалён.
- **Фокусная цель** — `focus_goal` в `data/db/athlete.py`: ближайшая RACE_A, нет её — RACE_B, затем RACE_C. То же правило, что в `get_goal_dto`; тест сверяет их.
- **Формат** — одна цель: строка как раньше. Две и более: список по дате с категорией, фокусная помечена `[focus]` в промпте и `(focus)` в ресурсе.
- **Утренний отчёт** — при нескольких целях сообщает о фокусной, её `overall.target_ctl` идёт в `predict_ctl`; если он `null`, `predict_ctl` не вызывается.
- **`get_goal_progress`** — неизвестный `goal_id` и пустой список возвращают одинаковые ключи `goals` и `error`.
- **Лимит «две цели»** (#323 Strand D) отменён: на production максимум 6 целей у атлета, около 15 токенов на строку. Вернуться к лимиту, если у кого-то станет больше 10.
- **Tests:** `tests/db/test_athlete_goal.py`, `tests/bot/test_render_goals_block.py`, `tests/mcp/test_render_race_goal_resource.py`, `tests/mcp/test_goal_progress.py`.

---

## Polarization and EF trend: one meaning per number (#534, 2026-12-22)

Убраны расхождения, которые #498 описал в knowledge. Миграций схемы нет; старые значения EF правит разовый скрипт.

- **PI** — `None` при Hard > Easy (Treff 2019). При равенстве считается, как раньше.
- **`pattern`** — `pyramidal` больше не требует Hard ≥ 5%: 86 / 14 / 0 раньше читалось как `threshold` при вердикте `on_target`. `pattern` описывает форму, `verdict` — пределы спорта и фазы, на вело они могут расходиться.
- **Окна** — 7 дней = 7 дат, включая сегодня (было 8), так же 14 / 28 / 56.
- **Сигналы** остаются английскими намеренно: словарь метрик вкладки Load, и утренний промпт сопоставляет фразы по тексту.
- **Плавание** — `_primary_sport` → `_polarization_sport`: промпты запрашивают только run или ride. `swim` убран из `_TID_BANDS` и `_PI_TARGET_SPORTS`.
- **EF** — одна единица на вид спорта: вело только `icu_efficiency_factor` (W/bpm, без мощности пусто), бег всегда скорость ÷ пульс (м/мин на удар, GAP, иначе pace), остальные виды пусто. Вело без мощности не входит в тренд EF, но его decoupling по-прежнему входит в тренд дрейфа. `ActivityDetail.save` получает `activity_type`. Второй fallback в `compute_efficiency_trend` удалён, подпись бега — `m/min/bpm`.
- **`GET /widget.json`** и вкладка Load: состав полей и значений прежний, но PI, `pattern` и доли за 28 дней у части атлетов изменятся.
- **Старые значения EF** исправлены на production 2026-12-22 (`python -m scripts.fix_ef_units --apply`): очищено 2465 вело, 1449 плавание, 2413 прочих, пересчитано 691 бег. Ещё одна поездка очищена вручную: пульс уточнился после расчёта EF, и скрипт её не узнал. Повторный запуск изменений не находит.
- **Tests:** `tests/metrics/test_polarization.py`, `tests/api/test_polarization.py`, `tests/api/test_widget.py`, `tests/bot/test_prompts_zones.py`, `tests/db/test_activity_detail.py`, `tests/db/test_fix_ef_units.py`, `tests/mcp/test_efficiency_trend.py`.

---

## TSS source of each activity (#532, 2026-12-22)

У каждой активности с TSS видно, на чём он основан: мощность, пульс или темп. Источник показывают `get_activities`, `get_activity_details`, сообщение после тренировки (`| TSS 41 (мощность)`) и страница `/activity/:id`.

- **Данные** (миграция `e2f3a4b5c6d7`) — `activities.power_load` / `hr_load` / `pace_load` / `hr_load_type` / `pace_load_type` и `athlete_settings.load_order`. Колонки в `activities`, а не в `activity_details`: `ACTIVITY_UPDATED` и `ACTIVITY_ANALYZED` пишут только `activities`, поэтому после пересчёта TSS источник обновляется вместе с ним.
- **Правило** — `data/utils.py:training_load_source`. Intervals.icu источник не называет, поэтому это нагрузка, равная TSS; при равенстве нескольких решает `load_order` вида спорта, без него — `POWER_HR_PACE`. TSS, исправленный вручную, и активность без этих полей — `unknown` («источник неизвестен»).
- **Запись** — `Activity.save_bulk` меняет пять полей только вместе. Запись без единой нагрузки (заглушка) сохранённый набор не трогает.
- **Списочный endpoint** отдаёт эти поля, если назвать их в `fields=` (проверено 2026-12-22).
- **Старые активности** — `scripts/backfill_training_load_source.py`: один запрос на год истории атлета, повторный запуск безопасен. Обновляет и сам TSS: у старых строк он бывает устаревшим (у user 1 — 172 из 1390, почти всё плавание) и тогда не равен ни одной нагрузке. CTL по видам спорта считается из этих TSS, поэтому после запуска сдвинется при следующем пересчёте. До запуска у старых активностей «источник неизвестен».
- **Webapp** — `training_load_source` в `GET /api/activity/{id}/details`. Рядом `training_loads` — все три нагрузки. Карточка «Нагрузка» под шапкой (`LoadCard`) показывает TSS, способ расчёта и все нагрузки; если источник неизвестен — причину: TSS не совпал ни с одной нагрузкой или нагрузок нет. Подсказки `tss` и `ess` больше не говорят, что TSS считается только по мощности или темпу.
- **Не показывают источник** (решение владельца): недельный и вечерний отчёты, сообщение о гонке, календарь и список недели в webapp.
- **Tests:** `tests/data/test_training_load_source.py`, `tests/mcp/test_training_load_source.py`, `tests/db/test_activity_save_bulk.py::TestLoadSourceFields`, `tests/api/test_activity_details_serialization.py`, `tests/scripts/test_backfill_training_load_source.py`.

---

## Sentry gets no SQL parameters and no row values (#539, 2026-12-22)

При ошибке запроса его данные уходили в Sentry в тексте исключения: SQLAlchemy добавляет `[parameters: (...)]`, Postgres — `DETAIL` со значениями строки или ключа.

- **Параметры** — оба движка в `data/db/common.py` созданы с `hide_parameters=True`. `[SQL: ...]` при этом остаётся. Движок миграций не менялся: Sentry там не инициализируется.
- **`DETAIL` от Postgres** — `_scrub_text` вырезает всё от `DETAIL:` до конца текста, вместе с HINT, CONTEXT и `[SQL: ...]`. Остановиться на `[SQL: ` нельзя: такой же текст может быть внутри значения. Это закрывает и `Failing row contains (...)`, и `Key (...)=(...)`.
- **Ошибка asyncpg до отправки запроса** — в `invalid input for query argument $N: ...` вырезается всё после номера аргумента, тоже до конца текста.
- **Строка `LINE N: ...`** — sync-движок (psycopg2) подставляет значения в запрос на клиенте, и Postgres показывает фрагмент запроса с ними. Фрагмент вырезается, HINT после него остаётся.
- **Цена** — значений параметров нет и в локальных логах, и в тексте ошибки, который MCP возвращает Claude. `DETAIL` в локальных логах остаётся.
- **Известный остаток** — значения в основном сообщении Postgres, например `invalid input syntax for type integer: "..."`.
- **Tests:** `tests/db/test_common.py`, `tests/test_sentry_config.py::TestBeforeSendDatabaseErrors`.

---

## Sentry gets no stackframe local vars and no actor arguments (#520, #538, 2026-12-22)

При ошибке в чате в Sentry уходили локальные переменные стека, а в них текст промпта: факты памяти, профиль, тренировки. Теперь `init_sentry` передаёт `include_local_variables=False` для API, воркеров и бота.

- **Почему не список имён** — кадры `anthropic` держат тот же запрос в `options` и `opts`, обработчики — текст сообщения в `update`. Такие имена слишком общие, чтобы скрывать их по ключу.
- **Скрытие по ключам** (`SENSITIVE_KEYS`, `SENSITIVE_EXACT_KEYS`) осталось для `extra`, `contexts`, заголовков и breadcrumbs. Проход по `vars` кадров удалён.
- **Цена** — в событии нет значений переменных. Остаются стек, текст исключения, breadcrumbs и `user_id` (чат, API, MCP, воркеры).
- **Тело запроса и query string** не отправляются, как и в трейсах: в режиме webhook тело — это update Telegram с текстом атлета.
- **Аргументы акторов (#538)** — при падении актора воркер Dramatiq пишет ERROR-лог с сообщением целиком (`args`, `kwargs`), и этот лог становится событием Sentry. `_drop_actor_arguments` оставляет в нём имя актора, `message_id` и тег `user_id`. Блок `contexts.dramatiq.data` удаляется, как в трейсах.
- **Tests:** `tests/test_sentry_config.py::TestChatErrorEvent`, `::TestActorErrorEvent` — события собирает настоящий SDK.

---

## One undo button reverses all fact changes of a turn (#242, 2026-12-22)

Если модель за ход меняет несколько фактов, под ответом одна кнопка «↩️ Отменить всё (N)», и тап откатывает их все. Раньше кнопка отменяла только последнее изменение: при замене факта новый удалялся, а старый не возвращался. Миграций нет, MCP не менялся.

- **`_extract_turn_undoables`** (`bot/main.py`) — все `save_fact` / `deactivate_fact` хода в порядке вызова. `deactivate_fact` с `deactivated: false` больше не даёт кнопку: она «возвращала» факт, который был неактивен до хода.
- **`_undo_row` / `_stash_undo`** — вместо четырёх копий в обработчиках текста, фото и `/workout`. Ход с одной мутацией: подписи и ответы прежние.
- **`fact_undo`** — откат с последней мутации к первой; сбой одного вызова не прерывает остальные, ответ — «Отменено X из N».
- **Переводы** — английские тексты для новых строк и для четырёх старых ответов кнопки, у которых их не было.
- **Не закрыто:** один факт из нескольких — только текстом; вытесненные по cap не возвращаются. Снятие кнопок preview вместе с undo исправлено в #540.
- **Tests:** `tests/bot/test_undo_button.py`.

---

## Chat exchanges are stored for analysis (2026-12-22)

Каждый обмен в чате пишется в `chat_turns`: что прислал атлет, что ответил бот, какие инструменты вызвала модель. Анализ — через `psql`; с #591 чат читает последние обмены как историю.

- **`ChatTurn`** (`data/db/tracking.py`, миграция `d1e2f3a4b5c6`) — строка на обмен, а не на сообщение. `tool_calls` хранит имена и входные параметры, без результатов. `prompt_hash` — первые 12 символов SHA-256 статического промпта, чтобы сравнивать ответы до и после правки.
- **Запись** — `ClaudeAgent._record_turn` из `ClaudeAgent.chat`, после цикла tool-use и при его падении (`error`, `bot_text IS NULL`, токены `NULL`). Сбой до цикла (`render_athlete_block`, `list_tools`) строки не оставляет, `latency_ms` считает только цикл. Сбой записи логируется одной строкой без traceback: `DETAIL` от Postgres содержит значения строки, а это текст переписки. Инструменты берутся из `messages`, поэтому `tool_calls_filter` вызывающего на лог не влияет.
- **`source`** — `text`, `photo` и `workout_dialog` написал атлет; `workout` и `adapt` — промпт собрал хендлер. `user_text` — текст, как он ушёл в модель, вместе с префиксами `[В ответ на: …]` и `[Контекст: …]`.
- **Фото** — только флаг `has_image`, без ссылки: политика приватности говорит, что файлы фото не связаны с аккаунтом.
- **Срок хранения** не ограничен. Таблица в `ERASED_BY_USER`: запрос на удаление данных стирает и её.
- **Политика приватности** — про хранение переписки говорит с #591.
- **Tests:** `tests/ai/test_chat.py::TestChatTurnLog`, `tests/db/test_account_deletion.py`.

---

## Expired user facts are marked daily (#244, 2026-12-22)

Факты с прошедшим `expires_at` получают `deactivated_reason='expired'`. Миграций нет. Промпт не меняется: читатели и раньше скрывали такие факты.

- **`UserFact.expire_lapsed`** — один `UPDATE` на всех пользователей. `deactivated_at = expires_at`, но не раньше `created_at`: факт можно сохранить с уже прошедшей датой.
- **`scheduler_expire_user_facts_job`** — ежедневно 04:15 Belgrade, без актора, по образцу `deactivate_stale`. Старые строки пометит первый запуск.
- **`get_fact_metrics`** — новое поле `expired_7d`; `active_total` и `active_by_topic` больше не считают истёкшие факты.
- **Tests:** `tests/db/test_user_fact.py::TestExpireLapsed`, `tests/bot/test_scheduler_expire_facts.py`, `tests/mcp/test_fact_metrics.py`.

---

## Polarization target as three limits, signal renamed (#498, 2026-12-22)

Цель поляризации больше не читается как распределение с суммой 104%. Миграций нет, вердикты и пороги прежние.

- **`high_pct_target` удалён** из `target` везде: `get_polarization_index`, `/api/polarization`, `GET /widget.json`. Остались easy ~`low_pct_target` (допуск 5 п.п.), Z2 ≤ `mid_pct_max`, hard ≤ `high_pct_max`.
- **Сигнал** «Overtraining risk…» → «High share of intense work: N% over 2 weeks». Ключ `pattern = too_hard` прежний, ярлык в вебаппе — «High intensity share».
- **Утренний промпт** больше не перечисляет ключи сигналов, которых нет в ответе. В `tasks/tools.py` виды спорта тула — run и ride, как в сервисе.
- **Документация:** пример PI по шагам, граничные случаи Treff 2019, расчёт долей времени в зонах — `docs/knowledge/intensity-distribution.md`; расчёт тренда EF — `docs/knowledge/aerobic-efficiency.md`.
- **Не закрыто:** источник TSS; доля High завышена при 7 зонах. PI при Hard > Easy закрыт в #534.
- **Tests:** `tests/metrics/test_polarization.py`, `tests/bot/test_prompts_zones.py`, `tests/test_widget_service.py`, `tests/api/test_widget.py`.

---

## Owner check in Activity.save_bulk (#521, 2026-12-22)

Активность обновляется только от имени её владельца. Миграций нет, существующие данные не менялись.

- **`Activity.save_bulk`** — `ON CONFLICT DO UPDATE` с условием на `user_id`. Чужая строка пропускается с warning в логе; остальная пачка записывается. Возвращаемое значение прежнее: id новых строк.
- **`_dispatch_activity_uploaded`** — выходит после `save_bulk`, если активность чужая: погода, детали и акторы не затрагиваются.
- **Не закрыто:** секрет вебхука один на всё приложение, событие с настоящим `athlete_id` владельца проверка не остановит. См. T19 в `docs/MULTI_TENANT_SECURITY_SPEC.md`.
- **Tests:** `tests/db/test_activity_save_bulk.py::TestSaveBulkOwnerCheck`, `tests/api/test_webhook_dispatch.py::TestDispatchActivityUploaded`.

---

## HRV analysis status and Da fix (#497, 2026-12-22)

Бот и страница активности называют причину, по которой нет DFA a1. Миграций нет.

- **`hrv_status`** (`data/utils.py:hrv_analysis_status`) в `get_activities`, `get_activity_details`, `get_activity_hrv` и `GET /api/activity/{id}/details`. Есть строка `activity_hrv` — её `processing_status`; нет строки — `unsupported_type`, `activity_too_short` или `not_processed`. `get_activity_hrv` без строки отдаёт статус вместо ошибки.
- **Новый `processing_status = no_fit_file`:** пишется, когда Intervals.icu отвечает 422 или 404 на скачивание FIT. Готовую строку не затирает. Сетевые сбои строку не создают; не-FIT файлы и ошибки разбора — см. #529 выше.
- **Webapp:** для Ride/Run без анализа вместо карточки DFA строка с причиной (`activities.dfa_status.*`).
- **Da:** `_actor_update_analityc_tables` не сохранял `da_pct`, теперь сохраняет. Строка `Da` снова появляется в сообщении после тренировки от 40 минут.
- **Старые данные не пересчитаны:** Da пуст с 2026-04-06, активности без FIT до этой правки остаются `not_processed`.
- **Tests:** `tests/data/test_hrv_analysis_status.py`, `tests/mcp/test_activities_hrv_status.py`, `tests/tasks/test_activity_actors.py`, `tests/api/test_activity_details_serialization.py`.

---

## All achievement types in Telegram (2026-12-22, issue 525)

Уведомление «Новое достижение!» и карточка после тренировки показывают все четыре типа Intervals.icu: `BEST_POWER`, `BEST_PACE`, `LTHR_UP`, `FTP_UP`. Миграций нет: сырой payload уже лежит в `activity_achievements.extra`.

- **Один форматтер** — `build_achievement_lines` (`tasks/formatter.py`). Уведомление передаёт ему сырой payload, поэтому уходит и при сбое записи в БД; карточка — строки из БД через `_build_achievements_from_rows`.
- **FTP** — одна строка на активность, с видом спорта: у бега свой FTP. Если FTP не изменился, строки нет. При наличии `FTP_UP` синтетический `FTP_CHANGE` даёт только дельту. `watts` / `secs` у `FTP_UP` — это усилие, а не новый FTP; без `icu_rolling_ftp` строка не выводится.
- **Порядок:** FTP, LTHR, рекорды мощности по окну, рекорды темпа по дистанции. Лимита нет.
- **Плавание:** ярдовые дистанции скрыты, они почти повторяют метровые.
- **Нет ни одной строки — уведомление не отправляется.** CTL остаётся контекстом и на отправку не влияет.
- **Язык** — `User.language`, кроме `message` у `LTHR_UP`: его язык задаёт профиль Intervals.
- **Tests:** `tests/api/test_notifications.py::TestAchievementLines`, `tests/tasks/test_activity_actors.py::TestAchievementNotification`.

---

## Load progression in the weekly report (2026-12-19)

Недельный отчёт называет, что именно выросло в беге или вело, и даёт сводку плана вместо пересказа календаря. Миграций нет, нового MCP-инструмента нет.

- **Правило** (`data/load_progression.py`): три оси на вид спорта — число сессий (+1), самая длинная сессия (+10% и не меньше +15 мин), TSS в час (+10%). Сравнение с максимумом за 4 предыдущие недели. Флаг — когда выросли две оси или больше.
- **Недельные часы не ось:** лишняя сессия сама добавляет часы, и одно изменение считалось бы дважды.
- **Исключения:** неделя с гонкой и история короче 4 недель не оцениваются; длина и интенсивность гонки в фоне не учитываются; сессии короче 20 минут не влияют на оси.
- **Блок `progression`** в `get_weekly_summary` (`data/load_progression_service.py`): `past_week` и `planned_week`. План сравнивается только в последний день недели, иначе `null`: раньше фон неполный, позже план уже прошёл. `past_week = null`, пока неделя не закончилась. Гонки берутся из `athlete_goals`: в `scheduled_workouts` синхронизируются только `WORKOUT`, а `is_race` у активностей проставлен редко. Активности в день гонки считаются гонкой и в оцениваемой неделе, и в фоне. `grew_together = null` — неделя не оценивалась.
- **Отчёт:** «План на неделю» — часы, TSS, отклонение от среднего за 4 недели, гонки. `get_scheduled_workouts` убран из `WEEKLY_TOOL_NAMES`.
- **Бэктест** на данных владельца за 26 недель: флаг в 3 неделях (10 августа, 9 и 30 ноября). Пороги заданы нами, с самочувствием не сверены.
- **Tests:** `tests/data/test_load_progression.py`, `tests/mcp/test_weekly_summary_progression.py`.

---

## Polarization in `GET /widget.json` (2026-12-19)

Блок `polarization` для iPhone-виджета: значения карточки HR Zone Distribution вебаппа за 28 дней, бег и вело. Миграций нет, формулы и пороги не менялись.

- **Общий сервис** `data/polarization_service.py`: выборка, фаза и цель вынесены из `mcp_server/tools/polarization.py`, `today` передаёт вызывающий. Ответы `get_polarization_index` и `/api/polarization` прежние.
- **Блок** (`polarization_block` в `data/widget_service.py`): `days`, `phase` (`base` / `peak`), `run`, `ride`. Поля перечислены явно, потому что маршрут публичный. Нет тренировок с данными пульсовых зон → `null` у вида.
- **Не отдаются:** окна 7 / 14 / 56, `signals`, доли по отдельным зонам, числовые отклонения от цели.
- **Публичность:** доли времени по зонам интенсивности приняты как допустимые, пульса в ответе нет (`docs/MULTI_TENANT_SECURITY_SPEC.md`).
- **Tests:** `tests/test_widget_service.py::TestPolarizationBlock`, `tests/api/test_widget.py`, `tests/api/test_polarization.py`, `tests/metrics/test_polarization.py`.

---

## Intervals.icu API Terms: privacy, data deletion, activity source (2026-12-19)

Условия действуют с 31.12.2026.

- **Политика:** публичная страница `/privacy` (RU/EN), ссылки с экрана входа, из онбординга и настроек. Онбординг больше не утверждает, что данные остаются в Intervals.icu.
- **Удаление данных:** карточка в настройках → `POST /api/account/delete-data`. Запрос сразу вызывает `DELETE /disconnect-app` (не дольше 10 с, сбой не мешает), стирает личные поля `users` и ставит `data_erasure_requested_at`. Через 60 с `actor_delete_user_data` удаляет строки, файлы FIT, страницы тренировок (`static/workouts/`, кроме общих с другим атлетом) и аватар, снимает отметку и пишет в Telegram. Если отметка стоит дольше 10 минут, `scheduler_resend_data_erasures` отправляет actor снова. Если доступ в Intervals.icu отозвать не удалось, ответ содержит `intervals_disconnected: false`, и окно просит сделать это вручную. Списки таблиц — `data/account_deletion.py`; тест падает, если новая таблица не попала ни в один.
- **Остаётся:** строка `users` (`chat_id`, роль, язык, даты), `star_transactions`, `api_usage_daily`. Фото из чата (`static/uploads/`) с пользователем не связаны, кнопка их не находит.
- **Повторный вход:** пока отметка стоит, `/auth/init` отвечает 409, а OAuth callback — `oauth_deletion_pending`. Без отметки actor ничего не делает, поэтому повтор сообщения не тронет новый аккаунт. Известное ограничение: другой Telegram-аккаунт может подключить тот же Intervals.icu до конца удаления, и его активности за это время удалятся вместе со старыми. Имя и username возвращает только `/start`, не запрос Mini App.
- **Источник активности:** `activities.device_name`, в `/api/activity/{id}/details` и на экране активности — `source` и `device_name`. История не дозаполняется.
- **Урезанные ответы:** активность без метрик или 422 на детали — запись в лог и выход. Активность без даты в списке пропускается. `Activity.save_bulk` не заменяет сохранённые тип, нагрузку, время, пульс, источник и устройство пустыми. Форма урезанного ответа Garmin предполагается, живого примера нет.
- **Утечка ключей:** порядок действий в `docs/OPERATIONS.md`.
- **Доработка (2026-12-19):** ссылка на `/privacy` в футере лендинга `endurai.me`, в футере гостевой страницы webapp, в приветствии бота для нового пользователя и в README. `/static/fit-files/*` и `/static/avatar/*` отвечают 404 при любом написании пути, включая `//` и `%2e` (`_PublicStaticFiles` в `api/server.py` проверяет нормализованный путь; FIT-файлы читает только worker с диска). Кнопка «Disconnect» в настройках теперь отзывает доступ в Intervals.icu (`disconnect_intervals` в `api/routers/intervals/oauth.py`, общий с удалением данных); при сбое пользователь видит просьбу отключить Endurai в Intervals.icu; ответ 401 считается уже отозванным доступом.
- **Migration** `c0d1e2f3a4b5`: `activities.device_name`, `users.data_erasure_requested_at`.
- **Tests:** `tests/db/test_account_deletion.py`, `tests/api/test_account_deletion.py`, `tests/tasks/test_account_actor.py`, `tests/db/test_activity_save_bulk.py::TestStubResponse`.

---

## ML features removed (2026-12-18)

Удалены progression model, race projection и noise classifier: модели не работали на данных одного атлета. Стоимость сервера причиной не была.

- **Progression model:** 446 запусков у 26 пользователей, средний R² отрицательный у всех. Порога качества не было, и SHAP-факторы этих моделей попадали в недельный отчёт как совет.
- **Race projection:** 50 моделей у 33 пользователей. Порог качества в коде проходили Run 8 из 24, Ride 12 из 19, Swim 2 из 7; планку из спеки §12.3 — 4 модели Ride и ни одной Run или Swim. Run у владельца — MAE 32 с/км, около ±11 минут на полумарафоне.
- **Noise classifier:** `activities.noise_reason` читала только race projection.
- **Убрано:** `data/ml/`, MCP-инструменты `get_progression_analysis` и `get_race_projection`, cron `scheduler_ml_retrain_job`, очередь `ml_retrain` и контейнер `ml-worker`, команды CLI `train-race-models` и `classify-noise`, блок «Predicted» и ключи `predicted_times` / `max_run_race_distance_m` в `/api/marathon-shape`, зависимости `xgboost`, `shap`, `scipy`, `pandas`.
- **Недельный отчёт:** секции «🧠 ML insights» нет. Вместо прогноза времени — строка готовности к ближайшей RACE_A: CTL против цели, а ближе 21 дня ещё TSB в день старта из `get_taper_plan`.
- **Migration** `b9c0d1e2f3a4`: удаляет `progression_model_runs` и `activities.noise_reason` / `noise_scored_at`. `downgrade` возвращает их пустыми.
- **Не тронуто:** `predict_ctl`, `fitness_projection`, Marathon Shape, taper planner, race plan.
- Спеки `ML_RACE_PROJECTION_SPEC.md`, `TRAINING_PROGRESSION_SPEC.md`, `ML_HRV_PREDICTION_SPEC.md` остаются как история.

---

## Training Strain in `get_training_load` (2026-12-18)

Бот видит монотонность и состав недели в чате, в утреннем и недельном отчётах. Отдельного инструмента нет: блок `strain` добавлен в `get_training_load`, который уже входит в `core`, `MORNING_TOOLS` и `WEEKLY_TOOL_NAMES`. Миграций нет, формулы и пороги не менялись.

- **Общий сервис** `data/training_strain_service.py`: выборка и расчёт вынесены из `GET /api/training-strain`. `to_card_payload` собирает ответ эндпоинта (форма прежняя), `to_compact_block` — блок для MCP.
- **ACWR вебаппа** теперь считается без плана на сегодня (`recompute_today_loads`, запасной путь — последняя строка `wellness`) и совпадает с виджетом.
- **Блок `strain`:** значения карточки, `daily_load_7d`, `previous_week` (почему strain вырос) и `through_yesterday` (утром сегодняшний день ещё пуст и похож на отдых). Статуса ACWR нет: он шумит. Нет нагрузки за 7 дней → `strain: null`.
- **Промпты:** утром strain упоминается только при `through_yesterday` с монотонностью ≥ 2.0 или зоной `overload`, как наблюдение, а не тревога: зона не предсказывает восстановление на следующий день. В недельном отчёте монотонность и число лёгких дней есть всегда.
- **Цена:** один запрос активностей за год на каждый вызов `get_training_load`.
- **Tests:** `tests/data/test_training_strain_service.py`, `tests/mcp/test_training_load_tool.py`, `tests/api/test_widget.py`.

---

## Public `GET /widget.json` for the iPhone widget (2026-12-18)

Публичный маршрут без авторизации для виджета на Home Screen: виджет не может хранить ключ, поэтому отдаются только агрегаты владельца (без HRV, сна и веса). Миграций нет.

- **Расчёты на бэкенде** (`data/widget_service.py`): `load` — вчера + факт за сегодня (`recompute_today_loads`), `sports` — последний известный CTL по видам за 7 дней, `week` — целевое воскресенье (после 19:00 в воскресенье — следующее), «TSS в день» и прогноз по запланированному (`project_sport_load_forward`), `recap7d`. Тренировка, связанная через `paired_event_id`, считается сделанной и в план не входит.
- **`tss_per_day`** не обрезается до нуля: минус — перевыполнение. В целевое воскресенье считается остаток на сегодня только по факту. С 19:00 воскресенья день закрыт: несделанная тренировка не входит ни в «TSS в день», ни в прогноз.
- **`strain`** — карточка Training Strain вебаппа: тот же расчёт (`compute_training_strain`, перцентили за `STRAIN_HISTORY_DAYS`), `gauge` собирает бэкенд по правилу из `TrainingStrain.tsx`. ACWR — из `load`, без плана на сегодня, как и в вебаппе. Нет нагрузки за 7 дней → `strain: null`.
- **План** — файл `/app/static/widget/plan.json` на томе `static_data`, правится руками (`docs/OPERATIONS.md`). Нет файла или он битый → `plan: null`, `tss_per_day: null`, warning в логе.
- **Маршрут** (`api/routers/widget.py`): флаг `WIDGET_ENABLED` (default `True`, выключен → 404), кэш 5 минут в процессе с блокировкой. Нет владельца или вчерашних CTL/ATL → 503 без кэширования, виджет оставляет последние данные.
- **`recompute_today_ramp`** получил необязательный `today` — тот же день, что у `recompute_today_loads`.
- **Tests:** `tests/test_widget_service.py`, `tests/api/test_widget.py`, `tests/test_sport_load.py::TestRecomputeTodayRamp`.

---

## Claude model migration — Sonnet 5 → Sonnet 5.5 (2026-10-02)

Все call-site'ы переведены на `claude-sonnet-5-5`; имя модели вынесено в `config.CLAUDE_MODEL` (`MCPTool.WEEKLY_MODEL` ссылается на него же).

- **Ломающие изменения Sonnet 5.5, закрытые в коде:** `thinking: disabled` → 400 — на неагентных маршрутах (подпись активности, changelog, race plan) теперь `config.CLAUDE_NO_THINKING` (`between_tools`; значение принимает только 5.5, поэтому меняется вместе с `CLAUDE_MODEL`); forced `tool_choice` → 400 — в race plan убран, вызов `submit_race_plan` требует правило 10 system prompt + один повтор запроса при ответе прозой; tool объявлен со `strict: true` (schema приведена к strict-подмножеству) — без него 5.5 в проде присылала `legs` строкой (500) и текст в mojibake; битая структура, пропавшие секции и выход `hr_ceiling_bpm` / `carbs_g_per_hour` за диапазон отклоняются валидатором, а mojibake и обрезанный по `max_tokens` ответ считаются «нет плана» (mojibake — с одним повтором).
- **Провенанс:** `RACE_PLAN_MODEL_VERSION` → `v3-2026-10-02` (правило `docs/RACE_PLAN_SPEC.md` §12).
- **Наблюдаемость:** чат и утренний/недельный tool-loop'ы пишут warning, если финальный `stop_reason != end_turn` (`max_tokens` / `refusal` / лимит итераций).
- **Tests:** `tests/mcp/test_races.py::TestGenerateRacePlanDryRun` (retry при прозе, без retry на refusal), `::TestGenerateRacePlanValidator` (битая структура, пропавшие секции, диапазоны, `_has_mojibake`, strict-подмножество schema), `tests/db/test_race_plan_integration.py` (форма запроса), `tests/tasks/test_weekly_changelog.py::TestCallClaude`, `tests/tasks/test_activity_signature.py`.
- **Follow-ups:** тюнинг `effort` на чат/отчёты — после замера стоимости.

---

## Claude model migration — Sonnet 4.6 → Sonnet 5 (2026-09-22)

Все 6 call-site'ов переведены с `claude-sonnet-4-6` (legacy с 2026-09) на `claude-sonnet-5`: чат (`bot/agent.py`), утренний + недельный отчёты (`tasks/tools.py`, `WEEKLY_MODEL`), подпись активности (`tasks/actors/activities.py`), weekly changelog (`tasks/actors/changelog.py`), race plan (`data/race_plan_service.py`). Прайс $2/$10 за MTok — с сентября 2026 стандартный (повышение до $3/$15 отменено); токенизатор ~+30% токенов на тот же текст.

- **Ломающие изменения Sonnet 5, закрытые в коде:** non-default `temperature` → 400 (убран из changelog вместе с константой); `thinking` без параметра = adaptive (на 4.6 — выключен), thinking-токены входят в `max_tokens` → на неагентных маршрутах (подпись активности 220 tok, changelog 800 tok, race plan с forced `tool_choice`) `thinking={"type": "disabled"}` явно; на tool-loop маршрутах adaptive оставлен, `max_tokens` удвоены (чат 2048→4096, дефолт цикла и отчёты 4096→8192, race plan 2048→4096).
- **Формат ответа:** с thinking первый блок `content[0]` может быть не `text` — activities/changelog берут первый `text`-блок; tool-loop'ы уже возвращали весь `response.content` в assistant-turn (thinking-блоки сохраняются) и фильтровали по `type == "text"`.
- **Провенанс:** `RACE_PLAN_MODEL_VERSION` → `v2-2026-09-22` (правило `docs/RACE_PLAN_SPEC.md` §11).
- **Проверено live** нашим ключом: forced `tool_choice` на Sonnet 5 через Claude API работает и не запускает thinking (`thinking_tokens=0`), форма с `thinking: disabled` принимается; SDK `anthropic 0.96.0` пропускает параметры как есть.
- **Tests:** `tests/tasks/test_activity_signature.py::TestActorRenameActivityClaudePath` (thinking→text extraction + fallback без text-блока), `tests/tasks/test_weekly_changelog.py::TestCallClaude` (форма запроса), `tests/ai/test_chat.py` (chat 4096 vs default 8192).
- **Follow-ups:** стоимость чата/отчётов теперь включает thinking при `effort: high` по умолчанию — замерить до тюнинга `effort`; `docs/MODEL_BILLING_SPEC.md` §2.2/§2.3 пересчитаны под $2/$10, тир `sonnet46` под вопросом. Строки `claude-sonnet-4-6` в `tests/db/test_weekly_report.py` / `tests/api/test_weekly_reports_routes.py` — фикстурные значения колонки `weekly_reports.model`, не модель.

---

## Intervals.icu quota-aware client + settings-sync gating (2026-09-10)

Post-mortem и цифры: `docs/OAUTH_BOOTSTRAP_SYNC_SPEC.md` «Intervals.icu rate limits». Триггер — дневная квота OAuth-приложения (8000/day = 100 × 80 авторизованных атлетов) выбита шестью onboarding-бэкфиллами за день; retry-шторм (60 с × 5 в клиенте × 3 в Dramatiq) добил очередь и dead-letter'нул 125 сообщений.

- **Phase 1 — settings-sync только по делу.** `process_wellness_analysis_sync` больше не шлёт `actor_sync_athlete_settings` (было ~365 GET sport-settings на нового юзера). В `actor_user_wellness` вызов гейтится новым `AthleteSettings.is_stale(user_id, max_age=SETTINGS_SYNC_MAX_AGE)` (24h, `tasks/actors/_constants.py`) — страховка от пропущенного `SPORT_SETTINGS_UPDATED` webhook'а за ≤1 запрос/юзер/день.
- **Phase 2 — quota-aware клиент + middleware.** `data/intervals/client.py`: `QuotaSnapshot` из `X-RateLimit-*` на каждом ответе, `_parse_retry_after` (header → body `retry_after_seconds`), `IntervalsRateLimitError(dramatiq.Retry)` при `Retry-After > 60 с` без sleep. `tasks/middleware.py:QuotaAwareRetries` заменяет `Retries` в брокере: deferral на `retry_after + jitter` без инкремента `retries`, потолок `QUOTA_MAX_DEFER_TOTAL_SEC` (3 суток, по прогнозу) → dead-letter с ERROR. `client.quota` сбрасывается в `None` на ответах без `X-RateLimit-*`, чтобы не тащить устаревший снимок. Воркер/Sentry не шумят (обработка `Retry`).
- **Tests:** `tests/test_intervals_client.py` (`TestParseRetryAfter` / `TestRecordQuota` / `TestRateLimitRaise` sync+async), `tests/tasks/test_quota_retries.py`, `tests/tasks/test_actors.py` (`TestProcessWellnessAnalysisSync`, `TestActorUserWellnessSettingsGate`), `tests/db/test_athlete_settings.py::TestIsStale`.
- **Phase 3 — бюджетный резерв бэкфилла.** `actor_bootstrap_step` паузит чанк до 00:00 UTC (+jitter), если `remaining_day < BOOTSTRAP_DAILY_RESERVE (1500) + 3 × активностей`; проверка до `save_bulk`. Сентинел `QUOTA_PAUSED:<iso>` в `last_error` (`UserBackfillState.mark_quota_paused`, чистится `advance_cursor`), watchdog пропускает паузу до `resume + 15 мин`, API схлопывает в `QUOTA_PAUSED`, webapp показывает нейтральное «пауза по лимиту API» (сентинел общий для 15-минутного окна и дневной квоты). Ревью: `advance_cursor(expected_cursor=)` стал CAS + дроп «superseded generation» на входе (спящая копия + кик watchdog'а / `--force` форкали цепочку), guard от вечной паузы при `reserve + est_cost > limit_day`, единый штамп паузы на весь `_process_chunk`. Тесты: `TestQuotaReserve` в `test_bootstrap_actors.py`, `TestWatchdogQuotaPause` / `TestParseQuotaPause` в `test_scheduler_watchdog.py`, `tests/db/test_backfill_state.py`, `TestSecondsUntilQuotaReset` в `test_intervals_client.py`.
- **Pending:** Phase 4 очередь `backfill` (условно), письмо в Intervals про лимит.

---

## Public demo access — Phase 1-3 complete (2026-06-12)

Публичный read-only демо-доступ к live-данным владельца без пароля. Spec: `docs/DEMO_PUBLIC_ACCESS_SPEC.md` (все open questions закрыты owner sign-off'ом 2026-06-12).

**Ключевое архитектурное решение:** dual-write EN-переводов AI-текста ОТКЛОНЁН — PII живёт *внутри* AI-текста (morning report генерится из mood/IQOS/`user_facts`), перевод унёс бы утечку в английский дословно. Вместо этого AI free-text демо-сессии не сериализуется вовсе (`demo_stub: true`), фронт рендерит рукописный английский sample с бейджем «Sample…». Закрывает дыру by construction, убивает миграцию/translate-pass/backfill.

- **Phase 1 — централизация demo-чека:** предикат `is_demo(user)` в `api/deps.py` заменил 8 ad-hoc `user.role == "demo"` сравнений (auth.py, oauth.py, deps.py). Inventory sign-off: race notes / вес / возраст / workout rationale (ru) — показываем; mood/IQOS/facts API-эндпоинтов не имеют (MCP-only), их единственный канал к демо — AI-текст — закрыт Phase 2.
- **Phase 2 — AI-text stub + samples:** `GET /api/wellness-day` → `ai_recommendation: null` + `demo_stub: true` + детерминированные verdict-строки на английском; `GET /api/race-plan` → пустой `payload` + `demo_stub` (defense-in-depth — фронт для демо вообще не делает fetch). Фронт: `Coach.tsx` / teaser в `Wellness.tsx` / `RacePlanPanel.tsx` рендерят канонические English samples (`i18n demo.*` + TSX-константа `DEMO_SAMPLE_PLAN`), бейдж — `DemoSampleBadge.tsx`. Русские названия/описания тренировок в демо оставлены как есть (решение sign-off).
- **Phase 3 — passwordless (Option A):** `POST /api/auth/demo` без пароля, гейт `DEMO_ENABLED` bool (заменил `DEMO_PASSWORD` SecretStr, `DemoAuthRequest` удалён), TTL 24h (`create_jwt(ttl_seconds=)`), кнопка «Try demo mode» на `/login` минтит в один клик.

**Security review findings — применены в том же диффе:**

- High: per-IP rate limit минта ключевался на IP прокси — api-сервис в compose получил `--proxy-headers --forwarded-allow-ips=172.28.0.1` (фиксированный gateway compose-сети, задан через ipam). НЕ `*`: Caddy APPEND-ит X-Forwarded-For, с `*` uvicorn доверял бы attacker-supplied leftmost-записи (безлимитный минт). С пином uvicorn ≥0.30 идёт по XFF справа-налево до первого недоверенного хопа = реальный клиент. Порт опубликован только на `127.0.0.1` — соединиться может лишь хостовый Caddy.
- Medium: kill switch мгновенный — `get_current_user` отвергает `purpose="demo"` токены при `DEMO_ENABLED=false`, не дожидаясь TTL.
- Medium: `_demo_attempts` — lazy prune ключей (IPv6 = attacker-controlled key space на публичном эндпоинте).
- Low: session-auth принимает только `purpose ∈ (None, "demo")` — OAuth-state JWT (тот же signing secret) больше не реплеится как логин. Тестовая фикстура `test_deps_dormant_user.py` приведена к реальному контракту (`purpose=None`).

**Tests:** `tests/api/test_auth_demo.py` (kill switch, TTL=24h byte-level, rate limit + per-IP изоляция, purpose allowlist, 503 без owner) + `TestDemoStub` в `test_wellness_day.py` + `test_demo_gets_stub_without_ai_payload` в `test_race_plan_routes.py` — все с негативными ассертами (приватная строка отсутствует в сыром ответе). 475 api-тестов зелёные.

**Deferred (задокументировано):** Redis-миграция rate-лимитеров — по триггерам `MULTI_TENANT_SECURITY_SPEC.md` §5; workout rationale показывается as-is (ru) — при замеченной утечке факта добавляется в стаб-лист одной строкой.

**Второй раунд ревью (тот же день):** M3 — 401-handler в `webapp/src/api/client.ts` чистит и `auth_role` (stale `demo` роль рисовала canned-сэмплы после kill switch); M4 — `RacePlanPayload.plan/confidence_tier` в TS-контракте стали optional (demo-стаб отдаёт `payload: {}`); L1 — `test_demo_role_scrubs_identity` усилен avatar_url-ассертом + whole-response sweep на PII-маркеры (ловит будущие поля над scrub-блоком compute-then-scrub шейпа auth_me); L3 — комменты в auth.py больше не подают TTL как kill switch; L4 — позитивный EN-ассерт в `test_demo_gets_english_meaning_strings`.

**Deploy note:** api-контейнер требует recreate + `docker compose down/up` для пересоздания сети (фиксированный subnet 172.28.0.0/16); `DEMO_ENABLED` default `True` — выключение через `.env`.

---

## api_key auth retired + stale-user deactivation (2026-05-27)

Legacy `intervals_auth_method='api_key'` path removed. The last api_key user is deactivated by migration `a8b9c0d1e2f3`; columns `api_key_encrypted`, `preferred_model`, `intervals_auth_method` dropped. `intervals_oauth_scope` kept across `clear_oauth_tokens` — it's load-bearing for future scope-validation UX (telling the user "we couldn't update zones because you didn't grant SETTINGS:WRITE"). `IntervalsClient` collapsed to OAuth-only (`access_token` required, no Basic auth path).

Same migration adds `users.last_action_at` (timestamp, indexed, backfilled to `now() - 14 days` so existing users get a 16-day grace window from deploy before the cron can catch them) — bumped by `User.touch_last_action(user_id)` from `athlete_required` / `user_required` decorators on every Telegram interaction and from `get_current_user` on every authenticated webapp API call (skipped for demo role to avoid falsely keeping the owner "alive"). New daily cron `scheduler_deactivate_inactive_users_job` (04:00 Belgrade) calls `User.deactivate_stale(30)` → flips dormant users to `is_active=False`. NULL `last_action_at` is treated as eligible too (a row that never recorded an interaction is stale by definition). Wake-up is automatic: any subsequent bot interaction (`athlete_required` / `user_required` via `_wake_user`) or authenticated webapp request (`api/deps.py:get_current_user`) flips `is_active=True` again — the dormant user doesn't have to `/start` first. `actor_user_wellness` short-circuits on inactive users so the WELLNESS_UPDATED webhook stops burning Intervals API quota + Anthropic tokens on dormant accounts (morning report compose already had the same guard at its own entry).

Legacy scheduler jobs `scheduler_scheduled_workouts` / `scheduler_wellness` / `scheduler_activities_job` / `scheduler_sync_goals_job` (the 4 jobs guarded by `@with_legacy_athletes`) removed — webhooks (`WELLNESS_UPDATED` / `CALENDAR_UPDATED` / `ACTIVITY_UPLOADED`) cover the same ground for OAuth users. `with_legacy_athletes` decorator deleted. Frontend `OAuthMigrationPrompt` component + `connected_legacy` / `method_api_key` / `migrate_to_oauth` i18n keys removed. `/api/auth/me` now returns `intervals.connected: bool` (replacing `intervals.method`) — frontend uses it to pick "Connected" vs "Reconnect" UI without needing to know the auth method.

---

## Endurance Score: Base от date-specific eFTP (2026-06-12)

**Trigger:** score падал при росте объёма. Диагноз: Base −190 за 5 дней из-за (а) смены бегового порога 287→305 с/км в Intervals (~−150) и (б) роста доли вело-CTL при вело-блоке — вело-VO2 ниже бегового, композит проседает by design. Попутно вскрылось: `athlete_settings.ftp = 225` завис на декабрьском пике при текущем eFTP 207.8 → Base завышен ~+110.

**Что сделано:** `ftp_w` для Storer теперь берётся из `wellness.sport_info[Ride].eftp` на `ref_date` (приоритет) с fallback на `athlete_settings.ftp`. Новый `extract_sport_eftp` в `data/utils.py`; `WellnessSnapshot.ride_eftp`; параметр `ride_eftp` в `vo2max_composite`; `insufficient_data` учитывает eFTP. Покрытие eFTP: каждый день за 14+ мес у атлетов с пауэрметром (~50% юзеров), остальные — на старом fallback-пути без регрессий. Бонус: историческая Base-кривая по вело теперь date-specific — Q6 спеки частично закрыт (run threshold остаётся current-only, pace в sport_info нет). Спека §3.1 + Q6 обновлены, тесты: 3 в `TestVO2maxComposite`, 2 e2e, 3 на `extract_sport_eftp`.

---

## Endurance Score — Phase 1 + 2 (2026-05-25)

Composite 0..8000 endurance metric across all sports — replaces «coming soon»-placeholder in Dashboard Load-таб. Spec: `docs/ENDURANCE_SCORE_SPEC.md`. **Drift vs Garmin anchor (5773) = −2% on real Radik data.**

**Formula (additive, capped):** `ES = 100·VO2max_composite + LongTerm + Recent + Duration + Consistency + Recovery`. VO₂max composite: Storer for bike (FTP/weight/age), Daniels VDOT for run (threshold pace), run-proxy for swim. Bonuses: CTL/8w (cap 1000), ramp_rate/14d (cap 200), long-session TSS share filtered by Z2+ (cap 400 effective), 8-week TSS CV via `pstdev` (cap 200), DFA-α1 ≥0.75 share over Ride ≥60m + Run ≥45m (cap 200). 5 training-state zones: Растренирован <3000 / Восстанавливаюсь / Поддерживаю / Развиваюсь / На пике ≥6500. ENDURANCE_MAX=8000. Per-sport breakdown via sport-CTL share (Bike/Run/Swim/Other). 4 milestone badges with cooldown (7d / 1d для new_zone). Pure module `data/endurance_score.py`, no DB/clock — 51 unit tests incl. 5 historical anchor dates of Radik.

**Phase 1** (Phase-1 only — endpoint computed on-the-fly, no storage): pure module + tests, `GET /api/endurance-score` (on-the-fly compute for today + 12 weekly trend points), `EnduranceScoreCard` + `EnduranceScoreDetail` (SVG 5-segment arc gauge, badge plate, 5-row zone legend), i18n RU/EN. Phase-1 review: 1 day, 4 medium + 5 low applied (delete dead constants `_ES_SPORT_KEY` / `zone_label_ru`, fix wellness fallback for old trend points, DFA-α1 docstring).

**Phase 2** (storage + cron + backfill — daily-grain table replaces on-the-fly):
- Migration `f6e360a8f4fa_add_endurance_scores` — `endurance_scores(user_id, snapshot_date, score, vo2max_composite Numeric(5,1), components JSONB, computed_at)` with UNIQUE(user_id, snapshot_date) + DESC index on (user_id, snapshot_date). ON CONFLICT DO UPDATE for idempotent same-day refresh. ORM model `EnduranceScore` with `@dual upsert`/`get_latest`/`get_range`/`get_history`/`get_score_on`.
- Service layer `data/endurance_score_service.py` — `compute_for(user_id, ref_date)` + `recompute_and_upsert(force=False)` (idempotent: skip existing unless force). Shared by actor / endpoint fallback / CLI. Defense-in-depth join on `Activity.user_id` for `ActivityHrv` lookup.
- Two Dramatiq actors `tasks/actors/endurance.py` — per-user `actor_snapshot_endurance_scores(user_id)` (max_retries=0, exception-swallow with logger.exception) + all-users wrapper `actor_snapshot_endurance_scores_all_users` (filters `is_active=True AND athlete_id IS NOT NULL`).
- **Level 1 hooks**: `actor_user_wellness` + `actor_fetch_user_activities` fire per-user actor after write (top-level imports — no circular dep). **Level 2 cron**: daily 18:30 Belgrade (`misfire_grace_time=3600, coalesce=True`).
- Endpoint refactored: reads from table, fallback to on-the-fly compute via `asyncio.to_thread` for today if cron not yet fired (synthesises today-point in trend so the line reaches the gauge). `period` query param `1m/3m/6m/1y` (FastAPI `pattern=`). Removed Phase-1 helpers + stale imports (`ActivityHrv` / `AthleteSettings`).
- CLI `python -m cli backfill-endurance-scores [--user-id N] [--days 365] [--force] [--dry-run]` — default all active athletes × 365 days, shared sync session for ~5-10× perf, per-day try/except + sentry, session.rollback on error to keep iterating.
- Frontend: period state lifted to `LoadTab` parent, both card and detail render off shared `enduranceData`; detail adds `<PeriodFilter>` chips above trend chart; chip change → parent re-fetches. Removed Phase-1 `onData` prop (was fetch-loop risk).
- Tests: 6 endpoint integration tests (`TestEnduranceScore`) — returns from table, period window filters, multi-tenant isolation (seeds user 2 inline for FK), fallback compute when today missing, invalid period 422, components serialised from JSONB. Plus 3 badge cooldown tests. Phase-2 review: 1 critical + 2 high + 5 medium applied (JSON→JSONB, athlete_id filter, hoist imports, max_retries=0 parity, shared session, today in trend, JSONB type narrowing). M4/M5 nice-to-have deferred.

**Phase 3 deferred** — all nice-to-have, no triggering pain. Open per concrete trigger: Cooper VO₂max percentile badge (when pool>1), ES in morning report (when habit-forming asked), calibration anchor logging (when 3+ Garmin anchors), age/sex zone normalization (when AG outside 40-44 male), Q5 Base-decay refinement, Q6 historical-thresholds for trend backfill.

## Workout detail page + Rest target relaxation (2026-05-13)

**Trigger:** план в webapp (`/plan`) показывал только короткую meta-строку (sport icon · duration · distance) и inline expand-collapse с pre-formatted `description`. AI-pushed swim workout от Claude рендерился криво — Rest шаги были обязаны нести pace-таргет (валидатор `PlannedWorkoutDTO._check_steps_have_targets` резал любой target-less terminal step), и Claude ставил fake `{units: "%pace", start: 40, end: 55}` на Rest → Intervals.icu trackчил это как «slow swimming Z1», а не реальный pool-side stop (плоский провал на chart). HumanGo же эмитит `{"text": "Rest", "duration": N}` без target и получает корректные паузы — потому что HumanGo идёт через `EventExDTO` напрямую, минуя `PlannedWorkoutDTO`-валидатор.

**Что сделано:**
- **Backend:** new `GET /api/scheduled-workout/{id}` (`api/routers/workouts.py`) — single workout + per-sport thresholds (`lthr_run/lthr_bike/ftp/threshold_pace_run/css`) для конвертации `%` → абсолютов на фронте; tenant-safe (404 при чужом `workout_id`, как в `/api/activity/{id}/details`).
- **Frontend:** new page `webapp/src/pages/ScheduledWorkout.tsx` (`/workout/:id`) с структурированным рендером шагов (bullets, repeat-группы `Nx`, target ranges «65-78% Power (163-195W)»). Pace-конверсия инвертированная (`pace_sec = threshold × 100 / pct`, выше % = быстрее), отображение fast–slow как у Intervals. `Plan.tsx` теперь — список ссылок на детальную страницу (по аналогии с `/activity/:id`), inline expand убран.
- **Validator relax (`data/intervals/dto.py`):** `_NO_TARGET_STEP_LABELS = frozenset({"rest", "recovery"})` — terminal step без `hr/power/pace` проходит валидацию когда `text.strip().lower()` попадает в этот набор. MCP docstring `suggest_workout` обновлён с явным правилом + пример swim stationary rest. Произвольные label-ы без target по-прежнему режутся.
- **Spec:** новая секция §14 в `docs/WORKOUT_ABSOLUTE_TARGETS_SPEC.md` с empirical-findings (chart-сравнение fake-pace vs target-less Rest), HumanGo сравнением, caveat про en-only label-match, и triggers для пересмотра.
- **Tests:** 4 новых теста в `tests/db/test_ai_workouts.py` — `Rest` accepted, `Recovery` accepted, case+whitespace-insensitive, прочие label-ы (`Off`, `RestX`, `""`) по-прежнему rejected.

**Caveat (en-only label-match):** `_NO_TARGET_STEP_LABELS` matches только `"rest"`/`"recovery"`. Если Claude начнёт писать ru-label-ы («Отдых», «Восстановление»), их нужно добавить — либо переехать на семантический флаг (`is_rest: bool`) на `WorkoutStepDTO`. Сейчас оставлен label-based матч ради совпадения с HumanGo конвенцией (`display_names["rest"] == "Rest"` в `data/workout_adapter.py`).

**Watch behaviour note:** workout_doc.steps shape ours == HumanGo: `{"text": "Rest", "duration": N}`, identical. Если Garmin при тестировании всё равно auto-advance'ит Rest за ~5 сек — возможно нужен FIT-export side-by-side (`GET /events/{id}/fit`) с HumanGo'шным для диагностики; статус **открыт**, не блокирует визуал в Intervals UI и в webapp детальной странице.

**Follow-up (2026-05-13): Intervals-UI parity на header strip + timeline chart.**

Заменили distillated «date · duration · distance» sub-line на 4-cell `PrimaryStats` grid (Продолжительность · Расстояние · Нагр. · Интенсивность) — mirrors Intervals.icu workout-detail header 1:1. Под ним `SecondaryCards` 3×grid (NP / VI / PI) для разбора (показывается only when data present). ZoneTimes через переиспользованный `<ZoneBar size="detail">` с densify-логикой (`/^Z(\d+)$/` regex + Map by index, защищает от sparse/unordered server payloads, фильтрует SS bucket).

**Где живут эти 5 значений** (важно для будущих расширений):

| UI cell | Source | Notes |
|---|---|---|
| Продолжительность | `scheduled_workouts.moving_time` (col) | сек, форматируется через `format_duration` |
| Расстояние | `scheduled_workouts.distance` (col) | **METERS** (Intervals native — `/api/scheduled-workout/{id}` делит на 1000 на выходе; column comment обновлён) |
| Нагр. (TSS) | `scheduled_workouts.icu_training_load` (NEW col, migration `c1d2e3f4a5b6`) | **event top-level**, НЕ `workout_doc.strain_score` (последнее всегда None для planned — Intervals populates только для completed activities) |
| Интенсивность | `scheduled_workouts.icu_intensity` (NEW col, same migration) | **0-100 percent** (НЕ 0-1 как у TrainingPeaks). Event top-level, не workout_doc |
| Zone Times | `workout_doc.zoneTimes` (JSON) | `[{id: "Z1", secs: …}, …]`, бывает sparse (отсутствует Z2) или с extra `SS` (Sweet Spot) bucket |

**Distance unit fix (2026-05-13):** column `scheduled_workouts.distance` исторически прокомментирован как `# km`, но Intervals API возвращает METERS (как и `activities.distance`). Frontend показывал «1000 km» для 1km swim. Fix: column comment → METERS, both REST endpoints (`/api/scheduled-workouts` list + `/api/scheduled-workout/{id}` detail) + MCP tool `get_scheduled_workouts` делят на 1000 на выходе. `webapp/src/pages/Plan.tsx` и `ScheduledWorkout.tsx` используют `.toFixed(1)` для отображения «1.0 km» / «42.2 km». Stored values остаются в метрах (no data migration needed) — pre-existing rows автоматически отображаются корректно после первого render.

**COALESCE invariant в `save_bulk`:** Intervals.icu omits `icu_intensity` / `icu_training_load` для user-edited events до пересчёта. Unconditional `row.X = w.X` затирал бы good value NULL-ом → flicker «—» в UI. Fix: `if w.X is not None: row.X = ...` (selective COALESCE на эти два поля; `moving_time`/`distance`/`workout_doc` остаются unconditional — empirically стабильны). Тесты `TestSaveBulkCoalesce` в `tests/db/test_scheduled_workouts.py` фиксируют invariant в обе стороны (preserve + overwrite).

**Timeline chart (SVG, inline в `ScheduledWorkout.tsx`):** histogram-style bars rooted в chart bottom, opacity-layered (baseline shadow 0.3 + corridor band 0.85). Unit-driven zone dispatch (НЕ sport-driven — `W→power_zones`, `bpm→hr_zones`, `sec_per_*→pace_zones`) — Run workout с pace-only targets корректно попадает в pace zones, а не в hr zones. Mixed-unit workouts: pick most-frequent unit, off-unit steps render as gap. Repeat groups flatten-ятся через рекурсивный `walk()` (depth-1 enforced на DTO-уровне, defensive recursion в frontend на случай hand-edited DB rows).

---

## HumanGo workout enrichment (issue #375, 2026-05-13)

**Trigger:** HumanGo (third-party AI coach) push'ит тренировки в Intervals.icu через shared-calendar sync. События приходят с **plain-text description only**, без `workout_doc.steps`. Следствия: Intervals UI показывает flat-описание без step-rows; `get_workout_compliance` MCP-tool не может посчитать delta HR/power/pace против plan'а; chart-renderer пустой. Garmin sync работает через HumanGo→Garmin direct path (отдельная цепочка, не задета).

**Подход (Variant A — convert absolute → %X):** парсим HumanGo'шный текст, конвертируем absolute units (W/bpm/sec-per-100m) в `%lthr`/`%ftp`/`%pace` коридоры против `AthleteSettings.get_thresholds`, push'им `workout_doc.steps` + native-format top-level `description` для chart-render'а. Round-trip math: `pct × threshold ≈ HumanGo's original ±1 unit rounding`, watches видят HumanGo'шный коридор verbatim после Intervals' FIT export. Schema `{units, start, end}` — точно та, что доказана в `docs/WORKOUT_ABSOLUTE_TARGETS_SPEC.md` §12 Attempt 3b (instant-HR corridor mode на watch, не lap-HR clamp).

**Detection (`data/workout_adapter.py:is_humango_event`):** три AND'd чека (любой негатив → skip):
1. `"View on HumanGo"` substring в description — unique HumanGo signature (других интеграций с такой строкой нет).
2. `==========` separator — defensive против HumanGo'шных «rest day» / RPE-only entries без структурированных блоков.
3. `workout_doc.steps` пустой/отсутствует — idempotency guard.

**Converter (`humango_to_intervals_steps`):** re-uses regex'ы существующего `parse_humango_description` (которой compliance-pipeline пользуется), но emit'ит новую `{units, start, end}` schema вместо legacy `{units, value, low, high}`. Sport-specific:
- Run → `lthr_run`, ratio `bpm / lthr × 100`
- Ride → `ftp`, ratio `W / ftp × 100`; fallback на HR (`lthr_bike`) если ride-блок без power
- Swim → `css` (sec/100m), velocity ratio `css_sec / target_sec × 100` (HumanGo'шный «low pace» = slower = lower velocity %)

Single-rep groups (`repeat 1 times` — HumanGo иногда так оборачивает single interval+recovery pair) flatten'ятся в плоские sequential шаги. Cold-start (нет threshold'а для sport) → returns `None`, caller skip.

**Actor (`tasks/actors/workout.py:actor_enrich_humango_workout`):** re-fetch event fresh через новый `IntervalsClient.get_event(id)` (`handle_404=True`), re-check `is_humango_event` на актуальном state (защита от race с другими integration'ами), convert + push. HumanGo'шный original description сохраняется в `workout_doc.description` (Garmin Connect рендерит как workout note на телефоне). `target="PACE"` для Swim/Run pace-driven workouts (mirrors `PlannedWorkoutDTO.to_intervals_event` — иначе Garmin'овский FIT export дропает pace cells). `IntervalsAccessError` swallowed → info-log + return (как другие actor'ы, не retry-loop).

**Wiring:** `actor_user_scheduled_workouts` (`tasks/actors/reports.py`) после `ScheduledWorkout.save_bulk` итерирует events, dispatch'ит `actor_enrich_humango_workout.send(user, intervals_event_id)` per match. Steady-state идемпотентен: после первого enrichment'а `workout_doc.steps` непустой → `is_humango_event` отсекает → 0 re-dispatch'ей.

**Public-helper promotion:** `_render_native_description` → `render_native_description` в `data/intervals/dto.py`. Был private (`_`), но используется тестами (`tests/db/test_ai_workouts.py`) + теперь enrichment actor'ом — фактически public surface, рейнем явно.

**End-to-end verified (user 1, 2026-05-13):**
- Ride 14/05 (event 108693302): FTP=220 → push 5 steps (warmup×2, interval+recovery, cooldown) с `%ftp` коридорами 41-74 → chart renders ✓
- Swim 15/05 (event 109153491): CSS=141s/100m → 3 top-level steps (2×warmup, 2×main 4×100m с rest, cooldown) с `%pace` velocity ratios → chart renders ✓
- Run 24/05 (event 109645836): LTHR=172 → 3 top-level (warmup, 5×[Z2 main + Z3 tempo], cooldown) с `%lthr` коридорами 59-89 → chart renders ✓

**FTP drift замечен и зафиксирован:** во время first Ride enrichment `athlete_settings.ftp=208` в DB vs `220` на Intervals → drift из-за устаревшего sync. Round-trip с stale threshold'ом производит off-by-~5% коридоры. Fix: ручной re-sync `actor_sync_athlete_settings` flow → push'нул повторно с FTP=220.

**Phases:**
- Phase 1 ✅ shipped — detection + converter + 18 unit tests
- Phase 2 ✅ shipped — actor + wiring + 7 integration tests
- Phase 3 ⏳ deferred — backfill CLI для existing HumanGo events на календаре (cron sweep eventually picks them up)
- Phase 4 ⏳ deferred — LLM-based fallback parser для RPE-only / multilingual descriptions (Phase 1 regex покрывает все production samples так far)

**Known limitations** (documented in spec §7):
- Run pace `per kilometer` regex not implemented — HumanGo обычно использует HR для Run, не pace. Будет видно по target-less Run steps (если возникнет).
- `WeightTraining`/`Other` sports skipped — HumanGo не push'ит эти структурированно.

Spec: `docs/HUMANGO_ENRICHMENT_SPEC.md`.

---

## Intervals.icu native-format workout description (2026-05-12)

**Trigger:** AI-pushed тренировки (`actor_push_workout` / `suggest_workout` / ramp tests / `compose_workout`) исторически отправляли только `workout_doc.steps` (JSON), без top-level `description`. Garmin/Wahoo через FIT-экспорт всё видели, но в Intervals.icu web/mobile UI шагов не было — только название + длительность. Пользователь сообщил, ресёрч подтвердил: Intervals UI рендерит структуру **только** из top-level `description` в их native-формате (поле документировано в OpenAPI `/events POST` как «native Intervals.icu format»).

**Грамматика установлена опытным путём** (user 1, Swim/Run/Ride probes 2026-05-12) и зафиксирована в `docs/INTERVALS_NATIVE_WORKOUT_FORMAT.md`. Ключевое:
- Distance: `mtr`/`km`/`mi` (буква `m` после числа — это **минуты**, не метры; первая parser-trap)
- Time: `m`/`s`/`h` с поддержкой combo (`5m30s`)
- Repeat-block: `Nx` line + flush-left sub-bullets + blank lines до/после
- Step line: `- [label] <duration|distance> <target> [cadence]`
- Targets per sport: Run → `% LTHR` или `% Pace`, Ride → bare `%` (FTP implied) или `Z\d+`, Swim → `% Pace`. **`Z\d+` без квалификатора резолвится в power zones** (валидно для Ride, ломает Run/Swim).
- «Swim-регрессия 2026-04-30» = parse-failure-induced steps-strip: если парсер не справился с description, Intervals дропает `workout_doc.steps`. С валидным native-form это не происходит.

**Реализация** (`data/intervals/dto.py:PlannedWorkoutDTO.to_intervals_event`):
- Helper'ы `_sanitize_label` / `_render_duration` / `_render_distance` / `_render_target` / `_render_step` / `_render_native_description`.
- `_sanitize_label`: вырезает любые digit-led токены (`\b\d+\w*\b`) — парсер хватает первый numeric как duration; реальный triggering label из prod: `Drill: 50 fingertip drag + 50 free`. Для Run/Swim дополнительно стрипает `Z\d+`.
- `to_intervals_event` теперь сетает `event.description = native render` для всех спортов **кроме** `_NO_TARGET_SPORTS = {"Other"}` (зарядки/yoga/mobility — у них нет intensity-target'ов, native-грамматика их не выражает; для них работает существующий путь в `workout_cards.py` через top-level description с URL).
- `workout_doc.description` (Garmin Connect note slot) продолжает нести AI rationale, без изменений.

**Тесты** (`tests/db/test_ai_workouts.py`): 21 новый тест на helper'ы (sanitization edge cases, duration/distance/target formats per sport, repeat-block invariants, full description render). Старые тесты, утверждавшие `event.description is None`, переписаны под новый контракт.

**Backfill:** `scripts/repush_ai_workouts_with_native_desc.py` — one-shot скрипт обходит указанный диапазон дат, выбирает AI Run/Ride/Swim тренировки (Other пропускает — у `compose_workout` свой description path с HTML URL), реконструирует `PlannedWorkoutDTO` из echoed `workout_doc.steps` (нормализуя enrichment-conflicts: zero'ит `duration` на distance-степах и parent repeat-группах, иначе валидатор отбивает), вызывает `update_event` чтобы перепушить с native description. Использован 2026-05-12 для завтрашних Run + Swim тренировок user 1.

**Probe-инструмент:** `scripts/probe_intervals_swim_regression.py` — ad-hoc верификатор грамматики Intervals (sport=swim/run/ride scenarios, history coexistence, timestamp-suffix naming для side-by-side compare). Сохранён как утилита для будущих regression-проверок Intervals API.

---

## Intervals.icu HR corridor schema — `value` → `start` rename (2026-05-12)

**Trigger:** атлет сообщил что Garmin часы показывают bpm коридоры расходящиеся ~2.3% от ожидаемых (LTHR на часах 168 vs system 172). Расследование §12 `docs/WORKOUT_ABSOLUTE_TARGETS_SPEC.md` показало: Intervals' FIT-export маршрутизирует payloads с полем **`value`** в режим «Lap HR / zone-mapped» (часы клампят к **своим** локальным зонам), а с полем **`start`** — в «Instant HR / absolute corridor» (часы показывают точный bpm-диапазон). Наш codebase исторически слал `{value, end}` → drift bite.

**Single-character фикс:** rename `value` → `start` в HR/power/pace corridor dicts. Затронуло:
- `bot/prompts.py` — `_zones_block` builder (5 occurrences для Run/Ride/Swim examples) — Claude теперь генерирует `start` directly
- `data/intervals/dto.py` — `WorkoutStepDTO` field comments + `_render_target` reads `start` + `_check_steps_have_targets` validator accepts `start`
- `data/ramp_tests.py` — все step `pace`/`power` dicts в Run + Ride ramp protocols
- `mcp_server/tools/ai_workouts.py` — `suggest_workout` docstring examples (Run HR, Ride power, Swim pace)
- `tests/db/test_ai_workouts.py` — fixtures и assertions

Тесты регрессионно покрывают rename (51 кейс, все green). Спека `docs/WORKOUT_ABSOLUTE_TARGETS_SPEC.md` (commit `437fa0b`) фиксирует empirical findings — четыре schema-attempt'a (units=bpm, start_bpm/end_bpm, UI dropdown survey, finally `{start, end}`), watch-face verification протокол, decision matrix (Phase A «server-side `%X → absolute` converter» moot — `start/end` corridor закрыл root cause без перевода в bpm/watts/sec).

**Implication:** athlete'ы с auto-detect-drift'ом LTHR на часах теперь получают точные коридоры независимо от watch-side настроек. `actor_update_zones` обновляет system LTHR → Intervals пересчитывает FIT для всех будущих событий автоматически (см. §10 «Phase B (auto-regen) — moot»).

**Open quirks (не блокеры)**:
- Swim UI display хардкодит `min/km` (игнорирует `sport_settings.pace_units: "SECS_100M"`) — не наш баг, см. §13.6.A
- `update_event` не триггерит async-enrichment (`zoneTimes/normalized_power/polarization_index`), только `create_event` — backfill через update сохраняет storage корректно но без UI-aggregated полей, см. §13.6.B
- ⏳ Bike power discrepancy pending end-to-end verification на реальном power meter, см. §13.6.C

---

## ML race projection — Phase 1 (2026-05-11)

> **Removed 2026-12-18** — see «ML features removed» above. The text below is history.

Per-discipline regression model (Run/Ride/Swim) that turns current/projected wellness state into race-day splits with 90% confidence intervals. Spec: `docs/ML_RACE_PROJECTION_SPEC.md`.

- **Schema:** migration `b8c9d0e1f2a3` adds `fitness_projection.sport_info JSONB NULL`. Webhook FITNESS_UPDATED ships `sportInfo` array with future-projected per-sport `{eftp, wPrime, pMax}` — Mode 2 reads `current_eftp` at race date from this column. Pre-migration rows stay NULL; refresh-driven backfill via webhook cadence (no actor needed).
- **ORM helpers:**
  - `FitnessProjection.get(user_id, race_date)` — single-row lookup for Mode 2.
  - `FitnessProjection.sport_info_by_type(sport_type, key)` — typed reader for the sportInfo blob.
  - `data/ml/race_features.py:_compute_sport_ctl_series(activities_df, sport, tau=42)` — pandas-batch EMA over `icu_training_load` with sport filter (per-sport CTL not in webhook payload, computed locally). Batch-only (one pass over all activities, returns date-indexed series) — efficient for training-set construction where it would otherwise re-fetch SQL per row. Kept inline in the feature module since the ORM-method form turned out to have zero callers (training/inference both work off the same pre-fetched DataFrame).
- **Feature engineering** (`data/ml/race_features.py`):
  - `build_dataset(user_id, discipline)` — walks all qualifying activities (`moving_time ≥ 25min`, sport-filtered), builds feature rows + target. Target: `sec/km` for Run, `watts` (NP preferred over avg_power) for Ride, `sec/100m` for Swim.
  - `build_inference_features(user_id, discipline, target_date, target_hr, distance_m, overrides=...)` — state row at target_date + discipline-specific features. `overrides` allow Mode 2 to inject projected CTL/ATL/eFTP + scaling factor for per-sport CTL.
  - State features (§6.1): CTL/ATL/TSB, per-sport CTL trio (Run/Ride/Swim), HRV, RHR, recovery_score, 7d sleep/stress means, 28d compliance mean.
  - Discipline features (§6.2): target_hr, distance, elevation_per_km, is_race, cumulative_90d, recent_high_intensity_14d. Ride adds: current_eftp, critical_power, w_prime, p_max, is_indoor. Swim adds: is_pool. XGBoost handles missing values natively — sparse Garmin / pre-2026-04-11 wellness rows pass through as NaN.
  - `MIN_EXAMPLES=30` per discipline before training is attempted.
- **Training** (`data/ml/race_train.py`):
  - `train_user_model(user_id, discipline)` — XGBRegressor (n=200, depth=4, lr=0.05) + walk-forward `TimeSeriesSplit` CV for out-of-sample MAE/R². Bootstrap residuals (500 resamples, OOB on each) → empirical 90% prediction interval.
  - Artefact: `joblib.dump({model, residuals, feature_names, discipline, user_id, trained_at, metrics})` → `static/models/race_{user_id}_{discipline}.joblib`.
  - Heavy imports (xgboost / sklearn / joblib) deferred to function body — API/bot processes don't pay import cost.
  - Raises `InsufficientDataError` (caller logs+skips) when sample count below `MIN_EXAMPLES`.
- **Inference** (`data/ml/race_predict.py`):
  - `predict_splits_with_ci(user_id, mode, race_date, race_distance_*_m, target_hr_*)` returns §9.2 envelope: `{mode, race_date, days_to_race, splits, not_available, warnings, generated_at}`.
  - Mode 2 reads `FitnessProjection.get(race_date)` for `ctl/atl/eftp` overrides; if today's wellness has CTL, computes ratio for proportional per-sport CTL scaling (per-sport CTL not in webhook). CI inflated by `sqrt(days_to_race / 30)` — bounded at 1.0 minimum.
  - Cold-start: `_load_model` raises `ModelNotTrained`, discipline lands in `not_available[]` + warning. Mode 2 with no `FitnessProjection` row falls back to Mode 1 state + emits `no_fitness_projection` warning.
  - Per-leg duration: Run `pred × distance/1000`, Swim `pred × distance/100`, Ride omitted (power-only — duration not derivable, Phase 2 will add an avg_speed sub-model).
- **MCP tool** (`mcp_server/tools/race_projection.py:get_race_projection`):
  - Auto-fills `race_date` from `AthleteGoal.get_by_category(RACE_A)` when empty.
  - Error envelopes (§9.3): `no_race_date` / `invalid_race_date` / `race_date_in_past` / `no_distance` / `model_not_trained`.
  - Registered in `mcp_server/server.py`. Tool count: 59 → 60.
- **CLI:** `python -m cli train-race-models <user_id>` trains all three disciplines sequentially, prints MAE/R² + `InsufficientDataError` skips per-line.
- **Actor + scheduler:** `actor_retrain_race_models(user)` co-tenant of `actor_retrain_progression_model` in `scheduler_ml_retrain_job` (Sun 03:00 Belgrade, isolated `ml_retrain` Dramatiq queue + dedicated `ml-worker` container `--threads 1 --processes 1` — see issue #348). `time_limit=600s, max_retries=0` — same retry semantics as progression actor (skip to next Sunday rather than mid-week retry on stale data).
- **Prompt (chat):** `bot/prompts.py:_STATIC_PROMPT_CHAT` (cache segment #1) gained `## Race projection` section with triggers ("прогноз", "как пойду гонку", "if I raced today", "что покажу"). Instructs Claude to use Mode 1 for hypothetical/check-in queries vs Mode 2 for upcoming A-race, communicates CI ranges as honest signal, and warns against faking output when `available=False`.
- **Prompt (weekly):** `SYSTEM_PROMPT_WEEKLY` step 8 instructs the weekly actor to call `get_race_projection(mode="race_day")` IFF the athlete has a RACE_A goal in 30-200 days, render a single line «🏁 Race-day прогноз ({event_date}): Swim … · Bike … · Run … → ~total (±N мин)» inside the 📈 Прогресс section, and skip silently on `available=False` (cold-start). Distance hints provided inline (Sprint 750/20000/5000, Olympic 1500/40000/10000, 70.3 1900/90000/21100, IM 3800/180000/42200). One extra Claude tool call per Sunday cron, ≈+$0.005/user/week.
- **Tool whitelist:** `tasks/tools.py:WEEKLY_TOOL_NAMES` and `bot/tool_filter.py` `analysis` group both include `get_race_projection` (chat path keyword filter would otherwise drop it under "race"/"гонка" matches). `tests/test_tool_filter.py` total-count assertion bumped 55 → 56.
- **Tests:** `tests/ml/test_race_features.py` (31 cases — target construction, sport-filtered CTL EMA, state row composition, inference overrides, z1-dominated unit ×13, recovery-jog combined ×9, pipeline-integration guards ×2), `tests/ml/test_race_predict.py` (16 cases — CI shape, physiological floor clamp, inflation widening, Mode 2 fallback, cold-start, quality gate ×7), `tests/mcp/test_race_projection.py` (7 cases — error envelopes, auto-fill from RACE_A goal, success envelope, model_below_acceptance reason). All hermetic via `unittest.mock.patch`.

### Phase 1.5 z1-filter (2026-05-11, refined with TSS gate 2026-05-12)

Recovery-jog Run activities drop out of the training set so the model doesn't learn «athlete in OK form ran 6:30/km» from a fluff easy run. **Combined check** — `_is_recovery_jog(hr_zone_times, tss)` requires BOTH:
1. `_is_z1_dominated`: ≥70% of recorded HR time in Z1 (zone-composition primitive).
2. `tss < RECOVERY_TSS_CEILING=40`: short / low-load.

**TSS gate added 2026-05-12** after empirical retrain showed zone-only filter broke pro athletes who do structured 80/20 base. Calibration (numbers per discipline=Run):
- Athlete A (60% Z1-dominated, recovery jogs avg TSS~25): pre-fix R²=−75 → post-zone-only R²=−0.06 ✓
- Athlete B (pro, 80/20 base; 58% Z1-dominated, base avg TSS~70): pre-zone-only R²=+0.44 → post-zone-only R²=+0.04 (broke!) → post-TSS-gate expected to recover.

Filter call-site in `build_dataset` gated on `sport == "Run"` (Ride uses `is_indoor` + power corridor, Swim has no zone splits). Missing zone data OR missing TSS → keep the activity (don't filter what we can't safely classify). Log line surfaces drop count per training run for debugging. Run-only by spec §6.3.
- **Acceptance bar (user 1, spec §12.3):** Run MAE ≤ 10 sec/km / R² ≥ 0.50, Ride MAE ≤ 15W / R² ≥ 0.40, Swim MAE ≤ 8 sec/100m / R² ≥ 0.30. Below — block deploy, raise feature quality.
- **Phase 2 deferred:** scenario engine («miss 2 weeks», «+10% volume», custom CTL target), webapp CTL trajectory chart, race-specific Ride/Swim calibration (await ≥10 non-Run race events), cross-athlete pool model.

### Skipped from spec (audit-driven)

- **`ml/` root directory** — used existing `data/ml/` convention (alongside `progression.py`).
- **`race_projections` audit table (§13.2)** — Phase 2, post-race calibration manual until accumulated race events justify auto-trigger.
- **Weather features (§17)** — Phase 2; race-day weather unknown for forecast.
- **Backfill `wellness.sport_info` for pre-2026-04-11 dates** — one-off operation, run only if Ride MAE > 15W threshold; not blocking Phase 1.
- **`athlete_settings.mmp_model` JSON column** — data already in atomic columns (`critical_power` / `w_prime` / `p_max`), no JSON wrapper needed.

---

## CTL projection consolidation (2026-05-11)

Project had three near-duplicate CTL "when will I hit target" projectors drifting apart over time. Consolidated to one math source.

- **Problem:** `predict_ctl` MCP tool (used by morning report) calculated `ramp_per_week` via **endpoint-difference** `(newest − oldest) / span × 7`; the webapp Dashboard Goal-tab (`/api/dashboard/goal-progress`) calculated the same thing via **numpy.polyfit linear regression** on 14d. Same athlete, same target, slightly different ETA depending on surface — classic drift. (Note: Intervals.icu's own `fitness_projection` table is the canonical Banister-impulse-response curve; orthogonal — answers "what CTL will I have in N days?" not "when will I hit X CTL?")
- **Fix:** `mcp_server/tools/ctl_prediction.py:predict_ctl` rewritten as a thin wrapper over `data.metrics.project_ctl_target`. Both surfaces now share one polyfit-based projector.
  - Response shape preserved 1-to-1 (`current_ctl/target_ctl/sport/ramp_rate_per_week/data_days/estimated_weeks/estimated_date/confidence/note/error`) — Claude's morning prompt formats the dict directly into «достигнешь 75 CTL к 12 июня», changing keys would silently break the rendered line.
  - Sport filter preserved (per-sport CTL from `wellness.sport_info`).
  - Reason mapping: `insufficient_data → {error}`, `already_at_target → {note: "Target already reached!"}`, `flat/declining → {note: "CTL is declining or flat..."}`, success → full envelope with `estimated_date` + confidence heuristic (`high` ≥14d span, `low` ramp > 7, else `medium`).
- **Tests:** new `tests/mcp/test_ctl_prediction.py` (9 cases — error envelopes, reason mapping ×4, confidence heuristic ×2). Underlying `tests/metrics/test_ctl_projection.py` (18 cases) still covers the math.

### What's NOT consolidated

- **`fitness_projection` table** (Intervals.icu webhook) is the upstream Banister curve, read by the race-plan service. Not a competing projector — it ships future CTL/ATL/eFTP.

---

## Post-activity card enrichment + zone bars (2026-05-11)

Post-activity Telegram notification (`tasks/formatter.py:build_post_activity_message`) rewritten from a HRV-only summary (6-10 lines, no Swim content) to a layered, signal-gated card that surfaces every data class already in the DB. Webapp Activity detail page (`/activity/:id`) regained full-width labelled zone bars (`ZoneChart` chart.js wrapper → `ZoneBar` with new `size="detail"` variant).

- **Layered formatter blocks** — each self-gates on data presence, so Swim/Other (no HRV) still produce a populated card:
  - Header: emoji + sport + duration + **distance** (km / m sub-km) + **↑elevation** + TSS.
  - 💓 HR (avg–max from `ActivityDetail.max_hr`) + ⚡power (avg/NP for Ride) / 🏃pace (Run, derived from `moving_time / distance`) / 🏊pace/100m (Swim).
  - **EF · Decoupling · VI** with traffic-light emoji (🟢 <5%, 🟡 5-10%, 🔴 >10%, `abs()` for negative drift per `docs/knowledge/decoupling.md`).
  - DFA a1 / Ra / HRVT1 / Da (legacy blocks, kept).
  - **🌡 Weather** from `ActivityWeather` (temp, feels-like when delta ≥1°C, 💨 wind km/h with 8-octant direction RU/EN, headwind% when ≥25%, 🌧/❄️ precipitation). Skipped for indoor.
  - **PI** (polarization index) for activities ≥60 min — sub-hour workouts don't carry meaningful distribution signal.
  - **📊 CTL · ATL · TSB snapshot** from `ActivityDetail.{ctl,atl}_snapshot` (Phase 1 webhook capture).
  - **🏆 Achievements** from `activity_achievements` — all four Intervals.icu types since 2026-12-22 (issue 525), one FTP line first, no line cap. Originally BEST_POWER + FTP_CHANGE only, capped at 4.
  - **Zone bars** (HR + Power for Ride, HR + Pace for Run, HR for Swim) — Unicode block chars (█▏▎▍▌▋▊▉) computed in eighths so sub-1%-width zones still render a sliver instead of disappearing, padded to fixed `_BAR_WIDTH=18` with `░` (the "не во всю длину" fix) + per-zone label row `Z1 32m · Z2 14m`.
- **Actor wiring** — `_actor_send_activity_notification` (`tasks/actors/activities.py`) now fetches `ActivityDetail`, `ActivityWeather`, and a tenant-scoped `select(ActivityAchievement).where(user_id, activity_id)` list in the same sync session as the existing `Activity`/`ActivityHrv` reads. Achievement notification stays as a separate actor (`actor_send_achievement_notification`) — accept the double display for an outage safety net (см. design discussion 2026-05-11; confirmed 2026-12-22). The double display is the normal case for today's activity with a record, not a rare one.
- **Tenant guard** — explicit `if activity_row.user_id != user.id: return` after the Activity fetch. `ActivityDetail` and `ActivityWeather` have no `user_id` column (transitive FK scoping), so a stray Dramatiq replay with a foreign `activity_id` could otherwise render that tenant's data into THIS user's chat. Defense in depth on top of the FK chain — per security review §Medium.
- **Webapp `Activity.tsx`** — old `ZoneChart` (50px chart.js bar inside a padded card) replaced with `ZoneBar size="detail"` wrapped in a single full-width surface. All three bars (HR / Power / Pace) live in one card so the spacing reads as a unit. `ZONE_COLORS` extended 5 → 7 (blue/green/amber/orange/red/magenta/purple); `ZONE_LABELS` extended to Z7. Modulo color fallback cycles if Intervals ever ships an 8th zone. `ZoneChart.tsx` deleted (dead after replacement).
- **`format_pace`** — switched truncation → rounding so 290.6 s/km → 4:51 (not 4:50). Affects derived paces in the new card; ramp-test path already feeds an int, so no behavioral change there.
- **i18n** — `ощущается → feels` / `встречный → headwind` added to `locale/en/.../messages.po`, compiled via `pybabel compile`.
- **Tests** — `tests/api/test_notifications.py::TestPostActivityEnrichment` (27 cases: distance/elevation, EF/decoupling thresholds, weather, polarization gating, achievements (all four types, sort by window, no cap), zone bars (proportional + full-width padding), legacy signature). `tests/tasks/test_activity_actors.py::TestActivityNotificationTenantGuard` — tenant-mismatch regression. All 83 in the affected suite pass.
- **HRV status no longer gates the card (#510, 2026-12-22)** — `_actor_send_activity_notification` used to return silently when the FIT analysis of a Run/Ride ended as `no_rr_data` / `too_short` / `low_quality` (a rule from the HRV-only message, before this rewrite). On production that hid the card for about 88% of Run/Ride activities (1661 of 1890 in 90 days, 39 users). The check is removed: these activities get the same card as Swim, without the DFA / Ra / HRVT1 / Da lines, and a ramp test gets the ramp message with a reason taken from the status (`no_rr_data` → no RR intervals, use a chest strap; `low_quality` → noisy RR signal; `too_short` → `too_few_points`). `_actor_update_analityc_tables` now clears thresholds and Ra when a rerun has none, so a failed reprocessing cannot leave old values in the card or trigger a zone auto-update. Not done here: a second notification when data arrives later (#529) and the AI text of `POST_WORKOUT_REPORT_SPEC.md`. Tests: `tests/tasks/test_activity_actors.py::TestActivityNotificationHrvStatus`.
- **Out of scope** — Plan compliance % surfacing in the card (would need a `paired_event_id` → `ScheduledWorkout` lookup; defer until a use case emerges).

---

## Editable athlete age (2026-05-11)

`users.age` had zero writers in app code — was set manually via `psql` / `cli shell`. Made editable from Settings → Athlete Profile, mirroring the CTL-target editing pattern.

- **Backend:**
  - `User.update_age(user_id, age)` — new `@dual` classmethod on `data/db/user.py`. Mirrors `User.update_sports` structure (commit-inside, no refresh).
  - `AthleteProfilePatchRequest` (`api/dto.py`) — `age: int | None = Field(ge=18, le=90)`. Bounds chosen to cover the realistic triathlete population (incl. masters) without blocking either end.
  - `PATCH /api/athlete/profile` (`api/routers/athlete.py`) — `require_athlete` (demo → 403), `model_fields_set` semantics so omitting a field never silently clears it, `logger.info` audit (`"PATCH /api/athlete/profile by user_id=%d: fields=%s"`). Response echoes the validated input (`{"age": body.age}`) — `update_age` is a straight column write with no transform/trigger, so the round-trip refetch was dropped after Copilot flagged the `None`-on-refetch ambiguity; revisit if a future field needs DB-side normalization.
  - Multi-tenant safety: `user_id` always derived from `get_data_user_id(user)`. Request body has no `user_id` field; pydantic ignores unknowns by default.
- **Frontend:** `webapp/src/pages/Settings.tsx`
  - `EditableNumberRow` gained optional `min`/`max` props (defaults `0`/`200` preserve all existing CTL-target callers exactly — no behavior change).
  - New `patchProfile({age})` helper — optimistic update + rollback on error. No monotonic-seq guard (unlike `patchGoal`) — single editable field, accept rare desync if two PATCHes race; revisit if more profile fields land here.
  - `<Row label="Age">` replaced with `<EditableNumberRow min={18} max={90} disabled={isDemo}>`.
- **i18n:** `settings.profile.{age_edit_hint, save_failed}` + `settings.editable_number.{error_invalid, error_out_of_range}` (interpolates `{{min}}`/`{{max}}` so the component stays bound-agnostic) ru/en. `EditableNumberRow` calls `useTranslation()` directly — hook is safe in a sibling function component.
- **Tests:** `tests/api/test_athlete_profile.py` — 8 tests: empty body 400, age set, explicit null, bounds ×2 (DTO-level `ValidationError`), audit log format, **+ TestClient integration tests** pinning the endpoint to `require_athlete` (demo → 403, athlete → 200). The TestClient gate is the regression guard against future swaps to `require_viewer` (the unit tests bypass `Depends` so they'd miss that).
- **Cache invalidation:** `bot/prompts.py` two-segment caching invalidates only the dynamic tail (`render_athlete_block`) — `athlete_age` lives there, not in the static prefix. Other readers (`/api/auth/me`, MCP tools/resources, `AthleteThresholdsDTO`) hit DB on each call. No extra wiring needed.
- **No migration** — `users.age` column already exists.

---

## Race-goal cleanup (issue #323) — all 4 strands complete (2026-05-09)

End-to-end cleanup of `athlete_goals` after the table accumulated a mix of orphan fields (`disciplines` JSON column, never read), hardcoded defaults (`sport_type="triathlon"` set unconditionally on Intervals webhook sync), and a single-anchor UX where Settings showed only one goal even though athletes routinely have multiple A/B/C in a season.

### Strand A — Backend cleanup

- **Schema:** migration `z6a7b8c9d0e1` drops `athlete_goals.disciplines` column (`batch_alter_table` + reversible downgrade). Round-trip up/down/up clean.
- **Helper:** `data/sport_map.py:resolve_race_sport_type(raw)` + `RACE_SPORT_TYPES` frozenset — race-goal sport_type enum (`triathlon`/`duathlon`/`aquathlon`/`run`/`ride`/`swim`/`fitness`). Distinct from the activity-canonical `INTERVALS_TO_LOWER` map (`Ride`/`Run`/`Swim` only) because race goals can be multi-sport.
- **`AthleteGoal.upsert_from_intervals` + `suggest_race`:** both now require `sport_type: str` kwarg; resolved via `resolve_race_sport_type(event.type)` (Intervals webhook path) or `resolve_race_sport_type(sport)` (Claude `suggest_race` path). On the **update** branch, `sport_type` is intentionally NOT overwritten — user-edits via Settings (Strand B) win, Intervals re-sync logs an `info` divergence note. No data migration: existing `sport_type="triathlon"` rows stay; user fixes via Settings.
- **DTO:** `AthleteGoalDTO.disciplines` field removed; `category: str | None = None` added (Strand C).
- **`_to_dto`:** module-level helper consolidating ORM → DTO mapping. One edit point for new columns.

### Strand B — Edit `sport_type` via Settings

- **PATCH endpoint:** `AthleteGoalPatchRequest.sport_type` Pydantic Literal (server-validated against the 7 enum values). Router rejects explicit `null` with HTTP 400 (schema is NOT NULL; only field-absence leaves the column untouched). `update_local_fields` extends with `sport_type: str = _UNSET` sentinel param + ORM-layer `RACE_SPORT_TYPES` enum guard (defense-in-depth for CLI/direct callers).
- **Frontend:** dropdown `<select>` between Date and CTL Target rows in each goal card. Optimistic update + monotonic-seq rollback (existing pattern). RU/EN i18n: `settings.goal.sport_type` + `settings.goal.sport_type_options.{triathlon,duathlon,aquathlon,run,ride,swim,fitness}`.
- **Pydantic-Literal ↔ frozenset drift guard:** `tests/test_sport_map.py:test_pydantic_literal_matches_resolver_enum` introspects `AthleteGoalPatchRequest.model_fields["sport_type"]` and asserts the Literal args equal `RACE_SPORT_TYPES`. Catches the case where someone adds a new sport_type but forgets one of the two Python sources.

### Strand C — List ALL goals in Settings

- **New endpoint:** `GET /api/athlete/goals` → `{"goals": [{id, category, event_name, event_date, sport_type, ctl_target, per_sport_targets}, ...]}`. Sorted by `event_date ASC` (nearest race first). Auth: `require_viewer` (read-only OK for demo session — they see owner's goals on the read-only tour). PATCH on the same router stays on `require_athlete` (write blocked for demo).
- **ORM helper:** `AthleteGoal.get_goals_for_settings(user_id, today)` — returns ALL active future goals, no max-2 cap (different from `get_goals_for_prompt`). Past races filtered out (not editable).
- **Frontend:** Settings page now maps over `goals: AthleteGoal[]` and renders one card per goal. Each card has its own `patchGoal(goalId, patch)` invocation; rollback restores the entire array snapshot. Category badge `RACE_A/B/C` rendered in accent color above each event name; localized via `settings.goal.category.*` i18n keys.
- **`auth_me.goal`:** kept for legacy callers (still single-anchor for `Dashboard.tsx`'s `has_goal` gate). Settings page no longer reads it — separated into its own fetch.
- **TestClient regression guard:** `test_get_endpoint_uses_require_viewer_not_require_athlete` wires the route through FastAPI `dependency_overrides` so a future revert to `require_athlete` would fail-fast.

### Strand D — RACE_A + nearest race in Claude's prompts

> Superseded by #537 (2026-12-22): the prompts and the resource list every active goal, `get_goals_for_prompt` is removed.

- **Helper:** `AthleteGoal.get_goals_for_prompt(user_id, today)` returns 0/1/2 DTOs:
  - **0** — no future races. Render «Goal: не задана».
  - **1** — only one future race, OR RACE_A IS the nearest race. Single-line.
  - **2** — RACE_A exists AND nearest is a different event (typically a B/C tune-up before the season A). RACE_A first, nearest second.
- **Prompt templates:** `SYSTEM_PROMPT_V2` (morning), `SYSTEM_PROMPT_WEEKLY`, `_ATHLETE_BLOCK_TEMPLATE` (chat) — replaced single `Goal: {event} ({date})` line with `{goals_block}` placeholder rendered via `_render_goals_block(goals)`. Two-goal shape includes a focus-hint: «Goals (focus on RACE_A; mention nearest only if directly relevant to today)».
- **MCP resource:** `athlete://goal` updated to render both events (with `RACE_A:` / `Nearest:` labels) when 2 goals returned, single block when 1.
- **Token cost:** ~+30 tokens in `dynamic_tail` cache segment for two-goal case. No effect on prefix-cache hits (segment-tail invalidation only).

### Tests

- `tests/test_sport_map.py` — 30 tests on resolver: canonical enum, capitalization, Intervals aliases, empty/None, unknown→fitness, output-in-enum invariant, Pydantic-Literal drift guard.
- `tests/db/test_athlete_goal.py` — 16 tests across 3 classes: `TestUpsertFromIntervalsSportType` (insert/update/no-stomp), `TestGetGoalsForPrompt` (0/1/2 shapes + per-user scoping), `TestGetGoalsForSettings` (all-active, sort, past-filtered, dto-carries-category, per-user).
- `tests/api/test_athlete_goal.py` — 21 tests (PATCH endpoint + ORM `update_local_fields`): partial update, explicit-null clear, sport_type set/null/literal-rejected/combined, ORM enum guard.
- `tests/api/test_athlete_goals_list.py` — 6 tests (GET endpoint): empty, single, multi-preserve-order, resolution helper, demo-role-read, TestClient `require_viewer` wiring guard.
- `tests/bot/test_render_goals_block.py` — 5 unit tests on the renderer (no DB / async): empty, single-line, two-goal block with focus-hint, sport_type rendering.
- `tests/bot/test_prompts_zones.py` — bulk-replaced 18 patches `get_goal_dto` → `get_goals_for_prompt` (semantic equivalence verified).

**Total:** ~25 files, +780/−340 lines, 170 tests passing.

### Decisions log

- **No data migration for existing `sport_type="triathlon"`** — user fixes via Settings dropdown (Strand B). Heuristic re-resolve from Intervals would be brittle (most events have `type="Run"` etc., even for triathlon races where Intervals lacks a multi-sport activity type).
- **`require_viewer` not `require_athlete` on GET** — demo's read-only tour needs to see owner's goals. PATCH stays on `require_athlete`.
- **Two-goal cap in `get_goals_for_prompt`** — three+ goals would bloat the system prompt. RACE_A + nearest covers «strategic anchor + tactical context» without chatter. **Reversed 2026-12-22 (#537):** all active goals are listed, `get_goals_for_prompt` is removed.
- **Pydantic Literal + frozenset duplication accepted** — codegen across Python/TS/JSON would be heavyweight; the drift-guard test is cheap and effective for the Python side.

### Known follow-ups (not blocking)

- M2: per-sport CTL inputs render unconditionally regardless of `sport_type` (e.g. swim/bike inputs visible for `sport_type="run"` goal). UX polish.
- M3: shared `patchSeq` across all goal cards — failed late PATCH on goal A could roll back goal B's optimistic update via the snapshot. Per-goal seq map would fix.
- M4: frontend doesn't re-sort `goals` (trusts server `event_date ASC`). Defensive sort guard cheap.
- L2: empty `goals.length === 0` hides the entire section — no «Add goal» CTA. Chat hint at the bottom still says «use /race in the bot».
- L3: race-goal sport_type enum exists in 5 places (Python frozenset, Pydantic Literal, TS union, dropdown options array, prompt rendering — last one indirect). Drift-guard tests cover Python side.
- L5: `auth_me.goal.sport_type` is forward-compat (webapp doesn't read it from there).
- H1: pre-existing — `Dashboard.tsx` still reads `auth_me.goal` for `has_goal` gate. Cleanup before fully retiring legacy single-goal field on `auth_me`.

---

## OAuth bootstrap backfill — Phase 1+2 complete

- Chunk-recursive `actor_bootstrap_step`, `CHUNK_DAYS=30`, cursor state in `user_backfill_state`.
- Fast-path today + settings + goals + 14d-workouts + year-long slow-path.
- `GET /api/auth/backfill-status` + `POST /api/auth/retry-backfill` with dual cooldown 7d/1h + 1h anti-spam rate limit.
- CLI `bootstrap-sync`.
- `scheduler_watchdog_bootstrap` cron every 10 min with 3-kick escalation to `watchdog_exhausted`.
- Empty-import sentinel with 1h cooldown.
- `last_error` allowlist sanitization for UI.
- HRV ordering fix via inline `process_wellness_analysis_sync` in chronological loop.
- Webapp `BackfillSection` progress bar + 7-state button machine.
- See `docs/OAUTH_BOOTSTRAP_SYNC_SPEC.md`.

---

## Webhook dispatchers — 10/10 implemented

`WELLNESS`, `CALENDAR`, `SPORT_SETTINGS`, `FITNESS`, `APP_SCOPE`, `ACHIEVEMENTS`, `ACTIVITY_UPLOADED`, `ACTIVITY_UPDATED`, `ACTIVITY_ANALYZED` (2026-11-25: manual TSS edit fires it — routed to the UPDATED path; since #486 both recalculate the per-sport load when it changed), `ACTIVITY_DELETED` (2026-12-18, #519: our copy is deleted; 2026-12-24, #554: also when Intervals.icu answers 200 with a hidden record — decision 25 in `PER_SPORT_LOAD_SPEC.md`).

### Strava signature (`actor_rename_activity`)

Behind two gates: global kill-switch `STRAVA_SIGNATURE_ENABLED` (in actor) + per-user allowlist `STRAVA_SIGNATURE_USER_IDS` (CSV in env, default `{1}`, checked at dispatch in `_dispatch_activity_uploaded`). Allowlist keeps the queue clean — non-allowlisted tenants don't enqueue 5-min-delayed no-ops every upload. Renames Intervals.icu activities on `ACTIVITY_UPLOADED` with `{sport_emoji} {descriptor}` title (e.g. `🏃 Easy Run 10k`) and a 2-3 sentence AI description ending with `→ endurai.me`; idempotent via `_SIGNATURE_MARKERS` (`"endurai.me"`, legacy `"Readiness"`).

---

## User-memory facts — Phase 1 complete

Long-term traits via `user_facts` table.

- `UserFact.save_with_cap` append-with-cap — per-topic `TOPIC_CAPS` dict `injury=5` / `health=5` / default 3 + global hard cap 200, race-safe via a per-user `pg_advisory_xact_lock` (#241) + `SELECT ... FOR UPDATE` on the topic. It locks the `users` row before the facts, like `erase_user_data`, and refuses a save for an inactive user (#548).
- 5 MCP tools `save_fact` / `list_facts` / `deactivate_fact` / `reactivate_fact` / `get_fact_metrics` in `tracking` group.
- Two-segment cache split in `bot/prompts.py` — `get_static_system_prompt()` + `render_athlete_block(user, language, *, include_facts=True)` each with its own `cache_control: ephemeral` marker so `save_fact` invalidates only the ~240-tok tail, not the ~780-tok static prefix.
- Inline undo-button registry `_UNDOABLE_TOOLS` in `bot/main.py` — `🗑 Забудь это` after `save_fact`, `↩️ Вернуть` after `deactivate_fact`, direct MCP call from `fact_undo` callback without re-inference; TTL = next-chat-msg cleanup + 10-min `job_queue.run_once` fallback.
- Workout handlers widened filter to union with `_UNDOABLE_TOOL_NAMES` so `save_fact` inside `/workout` still surfaces undo.
- See `docs/USER_CONTEXT_SPEC.md`.

---

## Post-onboarding hey-message (issue #258)

`scheduler_onboarding_hey_job` cron hourly 09:00–21:00 picks athletes with `user_backfill_state.status = 'completed'` AND `finished_at` 24-48h ago AND `hey_message IS NULL`. `actor_send_onboarding_hey` does mark-first via `UserBackfillState.mark_hey_sent` (RETURNING-guarded) so a parallel actor cannot double-send. Text is i18n-localized in `tasks/formatter.py:build_onboarding_hey_message`.

---

## Achievement persistence

`ACTIVITY_ACHIEVEMENTS` webhook now persists `icu_achievements[]` (BEST_POWER PRs with full `point` index span) plus a synthetic `FTP_CHANGE` row when `icu_rolling_ftp_delta != 0` into the new `activity_achievements` table (migration `u1b2c3d4e5f6`). `ActivityAchievement.save_bulk` is idempotent via `UNIQUE(user_id, activity_id, achievement_id)`; raw achievement dict preserved in `extra` JSONB for forward-compat with future Intervals.icu types. Save runs BEFORE Telegram notification — outage doesn't lose data; persistence error is logged + Sentry-captured but doesn't block the realtime ping. Source of truth for the upcoming social-share UI (power PR / FTP-update lists).

---

## Webhook data capture — Phase 1

Migration `b3d4e5f6a7b8`, see `docs/WEBHOOK_DATA_CAPTURE_SPEC.md`. Three new persistence paths:

1. **`activity_weather` table** (FK to activities, populated from ACTIVITY_UPLOADED when `has_weather=True` via `ActivityWeather.upsert_from_dto`).
2. **7 new columns on `activity_details`** (`carbs_used`, `rolling_ftp`, `rolling_ftp_delta`, `rolling_w_prime`, `rolling_p_max`, `ctl_snapshot`, `atl_snapshot`) populated from ACTIVITY_ACHIEVEMENTS via the new `ActivityDetail.patch(_UNSET sentinel)` partial-upsert.
3. **4 MMP columns on `athlete_settings`** (`critical_power`, `w_prime`, `p_max`, `mmp_ftp`) populated from SPORT_SETTINGS_UPDATED.mmp_model — only Ride sport_settings carries the block.

**Skipped from spec:** `trimp` (already on `activity_details`), `achievements_json` (redundant with `activity_achievements` table). **Backfill CLI deferred** — applies on new webhooks going forward; historical rows stay NULL until a separate backfill task lands.

---

## HRV — single-algorithm collapse (issue #307)

Retired the AIEndurance HRV baseline. Code path collapses to a single algorithm — Flatt & Esco.

- `data/metrics.py:rmssd_ai_endurance` deleted.
- `config.HRV_ALGORITHM` env var + `.env.example` line removed (no longer choosing).
- `_actor_calculate_hrv` returns a single `RmssdStatusDTO` (was `dict[Literal["flatt_esco","ai_endurance"], ...]`); `_actor_update_hrv_analysis` writes only the `flatt_esco` row.
- `GET /api/wellness-day` response shape: `hrv` is now the HRV block directly (was `{primary_algorithm, flatt_esco, ai_endurance}`). `HRVData` interface in `webapp/src/api/types.ts` deleted; `WellnessResponse.hrv` now typed as `HRVBlock`.
- `mcp_server/tools/hrv.py:get_hrv_analysis` simplified — drops `algorithm` parameter, returns the Flatt/Esco block at the top level.
- Webapp `Wellness.tsx`: HRV `TabSwitcher` removed; renders `HRVBlockView` directly. `useState`/`TabSwitcher` import dropped.
- `mcp_server/resources/athlete_profile.py`: AIEndurance line removed from prompt-resource text.

**Schema preserved.** `hrv_analysis.algorithm` stays in the composite PK; historical `algorithm='ai_endurance'` rows are not deleted, just never read. Lets us bring the algorithm back as a per-user opt-in later without a migration if the chronic-fatigue use case re-emerges.

**Tests:** `TestRmssdAiEndurance` class deleted from `tests/metrics/test_metrics.py` (3 tests). `TestActorCalculateHrv` and `TestActorUpdateHrvAnalysis` rewritten to single-algo shape (drops 4 dual-algo tests). 99 tests still green in metrics + actors.

---

## Webhook data capture — Phase 2

Migration `c4d5e6f7a8b9`, see `docs/WEBHOOK_DATA_CAPTURE_SPEC.md` Phase 2. Three nullable columns on `activity_details` populated from ACTIVITY_UPLOADED inline:

- `warmup_time_sec` (INT) — `activity.icu_warmup_time`
- `cooldown_time_sec` (INT) — `activity.icu_cooldown_time`
- `polarization_index` (REAL) — `activity.polarization_index`

`ActivityDTO` extended with the three matching optional fields. `ActivityDetail.patch` extended with `_UNSET`-default kwargs. `_dispatch_activity_uploaded` now builds a single `upload_patch` dict (skipping `None`) for trimp + Phase 2 fields and calls `ActivityDetail.patch` once — Phase 1 trimp behavior preserved, three new fields land in the same call. Backfill deferred (spec §6 marks Phase 2 backfill as "⚠ Не срочно"); historical rows stay NULL until a separate backfill PR lands.

---

## Bot-chat gate (issue #266)

`users.bot_chat_initialized` flag tracks whether the user has actually opened a chat with the bot — Login Widget signups land with `False` because Telegram bots can't initiate chats. Set `True` in `bot/main.py:start` and `handle_my_chat_member` MEMBER transition. Read by:

- `TelegramTool._suppress` — skips send when False.
- `POST /api/intervals/auth/init` 412 gate (`{error: "bot_chat_not_initialized", bot_username}`).
- `GET /api/auth/me` for the frontend (`<BotChatBanner/>` sticky banner + `<OnboardingPrompt/>` "press /start" CTA + Settings deep-link).

Self-healing in `tasks/tools.py:_post_with_retries`: 400 with `description ∈ {chat not found, user is deactivated, peer_id_invalid}` clears the flag (guarded — only when failing chat_id matches `self.user.chat_id`, so broadcast typos can't poison the wrong row).

Sentry scrubbing extended with `bot\d+:[A-Za-z0-9_-]{30,}` regex so leaked Telegram URLs in httpx errors get redacted before they hit GitHub-issue auto-creation.

---

## ATP Phase 3 — personal-patterns prompt enrichment (2026-05-07)

Closing the long-pending Phase 3 finishing work, see `docs/ADAPTIVE_TRAINING_PLAN_SPEC.md` §3.

- `data/personal_patterns.py` (new) — `compute_personal_patterns(user_id, days_back=90) → dict` aggregator over `training_log`. Always returns `entries_total`/`entries_complete`; aggregate fields populated only at `entries_complete >= MIN_COMPLETE_ENTRIES` (30). Single SQL query, no persistence.
- `mcp_server/tools/training_log.py:get_personal_patterns` — refactored to thin wrapper. Eliminated previous double-query insufficient-data path.
- `bot/prompts.py` — added `_render_personal_patterns` + `{personal_patterns_block}` slot in `_ATHLETE_BLOCK_TEMPLATE`. `render_athlete_block` now fans out `AthleteSettings.get_thresholds`/`AthleteGoal.get_goal_dto`/`AthleteSettings.get_all`/`compute_personal_patterns`/`UserFact.list_active` via `asyncio.gather` (parallel). `_safe_compute_personal_patterns` wraps the patterns coro in try/except — a transient DB error drops the patterns block, never breaks the chat prompt.
- Weekly report already had `get_personal_patterns` in the whitelist; now Claude actually has data to call it on.
- **Deviation from spec:** no cron, no persistence (originally proposed Sunday 18:00 weekly cron + `personal_patterns` table). Compute is sub-millisecond, parallel-fetched with the rest of the athlete block. Doc'd inline in spec §«Периодический анализ» with the rationale.

---

## Ramp test Run — pace-driven protocol + pipeline fixes (2026-05-07)

Run ramp test rebuilt around pace as control variable (HR/DFA observed). See `docs/ADAPTIVE_TRAINING_PLAN_SPEC.md` §«Фаза 4».

**Triggers** (`tasks/utils.py:RampTrainingSuggestion`): added `tsb > -10` and `recovery_score >= 70` gates; default `sports = ["Run", "Ride"]` (was Run only). Detector skips deep-fatigue / low-recovery days that produce noisy DFA fits.

**Run protocol** (`data/ramp_tests.py:build_ramp_steps_run`): 10 work steps × 3 min, `pace.units = "%pace"`, ladder 85→130% of athlete's threshold. Replaced fixed-LTHR ladder. Intervals.icu converts `%pace` to absolute pace using athlete's `threshold_pace`; Garmin renders the resulting target on the watch.

**Critical fix:** `data/intervals/dto.py:to_intervals_event` now sets `event.target = "PACE"` automatically when Run/Swim has pace-targeted terminal steps (new `has_pace_steps` property). Without this Intervals.icu defaults to `AUTO` → HR for Run, and Garmin **silently drops** pace cells from the workout step view. Verified live with the owner's account on 2026-05-07.

**Pipeline fixes:**
- **Fix A** — `_is_ramp_test_activity` (`tasks/actors/activities.py`) gains AiWorkout fallback. Defense-in-depth against missed `CALENDAR_UPDATED` webhook; `AiWorkout` is our local record written at `actor_push_workout` time.
- **Fix B** — `_ramp_failure_advice` (`tasks/formatter.py`) emits actionable next-step guidance per `diagnose_hrv_thresholds` code (`too_few_points` → "30+ min work phase", `noisy_fit` → "treadmill", `positive_slope` → "check chest strap", etc.). Surfaces as `💡 {advice}` line under the failure reason.
- **Fix C** — `User.detect_threshold_drift` bootstrap path: single sample with `R²>0.85` and `|drift|>10%` triggers alert. Avoids waiting for sample #2 on stale config (the first ramp test after setup would otherwise be wasted). Mirrored in `build_ramp_test_message` button condition.
- **Fix F** — `actor_update_zones` extended to push Run `THRESHOLD_PACE` alongside `LTHR`. Drift detection runs over `ActivityHrv.hrvt1_pace` (string `"M:SS"`/km, parsed via `parse_pace_to_sec`). Same gating as LTHR (≥2 sample standard / 1 sample bootstrap). Push converts our DB `sec/km` → Intervals.icu API `m/s` via `1000 / sec_per_km`. The "Update zones" button now lights up when either metric drifts.

**OAuth scope impact:** unchanged — `SETTINGS:WRITE` already required for LTHR push, threshold_pace rides on the same scope.

---

## Ramp drift — HRVT2 mapping fix + latest-only logic + recalibrated protocol (2026-05-08)

Three coupled changes that landed together. Spec context lives in `docs/ADAPTIVE_TRAINING_PLAN_SPEC.md` §«Threshold drift detection».

**1. HRVT1→HRVT2 semantic fix.** `actor_update_zones` previously pushed `ActivityHrv.hrvt1_hr` (aerobic threshold, DFA α1=0.75) into Intervals.icu's `lthr` field — but Intervals' `lthr` field semantically equals LTHR = HRVT2 = anaerobic threshold (α1=0.50). Result: Z3-Z7 zones in Intervals were calibrated against the wrong physiological point, sliding all training zones ~13% lower than intended (Z4 SubThreshold → effectively Z2 by real load). Fix: drift detector and actor now push **HRVT2 HR** to `lthr` and **pace at HRVT2** to `threshold_pace`. Affected: `data/db/user.py:detect_threshold_drift`, `tasks/actors/athlets.py:actor_update_zones`, `tasks/formatter.py:build_ramp_test_message`.

**2. Latest-only drift detection.** Replaced the `≥2 samples + avg-drift > 5%` standard path + `1 sample bootstrap (R²>0.85, drift>10%)` path with a single rule: **latest valid ramp test, gated by `|drift|>5%` AND `R²≥0.7`**. The 3-sample average was smoothing real progress away (after a successful test that shifted thresholds 8%, the rolling avg with two older samples still showed only 3-4% — under gate). `R²≥0.7` is a gentler quality gate than the bootstrap's 0.85 (R²=0.72 was common in real ramps), but tied to the latest test only — no avg dilution. `DriftAlertDTO`: `measured_avg → measured`, `tests_count` removed.

**3. New schema field — `hrvt2_pace`.** Migration `v2c3d4e5f6a7` adds `activity_hrv.hrvt2_pace` (nullable string, `"M:SS"` format). The DFA detector (`data/hrv_activity.py:detect_hrv_thresholds`) now interpolates pace at both HRVT1 and HRVT2 via the same speed↔HR linear regression that previously yielded only `hrvt1_pace`. Drift detector reads `hrvt2_pace` for the THRESHOLD_PACE alert. Old rows have `hrvt2_pace = NULL` until reprocessed.

**4. Run ramp protocol recalibration.** `data/ramp_tests.py:_RUN_RAMP_PCT` changed from `[85..130]` (10 steps) to `[80..115]` (8 steps), CD shortened 10→7 min. Old protocol implicitly assumed `threshold_pace ≈ HRVT1 pace` (so step 10 at 130% landed near LT2). After the HRVT2 mapping fix, `threshold_pace` IS pace at HRVT2 — step 10 at 130% would translate to ~3:41/km (raw 130% velocity above LT2), unrealistically fast. New ladder: step 5 = 100% = HRVT2 exactly; steps 6-8 (105-115%) push α1 below 0.5 cleanly without forcing a bail-out at unachievable paces. Total workout: 41 min (was 50).

**5. Pace formatting in zones notification.** `tasks/actors/athlets.py:actor_update_zones` now renders `THRESHOLD_PACE` updates as `Threshold pace Run: 4:55/km → 4:47/km` instead of raw seconds. Reuses `tasks.formatter.format_pace` (also consumed by the morning-report drift line in `tasks/actors/reports.py`).

**6. CLI: `reprocess-ramp-test`.** New command `python -m cli reprocess-ramp-test <user_id> <activity_id> [--push]` for back-filling `hrvt2_pace` on existing ramp tests post-migration. Re-runs `detect_hrv_thresholds` against stored `dfa_timeseries` + `work_segments`, patches **only** `hrvt2_pace` (other threshold fields untouched to avoid float-rounding drift). With `--push`, dispatches `actor_update_zones` so the new HRVT2-aligned values flow to Intervals.icu in one shot.

**Migration path for existing users:** apply `v2c3d4e5f6a7`, run `reprocess-ramp-test --push` per-user against their last valid Run ramp activity. The first updated zones notification will show big jumps (e.g. `LTHR 152 → 172`) — intentional, reflecting the corrected HRVT1→HRVT2 mapping.

---

## Zones tool reshape + FTP drift detection (2026-05-08)

Issue #313 fix. Spec: `docs/ZONES_FIX_SPEC.md`. Two coupled changes shipped in one PR.

**1. `get_zones` MCP tool reshape.** Original tool wrote a single untagged `power_zones` key in a per-sport loop — last sport won, athletes with both Stryd Run power (FTP=366W) and Bike power (FTP=208W) lost one side. Plus `min_w`/`max_w` were emitting raw `%FTP` boundaries from DB (per `data/db/athlete.py:33` units contract) as if they were absolute watts — internally inconsistent. Same shape bug in `pace_zones`. Fix: sport-tagged keys (`power_zones_bike` / `power_zones_run`, `pace_zones_run` / `pace_zones_swim`), dual-unit zone objects with both `min_pct/max_pct` (raw %) and `min_w/max_w` (or `min_sec_per_km`/`min_sec_per_100m`). New helpers `_dual_unit_power_zones` / `_dual_unit_pace_zones` in `mcp_server/tools/zones.py`. Sentinel `999` collapses to «no upper bound» cleanly. Untagged `power_zones`/`pace_zones` keys dropped (no in-repo consumers per Q5 audit). `bot/prompts.py:_zones_block` left alone — already correct (treats power zones as %FTP with explicit `units: %ftp` label).

**2. FTP drift detection — Ride.** Mirrors the LTHR/threshold_pace pattern: pushes `pow at HRVT2` (Coggan FTP ≈ pow at LT2 ≈ pow at HRVT2) to Intervals' `ftp` field. Pushing `hrvt1_power` (older shape) would under-shift cycling zones the same ~13% way HRVT1→`lthr` did.

- New schema column `activity_hrv.hrvt2_power FLOAT NULL` (migration `w3d4e5f6a7b8`, chains off `v2c3d4e5f6a7`).
- Detector (`data/hrv_activity.py`) extends the existing power↔HR regression with a parallel `hrvt2_power` interpolation, gated on `hrvt2_hr_safe` (the bound-checked HRVT2). Upper bound for HRVT2 raised to 800W (HRVT1's 500W ceiling is too tight for strong cyclists at FTP).
- New helper `_drift_alert_ftp(sport, hrvt2_power, r_squared, config_ftp)` in `data/db/user.py`, same `|drift|>5%` ∧ `R²≥0.7` gate. Branch added to `detect_threshold_drift` (Ride only).
- `actor_update_zones` (`tasks/actors/athlets.py`): new elif `metric == "FTP"` → push `client.update_sport_settings(sport, {"ftp": new_value})` + persist locally + notify «FTP Ride: 208 → 240 W».
- Formatter (`tasks/formatter.py:build_ramp_test_message`) shows HRVT2 power on the HRVT2 line and renders «текущий FTP» drift line for Ride ramps.
- MCP tool `activity_hrv` exposes `hrvt2_power` in `get_threshold_analysis` + `get_thresholds_history` (M5 fix continuation).
- CLI `reprocess-ramp-test` patches both `hrvt2_pace` (Run) and `hrvt2_power` (Ride). Idempotent. `--push` only when activity is the latest valid ramp for its sport.

**Test coverage:** `TestDriftAlertHelpers` +5 unit cases (`_drift_alert_ftp`), `TestFtpDrift` +5 integration cases via SQL, `TestActorUpdateZones.test_ftp_alert_pushes_watts`, `TestBuildRampTestMessage` +3 Ride/FTP cases, **new file `tests/mcp/test_zones.py`** (18 tests for the reshape — closes the previously-zero coverage on `get_zones` output shape, surfaced in §2 Q7 audit), **new file `tests/mcp/test_update_zones.py`** (8 tests — closes the Q4 gap where the MCP tool that pushes raw FTP/LTHR had no test coverage).

**Migration path for existing users:** apply `w3d4e5f6a7b8`, run `python -m cli reprocess-ramp-test <user_id> <activity_id> --push` against the latest valid Ride ramp activity. The notification will report «FTP Ride: <old> → <new> W» if drift fires.

---

## Ramp test protocol rebuild + drift detection upgrade (2026-05-08)

Six coupled changes shipped under one PR. Specs: `docs/RAMP_TEST_BIKE_SPEC.md` (protocol design), `docs/DFA_REGRESSION_METHODOLOGY_SPEC.md` (analytical pipeline + deferred sigmoid rewrite).

**1. Bike ramp protocol rebuilt.** Replaced static `RAMP_STEPS_RIDE` constant (6 steps, 65→103% FTP, uneven 7-8% increments — α1 didn't penetrate 0.5 cleanly, R²=0.62 typical) with `build_ramp_steps_ride()`: 2-phase WU (5min @ 50% + 5min @ 60% FTP) → 11 work steps × 3min @ 60-110% (uniform 5%) → final 1 × 4min @ 120% «push to failure» (deliberate 10% jump — calibration-trap insurance for athletes with undercalibrated FTP) → CD 10min @ 50%. Total 57 min. Three points below HRVT1 (≈75% FTP) for clean linear-fit at α1=0.75. Run protocol unchanged from previous PR (8 work steps × 3min @ 80→115%).

**2. Builder signature `(steps, warnings)`.** Both `build_ramp_steps_run` and `build_ramp_steps_ride` now return a tuple — second element accumulates per-test warnings (default fallback used: Run 295 s/km, Bike 200W; Run treadmill cap exceeded). Consumers (`tasks/utils.py:plan_ramp`, `mcp_server/tools/ramp_tests.py:create_ramp_test_tool`) updated. Workout rationale baked with §6 description templates (equipment list, pacing guidance, failure signals, cadence/cooling for bike).

**3. Drift detection switched from relative to absolute gates.** `data/db/dto.py` defines `DRIFT_LTHR_BPM = 3`, `DRIFT_PACE_SEC_PER_KM = 5`, `DRIFT_FTP_WATTS = 5`. The flat 5% relative gate was clinically too loose for LTHR (8 bpm at LTHR=160) and tighter than power-meter repeatability for FTP (10 W at 200W). Helpers `_drift_alert_lthr` / `_pace` / `_ftp` in `data/db/user.py` rewritten; `_drift_button_status` mirror in `tasks/formatter.py`.

**4. R² 3-tier confidence + auto-update.** `DRIFT_R2_HIGH = 0.85` triggers `actor_update_zones` automatically without user button (zones change silently with audit log line «Auto-update zones dispatched ...»). `0.70 ≤ R² < 0.85` shows the «Обновить зоны» button (current default UX). `R² < 0.70` only emits a soft hint. `build_ramp_test_message` returns `(msg, show_button, auto_update_fired)`; activities actor dispatches auto-update on the third flag.

**5. Phase-aware test cadence.** `RampTrainingSuggestion._staleness_threshold_days` reads `AthleteGoal.get_all`, picks the **nearest upcoming** active goal (not `get_active` which returned RACE_A first regardless of date — broke the «RACE_A in 200d + RACE_B in 7d» case). Returns: `None` (suppress) if ≤14 days to nearest race, `BASE_PHASE_CADENCE_DAYS=56` if ≤56d, `BUILD_PHASE_CADENCE_DAYS=42` else, or `DEFAULT_CADENCE_DAYS=30` if no active goal. Replaces the hardcoded 30-day staleness check.

**6. DFA detector E1+E2+E3 quality gates.**
- **E1**: `data/hrv_activity.py` slope sign sanity check now logs warning on positive slope (was silent return None) — physiologically α1 must monotonically fall with HR, positive slope = corrupt RR data.
- **E2**: Power bound check (50 < pow < 500/800W) emits explicit warning when out of range (was silent skip). Same for `np.linalg.LinAlgError` exception path.
- **E3**: New schema columns `hrvt1_confidence` / `hrvt2_confidence` (migration `x4e5f6a7b8c9`). Per-threshold confidence combines local point density (n_local in α1 ∈ ±0.15 of crossing) with global R² via `_per_threshold_tier(n, r²)` — `high` if `n≥5 AND r²≥0.85`, `medium` if `n≥3 AND r²≥0.70`, else `low`. Stored + exposed via `get_activity_hrv` MCP tool. **Drift gate keeps R²-based logic unchanged in this PR** — switching to per-threshold tier is part of the deferred H1 (sigmoid fit + per-step steady-state averaging) per `docs/DFA_REGRESSION_METHODOLOGY_SPEC.md` §3.

**Test coverage:** `TestRampAutoUpdateWiring` (3 tests guarding the auto-update dispatch), `TestPhaseAwareCadence` (7 tests covering peak/taper/base/build/multi-goal/inactive), `TestPerThresholdTier` (5 unit cases) + `TestPerThresholdConfidenceInDetectorOutput` (1 e2e), `TestActivityHrvCRUD.test_per_threshold_confidence_round_trip` (ORM mapping pin), and various boundary rewrites for the absolute-units switch. All 269 tests in the focused suite green.

**i18n updates:** new keys in `locale/en/LC_MESSAGES/messages.po` for «Зоны обновлены автоматически (high confidence)», plus pre-existing leak fix for «✅ Зоны обновлены», «ℹ️ Drift не обнаружен, зоны актуальны» in `tasks/actors/athlets.py` (pre-existing bug found during review, fixed in same PR).

**Migration path:** apply `x4e5f6a7b8c9`, no manual reprocessing needed. New columns default NULL on old rows; populated on next ramp test. Pre-existing migration `w3d4e5f6a7b8` (hrvt2_power) still requires `reprocess-ramp-test --push` for back-fill if needed (separate, earlier in this branch).

---

## Weekly changelog publisher — PR1 + PR2 complete (2026-05-10)

End-to-end implementation of `docs/WEEKLY_CHANGELOG_SPEC.md`. Athlete-facing «What's new» digest auto-generated weekly from merged PRs and published as a GitHub Discussion in `Announcements`; webapp sidebar shows an unread-badge link until the athlete clicks.

### PR1 — backend actor + cron

- **Actor:** `tasks/actors/changelog.py:actor_publish_weekly_changelog` (sync Dramatiq, `max_retries=0`). Pipeline: GitHub REST `pulls?state=closed&base=main` (paginated, stops once `updated_at < since`) → pre-filter (drop `chore|ci|build|test|docs:` regex, `user.type=='Bot'`, `SKIP_AUTHORS` allowlist, `skip-changelog`/`internal`/`dependencies` labels, non-`main` base, dedup on `(title.lower(), sha1(body[:200])[:8])`) → top-50 by `merged_at desc` → Claude `config.CLAUDE_MODEL` (max_tokens=4096, effort `low` via `config.CLAUDE_EFFORT_SINGLE_SHOT`, no sampling params — migrated 2026-09-22, Sonnet 5.5 2026-10-02, Sonnet 5.6 2026-12-24; body trunc at 1500 chars + `... [truncated]`) → if Claude returns `NO_USER_FACING_CHANGES` skip → GraphQL `createDiscussion` mutation. Fail-soft on every branch — `{"status": "skipped_error", "stage": ..., "error": ...}` plus `sentry_sdk.capture_exception`, never raises. Status return values: `skipped_disabled` / `skipped_no_prs` / `skipped_all_filtered` / `skipped_internal` / `skipped_already_published` / `skipped_error` / `published`.
- **Cron:** `bot/scheduler.py:scheduler_publish_weekly_changelog_job` (Sun 15:00 Belgrade, `misfire_grace_time=7200, coalesce=True`). 4h buffer before the weekly report (Sun 19:00) so the owner can patch the Discussion by hand if Claude misfires.
- **Idempotency by week:** before publishing, the actor calls `fetch_latest_discussion()` (sync GraphQL helper, mirrors the FastAPI endpoint) and checks if the latest Discussion is within the last 7d 12h (`now - timedelta(days=7, hours=12)`). The 12h padding is in the past direction — it widens the window to catch a Discussion that's *just over* 7 days old when cron fires N seconds late (jitter). A flat `-7d` cutoff would have produced a duplicate on every late-firing Sunday. Lookup is best-effort: a GraphQL failure logs a warning and falls through to publish (worst case a duplicate, recoverable via `gh`).
- **Env vars (opt-in):** `CHANGELOG_REPO_ID` and `CHANGELOG_DISCUSSION_CATEGORY_ID` default to empty in `config.py`; production values for `radikkhaziev/triathlon-agent` (`R_kgDORnuZCQ` / `DIC_kwDORnuZCc4C8reQ`) live in `.env.example` and must be copied into prod `.env` to enable publishing. Empty defaults protect forks from accidentally publishing into the upstream repo's Announcements category. Also gated on `GITHUB_TOKEN` and `ANTHROPIC_API_KEY` non-empty (M2 from review — empty Anthropic key shouldn't burn a GitHub fetch first).
- **CLI:** `python -m cli publish-changelog [--force]` — manual trigger, idempotent by default, `--force` bypasses the lookup. Cron always runs without `--force`.
- **Tests:** 26 cases in `tests/tasks/test_weekly_changelog.py`. Pre-filter table-driven (10), prompt truncation (3), title formatting (2 — same-month + cross-month), end-to-end status branches (8 incl. concrete frozen-time title `неделя 04–10 мая 2026` to lock the C1 7-day Mon-Sun fix from review), idempotency (5 incl. boundary at 7d 0m and 7d 13h to lock the `-12h` padding constant). Sentry capture-fixture asserts `capture_exception` fires on each error branch.

### PR2 — REST endpoint + webapp link

- **Endpoint:** `api/routers/changelog.py:get_latest_changelog` — `GET /api/changelog/latest`, `require_viewer`. GraphQL `discussions(first:1, categoryId, orderBy:CREATED_AT desc)`. Returns `{url, title, published_at}` or 404 if no Discussion. **1h in-process cache** for both 200 AND 404 (a fresh repo with no Discussion yet would otherwise burn a GraphQL call per page load until first publish lands). **`asyncio.Lock` single-flight** on cache miss — concurrent requests at TTL boundary share one upstream fetch instead of fanning out to GitHub (per Copilot review #335). Lock pattern: check cache → acquire lock → re-check cache → upstream fetch → release. 503 + `Retry-After: 300` on GitHub upstream failure — must go on the `HTTPException(headers=...)`, not the `Response` object, because FastAPI replaces body with error JSON and drops `response.headers`. Module-level `_CACHE` dict — fine on single-worker uvicorn; `# NOTE` comment flags Redis migration trigger when `--workers N` flips.
- **Webapp:** shared `webapp/src/hooks/useChangelog.ts` — `useState` + `useEffect` + module-level `_inFlight: Promise | null` singleton (исторически — для Sidebar + BottomTabs More-menu делящих один fetch; после Halo-port'а единственный потребитель — `HaloSidebar`, но singleton сохранён для long-lived tab freshness + future surfaces, без двойного fetch на каждый mount). Hook gated on `useAuth().isAuthenticated` (H1 from review — without the gate the centralized `apiFetch` 401 handler force-redirects unauthenticated users on `/login` to `/login`, breaking login flow). Compares `cl.url` to `localStorage["changelog.last_seen_url"]`; renders a `● What's new` link **only** when unread (visual-debt avoidance — постоянная эмодзи-ссылка для not-readers = noise, §10 deviation). Click → `localStorage.setItem` (wrapped in `try/catch` for Safari private mode `QuotaExceededError`, H2 from review) + `setUnread(false)` → link disappears in-session.
- **Placement (post-Halo-port):** legacy `Sidebar.tsx` + emoji `BottomTabs.tsx` More-menu удалены в Halo-серии (Phase M1/F1/F16). Сейчас changelog-link рендерится в `webapp/src/components/halo/HaloSidebar.tsx` (desktop ≥md, тот же `flatMap` injection сразу после `/plan` byte-identical) + mobile inline ink-teaser на `webapp/src/pages/Wellness.tsx` после `TopBar` (только сегодня + только при unread+changelog) — заменил мобильный More-menu, которого больше нет в Halo `HaloBottomTabs` (4-tab strip).
- **Types:** `webapp/src/api/types.ts:ChangelogLatest` interface.
- **i18n:** `sidebar.whats_new` — «Что нового» / «What's new».
- **Tests:** 9 cases in `tests/api/test_changelog_routes.py` — happy path shape, 404 empty, 1h cache (200), 1h cache (404), 503+Retry-After header survives, 503 doesn't poison cache, disabled→404 without GitHub call, demo viewer reads, **cache shared across users** (M1 from review — two stub user_ids, assert single GraphQL call to lock the «one Discussion per repo, global cache» contract).

### Decisions log (deviations from spec)

- **§4 hard-drop regex narrowed** to `chore|ci|build|test|docs:` (was `+perf|style|refactor`). `perf:` улучшения user-facing («дашборд в 3× быстрее»), `style:` чаще про UI Tailwind, `refactor:` иногда меняет UX. Trust Claude's «only what athlete notices» rule; +5-7k tokens worst-case ≈ $0.02/week.
- **§4 dedup key** changed to `(title.lower().strip(), sha1(body[:200])[:8])` — stacked PRs with same title but different bodies survive, while accidental re-merges (POC #318/#320 byte-identical title and body) collapse.
- **§5 body truncation** 500 → 1500 chars + `... [truncated]` suffix. Our PR bodies are 800-1500 chars («What was done / How to verify» template) — 500 cut exactly the «How to verify» block, where Claude reads user-facing impact. With top-50 cap: ~$0.04-0.06/week worst-case (was «<$0.01/week» in spec §12; new range ~$2-3/year still negligible).
- **§10 sidebar** — unread-only via localStorage, NOT permanent emoji link. Visual-debt avoidance for athletes who don't read changelogs.
- **§13 idempotency padding** — `-7d 12h` cutoff (NOT `-6d 12h` as initially suggested in review; that direction shrinks the window and worsens late-jitter). Caught by boundary tests during fix-cycle.
- **§9 cache 404** — endpoint caches the «no Discussion yet» state too, not just happy path. Cheap protection against fresh-repo page-load amplification.
- **Copilot review #335 fixes** — opt-in defaults (`config.py:""`) so a fork with `GITHUB_TOKEN` doesn't accidentally publish into the upstream Announcements; `LATEST_DISCUSSION_QUERY` extracted to `data/github.py` (no actor↔API coupling); `asyncio.Lock` single-flight against thundering herd on cache miss; CLI help text aligned with actor padding (`~7d 12h`); a11y `aria-label` with unread signal + `sidebar.unread` i18n key.
- **Dual-viewport placement (post-Halo-port)** — link rendered right after `/plan` in `halo/HaloSidebar.tsx` (desktop ≥md) + as inline ink-teaser on `pages/Wellness.tsx` (mobile, replaces deleted `BottomTabs.tsx` More-menu — Halo `HaloBottomTabs` — 4-tab strip без More по F1/F16 IA decision). Single fetch per session via `useChangelog` hook + module-level singleton Promise сохранён.

### Operational follow-ups (organizational, not code)

- §16 step 3 — 4 weeks observation after first real cron run, tune prompt if Claude output drifts.
- §15.2 — owner enables GitHub email notification on `Announcements` category (one-click in repo settings) so athlete comments don't go unread.
- §15.3 — empirical decision on a predefined emoji-section allowlist after 3-4 real publications.

### Phase 2 (deferred until trigger)

- Bilingual single Discussion with `<!--LANG-SEPARATOR-->` (§11). Trigger: first active EN athlete (`SELECT COUNT(*) FROM users WHERE is_active AND athlete_id IS NOT NULL AND language = 'en'`).
- Email digest opt-in (`User.email_digest_optin` column). Only if requested.
- Inline Markdown rendering (vs current open-in-new-tab). Overkill without explicit ask.

### Skipped (consciously)

- §12 `ApiUsageDaily.increment` cost tracking — single weekly call ≈ $0.04-0.06, not worth the sync-helper churn. Add later if cost monitoring becomes useful.
- §15.5 dedup across weeks — superseded by weekly idempotency at the actor level (Wed manual + Sun cron no longer overlap).

### POC artifacts

POC Discussion #334 was created manually 2026-05-09 to validate the end-to-end flow before writing the spec. Deleted via `gh api graphql` 2026-05-10 as part of deploy prep so the first legitimate cron run isn't blocked by the idempotency check. Repo ID + Category ID resolved during the POC are now baked into `config.py` defaults.

---

## Weekly report archive — PR1+PR2+PR3 complete (2026-05-10)

End-to-end fix for the long-standing «Sunday weekly report disappears from chat» bug. Telegram returns `ok=true` to `sendMessage` for Claude's ~4 KB markdown but the recipient never sees it on some weeks (visible-text limit + opaque spam heuristic). Solution: persist the markdown server-side in a new `weekly_reports` table, swap the chat send to a short notification + WebApp button into the webapp's archive view. The chat becomes a pointer; the archive is the source of truth.

### PR1 — backend storage + actor wiring

- **Schema:** migration `bb8c9d0e1f2a` adds `weekly_reports` (`id`, `user_id` FK, `week_start DATE`, `content_md TEXT`, `model TEXT`, `generated_at TIMESTAMPTZ`). UNIQUE on `(user_id, week_start)` is the idempotency anchor — cron coalesce / manual rerun / watchdog re-kick all resolve to UPSERT, never duplicate. Composite index `ix_weekly_reports_user_week_desc` on `(user_id, week_start DESC)` drives the history list endpoint (PR2). FK without `ON DELETE CASCADE` — auditable history that survives user deactivation.
- **ORM:** `data/db/weekly_report.py` with three `@dual` methods. `upsert` uses Postgres `ON CONFLICT DO UPDATE` — atomic, no SELECT-then-update race. `RETURNING cls` + project-wide `expire_on_commit=False` keeps the detached row readable post-commit; no `session.refresh` needed (would only add a round-trip). `now_utc` materialised once so INSERT and ON CONFLICT branches stamp identical `generated_at`. `list_for_user(user_id, *, limit, before)` is the cursor-paginated read for the history endpoint — strict `<` semantics on `week_start` so the cursor row never echoes across pages. `get_one(user_id, week_start)` — single-row lookup, scoped by `user_id` from auth (path's `week_start` is a filter, never a tenant key).
- **Actor split:** extracted `tasks/actors/reports.py:generate_and_save_weekly_report(user) → (content_md, week_start) | None` — the «generate via Claude+MCP and persist» path. `actor_compose_weekly_report` is now a thin wrapper that calls the helper, and on success builds preview + WebApp button + Telegram send. CLI shares the same helper without touching Telegram.
- **Persist-before-send:** `WeeklyReport.upsert` runs BEFORE `tg.send_message`, so the original Telegram-drop bug no longer loses content — the archive is durable regardless of chat delivery.
- **Chat send:** notification label «📊 Недельный отчёт готов» + extracted preview + inline keyboard with `web_app` button → `{API_BASE_URL}/weekly/<iso_monday>`. Stays well under 4 KB (notification text ~250 chars), so the original drop-bug surface is gone in addition to being durable.
- **Preview helper:** `data/weekly_preview.py:extract_weekly_preview` — leaf-module pure function, no DB / network / secrets surface, safe for both router and actor to import without dragging dramatiq+sentry+MCPTool. Anchor regex `^[\s#*_>\-]*📊` + `re.MULTILINE` matches «📊 Итог недели» heading at line-start (allowing `**📊 …`, `## 📊 …`); rejects inline 📊 mentions in body text. Fallback path skips leading `#` headings, `---`/`===` dividers, blank lines until prose. Returns `—` placeholder when anchor matched but document is heading-only (rather than echoing `Итог`). Strips bold/italic markdown, truncates at word boundary with ellipsis (`rstrip(" .,;:…—")` + `…`).
- **Model name single-source:** `MCPTool.WEEKLY_MODEL: ClassVar[str] = CLAUDE_MODEL` (`config.py`, `claude-sonnet-5-6` since 2026-12-24) — read by the API call AND stored in `weekly_reports.model`. Eliminates drift between the hardcoded literal and the actual Claude model used. `ClassVar` annotation matches the `_TG_400_PERMANENT_SUBSTRINGS` precedent in the same file.
- **Tests:** 21 cases across `tests/db/test_weekly_report.py` + `tests/data/test_weekly_preview.py`. ORM: upsert idempotency (insert + overwrite + audit-bump), cursor pagination strict-`<`, cross-tenant isolation on both `list_for_user` and `get_one`, sync-path round-trip via `asyncio.to_thread` (so the sync `@dual` branch isn't dead-untested). Preview: anchor path, line-start-only anchor (rejects inline 📊), bold-before-emoji `**📊`, `## 📊` heading, fallback skips `#`/`---`/blank, heading-only → `—` placeholder, word-boundary truncation.

### PR2 — REST endpoints

- **List:** `GET /api/weekly-reports?limit=20&before=<iso>` — returns `{items: [{week_start, preview, generated_at}], next_before}`. `next_before` is the oldest row's `week_start` when the page filled the limit (more history available); `null` means end-of-history. Hard cap `limit ≤ 50` via `Query(le=50)` — anything above returns 422. Server-renders `preview` from `extract_weekly_preview(content_md)` so the list payload stays small (21 cards × ~220 chars ≈ 5 KB vs 21 × full markdown ≈ 80 KB).
- **Detail:** `GET /api/weekly-reports/{week_start}` — full markdown + `model` + `generated_at`. FastAPI auto-parses `week_start` as `date`; malformed string → 422 before our code runs. Cross-tenant defence: 404 (not 200) for a week that exists but belongs to another user.
- **Auth:** both `require_athlete` — own-history-only, no demo read-through. Weekly summaries reference `user_facts` (injuries, family context) so demo cross-read would leak athlete-private context that the rest of the dashboard already gates on athlete identity.
- **Tests:** 10 cases in `tests/api/test_weekly_reports_routes.py`. List: empty-state, ordering, `next_before` set when page fills, `before` cursor returns older rows, limit-above-cap → 422, cross-tenant isolation. Detail: full content round-trip, 404 on missing, 404 on cross-tenant, 422 on malformed ISO date.

### PR3 — webapp archive UI + chat-link restoration

- **Routes:** `/weekly` (list) and `/weekly/:weekStart` (detail), both gated by `dataRoute(...)` so the existing onboarding/sports gates apply.
- **List page** (`webapp/src/pages/WeeklyReports.tsx`): infinite-scroll via `Load more` button + cursor `before`. Each card = Mon-Sun range + 3-line preview + chevron. Empty-state copy «No weekly reports yet — first arrives Sunday evening». Per-page error rendered inline below the list so the first page stays readable instead of collapsing into a full-screen error on a `Load more` failure.
- **Detail page** (`webapp/src/pages/WeeklyReport.tsx`): `react-markdown@^9` rendered with custom Tailwind component overrides (h1/h2/h3, p, ul/ol/li, strong/em, hr, code, a) — project doesn't ship the typography plugin so we override per-element. Prev/next chevrons shift the URL by ±7 days; `next` disabled when it'd land on a future Monday. Malformed path / missing report → 404-state with «Back to list» CTA. Trade-off: prev/next don't pre-validate existence (would require an extra API call or a `neighbours` field on the detail response), so one click can land on an empty week — accepted for API minimalism.
- **Navigation:** `/weekly` added to `ALL_NAV_ITEMS` between `/plan` and `/settings`. После Halo-port `HaloSidebar` (desktop ≥md) рендерит его напрямую из `ALL_NAV_ITEMS` (legacy `Sidebar.tsx`/`BottomTabs.tsx` More-menu удалены; mobile `HaloBottomTabs` не содержит `/weekly` — это desktop-only route, доступен с мобилы только по прямой ссылке или из связанных surfaces).
- **Types & i18n:** `WeeklyReportListItem` / `WeeklyReportListResponse` / `WeeklyReportDetail` in `webapp/src/api/types.ts`. i18n keys `nav.weekly` + `weekly.{title,empty,load_more,loading_more,error_load,not_found,back_to_list,prev_week,next_week}` ru/en.
- **Bundle cost:** +50 KB gzipped from `react-markdown` (built JS 700 → 751 KB). Above the 500 KB Vite warning but acceptable for now; code-split is a separate concern.

### CLI — manual backfill

- `python -m cli create-weekly-report` — sweeps all active athletes via `User.get_active_athletes()`, runs `generate_and_save_weekly_report(user_dto)` per user, NEVER touches Telegram. Per-user `try/except` with `sentry_sdk.capture_exception` + tally `saved/skipped/failed` so one bad athlete (Intervals 5xx, expired OAuth, transient Anthropic) doesn't abort the whole sweep. Sequential — ~30-40s/user, ~$0.04/user via Claude. Used to backfill missed Sunday cron firings (the original drop-bug) or seed the webapp history view in dev. Idempotent per user: re-running overwrites the existing row for the current Mon-Sun window.

### Decisions log

- **No webapp-route stub in PR2** — the `/weekly/<date>` page lives in PR3. Between PR1 merge and PR3 merge the actor sent the FULL markdown (pre-PR1 chat behaviour), no preview or button — a button to a non-existent route silent-redirects to `/wellness` via the catch-all and breaks the implied UX. Persistence still happened during that window, so PR3 launches with archive content already accumulated.
- **Preview-helper leaf module** — `data/weekly_preview.py` rather than `tasks/actors/reports.py`. The API router would otherwise transitively pull dramatiq+sentry+MCPTool just to compute a string. Mirrors the «no API import path crosses tasks/» discipline from MT spec §6.
- **Auth: `require_athlete` not `require_viewer`** — weekly summaries surface `user_facts` (injuries, schedule, family), demo cross-read would expose private context. Different from the changelog endpoint where the data is global-per-repo.
- **Cursor `<` strict, not `<=`** — same convention as Stripe/GitHub list APIs. The cursor row never echoes across pages.

### Operational follow-ups

- First real cron under the new path: Sun 17 May 19:00 Belgrade. Smoke check: actor logs `Weekly report saved+sent for user N week=YYYY-MM-DD` and the chat shows preview+button (not full markdown).
- Manual prod backfill: `docker compose run --rm api python -m cli create-weekly-report` to seed week 4–10 May for all athletes — saves ~$0.85 cost, ~10-15 min sequential.

### Pending / deferred

- PR4 (optional, not scheduled): user-controlled regeneration from the webapp («mark as bad, regenerate» button). Trigger: athlete feedback that a particular week's summary is off.

---

## Pending

- MT Phase 2 (JWT upgrade): tenant_id, role, scope claims, bot middleware (resolve_tenant). See `docs/MULTI_TENANT_SECURITY_SPEC.md`.
- User-memory Phase 2 extractor — gated on `tool_facts_per_100_msgs_30d < 3` with `chat_msgs ≥ 100`.
- When scaling to multi-worker uvicorn, migrate `_retry_backfill_last_success` and `_mcp_config_last_access` to Redis INCR+EXPIRE.
- **DFA H1+H2** (per `docs/DFA_REGRESSION_METHODOLOGY_SPEC.md`): sigmoidal regression replacing linear fit + per-step steady-state averaging for power-HR regression. Validation pipeline + lazy migration story documented in spec.
