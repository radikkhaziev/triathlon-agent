"""Account commands: /start, /dashboard, /lang, /web, /silent, whoami, block and unblock."""

import html
import logging

from telegram import ChatMember, InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.ext import ContextTypes

from api.auth import generate_code
from bot.decorator import athlete_required, user_required
from bot.i18n import _
from bot.i18n import set_language as _set_lang
from config import settings
from data.db import User, get_session

logger = logging.getLogger(__name__)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /start command — welcome message + ensure user exists in DB."""
    tg_user = update.effective_user
    chat_id = str(tg_user.id)

    user = await User.get_or_create_from_telegram(
        chat_id=chat_id,
        username=tg_user.username,
        display_name=tg_user.full_name,
        # Telegram's client locale (BCP-47, e.g. "en", "ru-RU"). Honoured only
        # on first /start — existing users keep whatever they last picked via
        # /lang, so an English-speaker who once switched to ru stays ru.
        language_code=tg_user.language_code,
    )
    # Explicit reactivation: /start is an unambiguous re-engagement signal.
    # Webapp/Login Widget auth paths intentionally do NOT reactivate — see
    # `docs/MULTI_TENANT_SECURITY_SPEC.md` §T14.
    if not user.is_active:
        await User.set_active_by_chat_id(chat_id, True)
        user.is_active = True
    # /start proves the bot can ``sendMessage`` to this chat. Flip the flag so
    # the OAuth-init gate and TelegramTool stop suppressing notifications.
    # Issue #266 — without this, widget-only signups fall into a 400 loop.
    if not user.bot_chat_initialized:
        await User.set_bot_chat_initialized(chat_id, True)
        user.bot_chat_initialized = True
    # Empty after a data deletion. Filled here and not in
    # `get_or_create_from_telegram`: that one runs on every Mini App request and
    # would bring the name back before the athlete decides to return.
    if not user.display_name:
        await User.set_telegram_names(user.id, tg_user.username, tg_user.full_name)
    await User.touch_last_action(user.id)
    _set_lang(user.language or "ru")
    logger.info("User resolved via /start: id=%s chat_id=%s username=%s", user.id, chat_id, tg_user.username)

    # New users (no athlete_id) land in the onboarding flow — a button that
    # opens the Settings page inside Telegram Mini App, where the "Подключить
    # Intervals.icu" OAuth flow is one tap away. Existing athletes get the
    # regular welcome + dashboard entry.
    if not user.athlete_id:
        base_url = settings.API_BASE_URL.rstrip("/")
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        _("🔗 Подключить Intervals.icu"),
                        web_app=WebAppInfo(url=f"{base_url}/settings"),
                    )
                ],
                [InlineKeyboardButton(_("Политика конфиденциальности"), url=f"{base_url}/privacy")],
            ]
        )
        await update.message.reply_text(
            _(
                "Привет! Я AI-тренер для триатлетов.\n\n"
                "Чтобы начать, подключи свой аккаунт Intervals.icu — "
                "я буду синхронизировать wellness, активности и тренировки, "
                "и давать персональные рекомендации на основе твоих данных.\n\n"
                "Нажми кнопку ниже, откроется приложение с OAuth-подключением."
            ),
            reply_markup=keyboard,
        )
        return

    webapp_url = settings.API_BASE_URL
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(_("Открыть приложение"), web_app=WebAppInfo(url=webapp_url))],
        ]
    )
    await update.message.reply_text(
        _(
            "AI Coach — персональный тренер на основе данных.\n\n"
            "Что умеет бот:\n"
            "• Утренний анализ готовности (HRV, recovery, sleep)\n"
            "• AI-рекомендации по тренировкам\n"
            "• Адаптация плана под текущее состояние\n"
            "• Отслеживание прогресса к гонке\n\n"
        ),
        reply_markup=keyboard,
    )


@athlete_required
async def dashboard(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> None:
    """Handle /dashboard command — open the webapp with today's report."""
    webapp_url = settings.API_BASE_URL
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton(_("Открыть приложение"), web_app=WebAppInfo(url=webapp_url))]]
    )
    await update.message.reply_text(_("Web Dashboard"), reply_markup=keyboard)


