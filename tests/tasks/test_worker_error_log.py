"""The log of the Dramatiq worker holds no actor arguments and no exception text (#572)."""

import threading
from queue import PriorityQueue
from unittest.mock import MagicMock
from uuid import uuid4

from dramatiq import Message
from dramatiq.broker import MessageProxy
from dramatiq.brokers.redis import RedisBroker
from dramatiq.middleware import Middleware, SkipMessage, TimeLimitExceeded
from dramatiq.worker import WorkerThread

from tasks.actors import actor_user_wellness
from tasks.middleware import ThreadCrashLog


def _process(message: Message, broker) -> None:
    """Run one message through the real worker code, without a thread or a queue."""
    thread = WorkerThread(
        broker=broker, consumers={message.queue_name: MagicMock()}, work_queue=MagicMock(), worker_timeout=1000
    )
    thread.process_message(MessageProxy(message))


def _message(**wellness) -> Message:
    return Message(
        "default",
        "actor_user_wellness",
        (),
        {"user": {"id": 7, "chat_id": "1", "username": "private-name"}, "wellness": {"id": "2026-04-15"} | wellness},
        {},
    )


class TestWorkerErrorLog:
    # The loggers come from instances: if Dramatiq renames one, the filter is not on it and the test fails.
    LOGGER = WorkerThread(broker=MagicMock(), consumers={}, work_queue=MagicMock(), worker_timeout=1000).logger

    def test_failed_actor(self, log_output):
        mark = uuid4().hex
        message = _message(hrv=mark, comments=f"{mark} comment")
        output = log_output(self.LOGGER)

        _process(message, MagicMock(get_actor=MagicMock(return_value=actor_user_wellness)))

        log = output.getvalue()
        assert f"Failed to process message actor_user_wellness [{message.message_id}] user_id=7 with" in log
        assert "Traceback (most recent call last):" in log
        assert "ValidationError(wellness.hrv:float_parsing)" in log
        assert mark not in log
        assert "private-name" not in log

    def test_skipped_message(self, log_output):
        mark = uuid4().hex
        message = _message(comments=mark)
        output = log_output(self.LOGGER)

        _process(message, MagicMock(emit_before=MagicMock(side_effect=SkipMessage)))

        log = output.getvalue()
        assert f"Message actor_user_wellness [{message.message_id}] user_id=7 was skipped." in log
        assert mark not in log

    def test_middleware_fails_while_it_handles_the_actor_error(self, log_output, monkeypatch):
        """The broker logs the middleware error, and the actor error is its context."""

        class RedisIsDown(Middleware):
            def after_process_message(self, broker, message, *, result=None, exception=None):
                raise ConnectionError("no Redis")

        mark = uuid4().hex
        broker = RedisBroker(middleware=[RedisIsDown()])  # does not connect
        monkeypatch.setattr(broker, "get_actor", lambda name: actor_user_wellness)
        output = log_output(broker.logger)

        _process(_message(hrv=mark), broker)

        log = output.getvalue()
        assert "Unexpected failure in after_process_message" in log
        assert "ValidationError(wellness.hrv:float_parsing)" in log
        assert "ConnectionError" in log
        assert mark not in log

    def test_thread_stops_while_it_handles_the_actor_error(self, log_output, monkeypatch, capfd):
        """The time limit can arrive after the actor error. Python then prints the traceback itself."""

        class LateTimeLimit(Middleware):
            def after_process_message(self, broker, message, *, result=None, exception=None):
                raise TimeLimitExceeded

        monkeypatch.setattr(threading, "excepthook", threading.excepthook)  # restored after the test
        mark = uuid4().hex
        message = _message(hrv=mark)
        broker = RedisBroker(middleware=[ThreadCrashLog(), LateTimeLimit()])
        monkeypatch.setattr(broker, "get_actor", lambda name: actor_user_wellness)
        broker.emit_before("worker_boot", None)
        output = log_output(self.LOGGER)
        queue = PriorityQueue()
        queue.put((0, MessageProxy(message)))

        thread = WorkerThread(
            broker=broker, consumers={message.queue_name: MagicMock()}, work_queue=queue, worker_timeout=100
        )
        thread.start()
        thread.join(timeout=10)

        assert not thread.is_alive()
        log = output.getvalue()
        assert f"Thread {thread.name} stopped." in log
        assert "TimeLimitExceeded" in log
        assert mark not in log + "".join(capfd.readouterr())
