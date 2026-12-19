"""Account-level actions of the athlete."""

import logging

from fastapi import APIRouter, Depends, HTTPException

from api.deps import is_demo, require_viewer
from api.routers.intervals.oauth import disconnect_intervals
from data.db import User, UserDTO
from tasks.actors import actor_delete_user_data
from tasks.actors.account import ERASE_DELAY_MS

logger = logging.getLogger(__name__)
router = APIRouter()


@router.post("/api/account/delete-data", status_code=202)
async def delete_account_data(user: User = Depends(require_viewer)) -> dict:
    """Erase the athlete's data: personal fields now, rows and files in an actor."""
    if is_demo(user):
        raise HTTPException(status_code=403, detail="Read-only demo mode")

    snapshot = UserDTO.model_validate(user)
    disconnected = await disconnect_intervals(user)
    await User.erase_personal_data(user.id)
    actor_delete_user_data.send_with_options(kwargs={"user": snapshot}, delay=ERASE_DELAY_MS)
    logger.info("User %d requested data deletion", user.id)
    return {"status": "scheduled", "intervals_disconnected": disconnected}
