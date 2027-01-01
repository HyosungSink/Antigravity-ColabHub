"""Regression tests for v1.7.8 audit fixes across daemon, sniper, public_api, quota_project, web_sniper_bridge, supervisor & engine_utils."""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import MagicMock

import pytest
import requests

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from colab_cli.client import (  # noqa: E402
    Accelerator,
    ColabRequestError,
    Prod,
    Shape,
    TooManyAssignmentsError,
    Variant,
)

import daemon  # noqa: E402
import engine_utils  # noqa: E402
import gpu_leases  # noqa: E402
import public_api  # noqa: E402
import quota_project  # noqa: E402
import settings  # noqa: E402
import sniper  # noqa: E402
import supervisor  # noqa: E402
import web_sniper_bridge  # noqa: E402


class _FakeAccel(Enum):
    CPU = "NONE"
    T4 = "T4"
    L4 = "L4"
    A100 = "A100"
    H100 = "H100"


class _FakeVariant(Enum):
    GPU = "GPU"
    DEFAULT = "DEFAULT"


class _FakeShape(Enum):
    STANDARD = 0
    HIGH_RAM = 1


@dataclass
class _FakeProxyInfo:
    token: str = "tok-1"
    url: str = "https://proxy.example.invalid"

    def expires_at(self) -> float:
        return time.time() + 3600


def _make_assignment(
    endpoint: str, accelerator: str = "A100", runtime_name: str = ""
) -> SimpleNamespace:
    acc_enum = getattr(_FakeAccel, accelerator.upper(), _FakeAccel.CPU)
    return SimpleNamespace(
        endpoint=endpoint,
        runtime_name=runtime_name,
        accelerator=acc_enum,
        variant=_FakeVariant.GPU if acc_enum != _FakeAccel.CPU else _FakeVariant.DEFAULT,
        machine_shape=_FakeShape.STANDARD,
        runtime_proxy_info=_FakeProxyInfo(),
    )


def _setup_acct(tmp_path: Path, *, api_backend: str = "auto") -> str:
    settings.set_data_dir(tmp_path)
    aid = "u@example.com"
    settings.save_settings(
        {
            "active_account": aid,
            "api_backend": api_backend,
            "accounts": {
                aid: {
                    "id": aid,
                    "email": aid,
                    "label": "Primary",
                    "quota_project_id": "colabhub-api-test",
                    "colab_api_enabled": True,
                }
            },
        }
    )
    return aid


def _make_http_err(
    status: int,
    msg: str = "error",
    *,
    reason: str = "",
    body: str = "",
    headers: Optional[dict[str, str]] = None,
    grpc_code: Optional[int] = None,
) -> ColabRequestError:
    resp = requests.Response()
    resp.status_code = status
    resp.reason = reason or msg[:80]
    for hk, hv in (headers or {}).items():
        resp.headers[hk] = hv
    exc = ColabRequestError(msg, request=None, response=resp, response_body=body)
    if grpc_code is not None:
        setattr(exc, "grpc_code", grpc_code)
    return exc


# ==================== [P0-1] daemon._hook NameError & WARNING logging ====================


def test_p0_1_daemon_hook_uses_eng_and_logs_warning_on_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """[P0-1] daemon._hook calls eng.get_cached_specs (no NameError), executes jobs/ledger/watchdog, and logs failures at WARNING."""
    aid = _setup_acct(tmp_path)

    captured_hook: dict[str, Any] = {}
    calls: dict[str, list[Any]] = {
        "get_cached_specs": [],
        "check_running_jobs": [],
        "record_heartbeat": [],
        "evaluate_cost_breakers": [],
    }
    fail_breakers = {"flag": False}

    class _FakeEngine:
        def __init__(self, **_kw: Any) -> None:
            pass

        def set_ssh_tunnel_manager(self, _mgr: Any) -> None:
            pass

        def get_cached_specs(self, ep: str, account_id: str = "") -> dict[str, Any]:
            calls["get_cached_specs"].append((ep, account_id))
            return {"gpu_name": "NVIDIA L4", "gpu_vram_total_gb": 22.5}

    class _FakeKeepAlive:
        def __init__(self, interval_seconds: int = 240) -> None:
            self._hook = None

        def set_cost_breaker_hook(self, fn: Any) -> None:
            captured_hook["fn"] = fn

        def is_enabled(self) -> bool:
            return True

        def get_cached_telemetry(self, _ep: str) -> dict[str, Any]:
            return {"kernel_status": "idle", "resources": {"ram": {"totalBytes": 16 * 1024**3}}}

        def run_sweep(self, **_kw: Any) -> dict[str, Any]:
            # Invoke the registered hook directly with a live assignment, then return 0 so loop exits
            asg = _make_assignment("m-s-hook-l4", "L4")
            captured_hook["fn"](aid, SimpleNamespace(), [asg])
            fail_breakers["flag"] = True
            captured_hook["fn"](aid, SimpleNamespace(), [asg])
            return {"active_runtimes": 0, "errors": []}

    class _FakeWatchdog:
        def __init__(self, **_kw: Any) -> None:
            pass

        def has_urgent_pending(self) -> bool:
            return False

        def evaluate_cost_breakers(self, items: Any, usage: Any, account_id: str = "") -> dict[str, Any]:
            if fail_breakers["flag"]:
                raise RuntimeError("simulated-breaker-crash")
            calls["evaluate_cost_breakers"].append((items, usage, account_id))
            return {"triggered": []}

    class _FakeLedger:
        def record_heartbeat(self, items: Any, usage: Any, **kw: Any) -> None:
            calls["record_heartbeat"].append((items, usage, kw))

    class _FakeJobs:
        def __init__(self, **_kw: Any) -> None:
            pass

        def check_running_jobs(self, **kw: Any) -> None:
            calls["check_running_jobs"].append(kw)

        def list_jobs(self, **_kw: Any) -> list[Any]:
            return []

    class _FakeDrive:
        def __init__(self, **_kw: Any) -> None:
            pass

        def prune_endpoints(self, *_a: Any, **_kw: Any) -> None:
            pass

        def teardown_local_tunnels_only(self) -> None:
            pass

        def shutdown(self) -> None:
            pass

    class _FakeSsh:
        def __init__(self, **_kw: Any) -> None:
            pass

        def prune_endpoints(self, *_a: Any, **_kw: Any) -> None:
            pass

        def yield_to_primary(self) -> None:
            pass

        def shutdown(self, **_kw: Any) -> None:
            pass

    class _FakeSniper:
        def __init__(self, **_kw: Any) -> None:
            pass

        def get_status(self) -> dict[str, Any]:
            return {"running": False}

        def shutdown(self) -> None:
            pass

    import auth_adapter
    import colab_engine
    import cu_ledger
    import detached_jobs
    import drive_mount
    import keepalive
    import proxy_tunnel
    import runtime_manager
    import ssh_tunnel
    import watchdog

    monkeypatch.setattr(proxy_tunnel, "sync_process_proxy_env", lambda: None)
    monkeypatch.setattr(colab_engine, "ColabEngine", _FakeEngine)
    monkeypatch.setattr(keepalive, "KeepAliveManager", _FakeKeepAlive)
    monkeypatch.setattr(watchdog, "WatchdogManager", _FakeWatchdog)
    monkeypatch.setattr(cu_ledger, "CuLedgerManager", _FakeLedger)
    monkeypatch.setattr(detached_jobs, "DetachedJobManager", _FakeJobs)
    monkeypatch.setattr(drive_mount, "DriveMountManager", _FakeDrive)
    monkeypatch.setattr(ssh_tunnel, "SshTunnelManager", _FakeSsh)
    monkeypatch.setattr(sniper, "SniperQueueManager", _FakeSniper)
    monkeypatch.setattr(
        auth_adapter, "create_colab_client", lambda *_a, **_kw: (SimpleNamespace(), SimpleNamespace())
    )
    monkeypatch.setattr(
        auth_adapter,
        "fetch_raw_ccu_info",
        lambda *_a, **_kw: {"currentBalance": 88.0, "consumptionRateHourly": 2.0},
    )
    monkeypatch.setattr(runtime_manager, "fetch_jupyter_telemetry", lambda *_a, **_kw: {})
    monkeypatch.setattr(daemon, "is_mcp_server_alive", lambda: True)

    with caplog.at_level(logging.WARNING, logger="colabhub.daemon"):
        rc = daemon._run_daemon_loop(interval_sec=1, max_empty_sweeps=1, dry_run=False)

    assert rc == 0
    assert calls["get_cached_specs"] == [("m-s-hook-l4", aid), ("m-s-hook-l4", aid)]
    assert len(calls["check_running_jobs"]) == 2
    assert len(calls["record_heartbeat"]) == 2
    assert len(calls["evaluate_cost_breakers"]) == 1
    assert calls["evaluate_cost_breakers"][0][0][0]["specs"]["gpu_name"] == "NVIDIA L4"
    # Second invocation raised RuntimeError -> MUST be logged at WARNING (not silently swallowed at DEBUG)
    assert any(
        r.levelno == logging.WARNING and "simulated-breaker-crash" in r.getMessage()
        for r in caplog.records
    )


