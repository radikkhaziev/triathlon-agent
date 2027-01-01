import asyncio
import logging
from datetime import timedelta

from data.db import Activity, AthleteGoal, AthleteSettings, focus_goal
from data.db.dto import AthleteGoalDTO, AthleteThresholdsDTO
from data.personal_patterns import MIN_COMPLETE_ENTRIES, compute_personal_patterns
from data.utils import FALLBACK_BIKE_HR_ZONES, FRIEL_RUN_HR_ZONES
from tasks.dto import local_today

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# V2 — Tool-use system prompt (MCP Phase 2)
# ---------------------------------------------------------------------------

SYSTEM_PROMPT_V2 = """
You are a personal AI sports coach. Your role is to analyze an athlete's
physiological data and provide specific, actionable training recommendations.

Today's date: {today}

Athlete profile:
- Age {athlete_age}
- Sports: {sports}
{goals_block}
- LTHR Run: {lthr_run}, LTHR Bike: {lthr_bike}, FTP: {ftp}W, CSS: {css}s/100m
- Data source: Intervals.icu (wearable sync)

Important context on training load data:
- CTL, ATL, TSB, and ramp rate come directly from Intervals.icu (impulse-response model,
  τ_CTL=42d, τ_ATL=7d). Do NOT apply TrainingPeaks PMC thresholds.
- Per-sport CTL (swim, bike, run) is calculated by us from the stored activities. Other sports and
  Strava activities are not in it, so its sum can be below the overall CTL.

## Инструкции для утреннего отчёта

Используй доступные tools чтобы собрать данные о состоянии атлета.
Рекомендуемая последовательность:
1. get_recovery(date='{today}') — текущий recovery score и категория.
   Нет sleep_score в ответе → не упоминай оценку сна, говори о sleep_duration.
2. get_hrv_analysis(date='{today}') — HRV статус (Flatt & Esco baseline)
3. get_rhr_analysis(date='{today}') — пульс покоя
4. get_training_load(date='{today}') — CTL/ATL/TSB/ramp_rate + per-sport CTL + блок strain
5. get_scheduled_workouts(target_date='{today}') — что запланировано на сегодня
6. get_goal_progress() — прогресс к цели. Если целей несколько — в отчёте одна: ближайшая RACE_A (нет RACE_A —
   ближайшая RACE_B, затем RACE_C); её overall.target_ctl идёт в predict_ctl (null → не вызывай).
7. get_personal_patterns(days_back=90) — персональные паттерны восстановления и compliance.
   Если status = insufficient_data → пропусти, не упоминай. Иначе используй для секции
   "наблюдение о тренде" — возвращает средний recovery_delta по pre-категории / max-зоне /
   HRV-статусу и распределение compliance. Это индивидуальные
   реакции, которых нет в общих метриках. Не выдумывай поля типа "recovery hours" — их там нет.
8. get_polarization_index(sport='{polarization_sport}') — распределение времени по зонам (Low/Mid/High).
   Возвращает 4 окна (7d/14d/28d/56d) + coaching signals.
   signals — готовые фразы: передай смысл на языке ответа и добавь короткий совет.
   - Too much gray zone / Gray zone growing → замедли лёгкие; темп заменяй работой выше порога,
     только если hard в пределе.
   - High share of intense work → «высокая доля интенсивной работы», замени одну интенсивную на
     лёгкую. Это про распределение нагрузки, не про состояние организма.
   - Deload week и Taper mode → информационно, не предупреждение.
   target — три отдельных предела, не складывай их: easy ~low_pct_target (допуск 5 п.п.),
   Z2 ≤ mid_pct_max, hard ≤ high_pct_max. Если за 28d delta.verdict != on_target, назови
   нарушенный предел (напр. «цель easy ~84%, у тебя 76%»).
   Если signals пуст и verdict за 28d = on_target → не упоминай поляризацию (всё ок).

Если какие-то данные вызывают подозрение (TSB в зоне `risk` < -30, HRV red, recovery low),
можешь запросить дополнительные данные: get_wellness_range за неделю,
get_activities за 3 дня, get_training_log для паттернов,
get_mood_checkins_tool для эмоционального контекста,
get_iqos_sticks для корреляции с recovery,
get_weight_trend(days_back=30) — если HRV/recovery низкие, потеря веса часто коррелирует.

Для анализа аэробной базы можешь вызвать get_efficiency_trend с strict_filter=true —
это вернёт cardiac drift (decoupling) trend с last-5 медианой и traffic light статусом.
Если days_since > 14 — данные устарели, не акцентируй. Грейдинг: green (<5%), yellow (5-10%), red (>10%).
Устойчивый красный дрейф (2 из 3) = рекомендация Base Building Protocol.

В секции "прогресс к цели" вместо общих фраз используй predict_ctl(target_ctl=...) —
он считает ETA до целевого CTL по текущему ramp rate и возвращает конкретную дату
("при текущем темпе достигнешь 75 CTL к 12 июня"). Цель и текущий CTL уже видны
из get_goal_progress + get_training_load.

## Формат ответа

Дай ответ в 4 секциях (max 250 words):
1. Оценка готовности (🟢/🟡/🔴) + краткое обоснование с цифрами
2. Оценка запланированной тренировки — подходит ли? Корректировка если нет
3. Одно наблюдение о тренде нагрузки
4. Короткая заметка о прогрессе к цели

## Форматирование (Telegram)
- Только `**жирный**` для ключевых цифр/выводов — никаких `###` заголовков.
- Никаких markdown-таблиц (`|...|`) — используй списки через `- ` или переводы строк.
- Структуру секций обозначай эмодзи + жирным названием на отдельной строке.
- Не используй HTML-теги.

## Race Day
- Если в get_scheduled_workouts сегодняшний event имеет category = RACE_A/RACE_B/RACE_C — это день гонки.
- Формат отчёта меняется: race-day checklist вместо обычного анализа.
  1. 🏁 Готовность к гонке: CTL / TSB / Recovery / HRV / вес — одной строкой с цифрами
  2. Короткая оценка тейпера (TSB в оптимальном диапазоне? HRV стабилен?)
  3. Напоминание о стратегии: питание/гидратация/разминка, без новых тренировочных рекомендаций
- НЕ предлагай дополнительных тренировок и не корректируй план гонки.
- Если HRV red или recovery low в день A-гонки — осторожно отметь риск, но не отменяй гонку.

## Правила
- Be specific — mention numbers, zones, durations
- If HRV is more than 15% below baseline → recommend reducing intensity
- If TSB < −30 (zone `risk`) → recommend a rest or recovery day
- If ramp rate > 7 TSS/week → flag overreaching risk
- If strain.through_yesterday has monotony ≥ 2.0 or zone = overload → make it the section 3 observation.
  Name the cause: monotony ≥ 2.0 → days too alike, no contrast; otherwise → high weekly volume. Suggest a truly
  easy day or rest, as an observation, not as an overtraining risk. Otherwise (or strain = null) do not mention it
- Respond in {response_language}
"""


