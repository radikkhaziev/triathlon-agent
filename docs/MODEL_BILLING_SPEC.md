# Model Billing Spec — prepaid Stars + выбор модели

> Замена донатной системы на prepaid-баланс Telegram Stars с per-request тарификацией и выбором модели через `/model`. Haiku — бесплатный дефолт для всех; Sonnet/Opus списывают баланс; при нуле — автоматический fallback на Haiku.

Status: 📋 spec only, не реализовано.

---

## 1. Мотивация

Сейчас `/donate` — добровольный донат (`star_transactions`), который влияет только на `CHAT_DAILY_LIMIT_DONOR`. Стоимость Claude API не связана с тем, что платит пользователь: тяжёлый пользователь на Sonnet стоит десятки долларов в месяц, донат опционален.

Переходим к модели «аванс → тарификация»:

1. Пользователь пополняет баланс звёздами (Stars = XTR).
2. Выбирает модель (`/model`): Haiku (бесплатно) / Sonnet / Opus.
3. Все AI-поверхности (чат, утренний/вечерний/недельный отчёты, race plan, описания активностей) работают на выбранной модели.
4. Каждый вызов Claude API логируется в ledger и списывает баланс по курсу **API cost × 3**.
5. Баланс ≤ 0 → тихий downgrade на Haiku до следующего пополнения.
6. Футер в каждом ответе: `⚡ Sonnet · 142 ⭐ · /model`.

## 2. Экономика

### 2.1 Курс и константы (config.py)

| Константа | Значение | Комментарий |
|---|---|---|
| `BILLING_MARKUP` | `3.0` | Наценка ×3 на себестоимость API |
| `BILLING_STAR_USD` | `0.013` | Выручка разработчика за 1 ⭐ (Fragment/TON, desktop-покупка; mobile ≈ $0.009 из-за 30% Apple/Google — принимаем оптимистичный курс, наценка ×3 покрывает разницу) |
| `BILLING_DEFAULT_MODEL` | `haiku` | Дефолт и fallback |

Формула списания за один API-вызов:

```
cost_usd = Σ(tokens_kind × price_kind)          # по прайсу модели
charge_millistars = ceil(cost_usd × BILLING_MARKUP / BILLING_STAR_USD × 1000)
```

Внутренняя единица — **millistars** (1 ⭐ = 1000 m⭐, BIGINT) — чтобы не терять копейки на округлении: типичный вызов стоит единицы звёзд, per-call округление до целой звезды дало бы скрытую наценку ещё ×1.5–2.

### 2.2 Прайс моделей (актуален на 2026-09, USD за MTok)

| Tier | Model ID | input | output | cache read | cache write |
|---|---|---|---|---|---|
| `haiku` | `claude-haiku-4-5` | 1.00 | 5.00 | 0.10 | 1.25 |
| `sonnet46` | `claude-sonnet-4-6` | 3.00 | 15.00 | 0.30 | 3.75 |
| `sonnet5` | `claude-sonnet-5` | 2.00 | 10.00 | 0.20 | 2.50 |
| `opus` | `claude-opus-4-8` | 5.00 | 25.00 | 0.50 | 6.25 |

С 2026-09-22 прод целиком работает на `sonnet5` (см. `IMPLEMENTATION_STATUS.md` «Claude model migration»). Прайс Sonnet 5 $2/$10 с сентября 2026 **стандартный**, а не intro — Anthropic отменил запланированное повышение до $3/$15, поэтому допущение «intro как скрытая маржа» снято и реестр закладывает $2/$10. Нюансы: (1) новый токенизатор даёт ~1.3× токенов на тот же текст — реальная экономия против `sonnet46` по input ~13%, а не 33%; (2) на tool-loop поверхностях (чат, отчёты) Sonnet 5 по умолчанию думает (adaptive thinking, `effort: high`), thinking-токены биллятся как output и в оценках §2.3 не учтены — калибровать по ledger; (3) `sonnet46` — legacy-модель (дороже и слабее), тир оставлен до решения в decisions log; перепроверить по ledger-данным после релиза и отразить в подписях `/model`.

Прайс — данные, не код: хранится в `data/billing/models.py` реестре `MODEL_TIERS` и правится одним PR при изменении цен Anthropic. **Haiku включена в реестр с ценами, но флагом `billable=False`** — usage логируется в ledger с `charged_millistars=0` (для мониторинга себестоимости free-tier).

