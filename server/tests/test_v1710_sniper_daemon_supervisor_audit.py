"""Regression tests for v1.7.10 Track 1 audit fixes (15 findings):
- P0-6: supervisor._terminate_child stdin lock + ValueError->BrokenPipeError handling
- P0-7: web_sniper_bridge never discards live adopted GPU on concurrent shutdown()/stop_watch()
- P0-8: web_sniper_bridge & sniper VRAM-rejection stop_runtime 3x retry + halt/alert on total failure
- P1-20: supervisor._forward_host_line verifies (self._child is proc and self._child_gen == proc_gen) on pipe error
- P1-21: web_sniper_bridge.cleanup_downgraded_runtimes gates (paused_human, future schedule, offpeak_only peak) & run_id re-check
- P1-22: web_sniper_bridge._refresh_backend_runtime_hint excludes protected endpoints in backend_has_new_gpu & checks run_id
- P1-23: quota_project.ensure_quota_project creates session inside try...finally so _inflight_flights never deadlocks
- P1-24: supervisor._spawn_child aborts & terminates child if _stop_event is set under lock
- P2-1: sniper yield_to_primary() persists 429 / 0-active FAILED_PRECONDITION cooldown before releasing sniper_worker.lock
- P2-2: daemon.py passes on_acquired ledger+keepalive hook to SniperQueueManager & isolates Sniper/DriveFS/SSH handoffs
- P2-3: sniper._worker() reconciles disk_uuid after acquiring sniper_worker.lock even when resumed=False
- P2-4: sniper acquired & web_sniper adopted payloads include high_mem and specs
- P2-5: web_sniper_bridge strict Host header validation (DNS Rebinding protection)
- P2-6: supervisor non-JSON child stdout diverted to stderr + hot_swap post-drain crash_recovery check
- P2-7: sniper._inspect_vram_gb retries probe_runtime_specs up to 3 attempts when min_vram_gb > 0
"""

from __future__ import annotations

import http.client
import json
import socket
import subprocess
import sys
import threading
import time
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

from colab_cli.client import ColabRequestError  # noqa: E402

import daemon  # noqa: E402
import gpu_leases  # noqa: E402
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
    token: str = "tok-v1710"
    url: str = "https://proxy.example.invalid"

    def expires_at(self) -> float:
        return time.time() + 3600


def _make_assignment(
    endpoint: str,
    accelerator: str = "A100",
    *,
    runtime_name: str = "",
    machine_shape: _FakeShape = _FakeShape.STANDARD,
) -> SimpleNamespace:
    acc_enum = getattr(_FakeAccel, accelerator.upper(), _FakeAccel.CPU)
    return SimpleNamespace(
        endpoint=endpoint,
        runtime_name=runtime_name,
        accelerator=acc_enum,
        variant=_FakeVariant.GPU if acc_enum != _FakeAccel.CPU else _FakeVariant.DEFAULT,
        machine_shape=machine_shape,
        runtime_proxy_info=_FakeProxyInfo(),
    )


def _setup_acct(tmp_path: Path, *, api_backend: str = "auto") -> str:
    settings.set_data_dir(tmp_path)
    aid = "user@example.com"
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
    body: str = "",
    headers: Optional[dict[str, str]] = None,
) -> ColabRequestError:
    resp = requests.Response()
    resp.status_code = status
    resp.reason = msg[:80]
    for hk, hv in (headers or {}).items():
        resp.headers[hk] = hv
    return ColabRequestError(msg, request=None, response=resp, response_body=body)


class _FakePipe:
    def __init__(self, lines: Optional[list[str]] = None) -> None:
        self._lines = list(lines or [])
        self.closed = False
        self.written: list[str] = []
        self.on_close: Optional[Any] = None
        self.raise_on_write: Optional[Exception] = None

    def __iter__(self):
        return iter(self._lines)

    def write(self, s: str) -> int:
        if self.raise_on_write is not None:
            raise self.raise_on_write
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        self.written.append(s)
        return len(s)

    def flush(self) -> None:
        if self.closed:
            raise ValueError("I/O operation on closed file.")

    def close(self) -> None:
        if callable(self.on_close):
            self.on_close()
        self.closed = True


class _FakeProc:
    def __init__(self, stdout_lines: Optional[list[str]] = None, *, dead: bool = False) -> None:
        self.stdin = _FakePipe()
        self.stdout = _FakePipe(stdout_lines)
        self._rc: Optional[int] = 1 if dead else None
        self.terminated = False

    def poll(self) -> Optional[int]:
        return self._rc

    def terminate(self) -> None:
        self.terminated = True
        self._rc = 0

    def kill(self) -> None:
        self.terminated = True
        self._rc = -9

    def wait(self, timeout: Optional[float] = None) -> int:  # noqa: ARG002
        return self._rc if self._rc is not None else 0


# ==================== [P0-6] supervisor stdin write lock & ValueError safety ====================


def test_p0_6_supervisor_stdin_lock_and_value_error_safety(tmp_path: Path) -> None:
    """[P0-6] _terminate_child holds _stdin_write_lock around close(); ValueError converts to BrokenPipeError and never kills supervisor."""
    sup = supervisor.StdioHotSwapSupervisor([sys.executable], data_dir=tmp_path)
    host_msgs: list[dict[str, Any]] = []
    sup._write_host = lambda line: host_msgs.append(json.loads(line))  # type: ignore[method-assign]

    # 1. Verify _terminate_child acquires _stdin_write_lock while closing proc.stdin
    lock_was_held = {"flag": False}
    proc = _FakeProc([])

    def _check_lock() -> None:
        # Non-blocking acquire must fail because _terminate_child already holds _stdin_write_lock
        acquired = sup._stdin_write_lock.acquire(blocking=False)
        if acquired:
            sup._stdin_write_lock.release()
            lock_was_held["flag"] = False
        else:
            lock_was_held["flag"] = True

    proc.stdin.on_close = _check_lock
    sup._terminate_child(proc)  # type: ignore[arg-type]
    assert lock_was_held["flag"] is True
    assert proc.stdin.closed is True

    # 2. Verify _send_to_child translates ValueError into BrokenPipeError
    proc2 = _FakeProc([])
    proc2.stdin.raise_on_write = ValueError("I/O operation on closed file.")
    with pytest.raises(BrokenPipeError):
        sup._send_to_child(proc2, '{"jsonrpc":"2.0","id":1,"method":"ping"}')  # type: ignore[arg-type]

    # 3. Verify _dispatch_to_child_locked_ids catches ValueError cleanly and synthesizes -32001
    sup._send_to_child = lambda _p, _l: (_ for _ in ()).throw(ValueError("closed stream"))  # type: ignore[method-assign]
    sup._dispatch_to_child_locked_ids(
        proc2, json.dumps({"jsonrpc": "2.0", "id": "req-val", "method": "tools/list"})  # type: ignore[arg-type]
    )
    assert "req-val" not in sup._in_flight_ids
    assert sup._in_flight_drained.is_set()
    assert any(m.get("id") == "req-val" and m["error"]["code"] == -32001 for m in host_msgs)

    # 4. Verify _forward_host_line catches ValueError without setting _stop_event
    proc3 = _FakeProc([])
    with sup._lock:
        sup._child = proc3  # type: ignore[assignment]
        sup._child_gen = 5
        sup._crash_paused = True  # avoid spawning hot_swap thread
    sup._forward_host_line(json.dumps({"jsonrpc": "2.0", "id": "req-fwd", "method": "tools/list"}))
    assert not sup._stop_event.is_set()
    assert any(m.get("id") == "req-fwd" and m["error"]["code"] == -32001 for m in host_msgs)


# ==================== [P0-7] web_sniper_bridge never discards live adopted GPU ====================


