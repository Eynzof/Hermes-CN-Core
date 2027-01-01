"""Shared fixtures for the hermes_agent_sdk tests."""

from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _close_default_sdk_session():
    """The module-level default session is process global; drop it after every test."""
    yield
    from hermes_agent_sdk import close_session

    close_session()


@pytest.fixture
def sdk_home() -> Path:
    """The per-test HERMES_HOME directory (set by tests/conftest.py)."""
    home = Path(os.environ["HERMES_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    return home