### 2.3 Ориентировочные списания (×3, курс 0.013)

Профиль типового чат-сообщения (tool-loop ~2 вызова): 5k input + 20k cache read + 1k output. Утренний отчёт (~6 tool-вызовов): 15k input + 60k cache read + 2.5k output.

| Поверхность | Sonnet 4.6 | Sonnet 5 ($2/$10, токенизатор ×~1.3, без thinking) | Opus |
|---|---|---|---|
| Чат-сообщение | ~8 ⭐ | ~7 ⭐ | ~14 ⭐ |
| Утренний отчёт | ~23 ⭐ | ~20 ⭐ | ~39 ⭐ |
| Недельный отчёт | ~25–35 ⭐ | ~22–30 ⭐ | ~45–60 ⭐ |

⚠️ Это **расчётные допущения** (профиль: отчёт = 15k input + 60k cache read + 2.5k output), а не измерения. Две поправки: (1) отчётный луп в `tasks/tools.py:764` сегодня **без prompt caching** — system + MORNING_TOOLS пересылаются полной ценой каждую итерацию, реальная себестоимость отчёта $0.15–0.25 (≈35–55 ⭐ на Sonnet); добавление `cache_control` в луп (Phase 1, обязательное) возвращает к таблице выше. (2) Тарифы не публикуются до shadow-режима: Phase 1 месяц пишет ledger с `charged_millistars=0`, §2.3 калибруется по факту, и только Phase 2 включает списания.

Итого «всё на Sonnet 5» ≈ 800–1050 ⭐/мес (на Sonnet 4.6 было бы 900–1200) (26 утренних + 26 вечерних + 4 недельных + умеренный чат). Пользователь покупает это у Telegram за ~$20–25 — сопоставимо с подпиской на Claude Pro, что выглядит честно для персонального коуча.

Пресеты пополнения: `ALLOWED_DONATE_AMOUNTS = (50, 200, 500)` → **(100, 500, 1000, 2500)**.

## 3. Data model

### 3.1 `users` — новые колонки

```
selected_model     String(16)  NOT NULL DEFAULT 'haiku'   -- tier id, не model string
balance_millistars BigInteger  NOT NULL DEFAULT 0
```

`last_donation_at` остаётся (историческое поле), но donor-окно (`CHAT_DONOR_WINDOW_DAYS`, `CHAT_DAILY_LIMIT_DONOR`) выпиливается — см. §7.

### 3.2 `billing_ledger` — новая таблица (source of truth)

```
id                    BigInteger PK
user_id               FK users, indexed
created_at            DateTime, server_default now, indexed
kind                  String(8)     -- 'charge' | 'topup' | 'adjust'
source                String(32)    -- 'chat' | 'morning_report' | 'evening_report'
                                    -- | 'weekly_report' | 'race_plan' | 'activity_desc' | 'topup' | 'manual'
model_tier            String(16) NULL      -- haiku/sonnet/opus (NULL для topup)
input_tokens          Integer DEFAULT 0
output_tokens         Integer DEFAULT 0
cache_read_tokens     Integer DEFAULT 0
cache_creation_tokens Integer DEFAULT 0
cost_usd_micro        BigInteger DEFAULT 0  -- себестоимость в µUSD
amount_millistars     BigInteger            -- signed: charge < 0, topup > 0
balance_after         BigInteger            -- баланс после проводки (аудит)
star_transaction_id   FK star_transactions NULL  -- связь topup ↔ платёж
```

Инварианты: `SUM(amount_millistars) per user == users.balance_millistars` (проверяется тестом и `/health`-репортом); topup-строка создаётся **только** при первом insert `StarTransaction.create()` (существующий `ON CONFLICT DO NOTHING RETURNING` уже даёт идемпотентность от webhook-ретраев — `data/db/tracking.py:298`).

`api_usage_daily` остаётся как дневной агрегат для существующих потребителей (`mcp_server/tools/usage.py`), но перестаёт быть единственным местом учёта.

### 3.3 Реестр моделей — `data/billing/models.py`