@user_required
async def set_lang(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> None:
    """Handle /lang command — show language picker inline buttons."""
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🇷🇺 Русский", callback_data="lang:ru"),
                InlineKeyboardButton("🇬🇧 English", callback_data="lang:en"),
            ]
        ]
    )
    await update.message.reply_text("🌐 Choose language:", reply_markup=keyboard)


@user_required
async def handle_lang_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> None:
    """Handle language selection callback."""
    query = update.callback_query
    await query.answer()

    lang = query.data.split(":")[1]
    if lang not in ("ru", "en"):
        return

    async with get_session() as session:
        db_user = await session.get(User, user.id)
        db_user.language = lang
        await session.commit()

    _set_lang(lang)
    label = "🇷🇺 Русский" if lang == "ru" else "🇬🇧 English"
    await query.edit_message_text(f"✅ {label}")


@athlete_required
async def web_login(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> None:
    """Handle /web command — generate one-time login code for desktop browser."""
    code = generate_code(str(user.chat_id))
    login_url = f"{settings.API_BASE_URL}/login"
    await update.message.reply_text(
        f"🔑 Код: <code>{code}</code>\n\nДействует 5 минут. Введите на странице:\n{login_url}",
        parse_mode="HTML",
    )


@user_required
async def silent(update: Update, context: ContextTypes.DEFAULT_TYPE, user: User) -> None:
    """Handle /silent command — toggle silent mode."""
    async with get_session() as session:
        db_user = await session.get(User, user.id)
        db_user.is_silent = not db_user.is_silent
        await session.commit()
        status = _("включён") if db_user.is_silent else _("выключен")

    await update.message.reply_text(f"🔇 {_('Тихий режим')} {status}")


async def whoami(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    lines = [
        "<b>Who Am I</b>",
        f"ID: <code>{user.id}</code>",
        f"First name: {html.escape(user.first_name or '—')}",
        f"Last name: {html.escape(user.last_name or '—')}",
        f"Username: @{html.escape(user.username)}" if user.username else "Username: —",
        f"Language: {html.escape(user.language_code or '—')}",
        f"Is bot: {user.is_bot}",
    ]
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def handle_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Track user block/unblock of the bot via `my_chat_member` updates.

    `kicked` = blocked the bot, `member` = (re)started it. Flips `users.is_active`
    so scheduled broadcasts (which go through `User.get_active_athletes`) skip
    blocked users without hitting the Telegram API. Reactivation paths:
    this handler on `MEMBER` transitions, `start` above when the user
    sends `/start`, and `bot/decorator.py:_wake_user` on any other bot
    interaction (the dormant-user case from the stale-deactivation cron).
    Webapp/Login Widget auth paths deliberately do NOT reactivate — a webapp
    request doesn't prove the user can receive Telegram messages (they may
    have blocked the bot but kept a tab open). See
    `docs/MULTI_TENANT_SECURITY_SPEC.md` §T14.
    """
    cmu = update.my_chat_member
    if cmu is None or cmu.chat.type != "private":
        return
    new_status = cmu.new_chat_member.status
    if new_status not in (ChatMember.BANNED, ChatMember.MEMBER):
        return
    active = new_status == ChatMember.MEMBER
    await User.set_active_by_chat_id(cmu.chat.id, active)
    # MEMBER transition (user tapped Start in the client without sending /start
    # as a typed command) is an equivalent proof that the bot chat exists, so
    # the OAuth-init gate + TelegramTool suppress can stop blocking. Mirrors
    # the flip in /start above. Issue #266.
    if active:
        await User.set_bot_chat_initialized(cmu.chat.id, True)
    logger.info("User %s is_active=%s (my_chat_member=%s)", cmu.chat.id, active, new_status)