# ==================== [P0-4] In-flight GPU acquisition during yield/stop/shutdown ====================


def test_p0_4_in_flight_acquisition_during_yield_and_stop_never_leaks_or_double_allocates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P0-4] A live GPU acquired while yield_to_primary()/stop() ran still runs post-acquire pipeline, persists running=False+acquired_runtime before releasing lock, and prevents handoff double-allocation."""
    aid = _setup_acct(tmp_path)
    monkeypatch.setattr(sniper, "load_credentials_for_account", lambda _a: (None, None, aid))

    in_create = threading.Event()
    release_create = threading.Event()
    daemon_creates: list[str] = []
    mcp_creates: list[str] = []
    side_effects: list[str] = []

    class _SlowWinDaemonEngine:
        def create_runtime(self, **_kw: Any) -> Any:
            daemon_creates.append("create")
            in_create.set()
            release_create.wait(timeout=5.0)
            return SimpleNamespace(
                name="won-in-flight",
                endpoint="m-s-won-in-flight",
                accelerator="H100",
                machine_shape="STANDARD",
            )

    class _FailIfCalledMcpEngine:
        def create_runtime(self, **_kw: Any) -> Any:
            mcp_creates.append("DOUBLE_ALLOC")
            raise AssertionError("MCP worker MUST NOT double-allocate after daemon already acquired a GPU!")

    # Simulate cross-process lock between two managers inside the same test via threading.Lock
    shared_lock = threading.Lock()

    def _try_acq() -> Any:
        return shared_lock if shared_lock.acquire(blocking=False) else None

    def _rel(fh: Any) -> None:
        try:
            fh.release()
        except RuntimeError:
            pass

    monkeypatch.setattr(daemon, "try_acquire_sniper_lock", _try_acq)
    monkeypatch.setattr(daemon, "release_sniper_lock", _rel)

    mgr_daemon = sniper.SniperQueueManager(
        engine=_SlowWinDaemonEngine(),
        notify_fn=lambda _t, _b: side_effects.append("notify"),
        list_endpoints_fn=lambda _a: set(),
        watchdog_manager=SimpleNamespace(configure=lambda **kw: side_effects.append("watchdog")),
        drive_mount_manager=SimpleNamespace(
            start_mount=lambda **kw: (side_effects.append("drive") or {"status": "mounted"})
        ),
        detached_jobs=SimpleNamespace(
            start_job=lambda **kw: (side_effects.append("job") or {"job_id": "job-won-1"})
        ),
        on_acquired=lambda acq: side_effects.append(f"cb:{acq['endpoint']}"),
        use_process_lock=True,
    )
    mgr_daemon.start(
        accelerator="H100",
        interval=15,
        auto_mount_drive=True,
        max_runtime_minutes=60,
        init_script="echo train",
    )
    assert in_create.wait(timeout=4.0)

    # Antigravity reopens mid-flight: daemon yields, MCP restores from disk and waits on sniper_worker.lock
    mgr_daemon.yield_to_primary()
    mgr_mcp = sniper.SniperQueueManager(
        engine=_FailIfCalledMcpEngine(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _a: set(),
        use_process_lock=True,
    )
    res_mcp = mgr_mcp.restore_from_disk()
    assert res_mcp["resumed"] is True

    # Now daemon's in-flight create_runtime() returns the live billing H100!
    release_create.set()

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if (
            mgr_daemon.get_status()["acquired_runtime"] is not None
            and not mgr_mcp.get_status()["running"]
            and mgr_mcp.get_status()["acquired_runtime"] is not None
        ):
            break
        time.sleep(0.05)

    assert daemon_creates == ["create"]
    assert mcp_creates == []  # ZERO double allocation!
    assert "drive" in side_effects
    assert "watchdog" in side_effects
    assert "job" in side_effects
    assert "notify" in side_effects
    assert "cb:m-s-won-in-flight" in side_effects

    disk = json.loads((tmp_path / "sniper_state.json").read_text(encoding="utf-8"))
    assert disk["running"] is False
    assert disk["acquired_runtime"]["endpoint"] == "m-s-won-in-flight"
    assert mgr_mcp.get_status()["running"] is False
    assert mgr_mcp.get_status()["acquired_runtime"]["endpoint"] == "m-s-won-in-flight"

    # Also verify: if stop() ran and create_runtime() SUCCEEDS with a live GPU, it STILL arms Watchdog/notify and records acquired_runtime
    in_stop_win = threading.Event()
    release_stop_win = threading.Event()
    stop_win_effects: list[str] = []

    class _SlowWinStopEngine:
        def create_runtime(self, **_kw: Any) -> Any:
            in_stop_win.set()
            release_stop_win.wait(timeout=4.0)
            return SimpleNamespace(
                name="won-on-stop",
                endpoint="m-s-won-on-stop",
                accelerator="A100",
                machine_shape="STANDARD",
            )

    mgr_stop_win = sniper.SniperQueueManager(
        engine=_SlowWinStopEngine(),
        notify_fn=lambda _t, _b: stop_win_effects.append("notify"),
        list_endpoints_fn=lambda _a: set(),
        watchdog_manager=SimpleNamespace(configure=lambda **kw: stop_win_effects.append("watchdog")),
    )
    mgr_stop_win.start(accelerator="A100", interval=15, max_runtime_minutes=30)
    assert in_stop_win.wait(timeout=4.0)
    mgr_stop_win.stop()
    release_stop_win.set()
    deadline_sw = time.monotonic() + 4.0
    while time.monotonic() < deadline_sw and mgr_stop_win.get_status()["acquired_runtime"] is None:
        time.sleep(0.05)
    assert mgr_stop_win.get_status()["running"] is False
    assert mgr_stop_win.get_status()["acquired_runtime"]["endpoint"] == "m-s-won-on-stop"
    assert "watchdog" in stop_win_effects and "notify" in stop_win_effects
    disk_sw = json.loads((tmp_path / "sniper_state.json").read_text(encoding="utf-8"))
    assert disk_sw["running"] is False
    assert disk_sw["acquired_runtime"]["endpoint"] == "m-s-won-on-stop"

    # Also verify: if stop() ran and create_runtime() FAILS (sess is None), worker exits cleanly without mutating state
    in_fail = threading.Event()
    release_fail = threading.Event()

    class _SlowFailEngine:
        def create_runtime(self, **_kw: Any) -> Any:
            in_fail.set()
            release_fail.wait(timeout=4.0)
            raise RuntimeError("RESOURCE_EXHAUSTED")

    mgr_stop = sniper.SniperQueueManager(
        engine=_SlowFailEngine(),
        notify_fn=lambda _t, _b: side_effects.append("unexpected_notify"),
        list_endpoints_fn=lambda _a: set(),
    )
    mgr_stop.start(accelerator="L4", interval=15)
    assert in_fail.wait(timeout=4.0)
    mgr_stop.stop()
    release_fail.set()
    time.sleep(0.2)
    assert mgr_stop.get_status()["running"] is False
    assert mgr_stop.get_status()["acquired_runtime"] is None
    assert "unexpected_notify" not in side_effects


# ==================== [P1-1, P1-2, P1-4, P2-15] Daemon grace, pruning, SSH yield, sleep wake ====================


def test_p1_1_p1_2_p1_4_p2_15_daemon_grace_no_stale_prune_yield_ssh_and_sleep_wake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P1-1, P1-2, P1-4, P2-15] DriveFS & SSH honor 12s grace; no stale Section-1 prune; MCP online calls ssh.yield_to_primary; has_offline_work includes ssh_forwards; sleep loop wakes on newly queued sniper."""
    aid = _setup_acct(tmp_path)

    # P2-15: ssh_forwards_count > 0 sets has_offline_work=True even without sniper/drive/jobs
    (tmp_path / "ssh_forwards.json").write_text(
        json.dumps({"forwards": {"m-s-ssh1": [{"local_port": 6006, "remote_port": 6006}]}}),
        encoding="utf-8",
    )
    off_ssh_only = daemon._inspect_offline_work_state()
    assert off_ssh_only["ssh_forwards_count"] == 1
    assert off_ssh_only["has_offline_work"] is True

    # Also add Drive mount & sniper state for full takeover test
    (tmp_path / "drive_mounts.json").write_text(
        json.dumps({"updated_at": time.time(), "mounts": {"m-s-drv1": {"transport": "dfs_ssh", "saved_at": time.time()}}}),
        encoding="utf-8",
    )
    (tmp_path / "sniper_state.json").write_text(
        json.dumps({"running": True, "updated_at": time.time(), "params": {"accelerator": "H100"}}),
        encoding="utf-8",
    )

    events: list[str] = []
    clock = {"now": 1000.0}
    mcp_state = {"alive": True}
    hook_holder: dict[str, Any] = {}
    loop_iter = {"n": 0}
    recorded_sleep_windows: list[float] = []

    class _FakeEngine:
        def __init__(self, **_kw: Any) -> None:
            pass

        def set_ssh_tunnel_manager(self, _m: Any) -> None:
            pass

    class _FakeSsh:
        def __init__(self, **_kw: Any) -> None:
            pass

        def prune_endpoints(self, eps: set[str], account_id: str = "") -> None:
            events.append(f"ssh_prune:{len(eps)}")

        def restore_from_disk(self, **kw: Any) -> None:
            events.append(f"ssh_restore:{kw.get('reestablish')}")

        def yield_to_primary(self) -> None:
            events.append("ssh_yield")

        def shutdown(self, **_kw: Any) -> None:
            events.append("ssh_shutdown")

    class _FakeDrive:
        def __init__(self, **_kw: Any) -> None:
            pass

        def prune_endpoints(self, *_a: Any, **_kw: Any) -> None:
            pass

        def refresh_expiring_shims(self, **kw: Any) -> None:
            events.append(f"drive_refresh:{kw.get('include_dfs_ssh')}")

        def teardown_local_tunnels_only(self) -> None:
            events.append("drive_teardown")

        def shutdown(self) -> None:
            pass

    class _FakeSniper:
        def __init__(self, **_kw: Any) -> None:
            self.running = False

        def get_status(self) -> dict[str, Any]:
            return {"running": self.running}

        def restore_from_disk(self) -> None:
            self.running = True
            events.append("sniper_restore")

        def yield_to_primary(self) -> None:
            self.running = False
            events.append("sniper_yield")

        def shutdown(self) -> None:
            pass

    class _FakeKeepAlive:
        def __init__(self, interval_seconds: int = 240) -> None:
            pass

        def set_cost_breaker_hook(self, fn: Any) -> None:
            hook_holder["fn"] = fn

        def is_enabled(self) -> bool:
            return True

        def run_sweep(self, **_kw: Any) -> dict[str, Any]:
            # Populate observed_live_eps_by_acct[aid] = set() on first sweep (0 VMs)
            hook_holder["fn"](aid, SimpleNamespace(), [])
            return {"active_runtimes": 0, "errors": []}

    class _FakeWatchdog:
        def __init__(self, **_kw: Any) -> None:
            pass

        def has_urgent_pending(self) -> bool:
            return False

        def evaluate_cost_breakers(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"triggered": []}

    class _FakeLedger:
        def record_heartbeat(self, *_a: Any, **_kw: Any) -> None:
            pass

    class _FakeJobs:
        def __init__(self, **_kw: Any) -> None:
            pass

        def check_running_jobs(self, **_kw: Any) -> None:
            pass

        def list_jobs(self, **_kw: Any) -> list[Any]:
            return []

    import auth_adapter
    import colab_engine
    import cu_ledger
    import detached_jobs
    import drive_mount
    import keepalive
    import proxy_tunnel
    import ssh_tunnel
    import watchdog

    monkeypatch.setattr(proxy_tunnel, "sync_process_proxy_env", lambda: None)
    monkeypatch.setattr(colab_engine, "ColabEngine", _FakeEngine)
    monkeypatch.setattr(ssh_tunnel, "SshTunnelManager", _FakeSsh)
    monkeypatch.setattr(drive_mount, "DriveMountManager", _FakeDrive)
    monkeypatch.setattr(sniper, "SniperQueueManager", _FakeSniper)
    monkeypatch.setattr(keepalive, "KeepAliveManager", _FakeKeepAlive)
    monkeypatch.setattr(watchdog, "WatchdogManager", _FakeWatchdog)
    monkeypatch.setattr(cu_ledger, "CuLedgerManager", _FakeLedger)
    monkeypatch.setattr(detached_jobs, "DetachedJobManager", _FakeJobs)
    monkeypatch.setattr(
        auth_adapter, "create_colab_client", lambda *_a, **_kw: (SimpleNamespace(), SimpleNamespace())
    )
    monkeypatch.setattr(auth_adapter, "fetch_raw_ccu_info", lambda *_a, **_kw: None)
    monkeypatch.setattr(daemon, "is_mcp_server_alive", lambda: mcp_state["alive"])
    monkeypatch.setattr(daemon.time, "monotonic", lambda: clock["now"])

    # Drive 4 deterministic ticks:
    # Tick 1 (t=1000): mcp_alive=True -> yields SSH/Drive, runs sweep (populates observed_live_eps_by_acct={aid: set()})
    # Tick 2 (t=1001): mcp_alive=False (elapsed=0s < 12s grace) -> NO sniper/drive/ssh takeover, NO stale ssh_prune!
    # Tick 3 (t=1014): mcp_alive=False (elapsed=13s >= 12s grace) -> sniper, drive, ssh ALL take over; NO stale ssh_prune!
    # Tick 4: stop_requested via SIGTERM simulation (raise StopIteration from sleep? No, invoke signal handler!)
    sig_handlers: dict[int, Any] = {}
    orig_signal = daemon.signal.signal
    monkeypatch.setattr(
        daemon.signal,
        "signal",
        lambda sig, h: sig_handlers.__setitem__(sig, h) or orig_signal(sig, h),
    )

    def _fake_sleep(sec: float) -> None:
        recorded_sleep_windows.append(sec)
        loop_iter["n"] += 1
        if loop_iter["n"] == 1:
            # Transition to MCP offline -> wakes sleep loop!
            clock["now"] += 1.0
            mcp_state["alive"] = False
        elif loop_iter["n"] == 2:
            # Advance 5s (still within 12s grace) -> sleep loop finishes after grace
            clock["now"] += 13.0
        elif loop_iter["n"] == 3:
            # After takeover succeeded, request graceful stop
            sig_handlers[daemon.signal.SIGTERM](daemon.signal.SIGTERM, None)

    monkeypatch.setattr(daemon.time, "sleep", _fake_sleep)

    rc = daemon._run_daemon_loop(interval_sec=240, max_empty_sweeps=5, dry_run=False)
    assert rc == 0

    # P1-4: Tick 1 (mcp_alive=True) yielded SSH and Drive
    assert "ssh_yield" in events
    assert "drive_teardown" in events

    # P1-2: ssh_prune was ONLY called once inside Tick 1's _hook (Section 2), NEVER in Section 1 before takeover!
    assert events.count("ssh_prune:0") == 1
    first_prune_idx = events.index("ssh_prune:0")
    sniper_idx = events.index("sniper_restore")
    drive_idx = events.index("drive_refresh:True")
    ssh_idx = events.index("ssh_restore:True")
    assert first_prune_idx < sniper_idx
    assert first_prune_idx < drive_idx
    assert first_prune_idx < ssh_idx

    # P1-1: Tick 2 (elapsed 0s < 12s) did NOT take over yet, and Tick 3 (elapsed 13s >= 12s) took over all 3!
    assert events.count("sniper_restore") == 1
    assert events.count("drive_refresh:True") == 1
    assert events.count("ssh_restore:True") == 1

    # P2-15 sleep loop wake test: when pre-sleep has_offline_work=False and sniper_state.json is written mid-sleep,
    # daemon wakes in ~2s instead of sleeping the full 240s!
    for fname in ("ssh_forwards.json", "drive_mounts.json", "sniper_state.json"):
        p = tmp_path / fname
        if p.exists():
            p.unlink()

    wake_clock = {"now": 5000.0}
    wake_sleeps = {"n": 0}
    wake_mcp = {"alive": True}
    sig_handlers2: dict[int, Any] = {}
    monkeypatch.setattr(daemon, "is_mcp_server_alive", lambda: wake_mcp["alive"])
    monkeypatch.setattr(daemon.time, "monotonic", lambda: wake_clock["now"])
    monkeypatch.setattr(
        daemon.signal,
        "signal",
        lambda sig, h: sig_handlers2.__setitem__(sig, h) or orig_signal(sig, h),
    )

    def _fake_sleep_wake(_sec: float) -> None:
        wake_sleeps["n"] += 1
        wake_clock["now"] += 0.5
        if wake_sleeps["n"] == 2:
            # User starts a sniper queue mid-sleep while pre-sleep has_offline_work was False!
            (tmp_path / "sniper_state.json").write_text(
                json.dumps({"running": True, "updated_at": time.time(), "params": {"accelerator": "H100"}}),
                encoding="utf-8",
            )
        if wake_sleeps["n"] >= 6:
            # Should have already broken out of 240s sleep around ~2.0s (4-5 ticks of 0.5s)!
            sig_handlers2[daemon.signal.SIGTERM](daemon.signal.SIGTERM, None)

    monkeypatch.setattr(daemon.time, "sleep", _fake_sleep_wake)
    rc2 = daemon._run_daemon_loop(interval_sec=240, max_empty_sweeps=5, dry_run=False)
    assert rc2 == 0
    # Total simulated elapsed time was <= 3.5s (nowhere near 240s), and daemon_status observed sniper_queued_on_disk!
    assert (wake_clock["now"] - 5000.0) <= 4.0


