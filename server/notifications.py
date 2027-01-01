"""Shared macOS Notification Center helper (non-blocking, test-safe)."""

from __future__ import annotations

import os
import subprocess
import sys
import threading


def send_macos_notification(title: str, body: str, *, sound: str = "Glass") -> None:
    """Deliver a macOS notification via osascript without leaking zombies or firing during tests."""
    if sys.platform != "darwin":
        return
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    if os.environ.get("COLABHUB_DISABLE_NOTIFICATIONS") == "1":
        return
    try:
        safe_title = str(title or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
        safe_body = str(body or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
        safe_sound = str(sound or "Glass").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
        proc = subprocess.Popen(
            [
                "osascript",
                "-e",
                f'display notification "{safe_body}" with title "{safe_title}" sound name "{safe_sound}"',
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        threading.Thread(
            target=proc.wait, name="colabhub-notify-reap", daemon=True
        ).start()
    except Exception:
        pass
