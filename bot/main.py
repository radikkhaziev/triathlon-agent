import logging

from telegram import Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ConversationHandler,
    MessageHandler,
    PreCheckoutQueryHandler,
    filters,
)

from bot.handlers.account import (
    dashboard,
    handle_lang_callback,
    handle_my_chat_member,
    set_lang,
    silent,
    start,
    web_login,
    whoami,
)
from bot.handlers.activity import handle_rpe_callback
from bot.handlers.admin import health, stick
from bot.handlers.chat import handle_chat_message, handle_photo_message
from bot.handlers.donate import donate, donate_callback, precheckout_callback, successful_payment_callback
from bot.handlers.facts import fact_undo
from bot.handlers.race import race_cancel, race_command, race_push
from bot.handlers.workout import (
    WORKOUT_CHOOSE_SPORT,
    WORKOUT_DIALOG,
    handle_adapt_callback,
    handle_ramp_callback,
    handle_update_zones_callback,
    workout_cancel,
    workout_cancel_command,
    workout_dialog_text,
    workout_push,
    workout_sport_chosen,
    workout_start,
)
from bot.scheduler import create_scheduler
from config import settings
from data.redis_client import close_redis, init_redis
from sentry_config import init_sentry

logger = logging.getLogger(__name__)

init_sentry()


# ---------------------------------------------------------------------------
# App builder (shared between polling and webhook modes)
# ---------------------------------------------------------------------------


async def _post_init(application: Application) -> None:
    await init_redis()
    # See docs/MULTI_TENANT_SECURITY_SPEC.md §5.1: per-tenant credentials in multi-tenant

    scheduler = await create_scheduler()
    scheduler.start()
    application.bot_data["scheduler"] = scheduler
    logger.info("Scheduler started")


async def _post_shutdown(application: Application) -> None:
    scheduler = application.bot_data.get("scheduler")
    if scheduler and scheduler.running:
        scheduler.shutdown()
        logger.info("Scheduler stopped")

    await close_redis()


def build_application() -> Application:
    """Build the Telegram Application with all handlers.

    Used by both polling mode (start_bot) and webhook mode (api/server.py).
    """
    token = settings.TELEGRAM_BOT_TOKEN.get_secret_value()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")

    builder = ApplicationBuilder().token(token).post_init(_post_init).post_shutdown(_post_shutdown)
    # In webhook mode, we handle updates manually — no need for built-in Updater
    if settings.TELEGRAM_WEBHOOK_URL:
        builder = builder.updater(None)
    app = builder.build()
    app.add_handler(ChatMemberHandler(handle_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(PreCheckoutQueryHandler(precheckout_callback))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment_callback))
    app.add_handler(CommandHandler("donate", donate))
    app.add_handler(CallbackQueryHandler(donate_callback, pattern=r"^donate:\d+$"))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("dashboard", dashboard))
    app.add_handler(CommandHandler("web", web_login))
    app.add_handler(CommandHandler("stick", stick))
    app.add_handler(CommandHandler("health", health))
    app.add_handler(CommandHandler("race", race_command))
    app.add_handler(CommandHandler("lang", set_lang))
    app.add_handler(CommandHandler("silent", silent))
    workout_conv = ConversationHandler(
        entry_points=[CommandHandler("workout", workout_start)],
        states={
            WORKOUT_CHOOSE_SPORT: [
                CallbackQueryHandler(workout_sport_chosen, pattern=r"^workout:"),
            ],
            WORKOUT_DIALOG: [
                CallbackQueryHandler(workout_push, pattern=r"^workout_push$"),
                CallbackQueryHandler(workout_cancel, pattern=r"^workout_cancel$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, workout_dialog_text),
            ],
        },
        fallbacks=[CommandHandler("cancel", workout_cancel_command)],
    )
    app.add_handler(workout_conv)
    app.add_handler(CallbackQueryHandler(handle_adapt_callback, pattern=r"^adapt:"))
    app.add_handler(CallbackQueryHandler(handle_ramp_callback, pattern=r"^ramp_test:"))
    app.add_handler(CallbackQueryHandler(handle_update_zones_callback, pattern=r"^update_zones$"))
    app.add_handler(CallbackQueryHandler(handle_lang_callback, pattern=r"^lang:"))
    app.add_handler(CallbackQueryHandler(handle_rpe_callback, pattern=r"^rpe:"))
    # Race creation confirm/cancel — standalone, not inside ConversationHandler.
    # Race is requested via free-form chat (Claude emits suggest_race(dry_run=True)),
    # not through a multi-state /race wizard, so these handlers live outside the
    # workout ConversationHandler.
    app.add_handler(CallbackQueryHandler(race_push, pattern=r"^race_push$"))
    app.add_handler(CallbackQueryHandler(race_cancel, pattern=r"^race_cancel$"))
    app.add_handler(CallbackQueryHandler(fact_undo, pattern=r"^fact_undo$"))
    app.add_handler(MessageHandler(filters.TEXT & filters.Regex(r"(?i)^whoami$"), whoami))
    # Photo handler — download, save, pass to AI chat with vision
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo_message))
    # Phase 3: free-form chat — last handler, catches all remaining text
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_chat_message))
    return app


# ---------------------------------------------------------------------------
# Polling mode (local development)
# ---------------------------------------------------------------------------


def start_bot() -> None:
    """Start the Telegram bot with polling (for local development)."""
    if settings.TELEGRAM_WEBHOOK_URL:
        raise RuntimeError("TELEGRAM_WEBHOOK_URL is set — bot runs via webhook in api service, not polling")
    app = build_application()
    logger.info("Bot started (polling mode)")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    start_bot()