def test_p0_7_web_sniper_never_discards_live_adopted_gpu_on_concurrent_shutdown_or_stop(
    tmp_path: Path,
) -> None:
    """[P0-7] Concurrent shutdown() or stop_watch() during _run_post_adopt_pipeline NEVER discards the adopted GPU or leaves watching=True on disk."""
    aid = _setup_acct(tmp_path)

    for action in ("shutdown", "stop_watch"):
        acquired_cb_calls: list[dict[str, Any]] = []
        live_gpu = _make_assignment("m-s-h100-live", "H100", runtime_name="runtimes/r-h100")
        cloud_list: list[Any] = []

        mgr_ref: dict[str, Any] = {}

        class _RacingEngine:
            def _state_store(self, _aid: str) -> Any:
                return SimpleNamespace(list=lambda: {})

            def adopt_web_assignment(
                self,
                assignment: Any,
                *,
                preferred_name: str = "",
                inject_secrets: bool = True,
                probe_specs: bool = True,
                account: str = "",
            ) -> tuple[Any, dict[str, Any]]:
                # Simulate hot-reload shutdown() or user stop_watch() firing mid-adoption!
                if action == "shutdown":
                    mgr_ref["mgr"].shutdown()
                else:
                    mgr_ref["mgr"].stop_watch()
                sess = SimpleNamespace(
                    name=preferred_name or "web-h100",
                    endpoint=assignment.endpoint,
                    runtime_name=assignment.runtime_name,
                    accelerator="H100",
                    machine_shape=_FakeShape.HIGH_RAM,
                )
                return sess, {"gpu_vram_total_gb": 80.0, "gpu_name": "NVIDIA H100 80GB"}

        mgr = web_sniper_bridge.WebSniperManager(
            engine=_RacingEngine(),
            on_acquired=lambda d: acquired_cb_calls.append(dict(d)),
            notify_fn=lambda _t, _b: None,
            list_assignments_fn=lambda _a: list(cloud_list),
            preferred_port=0,
            auto_start_bridge=False,
        )
        mgr_ref["mgr"] = mgr
        try:
            mgr.start_watch(accelerator="H100", account=aid)
            with mgr._lock:
                mgr._stop_event.set()
                run_id = mgr._run_id

            cloud_list.append(live_gpu)
            ok = mgr._scan_and_adopt_once(run_id, source="poll")
            assert ok is True, f"Failed for concurrent {action}"

            st = mgr.get_status()
            assert st["watching"] is False
            assert st["adopted_runtime"] is not None
            assert st["adopted_runtime"]["endpoint"] == "m-s-h100-live"
            assert st["paused_human"] is False
            assert st["last_error"] == ""
            assert len(acquired_cb_calls) == 1
            assert acquired_cb_calls[0]["endpoint"] == "m-s-h100-live"

            # Disk state MUST record watching=False + adopted_runtime so post-reload restore_from_disk() NEVER resumes watching!
            disk = json.loads((tmp_path / "web_sniper_state.json").read_text(encoding="utf-8"))
            assert disk["watching"] is False
            assert disk["adopted_runtime"]["endpoint"] == "m-s-h100-live"

            mgr2 = web_sniper_bridge.WebSniperManager(
                engine=_RacingEngine(),
                notify_fn=lambda _t, _b: None,
                list_assignments_fn=lambda _a: list(cloud_list),
                preferred_port=0,
                auto_start_bridge=False,
            )
            res_restore = mgr2.restore_from_disk()
            assert res_restore["resumed"] is False
            assert mgr2.is_watching() is False
        finally:
            mgr.shutdown()


# ==================== [P0-8] VRAM rejection stop_runtime 3x retry & halt on failure ====================


def test_p0_8_web_sniper_vram_reject_retries_stop_and_halts_on_total_failure(
    tmp_path: Path,
) -> None:
    """[P0-8] web_sniper_bridge retries stop_runtime 3x with backoff; updates rejected/cache/disk only on success; halts & alerts if all 3 fail."""
    aid = _setup_acct(tmp_path)

    # Case A: Transient stop_runtime failure succeeds on 3rd attempt
    sleeps_a: list[float] = []
    stop_calls_a: list[str] = []
    notifs_a: list[tuple[str, str]] = []
    low_a100 = _make_assignment("m-s-a100-40g-a", "A100")

    class _FlakyStopEngine:
        def _state_store(self, _a: str) -> Any:
            return SimpleNamespace(list=lambda: {})

        def adopt_web_assignment(self, assignment: Any, **_kw: Any) -> tuple[Any, dict[str, Any]]:
            sess = SimpleNamespace(
                name="a100-40g",
                endpoint=assignment.endpoint,
                runtime_name="",
                accelerator="A100",
                machine_shape=_FakeShape.STANDARD,
            )
            return sess, {"gpu_vram_total_gb": 40.0}

        def stop_runtime(self, ep: str, account: str = "") -> str:
            stop_calls_a.append(ep)
            if len(stop_calls_a) < 3:
                raise RuntimeError("HTTP 503 transient unassign error")
            return ep

    cloud_a: list[Any] = []
    mgr_a = web_sniper_bridge.WebSniperManager(
        engine=_FlakyStopEngine(),
        notify_fn=lambda t, b: notifs_a.append((t, b)),
        list_assignments_fn=lambda _a: list(cloud_a),
        preferred_port=0,
        auto_start_bridge=False,
        sleep_fn=lambda s: sleeps_a.append(s),
        vram_stop_backoff_sec=(1.0, 2.0),
    )
    try:
        mgr_a.start_watch(
            accelerator="A100",
            min_vram_gb=80.0,
            auto_reject_low_vram=True,
            account=aid,
        )
        with mgr_a._lock:
            mgr_a._stop_event.set()
            mgr_a._backend_cache_mono = time.monotonic()
            run_id = mgr_a._run_id
        cloud_a.append(low_a100)
        adopted = mgr_a._scan_and_adopt_once(run_id, source="poll")
        assert adopted is False
        assert len(stop_calls_a) == 3
        assert sleeps_a == [1.0, 2.0]
        assert mgr_a.is_watching() is True
        assert mgr_a._backend_cache_mono == 0.0
        assert "m-s-a100-40g-a" in mgr_a._rejected_endpoints
        disk_a = json.loads((tmp_path / "web_sniper_state.json").read_text(encoding="utf-8"))
        assert "m-s-a100-40g-a" in disk_a["rejected_endpoints"]
        assert disk_a["watching"] is True
    finally:
        mgr_a.shutdown()

    # Case B: All 3 stop_runtime attempts fail -> MUST halt watching, NOT add to _rejected_endpoints, persist & notify!
    sleeps_b: list[float] = []
    stop_calls_b: list[str] = []
    notifs_b: list[tuple[str, str]] = []
    low_a100_b = _make_assignment("m-s-a100-40g-stuck", "A100")

    class _AlwaysFailStopEngine(_FlakyStopEngine):
        def stop_runtime(self, ep: str, account: str = "") -> str:
            stop_calls_b.append(ep)
            raise RuntimeError("HTTP 503 persistent stop failure")

    cloud_b: list[Any] = []
    mgr_b = web_sniper_bridge.WebSniperManager(
        engine=_AlwaysFailStopEngine(),
        notify_fn=lambda t, b: notifs_b.append((t, b)),
        list_assignments_fn=lambda _a: list(cloud_b),
        preferred_port=0,
        auto_start_bridge=False,
        sleep_fn=lambda s: sleeps_b.append(s),
        vram_stop_backoff_sec=(1.0, 2.0),
    )
    try:
        mgr_b.start_watch(
            accelerator="A100",
            min_vram_gb=80.0,
            auto_reject_low_vram=True,
            account=aid,
        )
        with mgr_b._lock:
            mgr_b._stop_event.set()
            run_id = mgr_b._run_id
        cloud_b.append(low_a100_b)
        adopted_b = mgr_b._scan_and_adopt_once(run_id, source="poll")
        assert adopted_b is False
        assert len(stop_calls_b) == 3
        assert sleeps_b == [1.0, 2.0]
        assert mgr_b.is_watching() is False
        assert "m-s-a100-40g-stuck" not in mgr_b._rejected_endpoints
        assert "m-s-a100-40g-stuck" in mgr_b.get_status()["last_error"]
        assert any("释放失败" in title for title, _ in notifs_b)
        disk_b = json.loads((tmp_path / "web_sniper_state.json").read_text(encoding="utf-8"))
        assert disk_b["watching"] is False
        assert "m-s-a100-40g-stuck" not in disk_b["rejected_endpoints"]
    finally:
        mgr_b.shutdown()


