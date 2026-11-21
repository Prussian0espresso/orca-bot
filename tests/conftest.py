import os
import sys
import tempfile

import pytest

# Keep tests away from the real settings and bot state on this machine.
_tmp = tempfile.mkdtemp(prefix="orca-bot-test-")
os.environ["ORCA_BOT_CONFIG_DIR"] = os.path.join(_tmp, "config")
os.environ["ORCA_BOT_STATE_DIR"] = os.path.join(_tmp, "state")
for key in ("ORCA_BOT_TOKEN", "ORCA_BOT_CHAT_ID", "ORCA_BOT_USERS", "ORCA_PATH"):
    os.environ.pop(key, None)
os.environ["ORCA_BOT_LANG"] = "en"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import orca_bot  # noqa: E402


@pytest.fixture
def ob(monkeypatch):
    """The bot module with default settings for the duration of a test."""
    monkeypatch.setattr(orca_bot.manager, "settings", dict(orca_bot.DEFAULT_SETTINGS))
    return orca_bot