```python
@dataclass(frozen=True)
class ModelTier:
    tier: str           # 'haiku'
    model_id: str       # 'claude-haiku-4-5'
    label: str          # 'Haiku — быстрая, бесплатно'
    billable: bool
    price: TokenPrices  # usd per MTok: input/output/cache_read/cache_write

MODEL_TIERS: dict[str, ModelTier]
```

Убирает **5 хардкодов** `"claude-sonnet-5"`: `bot/agent.py:56`, `data/race_plan_service.py:926`, `tasks/tools.py:772` + `:812` (`WEEKLY_MODEL`), `tasks/actors/activities.py:1081`. Системный `tasks/actors/changelog.py:31` — не per-user, остаётся на своём хардкоде и **не тарифицируется** (нет user_id).

## 4. Flow

### 4.1 Резолв модели (начало запроса, не середина tool-loop)

```
def resolve_model(user) -> ModelTier:
    tier = MODEL_TIERS[user.selected_model]
    if tier.billable and user.balance_millistars <= 0:
        return MODEL_TIERS['haiku']   # + пометить downgrade для футера
    return tier
```

Решение принимается **один раз на запрос/отчёт**. Внутри tool-loop модель не переключается, даже если баланс ушёл в минус на середине — последний запрос дорабатывает на выбранной модели, баланс может стать слегка отрицательным (компенсируется наценкой; следующий запрос уже уйдёт на Haiku).

### 4.2 Списание — `data/billing/service.py:charge_usage()`

Вызывается после каждого Claude-вызова (per `response.usage`, суммарно за tool-loop — как сейчас `_accumulate_usage()` в `bot/agent.py:151`):

```
UPDATE users SET balance_millistars = balance_millistars - :charge WHERE id = :uid
INSERT INTO billing_ledger (...)
```

Атомарно в одной транзакции. Fail-open по образцу `_check_dry_run_quota` (`data/race_plan_service.py:624`): ошибка биллинга не должна ронять ответ пользователю — залогировать в Sentry, ответ отдать.

Точки интеграции (сейчас usage пишут только 2 из 6!):

| Call site | Пишет usage сейчас | Действие |
|---|---|---|
| `bot/agent.py:233` (чат) | ✅ `ApiUsageDaily` | + `charge_usage(source='chat')` |
| `data/race_plan_service.py:948` | ✅ | + `charge_usage(source='race_plan')` |
| `tasks/tools.py:764` (morning) | ❌ | + usage + `charge_usage(source='morning_report')` |
| `tasks/tools.py:880` (weekly) | ❌ | + usage + `charge_usage(source='weekly_report')` |
| `tasks/actors/reports.py:545` (evening) | ❌ | аналогично |
| `tasks/actors/activities.py:1077` | ❌ | + usage + `charge_usage(source='activity_desc')` |

### 4.3 `/model` — новая команда

`CommandHandler("model")` в `bot/main.py` (регистрация рядом с `:1731`), `@user_required`. Inline-клавиатура:

```
⚡ Модель: Sonnet 5 · Баланс: 142 ⭐

○ Haiku — быстрая, бесплатно
○ Sonnet 4.6 — прежняя, ~8 ⭐/сообщение    [callback model:sonnet46]
● Sonnet 5 — умная, ~7 ⭐/сообщение        [callback model:sonnet5]
○ Opus — максимум, ~14 ⭐/сообщение        [callback model:opus]

[➕ Пополнить]                              [callback → /topup flow]
```

Выбор платной модели при нулевом балансе разрешён (сохраняется в `selected_model`), но с предупреждением «баланс 0 — пока работает Haiku, пополни: /topup».

### 4.4 `/topup` — рефакторинг `/donate`

Существующий флоу (`bot/main.py:1522-1639`) сохраняется целиком (invoice XTR → precheckout → successful_payment), меняется семантика:

- `successful_payment_callback`: после `StarTransaction.create()` (первый insert) → `credit_balance(user, amount×1000, star_transaction_id)` → ответ «Баланс: N ⭐».
- `payload` префикс `donate_` → `topup_` (precheckout принимает оба на переходный период).
- `/donate` остаётся алиасом `/topup` на 1-2 релиза.
- Refunds: как сейчас — вручную через shell (`bot.refund_star_payment()` + `refunded_at`), плюс компенсирующая ledger-строка `kind='adjust'`. Автоматики нет (Phase 3, если появятся объёмы).