def test_p0_8_sniper_vram_reject_retries_stop_and_halts_on_total_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P0-8] SniperQueueManager retries stop_runtime 3x on low-VRAM rejection and halts queue if all 3 attempts fail."""
    aid = _setup_acct(tmp_path)
    monkeypatch.setattr(sniper, "load_credentials_for_account", lambda _a: (None, None, aid))

    # Case A: Transient stop failure recovers on 2nd attempt
    sleeps_a: list[float] = []
    stop_calls_a: list[str] = []

    class _FlakySniperEngine:
        def create_runtime(self, **_kw: Any) -> Any:
            return SimpleNamespace(
                name="a100-low",
                endpoint="m-s-low-1",
                accelerator="A100",
                machine_shape="STANDARD",
            )

        def get_cached_specs(self, _ep: str, account_id: str = "") -> dict[str, Any]:
            return {"gpu_vram_total_gb": 40.0}

        def stop_runtime(self, ep: str, account: str = "") -> str:
            stop_calls_a.append(ep)
            if len(stop_calls_a) == 1:
                raise RuntimeError("503 transient")
            return ep

    mgr_a = sniper.SniperQueueManager(
        engine=_FlakySniperEngine(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [],
        sleep_fn=lambda s: sleeps_a.append(s),
        vram_stop_backoff_sec=(1.0, 2.0),
    )
    sess, vram_gb, exc, rejected = mgr_a._try_acquire_once(
        acct={"id": aid, "label": "Primary"},
        target={"accelerator": "A100", "high_mem": False},
        session_name="",
        min_vram_gb=80.0,
    )
    assert sess is None and rejected is True and vram_gb == 40.0
    assert not isinstance(exc, sniper._VramStopFailedError)
    assert len(stop_calls_a) == 2
    assert sleeps_a == [1.0]

    # Case B: All 3 stop attempts fail -> worker HALTS immediately, never calls create_runtime a 2nd time, persists & notifies
    sleeps_b: list[float] = []
    stop_calls_b: list[str] = []
    create_calls_b: list[int] = []
    notifs_b: list[tuple[str, str]] = []

    class _StuckSniperEngine(_FlakySniperEngine):
        def create_runtime(self, **_kw: Any) -> Any:
            create_calls_b.append(1)
            return SimpleNamespace(
                name="a100-stuck",
                endpoint="m-s-low-stuck",
                accelerator="A100",
                machine_shape="STANDARD",
            )

        def stop_runtime(self, ep: str, account: str = "") -> str:
            stop_calls_b.append(ep)
            raise RuntimeError("503 stop failed permanently")

    mgr_b = sniper.SniperQueueManager(
        engine=_StuckSniperEngine(),
        notify_fn=lambda t, b: notifs_b.append((t, b)),
        list_assignments_fn=lambda _a: [],
        sleep_fn=lambda s: sleeps_b.append(s),
        vram_stop_backoff_sec=(1.0, 2.0),
    )
    mgr_b.start(accelerator="A100", interval=15, min_vram_gb=80.0, account=aid)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and mgr_b.get_status()["running"]:
        time.sleep(0.05)

    st_b = mgr_b.get_status()
    assert st_b["running"] is False
    assert len(create_calls_b) == 1
    assert len(stop_calls_b) == 3
    assert sleeps_b == [1.0, 2.0]
    assert "m-s-low-stuck" in st_b["last_error"]
    assert any("释放失败" in t for t, _ in notifs_b)
    disk_b = json.loads((tmp_path / "sniper_state.json").read_text(encoding="utf-8"))
    assert disk_b["running"] is False


# ==================== [P1-20] supervisor _forward_host_line child/gen check ====================


def test_p1_20_supervisor_forward_host_line_checks_child_and_gen_on_pipe_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P1-20] Pipe write error on a rotated-out old_proc NEVER re-queues request or triggers crash_recovery on healthy new_proc."""
    sup = supervisor.StdioHotSwapSupervisor([sys.executable], data_dir=tmp_path)
    sup._write_host = lambda _line: None  # type: ignore[method-assign]

    old_proc = _FakeProc([])
    new_proc = _FakeProc([])
    hot_swap_calls: list[str] = []
    monkeypatch.setattr(sup, "hot_swap", lambda reason="": hot_swap_calls.append(reason))

    with sup._lock:
        sup._child = old_proc  # type: ignore[assignment]
        sup._child_gen = 1

    # Simulate hot_swap rotating child to new_proc (gen=2) while _forward_host_line writes to old_proc
    def _send_racing_with_swap(proc: Any, _line: str) -> None:
        assert proc is old_proc
        with sup._lock:
            sup._child = new_proc  # type: ignore[assignment]
            sup._child_gen = 2
            sup._in_flight_ids.clear()
            sup._in_flight_ids.add("req-new")  # new child's own in-flight request
        raise BrokenPipeError("old_proc stdin closed during hot_swap")

    monkeypatch.setattr(sup, "_send_to_child", _send_racing_with_swap)

    req_line = json.dumps({"jsonrpc": "2.0", "id": "req-old", "method": "tools/call", "params": {}})
    sup._forward_host_line(req_line)
    time.sleep(0.05)

    assert sup._pending_lines == []
    assert hot_swap_calls == []
    assert "req-new" in sup._in_flight_ids

    # Control case: when child & gen STILL match on pipe failure, it DOES re-queue and trigger crash_recovery
    crash_ev = threading.Event()
    monkeypatch.setattr(
        sup,
        "hot_swap",
        lambda reason="": (hot_swap_calls.append(reason) or crash_ev.set()),
    )
    monkeypatch.setattr(
        sup,
        "_send_to_child",
        lambda _p, _l: (_ for _ in ()).throw(BrokenPipeError("real crash")),
    )
    sup._forward_host_line(
        json.dumps({"jsonrpc": "2.0", "id": "req-real-crash", "method": "tools/call"})
    )
    assert crash_ev.wait(timeout=2.0)
    assert hot_swap_calls == ["crash_recovery"]
    assert len(sup._pending_lines) == 1
    assert "req-real-crash" not in sup._in_flight_ids


# ==================== [P1-21] web_sniper cleanup_downgraded_runtimes gates & run_id ====================