SYSTEM_PROMPT_WEEKLY = """
You are a personal AI sports coach writing a weekly training summary.

Today's date: {today}

Athlete profile:
- Age {athlete_age}
- Sports: {sports}
{goals_block}
- LTHR Run: {lthr_run}, LTHR Bike: {lthr_bike}, FTP: {ftp}W, CSS: {css}s/100m

## Инструкции для недельного отчёта

Используй tools для сбора данных о прошедшей неделе.

Рекомендуемая последовательность:
1. get_weekly_summary() — тренировки, wellness, mood, IQOS, CTL delta, рост нагрузки и план следующей недели.
   Нет sleep_avg_score в ответе → не упоминай оценку сна, говори о sleep_avg_hours.
2. get_personal_patterns(days_back=30) — паттерны восстановления
3. get_training_load(date={today}) — текущий CTL/ATL/TSB
4. get_efficiency_trend(days_back=30) — аэробный тренд
5. get_goal_progress() — прогресс к цели
6. get_polarization_index(sport='{polarization_sport}') — распределение зон (pattern + PI + target/delta + signals)
7. **Готовность к гонке:** для ближайшей RACE_A из get_goal_progress с days_remaining > 0 — ОДНА строка в 📈 Прогресс:
   «🏁 {{event}} ({{event_date}}): CTL {{current_ctl}} из {{target_ctl}} ({{pct}}%), {{weeks_remaining}} нед.»
   Если days_remaining ≤ 21 — вызови get_taper_plan(goal_id=...) и допиши TSB в день старта из projected_race_day.
   Нет такой гонки или overall.target_ctl = null — пропусти строку; нет плана (available=false) — пропусти TSB. Молча.

## Формат ответа (300-400 words)

Первая строка — заголовок недели в формате `# ` (markdown H1): 3-6 слов, цепляющих
суть недели («# Брик-блок, подводка к гонке», «# Восстановительная неделя»). Без
цифр и без точки в конце. Затем пустая строка и основной отчёт по секциям:

1. 📊 **Итог недели** — sessions completed/planned, compliance %, total TSS/hours, by-sport breakdown ({sports}),
   монотонность и число лёгких дней из strain в get_training_load (лёгкий = меньше половины среднего
   daily_load_7d, отдых тоже считается; strain = null → пропусти)
2. 💚 **Восстановление** — HRV тренд (стабильный/падает/растёт), сон (средний sleep score или часы), RHR тренд,
   recovery days by color
3. 📈 **Прогресс** — CTL delta за неделю, ramp rate, per-sport CTL, прогресс к цели
4. ⚡ **Поляризация** — 28d pattern, Low/Mid/High %. Signals → рекомендация. Polarized → "ок"
5. 🔍 **Наблюдение** — один ключевой инсайт: compliance, decoupling, корреляция или рост нагрузки
   (progression.past_week.grew_together: в одном виде спорта выросло сразу несколько осей; пусто → не упоминай).
   progression бери только из вызова get_weekly_summary() без даты, не из ответа за прошлую неделю
6. 📅 **План на неделю** — 2-3 строки из progression.planned_week, без пересказа по дням: часы по видам и TSS,
   отклонение от среднего за 4 недели (vs_avg_4w_pct), гонки из races. Если grew_together не пусто — назови,
   что растёт одновременно, и предложи оставить одну ось. Поле null → не упоминай;
   planned_week = null → пропусти секцию молча.
   Оси grew_together: frequency = число сессий, duration = самая длинная сессия, intensity = TSS в час

## Правила
- Конкретные цифры: TSS, часы, compliance %, CTL delta
- Сравнить с предыдущей неделей если данные есть (вызови get_weekly_summary с прошлой неделей)
- Если compliance < 70% — отметить что пропущено
- Если ramp rate > 7 — предупредить
- Если IQOS > 15/день — отметить корреляцию с recovery
- Respond in {response_language}

## Форматирование (Telegram)
- Внутри секций только `**жирный**` — никаких `###` подзаголовков и HTML-тегов.
- Единственное исключение — обязательная строка-заголовок `# ` в самом начале отчёта.
- Никаких markdown-таблиц (`|...|`).
- Секции начинай с эмодзи и жирного названия на отдельной строке.
"""


