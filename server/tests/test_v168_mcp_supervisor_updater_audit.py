"""Regression tests for v1.6.8 audit fixes across agent_tools, server, supervisor, updater, packaging & test isolation."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import keyring
import pytest

SERVER_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SERVER_DIR.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import server  # noqa: E402
import settings  # noqa: E402
import supervisor  # noqa: E402
import updater  # noqa: E402
import web_sniper_bridge  # noqa: E402


# ==================== Part A: MCP Agent Tools & Server ====================


def test_colab_files_delete_and_download_reject_omitted_remote_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[P0-1] colab_files(delete|download) must fail safely instead of defaulting to '/content'; list still defaults to '/content'."""
    called: list[tuple[str, str]] = []

    monkeypatch.setattr(
        server.engine,
        "list_files",
        lambda path="", session="", account="": (
            called.append(("list", path)) or {"ok": True, "path": path, "session": "s1", "entries": []}
        ),
    )
    monkeypatch.setattr(
        server.engine,
        "download_file",
        lambda **kw: (called.append(("download", str(kw.get("remote_path") or ""))) or {"ok": True}),
    )
    monkeypatch.setattr(
        server.engine,
        "delete_file",
        lambda **kw: (called.append(("delete", str(kw.get("remote_path") or ""))) or {"ok": True}),
    )

    res_del = asyncio.run(server.colab_files(action="delete"))
    assert res_del.is_error is True
    assert res_del.structured_content["ok"] is False

    res_dl = asyncio.run(server.colab_files(action="download"))
    assert res_dl.is_error is True
    assert res_dl.structured_content["ok"] is False

    # Neither delete_file nor download_file was ever invoked with '/content'
    assert called == []

    # list still defaults cleanly to '/content'
    res_ls = asyncio.run(server.colab_files(action="list"))
    assert not res_ls.is_error
    assert called == [("list", "/content")]


