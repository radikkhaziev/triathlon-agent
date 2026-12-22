import pytest

from api.routers.activities import activity_details
from data.db import Activity, ActivityDetail, ActivityHrv, AthleteSettings, User, get_session
from data.utils import serialize_activity_details


def test_serialize_activity_details_includes_zone_times() -> None:
    row = ActivityDetail(
        activity_id="i123",
        hr_zones=[145, 153, 162, 171, 176],
        power_zones=[100, 140, 170, 210, 260],
        pace_zones=[420, 390, 360, 330, 300],
        hr_zone_times=[1200, 300, 0, 0, 0],
        power_zone_times=[600, 900, 300, 0, 0],
        pace_zone_times=[0, 1200, 600, 0, 0],
    )

    payload = serialize_activity_details(row)

    assert payload["hr_zone_times"] == [1200, 300, 0, 0, 0]
    assert payload["power_zone_times"] == [600, 900, 300, 0, 0]
    assert payload["pace_zone_times"] == [0, 1200, 600, 0, 0]


async def test_activity_response_has_source_and_device() -> None:
    async with get_session() as session:
        session.add(
            Activity(
                id="i5",
                user_id=1,
                start_date_local="2026-12-19",
                type="Run",
                source="GARMIN_CONNECT",
                device_name="Garmin Forerunner 965",
            )
        )
        await session.commit()

    payload = await activity_details("i5", user=await User.get_by_id(1))

    assert (payload["source"], payload["device_name"]) == ("GARMIN_CONNECT", "Garmin Forerunner 965")


async def test_activity_response_names_missing_hrv_reason() -> None:
    async with get_session() as session:
        for aid in ("i6", "i7"):
            session.add(Activity(id=aid, user_id=1, start_date_local="2026-12-19", type="Run", moving_time=3600))
        await session.flush()
        session.add(ActivityHrv(activity_id="i6", activity_type="Run", processing_status="no_rr_data"))
        await session.commit()

    user = await User.get_by_id(1)
    with_row = await activity_details("i6", user=user)
    without_row = await activity_details("i7", user=user)

    assert (with_row["hrv_status"], with_row["hrv"]) == ("no_rr_data", None)
    assert (without_row["hrv_status"], without_row["hrv"]) == ("not_processed", None)


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"icu_training_load": 41.0, "power_load": 41, "hr_load": 41}, "hr"),  # equal: the synced order decides
        ({"icu_training_load": 41.0}, "unknown"),
        ({}, None),
    ],
)
async def test_activity_response_names_the_tss_source(fields, expected) -> None:
    async with get_session() as session:
        session.add(Activity(id="i8", user_id=1, start_date_local="2026-12-19", type="Ride", **fields))
        await session.commit()
    await AthleteSettings.upsert(user_id=1, sport="Ride", load_order="HR_POWER_PACE")

    payload = await activity_details("i8", user=await User.get_by_id(1))

    assert payload["training_load_source"] == expected
    assert payload["training_loads"] == {"power": fields.get("power_load"), "hr": fields.get("hr_load"), "pace": None}
