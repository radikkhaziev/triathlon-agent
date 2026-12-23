"""Unit tests for the chunk-recursive OAuth bootstrap actor.

The actor depends on:
- ``UserBackfillState`` (ORM helpers — first-call init, status guard, cursor advance, finalize).
- ``User.intervals_access_token_encrypted`` (deauth guard — None ⇒ revoked).
- ``IntervalsSyncClient`` (range fetches).
- ``Activity.save_bulk`` / ``Wellness`` / downstream ``.send`` dispatches.

We mock the external surface and assert behaviour: what .send was called with,
whether the cursor advanced, whether the recursion fires on a non-final chunk,
whether finalize fires on the last chunk, and the EMPTY_INTERVALS path.
"""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from data.db.user import UserDTO

# All tests in this module mock every DB collaborator — they never touch the
# test database. The marker just opts out of ``tests/conftest.py``'s per-test
# engine-patching so we don't pay the DB-truncate round-trip for nothing.
pytestmark = pytest.mark.real_db


def _user() -> UserDTO:
    return UserDTO(id=1, chat_id="111", username="tester", athlete_id="i001")


def _state(
    *,
    status: str = "running",
    cursor_dt: date | None = None,
    oldest_dt: date | None = None,
    newest_dt: date | None = None,
    period_days: int = 365,
    chunks_done: int = 0,
    last_error: str | None = None,
) -> SimpleNamespace:
    today = date.today()
    return SimpleNamespace(
        status=status,
        cursor_dt=cursor_dt or (today - timedelta(days=365)),
        oldest_dt=oldest_dt or (today - timedelta(days=365)),
        newest_dt=newest_dt or (today - timedelta(days=1)),
        period_days=period_days,
        chunks_done=chunks_done,
        last_error=last_error,
    )


def _healthy_quota():
    from data.intervals.client import QuotaSnapshot

    return QuotaSnapshot(remaining_15m=2400, remaining_day=7000, limit_15m=2500, limit_day=8000)


def _mock_client_ctx(wellness: list | None = None, activities: list | None = None) -> MagicMock:
    """Context-manager-shaped mock for ``IntervalsSyncClient.for_user(user)``.

    ``quota`` defaults to a healthy snapshot so the suite exercises the live
    reserve branch; tests that need the «no headers» passthrough set
    ``mock.quota = None`` explicitly.
    """
    mock = MagicMock()
    mock.__enter__ = MagicMock(return_value=mock)
    mock.__exit__ = MagicMock(return_value=False)
    mock.get_wellness_range.return_value = wellness or []
    mock.get_activities.return_value = activities or []
    mock.quota = _healthy_quota()
    return mock


def _mock_db_user(connected: bool = True):
    """SQLAlchemy-like User row with just the attribute we guard on.

    ``connected=True`` ⇒ access_token present (live OAuth user);
    ``connected=False`` ⇒ token cleared (revoked / never connected).
    """
    return SimpleNamespace(
        id=1,
        intervals_access_token_encrypted="encrypted-blob" if connected else None,
    )


