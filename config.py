from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Telegram
    TELEGRAM_BOT_TOKEN: SecretStr = SecretStr("")
    TELEGRAM_BOT_USERNAME: str = ""  # without @, used by Telegram Login Widget
    TELEGRAM_WEBHOOK_URL: str = ""  # empty = polling mode

    # Anthropic
    ANTHROPIC_API_KEY: SecretStr = SecretStr("")

    # Intervals.icu OAuth. Empty `CLIENT_ID` disables the OAuth flow —
    # `POST /api/intervals/auth/init` returns 503.
    INTERVALS_OAUTH_CLIENT_ID: str = ""
    INTERVALS_OAUTH_CLIENT_SECRET: SecretStr = SecretStr("")
    INTERVALS_OAUTH_REDIRECT_URI: str = "https://bot.endurai.me/api/intervals/auth/callback"
    # Shared secret configured in Intervals.icu → Manage App → Webhook Secret.
    # Used (Phase 4) to verify push webhook signatures in `POST /api/intervals/webhook`.
    # Empty = no verification, accept all (Phase 1 debug mode).
    INTERVALS_WEBHOOK_SECRET: SecretStr = SecretStr("")
    # App
    API_BASE_URL: str = "https://bot.endurai.me"  # serves API + webapp + static from one container
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/triathlon"

    TIMEZONE: str = "Europe/Belgrade"

    # Free-form chat daily request cap. 0 = unlimited (disabled gate).
    # Counted via ``ApiUsageDaily.request_count`` which `bot/agent.py` already
    # increments on every Claude call. Applies to ALL roles including owner —
    # cap is global anti-abuse, not a permission tier. Workout/race conversation
    # handlers are NOT gated (bounded by their own state machines).
    CHAT_DAILY_LIMIT: int = Field(default=40, ge=0)
    # Higher cap for donors — recognised when ``User.last_donation_at`` falls
    # within ``CHAT_DONOR_WINDOW_DAYS``. 0 = unlimited for donors.
    # Stop-message for non-donors mentions the donor cap as a soft conversion
    # nudge (separate from the donate-nudge cadence in DONATE_SPEC §11).
    CHAT_DAILY_LIMIT_DONOR: int = Field(default=100, ge=0)
    # Days a donation grants the elevated cap. Mirrors
    # ``DONATE_NUDGE_SUPPRESS_DAYS`` so a single donation buys exactly one
    # week of both nudge silence and the higher cap — keeping the donor
    # contract simple to communicate ("donate → 7 days of perks").
    CHAT_DONOR_WINDOW_DAYS: int = Field(default=7, ge=1)

    # Donate nudge (see docs/DONATE_SPEC.md §11)
    DONATE_NUDGE_EVERY_N: int = Field(default=5, gt=0)  # show nudge on every N-th chat request (must be > 0)
    DONATE_NUDGE_SKIP_OWNER: bool = False  # True = suppress nudge for owner role
    DONATE_NUDGE_MAX_PER_DAY: int = Field(default=2, ge=0)  # cap nudges per day to avoid over-prompting
    DONATE_NUDGE_SUPPRESS_DAYS: int = Field(default=7, ge=0)  # suppress for N days after a recent donation

    # Web Auth (desktop login via one-time code)
    JWT_SECRET: SecretStr = SecretStr("")  # If empty, falls back to TELEGRAM_BOT_TOKEN
    JWT_EXPIRY_DAYS: int = 7  # JWT token lifetime

    # Demo mode: public passwordless read-only access to owner's data.
    # Default ON — deliberate (owner decision 2026-06-12): the public demo is
    # a product surface, not an internal tool; PR #447 review suggested
    # opt-in, overridden. False = mint endpoint 404s AND already-issued demo
    # tokens are rejected at verification (instant kill switch, see
    # api/deps.py:get_current_user).
    DEMO_ENABLED: bool = True

    # Public `GET /widget.json` for the iPhone widget: the owner's aggregates
    # (load and shares of time per intensity zone), no auth. False = the route answers 404.
    WIDGET_ENABLED: bool = True

    # Strava signature: auto-rename activities with AI-generated promo title/description.
    # Global kill-switch + per-user allowlist (CSV of user IDs). Both must pass for the
    # rename actor to dispatch. Allowlist exists because coaching-adjacent surfaces
    # (AI-generated descriptions) are in private beta — see docs/RACE_PLAN_SPEC.md §11.1.
    STRAVA_SIGNATURE_ENABLED: bool = False
    STRAVA_SIGNATURE_USER_IDS: set[int] = {1}

    @field_validator("STRAVA_SIGNATURE_USER_IDS", mode="before")
    @classmethod
    def _parse_user_id_set(cls, v):
        if isinstance(v, str):
            return {int(x) for x in v.split(",") if x.strip()}
        return v

    # Redis
    REDIS_URL: str = "redis://redis:6379/0"

    # MCP
    MCP_AUTH_TOKEN: SecretStr = SecretStr("")  # Bearer token for remote MCP access
    MCP_BASE_URL: str = "http://api:8000"  # Internal MCP URL for Docker; override in .env for local dev

    # GitHub
    GITHUB_TOKEN: SecretStr = SecretStr("")  # PAT for issue creation
    GITHUB_REPO: str = "radikkhaziev/triathlon-agent"

    # Weekly changelog publisher (see docs/WEEKLY_CHANGELOG_SPEC.md). Opt-in:
    # empty defaults so a fork with a GITHUB_TOKEN doesn't accidentally try
    # to publish into the upstream repo's Announcements category. Set both
    # in .env to enable. Resolve via:
    #   gh api graphql -f query='query { repository(owner:"X", name:"Y") {
    #     id discussionCategories(first:20) { nodes { id name } } } }'
    # Production values for radikkhaziev/triathlon-agent are in `.env.example`.
    CHANGELOG_REPO_ID: str = ""
    CHANGELOG_DISCUSSION_CATEGORY_ID: str = ""

    # Sentry
    SENTRY_DSN: str = ""  # empty = Sentry disabled
    SENTRY_ENVIRONMENT: str = "production"
    SENTRY_TRACES_SAMPLE_RATE: float = 0.1
    SENTRY_RELEASE: str = ""

    # Multi-tenant security
    FIELD_ENCRYPTION_KEY: SecretStr = SecretStr("")  # Fernet key for encrypting per-user secrets in DB


# Single Claude model for every API call site (chat, reports, signatures,
# race plans, changelog). Sonnet 5.6 can't turn thinking off (any such
# `thinking` value is a 400) and rejects forced `tool_choice` — keep call
# sites in line and control the depth with the effort constants below.
CLAUDE_MODEL = "claude-sonnet-5-6"
# Effort is set explicitly because the API default differs between models.
# Tool loops (chat, morning and weekly reports): raise to "high" if report quality drops.
CLAUDE_EFFORT_AGENT = "medium"
# Single-shot calls (signature, changelog, race plan). Thinking stays on and
# counts toward `max_tokens`, so leave room for it there.
CLAUDE_EFFORT_SINGLE_SHOT = "low"

settings = Settings()
