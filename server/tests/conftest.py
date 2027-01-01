"""Global pytest safety fixtures for Antigravity-ColabHub tests."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))


@pytest.fixture(autouse=True)
def _mute_real_macos_notifications(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent any unit test from popping real macOS osascript desktop notifications."""
    monkeypatch.setenv("COLABHUB_DISABLE_NOTIFICATIONS", "1")