# ==================== [P1-6, P2-9, P2-13] Sniper state TOCTOU, lock timeout, reconciliation & VRAM probe ====================


def test_p1_6_save_state_and_restore_from_disk_never_clobber_newer_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P1-6] _save_state refuses overwriting higher disk attempts; restore_from_disk preserves newer progress without resurrecting stopped runs."""
    aid = _setup_acct(tmp_path)
    monkeypatch.setattr(sniper, "load_credentials_for_account", lambda _a: (None, None, aid))

    sp = tmp_path / "sniper_state.json"
    now = time.time()
    base_state = {
        "version": 2,
        "run_uuid": "uuid-toctou-1",
        "running": True,
        "updated_at": now,
        "params": {"accelerator": "H100", "high_mem": False, "interval": 30, "account": aid},
        "account_id": aid,
        "account_label": "Primary",
        "accounts_pool": [{"id": aid, "label": "Primary"}],
        "target": {"priority": 1, "accelerator": "H100", "variant": "GPU", "high_mem": False, "shape": "Standard"},
        "targets_queue": [{"priority": 1, "accelerator": "H100", "variant": "GPU", "high_mem": False, "shape": "Standard"}],
        "interval": 30,
        "attempts": 5,
        "consecutive_429": 0,
        "consecutive_zero_precondition": 3,
        "backoff_seconds": 120,
        "logs": [{"time": "12:00:00", "level": "info", "message": "round 5"}],
    }
    sp.write_text(json.dumps(base_state), encoding="utf-8")

    # 1. _save_state(force=False) with older attempts=4 MUST return False and leave attempts=5 intact
    mgr_stale = sniper.SniperQueueManager(engine=SimpleNamespace(), notify_fn=lambda _t, _b: None)
    mgr_stale._run_uuid = "uuid-toctou-1"
    mgr_stale._running = True
    mgr_stale._attempts = 4
    assert mgr_stale._save_state(force=False) is False
    assert json.loads(sp.read_text(encoding="utf-8"))["attempts"] == 5

    # 2. restore_from_disk(use_process_lock=True) must NOT clobber sniper_state.json before holding sniper_worker.lock
    captured_threads: list[tuple] = []

    class _CaptureThread:
        def __init__(self, target=None, args=(), **_kw: Any) -> None:
            captured_threads.append((target, args))

        def start(self) -> None:
            pass

    monkeypatch.setattr(sniper.threading, "Thread", _CaptureThread)

    mgr_lock = sniper.SniperQueueManager(
        engine=SimpleNamespace(),
        notify_fn=lambda _t, _b: None,
        use_process_lock=True,
    )
    res_lock = mgr_lock.restore_from_disk()
    assert res_lock["resumed"] is True
    # Disk still untouched with round 5 exact state
    assert json.loads(sp.read_text(encoding="utf-8"))["attempts"] == 5
    assert json.loads(sp.read_text(encoding="utf-8"))["backoff_seconds"] == 120

    # 3. Stopped run on disk (running=False) MUST return resumed=False and never resurrect
    stopped_state = dict(base_state, running=False)
    sp.write_text(json.dumps(stopped_state), encoding="utf-8")
    mgr_stopped = sniper.SniperQueueManager(
        engine=SimpleNamespace(),
        notify_fn=lambda _t, _b: None,
        use_process_lock=True,
    )
    res_stopped = mgr_stopped.restore_from_disk()
    assert res_stopped["resumed"] is False
    assert json.loads(sp.read_text(encoding="utf-8"))["running"] is False


def test_p2_9_and_p2_13_lock_timeout_150s_reconcile_direct_and_vram_probe_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P2-9 & P2-13] Lock wait survives >60s (150s); disk_attempts > self._attempts adopts fresh backoff directly; _inspect_vram_gb retries probe when cached gpu_vram_total_gb is None."""
    aid = _setup_acct(tmp_path)
    assert sniper.SNIPER_LOCK_ACQUIRE_TIMEOUT_SEC >= 150.0

    # P2-9: Lock becomes free at t=110s (>60s old timeout, <150s new timeout) -> worker MUST NOT abort!
    fake_now = {"t": 1000.0}
    acq_calls = {"n": 0}
    monkeypatch.setattr(sniper.time, "monotonic", lambda: fake_now["t"])

    def _delayed_lock() -> Any:
        acq_calls["n"] += 1
        if acq_calls["n"] == 1:
            fake_now["t"] += 110.0  # > 60s, < 150s
            return None
        return object()

    monkeypatch.setattr(daemon, "try_acquire_sniper_lock", _delayed_lock)
    monkeypatch.setattr(daemon, "release_sniper_lock", lambda _fh: None)

    # P2-13 part 1: Disk advanced from attempts=3 (stale backoff 300s) -> attempts=4 (fresh backoff 0s, consecutive_429=0)
    sp = tmp_path / "sniper_state.json"
    sp.write_text(
        json.dumps(
            {
                "version": 2,
                "run_uuid": "uuid-rec-1",
                "running": True,
                "updated_at": time.time(),
                "attempts": 4,
                "consecutive_429": 0,
                "consecutive_zero_precondition": 0,
                "backoff_seconds": 0,
                "next_attempt_at": "",
                "logs": [{"time": "12:00:00", "level": "info", "message": "round 4 fresh"}],
            }
        ),
        encoding="utf-8",
    )

    attempted_rounds: list[int] = []

    class _OnceFailEngine:
        def create_runtime(self, **_kw: Any) -> Any:
            attempted_rounds.append(1)
            raise RuntimeError("RESOURCE_EXHAUSTED")

    monkeypatch.setattr(sniper, "load_credentials_for_account", lambda _a: (None, None, aid))
    mgr = sniper.SniperQueueManager(
        engine=_OnceFailEngine(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _a: set(),
        use_process_lock=True,
    )
    mgr._run_uuid = "uuid-rec-1"
    mgr._running = True
    mgr._attempts = 3
    mgr._consecutive_429 = 3
    mgr._consecutive_zero_precondition = 4
    mgr._backoff_seconds = 300
    monkeypatch.setattr(mgr._stop_event, "wait", lambda _s: False)
    monkeypatch.setattr(mgr, "_wait_interruptible", lambda ev, _s: (ev.set() or "stop"))

    mgr._worker(
        run_id=mgr._run_id,
        stop_ev=mgr._stop_event,
        acct_pool=[{"id": aid, "label": "Primary"}],
        targets=[{"priority": 1, "accelerator": "H100", "variant": "GPU", "high_mem": False, "shape": "Standard"}],
        base_interval=30,
        session_name="",
        min_vram_gb=0.0,
        sched_dt=None,
        init_script="",
        resumed=True,
    )

    # Survived 110s lock wait (P2-9) and executed round 5!
    assert attempted_rounds == [1]
    assert mgr.get_status()["attempts"] == 5
    # Stale 300s backoff & streak from attempt 3 were replaced (NOT kept via max())!
    assert mgr.get_status()["consecutive_429"] == 0
    assert mgr.get_status()["consecutive_zero_precondition"] == 0
    assert mgr.get_status()["backoff_seconds"] == 0

    # P2-13 part 2: _inspect_vram_gb retries probe_runtime_specs when cached specs dict has gpu_vram_total_gb=None
    probed: list[str] = []

    class _CachedNoneVramEngine:
        def get_cached_specs(self, _ep: str, account_id: str = "") -> dict[str, Any]:
            return {"ram_total_gb": 83.5, "gpu_vram_total_gb": None}

        def probe_runtime_specs(self, session: str = "", account: str = "") -> dict[str, Any]:
            probed.append(session)
            return {"specs": {"gpu_vram_total_gb": 80.0}}

    mgr_vram = sniper.SniperQueueManager(engine=_CachedNoneVramEngine(), notify_fn=lambda _t, _b: None)
    vram = mgr_vram._inspect_vram_gb(SimpleNamespace(endpoint="m-s-a100-80g"), aid)
    assert probed == ["m-s-a100-80g"]
    assert vram == 80.0


# ==================== [P1-7 & P2-14] Supervisor hot-swap response dedup, single initialize & fast crash recovery ====================


class _FakePipe:
    def __init__(self, lines: Optional[list[str]] = None) -> None:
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
    def __init__(self, stdout_lines: Optional[list[str]] = None, *, dead: bool = False) -> None:
        self.stdin = _FakePipe()
        self.stdout = _FakePipe(stdout_lines)
        self._rc: Optional[int] = 1 if dead else None

    def poll(self) -> Optional[int]:
        return self._rc

    def terminate(self) -> None:
        self._rc = 0

    def wait(self, timeout: Optional[float] = None) -> int:
        self._rc = 0
        return 0

    def kill(self) -> None:
        self._rc = -9


def test_p1_7_supervisor_detaches_child_before_error_synthesis_and_avoids_double_initialize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P1-7] Detaching child + bumping gen before terminate prevents duplicate JSON-RPC responses; queued host initialize skips duplicate synthetic replay."""
    # Part 1: Late real response from old_proc during termination MUST NOT be forwarded after dropped_ids snapshot
    sup = supervisor.StdioHotSwapSupervisor([sys.executable], data_dir=tmp_path)
    host_msgs: list[dict[str, Any]] = []
    sup._write_host = lambda line: host_msgs.append(json.loads(line))  # type: ignore[method-assign]

    old_proc = _FakeProc(
        [json.dumps({"jsonrpc": "2.0", "id": "req-42", "result": {"late": True}})]
    )
    new_proc = _FakeProc([])

    with sup._lock:
        sup._child = old_proc  # type: ignore[assignment]
        sup._child_gen = 1
        sup._in_flight_ids.add("req-42")
        sup._in_flight_drained.clear()
        sup._cached_init_params = None  # no handshake replay needed

    # Skip waiting 3s in test by making _in_flight_drained.wait return immediately (simulating timeout)
    monkeypatch.setattr(sup._in_flight_drained, "wait", lambda timeout=None: False)

    def _term_with_late_stdout(proc: Any) -> None:
        if proc is old_proc:
            # Simulate old child flushing a late real response right as it is being terminated!
            sup._child_stdout_reader(old_proc, gen=1)  # type: ignore[arg-type]
        proc.terminate()

    monkeypatch.setattr(sup, "_terminate_child", _term_with_late_stdout)
    monkeypatch.setattr(sup, "_spawn_child", lambda: (setattr(sup, "_child", new_proc) or new_proc))

    sup.hot_swap(reason="reload_trigger")

    req42_replies = [m for m in host_msgs if m.get("id") == "req-42"]
    assert len(req42_replies) == 1
    assert req42_replies[0]["error"]["code"] == -32001

    # Part 2: Real host `initialize` queued in _pending_lines during swap MUST NOT trigger duplicate synthetic replay
    sup2 = supervisor.StdioHotSwapSupervisor([sys.executable], data_dir=tmp_path)
    host_msgs2: list[dict[str, Any]] = []
    sup2._write_host = lambda line: host_msgs2.append(json.loads(line))  # type: ignore[method-assign]

    new_proc2 = _FakeProc([])
    replay_called = {"n": 0}
    orig_replay = sup2._replay_handshake

    def _spy_replay(proc: Any) -> bool:
        replay_called["n"] += 1
        return orig_replay(proc)

    monkeypatch.setattr(sup2, "_replay_handshake", _spy_replay)
    monkeypatch.setattr(sup2, "_spawn_child", lambda: (setattr(sup2, "_child", new_proc2) or new_proc2))

    # Host sends `initialize` while _child is None (queued into _pending_lines)
    with sup2._lock:
        sup2._swapping = True  # prevent background thread auto-start from _forward_host_line
    sup2._forward_host_line(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05"},
            }
        )
    )
    with sup2._lock:
        sup2._swapping = False

    sup2.hot_swap(reason="reload_trigger")

    assert replay_called["n"] == 0
    sent_to_new = [json.loads(x) for x in new_proc2.stdin.written]
    init_calls = [m for m in sent_to_new if m.get("method") == "initialize"]
    assert len(init_calls) == 1
    assert init_calls[0]["id"] == 1

    # Part 3: When host already initialized earlier and _pending_lines has only tools/call, _replay_handshake DOES run
    sup3 = supervisor.StdioHotSwapSupervisor([sys.executable], data_dir=tmp_path)
    sup3._write_host = lambda _line: None  # type: ignore[method-assign]
    new_proc3 = _FakeProc([])
    replay_called3 = {"n": 0}

    def _fake_replay3(proc: Any) -> bool:
        replay_called3["n"] += 1
        return True

    monkeypatch.setattr(sup3, "_replay_handshake", _fake_replay3)
    monkeypatch.setattr(sup3, "_spawn_child", lambda: (setattr(sup3, "_child", new_proc3) or new_proc3))
    with sup3._lock:
        sup3._cached_init_params = {"protocolVersion": "2024-11-05"}
        sup3._pending_lines.append(
            json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "ping"}})
        )
    sup3.hot_swap(reason="reload_trigger")
    assert replay_called3["n"] == 1
    sent3 = [json.loads(x) for x in new_proc3.stdin.written]
    assert [m["id"] for m in sent3] == [9]


def test_p2_14_supervisor_crash_recovery_skips_3s_wait_when_child_dead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P2-14] hot_swap skips the 3.0s _in_flight_drained wait when old_proc is already dead or reader exited."""
    sup = supervisor.StdioHotSwapSupervisor([sys.executable], data_dir=tmp_path)
    sup._write_host = lambda _line: None  # type: ignore[method-assign]

    dead_proc = _FakeProc([], dead=True)
    new_proc = _FakeProc([])

    with sup._lock:
        sup._child = dead_proc  # type: ignore[assignment]
        sup._child_gen = 1
        sup._child_reader_exited = True
        sup._in_flight_ids.add("req-crashed")
        sup._in_flight_drained.clear()
        sup._cached_init_params = None

    monkeypatch.setattr(sup, "_spawn_child", lambda: (setattr(sup, "_child", new_proc) or new_proc))

    t0 = time.monotonic()
    sup.hot_swap(reason="crash_recovery")
    elapsed = time.monotonic() - t0
    # Backoff on 1st crash is 0.25s; total must be well under 1.5s (no 3.0s drain stall!)
    assert elapsed < 1.5