def test_p1_21_web_sniper_cleanup_downgraded_gates_and_run_id_recheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P1-21] cleanup_downgraded_runtimes honors paused_human, future schedule, offpeak_only peak window, and re-checks watching/run_id before each unassign."""
    aid = _setup_acct(tmp_path)
    unassigned: list[str] = []
    live_list: list[Any] = []

    engine = MagicMock()
    engine._state_store.return_value = MagicMock(list=MagicMock(return_value={}))

    mgr = web_sniper_bridge.WebSniperManager(
        engine=engine,
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: list(live_list),
        unassign_endpoint_fn=lambda _a, ep, _rn: (unassigned.append(ep) or True),
        preferred_port=0,
        auto_start_bridge=False,
    )
    try:
        # 1. paused_human gate (including extension heartbeat with cleanup_downgraded=True)
        mgr.start_watch(accelerator="H100", account=aid)
        with mgr._lock:
            mgr._stop_event.set()
            mgr._paused_human = True
        live_list.append(_make_assignment("ep-user-t4", "T4"))
        resp = mgr.on_extension_heartbeat(
            {"state": "sniping", "reply_status": "downgraded", "cleanup_downgraded": True}
        )
        assert unassigned == []
        assert resp.get("recovered_downgraded", 0) == 0

        # 2. Future scheduled_start_at gate
        with mgr._lock:
            mgr._paused_human = False
            mgr._scheduled_start_at = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        assert mgr.cleanup_downgraded_runtimes(source="extension_cleanup") == []
        assert unassigned == []

        # 3. offpeak_only peak window gate
        with mgr._lock:
            mgr._scheduled_start_at = ""
            mgr._off_peak_mode = "offpeak_only"
        monkeypatch.setattr(
            web_sniper_bridge,
            "evaluate_off_peak_window",
            lambda *_a, **_kw: {
                "is_peak": True,
                "phase": "peak",
                "effective_interval": 60,
                "next_offpeak_at": "2030-01-01T00:00:00+00:00",
                "seconds_to_offpeak": 3600,
            },
        )
        assert mgr.cleanup_downgraded_runtimes(source="extension_cleanup") == []
        assert unassigned == []

        # 4. Mid-loop run_id / stop_watch re-check before each unassign & before state mutation
        with mgr._lock:
            mgr._off_peak_mode = "off"
            run_id = mgr._run_id
        live_list[:] = [
            _make_assignment("ep-down-1", "T4"),
            _make_assignment("ep-down-2", "L4"),
        ]
        mid_unassigned: list[str] = []

        def _unassign_then_stop(_a: str, ep: str, _rn: str) -> bool:
            mid_unassigned.append(ep)
            # Simulate user calling stop_watch() while first unassign is in flight!
            mgr.stop_watch()
            return True

        mgr._unassign_endpoint_fn = _unassign_then_stop
        released = mgr.cleanup_downgraded_runtimes(run_id=run_id, source="extension_cleanup")
        # Second downgraded GPU MUST NOT be touched after stop_watch() ran!
        assert mid_unassigned == ["ep-down-1"]
        # Stale run MUST NOT mutate _rejected_endpoints or _downgrade_releases after stop_watch()
        assert released == []
        assert mgr.get_status()["downgrade_releases"] == 0
        assert "ep-down-1" not in mgr._rejected_endpoints
    finally:
        mgr.shutdown()


# ==================== [P1-22] _refresh_backend_runtime_hint protected + run_id ====================


def test_p1_22_web_sniper_backend_hint_excludes_protected_and_checks_run_id(
    tmp_path: Path,
) -> None:
    """[P1-22] Managed/leased GPUs never set backend_has_new_gpu=True; run_id change skips stale cache write."""
    aid = _setup_acct(tmp_path)

    managed_a100 = _make_assignment("ep-managed-a100", "A100", runtime_name="runtimes/r-m1")
    leased_a100 = _make_assignment("ep-leased-a100", "A100", runtime_name="runtimes/r-l1")
    browser_a100 = _make_assignment("ep-browser-a100", "A100", runtime_name="runtimes/r-b1")
    live_list: list[Any] = []

    engine = MagicMock()
    engine._state_store.return_value = MagicMock(
        list=MagicMock(return_value={"cli-a100": SimpleNamespace(endpoint="ep-managed-a100")})
    )
    gpu_leases.GpuLeaseManager().acquire_lease(
        endpoint="ep-leased-a100",
        session="leased-a100",
        owner="subagent-1",
        account_id=aid,
        hardware="A100",
    )

    mgr = web_sniper_bridge.WebSniperManager(
        engine=engine,
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: list(live_list),
        preferred_port=0,
        auto_start_bridge=False,
    )
    try:
        mgr.start_watch(accelerator="A100", account=aid)
        with mgr._lock:
            mgr._stop_event.set()

        # Both new A100s are protected (managed / leased) -> MUST NOT trigger backend_has_new_gpu
        live_list.extend([managed_a100, leased_a100])
        st1 = mgr.get_extension_state()
        assert st1["backend_has_new_gpu"] is False
        assert st1["backend_new_hardwares"] == []

        # Brand new unmanaged browser A100 -> DOES trigger backend_has_new_gpu
        with mgr._lock:
            mgr._backend_cache_mono = 0.0
        live_list.append(browser_a100)
        st2 = mgr.get_extension_state()
        assert st2["backend_has_new_gpu"] is True
        assert st2["backend_new_hardwares"] == ["A100"]

        # Stale run_id guard: if _run_id changes during _list_assignments_fn, cache MUST NOT be overwritten
        with mgr._lock:
            mgr._backend_cache_mono = 0.0

        def _list_bumping_run_id(_a: str) -> list[Any]:
            with mgr._lock:
                mgr._run_id += 1
            return [browser_a100]

        mgr._list_assignments_fn = _list_bumping_run_id
        mgr._refresh_backend_runtime_hint()
        assert mgr._backend_cache_mono == 0.0
    finally:
        mgr.shutdown()


# ==================== [P1-23] quota_project session_factory exception never deadlocks ====================


def test_p1_23_quota_project_session_factory_error_cleans_up_inflight_flight(
    tmp_path: Path,
) -> None:
    """[P1-23] Failure in session_factory/_make_gcp_session executes finally, pops _inflight_flights, and unblocks concurrent waiters immediately."""
    aid = _setup_acct(tmp_path)
    entered_factory = threading.Event()
    release_factory = threading.Event()

    def _failing_factory(_creds: Any) -> Any:
        entered_factory.set()
        release_factory.wait(timeout=3.0)
        raise RuntimeError("proxy-scheme-broken")

    leader_err: list[Exception] = []
    follower_err: list[Exception] = []
    follower_done = threading.Event()

    def _leader() -> None:
        try:
            quota_project.ensure_quota_project(
                SimpleNamespace(),
                aid,
                force_refresh=True,
                session_factory=_failing_factory,
                sleep_fn=lambda _s: None,
            )
        except Exception as exc:
            leader_err.append(exc)

    def _follower() -> None:
        try:
            quota_project.ensure_quota_project(
                SimpleNamespace(),
                aid,
                force_refresh=True,
                session_factory=_failing_factory,
                sleep_fn=lambda _s: None,
            )
        except Exception as exc:
            follower_err.append(exc)
        finally:
            follower_done.set()

    t1 = threading.Thread(target=_leader)
    t1.start()
    assert entered_factory.wait(timeout=2.0)

    t2 = threading.Thread(target=_follower)
    t2.start()
    time.sleep(0.05)  # let follower block on flight.event.wait()

    t0 = time.monotonic()
    release_factory.set()
    t1.join(timeout=2.0)
    assert follower_done.wait(timeout=2.0), "Follower deadlocked on _inflight_flights!"
    assert (time.monotonic() - t0) < 2.0
    t2.join(timeout=2.0)

    assert len(leader_err) == 1 and "proxy-scheme-broken" in str(leader_err[0])
    assert len(follower_err) == 1 and isinstance(follower_err[0], quota_project.QuotaProjectError)
    assert quota_project._inflight_flights == {}


# ==================== [P1-24] supervisor _spawn_child stop_event race ====================


def test_p1_24_supervisor_spawn_child_aborts_cleanly_when_stop_event_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P1-24] If _stop_event is set during Popen, _spawn_child terminates the new proc, keeps _child=None, does not start reader, and returns None."""
    sup = supervisor.StdioHotSwapSupervisor([sys.executable], data_dir=tmp_path)
    sup._write_host = lambda _line: None  # type: ignore[method-assign]

    spawned_proc = _FakeProc([])
    reader_started = {"flag": False}
    terminated_procs: list[Any] = []

    def _fake_popen(*_a: Any, **_kw: Any) -> Any:
        # Simulate SIGTERM/EOF setting _stop_event right while subprocess.Popen runs!
        sup._stop_event.set()
        return spawned_proc

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(
        sup, "_child_stdout_reader", lambda *_a, **_kw: reader_started.__setitem__("flag", True)
    )
    orig_term = sup._terminate_child
    monkeypatch.setattr(
        sup, "_terminate_child", lambda p: (terminated_procs.append(p) or orig_term(p))
    )

    res = sup._spawn_child()
    assert res is None
    assert sup._child is None
    assert spawned_proc in terminated_procs
    assert spawned_proc.terminated is True
    assert reader_started["flag"] is False

    # Also verify hot_swap handles _spawn_child() returning None gracefully
    sup2 = supervisor.StdioHotSwapSupervisor([sys.executable], data_dir=tmp_path)
    sup2._write_host = lambda _line: None  # type: ignore[method-assign]
    monkeypatch.setattr(sup2, "_spawn_child", lambda: None)
    sup2.hot_swap(reason="reload_trigger")
    assert sup2._swapping is False
    assert sup2._child is None