@pytest.fixture
def bootstrap_mocks():
    """Patch all external collaborators in ``tasks.actors.bootstrap`` at once.

    Returns a SimpleNamespace exposing the individual mocks so tests can assert
    on specific call arguments without re-opening the ``with`` stack each time.
    """
    # NOTE: we patch ``Activity.save_bulk`` (the method) but NOT the ``Activity`` /
    # ``Wellness`` classes themselves — the finalize step builds SQLAlchemy column
    # comparisons (``Wellness.date >= ...``) and those need the real column
    # descriptors. ``session.execute`` is mocked, so no real query runs.
    #
    # Self-recursion and downstream Dramatiq dispatches go through ``.send`` /
    # ``.send_with_options`` — patch only those attributes, NOT the actor object
    # itself, otherwise the test would invoke the mock instead of the real actor.
    with (
        patch("tasks.actors.bootstrap.get_sync_session") as mock_session_cm,
        patch("tasks.actors.bootstrap.UserBackfillState") as mock_state_cls,
        patch("tasks.actors.bootstrap.IntervalsSyncClient") as mock_client_cls,
        patch("tasks.actors.bootstrap.Activity.save_bulk") as mock_save_bulk,
        patch("tasks.actors.bootstrap.process_wellness_analysis_sync") as mock_actor_wellness,
        patch("tasks.actors.bootstrap.actor_update_activity_details.send") as mock_actor_details_send,
        patch("tasks.actors.bootstrap.actor_bootstrap_step.send") as mock_self_send,
        patch("tasks.actors.bootstrap.actor_bootstrap_step.send_with_options") as mock_self_send_delayed,
        patch(
            "tasks.actors.bootstrap._actor_send_bootstrap_completion_notification.send_with_options"
        ) as mock_notify_send,
        patch("tasks.actors.bootstrap.actor_recalc_sport_load.send") as mock_recalc_send,
    ):
        session = MagicMock()
        mock_session_cm.return_value.__enter__.return_value = session
        mock_session_cm.return_value.__exit__.return_value = False

        # Default: running state, no row at first call (test overrides as needed)
        mock_state_cls.get.return_value = None
        mock_state_cls.start.return_value = None
        mock_state_cls.advance_cursor.return_value = True  # CAS won
        mock_state_cls.mark_finished.return_value = None
        mock_state_cls.mark_failed.return_value = None

        # session.get(User, ...) → oauth user by default
        session.get.return_value = _mock_db_user("oauth")

        # Default: no rows returned from Intervals
        client = _mock_client_ctx()
        mock_client_cls.for_user.return_value = client

        # Default: no new activities
        mock_save_bulk.return_value = []

        # Count queries for finalize
        session.execute.return_value.scalar_one.return_value = 0

        # Wrap each .send / .send_with_options mock in a SimpleNamespace so
        # tests can keep their original ``actor_self.send.X`` / ``actor_notify.
        # send_with_options.X`` shape — even though we now patch the dispatch
        # method, not the actor object.
        yield SimpleNamespace(
            session=session,
            state_cls=mock_state_cls,
            client_cls=mock_client_cls,
            client=client,
            save_bulk=mock_save_bulk,
            actor_wellness=mock_actor_wellness,
            actor_details=SimpleNamespace(send=mock_actor_details_send),
            actor_self=SimpleNamespace(send=mock_self_send, send_with_options=mock_self_send_delayed),
            actor_notify=SimpleNamespace(send_with_options=mock_notify_send),
            actor_recalc=SimpleNamespace(send=mock_recalc_send),
        )


# ---------------------------------------------------------------------------
# First-call initialization
# ---------------------------------------------------------------------------


class TestFirstCallInit:
    def test_creates_state_on_first_call(self, bootstrap_mocks):
        """No existing state → UserBackfillState.start is called and state is used for newest_dt."""
        from tasks.actors.bootstrap import actor_bootstrap_step

        user = _user()
        today = date.today()
        oldest = today - timedelta(days=365)

        # First call: no row, start creates one with newest=today-1
        bootstrap_mocks.state_cls.get.return_value = None
        created = _state(oldest_dt=oldest, newest_dt=today - timedelta(days=1), cursor_dt=oldest)
        bootstrap_mocks.state_cls.start.return_value = created

        actor_bootstrap_step(user.model_dump(), cursor_dt=oldest.isoformat(), period_days=365)

        bootstrap_mocks.state_cls.start.assert_called_once()
        kwargs = bootstrap_mocks.state_cls.start.call_args.kwargs
        assert kwargs["user_id"] == 1
        assert kwargs["period_days"] == 365
        assert kwargs["oldest_dt"] == oldest
        # newest is today-1, set by the actor (not by the caller)
        assert kwargs["newest_dt"] == today - timedelta(days=1)


# ---------------------------------------------------------------------------
# Idempotency — status guard
# ---------------------------------------------------------------------------


class TestIdempotency:
    def test_completed_state_early_returns(self, bootstrap_mocks):
        """Calling the actor when state is already completed → no fetch, no advance."""
        from tasks.actors.bootstrap import actor_bootstrap_step

        user = _user()
        oldest = date.today() - timedelta(days=365)
        bootstrap_mocks.state_cls.get.return_value = _state(status="completed", oldest_dt=oldest)

        actor_bootstrap_step(user.model_dump(), cursor_dt=oldest.isoformat())

        bootstrap_mocks.client_cls.for_user.assert_not_called()
        bootstrap_mocks.state_cls.advance_cursor.assert_not_called()
        bootstrap_mocks.actor_self.send.assert_not_called()

    def test_failed_state_early_returns(self, bootstrap_mocks):
        """Failed state — same guard."""
        from tasks.actors.bootstrap import actor_bootstrap_step

        user = _user()
        oldest = date.today() - timedelta(days=365)
        bootstrap_mocks.state_cls.get.return_value = _state(status="failed", oldest_dt=oldest)

        actor_bootstrap_step(user.model_dump(), cursor_dt=oldest.isoformat())

        bootstrap_mocks.client_cls.for_user.assert_not_called()
        bootstrap_mocks.actor_self.send.assert_not_called()


