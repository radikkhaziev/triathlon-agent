# Intervals.icu Webhooks — справочник

> Реальная форма каждого webhook event type от Intervals.icu. Cookbook описывает типы, но не shape payload'ов; всё ниже снято с живого трафика (2026-04-15/16).

**Status:** ✅ 10 из 10 event types исследованы и обрабатываются.
**Код:** `POST /api/intervals/webhook` → `api/routers/intervals/webhook.py` (таблица `dispatchers` в `_handle_webhook_event`), модели — `IntervalsWebhookPayload` / `IntervalsWebhookEvent` в `api/dto.py`.
**Monitoring:** parse/drift ошибки — только в лог; в Sentry идут исключения диспатчеров.

---

## Общая структура payload

`{"secret": "...", "events": [{"athlete_id": "i317960", "type": "...", "timestamp": "ISO 8601", ...}]}`

- `secret` — сверяется через `hmac.compare_digest` с `INTERVALS_WEBHOOK_SECRET`. Заголовок `Authorization` для проверки не используется.
- `events` — batch: в одном запросе может быть несколько событий.
- `athlete_id` — формат `i{number}`, маппится на `users.athlete_id`.
- Endpoint всегда отвечает 200: на 4xx/5xx Intervals.icu повторяет или отключает webhook.

## Паттерны доставки данных

| # | Поле данных | Кто использует |
|---|---|---|
| 1 | `records[]` — массив | `WELLNESS_UPDATED`, `FITNESS_UPDATED` |
| 2 | `activity` — один объект, **не** в `records` | все `ACTIVITY_*` |
| 3 | `sportSettings[]` — **все** виды спорта, а не только изменённый | `SPORT_SETTINGS_UPDATED` |
| 4 | ничего, только факт события | `CALENDAR_UPDATED` |
| 5 | поля прямо в event object | `APP_SCOPE_CHANGED` |

`extra='allow'` в `IntervalsWebhookEvent` сохраняет новые поля, которые Intervals.icu может добавить.

## Типы событий и обработка