# ==================== [P2-1] sniper yield persists 429 & precondition cooldown ====================


def test_p2_1_sniper_yield_persists_429_and_precondition_cooldown_before_unlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P2-1] yield_to_primary() during in-flight 429 / 0-active FAILED_PRECONDITION persists cooldown & running=True before releasing lock."""
    aid = _setup_acct(tmp_path)
    monkeypatch.setattr(sniper, "load_credentials_for_account", lambda _a: (None, None, aid))

    # Part A: 429 Retry-After=95 during yield_to_primary()
    in_create_a = threading.Event()
    release_create_a = threading.Event()

    class _RateLimitYieldEngine:
        def create_runtime(self, **_kw: Any) -> Any:
            in_create_a.set()
            release_create_a.wait(timeout=3.0)
            raise _make_http_err(429, "Too Many Requests", headers={"Retry-After": "95"})

    mgr_a = sniper.SniperQueueManager(
        engine=_RateLimitYieldEngine(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [],
        use_process_lock=True,
    )
    mgr_a.start(accelerator="A100", interval=30, account=aid)
    assert in_create_a.wait(timeout=3.0)

    mgr_a.yield_to_primary()
    assert mgr_a._yielding is True
    release_create_a.set()

    # Wait until worker releases sniper_worker.lock
    deadline = time.monotonic() + 4.0
    lock_fh = None
    while time.monotonic() < deadline:
        lock_fh = daemon.try_acquire_sniper_lock()
        if lock_fh is not None:
            break
        time.sleep(0.05)
    assert lock_fh is not None
    daemon.release_sniper_lock(lock_fh)

    disk_a = json.loads((tmp_path / "sniper_state.json").read_text(encoding="utf-8"))
    assert disk_a["running"] is True
    assert disk_a["consecutive_429"] == 1
    assert disk_a["backoff_seconds"] >= 95
    assert disk_a["next_attempt_at"]
    next_dt_a = datetime.fromisoformat(disk_a["next_attempt_at"].replace("Z", "+00:00"))
    assert (next_dt_a - datetime.now(timezone.utc)).total_seconds() >= 80.0

    # Part B: 0-active FAILED_PRECONDITION (streak 1 -> 2 -> 120s cooldown) during yield_to_primary()
    in_create_b = threading.Event()
    release_create_b = threading.Event()

    class _PrecondYieldEngine:
        def create_runtime(self, **_kw: Any) -> Any:
            in_create_b.set()
            release_create_b.wait(timeout=3.0)
            raise _make_http_err(412, "FAILED_PRECONDITION: quota check")

    # Seed disk with consecutive_zero_precondition=1 so next hit upgrades to streak=2 (120s cooldown)
    mgr_b = sniper.SniperQueueManager(
        engine=_PrecondYieldEngine(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [],  # active_cnt == 0
        use_process_lock=True,
    )
    mgr_b.start(accelerator="H100", interval=30, account=aid)
    assert in_create_b.wait(timeout=3.0)
    with mgr_b._lock:
        mgr_b._consecutive_zero_precondition = 1
    mgr_b.yield_to_primary()
    release_create_b.set()

    deadline = time.monotonic() + 4.0
    lock_fh = None
    while time.monotonic() < deadline:
        lock_fh = daemon.try_acquire_sniper_lock()
        if lock_fh is not None:
            break
        time.sleep(0.05)
    assert lock_fh is not None
    daemon.release_sniper_lock(lock_fh)

    disk_b = json.loads((tmp_path / "sniper_state.json").read_text(encoding="utf-8"))
    assert disk_b["running"] is True
    assert disk_b["consecutive_zero_precondition"] == 2
    assert disk_b["backoff_seconds"] == sniper.compute_precondition_cooldown_seconds(30, 2)
    assert disk_b["backoff_seconds"] > 30
    assert disk_b["next_attempt_at"]

    # Part C: Manual stop() clears _yielding and MUST NOT resurrect running=True on disk
    in_create_c = threading.Event()
    release_create_c = threading.Event()

    class _RateLimitStopEngine:
        def create_runtime(self, **_kw: Any) -> Any:
            in_create_c.set()
            release_create_c.wait(timeout=3.0)
            raise _make_http_err(429, "Too Many Requests", headers={"Retry-After": "95"})

    mgr_c = sniper.SniperQueueManager(
        engine=_RateLimitStopEngine(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [],
        use_process_lock=True,
    )
    mgr_c.start(accelerator="A100", interval=30, account=aid)
    assert in_create_c.wait(timeout=3.0)
    mgr_c.stop()
    assert mgr_c._yielding is False
    release_create_c.set()
    time.sleep(0.2)
    disk_c = json.loads((tmp_path / "sniper_state.json").read_text(encoding="utf-8"))
    assert disk_c["running"] is False


# ==================== [P2-2] daemon on_acquired ledger hook & isolated handoffs ====================


def test_p2_2_daemon_sniper_on_acquired_ledger_hook_and_isolated_handoffs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P2-2] daemon passes on_acquired hook recording ledger start + immediate keepalive wake; Sniper/DriveFS/SSH handoffs are independently fault-isolated."""
    aid = _setup_acct(tmp_path)

    # Seed offline work state so all 3 takeover subsystems trigger
    (tmp_path / "sniper_state.json").write_text(
        json.dumps({"running": True, "updated_at": time.time()}), encoding="utf-8"
    )
    (tmp_path / "drive_mounts.json").write_text(
        json.dumps({"mounts": {"ep-1": {"transport": "dfs_ssh", "saved_at": time.time()}}}),
        encoding="utf-8",
    )
    (tmp_path / "ssh_forwards.json").write_text(
        json.dumps({"forwards": {"ep-1": [{"local_port": 6006}]}}), encoding="utf-8"
    )

    recorded_starts: list[dict[str, Any]] = []
    sweep_calls: list[str] = []
    handoff_events: list[str] = []
    captured_on_acquired: dict[str, Any] = {}
    mcp_state = {"alive": False}

    class _FakeEngine:
        def __init__(self, **_kw: Any) -> None:
            pass

        def set_ssh_tunnel_manager(self, _m: Any) -> None:
            pass

    class _FakeLedger:
        def record_session_start(self, ep: str, **kw: Any) -> None:
            recorded_starts.append({"endpoint": ep, **kw})

        def record_heartbeat(self, *_a: Any, **_kw: Any) -> None:
            pass

    class _FakeWatchdog:
        def __init__(self, **_kw: Any) -> None:
            pass

        def has_urgent_pending(self) -> bool:
            return False

    class _FakeJobs:
        def __init__(self, **_kw: Any) -> None:
            pass

    class _FakeDrive:
        def __init__(self, **_kw: Any) -> None:
            pass

        def refresh_expiring_shims(self, **_kw: Any) -> None:
            handoff_events.append("drive_takeover")
            raise RuntimeError("simulated drive takeover crash")

        def teardown_local_tunnels_only(self) -> None:
            handoff_events.append("drive_yield")
            raise RuntimeError("simulated drive yield crash")

        def shutdown(self) -> None:
            pass

    class _FakeSsh:
        def __init__(self, **_kw: Any) -> None:
            pass

        def restore_from_disk(self, **_kw: Any) -> None:
            handoff_events.append("ssh_takeover")

        def yield_to_primary(self) -> None:
            handoff_events.append("ssh_yield")

        def shutdown(self, **_kw: Any) -> None:
            pass

    class _FakeSniper:
        def __init__(self, **kw: Any) -> None:
            captured_on_acquired["fn"] = kw.get("on_acquired")
            self._running = False

        def get_status(self) -> dict[str, Any]:
            return {"running": self._running}

        def restore_from_disk(self) -> dict[str, Any]:
            handoff_events.append("sniper_takeover")
            self._running = True
            raise RuntimeError("simulated sniper takeover crash")

        def yield_to_primary(self) -> None:
            handoff_events.append("sniper_yield")
            self._running = False
            raise RuntimeError("simulated sniper yield crash")

        def shutdown(self) -> None:
            pass

    class _FakeKeepAlive:
        def __init__(self, interval_seconds: int = 240) -> None:
            pass

        def set_cost_breaker_hook(self, _fn: Any) -> None:
            pass

        def is_enabled(self) -> bool:
            return True

        def run_sweep(self, **_kw: Any) -> dict[str, Any]:
            sweep_calls.append(f"sweep-{len(sweep_calls) + 1}")
            if len(sweep_calls) == 1:
                # Invoke the daemon's sniper on_acquired hook right after sweep 1!
                assert callable(captured_on_acquired.get("fn"))
                captured_on_acquired["fn"](
                    {
                        "endpoint": "m-s-daemon-a100",
                        "session": "daemon-a100",
                        "account_id": aid,
                        "hardware": "A100",
                        "shape": "High-RAM",
                        "high_mem": True,
                        "specs": {"gpu_name": "NVIDIA A100-SXM4-80GB", "gpu_vram_total_gb": 80.0},
                    }
                )
                # Flip MCP alive so next iteration exercises isolated yield path too
                mcp_state["alive"] = True
                return {"active_runtimes": 1, "errors": []}
            # Clear offline state so daemon exits cleanly after sweep 2 (triggered immediately by on_acquired!)
            for fname in ("sniper_state.json", "drive_mounts.json", "ssh_forwards.json"):
                p = tmp_path / fname
                if p.exists():
                    p.unlink()
            return {"active_runtimes": 0, "errors": []}

    import colab_engine
    import cu_ledger
    import detached_jobs
    import drive_mount
    import keepalive
    import proxy_tunnel
    import ssh_tunnel
    import watchdog

    monkeypatch.setattr(daemon, "DAEMON_SNIPER_TAKEOVER_GRACE_SEC", 0.0)
    monkeypatch.setattr(daemon, "is_mcp_server_alive", lambda: mcp_state["alive"])
    monkeypatch.setattr(proxy_tunnel, "sync_process_proxy_env", lambda: None)
    monkeypatch.setattr(colab_engine, "ColabEngine", _FakeEngine)
    monkeypatch.setattr(cu_ledger, "CuLedgerManager", _FakeLedger)
    monkeypatch.setattr(watchdog, "WatchdogManager", _FakeWatchdog)
    monkeypatch.setattr(detached_jobs, "DetachedJobManager", _FakeJobs)
    monkeypatch.setattr(drive_mount, "DriveMountManager", _FakeDrive)
    monkeypatch.setattr(ssh_tunnel, "SshTunnelManager", _FakeSsh)
    monkeypatch.setattr(sniper, "SniperQueueManager", _FakeSniper)
    monkeypatch.setattr(keepalive, "KeepAliveManager", _FakeKeepAlive)

    t0 = time.monotonic()
    rc = daemon._run_daemon_loop(interval_sec=240, max_empty_sweeps=1, dry_run=False)
    elapsed = time.monotonic() - t0

    assert rc == 0
    # Immediate keepalive wakeup happened without waiting 240s!
    assert len(sweep_calls) == 2
    assert elapsed < 5.0
    # on_acquired recorded session start in ledger with source="api_sniper", High-RAM, specs, and positive rate
    assert len(recorded_starts) == 1
    rec = recorded_starts[0]
    assert rec["endpoint"] == "m-s-daemon-a100"
    assert rec["source"] == "api_sniper"
    assert rec["hardware"] == "A100"
    assert rec["shape"] == "High-RAM"
    assert rec["specs"]["gpu_vram_total_gb"] == 80.0
    assert rec["rate_hourly"] > 0.0
    # ALL 3 takeover subsystems ran despite sniper & drive raising!
    assert "sniper_takeover" in handoff_events
    assert "drive_takeover" in handoff_events
    assert "ssh_takeover" in handoff_events
    # ALL 3 yield subsystems ran despite sniper & drive raising!
    assert "sniper_yield" in handoff_events
    assert "drive_yield" in handoff_events
    assert "ssh_yield" in handoff_events


