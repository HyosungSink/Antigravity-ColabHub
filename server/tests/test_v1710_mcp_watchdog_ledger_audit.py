"""Regression tests for Track 2 v1.7.9 audit fixes (19 findings: P0-5, P1-8..P1-19, P2-8..P2-13)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import gc
import json
import os
import subprocess
import sys
import threading
import time
import types
import weakref
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import auth_adapter  # noqa: E402
import cu_ledger  # noqa: E402
import detached_jobs  # noqa: E402
import file_transfer  # noqa: E402
import formatters  # noqa: E402
import gpu_leases  # noqa: E402
import keepalive  # noqa: E402
import kernel_executor  # noqa: E402
import runtime_manager  # noqa: E402
import server  # noqa: E402
import settings  # noqa: E402
import watchdog  # noqa: E402
from colab_cli.client import Accelerator, ListedAssignment, RuntimeProxyInfo, Shape, Variant  # noqa: E402
from colab_cli.state import SessionState  # noqa: E402


# ---------------------------------------------------------------------------
# 1. [P0-5] format_summary & server.py handle None/null balance, rate, counts
# ---------------------------------------------------------------------------
def test_p0_5_free_tier_null_balance_and_rate_never_crash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snap = {
        "cloud": {
            "authenticated": True,
            "email": "free@example.com",
            "account_label": "Free",
            "usage": {
                "balance": None,
                "rate_hourly": None,
                "assignments_count": 0,
                "estimated_hours_remaining": None,
            },
            "assignments": [],
        },
        "accounts": {
            "items": [
                {
                    "id": "free@example.com",
                    "email": "free@example.com",
                    "label": "Free",
                    "active": True,
                    "balance": None,
                    "rate_hourly": None,
                    "assignments_count": 0,
                },
                {
                    "id": "pro@example.com",
                    "email": "pro@example.com",
                    "label": "Pro",
                    "active": False,
                    "balance": 120.5,
                    "rate_hourly": 2.73,
                    "assignments_count": 1,
                },
            ]
        },
    }
    text = formatters.format_summary(snap, verbose=True)
    assert "-- CU" in text
    assert "0.00/hr" in text
    assert "120.50 CU" in text

    # _fetch_single_account_brief handles explicit JSON null values
    aid = "nullacct@example.com"
    fake_creds = SimpleNamespace(token="ya29.fake", valid=True)
    monkeypatch.setattr(server, "load_credentials_for_account", lambda account="": (fake_creds, None, aid))
    monkeypatch.setattr(server, "create_colab_client", lambda *_a, **_kw: (SimpleNamespace(), SimpleNamespace()))
    monkeypatch.setattr(
        server,
        "fetch_raw_ccu_info",
        lambda *_a, **_kw: {
            "currentBalance": None,
            "consumptionRateHourly": None,
            "assignmentsCount": None,
        },
    )
    brief = server._fetch_single_account_brief(
        {"id": aid, "email": aid, "label": "Free"}, force_refresh=True
    )
    assert brief["authenticated"] is True
    assert brief["balance"] is None
    assert brief["rate_hourly"] == 0.0
    assert brief["assignments_count"] == 0
    assert brief["error"] is None

    # _collect_colab_cloud also safely parses explicit JSON null values
    settings.save_settings({"active_account": aid, "accounts": {aid: {"id": aid, "email": aid}}})
    monkeypatch.setattr(server, "list_assignments_with_retry", lambda *_a, **_kw: [])
    cloud, _notice, _aid = server._collect_colab_cloud(account=aid)
    assert cloud["authenticated"] is True
    assert cloud["error"] is None
    assert cloud["usage"] == {
        "balance": None,
        "rate_hourly": 0.0,
        "assignments_count": 0,
        "estimated_hours_remaining": None,
    }


# ---------------------------------------------------------------------------
# 2. [P1-8] poll_vm_warnings uses non-executing Contents API; no_history skips last_execution
# ---------------------------------------------------------------------------
def test_p1_8_poll_vm_warnings_uses_contents_api_and_no_history_preserves_last_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    aid = "wd8@example.com"
    settings.save_settings(
        {
            "active_account": aid,
            "accounts": {aid: {"id": aid, "email": aid}},
            "watchdog_policies": {
                "ep-warn": {
                    "endpoint": "ep-warn",
                    "session": "gpu-warn",
                    "account_id": aid,
                    "enabled": True,
                    "idle_stop_minutes": 15,
                },
                "ep-404": {
                    "endpoint": "ep-404",
                    "session": "gpu-404",
                    "account_id": aid,
                    "enabled": True,
                    "idle_stop_minutes": 15,
                },
            },
        }
    )

    exec_calls: list[str] = []
    http_urls: list[str] = []

    class _FakeResp:
        def __init__(self, status_code: int, payload: Any = None) -> None:
            self.status_code = status_code
            self.ok = 200 <= status_code < 300
            self._payload = payload

        def json(self) -> Any:
            return self._payload

    class _FakeSess:
        def get(self, url: str, headers: Any = None, params: Any = None, timeout: Any = None) -> _FakeResp:
            http_urls.append(url)
            assert "/api/contents/tmp/colabhub_watchdog/warning.json" in url
            assert headers and headers.get("X-Colab-Runtime-Proxy-Token") == "tok-secret"
            if "vm-warn" in url:
                return _FakeResp(
                    200,
                    {
                        "type": "file",
                        "format": "text",
                        "content": json.dumps({"reason": "idle_timeout_15m", "shutdown_at": time.time() + 45}),
                    },
                )
            return _FakeResp(404)

        def close(self) -> None:
            pass

    monkeypatch.setattr(auth_adapter, "create_proxied_session", lambda: _FakeSess())

    class _RealLikeEngine:
        def resolve_or_create_session(self, session: str = "", **_kw: Any):
            if session == "ep-warn":
                return (
                    SessionState(
                        name="gpu-warn",
                        token="tok-secret",
                        url="https://vm-warn.colab.dev",
                        endpoint="ep-warn",
                    ),
                    False,
                )
            return (
                SessionState(
                    name="gpu-404",
                    token="tok-secret",
                    url="https://vm-404.colab.dev",
                    endpoint="ep-404",
                ),
                False,
            )

        def _execute_on_session(self, s: Any, code: str, **_kw: Any):
            exec_calls.append(s.endpoint)
            raise AssertionError("poll_vm_warnings must NOT execute code on kernel when proxy URL+token exist")

    wd = watchdog.WatchdogManager(_RealLikeEngine(), notify_fn=lambda _t, _b: None)
    assignments = [
        {"endpoint": "ep-warn", "kernel_status": "idle"},
        {"endpoint": "ep-404", "kernel_status": "ready"},
    ]
    found = wd.poll_vm_warnings(assignments, account_id=aid)
    assert exec_calls == []
    assert len(http_urls) == 2
    assert set(found.keys()) == {"ep-warn"}
    assert found["ep-warn"]["reason"] == "idle_timeout_15m"
    assert assignments[0]["vm_warning"]["reason"] == "idle_timeout_15m"
    assert "vm_warning" not in assignments[1]

    # KernelExecutorMixin._execute_on_session(no_history=True) must NOT overwrite s.last_execution
    orig_ts = ("user_script.py", None, "2027-01-01T00:00:00+00:00")
    s_obj = SessionState(
        name="gpu-1",
        token="tok",
        url="https://vm-1.colab.dev",
        endpoint="ep-exec-1",
        kernel_id="k-1",
        session_id="s-1",
        last_execution=orig_ts,
    )

    class _FakeStore:
        def __init__(self) -> None:
            self.saved = s_obj

        def get(self, _name: str) -> SessionState:
            return self.saved

        def add(self, sess: SessionState) -> None:
            self.saved = sess

    fake_store = _FakeStore()

    class _FakeRT:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def execute_code(self, _code: str, **_kw: Any) -> list[dict[str, Any]]:
            return [{"output_type": "stream", "text": "ok"}]

        def stop(self, shutdown_kernel: bool = False) -> None:
            pass

    monkeypatch.setattr(kernel_executor, "ColabRuntime", _FakeRT)
    monkeypatch.setattr(kernel_executor, "execute_no_history", lambda _rt, _c, **_kw: [{"output_type": "stream", "text": "ok"}])
    monkeypatch.setattr(kernel_executor, "sync_process_proxy_env", lambda: None)

    class _DummyExec(kernel_executor.KernelExecutorMixin):
        def _resolve_account_scope(self, account: str = "") -> str:
            return aid

        def _state_store(self, _aid: str) -> _FakeStore:
            return fake_store

        def _refresh_session_token_if_needed(self, s: SessionState, **_kw: Any) -> SessionState:
            return s

    ex = _DummyExec()
    ex._execute_on_session(s_obj, "print(1)", label="sys-probe", no_history=True)
    assert fake_store.saved.last_execution == orig_ts

    ex._execute_on_session(s_obj, "print(2)", label="train.py", no_history=False)
    assert fake_store.saved.last_execution is not None
    assert fake_store.saved.last_execution[0] == "train.py"


# ---------------------------------------------------------------------------
# 3. [P1-9] Cross-account GPU lease enforcement on colab_job(stop) & stop_job()
# ---------------------------------------------------------------------------
def test_p1_9_detached_job_stop_enforces_gpu_lease_across_accounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.save_settings(
        {
            "active_account": "active@example.com",
            "accounts": {
                "active@example.com": {"id": "active@example.com", "email": "active@example.com"},
                "other@example.com": {"id": "other@example.com", "email": "other@example.com"},
            },
        }
    )
    lease_mgr = gpu_leases.GpuLeaseManager()
    lease_mgr.acquire_lease("ep-other-gpu", owner="alice", ttl_minutes=60, account_id="other@example.com")

    killed_jobs: list[str] = []

    class _FakeEng:
        _gpu_lease_manager = lease_mgr

        def resolve_or_create_session(self, session: str = "", **_kw: Any):
            return (
                SessionState(
                    name="other-a100",
                    token="t",
                    url="https://rt",
                    endpoint="ep-other-gpu",
                ),
                False,
            )

        def _execute_on_session(self, _s: Any, _code: str, label: str = "", **_kw: Any):
            killed_jobs.append(label)
            return [{"output_type": "stream", "text": '__COLABHUB_JOB_STOP__={"killed":true}\n'}]

    mgr = detached_jobs.DetachedJobManager(_FakeEng())
    mgr._upsert_job(
        {
            "job_id": "job-cross1",
            "label": "finetune",
            "kind": "python",
            "session": "other-a100",
            "endpoint": "ep-other-gpu",
            "hardware": "A100",
            "account_id": "other@example.com",
            "status": "running",
        }
    )

    # Direct DetachedJobManager.stop_job() rejects non-owner even when account=""
    with pytest.raises(RuntimeError, match="alice"):
        mgr.stop_job("job-cross1", owner="bob")
    assert killed_jobs == []

    # MCP tool colab_job(action="stop") with account="" (active account != job's account) MUST reject bob!
    monkeypatch.setattr(server, "detached_job_manager", mgr)
    monkeypatch.setattr(server, "gpu_lease_manager", lease_mgr)
    monkeypatch.setattr(server, "_collect_snapshot", lambda *a, **kw: {"ok": True})

    res_deny = asyncio.run(server.colab_job(action="stop", job_id="job-cross1", account="", owner="bob"))
    assert res_deny.is_error is True
    assert killed_jobs == []

    # Lease owner alice succeeds
    res_ok = asyncio.run(server.colab_job(action="stop", job_id="job-cross1", account="", owner="alice"))
    assert not res_ok.is_error
    assert len(killed_jobs) == 1

    # force=True also succeeds
    mgr._upsert_job(
        {
            "job_id": "job-cross2",
            "label": "eval",
            "kind": "python",
            "session": "other-a100",
            "endpoint": "ep-other-gpu",
            "hardware": "A100",
            "account_id": "other@example.com",
            "status": "running",
        }
    )
    res_force = mgr.stop_job("job-cross2", owner="bob", force=True)
    assert res_force["ok"] is True


# ---------------------------------------------------------------------------
# 4. [P1-10] auto_stop_on_complete skips runtime.unassign() when sibling job or busy kernel exists
# ---------------------------------------------------------------------------
def test_p1_10_auto_stop_on_complete_checks_sibling_jobs_and_busy_kernels(
    tmp_path: Path,
) -> None:
    compile(detached_jobs._VM_JOB_RUNNER_SCRIPT, "runner.py", "exec")

    jobs_root = tmp_path / "colabhub_jobs"
    jobs_root.mkdir()

    # Create a fake python wrapper that records whether runtime.unassign() was invoked
    marker_file = tmp_path / "unassign_called"
    site_dir = tmp_path / "fake_site"
    (site_dir / "google" / "colab").mkdir(parents=True)
    (site_dir / "google" / "__init__.py").write_text("", encoding="utf-8")
    (site_dir / "google" / "colab" / "__init__.py").write_text("", encoding="utf-8")
    (site_dir / "google" / "colab" / "runtime.py").write_text(
        f"from pathlib import Path\ndef unassign():\n    Path({str(marker_file)!r}).write_text('YES')\n",
        encoding="utf-8",
    )

    def _run_runner(job_name: str, extra_env: dict[str, str] | None = None) -> tuple[Path, bool]:
        marker_file.unlink(missing_ok=True)
        jdir = jobs_root / job_name
        jdir.mkdir(exist_ok=True)
        runner_py = jdir / "runner.py"
        runner_py.write_text(detached_jobs._VM_JOB_RUNNER_SCRIPT, encoding="utf-8")
        (jdir / "payload.py").write_text("print('job done')\n", encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONPATH"] = str(site_dir) + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        if extra_env:
            env.update(extra_env)
        subprocess.run(
            [sys.executable, str(runner_py), str(jdir), "python", "1"],
            env=env,
            check=True,
            timeout=15,
        )
        return jdir, marker_file.exists()

    # Case A: Active sibling job with live PID and NO exit_code -> MUST skip runtime.unassign()
    sib_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        sib_dir = jobs_root / "job-sibling-live"
        sib_dir.mkdir()
        (sib_dir / "pid").write_text(str(sib_proc.pid), encoding="utf-8")

        jdir_a, unassigned_a = _run_runner("job-a")
        assert unassigned_a is False
        log_a = (jdir_a / "output.log").read_text(encoding="utf-8")
        assert "Skipping auto_stop_on_complete" in log_a
        assert "job-sibling-live" in log_a
    finally:
        sib_proc.terminate()
        sib_proc.wait(timeout=5)

    # Mark sibling as finished (exit_code present) -> now runtime.unassign() SHOULD run when no busy kernel
    (jobs_root / "job-sibling-live" / "exit_code").write_text("0", encoding="utf-8")

    # Case B: Busy Jupyter kernel on local port -> test _has_busy_jupyter_kernel logic via helper
    import http.server

    class _BusyHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps([{"id": "k1", "execution_state": "busy"}]).encode("utf-8"))

        def log_message(self, *_a: Any) -> None:
            pass

    srv_http = http.server.HTTPServer(("127.0.0.1", 0), _BusyHandler)
    busy_port = srv_http.server_address[1]
    th = threading.Thread(target=srv_http.serve_forever, daemon=True)
    th.start()
    try:
        jdir_b = jobs_root / "job-b"
        jdir_b.mkdir()
        patched_script = detached_jobs._VM_JOB_RUNNER_SCRIPT.replace(
            "for port in (8080, 9000, 8888):", f"for port in ({busy_port},):"
        )
        (jdir_b / "runner.py").write_text(patched_script, encoding="utf-8")
        (jdir_b / "payload.py").write_text("print('job b done')\n", encoding="utf-8")
        marker_file.unlink(missing_ok=True)
        env = dict(os.environ)
        env["PYTHONPATH"] = str(site_dir)
        subprocess.run(
            [sys.executable, str(jdir_b / "runner.py"), str(jdir_b), "python", "1"],
            env=env,
            check=True,
            timeout=15,
        )
        assert marker_file.exists() is False
        assert "busy Jupyter kernel" in (jdir_b / "output.log").read_text(encoding="utf-8")
    finally:
        srv_http.shutdown()
        srv_http.server_close()

    # Case C: No live sibling jobs & no busy kernel -> runtime.unassign() executes!
    # Remove job-a/job-b exit_code? They already have exit_code files!
    jdir_c, unassigned_c = _run_runner("job-c")
    assert unassigned_c is True


# ---------------------------------------------------------------------------
# 5. [P1-11] configure() persists per-runtime Keep Plan overrides even when timers/cap == 0
# ---------------------------------------------------------------------------
def test_p1_11_configure_persists_keep_plan_only_policy() -> None:
    aid = "kp@example.com"
    settings.save_settings({"active_account": aid, "accounts": {aid: {"id": aid, "email": aid}}})
    deployed: list[str] = []

    class _FakeEng:
        def resolve_or_create_session(self, session: str = "", **_kw: Any):
            return SessionState(name="gpu-kp", token="t", url="https://rt", endpoint="ep-kp"), False

        def _execute_on_session(self, s: Any, _code: str, label: str = "", **_kw: Any):
            deployed.append(label)
            return [{"output_type": "stream", "text": '__COLABHUB_WD__={"ok":true,"enabled":false,"pid":null}\n'}]

    wd = watchdog.WatchdogManager(_FakeEng(), notify_fn=lambda _t, _b: None)
    res = wd.configure(
        session="gpu-kp",
        account=aid,
        keep_paths="/content/exp1/best.pt",
        keep_dest_dir="/content/drive/MyDrive/my_custom_keep",
        keep_local_dir="/tmp/local_bak",
    )
    assert res["ok"] is True
    assert deployed == []  # enabled=False -> no VM watchdog daemon needlessly deployed
    saved = settings.load_settings().get("watchdog_policies", {}).get("ep-kp")
    assert isinstance(saved, dict)
    assert saved["enabled"] is False
    assert saved["keep_paths"] == ["/content/exp1/best.pt"]
    assert saved["keep_dest_dir"] == "/content/drive/MyDrive/my_custom_keep"
    assert saved["keep_local_dir"] == "/tmp/local_bak"
    assert "ep-kp" in wd.get_status(account_id=aid)["policies"]

    # Clearing all keep overrides removes the policy cleanly
    wd.configure(
        session="gpu-kp",
        account=aid,
        keep_paths="",
        keep_dest_dir="",
        keep_local_dir="",
    )
    assert "ep-kp" not in settings.load_settings().get("watchdog_policies", {})


# ---------------------------------------------------------------------------
# 6. [P1-12] VM watchdog aborts idle_timeout_* shutdown when VM becomes busy during 60s grace
# ---------------------------------------------------------------------------
def test_p1_12_vm_watchdog_aborts_idle_grace_when_vm_becomes_active(tmp_path: Path) -> None:
    compile(watchdog.VM_WATCHDOG_SCRIPT, "vm_watchdog.py", "exec")
    ns: dict[str, Any] = {"__name__": "vm_wd_p1_12"}
    exec(watchdog.VM_WATCHDOG_SCRIPT, ns)
    ns["BASE_DIR"] = tmp_path
    ns["STATE_PATH"] = tmp_path / "state.json"
    ns["LOG_PATH"] = tmp_path / "watchdog.log"
    ns["PID_PATH"] = tmp_path / "pid"

    state = {"enabled": True, "idle_stop_minutes": 15, "gpu_idle_threshold_pct": 10, "cancel_seq": 0}
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")

    gpu_util = {"val": 0}
    job_active = {"val": False}
    kernel_busy = {"val": False}

    ns["has_active_detached_job"] = lambda _now: job_active["val"]
    ns["max_gpu_utilization"] = lambda: gpu_util["val"]
    ns["has_busy_jupyter_kernel"] = lambda: kernel_busy["val"]

    # Initially idle -> not cancelled
    assert ns["_check_shutdown_cancelled"]("idle_timeout_15m", 0) is False

    # Case 1: GPU becomes busy during grace period -> wait_pre_shutdown_grace aborts & unlinks warning.json
    def _sleep_activate_gpu(_sec: float) -> None:
        assert (tmp_path / "warning.json").is_file()
        gpu_util["val"] = 45

    ns["time"] = types.SimpleNamespace(time=time.time, sleep=_sleep_activate_gpu)
    proceed = ns["wait_pre_shutdown_grace"]("idle_timeout_15m", state, grace_sec=30)
    assert proceed is False
    assert not (tmp_path / "warning.json").exists()

    # Case 2: Detached job starts during grace -> aborted
    gpu_util["val"] = 0
    job_active["val"] = True
    assert ns["_check_shutdown_cancelled"]("idle_timeout_15m", 0) is True

    # Case 3: Jupyter kernel becomes busy during grace -> aborted
    job_active["val"] = False
    kernel_busy["val"] = True
    assert ns["_check_shutdown_cancelled"]("idle_timeout_15m", 0) is True


# ---------------------------------------------------------------------------
# 7. [P1-13] Read-only directory download / Keep Plan backup bypasses foreign GPU lease
# ---------------------------------------------------------------------------
def test_p1_13_download_directory_passes_force_true_to_bypass_foreign_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lease_mgr = gpu_leases.GpuLeaseManager()
    lease_mgr.acquire_lease("ep-leased", owner="alice", ttl_minutes=60)

    remote_dir = tmp_path / "remote_ckpt"
    remote_dir.mkdir()
    (remote_dir / "weights.bin").write_bytes(b"ckpt-data")

    class _FakeContents:
        def __init__(self, _s: Any) -> None:
            pass

        def _request(self, _method: str, _path: str, **_kw: Any) -> dict[str, Any]:
            return {"type": "directory", "size": 0}

        def download(self, remote_path: str, local_path: str) -> None:
            rel = remote_path.removeprefix("content/")
            Path(local_path).write_bytes((tmp_path / rel).read_bytes())

        def rm(self, remote_path: str) -> None:
            rel = remote_path.removeprefix("content/")
            (tmp_path / rel).unlink(missing_ok=True)

    captured_force: list[bool] = []

    class _EngineWithLease(file_transfer.FileTransferMixin, kernel_executor.KernelExecutorMixin):
        _gpu_lease_manager = lease_mgr

        def _get_data_dir(self) -> Path:
            return tmp_path

        def resolve_or_create_session(self, **_kw: Any):
            return SessionState(name="gpu-a100", token="t", url="https://rt", endpoint="ep-leased"), False

        def _refresh_session_token_if_needed(self, s: Any, **_kw: Any):
            return s

        def _execute_on_session(self, _s: Any, code: str, **_kw: Any):
            patched = code.replace("'/content/ckpt'", repr(str(remote_dir))).replace(
                "'/content/", repr(str(tmp_path) + "/")[:-1]
            )
            exec(patched, {})
            return [{"output_type": "stream", "text": "Zipped\n"}]

    orig_run_code = _EngineWithLease.run_code

    def _spy_run_code(self: Any, *a: Any, **kw: Any) -> dict[str, Any]:
        captured_force.append(bool(kw.get("force", False)))
        return orig_run_code(self, *a, **kw)

    monkeypatch.setattr(_EngineWithLease, "run_code", _spy_run_code)
    monkeypatch.setattr(file_transfer, "ContentsClient", _FakeContents)
    monkeypatch.setattr(file_transfer, "sync_process_proxy_env", lambda: None)

    out_dir = tmp_path / "local_pull"
    res = _EngineWithLease().download_file("/content/ckpt", str(out_dir), session="gpu-a100", use_rsync=False)
    assert res["ok"] is True
    assert captured_force == [True]
    assert (out_dir / "weights.bin").read_bytes() == b"ckpt-data"


# ---------------------------------------------------------------------------
# 8. [P1-14] Runtime name traversal validation & output image path confinement
# ---------------------------------------------------------------------------
def test_p1_14_runtime_name_and_output_image_path_traversal_blocked(tmp_path: Path) -> None:
    class _DummyMgr(runtime_manager.RuntimeManagerMixin):
        def _resolve_account_scope(self, account: str = "") -> str:
            return "u@example.com"

        def _require_client(self, **_kw: Any):
            raise AssertionError("Should reject invalid name before touching client")

        def _state_store(self, _aid: Any = None):
            return SimpleNamespace(get=lambda _n: None, add=lambda _s: None)

    rm = _DummyMgr()
    for bad_name in ("/tmp/pwn", "../../escape", "a/b", "a\\b", "..", "."):
        with pytest.raises(ValueError, match="路径分隔符"):
            rm.create_runtime(accelerator="CPU", name=bad_name, client=SimpleNamespace())

    fake_asg = ListedAssignment(
        endpoint="m-s-abc123",
        variant=0,
        accelerator=Accelerator.NONE,
        machineShape=0,
        runtimeProxyInfo=RuntimeProxyInfo(url="https://rt", token="tok", tokenExpiresInSeconds=3600),
    )
    for bad_pref in ("/tmp/pwn", "../escape", "dir/sub", "dir\\sub"):
        with pytest.raises(ValueError, match="路径分隔符"):
            rm._adopt_assignment(fake_asg, preferred_name=bad_pref, account_id="u@example.com")

    # _extract_outputs confines even legacy unsafe session_name strictly under <data_dir>/outputs
    class _DummyExec(kernel_executor.KernelExecutorMixin):
        def _get_data_dir(self) -> Path:
            return tmp_path

    png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii")
    outside_target = tmp_path / "escaped"
    res = _DummyExec()._extract_outputs(
        [{"output_type": "display_data", "data": {"image/png": png_b64}}],
        session_name=f"../../{outside_target.name}",
    )
    assert res["ok"] is True
    assert len(res["images"]) == 1
    saved_path = Path(res["images"][0]).resolve()
    outputs_root = (tmp_path / "outputs").resolve()
    assert saved_path.is_relative_to(outputs_root)
    assert not outside_target.exists()


# ---------------------------------------------------------------------------
# 9. [P1-15] _compose_snapshot_from_cached_cloud overlays fresh per-assignment a["watchdog"]
# ---------------------------------------------------------------------------
def test_p1_15_cached_snapshot_overlays_fresh_assignment_watchdog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    aid = "wd15@example.com"
    settings.save_settings({"active_account": aid, "accounts": {aid: {"id": aid, "email": aid}}})

    class _FakeEng:
        def resolve_or_create_session(self, session: str = "", **_kw: Any):
            return SessionState(name="a100-1", token="t", url="https://rt", endpoint="ep-15"), False

        def _execute_on_session(self, *_a: Any, **_kw: Any):
            return [{"output_type": "stream", "text": '__COLABHUB_WD__={"ok":true,"enabled":true,"pid":9}\n'}]

    wd = watchdog.WatchdogManager(_FakeEng(), notify_fn=lambda _t, _b: None)
    monkeypatch.setattr(server, "watchdog_manager", wd)

    cached_cloud = {
        "authenticated": True,
        "account_id": aid,
        "email": aid,
        "usage": {"balance": 100.0, "rate_hourly": 5.0, "assignments_count": 1},
        "assignments": [
            {
                "endpoint": "ep-15",
                "name": "a100-1",
                "hardware": "A100",
                "shape": "Standard",
                "watchdog": {
                    "enabled": True,
                    "max_runtime_minutes": 10,
                    "remaining_minutes": 1,
                    "warning_countdown_sec": 30,
                    "warning_reason": "stale warning",
                    "session_spent_cu": 1.25,
                },
            }
        ],
    }

    # 1. Configure new 120m policy -> cached snapshot reflects 120m and clears stale warning
    wd.configure(session="ep-15", account=aid, max_runtime_minutes=120)
    snap1 = server._compose_snapshot_from_cached_cloud(cached_cloud, {}, viewed_aid=aid)
    a_wd1 = snap1["cloud"]["assignments"][0]["watchdog"]
    assert a_wd1 is not None
    assert a_wd1["max_runtime_minutes"] == 120
    assert "warning_countdown_sec" not in a_wd1
    assert a_wd1["session_spent_cu"] == 1.25

    # 2. Disable watchdog -> cached snapshot clears stale a["watchdog"] to None
    wd.disable(session="ep-15", account=aid)
    snap2 = server._compose_snapshot_from_cached_cloud(cached_cloud, {}, viewed_aid=aid)
    assert snap2["cloud"]["assignments"][0]["watchdog"] is None


# ---------------------------------------------------------------------------
# 10. [P1-16] Live telemetry kernel_status merged in _collect_colab_cloud & lightweight usage poll
# ---------------------------------------------------------------------------
def test_p1_16_live_telemetry_kernel_status_merged_into_cloud_and_lightweight_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    aid = "busy@example.com"
    settings.save_settings({"active_account": aid, "accounts": {aid: {"id": aid, "email": aid}}})
    auth_adapter._write_account_token(aid, '{"token":"t"}')
    fake_creds = SimpleNamespace(token="ya29.fake", valid=True)
    asg = ListedAssignment(
        endpoint="ep-ext-busy",
        variant=1,
        accelerator=Accelerator.L4,
        machineShape=0,
        runtimeProxyInfo=RuntimeProxyInfo(
            url="https://vm-ext-busy.colab.dev", token="tok", tokenExpiresInSeconds=3600
        ),
    )

    monkeypatch.setattr(server, "load_credentials_for_account", lambda account="": (fake_creds, None, aid))
    monkeypatch.setattr(server, "create_colab_client", lambda *_a, **_kw: (SimpleNamespace(), SimpleNamespace()))
    monkeypatch.setattr(
        server,
        "fetch_raw_ccu_info",
        lambda *_a, **_kw: {"currentBalance": 100.0, "consumptionRateHourly": 2.0, "assignmentsCount": 1},
    )
    monkeypatch.setattr(server, "list_assignments_with_retry", lambda *_a, **_kw: [asg])
    monkeypatch.setattr(
        server,
        "fetch_jupyter_telemetry",
        lambda *_a, **_kw: {"kernel_status": "busy", "jupyter_status": {"started": "2027-01-01T00:00:00Z"}},
    )

    cloud, _n, _aid = server._collect_colab_cloud(account=aid)
    assert len(cloud["assignments"]) == 1
    assert cloud["assignments"][0]["kernel_status"] == "busy"

    # Also verify _run_lightweight_usage_poll_once consults cached telemetry when live fetch lacks kernel_status
    recorded_items: list[dict[str, Any]] = []
    monkeypatch.setattr(server, "is_daemon_alive_and_fresh", lambda: False)
    monkeypatch.setattr(server, "has_account_token", lambda _a: True)
    monkeypatch.setattr(server, "fetch_jupyter_telemetry", lambda *_a, **_kw: {"jupyter_status": {}})
    monkeypatch.setattr(
        server,
        "get_cached_jupyter_telemetry_with_age",
        lambda _u: ({"kernel_status": "busy"}, 5.0),
    )
    monkeypatch.setattr(
        server.ledger_manager,
        "record_heartbeat",
        lambda items, *_a, **_kw: recorded_items.extend(items),
    )

    server._run_lightweight_usage_poll_once(force=True)
    assert len(recorded_items) == 1
    assert recorded_items[0]["kernel_status"] == "busy"


# ---------------------------------------------------------------------------
# 11. [P1-17] CuLedgerManager.get_summary() acquires file_lock across multi-file read
# ---------------------------------------------------------------------------
def test_p1_17_cu_ledger_get_summary_acquires_file_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = cu_ledger.CuLedgerManager()
    lock_events: list[str] = []

    @contextlib.contextmanager
    def _spy_file_lock(path: Path):
        lock_events.append(f"enter:{path.name}")
        try:
            yield
        finally:
            lock_events.append(f"exit:{path.name}")

    orig_load = mgr._load
    orig_read_idx = mgr._read_index
    inside_lock = {"active": False}

    @contextlib.contextmanager
    def _tracking_file_lock(path: Path):
        inside_lock["active"] = True
        with _spy_file_lock(path):
            try:
                yield
            finally:
                inside_lock["active"] = False

    def _assert_locked_load() -> dict[str, Any]:
        assert inside_lock["active"] is True, "_load must execute under file_lock in get_summary()"
        return orig_load()

    def _assert_locked_idx() -> dict[str, Any]:
        assert inside_lock["active"] is True, "_read_index must execute under file_lock in get_summary()"
        return orig_read_idx()

    monkeypatch.setattr(cu_ledger, "file_lock", _tracking_file_lock)
    monkeypatch.setattr(mgr, "_load", _assert_locked_load)
    monkeypatch.setattr(mgr, "_read_index", _assert_locked_idx)

    summary = mgr.get_summary(days=7, account_id="u@example.com")
    assert summary["today_cu"] == 0.0
    assert any(ev.startswith("enter:.cu_ledger.lock") for ev in lock_events)
    assert any(ev.startswith("exit:.cu_ledger.lock") for ev in lock_events)


# ---------------------------------------------------------------------------
# 12. [P1-18] record_session_start marks existing same-scope siblings had_concurrent_siblings=True
# ---------------------------------------------------------------------------
def test_p1_18_record_session_start_marks_existing_siblings_concurrent() -> None:
    mgr = cu_ledger.CuLedgerManager()
    t0 = 1_800_000_000.0
    # Start long-running runtime A on account1, plus runtime C on account2
    mgr.record_session_start(
        "ep-a",
        session="a-l4",
        account_id="acc1@example.com",
        hardware="L4",
        rate_hourly=2.0,
        balance_val=100.0,
        started_ts=t0,
    )
    mgr.record_session_start(
        "ep-c",
        session="c-t4",
        account_id="acc2@example.com",
        hardware="T4",
        rate_hourly=1.0,
        balance_val=50.0,
        started_ts=t0,
    )
    assert mgr._load()["active"]["ep-a"]["had_concurrent_siblings"] is False

    # Start short-lived high-cost runtime B on account1 -> MUST mark ep-a concurrent (NOT ep-c!)
    mgr.record_session_start(
        "ep-b",
        session="b-a100",
        account_id="acc1@example.com",
        hardware="A100",
        rate_hourly=12.0,
        balance_val=100.0,
        started_ts=t0 + 60,
    )
    active = mgr._load()["active"]
    assert active["ep-a"]["had_concurrent_siblings"] is True
    assert active["ep-b"]["had_concurrent_siblings"] is True
    assert active["ep-c"]["had_concurrent_siblings"] is False

    # Close B after 10 min (burns ~2 CU), then close A after 30 min (balance dropped by 10 CU total).
    # Because ep-a has had_concurrent_siblings=True, A must NOT absorb the entire 10 CU balance drop!
    mgr.close_runtime("ep-b", account_id="acc1@example.com", balance_val=97.0, now_ts=t0 + 660)
    closed_a = mgr.close_runtime("ep-a", account_id="acc1@example.com", balance_val=90.0, now_ts=t0 + 1800)
    assert closed_a is not None
    assert closed_a["actual_drop_cu"] is None
    assert closed_a["spent_cu"] == pytest.approx(1.0, abs=0.05)  # 0.5h * 2.0/hr, NOT 10.0 CU!


# ---------------------------------------------------------------------------
# 13. [P1-19] sign_out cleans watchdog_runtime.json; expired/orphan warnings never lock 15s polling
# ---------------------------------------------------------------------------
def test_p1_19_sign_out_clears_watchdog_state_and_prunes_expired_or_orphan_warnings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a1 = "gone@example.com"
    a2 = "stay@example.com"
    settings.save_settings(
        {
            "active_account": a1,
            "accounts": {
                a1: {"id": a1, "email": a1},
                a2: {"id": a2, "email": a2},
            },
            "watchdog_policies": {
                "ep-gone": {"endpoint": "ep-gone", "account_id": a1, "enabled": True},
            },
        }
    )
    now = time.time()
    rt_path = settings.get_data_dir() / "watchdog_runtime.json"
    settings.atomic_write_json(
        rt_path,
        {
            "version": 1,
            "runtime_baselines": {
                "ep-gone": {"account_id": a1, "started_ts": now - 60},
                "ep-stay": {"account_id": a2, "started_ts": now - 60},
            },
            "tripped_endpoints": {
                "ep-gone": {"scope": a1, "tripped_at": now},
                "ep-stay": {"scope": a2, "tripped_at": now},
            },
            "pending_warnings": {
                "ep-gone": {
                    "endpoint": "ep-gone",
                    "session": "s-gone",
                    "account_id": a1,
                    "shutdown_at": now + 45.0,
                    "reason": "deadline",
                },
            },
            "snooze_quiet_until": {"ep-gone": now + 1800.0, "ep-stay": now + 1800.0},
        },
    )

    wd = watchdog.WatchdogManager(SimpleNamespace(), notify_fn=lambda _t, _b: None)
    assert wd.has_urgent_pending(now_ts=now) is True
    assert keepalive._has_urgent_watchdog_pending() is True

    # Standalone auth_adapter.sign_out(a1) cleans a1 entries from watchdog_runtime.json while preserving a2
    removed_id, next_id = auth_adapter.sign_out(a1)
    assert removed_id == a1
    assert next_id == a2
    disk_rt = json.loads(rt_path.read_text(encoding="utf-8"))
    assert "ep-gone" not in disk_rt["pending_warnings"]
    assert "ep-gone" not in disk_rt["runtime_baselines"]
    assert "ep-gone" not in disk_rt["tripped_endpoints"]
    assert "ep-gone" not in disk_rt["snooze_quiet_until"]
    assert "ep-stay" in disk_rt["runtime_baselines"]
    assert "ep-stay" in disk_rt["snooze_quiet_until"]
    assert wd.has_urgent_pending(now_ts=now) is False
    assert keepalive._has_urgent_watchdog_pending() is False

    # Also test server.app_auth(sign_out) invokes watchdog_manager.clear_for_account
    cleared_accts: list[str] = []
    monkeypatch.setattr(server, "sign_out", lambda _a="": (a2, None))
    monkeypatch.setattr(server.watchdog_manager, "clear_for_account", lambda aid: cleared_accts.append(aid))
    monkeypatch.setattr(server, "_collect_snapshot", lambda *a, **kw: {"ok": True, "cloud": {"authenticated": False}})
    asyncio.run(server.app_auth(action="sign_out", account=a2))
    assert cleared_accts == [a2]

    # Expired (>180s past shutdown_at) & unregistered-account warnings are ignored & pruned
    settings.save_settings({"active_account": a2, "accounts": {a2: {"id": a2, "email": a2}}})
    settings.atomic_write_json(
        rt_path,
        {
            "version": 1,
            "runtime_baselines": {},
            "tripped_endpoints": {},
            "pending_warnings": {
                "ep-expired": {
                    "endpoint": "ep-expired",
                    "session": "s-exp",
                    "account_id": a2,
                    "shutdown_at": now - 300.0,
                    "reason": "old",
                },
                "ep-orphan": {
                    "endpoint": "ep-orphan",
                    "session": "s-orp",
                    "account_id": "ghost@example.com",
                    "shutdown_at": now + 30.0,
                    "reason": "ghost",
                },
            },
            "snooze_quiet_until": {},
        },
    )
    assert keepalive._has_urgent_watchdog_pending() is False
    assert wd.has_urgent_pending(now_ts=now) is False
    pruned_rt = json.loads(rt_path.read_text(encoding="utf-8"))
    assert pruned_rt["pending_warnings"] == {}


# ---------------------------------------------------------------------------
# 14. [P2-8] WatchdogManager.extend() inherits default Keep Plan preferences
# ---------------------------------------------------------------------------
def test_p2_8_extend_inherits_default_keep_plan_preferences() -> None:
    aid = "ext@example.com"
    settings.save_settings(
        {
            "active_account": aid,
            "accounts": {aid: {"id": aid, "email": aid}},
            "default_keep_paths": "/content/checkpoints, /content/logs",
            "default_keep_dest_dir": "/content/drive/MyDrive/my_keep",
            "default_keep_local_dir": "/tmp/my_local_pull",
        }
    )

    class _FakeEng:
        def resolve_or_create_session(self, session: str = "", **_kw: Any):
            return SessionState(name="gpu-ext", token="t", url="https://rt", endpoint="ep-ext"), False

        def _execute_on_session(self, *_a: Any, **_kw: Any):
            return [{"output_type": "stream", "text": '__COLABHUB_WD__={"ok":true,"enabled":true,"pid":42}\n'}]

    wd = watchdog.WatchdogManager(_FakeEng(), notify_fn=lambda _t, _b: None)
    res = wd.extend(session="gpu-ext", account=aid, extend_hours=2.0, now_ts=1_800_000_000.0)
    assert res["ok"] is True
    pol = settings.load_settings()["watchdog_policies"]["ep-ext"]
    assert pol["keep_paths"] == ["/content/checkpoints", "/content/logs"]
    assert pol["keep_dest_dir"] == "/content/drive/MyDrive/my_keep"
    assert pol["keep_local_dir"] == "/tmp/my_local_pull"


# ---------------------------------------------------------------------------
# 15. [P2-9] Keep Plan disambiguates colliding basenames across all 3 sync paths
# ---------------------------------------------------------------------------
def test_p2_9_keep_plan_disambiguates_colliding_basenames_all_three_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src1 = tmp_path / "exp1" / "best.pt"
    src2 = tmp_path / "exp2" / "best.pt"
    src1.parent.mkdir(parents=True)
    src2.parent.mkdir(parents=True)
    src1.write_text("MODEL_EXP1", encoding="utf-8")
    src2.write_text("MODEL_EXP2", encoding="utf-8")

    # Path 1: VM_WATCHDOG_SCRIPT.sync_keep_paths
    ns: dict[str, Any] = {"__name__": "vm_wd_p2_9"}
    exec(watchdog.VM_WATCHDOG_SCRIPT, ns)
    ns["BASE_DIR"] = tmp_path / "wd_base"
    ns["BASE_DIR"].mkdir()
    ns["LOG_PATH"] = ns["BASE_DIR"] / "watchdog.log"
    dest1 = tmp_path / "dest_vm"
    synced1 = ns["sync_keep_paths"](
        {"session": "s1", "keep_paths": [str(src1), str(src2)], "keep_dest_dir": str(dest1)}
    )
    assert len(synced1) == 2
    saved_files1 = list(dest1.rglob("best.pt"))
    assert len(saved_files1) == 2
    assert {f.read_text(encoding="utf-8") for f in saved_files1} == {"MODEL_EXP1", "MODEL_EXP2"}

    # Path 2: build_keep_plan_sync_code
    dest2 = tmp_path / "dest_snippet"
    code = watchdog.build_keep_plan_sync_code([str(src1), str(src2)], str(dest2), "s2")
    compile(code, "keep_sync_snippet.py", "exec")
    exec(code, {})
    saved_files2 = list(dest2.rglob("best.pt"))
    assert len(saved_files2) == 2
    assert {f.read_text(encoding="utf-8") for f in saved_files2} == {"MODEL_EXP1", "MODEL_EXP2"}

    # Path 3: WatchdogManager._run_keep_plan_best_effort local pull-back
    dest3 = tmp_path / "dest_local"
    pulls: list[tuple[str, str]] = []

    class _FakePullEng:
        def download_file(self, remote_path: str = "", local_path: str = "", **_kw: Any) -> dict[str, Any]:
            pulls.append((remote_path, local_path))
            target = Path(local_path) / Path(remote_path).name
            target.write_text(f"FROM:{remote_path}", encoding="utf-8")
            return {"ok": True}

    wd = watchdog.WatchdogManager(_FakePullEng(), notify_fn=lambda _t, _b: None)
    synced3 = wd._run_keep_plan_best_effort(
        endpoint="ep-p2-9",
        session_name="s3",
        keep_paths=["/content/exp1/best.pt", "/content/exp2/best.pt"],
        keep_dest_dir="",
        account_id="",
        keep_local_dir=str(dest3),
    )
    assert len(synced3) == 2
    assert len(pulls) == 2
    assert pulls[0][1] != pulls[1][1]  # Distinct target directories!
    saved_files3 = list(dest3.rglob("best.pt"))
    assert len(saved_files3) == 2
    assert {f.read_text(encoding="utf-8") for f in saved_files3} == {
        "FROM:/content/exp1/best.pt",
        "FROM:/content/exp2/best.pt",
    }


# ---------------------------------------------------------------------------
# 16. [P2-10] colab_watchdog(configure) lease guard aligned with watchdog.configure() early return
# ---------------------------------------------------------------------------
def test_p2_10_watchdog_configure_session_plus_balance_floor_aligned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    aid = "p210@example.com"
    settings.save_settings(
        {
            "active_account": aid,
            "accounts": {aid: {"id": aid, "email": aid}},
            "watchdog_policies": {
                "ep-1": {
                    "endpoint": "ep-1",
                    "session": "gpu-1",
                    "account_id": aid,
                    "enabled": True,
                    "max_runtime_minutes": 90,
                }
            },
        }
    )

    class _FailIfResolvedEng:
        def resolve_or_create_session(self, **_kw: Any):
            raise AssertionError("watchdog.configure(balance_floor_cu only) must NOT touch runtime session!")

    wd = watchdog.WatchdogManager(_FailIfResolvedEng(), notify_fn=lambda _t, _b: None)
    res = wd.configure(session="gpu-1", account=aid, balance_floor_cu=20.0)
    assert res["ok"] is True
    assert res["balance_floor_cu"] == 20.0
    # Existing per-runtime policy untouched
    assert settings.load_settings()["watchdog_policies"]["ep-1"]["max_runtime_minutes"] == 90

    # In agent_tools colab_watchdog(configure), passing explicit session triggers _check_lease_for_session
    lease_calls: list[str] = []

    def _spy_lease(sess: str = "", *, owner: str = "", force: bool = False, **_kw: Any):
        lease_calls.append(sess)
        if owner != "alice" and not force:
            raise PermissionError("held by alice")

    monkeypatch.setattr(server, "_check_lease_for_session", _spy_lease)
    monkeypatch.setattr(server, "watchdog_manager", wd)
    monkeypatch.setattr(server, "_collect_snapshot", lambda *a, **kw: {"ok": True})

    res_deny = asyncio.run(
        server.colab_watchdog(action="configure", session="gpu-1", balance_floor_cu=25.0, owner="bob")
    )
    assert res_deny.is_error is True
    assert lease_calls == ["gpu-1"]

    # Global configure (session="" + balance_floor_cu only) still skips lease check
    res_global = asyncio.run(
        server.colab_watchdog(action="configure", session="", balance_floor_cu=25.0, owner="bob")
    )
    assert not res_global.is_error
    assert lease_calls == ["gpu-1"]


# ---------------------------------------------------------------------------
# 17. [P2-11] Ephemeral web disconnect returns trigger_sync=False & deduplicates dying VM
# ---------------------------------------------------------------------------
def test_p2_11_web_disconnect_ephemeral_returns_trigger_sync_false_and_deduplicates_dying_vm() -> None:
    mgr = cu_ledger.CuLedgerManager()
    t0 = 1_800_000_000.0
    aid = "web@example.com"

    r_conn = mgr.handle_web_usage_event(
        {"event": "connected", "tab_id": "t1", "hardware": "L4", "ts": t0},
        account_id=aid,
        now_ts=t0,
    )
    assert r_conn["trigger_sync"] is True

    r_disc = mgr.handle_web_usage_event(
        {"event": "disconnected", "tab_id": "t1", "hardware": "L4", "ts": t0 + 25},
        account_id=aid,
        rate_lookup_fn=lambda _hw: 2.73,
        now_ts=t0 + 25,
    )
    assert r_disc["recorded_ephemeral"] is True
    assert r_disc["trigger_sync"] is False

    # Even if a heartbeat still catches the dying VM briefly and then sees it vanish, no duplicate record!
    mgr.record_heartbeat(
        [{"endpoint": "ep-dying", "name": "ep-dying", "hardware": "L4", "shape": "Standard", "rate_hourly": 2.73}],
        {"balance": 99.0, "rate_hourly": 2.73},
        account_id=aid,
        now_ts=t0 + 27,
    )
    mgr.record_heartbeat([], {"balance": 99.0, "rate_hourly": 0.0}, account_id=aid, now_ts=t0 + 40)

    hist = mgr.query_history(account=aid, hardware="L4", include_active=False)
    assert hist["total_matched"] == 1
    assert hist["entries"][0]["endpoint"].startswith("web-")


# ---------------------------------------------------------------------------
# 18. [P2-12] _scoped_session_timeout avoids self-ref cycle & caps (connect, read) tuple timeouts
# ---------------------------------------------------------------------------
def test_p2_12_scoped_session_timeout_no_cycle_and_caps_tuple_timeout() -> None:
    seen_timeouts: list[Any] = []

    class _ClassSession:
        def request(self, method: str, url: str, *args: Any, **kwargs: Any) -> str:
            seen_timeouts.append(kwargs.get("timeout"))
            return "ok"

    sess = _ClassSession()
    assert "request" not in sess.__dict__

    with auth_adapter._scoped_session_timeout(sess, 5.0):
        sess.request("GET", "https://example.com")
        sess.request("GET", "https://example.com", timeout=30.0)
        sess.request("GET", "https://example.com", timeout=2.0)
        sess.request("GET", "https://example.com", timeout=(30.0, 300.0))
        sess.request("GET", "https://example.com", timeout=(1.5, 60.0))
        sess.request("GET", "https://example.com", timeout=(None, 10.0))

    assert seen_timeouts == [5.0, 5.0, 2.0, (5.0, 5.0), (1.5, 5.0), (5.0, 5.0)]
    # Crucial: instance __dict__ must NOT contain 'request' (no reference cycle!)
    assert "request" not in sess.__dict__
    wref = weakref.ref(sess)
    del sess
    gc.collect()
    assert wref() is None

    # Also verify pre-existing instance attribute IS preserved
    custom_fn = lambda m, u, *a, **kw: ("custom", kw.get("timeout"))
    inst = SimpleNamespace(request=custom_fn)
    with auth_adapter._scoped_session_timeout(inst, 4.0):
        assert inst.request("GET", "https://x", timeout=(10.0, 20.0)) == ("custom", (4.0, 4.0))
    assert inst.__dict__["request"] is custom_fn


# ---------------------------------------------------------------------------
# 19. [P2-13] cleanup_blank_notebooks filters trashed items BEFORE slicing [:20]
# ---------------------------------------------------------------------------
def test_p2_13_cleanup_blank_notebooks_filters_trashed_before_slicing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 30 blank candidates: first 15 failed (trashed=False), last 15 succeeded (trashed=True)
    blanks = [
        {"id": f"f{i}", "name": f"Untitled{i}.ipynb", "cell_count": 0, "trashed": i >= 15}
        for i in range(30)
    ]
    failed = [
        {"id": f"f{i}", "name": f"Untitled{i}.ipynb", "error": "403"}
        for i in range(15)
    ]

    monkeypatch.setattr(
        server,
        "cleanup_blank_notebooks",
        lambda **_kw: {
            "ok": True,
            "dry_run": False,
            "message": "已移入回收站 15 个，失败 15 个",
            "blank_files": blanks,
            "skipped_files": [],
            "failed_files": failed,
        },
    )

    res = asyncio.run(server.colab_drive(action="cleanup_blank_notebooks", dry_run=False))
    text = res.content[0].text
    # All 15 trashed files (Untitled15..Untitled29) MUST appear, and NO bogus "等共 30 个"!
    assert "Untitled15.ipynb" in text
    assert "Untitled29.ipynb" in text
    assert "Untitled0.ipynb (0 cell)" not in text
    assert "等共 30 个" not in text

    # When 25 trashed + 5 failed, shows first 20 trashed and prints "等共 25 个" (NOT 30!)
    blanks2 = [
        {"id": f"g{i}", "name": f"Untitled{i}.ipynb", "cell_count": 0, "trashed": i >= 5}
        for i in range(30)
    ]
    monkeypatch.setattr(
        server,
        "cleanup_blank_notebooks",
        lambda **_kw: {
            "ok": True,
            "dry_run": False,
            "message": "已移入回收站 25 个，失败 5 个",
            "blank_files": blanks2,
            "skipped_files": [],
            "failed_files": [],
        },
    )
    res2 = asyncio.run(server.colab_drive(action="cleanup_blank_notebooks", dry_run=False))
    text2 = res2.content[0].text
    assert "等共 25 个" in text2
    assert "等共 30 个" not in text2
    assert "Untitled5.ipynb" in text2
    assert "Untitled24.ipynb" in text2
    assert "Untitled25.ipynb" not in text2