# ---------------------------------------------------------------------------
# Deauth guard
# ---------------------------------------------------------------------------


class TestDeauthGuard:
    def test_revoked_oauth_marks_failed_without_fetch(self, bootstrap_mocks):
        """access_token cleared → mark_failed, no HTTP call, no recursion."""
        from tasks.actors.bootstrap import actor_bootstrap_step

        user = _user()
        oldest = date.today() - timedelta(days=365)
        bootstrap_mocks.state_cls.get.return_value = _state(oldest_dt=oldest, cursor_dt=oldest)
        bootstrap_mocks.session.get.return_value = _mock_db_user(connected=False)

        actor_bootstrap_step(user.model_dump(), cursor_dt=oldest.isoformat())

        bootstrap_mocks.state_cls.mark_failed.assert_called_once()
        fail_kwargs = bootstrap_mocks.state_cls.mark_failed.call_args.kwargs
        assert fail_kwargs.get("error") or bootstrap_mocks.state_cls.mark_failed.call_args.args
        bootstrap_mocks.client_cls.for_user.assert_not_called()
        bootstrap_mocks.actor_self.send.assert_not_called()

    def test_message_that_outlived_a_data_deletion_creates_no_state(self, bootstrap_mocks):
        from tasks.actors.bootstrap import actor_bootstrap_step

        bootstrap_mocks.state_cls.get.return_value = None
        bootstrap_mocks.session.get.return_value = _mock_db_user(connected=False)

        actor_bootstrap_step(_user().model_dump(), cursor_dt="2026-01-01")

        bootstrap_mocks.state_cls.start.assert_not_called()
        bootstrap_mocks.state_cls.mark_failed.assert_not_called()
        bootstrap_mocks.client_cls.for_user.assert_not_called()

    def test_access_error_at_for_user_entry_marks_failed_with_class_name(self, bootstrap_mocks):
        """Pre-check sees a connected user so it doesn't short-circuit, but
        `for_user(...)` itself raises (broken OAuth state — token decrypts to
        None / DB credential inconsistency). The `for_user` factory IS a
        ``@contextmanager`` whose body runs at ``__enter__`` time, so the raise
        bubbles before any HTTP call. Actor must mark_failed with the exception
        CLASS NAME, not ``str(e)`` (leak protection — see backfill.py:181-187).
        """
        from data.intervals.client import IntervalsCredsMissingError
        from tasks.actors.bootstrap import actor_bootstrap_step

        user = _user()
        oldest = date.today() - timedelta(days=365)
        bootstrap_mocks.state_cls.get.return_value = _state(oldest_dt=oldest, cursor_dt=oldest)
        bootstrap_mocks.session.get.return_value = _mock_db_user(connected=True)
        # `for_user(...)` raises at the factory itself.
        bootstrap_mocks.client_cls.for_user.side_effect = IntervalsCredsMissingError(
            user.id, "oauth token decrypted to None"
        )

        actor_bootstrap_step(user.model_dump(), cursor_dt=oldest.isoformat())

        bootstrap_mocks.state_cls.mark_failed.assert_called_once()
        fail_kwargs = bootstrap_mocks.state_cls.mark_failed.call_args.kwargs
        assert fail_kwargs["error"] == "IntervalsCredsMissingError"
        bootstrap_mocks.actor_self.send.assert_not_called()

    def test_access_error_mid_fetch_marks_failed_with_class_name(self, bootstrap_mocks):
        """True mid-fetch case: pre-check passes, ``for_user`` returns a working
        context manager, and the actual API call (``get_wellness_range`` or
        ``get_activities``) raises ``IntervalsScopeError`` — server-side scope
        revoke happened between pre-check and the HTTP request. Actor must
        still mark_failed with the class name.
        """
        from unittest.mock import MagicMock

        from data.intervals.client import IntervalsScopeError
        from tasks.actors.bootstrap import actor_bootstrap_step

        user = _user()
        oldest = date.today() - timedelta(days=365)
        bootstrap_mocks.state_cls.get.return_value = _state(oldest_dt=oldest, cursor_dt=oldest)
        bootstrap_mocks.session.get.return_value = _mock_db_user(connected=True)

        # Mock client whose data methods raise — exercises the real "mid-fetch"
        # path (CM body enters successfully, raise comes from method call).
        mock_client = MagicMock()
        mock_client.get_wellness_range.side_effect = IntervalsScopeError(
            user.id, "GET", "/api/v1/athlete/i123/wellness"
        )
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_client
        mock_cm.__exit__.return_value = False
        bootstrap_mocks.client_cls.for_user.return_value = mock_cm

        actor_bootstrap_step(user.model_dump(), cursor_dt=oldest.isoformat())

        bootstrap_mocks.state_cls.mark_failed.assert_called_once()
        fail_kwargs = bootstrap_mocks.state_cls.mark_failed.call_args.kwargs
        assert fail_kwargs["error"] == "IntervalsScopeError"
        bootstrap_mocks.actor_self.send.assert_not_called()
        # Sanity: verify the mock was actually invoked — proves we exercised
        # the mid-fetch path, not the entry-time path.
        mock_client.get_wellness_range.assert_called_once()

    def test_rate_limit_mid_fetch_propagates_without_mark_failed(self, bootstrap_mocks):
        """Quota exhaustion is a deferral, not an abort: the error must reach
        QuotaAwareRetries untouched — no ``mark_failed``, no self-reschedule,
        cursor untouched — so the same chunk re-runs after ``Retry-After``."""
        from unittest.mock import MagicMock

        from data.intervals.client import IntervalsRateLimitError
        from tasks.actors.bootstrap import actor_bootstrap_step

        user = _user()
        oldest = date.today() - timedelta(days=365)
        bootstrap_mocks.state_cls.get.return_value = _state(oldest_dt=oldest, cursor_dt=oldest)
        bootstrap_mocks.session.get.return_value = _mock_db_user(connected=True)

        mock_client = MagicMock()
        mock_client.get_wellness_range.side_effect = IntervalsRateLimitError(
            24173, method="GET", path="/athlete/i123/wellness"
        )
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_client
        mock_cm.__exit__.return_value = False
        bootstrap_mocks.client_cls.for_user.return_value = mock_cm

        with pytest.raises(IntervalsRateLimitError):
            actor_bootstrap_step(user.model_dump(), cursor_dt=oldest.isoformat())

        bootstrap_mocks.state_cls.mark_failed.assert_not_called()
        bootstrap_mocks.state_cls.advance_cursor.assert_not_called()
        bootstrap_mocks.actor_self.send.assert_not_called()
        # Pause stamped so the watchdog doesn't mark_failed during the deferral.
        bootstrap_mocks.state_cls.mark_quota_paused.assert_called_once()
        resume_at = bootstrap_mocks.state_cls.mark_quota_paused.call_args.kwargs["resume_at"]
        assert resume_at - datetime.now(timezone.utc) >= timedelta(seconds=24173)


