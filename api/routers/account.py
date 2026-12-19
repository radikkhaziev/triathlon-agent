"""Account-level actions of the athlete."""

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException

from api.deps import is_demo, require_viewer
from data.db import User, UserDTO
from data.intervals.client import IntervalsAsyncClient
from tasks.actors import actor_delete_user_data
from tasks.actors.account import ERASE_DELAY_MS

logger = logging.getLogger(__name__)
router = APIRouter()

# The client sleeps up to minutes between retries; the athlete must not wait for that.
_DISCONNECT_TIMEOUT_SEC = 10


async def _disconnect_intervals(user: User) -> bool:
    """Revoke our access on the Intervals.icu side. False if the athlete must do it there."""
    if not user.intervals_access_token_encrypted:
        # "Disconnect" in Settings drops the token but leaves our app connected in Intervals.icu.
        return user.athlete_id is None
    try:
        async with asyncio.timeout(_DISCONNECT_TIMEOUT_SEC):
            async with IntervalsAsyncClient.for_user(user) as client:
                await client.disconnect_app()
    except Exception as e:
        logger.warning("Intervals.icu disconnect-app failed for user %d: %r", user.id, e)
        return False
    return True


@router.post("/api/account/delete-data", status_code=202)
async def delete_account_data(user: User = Depends(require_viewer)) -> dict:
    """Erase the athlete's data: personal fields now, rows and files in an actor."""
    if is_demo(user):
        raise HTTPException(status_code=403, detail="Read-only demo mode")

    snapshot = UserDTO.model_validate(user)
    disconnected = await _disconnect_intervals(user)
    await User.erase_personal_data(user.id)
    actor_delete_user_data.send_with_options(kwargs={"user": snapshot}, delay=ERASE_DELAY_MS)
    logger.info("User %d requested data deletion", user.id)
    return {"status": "scheduled", "intervals_disconnected": disconnected}