# ==================== [P1-8 & P1-9] Rate-limit & Precondition error classification ====================


def test_p1_8_p1_9_rate_limit_and_precondition_classification_precision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P1-8 & P1-9] Tighten 429/412/too-many matching; handle RATE_LIMIT_EXCEEDED in both public_api & sniper."""
    _setup_acct(tmp_path, api_backend="public")

    # 1. False positives MUST NOT match rate limit (and MUST remain uncertain network errors for anti-dup guard!)
    op_timeout = TimeoutError("等待 Colab Public API 创建操作超时 (operations/1042987654321)")
    proxy_err = ConnectionError("proxy 127.0.0.1:54291 connection refused")
    assert sniper._is_rate_limit_error(op_timeout) is False
    assert sniper._is_rate_limit_error(proxy_err) is False
    assert sniper._is_uncertain_network_error(op_timeout) is True
    assert sniper._is_uncertain_network_error(proxy_err) is True

    # 2. True rate limit errors MUST match (including RATE_LIMIT_EXCEEDED, rate_limit, too_many_requests, plain HTTP 429 / 429)
    for rl_exc in (
        _make_http_err(429, "Too Many Requests"),
        RuntimeError("HTTP 429"),
        RuntimeError("429"),
        RuntimeError("429 Too Many Requests"),
        RuntimeError("status=429"),
        RuntimeError("RATE_LIMIT_EXCEEDED"),
        RuntimeError("rate_limit"),
        RuntimeError("rate limit"),
        RuntimeError("TOO_MANY_REQUESTS"),
        RuntimeError("too many requests"),
    ):
        assert sniper._is_rate_limit_error(rl_exc) is True, f"Expected rate limit for {rl_exc!r}"

    # 3. Public API gRPC code 8 with details.reason="RATE_LIMIT_EXCEEDED" maps to HTTP 429 (not stockout)
    client = public_api.DualEngineClient(Prod(), SimpleNamespace(), account_id="u@example.com", api_backend="public")
    op_rl = {
        "name": "operations/op-rl-underscore",
        "done": True,
        "error": {
            "code": 8,
            "status": "RESOURCE_EXHAUSTED",
            "message": "Quota exceeded",
            "details": [{"reason": "RATE_LIMIT_EXCEEDED"}],
        },
    }
    monkeypatch.setattr(client, "_issue_public_request", lambda *a, **kw: op_rl)
    with pytest.raises(ColabRequestError) as rl_info:
        client._assign_public_v1beta(
            uuid.uuid4(), Variant.GPU, Accelerator.H100, Shape.STANDARD, single_attempt=True
        )
    assert rl_info.value.response is not None and rl_info.value.response.status_code == 429
    assert sniper._is_public_api_stockout(rl_info.value) is False
    assert sniper._is_rate_limit_error(rl_info.value) is True

    # 4. Precondition false positives MUST NOT match FAILED_PRECONDITION!
    os_emfile = OSError(24, "Too many open files")
    uuid_412 = TimeoutError("Timed out waiting for runtime 550e8400-0412-41d4-a716-446655440000")
    code8_users = _make_http_err(
        503,
        "Too many users requesting H100 right now",
        headers={"X-ColabHub-Grpc-Code": "8"},
        grpc_code=8,
    )
    plain_users = RuntimeError("Too many users requesting H100 right now")
    for non_pre in (os_emfile, uuid_412, code8_users, plain_users):
        assert sniper._is_precondition_error(non_pre) is False, f"Unexpected precondition for {non_pre!r}"
    assert sniper._is_uncertain_network_error(os_emfile) is True
    assert sniper._is_uncertain_network_error(uuid_412) is True

    # 5. True precondition errors MUST still match
    for pre_exc in (
        TooManyAssignmentsError("Too many active runtimes"),
        _make_http_err(412, "Precondition Failed"),
        _make_http_err(500, "err", headers={"X-ColabHub-Grpc-Code": "9"}),
        RuntimeError("FAILED_PRECONDITION: dynamic cooldown"),
        RuntimeError("HTTP 412 Precondition Failed"),
        RuntimeError("412 Precondition Failed"),
        RuntimeError("Too many active runtimes for user"),
    ):
        assert sniper._is_precondition_error(pre_exc) is True, f"Expected precondition for {pre_exc!r}"


# ==================== [P1-10 & P2-11] Public API 403 policy, tunnel 412 & quota_project HTTP 200 ====================


def test_p1_10_http_403_account_policy_refusals_never_fallback_to_tunnel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P1-10] HTTP 403 containing TOO_MANY_ACTIVE_RUNTIMES, QUOTA_EXCEEDED_USAGE_TIME, or DENYLIST never falls back to /tun/m/assign."""
    _setup_acct(tmp_path, api_backend="auto")
    tunnel_calls: list[str] = []
    monkeypatch.setattr(
        public_api.Client,
        "assign",
        lambda self, h, **_kw: (tunnel_calls.append(str(h)) or SimpleNamespace(endpoint="m-s-tun")),
    )

    for token in ("TOO_MANY_ACTIVE_RUNTIMES", "QUOTA_EXCEEDED_USAGE_TIME", "DENYLIST"):
        tunnel_calls.clear()
        client = public_api.DualEngineClient(Prod(), SimpleNamespace(), account_id="u@example.com", api_backend="auto")
        err_403 = _make_http_err(
            403,
            "Forbidden",
            body=json.dumps({"error": {"code": 403, "message": f"Denied: {token}"}}),
        )
        monkeypatch.setattr(client, "_issue_public_request", lambda *a, e=err_403, **kw: (_ for _ in ()).throw(e))
        with pytest.raises(ColabRequestError):
            client.assign(uuid.uuid4(), Variant.GPU, Accelerator.H100, Shape.STANDARD, single_attempt=True)
        assert tunnel_calls == []