# ---------------------------------------------------------------------------
# Daily-quota reserve — pause the chunk instead of draining the app-wide budget
# ---------------------------------------------------------------------------


class TestQuotaReserve:
    def _run_with_quota(
        self,
        bootstrap_mocks,
        *,
        remaining_day: int | None,
        n_activities: int = 10,
        limit_day: int | None = 8000,
    ):
        from data.intervals.client import QuotaSnapshot
        from tasks.actors.bootstrap import actor_bootstrap_step

        user = _user()
        oldest = date.today() - timedelta(days=365)
        bootstrap_mocks.state_cls.get.return_value = _state(oldest_dt=oldest, cursor_dt=oldest)
        activity_rows = [SimpleNamespace(id=f"a{i}", source="GARMIN_CONNECT") for i in range(n_activities)]
        client = _mock_client_ctx(activities=activity_rows)
        client.quota = (
            None
            if remaining_day is None
            else QuotaSnapshot(remaining_15m=2000, remaining_day=remaining_day, limit_15m=2500, limit_day=limit_day)
        )
        bootstrap_mocks.client_cls.for_user.return_value = client
        bootstrap_mocks.save_bulk.return_value = [a.id for a in activity_rows]

        actor_bootstrap_step(user.model_dump(), cursor_dt=oldest.isoformat(), period_days=365)

    def test_low_remaining_pauses_before_persisting(self, bootstrap_mocks):
        """remaining_day < reserve + 3×activities → nothing persisted, cursor
        untouched, chain re-enqueued for after the 00:00 UTC reset."""
        from tasks.actors._constants import BOOTSTRAP_DAILY_RESERVE, BOOTSTRAP_PAUSE_JITTER_SEC

        with patch("tasks.actors.bootstrap.seconds_until_quota_reset", return_value=3600):
            self._run_with_quota(bootstrap_mocks, remaining_day=BOOTSTRAP_DAILY_RESERVE + 29, n_activities=10)

        bootstrap_mocks.save_bulk.assert_not_called()
        bootstrap_mocks.actor_wellness.assert_not_called()
        bootstrap_mocks.actor_details.send.assert_not_called()
        bootstrap_mocks.state_cls.advance_cursor.assert_not_called()
        bootstrap_mocks.actor_self.send.assert_not_called()

        bootstrap_mocks.state_cls.mark_quota_paused.assert_called_once()
        resume_at = bootstrap_mocks.state_cls.mark_quota_paused.call_args.kwargs["resume_at"]
        assert resume_at > datetime.now(timezone.utc) + timedelta(seconds=3500)

        bootstrap_mocks.actor_self.send_with_options.assert_called_once()
        kwargs = bootstrap_mocks.actor_self.send_with_options.call_args.kwargs
        assert 3600 * 1000 <= kwargs["delay"] <= (3600 + BOOTSTRAP_PAUSE_JITTER_SEC) * 1000
        assert kwargs["kwargs"]["cursor_dt"] == date.today() - timedelta(days=365)

    def test_enough_remaining_proceeds(self, bootstrap_mocks):
        from tasks.actors._constants import BOOTSTRAP_DAILY_RESERVE

        self._run_with_quota(bootstrap_mocks, remaining_day=BOOTSTRAP_DAILY_RESERVE + 30, n_activities=10)

        bootstrap_mocks.state_cls.mark_quota_paused.assert_not_called()
        bootstrap_mocks.actor_self.send_with_options.assert_not_called()
        bootstrap_mocks.save_bulk.assert_called_once()
        bootstrap_mocks.state_cls.advance_cursor.assert_called_once()
        assert bootstrap_mocks.actor_details.send.call_count == 10

    def test_no_quota_headers_proceeds(self, bootstrap_mocks):
        """No X-RateLimit headers (quota=None) → can't budget, don't block."""
        self._run_with_quota(bootstrap_mocks, remaining_day=None, n_activities=3)

        bootstrap_mocks.state_cls.mark_quota_paused.assert_not_called()
        bootstrap_mocks.save_bulk.assert_called_once()

    def test_unsatisfiable_reserve_proceeds_unpaused(self, bootstrap_mocks):
        """reserve + est_cost > limit_day can never be met — pausing would loop
        every day forever. Proceed and let the Phase 2 deferral absorb 429s."""
        # 2200 activities × 3 + 1500 = 8100 > 8000
        self._run_with_quota(bootstrap_mocks, remaining_day=0, n_activities=2200, limit_day=8000)

        bootstrap_mocks.state_cls.mark_quota_paused.assert_not_called()
        bootstrap_mocks.actor_self.send_with_options.assert_not_called()
        bootstrap_mocks.save_bulk.assert_called_once()
        bootstrap_mocks.state_cls.advance_cursor.assert_called_once()

    def test_rate_limit_inside_wellness_loop_stamps_pause(self, bootstrap_mocks):
        """The pause stamp covers the whole chunk, not just the range fetches —
        otherwise a deferral from here leaves the row «stuck» for the watchdog."""
        from data.intervals.client import IntervalsRateLimitError
        from tasks.actors.bootstrap import actor_bootstrap_step

        user = _user()
        oldest = date.today() - timedelta(days=365)
        bootstrap_mocks.state_cls.get.return_value = _state(oldest_dt=oldest, cursor_dt=oldest)
        client = _mock_client_ctx(wellness=[SimpleNamespace(id="2025-09-10")])
        bootstrap_mocks.client_cls.for_user.return_value = client
        bootstrap_mocks.actor_wellness.side_effect = IntervalsRateLimitError(900, method="GET", path="/x")

        with pytest.raises(IntervalsRateLimitError):
            actor_bootstrap_step(user.model_dump(), cursor_dt=oldest.isoformat(), period_days=365)

        bootstrap_mocks.state_cls.mark_quota_paused.assert_called_once()
        bootstrap_mocks.state_cls.advance_cursor.assert_not_called()
        bootstrap_mocks.state_cls.mark_failed.assert_not_called()


