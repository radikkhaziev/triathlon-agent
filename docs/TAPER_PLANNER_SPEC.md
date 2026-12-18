# Taper Planner Spec

> Детерминированный калькулятор подводки: по дате гонки, текущим CTL/ATL и типу события строит посуточные TSS-таргеты и правила («режь длительность, держи частоту и интенсивность»). Без ML — арифметика на impulse-response модели. Методбаза: `docs/knowledge/taper.md`.

**Status:** ✅ Phases 1–5 shipped (1/2/4 — 2026-06-12; 3/5 — 2026-06-26).

**Code anchors:**

| Что | Где |
|---|---|
| Ядро (чистая функция) | `data/metrics.py:build_taper_plan`, параметры — `_TAPER_CLASS_PARAMS` |
| Резолв вводных + envelope | `data/taper_service.py` (`get_taper_plan_for_user` и sync-twin) |
| MCP tool | `mcp_server/tools/taper.py:get_taper_plan` |
| API | `GET /api/taper-plan` (`api/routers/dashboard.py`) |
| Race-plan блок | `data/race_plan_service.py:build_race_plan` → `payload["taper"]` |
| Утренний отчёт | `tasks/actors/reports.py:_taper_report_line` |
| Webapp | `webapp/src/pages/LoadDetail.tsx` |
| Тесты | `tests/metrics/test_taper.py`, `tests/test_taper_service.py`, `tests/db/test_taper_service_sync.py`, `tests/db/test_race_plan_integration.py::TestTaperBlock`, `tests/tasks/test_taper_report_line.py`, тонкие обёртки — `tests/mcp/test_taper_tool.py`, `tests/api/test_taper_plan_endpoint.py` |

---

## 1. Мотивация

Любительские A-гонки часто проигрываются на подводке: доколачивают объём в последнюю неделю, уходят в полный отдых или срезают интенсивность вместе с объёмом. Вводные у системы уже были; не хватало превратить методологию в план на каждый день.

---

## 2. Фазы и отклонения

### Phase 1 — детерминированное ядро ✅

- EWMA — exp-форма `e^(−1/τ)`, как во всём кодбейсе и в Intervals.icu, а не линеаризованная `1/τ`.
- День 0 тейпера уже срезан (~78% peak при τ=4): полный peak-день с нотой «режь длительность» противоречил бы сам себе.
- `volume_reduction_pct` считается по **тренировочным дням**: ноль в день гонки завышал бы срез на ~4–5 пп.
- `taper_days` включает день гонки.

### Phase 2 — MCP tool ✅