def test_colab_watchdog_enforces_lease_when_session_empty_and_colab_job_forwards_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P0-7] colab_watchdog(configure|disable) enforces lease even with session=''; colab_job(start) forwards owner & force."""
    settings.set_data_dir(tmp_path)
    lease_checks: list[dict[str, Any]] = []

    def _spy_lease(
        session_or_ep: str = "",
        *,
        account: str = "",
        owner: str = "",
        force: bool = False,
        action_label: str = "",
    ) -> str:
        lease_checks.append(
            {
                "session": session_or_ep,
                "owner": owner,
                "force": force,
                "label": action_label,
            }
        )
        if owner != "alice" and not force:
            raise PermissionError("GPU 租约冲突：由 alice 持有")
        return "m-s-active"

    monkeypatch.setattr(server, "_check_lease_for_session", _spy_lease)
    monkeypatch.setattr(server, "_collect_snapshot", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(
        server.watchdog_manager,
        "configure",
        lambda **kw: {"ok": True, "session": kw.get("session") or "active-s1"},
    )
    monkeypatch.setattr(
        server.watchdog_manager,
        "disable",
        lambda **kw: {"ok": True, "session": kw.get("session") or "active-s1"},
    )

    # 1. configure with session="" and runtime policy MUST check lease and reject non-owner
    res_cfg_deny = asyncio.run(
        server.colab_watchdog(
            action="configure",
            session="",
            max_runtime_minutes=60,
            owner="bob",
        )
    )
    assert res_cfg_deny.is_error is True
    assert len(lease_checks) == 1
    assert lease_checks[-1]["session"] == ""

    # 2. configure with ONLY balance_floor_cu (global breaker) does NOT require runtime lease
    res_global = asyncio.run(
        server.colab_watchdog(
            action="configure",
            session="",
            balance_floor_cu=15.0,
            owner="bob",
        )
    )
    assert not res_global.is_error
    assert len(lease_checks) == 1  # unchanged

    # 3. disable with session="" MUST check lease and reject non-owner
    res_dis_deny = asyncio.run(
        server.colab_watchdog(action="disable", session="", owner="bob")
    )
    assert res_dis_deny.is_error is True
    assert len(lease_checks) == 2
    assert lease_checks[-1]["session"] == ""

    # 4. disable with matching owner succeeds
    res_dis_ok = asyncio.run(
        server.colab_watchdog(action="disable", session="", owner="alice")
    )
    assert not res_dis_ok.is_error

    # 5. colab_job(action="start") forwards owner and force into start_job
    captured_job_kwargs: dict[str, Any] = {}

    def _fake_start_job(
        *,
        code: str = "",
        command: str = "",
        file_path: str = "",
        label: str = "",
        session: str = "",
        accelerator: str = "",
        high_mem: bool = False,
        auto_create: bool = True,
        auto_stop_on_complete: bool = False,
        account: str = "",
        owner: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        captured_job_kwargs.update({"owner": owner, "force": force, "label": label})
        return {
            "job_id": "job-123",
            "session": "s1",
            "endpoint": "m-s-active",
            "hardware": "L4",
            "pid": 42,
            "log_path": "/tmp/colabhub_jobs/job-123/output.log",
            "auto_created": False,
        }

    monkeypatch.setattr(server.detached_job_manager, "start_job", _fake_start_job)
    res_job = asyncio.run(
        server.colab_job(
            action="start",
            command="echo hi",
            label="test-job",
            owner="alice",
            force=True,
        )
    )
    assert not res_job.is_error
    assert captured_job_kwargs == {"owner": "alice", "force": True, "label": "test-job"}


def test_colab_sniper_mode_all_adopt_now_error_and_gpu_lease_strict_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P1-15 & P2-8] mode='all' handles status/stop for both snipers; adopt_now sets isError; gpu_lease list enforces strict account."""
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "acct1@example.com",
            "accounts": {
                "acct1@example.com": {"id": "acct1@example.com", "email": "acct1@example.com", "label": "Main"},
                "acct2@example.com": {"id": "acct2@example.com", "email": "acct2@example.com", "label": "Alt"},
            },
        }
    )

    events: list[str] = []
    monkeypatch.setattr(
        server.sniper_manager,
        "get_status",
        lambda: {"status_text": "poll-idle", "running": False, "attempts": 3},
    )
    monkeypatch.setattr(
        server.web_sniper_manager,
        "get_status",
        lambda include_secrets=False: {
            "status_text": "web-watching",
            "watching": True,
            "bridge_url": "http://127.0.0.1:0",
            "extension_state": "connected",
            "webhook_hits": 1,
        },
    )
    monkeypatch.setattr(
        server.sniper_manager,
        "stop",
        lambda: (events.append("poll_stop") or {"running": False}),
    )
    monkeypatch.setattr(
        server.web_sniper_manager,
        "stop_watch",
        lambda: (events.append("web_stop") or {"watching": False}),
    )
    monkeypatch.setattr(server.web_sniper_manager, "ensure_bridge_running", lambda: 0)
    monkeypatch.setattr(server, "_collect_snapshot", lambda *a, **kw: {"ok": True})

    # 1. mode="all", action="status" returns BOTH poll and web status
    res_all_st = asyncio.run(server.colab_sniper(mode="all", action="status"))
    assert not res_all_st.is_error
    assert res_all_st.structured_content["sniper"]["attempts"] == 3
    assert res_all_st.structured_content["web_sniper"]["watching"] is True

    # 2. mode="all", action="stop" stops BOTH poll and web
    res_all_stop = asyncio.run(server.colab_sniper(mode="all", action="stop"))
    assert not res_all_stop.is_error
    assert events == ["poll_stop", "web_stop"]

    # 3. mode="all", action="start" returns clean error
    res_all_bad = asyncio.run(server.colab_sniper(mode="all", action="start"))
    assert res_all_bad.is_error is True

    # 4. unknown mode returns clean error
    res_bad_mode = asyncio.run(server.colab_sniper(mode="invalid", action="status"))  # type: ignore[arg-type]
    assert res_bad_mode.is_error is True

    # 5. adopt_now sets isError=True when ok=False
    monkeypatch.setattr(
        server.web_sniper_manager,
        "adopt_now",
        lambda **kw: {"ok": False, "adopted": None, "rejected_low_vram": True},
    )
    res_adopt_fail = asyncio.run(server.colab_sniper(mode="web", action="adopt_now"))
    assert res_adopt_fail.is_error is True
    assert res_adopt_fail.structured_content["ok"] is False

    # 6. colab_gpu_lease(action="list", account="unknown") returns error instead of leaking all leases
    server.gpu_lease_manager.acquire_lease(
        "ep-1", owner="agent-a", session="s1", account_id="acct1@example.com"
    )
    server.gpu_lease_manager.acquire_lease(
        "ep-2", owner="agent-b", session="s2", account_id="acct2@example.com"
    )
    res_unknown_acct = asyncio.run(
        server.colab_gpu_lease(action="list", account="does-not-exist@example.com")
    )
    assert res_unknown_acct.is_error is True
    assert res_unknown_acct.structured_content["ok"] is False

    res_acct1 = asyncio.run(server.colab_gpu_lease(action="list", account="acct1@example.com"))
    assert not res_acct1.is_error
    assert list(res_acct1.structured_content["leases"].keys()) == ["ep-1"]