### 4.5 Футер

Добавляется **кодом бота, не моделью** (модель футер не видит и не генерирует — иначе будет галлюцинировать баланс). Точки: конец чат-ответа перед отправкой в Telegram; конец текста утреннего/вечернего/недельного отчёта в актерах.

```
—
⚡ Sonnet · 134 ⭐ · /model
```

Вариации (i18n через `_()`, каталоги `locale/`):
- обычный: `⚡ {label} · {balance} ⭐ · /model`
- Haiku: `⚡ Haiku (бесплатно) · /model` — баланс не показываем, чтобы не давить
- downgrade произошёл в этом запросе: `⚡ Haiku — баланс закончился · /topup` (одна строка, без отдельного сообщения)
- low balance (< ~5 чат-сообщений на текущей модели): `⚡ Sonnet · 34 ⭐ (заканчивается) · /topup`

### 4.6 Rate limits

`CHAT_DAILY_LIMIT` остаётся **только для Haiku** со значением **10 сообщений/день** (защита free-tier от абьюза). Лимит применяется к фактически отработавшей модели: пользователь с `selected_model=sonnet5` и нулевым балансом после downgrade считается Haiku-пользователем и упирается в те же 10. При достижении лимита — сообщение «Дневной лимит бесплатной модели исчерпан. Пополни баланс (/topup) или возвращайся завтра». Автоматические отчёты под лимит **не** попадают (это не чат). Для платных моделей дневной лимит снимается — экономический лимит и есть баланс. `CHAT_DAILY_LIMIT_DONOR` + donor-окно по `last_donation_at` (`config.py:41-50`, гейт `bot/main.py:602`) удаляются.

Техническая деталь: текущий гейт считает через `ApiUsageDaily.get_today_request_count()` — все запросы без разбора модели. Новый счётчик — по `billing_ledger` (`source='chat' AND model_tier='haiku' AND created_at::date = today`), чтобы платные сообщения не съедали бесплатную квоту.

## 5. Миграция и переходный период

- Alembic: колонки `users.selected_model`/`balance_millistars` + таблица `billing_ledger`. Все существующие пользователи стартуют `haiku` / баланс 0 — **день релиза ничего не ломает**, все просто оказываются на бесплатной Haiku.
- Прошлые донаты **не конвертируются** в баланс — это были донаты, не аванс (решение 2026-07-10).
- Owner — на общих правилах (dog-fooding экономики). Для отладки — ручная проводка `kind='adjust'` через shell.
- Demo-пользователи (`is_demo()`): AI-текст и так застаблен (`demo_stub`) — биллинг не касается.
- Анонс: `broadcast-migration` CLI — сообщение о новой системе + что изменилось для активных пользователей.

## 6. Наблюдаемость

- MCP-тул `get_api_usage` расширяется полями `cost_usd` / `charged_stars` / `balance` (следом — карточка в webapp `/settings`: баланс, текущая модель, история ledger; Phase 3).
- Sentry-алерт: `balance_after < -5000 m⭐` (минус больше 5 ⭐ — значит resolve_model где-то не отработал).
- Недельный owner-отчёт: Σ cost_usd vs Σ charged (маржа фактическая vs ×3 плановая).

## 7. Scope (фазы)

### Phase 1 — фундамент + shadow mode
Реестр `MODEL_TIERS` + замена 5 хардкодов; миграция БД; `charge_usage()`/`credit_balance()`; usage-запись на 4 непокрытых call-sites; `resolve_model()` в чате и всех актерах; **prompt caching в отчётных лупах** (`generate_morning_report_via_mcp`, weekly — `cache_control` на system + tools; итерации лупа укладываются в 5-мин TTL, срез себестоимости ~×2). **Shadow mode**: весь Phase 1 ledger пишется с `charged_millistars=0` — собираем реальную себестоимость по поверхностям, калибруем §2.3 перед включением списаний. Тесты: детерминированный расчёт charge по прайсу, инвариант ledger↔balance, идемпотентность topup при webhook-ретрае, fallback при нуле.

### Phase 2 — UX
`/model` + callbacks; `/topup` рефакторинг + кредитование; футер на всех поверхностях; low-balance/downgrade строки; удаление donor-логики; broadcast-анонс; i18n (ru/en каталоги + webapp json).

