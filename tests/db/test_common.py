"""Tests for the engine options in data.db.common."""

import data.db.common as db_common


class TestHideParameters:
    """Issue #539: SQLAlchemy must not put query parameters into the exception text.

    The shared fixture replaces the engines, so the tests reset them and build the real ones.
    Creating an engine opens no connection.
    """

    def test_async_engine(self, monkeypatch):
        monkeypatch.setattr(db_common, "_async_engine", None)
        assert db_common._get_engine().sync_engine.hide_parameters is True

    def test_sync_engine(self, monkeypatch):
        monkeypatch.setattr(db_common, "_sync_engine", None)
        assert db_common._get_sync_engine().hide_parameters is True