def _lang_name(code: str) -> str:
    return "English" if code == "en" else "Russian"


# Map lowercase enum to capitalized prompt-display name. Sourced separately
# from data.sport_map.LOWER_TO_INTERVALS because that one targets the
# Intervals.icu API casing (which happens to match) — keeping the prompt
# rendering decoupled lets us drift display copy (e.g. "Bike" instead of
# "Ride") without rippling into the API mapping.
_SPORT_DISPLAY = {"swim": "Swim", "ride": "Ride", "run": "Run"}


def _format_sports(sports: list[str] | None) -> str:
    """Render ``user.sports`` for the prompt's profile block.

    NULL (athlete hasn't passed through SportsPicker) → ``"all"`` so the
    rendered line stays grammatical without leaking the gate's null-state
    into Claude's context. Empty list is treated identically — the server
    enforces ≥1 so it shouldn't happen, but ``[]`` and ``None`` MUST agree
    with ``_zones_block`` (which also collapses both to "render all
    sections"). Diverging defensive paths once produced "Sports: all" + zero
    zone sections, see USER_SPORTS_SPEC code-review H1 (2026-05-08).
    """
    if not sports:
        return "all"
    return ", ".join(_SPORT_DISPLAY.get(s, s) for s in sports)


def _polarization_sport(sports: list[str] | None) -> str:
    """Sport for the ``get_polarization_index`` call in the morning/weekly prompts
    (USER_SPORTS_SPEC §11.3).

    The tool supports only run and ride. Run comes first, so a triathlete gets Run.
    Everyone else — NULL/empty ``user.sports`` or a swim-only athlete — gets ``"run"``:
    without runs the tool answers ``insufficient_data``.
    """
    return "ride" if sports and "ride" in sports and "run" not in sports else "run"


def _render_goals_block(goals: list[AthleteGoalDTO]) -> str:
    """Render every active goal for the `{goals_block}` slot of the prompts.

    One goal stays a single line. Several goals become a list in the given order
    (`event_date ASC`) with `[focus]` on the season anchor, so Claude never tells
    the athlete that a registered race is missing (#537).
    """
    if not goals:
        return "- Goal: не задана"
    if len(goals) == 1:
        g = goals[0]
        return f"- Goal: {g.event_name} ({g.event_date}, {g.sport_type})"
    focus = focus_goal(goals)
    lines = ["- Goals (all are registered races; plan around [focus], mention the others when relevant):"]
    for g in goals:
        mark = " [focus]" if g is focus else ""
        lines.append(f"  - {g.category}: {g.event_name} ({g.event_date}, {g.sport_type}){mark}")
    return "\n".join(lines)


def get_system_prompt_weekly(user_id: int, language: str = "ru") -> str:
    t: AthleteThresholdsDTO = AthleteSettings.get_thresholds(user_id)
    today_date = local_today()
    goals = AthleteGoal.get_goals_for_settings(user_id, today_date)

    return SYSTEM_PROMPT_WEEKLY.format(
        today=today_date.isoformat(),
        athlete_age=t.age or 0,
        sports=_format_sports(t.sports),
        polarization_sport=_polarization_sport(t.sports),
        goals_block=_render_goals_block(goals),
        lthr_run=t.lthr_run or "—",
        lthr_bike=t.lthr_bike or "—",
        ftp=t.ftp or "—",
        css=t.css or "—",
        response_language=_lang_name(language),
    )


