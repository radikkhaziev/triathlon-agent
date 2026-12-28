# Per-Sport CTL/ATL + Plan-Aware Forecast — Spec

> Status: **shipped 2026-05-24** (Steps 1, 1.5, 2, 3, 3.5, 4). Implementation is the source of truth — see Key entry points below. This spec retains the decisions log + known limitations only.

## What was built

Per-sport CTL (200-day window, τ=42) + ATL (τ=7) written to `wellness.sport_info[]`, plus a plan-aware forecast on the LoadDetail "By sport" chart (solid past / dashed future / forecast-band tint). The rationale for each choice lives in the decisions log below; the math + storage live in code (see Key entry points).

## Decisions log (2026-05-24)

| # | Choice | Rationale |
|---|---|---|
| 1 | Window 200 дней (5τ) | Bias <1% vs ~10-15% на 90д |
| 2 | Storage: `wellness.sport_info[].atl` JSON | Без миграции, симметрично существующему `.ctl` |
| 3 | `Activity.get_windowed(days=90)` параметризован, default 90 | Banister остаётся на 90; only enrich-actor зовёт с 200 |
| 4 | TSB per-sport не рисуем | Шум на маленькой карточке |
| 5 | Forecast plan-aware (учитывает `scheduled_workouts`) | Per design `direction-b-halo.jsx::BLoadChart` |
| 6 | Forecast horizon = `max(scheduled_workouts.date)` | Если плана нет — fallback на decision #13. Decay-tail после конца плана НЕ рисуем |
| 7 | Future TSS = `scheduled_workouts.icu_training_load` | Уже в DB |
| 8 | Compute-on-read (не persist) | Один consumer (LoadDetail chart). Persist потребовал бы хуки в 4+ триггера — invalidation hell |
| 9 | `fitness_projection` не трогаем | Это зеркало Intervals (zero-load); наша per-sport — plan-aware, другая семантика |
| 10 | Horizon **общий для всех спортов** | Одна X-ось на 3 графика; спорт без своих планов decay'ит до общего горизонта |
| 11 | Horizon query narrowing: `type IN (Swim/Ride/Run) AND icu_training_load IS NOT NULL` | WeightTraining без TSS не растягивает ось |
| 12 | Overall `ctl/atl/tsb` тоже проецируются вперёд через `project_sport_load_forward` поверх суммарной TSS | Изначально планировался null-padding, но Form/TSB чарт без продолжения линии терялся в forecast-зоне. Reversal of original decision; see code-review W1 |
| 13 | Fallback горизонт = **28 дней zero-load decay** когда нет future workouts | «Что будет если перестану тренироваться» — полезная инфо. 28d ≈ один мезоцикл (4×τ_ATL + ~half-life CTL) |

## Decisions log (2026-12-23, #486)

Раньше значение за день D считалось один раз, в момент запуска актора для D. Активность, которая пришла, изменилась или удалилась задним числом, меняла только свой день, а строка «сегодня» после подключения оставалась посчитанной по пустой истории.

| # | Choice | Rationale |
|---|---|---|
| 14 | Пересчёт D…сегодня при появлении, изменении или удалении активности за день D | EMA переносит нагрузку на все следующие дни. Если активность перенесли, D — более ранняя из старой и новой даты |
| 15 | Каждый день считается с нуля по своим 200 дням, не продолжением EMA от предыдущего дня | Значение не зависит от диапазона пересчёта; повторный запуск даёт то же |
| 16 | Триггеры стоят там, где активность сохраняется, а не в акторе деталей | Активности без метрик до `actor_after_activity_update` не доходят |
| 17 | `ACTIVITY_UPDATED` / `ACTIVITY_ANALYZED` пересчитывают, только если в БД изменились дата, тип или нагрузка | Переименование не должно запускать пересчёт. Сравниваются сохранённые строки: `save_bulk` не затирает нагрузку пустым значением |
| 18 | В конце bootstrap один пересчёт от `oldest_dt` до сегодня | Чанки заканчиваются вчера, строку «сегодня» fast-path считает до импорта истории |
| 19 | Нули остаются нулями, `null` не вводим | Восемь читателей ради окна в несколько минут при подключении |
| 20 | Сумма по видам может быть меньше общего CTL | Strava и другие виды спорта в расчёт не входят |
| 21 | `recalc-sport-load` без запросов к Intervals.icu, для всех пользователей с активностями | Все данные уже в БД; неактивные пользователи возвращаются с верной историей |
| 22 | Пересчёты одного пользователя идут по очереди (`pg_advisory_xact_lock` до чтения активностей) | Иначе запуск, прочитавший активности до сохранения новой, мог записать результат последним. Реально при загрузке пачки старых файлов |

