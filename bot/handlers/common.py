"""Shared by the chat handlers: the Claude agent and the «typing…» keepalive."""

import asyncio
import logging
from contextlib import asynccontextmanager

from telegram import Chat
from telegram.constants import ChatAction

from bot.agent import ClaudeAgent

logger = logging.getLogger(__name__)

agent = ClaudeAgent()


# Telegram's chat-action expires after a few seconds server-side, so a single
# ``send_action`` stops showing «typing…» mid-think on Claude tool-use loops
# that routinely run 20-60 s. Re-send periodically until the long block exits.
# Shorter interval → snappier UX but more requests against the bot's shared
# Telegram API rate-limit bucket; raise it if 429s appear in worker logs.
_TYPING_REFRESH_SECONDS = 4.0

# Bounded shutdown — if the in-flight ``send_action`` happens to be stuck on
# the network when the wrapped block exits, we'd otherwise hold up the handler
# waiting for it. Wait this long for graceful exit, then cancel.
_TYPING_SHUTDOWN_TIMEOUT_SECONDS = 1.0


@asynccontextmanager
async def keep_typing(chat: Chat):
    """Hold Telegram's «typing…» indicator alive for the duration of the block.

    Spawns a background task that re-sends ``ChatAction.TYPING`` every
    ``_TYPING_REFRESH_SECONDS``. Errors inside the keepalive loop are
    swallowed at ``debug`` — failing to refresh the indicator must never
    surface as a user-facing error or abort the wrapped operation.
    """
    stop = asyncio.Event()

    async def _loop():
        while not stop.is_set():
            try:
                await chat.send_action(ChatAction.TYPING)
            except Exception:
                logger.debug("typing keepalive send failed", exc_info=True)
            try:
                await asyncio.wait_for(stop.wait(), timeout=_TYPING_REFRESH_SECONDS)
            except asyncio.TimeoutError:
                pass

    task = asyncio.create_task(_loop())
    try:
        yield
    finally:
        # Bounded shutdown: try for graceful exit first (in-flight send_action
        # finishes naturally so we don't race the next handler's action), but
        # cap the wait so a hung Telegram request doesn't block reply_text.
        stop.set()
        try:
            await asyncio.wait_for(task, timeout=_TYPING_SHUTDOWN_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                logger.debug("typing keepalive task cancelled after shutdown timeout", exc_info=True)
        except Exception:
            logger.debug("typing keepalive task ended with exception", exc_info=True)
