"""Dramatiq actor — erase an athlete's data on request."""

import logging

import dramatiq
from pydantic import validate_call

from bot.i18n import _, set_language
from data.account_deletion import erase_user_data
from data.db import UserDTO
from tasks.tools import TelegramTool

logger = logging.getLogger(__name__)

# Lets the actors that were already running for this user finish first.
ERASE_DELAY_MS = 60 * 1000


@dramatiq.actor(queue_name="default")
@validate_call
def actor_delete_user_data(user: UserDTO) -> None:
    """Erase the user's rows and files, then confirm in Telegram.

    ``user`` is the snapshot taken before ``User.erase_personal_data``, so the
    confirmation respects the original ``is_silent`` / ``bot_chat_initialized``.
    """
    if not erase_user_data(user.id):
        return
    set_language(user.language or "ru")
    TelegramTool(user=user).send_message(
        _("Твои данные в Endurai удалены. Чтобы начать заново, отправь /start."),
    )