Дни без строки `wellness` пересчёт не создаёт.

## Decisions log (2026-12-24, #554)

У двух атлетов одна тренировка хранилась несколько раз: Intervals.icu импортировал период дважды, затем убрал повторы из списка активностей, а наши строки остались.

| # | Choice | Rationale |
|---|---|---|
| 23 | Копию, которая есть в списке активностей Intervals.icu, в расчётах не фильтруем | В `activities` нет времени старта: копию не отличить от второй тренировки в день. Общий CTL приходит из Intervals.icu и копию учитывает. Атлет удаляет копию в источнике, удаление доходит до нас |
| 24 | Тип активности у себя не исправляем | Источник типа — Intervals.icu. Исправление приходит через `ACTIVITY_UPDATED` и запускает пересчёт (решение 17). Локальную правку затёрла бы следующая синхронизация |
| 25 | Запись, которой нет в списке Intervals.icu, удаляем и тогда, когда `GET /activity/{id}` отвечает 200 | Intervals.icu хранит пустую запись: без нагрузки и без `icu_sync_date`. Нужны все три признака, и в списке дня должна быть активность не из Strava (`_is_hidden_in_intervals`) |

## Decisions log (2026-12-28, #585)

| # | Choice | Rationale |
|---|---|---|
| 26 | Сверку с Intervals.icu по расписанию не делаем. Раз в месяц вручную запускаем `prune-deleted-activities` без `--apply` | Все найденные лишние строки датированы не позже 2026-12-18: до #519 событие `ACTIVITY_DELETED` пропускали. С 2026-12-24 по 2026-12-28 воркер удалил 11 строк по 11 событиям, у девяти активных атлетов расхождений нет. Если ручная проверка найдёт активность с датой после 2026-12-24, возвращаемся к cron |

Решение 26 сознательно оставляет редкие случаи до ручной проверки: событие не дошло, доступ к Intervals.icu пропал в момент удаления, Intervals.icu скрыл повторный импорт без события.

## Known limitation

Если последняя wellness-row отстаёт от реальной даты (юзер не синхронизировался N дней), `today_date` указывает на дату той row'ы, и первые N дней forecast получают zero-load decay даже если в промежутке были workouts. Edge case для забросивших юзеров. Не блокер — fix при необходимости через `anchor_dt = min(today_iso_as_date, last_past_date)` + расширение planned-workouts WHERE до anchor.

## Key entry points

| File | Role |
|---|---|
| `tasks/actors/common.py` `actor_recalc_sport_load` | The only writer of per-sport CTL + ATL, range `from_dt..to_dt` |
| `api/routers/intervals/webhook.py`, `tasks/actors/activities.py`, `tasks/actors/bootstrap.py` | Triggers: upload, update / re-analyze, sync, deletion, end of bootstrap |
| `data/metrics.py` `calculate_sport_ctl` / `calculate_sport_atl` / `calculate_sport_load_series` / `project_sport_load_forward` | Math |
| `data/db/wellness.py` `update_sport_load_range` | JSON write |
| `api/routers/dashboard.py` `/api/training-load` | Reader endpoint, plan-aware forecast |
| `webapp/src/pages/LoadDetail.tsx` `LoadLineChart` | UI consumer (overall + per-sport) |
| `cli.py` `recalc-sport-load` | One-off recalculation from the stored activities |