# ---------------------------------------------------------------------------
# Chain-fork guards — a parked copy must never run alongside a fresh chain
# ---------------------------------------------------------------------------


class TestChainForkGuards:
    def test_superseded_generation_is_dropped(self, bootstrap_mocks):
        """DB cursor BEHIND the message arg ⇒ ``start()`` reset the row while this
        copy slept (``--force`` / retry-backfill). Drop it: no fetch, no re-enqueue."""
        from tasks.actors.bootstrap import CHUNK_DAYS, actor_bootstrap_step

        user = _user()
        oldest = date.today() - timedelta(days=365)
        stale_arg = oldest + timedelta(days=3 * CHUNK_DAYS)  # where the old chain was
        bootstrap_mocks.state_cls.get.return_value = _state(oldest_dt=oldest, cursor_dt=oldest)  # fresh generation

        actor_bootstrap_step(user.model_dump(), cursor_dt=stale_arg.isoformat(), period_days=365)

        bootstrap_mocks.client_cls.for_user.assert_not_called()
        bootstrap_mocks.actor_self.send.assert_not_called()
        bootstrap_mocks.actor_self.send_with_options.assert_not_called()
        bootstrap_mocks.state_cls.advance_cursor.assert_not_called()

    def test_lost_cursor_cas_stops_without_continuing(self, bootstrap_mocks):
        """``advance_cursor`` returning False ⇒ another copy already moved the
        cursor — do not send the next step, do not finalize."""
        from tasks.actors.bootstrap import actor_bootstrap_step

        user = _user()
        oldest = date.today() - timedelta(days=365)
        bootstrap_mocks.state_cls.get.return_value = _state(oldest_dt=oldest, cursor_dt=oldest)
        bootstrap_mocks.state_cls.advance_cursor.return_value = False

        actor_bootstrap_step(user.model_dump(), cursor_dt=oldest.isoformat(), period_days=365)

        bootstrap_mocks.state_cls.advance_cursor.assert_called_once()
        bootstrap_mocks.actor_self.send.assert_not_called()
        bootstrap_mocks.state_cls.mark_finished.assert_not_called()
        bootstrap_mocks.actor_notify.send_with_options.assert_not_called()


