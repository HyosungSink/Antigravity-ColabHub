"""Global pytest safety & isolation fixtures for Antigravity-ColabHub tests."""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Iterator

import keyring
import pytest

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

# Isolate data dir, auto-daemon, notifications, web bridge port, and Chrome launcher
# BEFORE any test file imports `server` (which instantiates global managers at import time).
_SESSION_DATA_DIR = Path(tempfile.mkdtemp(prefix="colabhub-pytest-session-"))
atexit.register(shutil.rmtree, _SESSION_DATA_DIR, True)

os.environ["COLABHUB_DATA_DIR"] = str(_SESSION_DATA_DIR)
os.environ["COLABHUB_DISABLE_AUTO_DAEMON"] = "1"
os.environ["COLABHUB_DISABLE_NOTIFICATIONS"] = "1"
os.environ["COLABHUB_DISABLE_USAGE_WATCHER"] = "1"

import settings  # noqa: E402
import web_sniper_bridge  # noqa: E402

settings.set_data_dir(_SESSION_DATA_DIR)
web_sniper_bridge.DEFAULT_WEB_BRIDGE_PORT = 0
web_sniper_bridge._default_open_chrome_url = lambda _url, _background=False: False


@pytest.fixture(autouse=True)
def _isolate_test_environment(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """Isolate every test from ~/.gemini, macOS Keychain, notifications, live port 19731, and Chrome."""
    prev_dir = settings.get_data_dir()
    test_data_dir = tmp_path_factory.mktemp("colabhub_data")

    monkeypatch.setenv("COLABHUB_DATA_DIR", str(test_data_dir))
    monkeypatch.setenv("COLABHUB_DISABLE_AUTO_DAEMON", "1")
    monkeypatch.setenv("COLABHUB_DISABLE_NOTIFICATIONS", "1")
    monkeypatch.setenv("COLABHUB_DISABLE_USAGE_WATCHER", "1")
    settings.set_data_dir(test_data_dir)

    mem_keyring: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(keyring, "get_password", lambda svc, user: mem_keyring.get((svc, user)))
    monkeypatch.setattr(
        keyring,
        "set_password",
        lambda svc, user, val: mem_keyring.__setitem__((svc, user), str(val)),
    )
    monkeypatch.setattr(
        keyring,
        "delete_password",
        lambda svc, user: mem_keyring.pop((svc, user), None),
    )

    monkeypatch.setattr(web_sniper_bridge, "DEFAULT_WEB_BRIDGE_PORT", 0)
    monkeypatch.setattr(
        web_sniper_bridge,
        "_default_open_chrome_url",
        lambda _url, _background=False: False,
    )

    def _reset_runtime_caches() -> None:
        sv_mod = sys.modules.get("secrets_vault")
        if sv_mod is not None and hasattr(sv_mod, "invalidate_secrets_cache"):
            sv_mod.invalidate_secrets_cache()
        dc_mod = sys.modules.get("drive_creds")
        if dc_mod is not None and hasattr(dc_mod, "clear_drive_token_cache"):
            dc_mod.clear_drive_token_cache()
        aa_mod = sys.modules.get("auth_adapter")
        if aa_mod is not None and hasattr(aa_mod, "invalidate_token_cache"):
            aa_mod.invalidate_token_cache()
        rm_mod = sys.modules.get("runtime_manager")
        if rm_mod is not None and hasattr(rm_mod, "invalidate_telemetry_cache"):
            rm_mod.invalidate_telemetry_cache()
        srv_mod = sys.modules.get("server")
        if srv_mod is not None and hasattr(srv_mod, "_invalidate_snapshot_cache"):
            srv_mod._invalidate_snapshot_cache()

    _reset_runtime_caches()

    try:
        yield
    finally:
        settings.set_data_dir(prev_dir)
        _reset_runtime_caches()