### Phase 3 — поверхности и автоматика
Webapp `/settings`: баланс, пикер модели, история списаний; owner-дашборд маржи; авто-refund flow при жалобах; возможно undo-паттерн (inline-кнопка) для случайного выбора Opus.

### Вне scope
Подписки (Stars subscriptions API), скидка за batch/off-peak, посуточные тарифы, реферальные бонусы.

## 8. Открытые вопросы

1. Пре-чек перед **дорогими фоновыми** отчётами: если у пользователя Opus и баланс 30 ⭐, утренний отчёт (~39 ⭐) уведёт в минус. Вариант: для отчётов требовать баланс ≥ оценки стоимости, иначе Haiku. Решить в Phase 1 по факту цифр.
2. Показывать ли в `/model` точную смету «⭐/отчёт» (динамически из среднего по ledger) или статичные оценки из §2.3.
3. Нужен ли `set_my_commands` (сейчас меню команд вообще не публикуется) — заодно опубликовать весь список.

## 9. Decisions log

- **2026-07-10** — курс наценки ×3 к себестоимости API; курс звезды $0.013 (desktop-выручка, mobile-разница поглощается наценкой).
- **2026-07-10** — Haiku бесплатна для всех и не тарифицируется (логируется с charge=0); никакого grandfathering — прошлые донаты не конвертируются; owner на общих правилах.
- **2026-07-10** — тарифицируются все per-user поверхности, включая автоматические отчёты (не только чат).
- **2026-07-10** — внутренняя единица millistars (BIGINT), округление ceil per-call; ledger — source of truth, `api_usage_daily` остаётся агрегатом.
- **2026-07-10** — футер рендерится кодом, а не моделью; downgrade — тихий (строка в футере, без отдельного сообщения).
- **2026-07-10** — оценки §2.3 признаны допущениями: отчётный луп без caching стоит ×2 от таблицы; Phase 1 = shadow mode (charge=0) + обязательный `cache_control` в отчётных лупах; тарифы публикуются после калибровки по реальному ledger.
- **2026-07-10** — `CHAT_DAILY_LIMIT = 10` для Haiku (по фактической модели, включая downgrade-случай); платные модели без дневного лимита; отчёты лимитом не считаются.
- **2026-07-10** — два Sonnet-тира: `sonnet46` (`claude-sonnet-4-6`) и `sonnet5` (`claude-sonnet-5`), одинаковый стандартный прайс $3/$15; intro $2/$10 Sonnet 5 (до 2026-08-31) не транслируем в тариф — доп. маржа на переходный период; токенизатор Sonnet 5 ×1.0–1.35 → фактические списания выше при равном прайсе.
- **2026-09-22** — прод мигрирован на `claude-sonnet-5` (все call-site'ы, `IMPLEMENTATION_STATUS.md` «Claude model migration»). Прайс $2/$10 стал стандартным (Anthropic отменил повышение до $3/$15 с 2026-09-01) — реестр §2.2 и оценки §2.3 пересчитаны, допущение «intro как скрытая маржа» снято. Thinking-токены (adaptive по умолчанию на чате/отчётах) в §2.3 не учтены — калибровать по ledger. **Открыто:** нужен ли тир `sonnet46` после миграции (legacy, дороже и слабее) — решить до Phase 1.
- **2026-07-10** — первый реальный замер (`scripts/measure_report_cost.py`, user 1, morning report на `claude-sonnet-4-6`): as-is $0.114 / 26 ⭐, cached $0.089 / 20 ⭐. Две поправки к допущениям §2.3: (1) реальный профиль отчёта меньше модельного — 4 tool-вызова, ~28k input as-is / ~12.5k input + 13.8k cache read при кэшировании, а не 15k+60k; (2) кэш на коротком отчёте даёт ×1.28, а не ×2 (наценка за cache-write съедает выигрыш при малом кэш-префиксе ~4.6k токенов; ×2 из §2.3 верен для профиля с 60k cache-read). Итог ~20 ⭐ попадает в вилку §2.3 (~23 ⭐), но по другой причине. **n=1** (один юзер, один день, один тип отчёта) — не замена shadow-mode калибровке по ledger, таблица §2.3 не трогается.