# ---------------------------------------------------------------------------
# Cursor CAS — message-arg vs DB-cursor mismatch (retry after partial commit)
# ---------------------------------------------------------------------------


class TestCursorCAS:
    def test_stale_cursor_arg_reenqueues_from_state(self, bootstrap_mocks):
        """When Dramatiq retries a step whose ``advance_cursor`` already committed,
        the actor must NOT reprocess the stale chunk — it re-enqueues with the
        current ``state.cursor_dt`` so the chain continues exactly once."""
        from tasks.actors.bootstrap import CHUNK_DAYS, actor_bootstrap_step

        user = _user()
        today = date.today()
        oldest = today - timedelta(days=365)
        newest = today - timedelta(days=1)
        stale_arg = oldest  # what Dramatiq re-delivers on retry
        advanced = oldest + timedelta(days=CHUNK_DAYS)  # DB cursor already advanced

        bootstrap_mocks.state_cls.get.return_value = _state(oldest_dt=oldest, newest_dt=newest, cursor_dt=advanced)

        actor_bootstrap_step(user.model_dump(), cursor_dt=stale_arg.isoformat(), period_days=365)

        # No HTTP fetch, no second advance, no duplicate downstream dispatch.
        bootstrap_mocks.client_cls.for_user.assert_not_called()
        bootstrap_mocks.state_cls.advance_cursor.assert_not_called()
        # Re-enqueue exactly once, pointing at the DB cursor.
        bootstrap_mocks.actor_self.send.assert_called_once()
        kwargs = bootstrap_mocks.actor_self.send.call_args.kwargs
        assert kwargs["cursor_dt"] == advanced


# ---------------------------------------------------------------------------
# Middle chunk — advance + recursive send
# ---------------------------------------------------------------------------


