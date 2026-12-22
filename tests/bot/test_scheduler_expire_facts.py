"""Daily job that marks lapsed user facts as expired."""

from datetime import datetime, timedelta, timezone

from bot.scheduler import create_scheduler, scheduler_expire_user_facts_job
from data.db import UserFact, get_session


async def test_job_marks_a_lapsed_fact():
    expires_at = datetime.now(timezone.utc) - timedelta(hours=1)
    async with get_session() as session:
        fact = UserFact(
            user_id=1,
            topic="travel",
            fact="x",
            source="tool",
            created_at=expires_at - timedelta(days=7),
            expires_at=expires_at,
        )
        session.add(fact)
        await session.commit()

    await scheduler_expire_user_facts_job()

    async with get_session() as session:
        row = await session.get(UserFact, fact.id)
    assert row.deactivated_reason == "expired"
    assert row.deactivated_at == expires_at


async def test_the_job_is_registered_daily_at_0415():
    scheduler = await create_scheduler()
    job = scheduler.get_job("scheduler_expire_user_facts_job")
    assert job is not None
    fields = {f.name: str(f) for f in job.trigger.fields}
    assert (fields["hour"], fields["minute"], fields["day_of_week"]) == ("4", "15", "*")
    assert job.misfire_grace_time == 7200
    assert job.coalesce is True