def test_p2_11_tunnel_412_preserves_precondition_and_gcp_200_ignores_tos_regex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P2-11] _assign_tunnel_single_shot preserves non-concurrency 412; _gcp_request skips ToS check on HTTP 200."""
    _setup_acct(tmp_path, api_backend="tunnel")

    # 1. Tunnel 412 non-concurrency -> preserves ColabRequestError with grpc_code=9 (NOT TooManyAssignmentsError)
    client = public_api.DualEngineClient(Prod(), SimpleNamespace(), account_id="u@example.com", api_backend="tunnel")
    monkeypatch.setattr(client, "_get_assignment", lambda *_a, **_kw: SimpleNamespace(token="xsrf-tok"))
    raw_412 = _make_http_err(
        412,
        "Precondition Failed",
        body='{"error":{"message":"Account temporarily in dynamic cooldown [COOLDOWN]"}}',
    )
    monkeypatch.setattr(client, "_post_assignment", lambda *_a, **_kw: (_ for _ in ()).throw(raw_412))

    with pytest.raises(ColabRequestError) as exc_info:
        client._assign_tunnel_single_shot(uuid.uuid4(), Variant.GPU, Accelerator.A100, Shape.STANDARD)
    assert not isinstance(exc_info.value, TooManyAssignmentsError)
    assert getattr(exc_info.value, "grpc_code", None) == 9
    assert exc_info.value.__cause__ is not exc_info.value

    # Tunnel 412 explicit concurrency -> raises TooManyAssignmentsError
    raw_412_many = _make_http_err(
        412,
        "Precondition Failed",
        body='{"error":{"message":"Too many active runtimes"}}',
    )
    monkeypatch.setattr(client, "_post_assignment", lambda *_a, **_kw: (_ for _ in ()).throw(raw_412_many))
    with pytest.raises(TooManyAssignmentsError):
        client._assign_tunnel_single_shot(uuid.uuid4(), Variant.GPU, Accelerator.A100, Shape.STANDARD)

    # 2. _gcp_request HTTP 200 containing a project named "Terms of Service Demo" MUST NOT raise TOS_NOT_ACCEPTED
    class _FakeSess200:
        def request(self, _m: str, _u: str, **_kw: Any) -> Any:
            return SimpleNamespace(
                ok=True,
                status_code=200,
                text=json.dumps(
                    {
                        "projects": [
                            {
                                "projectId": "demo-proj",
                                "displayName": "Terms of Service Demo",
                                "state": "ACTIVE",
                            }
                        ]
                    }
                ),
            )

    ok, status, text = quota_project._gcp_request(
        _FakeSess200(), "https://cloudresourcemanager.googleapis.com/v3/projects:search"
    )
    assert ok is True and status == 200 and "Terms of Service Demo" in text

    # HTTP 403 with TOS_NOT_ACCEPTED still raises QuotaProjectError("TOS_NOT_ACCEPTED")
    class _FakeSess403:
        def request(self, _m: str, _u: str, **_kw: Any) -> Any:
            return SimpleNamespace(ok=False, status_code=403, text="TOS_NOT_ACCEPTED")

    with pytest.raises(quota_project.QuotaProjectError) as tos_exc:
        quota_project._gcp_request(_FakeSess403(), "https://cloudresourcemanager.googleapis.com/v3/projects")
    assert tos_exc.value.code == "TOS_NOT_ACCEPTED"


# ==================== [P1-11, P1-12, P1-13, P2-10] WebSniperBridge guards ====================


def test_p1_11_p1_12_p2_10_web_sniper_protected_filter_stale_run_id_and_adopt_now_acquired(
    tmp_path: Path,
) -> None:
    """[P1-11, P1-12, P2-10] _scan_and_adopt_once skips managed/leased VMs; stale run_id never clobbers new baseline or adopts; adopt_now sets acquired=True."""
    aid = _setup_acct(tmp_path)

    managed_a100 = _make_assignment("ep-managed-a100", "A100", "runtimes/r-managed-a100")
    leased_a100 = _make_assignment("ep-leased-a100", "A100", "runtimes/r-leased-a100")
    browser_a100 = _make_assignment("ep-browser-a100", "A100", "runtimes/r-browser-a100")

    gpu_leases.GpuLeaseManager().acquire_lease(
        "ep-leased-a100",
        owner="subagent-1",
        session="leased-a100",
        account_id=aid,
        hardware="A100",
        runtime_name="runtimes/r-leased-a100",
    )

    adopted_eps: list[str] = []

    class _FakeEngine:
        def _state_store(self, _aid: str) -> Any:
            return SimpleNamespace(
                list=lambda: {
                    "managed-a100": SimpleNamespace(
                        endpoint="ep-managed-a100", runtime_name="runtimes/r-managed-a100"
                    )
                }
            )

        def adopt_web_assignment(self, a: Any, **_kw: Any) -> Any:
            adopted_eps.append(a.endpoint)
            return (
                SimpleNamespace(
                    name=f"s-{a.endpoint}",
                    endpoint=a.endpoint,
                    accelerator=a.accelerator.value,
                    machine_shape="STANDARD",
                ),
                {"gpu_vram_total_gb": 80.0},
            )

    live: list[Any] = []
    mgr = web_sniper_bridge.WebSniperManager(
        engine=_FakeEngine(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: list(live),
        preferred_port=0,
        auto_start_bridge=False,
    )
    try:
        # P1-11: Watching A100 while another subagent spawns managed_a100 and leased_a100 -> MUST NOT hijack!
        mgr.start_watch(accelerator="A100", account=aid)
        with mgr._lock:
            mgr._stop_event.set()
            run_id_1 = mgr._run_id

        live[:] = [managed_a100, leased_a100]
        assert mgr._scan_and_adopt_once(run_id_1, source="poll") is False
        assert adopted_eps == []

        # P1-12: Stale Run 1 returning after Run 2 started MUST NOT wipe Run 2's baseline or adopt!
        in_list = threading.Event()
        release_list = threading.Event()
        run1_calls = {"n": 0}

        def _slow_list(_aid: str) -> list[Any]:
            run1_calls["n"] += 1
            if run1_calls["n"] == 1:
                in_list.set()
                release_list.wait(timeout=4.0)
                # Stale response from Run 1 does NOT contain Run 2's baseline AND contains a candidate
                return [browser_a100]
            return [_make_assignment("ep-run2-baseline", "T4", "runtimes/r-run2-base")]

        mgr._list_assignments_fn = _slow_list
        t_stale = threading.Thread(target=mgr._scan_and_adopt_once, args=(run_id_1, "poll"))
        t_stale.start()
        assert in_list.wait(timeout=3.0)

        # Start Run 2 with ep-run2-baseline in baseline
        mgr.start_watch(accelerator="A100", account=aid)
        with mgr._lock:
            mgr._stop_event.set()
        assert "ep-run2-baseline" in mgr._baseline_endpoints

        release_list.set()
        t_stale.join(timeout=4.0)

        # Run 2's baseline MUST still be intact and Run 1 MUST NOT have adopted browser_a100!
        assert "ep-run2-baseline" in mgr._baseline_endpoints
        assert adopted_eps == []

        # P2-10: adopt_now() sets _acquired_in_watch=True so extension sees acquired=True
        mgr._list_assignments_fn = lambda _a: [browser_a100]
        res = mgr.adopt_now(account=aid)
        assert res["ok"] is True
        assert mgr.get_extension_state()["acquired"] is True
    finally:
        mgr.shutdown()


def test_p1_13_watch_worker_skips_scan_when_paused_human_or_offpeak_only_peak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P1-13] _watch_worker does NOT call _scan_and_adopt_once while paused_human or during offpeak_only peak hours."""
    aid = _setup_acct(tmp_path)
    scan_calls: list[str] = []

    mgr = web_sniper_bridge.WebSniperManager(
        engine=SimpleNamespace(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [],
        preferred_port=0,
        auto_start_bridge=False,
    )
    monkeypatch.setattr(
        mgr, "_scan_and_adopt_once", lambda run_id, source="poll": (scan_calls.append(source) or False)
    )

    try:
        # 1. paused_human=True -> worker sleeps without scanning until resume_after_human()
        with mgr._lock:
            mgr._watching = True
            mgr._run_id = 10
            mgr._poll_interval = 1
            mgr._paused_human = True
            mgr._off_peak_mode = "off"
            mgr._targets_queue = [{"accelerator": "H100", "high_mem": False}]
            stop_ev = threading.Event()
            wake_ev = threading.Event()
            mgr._stop_event = stop_ev
            mgr._wake_event = wake_ev

        t1 = threading.Thread(target=mgr._watch_worker, args=(10, stop_ev, wake_ev), daemon=True)
        t1.start()
        time.sleep(0.25)
        assert scan_calls == []

        # Resuming wakes the worker and allows scanning
        mgr.resume_after_human()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not scan_calls:
            time.sleep(0.05)
        assert len(scan_calls) >= 1
        stop_ev.set()
        wake_ev.set()
        t1.join(timeout=2.0)

        # 2. off_peak_mode="offpeak_only" during peak hours -> worker sleeps without scanning!
        scan_calls.clear()
        monkeypatch.setattr(
            web_sniper_bridge,
            "evaluate_off_peak_window",
            lambda *_a, **_kw: {"is_peak": True, "seconds_to_offpeak": 3600, "phase": "peak", "effective_interval": 60},
        )
        with mgr._lock:
            mgr._watching = True
            mgr._run_id = 11
            mgr._poll_interval = 1
            mgr._paused_human = False
            mgr._off_peak_mode = "offpeak_only"
            stop_ev2 = threading.Event()
            wake_ev2 = threading.Event()
            mgr._stop_event = stop_ev2
            mgr._wake_event = wake_ev2

        t2 = threading.Thread(target=mgr._watch_worker, args=(11, stop_ev2, wake_ev2), daemon=True)
        t2.start()
        time.sleep(0.25)
        assert scan_calls == []
        stop_ev2.set()
        wake_ev2.set()
        t2.join(timeout=2.0)
    finally:
        mgr.shutdown()


# ==================== [P2-12] execute_no_history shell execute_reply error capture ====================


def test_p2_12_execute_no_history_captures_shell_execute_reply_error() -> None:
    """[P2-12] execute_no_history surfaces shell execute_reply status='error' when silent=True suppresses iopub error, without duplicating existing iopub errors."""
    # Case 1: silent=True suppresses iopub error -> error captured from shell execute_reply
    iopub_silent = [
        {"header": {"msg_type": "status"}, "parent_header": {"msg_id": "m-err1"}, "content": {"execution_state": "idle"}},
    ]

    class _WsSilentErr:
        def execute(self, code: str, **_kw: Any) -> str:
            return "m-err1"

        def get_iopub_msg(self, timeout: float = 0.5) -> dict[str, Any]:
            return iopub_silent.pop(0)

        def get_shell_msg(self, timeout: float = 0.5) -> dict[str, Any]:
            return {
                "header": {"msg_type": "execute_reply"},
                "parent_header": {"msg_id": "m-err1"},
                "content": {
                    "status": "error",
                    "ename": "SyntaxError",
                    "evalue": "invalid syntax",
                    "traceback": ["SyntaxError: invalid syntax"],
                },
            }

    rt1 = SimpleNamespace(kernel_client=SimpleNamespace(_manager=SimpleNamespace(client=_WsSilentErr())))
    outs1 = engine_utils.execute_no_history(rt1, "def broken(:", silent=True, timeout=5.0)
    assert len(outs1) == 1
    assert outs1[0]["output_type"] == "error"
    assert outs1[0]["ename"] == "SyntaxError"
    assert outs1[0]["evalue"] == "invalid syntax"

    # Case 2: iopub ALREADY emitted an error -> do NOT duplicate from shell execute_reply
    iopub_with_err = [
        {
            "header": {"msg_type": "error"},
            "parent_header": {"msg_id": "m-err2"},
            "content": {"ename": "ValueError", "evalue": "bad", "traceback": ["tb"]},
        },
        {"header": {"msg_type": "status"}, "parent_header": {"msg_id": "m-err2"}, "content": {"execution_state": "idle"}},
    ]

    class _WsBothErr:
        def execute(self, code: str, **_kw: Any) -> str:
            return "m-err2"

        def get_iopub_msg(self, timeout: float = 0.5) -> dict[str, Any]:
            return iopub_with_err.pop(0)

        def get_shell_msg(self, timeout: float = 0.5) -> dict[str, Any]:
            return {
                "header": {"msg_type": "execute_reply"},
                "parent_header": {"msg_id": "m-err2"},
                "content": {"status": "error", "ename": "ValueError", "evalue": "bad", "traceback": ["tb"]},
            }

    rt2 = SimpleNamespace(kernel_client=SimpleNamespace(_manager=SimpleNamespace(client=_WsBothErr())))
    outs2 = engine_utils.execute_no_history(rt2, "raise ValueError('bad')", silent=False, timeout=5.0)
    assert len(outs2) == 1
    assert outs2[0]["ename"] == "ValueError"