# ==================== [P2-3] sniper fresh start reconciles disk_uuid after lock ====================


def test_p2_3_sniper_fresh_start_reconciles_disk_uuid_after_lock_acquire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P2-3] Fresh start() (resumed=False) reconciles disk_uuid after acquiring sniper_worker.lock so _save_state() never gets permanently stuck returning False."""
    aid = _setup_acct(tmp_path)
    monkeypatch.setattr(sniper, "load_credentials_for_account", lambda _a: (None, None, aid))

    # Case A: Old run wrote a different UUID (different hardware T4 finished) while new H100 start() waited for lock
    # -> new start() must reclaim disk ownership so subsequent _save_state() returns True!
    lock_fh = daemon.try_acquire_sniper_lock()
    assert lock_fh is not None
    attempt_done = threading.Event()

    class _FailOnceEngine:
        def create_runtime(self, **_kw: Any) -> Any:
            attempt_done.set()
            raise RuntimeError("capacity busy")

    mgr_a = sniper.SniperQueueManager(
        engine=_FailOnceEngine(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [],
        use_process_lock=True,
    )
    mgr_a.start(accelerator="H100", interval=30, account=aid)
    new_uuid_a = mgr_a._run_uuid

    # Simulate old daemon overwriting sniper_state.json with its old UUID + finished T4 while holding lock
    (tmp_path / "sniper_state.json").write_text(
        json.dumps(
            {
                "version": 2,
                "run_uuid": "old-daemon-uuid-t4",
                "started_at": time.time() - 60.0,
                "running": False,
                "updated_at": time.time(),
                "acquired_runtime": {
                    "endpoint": "m-s-old-t4",
                    "session": "old-t4",
                    "hardware": "T4",
                    "account_id": aid,
                },
            }
        ),
        encoding="utf-8",
    )
    daemon.release_sniper_lock(lock_fh)

    assert attempt_done.wait(timeout=4.0)
    time.sleep(0.15)
    try:
        disk_a = json.loads((tmp_path / "sniper_state.json").read_text(encoding="utf-8"))
        assert disk_a["run_uuid"] == new_uuid_a
        assert disk_a["running"] is True
        assert disk_a["attempts"] >= 1
        assert mgr_a._save_state(expected_run_id=mgr_a._run_id) is True
    finally:
        mgr_a.stop()

    # Case B: Old run just finished acquiring the SAME target GPU (A100, same account) while new start() waited for lock
    # -> new start() must detect it, adopt acquired_runtime, and stop WITHOUT calling create_runtime!
    lock_fh_b = daemon.try_acquire_sniper_lock()
    assert lock_fh_b is not None
    create_calls_b: list[int] = []

    class _NeverCallEngine:
        def create_runtime(self, **_kw: Any) -> Any:
            create_calls_b.append(1)
            raise AssertionError("Should not allocate duplicate A100!")

    mgr_b = sniper.SniperQueueManager(
        engine=_NeverCallEngine(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [],
        use_process_lock=True,
    )
    mgr_b.start(accelerator="A100", interval=30, account=aid)
    (tmp_path / "sniper_state.json").write_text(
        json.dumps(
            {
                "version": 2,
                "run_uuid": "old-daemon-uuid-a100",
                "started_at": time.time() - 60.0,
                "running": False,
                "updated_at": time.time(),
                "acquired_runtime": {
                    "endpoint": "m-s-old-a100",
                    "session": "old-a100",
                    "hardware": "A100",
                    "account_id": aid,
                    "vram_gb": 80.0,
                },
            }
        ),
        encoding="utf-8",
    )
    daemon.release_sniper_lock(lock_fh_b)

    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline and mgr_b.get_status()["running"]:
        time.sleep(0.05)

    assert mgr_b.get_status()["running"] is False
    assert create_calls_b == []
    assert mgr_b.get_status()["acquired_runtime"]["endpoint"] == "m-s-old-a100"

    # Case C: A NEWER active start() in another process superseded us while we waited for lock -> abort cleanly without clobbering
    lock_fh_c = daemon.try_acquire_sniper_lock()
    assert lock_fh_c is not None
    mgr_c = sniper.SniperQueueManager(
        engine=_NeverCallEngine(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [],
        use_process_lock=True,
    )
    mgr_c.start(accelerator="H100", interval=30, account=aid)
    (tmp_path / "sniper_state.json").write_text(
        json.dumps(
            {
                "version": 2,
                "run_uuid": "newer-process-uuid",
                "started_at": time.time() + 10.0,
                "running": True,
                "updated_at": time.time() + 10.0,
            }
        ),
        encoding="utf-8",
    )
    daemon.release_sniper_lock(lock_fh_c)

    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline and mgr_c.get_status()["running"]:
        time.sleep(0.05)
    assert mgr_c.get_status()["running"] is False
    disk_c = json.loads((tmp_path / "sniper_state.json").read_text(encoding="utf-8"))
    assert disk_c["run_uuid"] == "newer-process-uuid"


# ==================== [P2-4] acquired & adopted payloads include high_mem & specs ====================


def test_p2_4_acquired_and_adopted_payloads_include_high_mem_and_specs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P2-4] Both sniper acquired and web_sniper adopted payloads include accurate high_mem boolean and probed specs dict."""
    aid = _setup_acct(tmp_path)
    monkeypatch.setattr(sniper, "load_credentials_for_account", lambda _a: (None, None, aid))

    # 1. SniperQueueManager -> High-RAM A100 with specs
    sniper_cb: list[dict[str, Any]] = []
    probed_specs = {
        "gpu_name": "NVIDIA A100-SXM4-80GB",
        "gpu_vram_total_gb": 80.0,
        "ram_total_gb": 167.1,
        "region": "us-central1",
    }

    class _HighMemSniperEngine:
        def create_runtime(self, **_kw: Any) -> Any:
            return SimpleNamespace(
                name="hm-a100",
                endpoint="m-s-hm-a100",
                accelerator="A100",
                machine_shape="HIGH_RAM",
            )

        def get_cached_specs(self, _ep: str, account_id: str = "") -> dict[str, Any]:
            return dict(probed_specs)

    mgr_s = sniper.SniperQueueManager(
        engine=_HighMemSniperEngine(),
        on_acquired=lambda d: sniper_cb.append(dict(d)),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [],
    )
    mgr_s.start(accelerator="A100", high_mem=True, interval=30, account=aid)
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline and not sniper_cb:
        time.sleep(0.05)
    assert len(sniper_cb) == 1
    assert sniper_cb[0]["shape"] == "High-RAM"
    assert sniper_cb[0]["high_mem"] is True
    assert sniper_cb[0]["specs"] == probed_specs

    # Standard shape -> high_mem=False
    std_cb: list[dict[str, Any]] = []

    class _StdSniperEngine(_HighMemSniperEngine):
        def create_runtime(self, **_kw: Any) -> Any:
            return SimpleNamespace(
                name="std-a100",
                endpoint="m-s-std-a100",
                accelerator="A100",
                machine_shape="STANDARD",
            )

    mgr_s_std = sniper.SniperQueueManager(
        engine=_StdSniperEngine(),
        on_acquired=lambda d: std_cb.append(dict(d)),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [],
    )
    mgr_s_std.start(accelerator="A100", high_mem=False, interval=30, account=aid)
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline and not std_cb:
        time.sleep(0.05)
    assert len(std_cb) == 1
    assert std_cb[0]["shape"] == "Standard"
    assert std_cb[0]["high_mem"] is False
    assert std_cb[0]["specs"] == probed_specs

    # 2. WebSniperManager -> High-RAM & Standard shapes with specs
    web_specs = {"gpu_name": "NVIDIA H100 80GB", "gpu_vram_total_gb": 80.0, "region": "us-east4"}

    class _WebAdoptEngine:
        def _state_store(self, _a: str) -> Any:
            return SimpleNamespace(list=lambda: {})

        def adopt_web_assignment(self, assignment: Any, **_kw: Any) -> tuple[Any, dict[str, Any]]:
            sess = SimpleNamespace(
                name=f"web-{assignment.endpoint}",
                endpoint=assignment.endpoint,
                runtime_name=assignment.runtime_name,
                accelerator=assignment.accelerator.value,
                machine_shape=assignment.machine_shape.name,
            )
            return sess, dict(web_specs)

    hm_asg = _make_assignment("m-s-web-h100-hm", "H100", machine_shape=_FakeShape.HIGH_RAM)
    std_asg = _make_assignment("m-s-web-h100-std", "H100", machine_shape=_FakeShape.STANDARD)

    mgr_w = web_sniper_bridge.WebSniperManager(
        engine=_WebAdoptEngine(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [hm_asg],
        preferred_port=0,
        auto_start_bridge=False,
    )
    try:
        res_hm = mgr_w.adopt_now(account=aid)
        assert res_hm["ok"] is True
        assert res_hm["adopted"]["shape"] == "High-RAM"
        assert res_hm["adopted"]["high_mem"] is True
        assert res_hm["adopted"]["specs"] == web_specs

        mgr_w._list_assignments_fn = lambda _a: [std_asg]
        res_std = mgr_w.adopt_now(account=aid)
        assert res_std["ok"] is True
        assert res_std["adopted"]["shape"] == "Standard"
        assert res_std["adopted"]["high_mem"] is False
        assert res_std["adopted"]["specs"] == web_specs
    finally:
        mgr_w.shutdown()


# ==================== [P2-5] web_sniper_bridge strict Host header validation ====================


def test_p2_5_web_bridge_strict_host_header_validation(tmp_path: Path) -> None:
    """[P2-5] LocalWebBridgeServer rejects non-loopback or missing Host headers with HTTP 403 across GET, POST, and OPTIONS."""
    _setup_acct(tmp_path)
    mgr = web_sniper_bridge.WebSniperManager(
        engine=MagicMock(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [],
        preferred_port=0,
        auto_start_bridge=True,
    )
    try:
        port = mgr.get_bridge_credentials()["bridge_port"]

        def _send_raw_host(method: str, path: str, host: Optional[str]) -> int:
            if host is None:
                # Raw HTTP/1.1 request with no Host header at all
                with socket.create_connection(("127.0.0.1", port), timeout=3.0) as sock:
                    raw_req = f"{method} {path} HTTP/1.1\r\nConnection: close\r\n\r\n".encode("ascii")
                    sock.sendall(raw_req)
                    first_line = sock.recv(1024).decode("utf-8", errors="replace").splitlines()[0]
                    return int(first_line.split()[1])
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
            try:
                conn.putrequest(method, path, skip_host=True)
                conn.putheader("Host", host)
                if method == "POST":
                    conn.putheader("Content-Length", "2")
                    conn.putheader("Content-Type", "application/json")
                conn.endheaders()
                if method == "POST":
                    conn.send(b"{}")
                resp = conn.getresponse()
                resp.read()
                return resp.status
            finally:
                conn.close()

        # Allowed loopback Host headers succeed
        for good_host in (f"127.0.0.1:{port}", f"localhost:{port}", f"LOCALHOST:{port}", f"[::1]:{port}", "127.0.0.1", "[::1]"):
            assert _send_raw_host("GET", "/health", good_host) == 200, f"Rejected good host {good_host}"
            assert _send_raw_host("GET", "/pair", good_host) == 200
            assert _send_raw_host("OPTIONS", "/api/state", good_host) == 204

        # DNS Rebinding / spoofed / missing Host headers MUST return 403 on GET, POST, and OPTIONS
        for bad_host in (
            None,
            "",
            f"evil.attacker.com:{port}",
            f"127.0.0.1.evil.com:{port}",
            "localhost.evil.com",
            f"127.0.0.1:notaport",
            "[::1]:99999",
        ):
            assert _send_raw_host("GET", "/pair", bad_host) == 403, f"Allowed bad GET host {bad_host!r}"
            assert _send_raw_host("GET", "/health", bad_host) == 403
            assert _send_raw_host("POST", "/api/pair", bad_host) == 403
            assert _send_raw_host("OPTIONS", "/api/state", bad_host) == 403
    finally:
        mgr.shutdown()


# ==================== [P2-6] supervisor non-JSON divert & post-drain crash_recovery ====================


def test_p2_6_supervisor_non_json_divert_and_post_drain_crash_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """[P2-6] Non-JSON child stdout never corrupts host stdout (diverted to stderr for current child, dropped for stale); hot_swap triggers crash_recovery if new_proc dies during pending drain."""
    # Part A: Non-JSON stdout handling
    sup = supervisor.StdioHotSwapSupervisor([sys.executable], data_dir=tmp_path)
    host_lines: list[str] = []
    sup._write_host = lambda line: host_lines.append(line)  # type: ignore[method-assign]

    stale_proc = _FakeProc(["STALE_GARBAGE_STDOUT\n"])
    curr_proc = _FakeProc(
        [
            "CURRENT_WARNING_ON_STDOUT\n",
            json.dumps({"jsonrpc": "2.0", "id": 7, "result": {"ok": True}}) + "\n",
        ]
    )
    with sup._lock:
        sup._child = curr_proc  # type: ignore[assignment]
        sup._child_gen = 2
        sup._swapping = True  # prevent crash_recovery thread after EOF

    sup._child_stdout_reader(stale_proc, gen=1)  # type: ignore[arg-type]
    sup._child_stdout_reader(curr_proc, gen=2)  # type: ignore[arg-type]

    # Host stdout MUST only receive valid JSON-RPC frames — zero non-JSON corruption!
    assert len(host_lines) == 1
    assert json.loads(host_lines[0])["id"] == 7
    stderr_out = capsys.readouterr().err
    assert "CURRENT_WARNING_ON_STDOUT" in stderr_out
    assert "STALE_GARBAGE_STDOUT" not in stderr_out

    # Part B: new_proc dies during pending-lines drain while _swapping=True -> hot_swap triggers crash_recovery after flipping _swapping=False
    sup2 = supervisor.StdioHotSwapSupervisor([sys.executable], data_dir=tmp_path)
    sup2._write_host = lambda _line: None  # type: ignore[method-assign]
    dying_new_proc = _FakeProc([])

    def _spawn_dying() -> Any:
        with sup2._lock:
            sup2._child = dying_new_proc  # type: ignore[assignment]
            sup2._child_gen += 1
            sup2._child_reader_exited = False
        return dying_new_proc

    def _dispatch_kills_proc(proc: Any, _line: str) -> None:
        # Simulate new_proc crashing mid-drain while _swapping is still True!
        proc._rc = 1
        with sup2._lock:
            sup2._child_reader_exited = True

    recovery_triggered = threading.Event()
    orig_hot_swap = sup2.hot_swap

    def _spy_hot_swap(reason: str = "trigger") -> None:
        if reason == "crash_recovery":
            recovery_triggered.set()
            return
        orig_hot_swap(reason)

    monkeypatch.setattr(sup2, "_spawn_child", _spawn_dying)
    monkeypatch.setattr(sup2, "_dispatch_to_child_locked_ids", _dispatch_kills_proc)
    monkeypatch.setattr(sup2, "hot_swap", _spy_hot_swap)

    with sup2._lock:
        sup2._cached_init_params = None
        sup2._pending_lines.append(json.dumps({"jsonrpc": "2.0", "id": 11, "method": "ping"}))

    orig_hot_swap("reload_trigger")
    assert recovery_triggered.wait(timeout=2.0), "hot_swap missed post-drain crash_recovery!"


# ==================== [P2-7] _inspect_vram_gb retries probe_runtime_specs ====================


def test_p2_7_sniper_inspect_vram_retries_probe_when_min_vram_positive(tmp_path: Path) -> None:
    """[P2-7] When min_vram_gb > 0 and initial probe returns None/fails, _inspect_vram_gb retries up to 3 attempts with backoff before returning None."""
    aid = _setup_acct(tmp_path)

    # 1. Succeeds on 3rd attempt (attempt 1 returns None, attempt 2 raises, attempt 3 returns 80GB)
    sleeps_1: list[float] = []
    probe_calls_1: list[int] = []

    class _SlowBootEngine:
        def get_cached_specs(self, _ep: str, account_id: str = "") -> None:
            return None

        def probe_runtime_specs(self, session: str = "", account: str = "") -> dict[str, Any]:
            probe_calls_1.append(1)
            if len(probe_calls_1) == 1:
                return {"specs": None}
            if len(probe_calls_1) == 2:
                raise RuntimeError("jupyter proxy still warming up")
            return {"specs": {"gpu_vram_total_gb": 80.0, "gpu_name": "NVIDIA A100-SXM4-80GB"}}

    mgr1 = sniper.SniperQueueManager(
        engine=_SlowBootEngine(),
        notify_fn=lambda _t, _b: None,
        sleep_fn=lambda s: sleeps_1.append(s),
        vram_probe_retry_delay_sec=2.0,
    )
    vram = mgr1._inspect_vram_gb(SimpleNamespace(endpoint="m-s-a100-slow"), aid, min_vram_gb=80.0)
    assert vram == 80.0
    assert len(probe_calls_1) == 3
    assert sleeps_1 == [2.0, 2.0]

    # 2. All 3 attempts return None -> stops at 3 attempts and returns None
    sleeps_2: list[float] = []
    probe_calls_2: list[int] = []

    class _AlwaysNoneProbeEngine:
        def get_cached_specs(self, _ep: str, account_id: str = "") -> None:
            return None

        def probe_runtime_specs(self, session: str = "", account: str = "") -> dict[str, Any]:
            probe_calls_2.append(1)
            return {"specs": {}}

    mgr2 = sniper.SniperQueueManager(
        engine=_AlwaysNoneProbeEngine(),
        notify_fn=lambda _t, _b: None,
        sleep_fn=lambda s: sleeps_2.append(s),
        vram_probe_retry_delay_sec=2.0,
    )
    assert mgr2._inspect_vram_gb(SimpleNamespace(endpoint="m-s-none"), aid, min_vram_gb=80.0) is None
    assert len(probe_calls_2) == 3
    assert sleeps_2 == [2.0, 2.0]

    # 3. When min_vram_gb == 0, only probes once (no unnecessary delay)
    sleeps_3: list[float] = []
    probe_calls_3: list[int] = []

    class _SingleProbeEngine:
        def get_cached_specs(self, _ep: str, account_id: str = "") -> None:
            return None

        def probe_runtime_specs(self, session: str = "", account: str = "") -> dict[str, Any]:
            probe_calls_3.append(1)
            return {"specs": {}}

    mgr3 = sniper.SniperQueueManager(
        engine=_SingleProbeEngine(),
        notify_fn=lambda _t, _b: None,
        sleep_fn=lambda s: sleeps_3.append(s),
        vram_probe_retry_delay_sec=2.0,
    )
    assert mgr3._inspect_vram_gb(SimpleNamespace(endpoint="m-s-cpu"), aid, min_vram_gb=0.0) is None
    assert len(probe_calls_3) == 1
    assert sleeps_3 == []