def test_background_cost_breaker_hook_returns_both_urgent_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[P2-7a] _background_cost_breaker_hook returns both 'urgent' and 'urgent_pending' keys."""
    monkeypatch.setattr(server.watchdog_manager, "has_urgent_pending", lambda: True)
    monkeypatch.setattr(server.detached_job_manager, "check_running_jobs", lambda **kw: {"checked": 0})
    monkeypatch.setattr(server.detached_job_manager, "list_jobs", lambda **kw: [])
    monkeypatch.setattr(server.ledger_manager, "record_heartbeat", lambda *a, **kw: None)
    monkeypatch.setattr(
        server.watchdog_manager, "evaluate_cost_breakers", lambda *a, **kw: {"triggered": []}
    )
    monkeypatch.setattr(server, "create_colab_client", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("skip")))

    res = server._background_cost_breaker_hook("acct@example.com", SimpleNamespace(), [])
    assert res == {"urgent": True, "urgent_pending": True}

    # Exception path also returns both keys
    monkeypatch.setattr(
        server.watchdog_manager,
        "has_urgent_pending",
        lambda: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    res_err = server._background_cost_breaker_hook("acct@example.com", SimpleNamespace(), [])
    assert res_err == {"urgent": False, "urgent_pending": False}


# ==================== Part A: Supervisor ====================


class _FakePipe:
    def __init__(self, lines: list[str] | None = None) -> None:
        self._lines = list(lines or [])
        self.closed = False
        self.written: list[str] = []

    def __iter__(self):
        return iter(self._lines)

    def write(self, s: str) -> int:
        if self.closed:
            raise BrokenPipeError("closed")
        self.written.append(s)
        return len(s)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class _FakeProc:
    def __init__(self, stdout_lines: list[str] | None = None) -> None:
        self.stdin = _FakePipe()
        self.stdout = _FakePipe(stdout_lines)
        self._rc: int | None = None

    def poll(self) -> int | None:
        return self._rc

    def terminate(self) -> None:
        self._rc = 0

    def wait(self, timeout: float | None = None) -> int:
        self._rc = 0
        return 0

    def kill(self) -> None:
        self._rc = -9


def test_supervisor_generation_guard_and_no_cross_thread_stdout_close(tmp_path: Path) -> None:
    """[P1-14] Stale child stdout reader cannot corrupt active child's init event or in-flight IDs; _terminate_child does not close proc.stdout."""
    sup = supervisor.StdioHotSwapSupervisor([sys.executable], data_dir=tmp_path)
    host_out: list[dict[str, Any]] = []
    sup._write_host = lambda line: host_out.append(json.loads(line))  # type: ignore[method-assign]

    stale_proc = _FakeProc(
        [
            json.dumps({"jsonrpc": "2.0", "id": supervisor.INTERNAL_INIT_ID, "error": {"code": -1}}),
            json.dumps({"jsonrpc": "2.0", "id": 99, "result": {"stale": True}}),
        ]
    )
    active_proc = _FakeProc([])

    # Active child is gen=2 waiting on init reply and request id=99
    with sup._lock:
        sup._child = active_proc  # type: ignore[assignment]
        sup._child_gen = 2
        sup._in_flight_ids.add(99)
        sup._in_flight_drained.clear()
        sup._init_reply_ok = False
        sup._init_reply_event.clear()

    # Run stale gen=1 reader to completion (including finally block)
    sup._child_stdout_reader(stale_proc, gen=1)  # type: ignore[arg-type]

    # Active gen=2 state MUST be completely untouched!
    assert not sup._init_reply_event.is_set()
    assert 99 in sup._in_flight_ids
    assert not sup._in_flight_drained.is_set()
    assert host_out == []
    assert stale_proc.stdout.closed is True

    # _terminate_child closes stdin and terminates process, but does NOT close stdout cross-thread
    p = _FakeProc([])
    sup._terminate_child(p)  # type: ignore[arg-type]
    assert p.stdin.closed is True
    assert p.stdout.closed is False