class TestMiddleChunk:
    def test_advances_cursor_and_reschedules(self, bootstrap_mocks):
        """Chunk ends before newest_dt → advance_cursor + self.send with next cursor."""
        from tasks.actors.bootstrap import CHUNK_DAYS, actor_bootstrap_step

        user = _user()
        today = date.today()
        oldest = today - timedelta(days=365)
        newest = today - timedelta(days=1)
        cursor = oldest  # first chunk, not the last

        bootstrap_mocks.state_cls.get.return_value = _state(oldest_dt=oldest, newest_dt=newest, cursor_dt=cursor)

        actor_bootstrap_step(user.model_dump(), cursor_dt=cursor.isoformat(), period_days=365)

        expected_chunk_end = cursor + timedelta(days=CHUNK_DAYS - 1)
        expected_next = expected_chunk_end + timedelta(days=1)

        bootstrap_mocks.state_cls.advance_cursor.assert_called_once_with(
            user_id=1, cursor_dt=expected_next, expected_cursor=cursor
        )

        bootstrap_mocks.actor_self.send.assert_called_once()
        send_kwargs = bootstrap_mocks.actor_self.send.call_args.kwargs
        assert send_kwargs["cursor_dt"] == expected_next
        assert send_kwargs["period_days"] == 365
        bootstrap_mocks.actor_notify.send_with_options.assert_not_called()

    def test_dispatches_wellness_and_activity_pipelines_per_row(self, bootstrap_mocks):
        """For each fetched wellness/activity row we dispatch the correct downstream actor."""
        from tasks.actors.bootstrap import actor_bootstrap_step

        user = _user()
        today = date.today()
        oldest = today - timedelta(days=365)
        newest = today - timedelta(days=1)

        wellness_rows = [
            SimpleNamespace(id="2025-05-02"),
            SimpleNamespace(id="2025-05-01"),  # out of order — actor must sort chronologically
        ]
        activity_rows = [
            SimpleNamespace(id="a1", source="GARMIN_CONNECT"),
            SimpleNamespace(id="a2", source="STRAVA"),  # filtered out
        ]
        client = _mock_client_ctx(wellness=wellness_rows, activities=activity_rows)
        bootstrap_mocks.client_cls.for_user.return_value = client

        bootstrap_mocks.state_cls.get.return_value = _state(oldest_dt=oldest, newest_dt=newest, cursor_dt=oldest)
        # Activity.save_bulk returns only NEW ids — we simulate one new id "a1"
        bootstrap_mocks.save_bulk.return_value = ["a1"]

        actor_bootstrap_step(user.model_dump(), cursor_dt=oldest.isoformat(), period_days=365)

        # save_bulk received the filtered list (no Strava)
        save_args, save_kwargs = bootstrap_mocks.save_bulk.call_args
        passed_activities = save_kwargs.get("activities") if "activities" in save_kwargs else save_args[1]
        assert [a.id for a in passed_activities] == ["a1"]

        # Wellness processed inline + in chronological order (previously
        # `actor_user_wellness.send` — now direct `process_wellness_analysis_sync`
        # call to fix HRV baseline ordering race, see spec §17).
        calls = bootstrap_mocks.actor_wellness.call_args_list
        assert len(calls) == 2
        # Positional args: (user_dto, wellness_dto)
        assert calls[0].args[1].id == "2025-05-01"
        assert calls[1].args[1].id == "2025-05-02"

        # activity details dispatched only for NEW ids
        bootstrap_mocks.actor_details.send.assert_called_once()
        assert bootstrap_mocks.actor_details.send.call_args.kwargs["activity_id"] == "a1"


# ---------------------------------------------------------------------------
# Last chunk — finalize inline
# ---------------------------------------------------------------------------


class TestLastChunk:
    def test_last_chunk_triggers_finalize_not_self_send(self, bootstrap_mocks):
        """When chunk_end >= newest_dt the actor must NOT self-reschedule,
        instead mark_finished + send the completion notification."""
        from tasks.actors.bootstrap import CHUNK_DAYS, actor_bootstrap_step

        user = _user()
        today = date.today()
        newest = today - timedelta(days=1)
        # Cursor positioned so chunk_end == newest (last chunk exactly)
        cursor = newest - timedelta(days=CHUNK_DAYS - 1)
        oldest = cursor - timedelta(days=CHUNK_DAYS * 3)  # arbitrary past

        bootstrap_mocks.state_cls.get.return_value = _state(
            oldest_dt=oldest, newest_dt=newest, cursor_dt=cursor, period_days=365
        )
        # Non-empty counts so we take the normal (not EMPTY_INTERVALS) branch
        bootstrap_mocks.session.execute.return_value.scalar_one.side_effect = [42, 17]

        actor_bootstrap_step(user.model_dump(), cursor_dt=cursor.isoformat(), period_days=365)

        bootstrap_mocks.actor_self.send.assert_not_called()
        bootstrap_mocks.state_cls.mark_finished.assert_called_once()
        finish_kwargs = bootstrap_mocks.state_cls.mark_finished.call_args.kwargs
        assert finish_kwargs["status"] == "completed"
        assert finish_kwargs["last_error"] is None

        # No ``to_dt``: the range ends today, although the chunks end yesterday (#486).
        bootstrap_mocks.actor_recalc.send.assert_called_once_with(user=user, from_dt=oldest)

        # Completion notification is delayed 60s so the wellness dispatch tail
        # from the last chunk can drain; the actor re-queries counts at dispatch.
        bootstrap_mocks.actor_notify.send_with_options.assert_called_once()
        call = bootstrap_mocks.actor_notify.send_with_options.call_args
        assert call.kwargs["delay"] == 60_000
        n_kwargs = call.kwargs["kwargs"]
        assert n_kwargs["empty_import"] is False
        assert n_kwargs["period_days"] == 365

    def test_empty_import_sentinel(self, bootstrap_mocks):
        """Zero wellness + zero activities → last_error='EMPTY_INTERVALS' + empty_import=True."""
        from tasks.actors.bootstrap import CHUNK_DAYS, actor_bootstrap_step

        user = _user()
        today = date.today()
        newest = today - timedelta(days=1)
        cursor = newest - timedelta(days=CHUNK_DAYS - 1)
        oldest = cursor - timedelta(days=CHUNK_DAYS * 3)

        bootstrap_mocks.state_cls.get.return_value = _state(
            oldest_dt=oldest, newest_dt=newest, cursor_dt=cursor, period_days=365
        )
        bootstrap_mocks.session.execute.return_value.scalar_one.side_effect = [0, 0]

        actor_bootstrap_step(user.model_dump(), cursor_dt=cursor.isoformat(), period_days=365)

        finish_kwargs = bootstrap_mocks.state_cls.mark_finished.call_args.kwargs
        assert finish_kwargs["status"] == "completed"
        assert finish_kwargs["last_error"] == "EMPTY_INTERVALS"

        call = bootstrap_mocks.actor_notify.send_with_options.call_args
        assert call.kwargs["delay"] == 60_000
        n_kwargs = call.kwargs["kwargs"]
        assert n_kwargs["empty_import"] is True