| Event type | Scope | Диспатчер | Действие |
|---|---|---|---|
| `WELLNESS_UPDATED` | WELLNESS | `_dispatch_wellness` | `actor_user_wellness` на каждый record, по возрастанию `updated` |
| `FITNESS_UPDATED` | WELLNESS | `_dispatch_fitness` | `actor_save_fitness_projection` |
| `CALENDAR_UPDATED` | CALENDAR | `_dispatch_calendar` | `actor_user_scheduled_workouts` + `actor_sync_athlete_goals` |
| `SPORT_SETTINGS_UPDATED` | SETTINGS | `_dispatch_sport_settings` | `actor_sync_athlete_settings` с настройками из payload, без обратного запроса к API |
| `ACTIVITY_UPLOADED` | ACTIVITY | `_dispatch_activity_uploaded` | `Activity.save_bulk` + погода и поля деталей из payload → `actor_update_activity_details`; отложенный rename по allowlist |
| `ACTIVITY_UPDATED` | ACTIVITY | `_dispatch_activity_updated` | `Activity.save_bulk`; если изменились дата, тип или нагрузка — `actor_recalc_sport_load` (#486). Других акторов нет, иначе цикл rename → update |
| `ACTIVITY_ANALYZED` | ACTIVITY | `_dispatch_activity_updated` | то же |
| `ACTIVITY_ACHIEVEMENTS` | ACTIVITY | `_dispatch_achievements` | `ActivityAchievement.save_bulk` + `ActivityDetail.patch` → Telegram |
| `APP_SCOPE_CHANGED` | — | `_dispatch_scope_changed` | обновить `intervals_oauth_scope` или `clear_oauth_tokens()` |
| `ACTIVITY_DELETED` | ACTIVITY | `_dispatch_activity_deleted` | `actor_delete_activity`: удалить нашу копию и пересчитать день |
| `CALENDAR_EVENT_UPDATED`, `CALENDAR_EVENT_DELETED` | CALENDAR | — | deprecated, не включены |
| `CHAT_UPDATE` | CHATS | — | не включён, не нужен |

---

## Особенности по типам

#### WELLNESS_UPDATED

Sample: A.1. DTO: `WellnessDTO`.

- `id` — дата (`YYYY-MM-DD`). Record полный, его хватает для записи в БД.
- `vo2max` появляется после outdoor run. `tempWeight` / `tempRestingHR` в DTO нет, они игнорируются.
- **Очень шумный:** Garmin присылает steps / weight / bodyFat в реальном времени. Наблюдалось 6 событий за 30 минут, 5 из них без новой нагрузки; за день 10–20 шумных против 2–3 значимых. Debounce в диспатчере нет.

#### CALENDAR_UPDATED

Sample: A.2. `records` всегда пуст: неизвестно, что именно изменилось, поэтому календарь перечитывается через API. Срабатывает на добавление, удаление и перенос тренировки, а также на создание, изменение, смену категории (в том числе на примечание и обратно) и удаление гонки (проверено на проде 2026-12-23, #544). Event id при смене категории сохраняется.

#### FITNESS_UPDATED

Sample: A.3. DTO: `WellnessDTO` (только fitness-поля: нет веса, HRV, сна, шагов).

- Это вся будущая кривая CTL / ATL / eFTP до даты гонки при **нулевой будущей нагрузке**: worst case, не прогноз по плану. Шлются ключевые точки, а не каждый день.
- Размер batch растёт с TSS активности: 3 TSS → 14 records, 23 → 38, 41 → 60.
- **Midnight finalisation** (прод, 2026-05): приходят и прошлые даты. Intervals.icu пересчитывает вчера/позавчера и снимает planned-bake с `ctlLoad`.
- Поэтому `tasks/actors/fitness.py` пишет будущее только в `fitness_projection`, а прошлое и сегодня — ещё и в `wellness` (`Wellness.update_loads`: только нагрузки, не HRV и не сон). Это снимает устаревшую базу в `recompute_today_loads`.

#### ACTIVITY_UPLOADED

Samples: A.4 (VirtualRide), A.5 (Workout), A.7 (Run). DTO: `ActivityDTO`, 70+ полей.

- Данных хватает для прямой записи без запроса к API; для DFA всё равно нужен FIT-файл.
- `source` нужен для фильтра Strava. `paired_event_id` — найденная плановая тренировка, `compliance` — процент совпадения с ней.
- Иногда приходит stub удалённой активности без `start_date_local`, его отсекает `_is_stub_activity`.
- **Состав полей зависит от типа:**

| Поля | Workout | VirtualRide | Run (outdoor) |
|---|---|---|---|
| HR, `skyline_chart_bytes` | ✅ | ✅ | ✅ |
| Power | — | ✅ + `icu_ftp`, power zones | ✅ running power, без зон |
| Pace / GAP, `pace_zones` | — | — | ✅ |
| Elevation, GPS (`latlng`, `route_id`) | — | — | ✅ |
| Погода (`average_weather_temp`, ветер, осадки) | — | — | ✅ |
| `icu_warmup_time` / `icu_cooldown_time` | — | — | ✅ |
| `decoupling`, `icu_efficiency_factor`, `icu_power_hr`, `icu_variability_index` | — | ✅ | — |
| `icu_achievements` | — | ✅ | — (не было PR) |
| HRV в `stream_types` | — | ✅ | ✅ |

#### ACTIVITY_ACHIEVEMENTS

Sample: A.6. Приходит примерно через 60 секунд после `ACTIVITY_UPLOADED` и только при PR / milestone.

- Та же активность плюс rolling-модель (`icu_rolling_ftp`, `_ftp_delta`, `_w_prime`, `_p_max`), снимок `icu_ctl` / `icu_atl`, `carbs_used`, `icu_achievements[]`. Других источников у этих полей нет, поэтому они пишутся в `activity_details`.
- Таблица `activity_achievements` (миграция `u1b2c3d4e5f6`): строка на каждое достижение и синтетическая `FTP_CHANGE`, если `icu_rolling_ftp_delta != 0`. Идемпотентно через `UNIQUE(user_id, activity_id, achievement_id)`.
- Типы `icu_achievements[]` (поля сверены с production 2026-12-22; `type` есть у всех, ниже опущен):

  | Тип | Поля | Пример |
  |---|---|---|
  | `BEST_POWER` | `watts`, `secs` — окно | `{"id": "ps0_5", "watts": 500, "secs": 5}` |
  | `BEST_PACE` | `distance` — метры, `secs` — время, `pace` — м/с | `{"id": "pa0_77", "secs": 1358, "distance": 5000.0, "pace": 3.6818852}` |
  | `LTHR_UP` | `value` — новый LTHR, уд/мин; `message` — текст на языке профиля Intervals | `{"id": "lthr", "value": 170, "message": "98 % от 20 м при 173  уд./мин."}` |
  | `FTP_UP` | `watts` и `secs` — усилие, поднявшее FTP; новое значение — в `icu_rolling_ftp` | `{"id": "ftp_up", "watts": 335, "secs": 480}` |

- `icu_rolling_ftp` относится к виду спорта активности: у бега это беговой FTP. У плавания рекорды приходят и на ярдовые дистанции (45,72 м = 50 ярдов).
- Сначала запись, потом Telegram; ошибка записи не блокирует уведомление. Активность чужого или неизвестного пользователя не записывается (T19 в `MULTI_TENANT_SECURITY_SPEC.md`).

#### ACTIVITY_UPDATED

Полный объект, не diff: как `ACTIVITY_UPLOADED` плюс `icu_atl` / `icu_ctl`. Триггер — любая правка в UI Intervals.icu (имя, тип, поля).

#### ACTIVITY_ANALYZED

Форма как у `ACTIVITY_UPDATED`. При обычном upload не приходит. Триггеры — ручной re-analyze и **ручная правка TSS**: на проде 2026-11-25 изменение 52 → 32 пришло только этим событием. Может прийти пачкой (4 раза за 10 минут), поэтому детали и DFA не пересчитываются.

#### ACTIVITY_DELETED

Остаётся только stub: `id`, `icu_athlete_id`, `source` и нулевые / `false` поля; имени, типа и даты нет. Следом приходит `FITNESS_UPDATED` с кривой без этой активности. Чаще всего так атлет убирает дубль (одна тренировка с часов и из Zwift), поэтому наша копия удаляется (#519). Активность с записью в `races` остаётся.

#### SPORT_SETTINGS_UPDATED

Sample: A.8. DTO: `SportSettingsDTO`. Приходят настройки всех видов спорта без указания, что изменилось. `types[]` маппится на `AthleteSettings.sport`. В Ride есть `mmp_model` (CP, W', pMax) и границы Sweet Spot (`sweet_spot_min` / `_max`).

#### APP_SCOPE_CHANGED

Поля события: `client_id`, `client_name`, `scope`, `deauthorized`. `scope` — новая полная строка, не diff. `deauthorized: true` — доступ отозван, токен недействителен.

---

## Порядок событий после upload

| T | Событие | Когда |
|---|---|---|
| +0 с | `ACTIVITY_UPLOADED` | всегда |
| +2 с | `FITNESS_UPDATED`, `WELLNESS_UPDATED` (новые CTL / ATL) | для зарядки на 3 TSS `WELLNESS_UPDATED` не наблюдался |
| +60 с | `ACTIVITY_ACHIEVEMENTS` | только при PR |

## Как получить новый sample

Полного payload в логе нет (#562): в нём `secret` и данные о здоровье. Форму события показывает `docker compose logs -f api | grep "Intervals webhook"`:

- `fields=` в итоговой строке события — имена полей верхнего уровня, у которых есть значение. Записи разделены `;`, показаны первые 5. У `WELLNESS_UPDATED` перед именами стоит день записи: `2026-04-15:hrv,id`;
- строка `DTO parse errors` — путь и тип ошибки для элементов `records[]`, которые не прошли DTO. `activity` и `sportSettings[]` она не проверяет.

Для `APP_SCOPE_CHANGED` поле `fields=` пустое: данные лежат в полях самого события. Для неизвестного типа события пишется строка `unknown event type`: в ней тот же `fields=` и `event_fields=` — имена ключей события, которых нет в `IntervalsWebhookEvent`.

Полный образец из прода не получить, а локальный запуск вебхуков не видит: Intervals.icu шлёт их на адрес из Manage App. Для образца нужно отдельное приложение Intervals.icu, у которого адрес вебхука ведёт через туннель на локальный запуск (способ не проверен). Перед публикацией уберите `secret` и данные о здоровье.

Провоцирование: переименовать активность → `ACTIVITY_UPDATED`; re-analyze или правка TSS → `ACTIVITY_ANALYZED`; добавить тренировку в календарь → `CALENDAR_UPDATED`; изменить FTP → `SPORT_SETTINGS_UPDATED`; изменить права в Connected Apps → `APP_SCOPE_CHANGED`.

---

## Appendix A — Raw JSON samples

> Полные payload'ы webhook'ов, наблюдённые в production. PII-sensitive
> поля (weight, hrv, restingHR, etc.) — реальные данные из dev-окружения.

### A.1 WELLNESS_UPDATED (2026-04-15)

```json
{
  "secret": "***",
  "events": [
    {
      "athlete_id": "i317960",
      "type": "WELLNESS_UPDATED",
      "timestamp": "2026-04-15T16:29:56.819+00:00",
      "records": [
        {
          "id": "2026-04-15",
          "ctl": 18.411747,
          "atl": 37.385643,
          "rampRate": 4.692177,
          "ctlLoad": 14.0,
          "atlLoad": 14.0,
          "sportInfo": [
            {"type": "Ride", "eftp": 207.82047, "wPrime": 17460.543, "pMax": 642.51904}
          ],
          "updated": "2026-04-15T16:29:54.818+00:00",
          "weight": 77.36,
          "restingHR": 59,
          "hrv": 46.0,
          "sleepSecs": 22242,
          "sleepScore": 76.0,
          "sleepQuality": 3,
          "bodyFat": 24.6,
          "steps": 11208,
          "tempWeight": false,
          "tempRestingHR": false
        }
      ]
    }
  ]
}
```

### A.2 CALENDAR_UPDATED (2026-04-16)

```json
{
  "secret": "***",
  "events": [
    {
      "athlete_id": "i317960",
      "type": "CALENDAR_UPDATED",
      "timestamp": "2026-04-16T...",
      "records": []
    }
  ]
}
```

### A.3 FITNESS_UPDATED (2026-04-16, после VirtualRide 41 TSS)

60 records — показаны первый, промежуточный и последний (race day). **Это intra-day case** (после analysis активности): `records[0]` = today, остальные — будущая кривая. **Midnight finalisation case** (наблюдён отдельно в проде 2026-05) добавляет к этому past records (`id < today`) — Intervals пересчитывает вчера/позавчера, снимая planned-bake с `ctlLoad`. Sample для midnight-варианта пока не зафиксирован — известно только что past `id` появляются и `ctlLoad` для них становится actual-only.

```json
{
  "secret": "***",
  "events": [
    {
      "athlete_id": "i317960",
      "type": "FITNESS_UPDATED",
      "timestamp": "2026-04-16T06:37:42.279+00:00",
      "records": [
        {
          "id": "2026-04-16",
          "ctl": 18.94321,
          "atl": 38.26616,
          "rampRate": 4.228853,
          "ctlLoad": 41.0,
          "atlLoad": 44.0,
          "sportInfo": [{"type": "Ride", "eftp": 207.82047, "wPrime": 17460.543, "pMax": 642.51904}],
          "updated": "2026-04-16T06:37:40.273+00:00"
        },
        {
          "id": "2026-05-21",
          "ctl": 8.232687,
          "atl": 0.25783536,
          "rampRate": -1.493082,
          "ctlLoad": 0.0,
          "atlLoad": 0.0,
          "sportInfo": [{"type": "Ride", "eftp": 201.27235, "wPrime": 16910.385, "pMax": 622.2743}],
          "updated": "2026-04-16T06:37:40.273+00:00"
        },
        {
          "id": "2026-09-15",
          "ctl": 0.50783354,
          "atl": 1.42043195e-08,
          "rampRate": -0.09210092,
          "ctlLoad": 0.0,
          "atlLoad": 0.0,
          "sportInfo": [{"type": "Ride", "eftp": 179.0387, "wPrime": 15042.37, "pMax": 553.53467}],
          "updated": "2026-04-16T06:37:40.273+00:00"
        }
      ]
    }
  ]
}
```

### A.4 ACTIVITY_UPLOADED (2026-04-16, VirtualRide Tempo)

```json
{
  "secret": "***",
  "events": [
    {
      "athlete_id": "i317960",
      "type": "ACTIVITY_UPLOADED",
      "timestamp": "2026-04-16T06:37:40.151+00:00",
      "activity": {
        "id": "i140254351",
        "start_date_local": "2026-04-16T07:28:47",
        "type": "VirtualRide",
        "name": "CYCLING:Tempo w/ 1min Cadence-5Tempo w/ 1min Cadence-5",
        "start_date": "2026-04-16T05:28:47Z",
        "distance": 28451.42,
        "moving_time": 3307,
        "elapsed_time": 3307,
        "trainer": true,
        "commute": false,
        "race": false,
        "has_heartrate": true,
        "average_heartrate": 132,
        "max_heartrate": 145,
        "average_cadence": 93.21714,
        "calories": 517,
        "device_watts": true,
        "icu_average_watts": 131,
        "icu_weighted_avg_watts": 139,
        "icu_ftp": 208,
        "icu_training_load": 41,
        "icu_intensity": 66.82692,
        "icu_efficiency_factor": 1.0530303,
        "icu_power_hr": 0.99242425,
        "icu_variability_index": 1.0610687,
        "decoupling": 4.5139484,
        "trimp": 70.59505,
        "compliance": 100.21212,
        "paired_event_id": 103471545,
        "device_name": "Garmin Edge 840",
        "source": "GARMIN_CONNECT",
        "external_id": "22543294456",
        "file_type": "fit",
        "icu_athlete_id": "i317960",
        "created": "2026-04-16T06:37:39.861+00:00",
        "analyzed": "2026-04-16T06:37:40.111+00:00",
        "icu_hr_zones": [131, 145, 151, 162, 167, 172, 179],
        "lthr": 163,
        "icu_resting_hr": 57,
        "icu_weight": 77.769,
        "icu_power_zones": [55, 75, 90, 105, 120, 150, 999],
        "icu_zone_times": [
          {"id": "Z1", "secs": 1619},
          {"id": "Z2", "secs": 556},
          {"id": "Z3", "secs": 1027},
          {"id": "Z4", "secs": 92},
          {"id": "Z5", "secs": 4},
          {"id": "Z6", "secs": 1},
          {"id": "Z7", "secs": 8},
          {"id": "SS", "secs": 211}
        ],
        "icu_hr_zone_times": [1054, 2253, 0, 0, 0, 0, 0],
        "icu_achievements": [
          {
            "id": "ps0_5",
            "type": "BEST_POWER",
            "watts": 500,
            "secs": 5,
            "point": {"start_index": 392, "end_index": 397, "secs": 5, "value": 500}
          }
        ],
        "stream_types": ["time", "watts", "cadence", "heartrate", "distance", "velocity_smooth", "temp", "hrv", "respiration", "torque"],
        "power_load": 41,
        "hr_load": 41,
        "hr_load_type": "HRSS",
        "strain_score": 53.58951,
        "session_rpe": 165,
        "icu_rpe": 3,
        "feel": 3,
        "average_speed": 8.609,
        "max_speed": 11.309,
        "average_temp": 28.984276,
        "icu_lap_count": 57,
        "polarization_index": -0.12
      }
    }
  ]
}
```

### A.5 ACTIVITY_UPLOADED (2026-04-16, Workout/зарядка, 3 TSS)

```json
{
  "secret": "***",
  "events": [
    {
      "athlete_id": "i317960",
      "type": "ACTIVITY_UPLOADED",
      "timestamp": "2026-04-16T05:10:24.158+00:00",
      "activity": {
        "id": "i140242265",
        "start_date_local": "2026-04-16T06:52:46",
        "type": "Workout",
        "name": "AI: Зарядка День Б",
        "start_date": "2026-04-16T04:52:46Z",
        "moving_time": 887,
        "elapsed_time": 947,
        "has_heartrate": true,
        "average_heartrate": 94,
        "max_heartrate": 118,
        "average_cadence": 47.0,
        "calories": 74,
        "icu_training_load": 3,
        "trimp": 4.4902906,
        "compliance": 0.0,
        "device_name": "Garmin fenix 7",
        "source": "GARMIN_CONNECT",
        "external_id": "22542800955",
        "file_type": "fit",
        "icu_athlete_id": "i317960",
        "created": "2026-04-16T05:10:23.545+00:00",
        "analyzed": "2026-04-16T05:10:24.107+00:00",
        "icu_hr_zones": [145, 153, 162, 171, 176, 181, 190],
        "lthr": 172,
        "icu_resting_hr": 57,
        "icu_weight": 77.769,
        "icu_hr_zone_times": [893, 0, 0, 0, 0, 0, 0],
        "stream_types": ["time", "cadence", "heartrate", "temp"],
        "hr_load": 3,
        "hr_load_type": "HRSS",
        "icu_intensity": 33.80617,
        "interval_summary": [
          "4x 48s 84bpm", "3x 13s 86bpm", "3x 33s 83bpm", "1x 39s 84bpm",
          "4x 13s 111bpm", "7x 32s 105bpm", "2x 11s 100bpm", "1x 18s 73bpm",
          "1x 40s 70bpm", "1x 7s 112bpm", "1x 48s 103bpm", "1x 56s 99bpm",
          "1x 9s 114bpm", "2x 18s 101bpm", "1x 64s 87bpm", "1x 1s 80bpm"
        ],
        "athlete_max_hr": 190
      }
    }
  ]
}
```

### A.6 ACTIVITY_ACHIEVEMENTS (2026-04-16, VirtualRide enriched)

```json
{
  "secret": "***",
  "events": [
    {
      "athlete_id": "i317960",
      "type": "ACTIVITY_ACHIEVEMENTS",
      "timestamp": "2026-04-16T06:38:40.209+00:00",
      "activity": {
        "id": "i140254351",
        "start_date_local": "2026-04-16T07:28:47",
        "type": "VirtualRide",
        "name": "CYCLING:Tempo w/ 1min Cadence-5Tempo w/ 1min Cadence-5",
        "icu_training_load": 41,
        "icu_ftp": 208,
        "icu_weighted_avg_watts": 139,
        "icu_average_watts": 131,
        "icu_rolling_w_prime": 17460.543,
        "icu_rolling_p_max": 642.51904,
        "icu_rolling_ftp": 208,
        "icu_rolling_ftp_delta": 0,
        "icu_atl": 38.26616,
        "icu_ctl": 18.94321,
        "carbs_used": 113,
        "decoupling": 4.5139484,
        "compliance": 100.21212,
        "source": "GARMIN_CONNECT",
        "icu_achievements": [
          {
            "id": "ps0_5",
            "type": "BEST_POWER",
            "watts": 500,
            "secs": 5,
            "point": {"start_index": 392, "end_index": 397, "secs": 5, "value": 500}
          }
        ],
        "...": "остальные ~70 полей идентичны ACTIVITY_UPLOADED (см. A.4)"
      }
    }
  ]
}
```

### A.7 ACTIVITY_UPLOADED — Run (outdoor, GPS + weather, 2026-04-16)

```json
{
  "secret": "***",
  "events": [
    {
      "athlete_id": "i317960",
      "type": "ACTIVITY_UPLOADED",
      "timestamp": "2026-04-16T07:40:42.089+00:00",
      "activity": {
        "id": "i140263995",
        "start_date_local": "2026-04-16T09:02:09",
        "type": "Run",
        "name": "AI: Z2 Base Run — Aerobic Build (generated)",
        "start_date": "2026-04-16T07:02:09Z",
        "distance": 4497.53,
        "moving_time": 2179,
        "elapsed_time": 2286,
        "total_elevation_gain": 22.115707,
        "total_elevation_loss": 19.682693,
        "has_heartrate": true,
        "average_heartrate": 128,
        "max_heartrate": 150,
        "average_cadence": 72.86063,
        "calories": 331,
        "device_watts": true,
        "icu_training_load": 23,
        "trimp": 41.34806,
        "compliance": 95.570175,
        "paired_event_id": 104649834,
        "device_name": "Garmin fenix 7",
        "source": "GARMIN_CONNECT",
        "file_type": "fit",
        "pace": 2.0640337,
        "gap": 2.080476,
        "gap_model": "STRAVA_RUN",
        "threshold_pace": 3.3898,
        "pace_zones": [77.5, 87.7, 94.3, 100.0, 103.4, 111.5, 999.0],
        "pace_zone_times": [2176, 22, 0, 0, 0, 0, 0],
        "gap_zone_times": [2054, 144, 0, 0, 0, 0, 0],
        "icu_hr_zones": [129, 136, 144, 152, 157, 161, 179],
        "icu_hr_zone_times": [812, 407, 791, 172, 0, 0, 0],
        "lthr": 153,
        "icu_resting_hr": 57,
        "icu_weight": 77.769,
        "icu_warmup_time": 300,
        "icu_cooldown_time": 300,
        "icu_rpe": 2,
        "feel": 2,
        "icu_intensity": 61.390354,
        "route_id": 6896974,
        "average_altitude": 77.163826,
        "min_altitude": 74.11739,
        "max_altitude": 82.287445,
        "average_weather_temp": 17.871986,
        "min_weather_temp": 17.274,
        "max_weather_temp": 18.264627,
        "average_feels_like": 17.000792,
        "average_wind_speed": 1.2219555,
        "average_wind_gust": 3.6236732,
        "prevailing_wind_deg": 67,
        "headwind_percent": 22.60431,
        "tailwind_percent": 20.174232,
        "average_clouds": 0,
        "max_rain": 0.0,
        "max_snow": 0.0,
        "stream_types": ["time", "watts", "cadence", "heartrate", "distance", "altitude", "latlng", "velocity_smooth", "hrv", "respiration", "torque", "fixed_altitude"],
        "has_weather": true,
        "hr_load": 33,
        "pace_load": 23,
        "hr_load_type": "HRSS",
        "pace_load_type": "RUN",
        "interval_summary": ["3x 6m54s 134bpm", "1x 8m8s 140bpm"],
        "average_speed": 2.057,
        "max_speed": 2.93,
        "average_stride": 0.8498556,
        "athlete_max_hr": 179
      }
    }
  ]
}
```

### A.8 SPORT_SETTINGS_UPDATED (2026-04-16, FTP Ride 208→210)

Показан только Ride settings (из 4 — Ride/Run/Swim/Other):

```json
{
  "secret": "***",
  "events": [
    {
      "athlete_id": "i317960",
      "type": "SPORT_SETTINGS_UPDATED",
      "timestamp": "2026-04-16T08:56:23.098+00:00",
      "sportSettings": [
        {
          "id": 1340913,
          "athlete_id": "i317960",
          "types": ["Ride", "VirtualRide", "MountainBikeRide", "GravelRide", "TrackRide", "Cyclocross"],
          "ftp": 210,
          "lthr": 163,
          "max_hr": 179,
          "warmup_time": 1200,
          "cooldown_time": 600,
          "power_zones": [55, 75, 90, 105, 120, 150, 999],
          "power_zone_names": ["Active Recovery", "Endurance", "Tempo", "Threshold", "VO2 Max", "Anaerobic", "Neuromuscular"],
          "sweet_spot_min": 84,
          "sweet_spot_max": 97,
          "power_spike_threshold": 30,
          "hr_zones": [131, 145, 151, 162, 167, 172, 179],
          "hr_zone_names": ["Recovery", "Aerobic", "Tempo", "SubThreshold", "SuperThreshold", "Aerobic Capacity", "Anaerobic"],
          "hr_load_type": "HRSS",
          "load_order": "POWER_HR_PACE",
          "tiz_order": "POWER_HR_PACE",
          "mmp_model": {
            "type": "FFT_CURVES",
            "criticalPower": 180,
            "wPrime": 11760,
            "pMax": 612,
            "inputPointIndexes": [93, 101],
            "ftp": 183
          },
          "display": {
            "colorScheme": "SOLID",
            "color": "#0863b2",
            "showNormalizedWatts": true,
            "showRPE": true,
            "showFeel": true,
            "showSkylineChart": true,
            "...": "ещё ~20 display preferences"
          },
          "created": "2025-02-28T13:30:16.589+00:00",
          "updated": "2026-04-16T08:56:23.068+00:00",
          "other": false,
          "eFTPSupported": true
        }
      ]
    }
  ]
}
```