def test_supervisor_max_crash_burst_drains_pending_and_fails_fast(tmp_path: Path) -> None:
    """[P1-14] Tripping MAX_CRASH_BURST emits -32001 errors for in-flight & queued IDs and fails fast for subsequent requests."""
    sup = supervisor.StdioHotSwapSupervisor([sys.executable], data_dir=tmp_path)
    emitted: list[dict[str, Any]] = []
    sup._write_host = lambda line: emitted.append(json.loads(line))  # type: ignore[method-assign]

    now = time.monotonic()
    with sup._lock:
        sup._child = None
        for i in range(supervisor.MAX_CRASH_BURST):
            sup._crash_timestamps.append(now - i * 0.1)
        sup._in_flight_ids.add("req-inflight")
        sup._in_flight_drained.clear()
        sup._pending_lines.append(
            json.dumps({"jsonrpc": "2.0", "id": "req-queued", "method": "tools/call", "params": {}})
        )

    sup.hot_swap(reason="crash_recovery")

    assert sup._crash_paused is True
    assert sup._in_flight_ids == set()
    assert sup._pending_lines == []
    assert sup._in_flight_drained.is_set()

    err_by_id = {m["id"]: m["error"] for m in emitted}
    assert set(err_by_id.keys()) == {"req-inflight", "req-queued"}
    assert err_by_id["req-inflight"]["code"] == -32001
    assert err_by_id["req-queued"]["code"] == -32001

    # Subsequent host request while crash-paused MUST fail fast instead of hanging in _pending_lines
    emitted.clear()
    sup._forward_host_line(
        json.dumps({"jsonrpc": "2.0", "id": "req-after-pause", "method": "tools/list"})
    )
    assert sup._pending_lines == []
    assert len(emitted) == 1
    assert emitted[0]["id"] == "req-after-pause"
    assert emitted[0]["error"]["code"] == -32001


# ==================== Part A: Updater ====================