# ---------------------------------------------------------------------------
# Wellness ordering + error resilience (code review fixes)
# ---------------------------------------------------------------------------


class TestWellnessOrderingResilience:
    def test_sort_uses_real_date_not_lexicographic(self, bootstrap_mocks):
        """Sort key is ``date.fromisoformat`` so a future Intervals ID format
        (non-ISO) doesn't silently break chronological order. Today's IDs are
        ISO dates — test still passes via that path; if an ID ever fails to
        parse, ``date.max`` sink pushes it to the end."""
        from tasks.actors.bootstrap import actor_bootstrap_step

        user = _user()
        today = date.today()
        oldest = today - timedelta(days=365)
        newest = today - timedelta(days=1)

        wellness_rows = [
            SimpleNamespace(id="2025-05-03"),
            SimpleNamespace(id="not-a-date"),  # unparseable → sinks to end
            SimpleNamespace(id="2025-05-01"),
            SimpleNamespace(id="2025-05-02"),
        ]
        client = _mock_client_ctx(wellness=wellness_rows)
        bootstrap_mocks.client_cls.for_user.return_value = client
        bootstrap_mocks.state_cls.get.return_value = _state(
            oldest_dt=oldest,
            newest_dt=newest,
            cursor_dt=oldest,
        )

        actor_bootstrap_step(user.model_dump(), cursor_dt=oldest.isoformat(), period_days=365)

        processed_ids = [c.args[1].id for c in bootstrap_mocks.actor_wellness.call_args_list]
        # Parsed dates first in chronological order, unparseable last.
        assert processed_ids == ["2025-05-01", "2025-05-02", "2025-05-03", "not-a-date"]

    def test_per_day_failure_swallowed_and_captured(self, bootstrap_mocks):
        """A single day raising should NOT abort the chunk — cursor still
        advances, other days still process. Sentry captures the exception so
        the silent quality degradation (HRV baseline gap) is observable."""
        from tasks.actors.bootstrap import actor_bootstrap_step

        user = _user()
        today = date.today()
        oldest = today - timedelta(days=365)
        newest = today - timedelta(days=1)

        wellness_rows = [
            SimpleNamespace(id="2025-05-01"),
            SimpleNamespace(id="2025-05-02"),  # this one explodes
            SimpleNamespace(id="2025-05-03"),
        ]
        client = _mock_client_ctx(wellness=wellness_rows)
        bootstrap_mocks.client_cls.for_user.return_value = client
        bootstrap_mocks.state_cls.get.return_value = _state(
            oldest_dt=oldest,
            newest_dt=newest,
            cursor_dt=oldest,
        )

        # Second day raises
        def _side_effect(_user, w):
            if w.id == "2025-05-02":
                raise RuntimeError("synthetic failure")

        bootstrap_mocks.actor_wellness.side_effect = _side_effect

        with patch("tasks.actors.bootstrap.sentry_sdk.capture_exception") as capture:
            actor_bootstrap_step(user.model_dump(), cursor_dt=oldest.isoformat(), period_days=365)

        # All three days attempted (none short-circuits the loop)
        assert bootstrap_mocks.actor_wellness.call_count == 3
        # Cursor still advanced
        bootstrap_mocks.state_cls.advance_cursor.assert_called_once()
        # Sentry captured the one failure
        capture.assert_called_once()