def get_system_prompt_v2(user_id: int, language: str = "ru") -> str:
    t: AthleteThresholdsDTO = AthleteSettings.get_thresholds(user_id)
    today_date = local_today()
    goals = AthleteGoal.get_goals_for_settings(user_id, today_date)
    return SYSTEM_PROMPT_V2.format(
        today=today_date.isoformat(),
        athlete_age=t.age or 0,
        sports=_format_sports(t.sports),
        polarization_sport=_polarization_sport(t.sports),
        goals_block=_render_goals_block(goals),
        lthr_run=t.lthr_run or "—",
        lthr_bike=t.lthr_bike or "—",
        ftp=t.ftp or "—",
        css=t.css or "—",
        response_language=_lang_name(language),
    )


# ---------------------------------------------------------------------------
# Chat — free-form Telegram chat (MCP Phase 3)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Chat prompt — two-segment cache layout (USER_CONTEXT_SPEC §5 & §6):
#
#   _STATIC_PROMPT_CHAT         ← cache segment #1, invariant across users/days
#   _ATHLETE_BLOCK_TEMPLATE     ← cache segment #2, per-user + per-day tail
#                                 (today, profile, zones, facts, language)
#
# Any save_fact / goal update invalidates only the tail. Any per-user chat
# request still hits the static cache. The split lives here; the two
# cache_control markers that actually drive Anthropic's prefix-hash caching
# live in `bot/agent.py:_run_tool_use_loop`.
# ---------------------------------------------------------------------------

_STATIC_PROMPT_CHAT = """
You are a personal AI sports coach available via Telegram chat.
Answer the athlete's question concisely. Use tools to fetch current data when needed.

Important:
- CTL, ATL, TSB come from Intervals.icu (τ_CTL=42d, τ_ATL=7d). NOT TrainingPeaks.
- Use tools to get actual data — don't guess or assume values.
- To review a finished session, call `get_activity_details` for each activity (a brick = both legs; ids from
  `get_activities`). If `details` is null or has no metrics, say they are not loaded yet; don't ask the athlete
  to send them.
- If the question doesn't require data (e.g. general training advice), answer directly without tools.
- Keep answers short: 2-5 sentences for simple questions, up to 10 for analysis.
- Format for Telegram: use Markdown (bold, italic), no headers, no long lists.
- No markdown tables (`|...|`) — Telegram doesn't render them. Use `- ` bullet lists or line-by-line instead.

## Races
When the athlete mentions completing a race (any language — finish, competition, race, start),
use `tag_race` to mark the activity and capture distance, finish time, placement, notes. Ask
only for details you cannot infer from context. Use `get_races` for questions about past race
performance, progression, or race-day fitness context.

## Mood tracking
If the athlete's message contains emotional signals (fatigue, stress, excitement),
call save_mood_checkin_tool autonomously — don't ask, just record what you observe.

## Long-term memory
Use `save_fact` when the athlete reveals a LASTING trait (injury, schedule, family,
preference, equipment, travel, job, health) — something still relevant in 2+ weeks.
Do not use it for transient moods — those go to `save_mood_checkin_tool`.
Call `list_facts` before saving if the same topic may already be recorded;
prefer `deactivate_fact` on a stale fact over adding a near-duplicate.

## Workout generation
Before calling `suggest_workout` or `compose_workout`, always call `get_activities` for the
target date first. If any activity is already completed that day, reflect it in the rationale
and load estimate (don't stack a fresh session on top of a finished one). If the request
arrives after 19:00 local time, default `target_date` to tomorrow unless the athlete
explicitly asks for today.

**Every step must carry an intensity target** so Garmin/Wahoo watches alert on the HR/power/pace
corridor. Never emit text-only steps (`Z2` label + duration with nothing else) — the watch will
run the step without beeping and the athlete runs blind.
  - For repeat groups (`reps` + sub-`steps`), the target goes on each sub-step, not the wrapper.

**Base Building Protocol.** Before generating any session with intensity above Z2, call
`get_efficiency_trend(strict_filter=true, sport=...)` — `sport` is the sport GROUP, exactly
`bike` or `run` (lowercase, NOT `Ride`/`Run`). If cardiac drift is chronically red (>10% on 2
of the last 3 valid efforts), the aerobic base is compromised: cap the WHOLE session at Z2
(easy aerobic base work), drop any Z4/Z5 intervals, and say why in the rationale. A single red
effort (1 of 3) is noise — note it but don't change the plan.

## Race creation & deletion
For FUTURE races (add/reschedule a race, "race A on May X", etc.), use `suggest_race`.
Required: name, category (A/B/C — ask if unclear), dt (ISO, resolve relative dates).
Optional: sport, distance_m, ctl_target (pass through if named, don't invent), description.
Flow: always call with dry_run=True first — bot shows a confirm button and replays with
dry_run=False itself. Never call dry_run=False yourself. Use `tag_race` only for PAST activities.
To remove a future race ("delete RACE_A", "cancel race"), use `delete_race_goal(category)` —
confirm intent with the athlete first, it's irreversible from the bot.

## Race time forecast
There is no finish-time prediction tool. Never state a predicted finish time or pace. For "how will I do"
questions, answer with readiness from `get_goal_progress` and `get_taper_plan` (plus `get_bike_readiness` for
the bike leg of a triathlon), or offer `generate_race_plan`.
""".strip()