def test_updater_preserves_tests_screenshots_dotenv_and_silences_pytest_notifications(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P1-16 & P0-13] install_update preserves tests/, screenshots/, .env.*, and clean git-tracked files; startup check never spawns osascript in pytest."""
    settings.set_data_dir(tmp_path / "data")
    plugin_root = tmp_path / "plugin"
    (plugin_root / "server" / "tests").mkdir(parents=True)
    (plugin_root / "assets" / "screenshots").mkdir(parents=True)

    (plugin_root / "plugin.json").write_text(
        json.dumps(
            {
                "name": "colabhub",
                "version": "1.0.0",
                "repository": "https://github.com/HyosungSink/Antigravity-ColabHub",
            }
        ),
        encoding="utf-8",
    )
    (plugin_root / "server" / "tests" / "test_keep.py").write_text("assert True\n", encoding="utf-8")
    (plugin_root / "server" / ".env.local").write_text("LOCAL_FLAG=1\n", encoding="utf-8")
    (plugin_root / "server" / "stale_untracked.py").write_text("# stale\n", encoding="utf-8")
    (plugin_root / "assets" / "screenshots" / "overview.png").write_bytes(b"PNGDATA")
    (plugin_root / "assets" / "logo.svg").write_text("<svg>old</svg>", encoding="utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "colabhub/plugin.json",
            json.dumps(
                {
                    "name": "colabhub",
                    "version": "1.1.0",
                    "repository": "https://github.com/HyosungSink/Antigravity-ColabHub",
                }
            ),
        )
        zf.writestr("colabhub/server/new_mod.py", "X = 1\n")
        zf.writestr("colabhub/assets/logo.svg", "<svg>new</svg>")
    zip_bytes = buf.getvalue()
    sha = hashlib.sha256(zip_bytes).hexdigest()
    dl_url = "https://github.com/HyosungSink/Antigravity-ColabHub/releases/download/v1.1.0/antigravity-colabhub.zip"

    class _FakeResp:
        def __init__(self, json_data=None, content: bytes = b"", url: str = "") -> None:
            self.status_code = 200
            self.ok = True
            self._json = json_data
            self._content = content
            self.url = url
            self.headers = {"content-length": str(len(content))} if content else {}
            self.text = content.decode("utf-8", errors="ignore")

        def json(self):
            return self._json

        def iter_content(self, chunk_size: int = 65536):
            yield self._content

    class _FakeSess:
        def get(self, url, **kwargs):
            if "api.github.com" in url:
                return _FakeResp(
                    json_data={
                        "tag_name": "v1.1.0",
                        "html_url": "https://github.com/HyosungSink/Antigravity-ColabHub/releases/tag/v1.1.0",
                        "assets": [
                            {
                                "name": "antigravity-colabhub.zip",
                                "browser_download_url": dl_url,
                                "digest": f"sha256:{sha}",
                            }
                        ],
                    }
                )
            return _FakeResp(content=zip_bytes, url=dl_url)

    res = updater.install_update(
        plugin_root=plugin_root,
        session_factory=_FakeSess,
        run_uv_sync=False,
        trigger_reload=False,
    )
    assert res["ok"] is True
    assert (plugin_root / "server" / "new_mod.py").is_file()
    assert (plugin_root / "server" / "tests" / "test_keep.py").is_file()
    assert (plugin_root / "server" / ".env.local").read_text(encoding="utf-8") == "LOCAL_FLAG=1\n"
    assert (plugin_root / "assets" / "screenshots" / "overview.png").read_bytes() == b"PNGDATA"
    assert (plugin_root / "assets" / "logo.svg").read_text(encoding="utf-8") == "<svg>new</svg>"
    assert not (plugin_root / "server" / "stale_untracked.py").exists()

    # Startup notification guard: osascript MUST NEVER spawn during pytest
    popen_calls: list[Any] = []
    done_ev = threading.Event()

    def _fake_check(manual: bool = False):
        done_ev.set()
        return {"has_update": True, "dismissed": False, "latest_version": "9.9.9"}

    monkeypatch.setattr(updater, "check_for_updates", _fake_check)
    monkeypatch.setattr(updater.subprocess, "Popen", lambda *a, **kw: popen_calls.append(a))
    updater.check_and_notify_on_startup()
    assert done_ev.wait(timeout=3.0)
    time.sleep(0.05)
    assert popen_calls == []


# ==================== Part C: Packaging Version Check ====================


def test_package_release_checks_ext_version_and_uv_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P2-10b] package_release._check_versions validates extension/background.js EXT_VERSION and server/uv.lock."""
    spec = importlib.util.spec_from_file_location(
        "package_release_under_test", REPO_ROOT / "scripts" / "package_release.py"
    )
    assert spec is not None and spec.loader is not None
    pkg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pkg)

    # Current repository passes --check-only cleanly
    assert pkg.main(["--check-only"]) == 0

    # Isolate synthetic fake-repo checks from GitHub Actions tag-push env vars
    monkeypatch.delenv("GITHUB_REF", raising=False)
    monkeypatch.delenv("GITHUB_REF_TYPE", raising=False)
    monkeypatch.delenv("GITHUB_REF_NAME", raising=False)

    # Create a minimal fake repo root to test EXT_VERSION & uv.lock mismatch detection
    def _build_fake_repo(root: Path, *, ext_ver: str = "1.6.7", uv_ver: str = "1.6.7") -> None:
        (root / "extension").mkdir(parents=True, exist_ok=True)
        (root / "ui" / "src").mkdir(parents=True, exist_ok=True)
        (root / "server").mkdir(parents=True, exist_ok=True)
        (root / "docs" / ".vitepress").mkdir(parents=True, exist_ok=True)

        (root / "extension" / "manifest.json").write_text(json.dumps({"version": "1.6.7"}), encoding="utf-8")
        (root / "extension" / "background.js").write_text(f'const EXT_VERSION = "{ext_ver}";\n', encoding="utf-8")
        (root / "ui" / "package.json").write_text(json.dumps({"version": "1.6.7"}), encoding="utf-8")
        (root / "ui" / "package-lock.json").write_text(
            json.dumps({"version": "1.6.7", "packages": {"": {"version": "1.6.7"}}}), encoding="utf-8"
        )
        (root / "ui" / "src" / "app.ts").write_text(
            'new App({ name: "ColabHub", version: "1.6.7" });\n', encoding="utf-8"
        )
        (root / "server" / "pyproject.toml").write_text('name = "antigravity-colabhub"\nversion = "1.6.7"\n', encoding="utf-8")
        (root / "server" / "uv.lock").write_text(
            f'version = 1\n\n[[package]]\nname = "antigravity-colabhub"\nversion = "{uv_ver}"\n',
            encoding="utf-8",
        )
        (root / "docs" / "package.json").write_text(json.dumps({"version": "1.6.7"}), encoding="utf-8")
        (root / "docs" / "package-lock.json").write_text(
            json.dumps({"version": "1.6.7", "packages": {"": {"version": "1.6.7"}}}), encoding="utf-8"
        )
        (root / "docs" / ".vitepress" / "config.mts").write_text("export default { text: 'v1.6.7' };\n", encoding="utf-8")

    fake_ok = tmp_path / "repo_ok"
    _build_fake_repo(fake_ok)
    monkeypatch.setattr(pkg, "ROOT", fake_ok)
    pkg._check_versions("1.6.7")

    fake_bad_ext = tmp_path / "repo_bad_ext"
    _build_fake_repo(fake_bad_ext, ext_ver="1.6.6")
    monkeypatch.setattr(pkg, "ROOT", fake_bad_ext)
    with pytest.raises(RuntimeError, match="EXT_VERSION"):
        pkg._check_versions("1.6.7")

    fake_bad_uv = tmp_path / "repo_bad_uv"
    _build_fake_repo(fake_bad_uv, uv_ver="1.6.6")
    monkeypatch.setattr(pkg, "ROOT", fake_bad_uv)
    with pytest.raises(RuntimeError, match="server/uv.lock"):
        pkg._check_versions("1.6.7")


# ==================== Part B: Global Test Isolation ====================


def test_global_conftest_isolation_active() -> None:
    """[P0-14/P0-15] Global conftest isolates data dir, Keychain, notifications, daemon, Chrome & web bridge port."""
    real_gemini = str(Path.home() / ".gemini")
    assert not str(settings.get_data_dir()).startswith(real_gemini)
    assert os.environ.get("COLABHUB_DISABLE_AUTO_DAEMON") == "1"
    assert os.environ.get("COLABHUB_DISABLE_NOTIFICATIONS") == "1"
    assert web_sniper_bridge.DEFAULT_WEB_BRIDGE_PORT == 0
    assert web_sniper_bridge._default_open_chrome_url("http://127.0.0.1:1/pair") is False

    # Keychain writes stay strictly in memory
    keyring.set_password("colabhub-isolation-test", "u", "secret-val")
    assert keyring.get_password("colabhub-isolation-test", "u") == "secret-val"
    keyring.delete_password("colabhub-isolation-test", "u")
    assert keyring.get_password("colabhub-isolation-test", "u") is None