- CTL/ATL берутся **без плана на сегодня** (`recompute_today_loads`), запасной путь — последняя строка `wellness`.
- Гонка: явный `race_date` → `goal_id` → primary goal (RACE_A first). Класс дистанции — параметр или эвристика по `event_name`.
- Параметра `race_type` (A/B/C) нет: коридоры зависят от класса дистанции, а не от приоритета гонки.
- `fitness_projection` для early-режима **не** подключён: decay-кривая скрывает план (issue #349), оценка идёт на плоском CTL.

### Phase 3 — race-plan ✅

Блок `taper` пишется в payload **после** LLM-вызова, числа в промпт не попадают: модель стала бы их пересказывать, и они бы разошлись с расчётом. Хранится полный envelope сервиса; при отказе резолвера блока нет.

### Phase 4 — webapp (LoadDetail) ✅

- План и тейпер различаются **геометрией**: плановые тренировки — штрихованные бары, бюджет — ступенчатая линия (`--color-taper`). Бар выше линии означает перебор против бюджета.
- Все taper-поверхности (линия, тинт, RACE-флаг, чип легенды, TSB-точка) гейтятся **одним** условием `taperOnChart`, иначе они рассинхронизируются. При видимом тейпере чарт остаётся в daily-режиме; на 3m+ оверлей скрыт целиком.
- Контракт: `_FORECAST_FALLBACK_DAYS (28) >= _TAPER_EARLY_HORIZON_DAYS (21)`, чтобы день гонки всегда был на оси.
- На TSB-чарте — одна точка race-day, без второй пунктирной кривой.
- Отдельный endpoint, а не поле в `/api/training-load`: тот тяжёлый, а тейпер нужен только перед гонкой. При `available: false`, early-режиме или ошибке оверлей не рисуется.

### Phase 5 — строка в утреннем отчёте ✅

- **Дни до гонки, а не «день N из L».** План каждое утро заново начинается с сегодняшнего дня, поэтому номер дня застрял бы на 1.
- **Sync-twin** резолвера нужен потому, что `asyncio.run` из многопоточного воркера запрещён конвенцией. Дублируется только чтение из БД, расчёт общий (`test_parity_with_async`).
- Строка по-русски: она идёт в промпт, Claude отвечает на языке пользователя. Сбой тейпера не валит отчёт.

### Вне scope

- Генерация самих тренировок (это `suggest_workout`): фича отдаёт бюджет TSS и правила.
- Пересчёт CTL/ATL и замена TSB: `CTL − 2·ATL` — только целевая функция тейпера.
- Авто-генерация по cron и отдельная страница `/taper`.

---

## 3. Выходы

Поля `build_taper_plan`: `taper_start_date`, `taper_days`, `tau_taper`, `volume_reduction_pct`, `daily_targets[]` (`date`, `target_tss`, `pct_of_peak`, `note`), `projected_race_day` (`ctl`, `atl`, `tsb`, `p_banister`, `tsb_zone`), `rules[]` (по-русски, Claude переводит), `confidence`, `warnings[]`.

- `confidence`: `ok`; `early` — больше 21 дня до гонки; `late` — окно короче коридора класса.
- `warnings`: `low_ctl`, `short_window`, `tsb_lands_outside_target`, `early_estimate`, от сервиса — `peak_load_fallback_ctl`.

Сервис добавляет `available`, `race_date`, `days_to_race`, `event_name`, `race_distance_class`, `inputs`.

---

## 4. Алгоритм

1. **Forward-sim.** Для кандидата `(L, τ)` нагрузка спадает как `peak_daily_load · e^(−i/τ)` с `i = 1` в первый день; CTL/ATL прогоняются вперёд с τ = 42 / 7.
2. **Целевая функция.** `p(race_day) = CTL − 2·ATL` (Banister, `fitness-fatigue-model.md`).
3. **Grid-search.** `L` — в коридоре класса (§5), `τ ∈ {3, 4, 5}`. Отбор: (а) TSB в день гонки в `fresh` / `transition`, иначе все кандидаты + warning; (б) коридор среза объёма §5; (в) максимум `p`. **Фактически выбор решает коридор:** срез почти однозначно определяется парой `(L, τ)`, `p` остаётся tie-break'ом. Пара `(L, τ)` — свойство класса гонки, а не атлета; CTL/ATL влияют на проекцию (тест `test_choice_is_class_property_not_athlete_property`).
4. **Низкий CTL.** Ниже порога класса (long 60 / standard 45 / short 35) берётся самая короткая длина: раскрывать нечего.
5. **Срез вне коридора** исправляется длиной и τ, а не объёмом.

---

## 5. Дефолты по типу события

| `race_distance_class` | `taper_days` | `volume_reduction_pct` | Примечание |
|---|---|---|---|
| `long` (IM / 70.3 / марафон) | 14–21 | 50–65% | строго монотонный спад; ≥4 нед не уходить |
| `standard` (дефолт) | 10–14 | 41–60% | общий оптимум |
| `short` (спринт, ≤5к) | 7–14 | 50–70% | крутой ранний спад; 4 нед вредит |

Одинаково для всех: **интенсивность — hold**, **частота — hold**, **форма — прогрессивный спад**. Источники — `docs/knowledge/taper.md`.

---

## 6. Refusal gates

- Отказ `{available: false, reason}`: `no_future_race`, `goal_not_found`, `invalid_race_date`, `race_date_in_past`, `invalid_distance_class`, `no_wellness_data`, `no_training_history`.
- **Больше 21 дня — не отказ:** возвращается оценка `taper_start_date` с `confidence: "early"`, без `daily_targets` и `projected_race_day`. На таком горизонте они дают ложную точность, но вопрос «когда начинать тейпер?» должен работать всегда.
- Меньше 2 дней — остаток графика без grid-search.
- История короче 14 дней — `peak_daily_load = ctl_now` + warning.

---

## 7. Закрытые вопросы

- **`peak_daily_load`** — `max(ctl_now, медиана дневного TSS лучшего 7-дневного окна за 42 дня)`.
- **Global или per-sport** — global CTL; per-sport остаётся возможным расширением.
- **Two-phase bump и sprint priming** — опциональные подсказки в `rules`, не в `daily_targets`: доказательная база слабее.
- **TSS или % peak** — отдаём оба.

---

## 8. Decisions log

- **2026-05-30** — Спека создана по Banister 1999 + 9 современных работ. Против Banister: держать частоту, а не дни отдыха; срез 41–60%, а не 50–65%; длина зависит от события; спор fast vs slow τ не разрешён. Целевая функция — `CTL − 2·ATL`, TSB во фронте не заменяется.
- **2026-06-12** — Порядок поверхностей: чат через MCP, webapp, утренний отчёт. Экран — LoadDetail, будущее там уже рисуется. Gate «>21 дня» смягчён с отказа до early-оценки.
- **2026-06-12 (ревью v2)** — Выбор `(L, τ)` определяет коридор среза, `p` — tie-break. В early-режиме скрывается и `tsb_lands_outside_target` (вердикт той же скрытой симуляции); `low_ctl` остаётся, он считается от реального CTL.
- **2026-06-26** — Тейпер в race-plan считается детерминированно, а не через LLM. В утреннем отчёте — дни до гонки вместо «день N/L».
