"""Tests for ``api.auth.secrets_match``."""

import pytest

from api.auth import secrets_match


@pytest.mark.parametrize("value", ["secret", "sécret", "\ud800"], ids=["ascii", "non-ascii", "lone-surrogate"])
def test_equal_strings_match(value):
    assert secrets_match(value, value) is True


@pytest.mark.parametrize(
    "received",
    ["secreT", "secret-longer", "", "sécret", "\ud800"],
    ids=["same-length", "other-length", "empty", "non-ascii", "lone-surrogate"],
)
def test_different_strings_do_not_match(received):
    assert secrets_match(received, "secret") is False