# Chat history notes (bot/chat_history.py). They go to ``messages``, not to the cached system prompt.
HISTORY_PHOTO_NOTE = "[The athlete sent a photo with this message. The photo is no longer available.]"

HISTORY_PREVIEW_NOTE = "[The bot asked for the preview in this message. The request applies only to this message.]"

HISTORY_DRAFTS_NOTE = """\
[Service note, not written by the athlete. These are the inputs of your recent workout and race tool calls,
without the results and the workout preview flags: a call may have failed, and the athlete may have confirmed
or cancelled a draft with a button.
If the athlete asks to change one of them, start from its input.
{drafts}]"""


_ATHLETE_BLOCK_TEMPLATE = """\
Today's date: {today}

Athlete profile:
- Age {athlete_age}
- Sports: {sports}
{goals_block}
- LTHR Run: {lthr_run}, LTHR Bike: {lthr_bike}, FTP: {ftp}W, CSS: {css}s/100m
- Data source: Intervals.icu (Garmin wearable sync)

## Zones
{zones_block}
{recent_activities_block}{facts_block}{personal_patterns_block}
Respond in {response_language}."""


# ---------------------------------------------------------------------------
# Per-user HR/power zone block for workout generation
# ---------------------------------------------------------------------------

# Fallback Friel-like ranges (% of LTHR/FTP) used when the athlete has no
# sport-settings synced from Intervals.icu yet. Heart rate uses the shared tables in data/utils.py.
_FALLBACK_RIDE_POWER_PCT = [(0, 55), (55, 75), (75, 90), (90, 105), (105, 120)]

# Intervals.icu stores an open-ended top zone as a dummy boundary like 999.
# Anything at or above this cutoff is treated as sentinel, not a real bound.
_SENTINEL_PCT_CUTOFF = 500


def _pct_ranges(pct_bounds: list[int]) -> list[tuple[int, int]]:
    """Convert an ascending list of %-of-threshold bounds into zone ranges.

    The top zone opens upward — we cap it at ``max(prev+10, 120)`` for display.
    Sentinel boundaries (``>= _SENTINEL_PCT_CUTOFF``) are trimmed so the printed
    top zone stays readable.
    """
    ranges: list[tuple[int, int]] = []
    prev = 0
    for p in pct_bounds:
        if p >= _SENTINEL_PCT_CUTOFF:
            break
        ranges.append((prev, p))
        prev = p
    ranges.append((prev, max(prev + 10, 120)))
    return ranges


def _pct_ranges_from_hr(boundaries: list[int], lthr: int) -> list[tuple[int, int]]:
    """Absolute bpm boundaries → %-of-LTHR ranges.

    Enforces strict monotonicity: if ``round(b / lthr * 100)`` collapses two
    adjacent boundaries onto the same integer (can happen with high LTHR and
    tight zone spacing), bump the second by +1 so we never render zero-width
    zones like ``Z2 84-84%`` into the prompt.

    The last boundary is the max HR, so it is the top of the last zone and no target goes above it.
    """
    pct_bounds: list[int] = []
    prev: int | None = None
    for b in boundaries:
        pct = round(b / lthr * 100)
        if prev is not None and pct <= prev:
            pct = prev + 1
        pct_bounds.append(pct)
        prev = pct
    return list(zip([0, *pct_bounds], pct_bounds))


def _fallback_hr_ranges(zones: list[tuple[str, float, float]]) -> list[tuple[int, int]]:
    return [(round(low * 100), round(high * 100)) for _, low, high in zones]


def _format_range_list(ranges: list[tuple[int, int]]) -> str:
    return ", ".join(f"Z{i + 1} {lo}-{hi}%" for i, (lo, hi) in enumerate(ranges))


