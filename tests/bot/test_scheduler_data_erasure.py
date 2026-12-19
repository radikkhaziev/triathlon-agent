"""Safety net for data deletions whose Dramatiq message was lost."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from bot.scheduler import create_scheduler, scheduler_resend_data_erasures
from data.db import User, get_session


async def test_overdue_deletion_is_sent_again():
    requested_at = datetime.now(timezone.utc) - timedelta(minutes=11)
    async with get_session() as session:
        session.add(User(id=2, chat_id="222", role="athlete", data_erasure_requested_at=requested_at))
        await session.commit()

    with patch("bot.scheduler.actor_delete_user_data") as actor:
        await scheduler_resend_data_erasures()

    actor.send.assert_called_once()
    assert actor.send.call_args.kwargs["user"].id == 2


async def test_the_job_is_registered():
    scheduler = await create_scheduler()
    assert scheduler.get_job("scheduler_resend_data_erasures") is not None