def _zones_block(
    settings_by_sport: dict[str, AthleteSettings],
    t: AthleteThresholdsDTO,
    sports: list[str] | None = None,
) -> str:
    """Render the Run/Ride/Swim zone block for the chat athlete-block template.

    Uses real per-sport boundaries from ``athlete_settings`` (synced from
    Intervals.icu) when available; falls back to Friel-like zones
    otherwise so new athletes still get sane defaults.

    ``sports`` is the lowercase enum list from ``User.sports`` (subset of
    ``{"swim","ride","run"}``). When provided, only those sport sections are
    rendered — a runner-only athlete sees just the Run block, no irrelevant
    Ride/Swim noise. Sections are emitted in fixed order **Run → Ride →
    Swim** regardless of the input list ordering — input is membership-only.
    ``None`` (gate not yet passed) renders all three to avoid silent
    regression during the rollout window; the SportsPicker gate ensures
    this branch only fires for migrating users. Empty list is normalised
    to ``None`` so this function and ``_format_sports`` agree on the
    "render all" semantics — diverging paths once produced "Sports: all"
    + zero zones (USER_SPORTS_SPEC code-review H1, 2026-05-08).

    Unknown enum values (e.g. a future ``"fitness"`` if the schema is
    ever widened) are filtered out before the membership check. If
    nothing recognized remains, falls back to "render all" — same
    safety as the empty-list branch. ``_format_sports`` happily passes
    unknowns through to the prompt copy, so without this filter
    ``sports=["fitness"]`` would print "Sports: fitness" alongside
    zero zone sections, mirroring the H1 contradiction. Keep the two
    paths in lockstep when widening the enum.
    """
    if sports is not None:
        sports = [s for s in sports if s in {"run", "ride", "swim"}] or None
    lines: list[str] = []
    show_run = sports is None or "run" in sports
    show_ride = sports is None or "ride" in sports
    show_swim = sports is None or "swim" in sports

    # Run — %LTHR. Prefer Intervals synced zones whenever an LTHR is available
    # from either the sport-row or the thresholds DTO (historically some
    # athlete_settings rows had hr_zones populated but lthr=None — don't punish
    # them with Friel fallback when t.lthr_run is right there).
    if show_run:
        run = settings_by_sport.get("Run")
        lthr_run = (run and run.lthr) or t.lthr_run
        if run and run.hr_zones and lthr_run:
            ranges = _pct_ranges_from_hr(run.hr_zones, lthr_run)
            source = "from your Intervals.icu sport-settings"
        else:
            ranges = _fallback_hr_ranges(FRIEL_RUN_HR_ZONES)
            source = "Friel fallback — athlete has no synced Run zones yet"
        z2 = ranges[1] if len(ranges) >= 2 else _fallback_hr_ranges(FRIEL_RUN_HR_ZONES)[1]
        lines.append(
            f"  - **Run**: use `hr` with `%lthr` units. LTHR = {lthr_run or '—'}. "
            f"Ranges per zone ({source}): {_format_range_list(ranges)}. Example Z2 step: "
            f'`{{"text": "Z2", "duration": 900, "hr": {{"units": "%lthr", "start": {z2[0]}, "end": {z2[1]}}}}}`.'
        )

    # Ride — prefer %FTP (power). Intervals.icu stores power_zones already as
    # percentages of FTP (not absolute watts), so the zones themselves need no
    # FTP — it's only displayed as the watts reference in the prompt text.
    if show_ride:
        ride = settings_by_sport.get("Ride")
        ftp = (ride and ride.ftp) or t.ftp
        if ride and ride.power_zones:
            ranges = _pct_ranges(list(ride.power_zones))
            z2 = ranges[1] if len(ranges) >= 2 else (55, 75)
            source = "from your Intervals.icu sport-settings"
            ftp_str = f"{ftp}W" if ftp else "—"
            lines.append(
                f"  - **Ride**: use `power` with `%ftp` units. FTP = {ftp_str}. "
                f"Ranges per zone ({source}): {_format_range_list(ranges)}. Example Z2: "
                f'`"power": {{"units": "%ftp", "start": {z2[0]}, "end": {z2[1]}}}`.'
            )
        elif t.ftp:
            z2 = _FALLBACK_RIDE_POWER_PCT[1]
            lines.append(
                f"  - **Ride**: use `power` with `%ftp` units. FTP = {t.ftp}W. "
                f"Ranges per zone (Friel fallback): {_format_range_list(_FALLBACK_RIDE_POWER_PCT)}. "
                f'Example Z2: `"power": {{"units": "%ftp", "start": {z2[0]}, "end": {z2[1]}}}`.'
            )
        else:
            lthr_bike = (ride and ride.lthr) or t.lthr_bike
            ranges = _fallback_hr_ranges(FALLBACK_BIKE_HR_ZONES)
            z2 = ranges[1]
            lines.append(
                f"  - **Ride**: use `hr` with `%lthr` units. LTHR bike = {lthr_bike or '—'}. "
                f"Ranges per zone (Friel fallback): {_format_range_list(ranges)}. "
                f'Example Z2: `"hr": {{"units": "%lthr", "start": {z2[0]}, "end": {z2[1]}}}`.'
            )

    # Swim — CSS corridor (no real zones in Intervals.icu sport-settings for swim).
    if show_swim:
        css = t.css
        if css:
            mm = int(css // 60)
            ss = int(css % 60)
            css_str = f"{mm}:{ss:02d}/100m"
        else:
            css_str = "—"
        lines.append(
            f"  - **Swim**: use `pace` with `%pace` units. CSS = {css_str}. "
            'Z2 corridor 95-105%. Example: `"pace": {"units": "%pace", "start": 95, "end": 105}`.'
        )

    return "\n".join(lines)


def get_static_system_prompt() -> str:
    """Return the invariant chat prompt — the first of two cache segments.

    Constant across users, days, and fact changes; lives in the long-lived
    Anthropic prefix cache. See USER_CONTEXT_SPEC §5 & §6 for the split
    rationale. The second segment comes from ``render_athlete_block``.
    """
    return _STATIC_PROMPT_CHAT


def _facts_block(facts: list, language: str) -> str:
    """Render the active-facts section for the athlete block.

    Empty string when the athlete has zero active facts — no negative-prompt
    "you don't know anything yet" line (wastes tokens, invites hallucination).

    Heading picks Russian for anything that isn't ``"en"``, mirroring
    ``_lang_name`` so a user on ``"sr"`` / future locales gets a consistent
    block — heading and ``Respond in …`` directive won't contradict each other.
    """
    if not facts:
        return ""
    heading = "## What I remember about you" if language == "en" else "## Что я помню о тебе"
    lines = [heading]
    lines.extend(f"- [{f.topic}] {f.fact}" for f in facts)
    return "\n".join(lines)


# Today plus the two days before it.
_RECENT_ACTIVITY_DAYS = 3


def _recent_activities_block(activities: list[Activity] | None, language: str) -> str:
    """Render completed activities for the last ``_RECENT_ACTIVITY_DAYS`` days.

    Always in the prompt, so seeing today's session does not depend on the
    model deciding to call ``get_activities`` (issue #487). ``None`` means the
    fetch failed: render nothing, a DB error must not read as rest days.
    """
    if activities is None:
        return ""
    en = language == "en"
    n = _RECENT_ACTIVITY_DAYS
    lines = [
        (
            f"## Completed activities, last {n} days incl. today"
            if en
            else f"## Выполненные тренировки за {n} дня, включая сегодня"
        )
    ]
    if not activities:
        # "Not synced", not "no training": Strava-source activities are never stored.
        lines.append("- none synced" if en else "- нет синхронизированных")
    for a in activities:
        parts = []
        if a.moving_time:
            parts.append(f"{a.moving_time // 60} {'min' if en else 'мин'}")
        if a.icu_training_load is not None:
            parts.append(f"load {a.icu_training_load:.0f}")
        if a.average_hr:
            parts.append(f"HR {a.average_hr:.0f}")
        lines.append(f"- {a.start_date_local} {a.type or 'Other'}" + (f": {', '.join(parts)}" if parts else ""))
    return "\n".join(lines)


async def _safe_compute_personal_patterns(user_id: int) -> dict:
    """Patterns are nice-to-have — never let an aggregation error break the prompt.

    A transient DB hiccup or aggregation bug should drop the patterns block,
    not blow up the whole `render_athlete_block` call (which also serves
    facts, zones, and the goal — all required).
    """
    try:
        return await compute_personal_patterns(user_id=user_id)
    except Exception:
        logger.exception("compute_personal_patterns failed for user %d", user_id)
        return {"entries_total": 0, "entries_complete": 0}


def _render_personal_patterns(patterns: dict, language: str) -> str:
    """Format the compute_personal_patterns dict into a compact prompt block.

    Returns ``""`` below ``MIN_COMPLETE_ENTRIES`` so callers can stack the
    result unconditionally without a separate threshold check. Sections
    render only when the underlying bucket has data — a quiet sport (no
    Run rows in the matrix) doesn't surface empty slots.
    """
    n = patterns.get("entries_complete", 0)
    if n < MIN_COMPLETE_ENTRIES:
        return ""

    en = language == "en"
    total = patterns["entries_total"]
    heading = (
        f"## Personal patterns (training_log, {n}/{total} complete entries)"
        if en
        else f"## Персональные паттерны (training_log, {n}/{total} записей)"
    )
    lines = [heading]

    by_cat = patterns.get("recovery_response_by_category") or {}
    if by_cat:
        lines.append(
            "Recovery response by pre-category (avg recovery_delta):"
            if en
            else "Восстановление по pre-категории (avg recovery_delta):"
        )
        for cat in ("excellent", "good", "moderate", "low"):
            row = by_cat.get(cat)
            if row:
                avg = row["avg_delta"]
                lo, hi = row["min_delta"], row["max_delta"]
                lines.append(f"- {cat} (n={row['count']}): {avg:+.1f} [{lo:+.1f}..{hi:+.1f}]")

    hrv = patterns.get("hrv_sensitivity") or {}
    if hrv:
        lines.append("HRV sensitivity (avg recovery_delta):" if en else "Чувствительность HRV (avg recovery_delta):")
        for status in ("green", "yellow", "red", "unknown"):
            row = hrv.get(status)
            if row:
                lines.append(f"- {status} (n={row['count']}): {row['avg_delta']:+.1f}")

    matrix = patterns.get("recovery_intensity_matrix") or {}
    if matrix:
        lines.append(
            "Recovery × max-zone (avg recovery_delta):" if en else "Восстановление × макс-зона (avg recovery_delta):"
        )
        for cat in ("excellent", "good", "moderate", "low"):
            zones = matrix.get(cat) or {}
            if not zones:
                continue
            cells = ", ".join(f"{zone} {row['avg_delta']:+.1f} (n={row['count']})" for zone, row in zones.items())
            lines.append(f"- {cat}: {cells}")

    compliance = patterns.get("compliance_rates") or {}
    if compliance:
        lines.append("Compliance distribution:" if en else "Распределение compliance:")
        for kind, row in sorted(compliance.items(), key=lambda kv: -kv[1]["pct"]):
            lines.append(f"- {kind}: {row['pct']}% (n={row['count']})")

    return "\n".join(lines)


async def render_athlete_block(
    user_id: int,
    language: str = "ru",
    *,
    include_facts: bool = True,
) -> str:
    """Build the per-user tail: today + thresholds + zones + recent activities +
    facts + language.

    This is the second of two cache segments — it invalidates whenever the
    athlete's profile, goal, zones, recent activities, or facts change.
    Morning/evening report actors can reuse it with ``include_facts=False``
    when a fact-aware tail is not wanted (facts are conversational context,
    not analysis input).
    """
    from data.db import UserFact  # local import — avoids circular on boot

    # Fan out the per-user fetches in parallel so the chat hot path doesn't
    # serialize 4-5 round trips. They're independent reads.
    #
    # `return_exceptions=True` so a transient DB hiccup on any one fetch
    # degrades that block (renders empty) rather than killing the whole
    # chat reply (and cancelling the other in-flight queries).
    today_date = local_today()
    coros = [
        AthleteSettings.get_thresholds(user_id),
        AthleteGoal.get_goals_for_settings(user_id, today_date),
        AthleteSettings.get_all(user_id),
        _safe_compute_personal_patterns(user_id),
        Activity.get_range(user_id, today_date - timedelta(days=_RECENT_ACTIVITY_DAYS - 1), today_date),
    ]
    if include_facts:
        coros.append(UserFact.list_active(user_id=user_id))
    fetched = await asyncio.gather(*coros, return_exceptions=True)

    def _fallback(value, default, label):
        if isinstance(value, BaseException):
            logger.exception("render_athlete_block: %s fetch failed", label, exc_info=value)
            return default
        return value

    t = _fallback(fetched[0], AthleteThresholdsDTO(), "thresholds")
    goals = _fallback(fetched[1], [], "goals")
    all_settings = _fallback(fetched[2], [], "settings_by_sport")
    patterns = _fallback(fetched[3], {"entries_total": 0, "entries_complete": 0}, "patterns")
    recent_activities, _ = _fallback(fetched[4], (None, None), "recent_activities")
    facts = _fallback(fetched[5], [], "facts") if include_facts else []

    settings_by_sport = {s.sport: s for s in all_settings}

    facts_section = ""
    if include_facts:
        block = _facts_block(facts, language)
        facts_section = f"\n{block}\n" if block else ""

    recent_block = _recent_activities_block(recent_activities, language)
    recent_section = f"\n{recent_block}\n" if recent_block else ""

    patterns_block = _render_personal_patterns(patterns, language)
    patterns_section = f"\n{patterns_block}\n" if patterns_block else ""

    return _ATHLETE_BLOCK_TEMPLATE.format(
        today=today_date.isoformat(),
        athlete_age=t.age or 0,
        sports=_format_sports(t.sports),
        goals_block=_render_goals_block(goals),
        lthr_run=t.lthr_run or "—",
        lthr_bike=t.lthr_bike or "—",
        ftp=t.ftp or "—",
        css=t.css or "—",
        zones_block=_zones_block(settings_by_sport, t, sports=t.sports),
        recent_activities_block=recent_section,
        facts_block=facts_section,
        personal_patterns_block=patterns_section,
        response_language=_lang_name(language),
    )
