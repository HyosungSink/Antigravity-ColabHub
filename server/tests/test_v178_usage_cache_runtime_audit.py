"""Comprehensive regression tests for v1.7.8 audit fixes (Usage, SWR Cache, Telemetry, Runtime, Watchdog, Jobs, Leases)."""

from __future__ import annotations

import asyncio
import csv
import json
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import keyring
import nbformat
import pytest

import auth_adapter
import cu_ledger
import detached_jobs
import keepalive
import pricing
import runtime_manager
import server
import settings
import watchdog
from colab_cli.state import SessionState
from cu_ledger import CuLedgerManager
from gpu_leases import GpuLeaseManager


# ==================== P0-6: Dedicated Snapshot Pool & Finite Timeouts ====================


def test_p0_6_snapshot_refresh_pool_separation_and_finite_timeouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_start_single_flight_refresh uses dedicated _snapshot_refresh_pool and all futures enforce finite timeouts."""
    assert server._snapshot_refresh_pool is not server._cloud_io_pool

    aid = "snap@example.com"
    settings.save_settings(
        {
            "active_account": aid,
            "accounts": {aid: {"id": aid, "email": aid, "label": "Primary"}},
        }
    )
    fake_creds = SimpleNamespace(token="ya29.fake", valid=True)
    monkeypatch.setattr(server, "load_credentials_for_account", lambda account="": (fake_creds, None, aid))

    parent_threads: list[str] = []
    child_threads: list[str] = []
    t_lock = threading.Lock()

    def _fake_create_client(creds: Any, account_id: Any = None, *, api_backend: Any = None, pool_slot: str = "default"):
        with t_lock:
            child_threads.append(threading.current_thread().name)
        return SimpleNamespace(_pool_slot=pool_slot), SimpleNamespace(session=SimpleNamespace(_pool_slot=pool_slot))

    monkeypatch.setattr(server, "create_colab_client", _fake_create_client)
    monkeypatch.setattr(
        server,
        "fetch_raw_ccu_info",
        lambda *_a, **_kw: {
            "currentBalance": 88.0,
            "consumptionRateHourly": 0.0,
            "assignmentsCount": 0,
            "eligibleGpus": ["L4"],
            "ineligibleGpus": [],
            "eligibleTpus": [],
        },
    )
    monkeypatch.setattr(server, "list_assignments_with_retry", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        server,
        "check_for_updates",
        lambda manual=False, non_blocking=False: {"ok": True, "status": "current", "has_update": False},
    )

    orig_live = server._collect_snapshot_live

    def _recording_live(*a: Any, **kw: Any) -> dict[str, Any]:
        with t_lock:
            parent_threads.append(threading.current_thread().name)
        return orig_live(*a, **kw)

    monkeypatch.setattr(server, "_collect_snapshot_live", _recording_live)

    # Fire 6 sequential invalidations + single-flight refreshes concurrently; separate pools prevent deadlock
    futs = []
    for _ in range(6):
        server._invalidate_snapshot_cache()
        futs.append(server._start_single_flight_refresh(account=aid))
    for f in futs:
        snap = f.result(timeout=8.0)
        assert snap["cloud"]["usage"]["balance"] == 88.0

    assert all(name.startswith("colabhub-snap") for name in parent_threads)
    assert all(name.startswith("colabhub-cloud") for name in child_threads)

    # Finite timeout on fut_ccu / fut_assign degrades cleanly instead of hanging forever
    release_hung = threading.Event()
    monkeypatch.setattr(server, "_CLOUD_IO_RESULT_TIMEOUT_SEC", 0.12)
    monkeypatch.setattr(server, "fetch_raw_ccu_info", lambda *_a, **_kw: (release_hung.wait(2.0), {})[1])
    monkeypatch.setattr(server, "list_assignments_with_retry", lambda *_a, **_kw: (release_hung.wait(2.0), [])[1])
    try:
        cloud, _notice, resolved = server._collect_colab_cloud(account=aid)
        assert resolved == aid
        assert cloud["assignments_failed"] is True
        assert cloud["usage"] is None
        assert cloud["error"] and "超时" in cloud["error"]
    finally:
        release_hung.set()

    # Finite timeout on existing_fut evicts hung future from _inflight_refreshes and raises TimeoutError cleanly
    monkeypatch.setattr(server, "_SINGLE_FLIGHT_WAIT_TIMEOUT_SEC", 0.1)
    hung_fut: Future[dict[str, Any]] = Future()
    sf_key = server._snapshot_cache_key(aid)
    with server._inflight_lock:
        server._inflight_refreshes[sf_key] = hung_fut
    with pytest.raises(TimeoutError):
        server._collect_snapshot(account=aid)
    with server._inflight_lock:
        assert server._inflight_refreshes.get(sf_key) is not hung_fut


# ==================== P0-7: Export Hardware Filename Path Traversal ====================


def test_p0_7_export_history_sanitizes_hardware_against_path_traversal(tmp_path: Path) -> None:
    """export_history() strips path separators / .. from hardware and confines files inside <data_dir>/exports/."""
    mgr = CuLedgerManager()
    exports_dir = mgr._exports_dir().resolve()

    for evil_hw in ("/../../tmp/escape", "../etc/passwd", "A100/../../pwn", "L4;rm -rf /"):
        res_json = mgr.export_history(fmt="json", hardware=evil_hw)
        out_j = Path(res_json["path"]).resolve()
        assert out_j.parent == exports_dir
        assert out_j.is_file()

        res_csv = mgr.export_history(fmt="csv", hardware=evil_hw)
        out_c = Path(res_csv["path"]).resolve()
        assert out_c.parent == exports_dir
        assert out_c.is_file()


# ==================== P0-8: Watchdog _tripped_endpoints TTL & Legacy Compat ====================


def test_p0_8_watchdog_tripped_endpoints_ttl_and_legacy_compat(tmp_path: Path) -> None:
    """Legacy string or >180s tripped_endpoints entries expire automatically so breakers never lock out permanently."""
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "u@example.com",
            "accounts": {"u@example.com": {"id": "u@example.com", "balance_floor_cu": 50.0}},
        }
    )

    stopped: list[str] = []

    class _FakeEng:
        def stop_runtime(self, ep: str, account: str = "") -> str:
            stopped.append(ep)
            return ep

    wd = watchdog.WatchdogManager(_FakeEng(), notify_fn=lambda _t, _b: None)
    t0 = 1_800_000_000.0

    # Seed watchdog_runtime.json with:
    # 1. Legacy string entry (crash before v1.7.8 upgrade) -> must expire immediately
    # 2. Stale dict entry (>180s old) -> must expire
    # 3. Fresh dict entry (30s old) -> must stay suppressed (in-progress Keep Plan)
    runtime_payload = {
        "version": 1,
        "runtime_baselines": {},
        "tripped_endpoints": {
            "ep-legacy": "u@example.com",
            "ep-stale": {"scope": "u@example.com", "tripped_at": t0 - 200.0},
            "ep-fresh": {"scope": "u@example.com", "tripped_at": t0 - 30.0},
        },
        "pending_warnings": {},
        "snooze_quiet_until": {},
    }
    wd._runtime_state_path().write_text(json.dumps(runtime_payload), encoding="utf-8")

    asgs = [
        {"endpoint": "ep-legacy", "name": "gpu-legacy", "hardware": "L4", "rate_hourly": 2.0},
        {"endpoint": "ep-stale", "name": "gpu-stale", "hardware": "A100", "rate_hourly": 9.0},
        {"endpoint": "ep-fresh", "name": "gpu-fresh", "hardware": "H100", "rate_hourly": 11.0},
    ]
    res = wd.evaluate_cost_breakers(asgs, {"balance": 10.0}, account_id="u@example.com", now_ts=t0)
    triggered_eps = {t["endpoint"] for t in res["triggered"]}
    assert "ep-legacy" in triggered_eps
    assert "ep-stale" in triggered_eps
    assert "ep-fresh" not in triggered_eps

    # After >180s elapses, ep-fresh also expires and triggers cleanly if still running
    stopped.clear()
    res2 = wd.evaluate_cost_breakers(
        [{"endpoint": "ep-fresh", "name": "gpu-fresh", "hardware": "H100", "rate_hourly": 11.0}],
        {"balance": 10.0},
        account_id="u@example.com",
        now_ts=t0 + 185.0,
    )
    assert [t["endpoint"] for t in res2["triggered"]] == ["ep-fresh"]
    assert stopped == ["ep-fresh"]


# ==================== P1-14: Cached SWR Snapshot Never Prunes Live GPU Leases ====================


def test_p1_14_cached_swr_snapshot_never_prunes_live_gpu_leases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_compose_snapshot_from_cached_cloud must pass active_endpoints=None so stale cache never deletes live GPU leases."""
    aid = "lease@example.com"
    settings.save_settings(
        {"active_account": aid, "accounts": {aid: {"id": aid, "email": aid, "label": "Main"}}}
    )
    monkeypatch.setattr(
        server,
        "check_for_updates",
        lambda manual=False, non_blocking=False: {"ok": True, "status": "current", "has_update": False},
    )

    server.gpu_lease_manager.acquire_lease(
        "ep-live-new",
        owner="agent-1",
        session="a100-new",
        account_id=aid,
        hardware="A100",
        ttl_minutes=120,
    )

    stale_cloud = {
        "authenticated": True,
        "account_id": aid,
        "email": aid,
        "usage": {"balance": 100.0, "rate_hourly": 0.0, "assignments_count": 1},
        "eligible_gpus": ["A100"],
        "ineligible_gpus": [],
        "eligible_tpus": [],
        "assignments": [{"endpoint": "ep-old-stale", "hardware": "T4", "shape": "Standard"}],
    }
    stale_accts = {
        "active_id": aid,
        "count": 1,
        "items": [{"id": aid, "email": aid, "label": "Main", "balance": 100.0}],
    }

    snap = server._compose_snapshot_from_cached_cloud(
        stale_cloud, stale_accts, viewed_aid=aid, syncing=True
    )
    assert "ep-live-new" in snap["gpu_leases"]
    persisted = server.gpu_lease_manager.list_leases(account_id=aid)
    assert "ep-live-new" in persisted


# ==================== P1-15: Single-Flight Refresh Pins Resolved Account ====================


def test_p1_15_single_flight_refresh_pins_resolved_account_across_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mid-flight account switch must not cause Account A's single-flight refresh to fetch Account B."""
    settings.save_settings(
        {
            "active_account": "acct-a@example.com",
            "accounts": {
                "acct-a@example.com": {"id": "acct-a@example.com", "email": "acct-a@example.com", "label": "A"},
                "acct-b@example.com": {"id": "acct-b@example.com", "email": "acct-b@example.com", "label": "B"},
            },
        }
    )

    started = threading.Event()
    gate = threading.Event()
    seen_accounts: list[str] = []

    def _fake_live(
        notice: Any = None,
        force_pricing_refresh: bool = False,
        force_update_check: bool = False,
        account: str = "",
        force_all_accounts: bool = False,
    ) -> dict[str, Any]:
        started.set()
        gate.wait(timeout=3.0)
        seen_accounts.append(account)
        resolved = settings.resolve_account_id(settings.load_settings(), account, strict=False)
        return {"cloud": {"account_id": resolved}, "syncing": False}

    monkeypatch.setattr(server, "_collect_snapshot_live", _fake_live)

    fut = server._start_single_flight_refresh(account="")
    assert started.wait(timeout=2.0)

    # Switch active account to B while A's refresh is still in flight!
    settings.update_settings(lambda s: s.__setitem__("active_account", "acct-b@example.com"))
    gate.set()

    snap = fut.result(timeout=3.0)
    assert seen_accounts == ["acct-a@example.com"]
    assert snap["cloud"]["account_id"] == "acct-a@example.com"


# ==================== P1-16: Cache Generation Guard & 15s Ledger Grace Window ====================


def test_p1_16_snapshot_cache_generation_and_ledger_15s_grace_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In-flight refresh invalidated mid-flight must neither pollute SWR cache nor close brand-new ledger VMs."""
    aid = "gen@example.com"
    settings.save_settings(
        {"active_account": aid, "accounts": {aid: {"id": aid, "email": aid, "label": "Gen"}}}
    )
    monkeypatch.setattr(
        server,
        "check_for_updates",
        lambda manual=False, non_blocking=False: {"ok": True, "status": "current", "has_update": False},
    )

    entered = threading.Event()
    proceed = threading.Event()
    hb_calls: list[list[Any]] = []
    orig_hb = server.ledger_manager.record_heartbeat
    monkeypatch.setattr(
        server.ledger_manager,
        "record_heartbeat",
        lambda asgs, *a, **kw: (hb_calls.append(asgs), orig_hb(asgs, *a, **kw))[1],
    )

    def _stale_cloud(force_pricing_refresh: bool = False, account: str = ""):
        entered.set()
        proceed.wait(timeout=3.0)
        return (
            {
                "authenticated": True,
                "account_id": aid,
                "email": aid,
                "usage": {"balance": 100.0, "rate_hourly": 0.0, "assignments_count": 0},
                "eligible_gpus": ["L4"],
                "ineligible_gpus": [],
                "eligible_tpus": [],
                "assignments": [],
                "assignments_failed": False,
            },
            None,
            aid,
        )

    monkeypatch.setattr(server, "_collect_colab_cloud", _stale_cloud)

    out_holder: list[dict[str, Any]] = []
    th = threading.Thread(target=lambda: out_holder.append(server._collect_snapshot_live(account=aid)))
    th.start()
    assert entered.wait(timeout=2.0)

    # Simulate create_runtime mutating state & invalidating cache while refresh is in flight
    t_now = time.time()
    server.ledger_manager.record_session_start(
        "ep-brandnew",
        session="l4-new",
        account_id=aid,
        hardware="L4",
        rate_hourly=2.73,
        started_ts=t_now,
    )
    server._invalidate_snapshot_cache(aid, clear_disk=True)
    proceed.set()
    th.join(timeout=3.0)

    # Stale refresh must NOT have written memory/disk cache or called record_heartbeat!
    assert server._load_snapshot_cache(aid, allow_disk=True) is None
    assert hb_calls == []

    # Direct ledger grace window check: out-of-order empty heartbeat within 15s must NOT archive ep-brandnew
    mgr = CuLedgerManager()
    mgr.record_heartbeat([], {"balance": 100.0}, account_id=aid, now_ts=t_now + 5.0)
    assert mgr.get_summary(account_id=aid, now_ts=t_now + 5.0)["active_sessions"] == 1
    assert mgr.query_history(include_active=False)["total_archived"] == 0

    # After 15s grace window elapses, absent VM closes & archives normally
    mgr.record_heartbeat([], {"balance": 99.9}, account_id=aid, now_ts=t_now + 20.0)
    assert mgr.get_summary(account_id=aid, now_ts=t_now + 20.0)["active_sessions"] == 0
    hist = mgr.query_history(include_active=False)
    assert hist["total_archived"] == 1
    assert hist["entries"][0]["stop_reason"] == "reclaimed_or_external"


# ==================== P1-17: Passive Web Usage Event Matching, Upgrade, tab_closed & Account ====================


def test_p1_17_web_usage_event_matching_hardware_upgrade_tab_closed_and_account() -> None:
    """Web usage events strictly isolate GPU/TPU/CPU, upgrade hardware_update rates, keep tab_closed safe, and honor account_id."""
    settings.save_settings(
        {
            "active_account": "primary@example.com",
            "accounts": {
                "primary@example.com": {"id": "primary@example.com", "email": "primary@example.com", "label": "Primary"},
                "secondary@example.com": {"id": "secondary@example.com", "email": "secondary@example.com", "label": "Second"},
            },
        }
    )
    mgr = CuLedgerManager()
    t0 = time.time() - 120

    # 1. Active ColabHub-managed CPU and A100 VMs + external TPU VM
    mgr.record_session_start("ep-cpu", session="cpu-1", account_id="primary@example.com", hardware="CPU", started_ts=t0)
    mgr.record_session_start("ep-a100", session="a100-ch", account_id="primary@example.com", hardware="A100", started_ts=t0)
    mgr.record_heartbeat(
        [{"endpoint": "ep-tpu", "name": "tpu-ext", "hardware": "V6E1", "shape": "Standard", "rate_hourly": 5.0}],
        {"balance": 200.0},
        account_id="primary@example.com",
        now_ts=t0,
    )

    # Generic GPU disconnect must NOT match CPU, must NOT match TPU (V6E1), and must NOT tag ColabHub-managed A100!
    mgr.handle_web_usage_event(
        {"event": "connected", "tab_id": "t-gpu", "hardware": "GPU", "title": "WebNB.ipynb", "ts": t0 + 10},
        account_id="primary@example.com",
        now_ts=t0 + 10,
    )
    # hardware_update upgrades generic "GPU" -> "H100"
    upd = mgr.handle_web_usage_event(
        {"event": "hardware_update", "tab_id": "t-gpu", "hardware": "H100", "ts": t0 + 15},
        account_id="primary@example.com",
        rate_lookup_fn=lambda hw: 11.42 if hw == "H100" else 0.0,
        now_ts=t0 + 15,
    )
    assert upd["ok"] is True
    assert upd["hardware"] == "H100"
    assert upd["rate_hourly"] == 11.42

    # pagehide_reload tab_closed MUST NOT drop tracking or synthesize a closed record
    rel = mgr.handle_web_usage_event(
        {"event": "tab_closed", "tab_id": "t-gpu", "reason": "pagehide_reload", "ts": t0 + 20},
        account_id="primary@example.com",
        now_ts=t0 + 20,
    )
    assert rel["recorded_ephemeral"] is False
    assert rel["trigger_sync"] is False
    assert "t-gpu" in mgr._web_tabs

    # Explicit disconnect synthesizes H100 ephemeral session with non-zero spent_cu and leaves ep-cpu/ep-a100/ep-tpu untouched
    disc = mgr.handle_web_usage_event(
        {"event": "disconnected", "tab_id": "t-gpu", "hardware": "GPU", "ts": t0 + 40},
        account_id="primary@example.com",
        rate_lookup_fn=lambda hw: 11.42 if hw == "H100" else 0.0,
        now_ts=t0 + 40,
    )
    assert disc["recorded_ephemeral"] is True
    assert disc["session"]["hardware"] == "H100"
    assert disc["session"]["rate_hourly"] == 11.42
    assert disc["session"]["spent_cu"] > 0

    active_now = mgr._load()["active"]
    assert not active_now["ep-cpu"].get("pending_web_disconnect")
    assert not active_now["ep-a100"].get("pending_web_disconnect")
    assert not active_now["ep-tpu"].get("pending_web_disconnect")

    # Ordinary tab_closed (tab removed) does NOT blindly synthesize a closed web_disconnect record
    mgr.handle_web_usage_event(
        {"event": "connected", "tab_id": "t-close", "hardware": "L4", "ts": t0 + 50},
        account_id="primary@example.com",
        now_ts=t0 + 50,
    )
    tc = mgr.handle_web_usage_event(
        {"event": "tab_closed", "tab_id": "t-close", "ts": t0 + 75},
        account_id="primary@example.com",
        rate_lookup_fn=lambda hw: 2.73,
        now_ts=t0 + 75,
    )
    assert tc["recorded_ephemeral"] is False
    assert tc["trigger_sync"] is True
    assert mgr.query_history(hardware="L4", include_active=False)["total_matched"] == 0

    # Generic TPU disconnect DOES match external TPU (V6E1)
    mgr.handle_web_usage_event(
        {"event": "connected", "tab_id": "t-tpu", "hardware": "TPU", "ts": t0 + 60},
        account_id="primary@example.com",
        now_ts=t0 + 60,
    )
    tpu_disc = mgr.handle_web_usage_event(
        {"event": "disconnected", "tab_id": "t-tpu", "hardware": "TPU", "ts": t0 + 80},
        account_id="primary@example.com",
        now_ts=t0 + 80,
    )
    assert tpu_disc["recorded_ephemeral"] is False
    assert mgr._load()["active"]["ep-tpu"].get("pending_web_disconnect") is True

    # server._handle_web_usage_event honors payload["account_id"] instead of unconditionally using active_aid
    server._handle_web_usage_event(
        {"event": "connected", "tab_id": "t-sec", "hardware": "L4", "account_id": "secondary@example.com", "ts": t0 + 85}
    )
    res_sec = server._handle_web_usage_event(
        {"event": "disconnected", "tab_id": "t-sec", "hardware": "L4", "account_id": "secondary@example.com", "ts": t0 + 105}
    )
    assert res_sec["recorded_ephemeral"] is True
    assert res_sec["session"]["account_id"] == "secondary@example.com"


# ==================== P1-18: CSV Formula Injection Neutralization ====================


def test_p1_18_csv_export_neutralizes_excel_formula_injection() -> None:
    """CSV export prefixes dangerous formula starters (=, +, -, @, tab, CR) with ' while preserving plain numbers."""
    mgr = CuLedgerManager()
    t0 = time.time() - 300
    mgr.record_session_start(
        "ep-csv",
        session="=CMD|' /C calc'!A0",
        account_id="u@example.com",
        hardware="L4",
        rate_hourly=2.73,
        specs={
            "gpu_name": "+1+1",
            "region": "=HYPERLINK(\"http://evil\")",
            "zone": "-2+3",
            "location_label": "@SUM(A1:A2)",
        },
        started_ts=t0,
    )
    mgr.close_runtime("ep-csv", stop_reason="manual", now_ts=t0 + 60)
    # Also write a raw JSONL record with leading \t and \r directly into archive
    with mgr._archive_path().open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "endpoint": "ep-csv-raw",
                    "session": "\t=1+1",
                    "account_id": "u@example.com",
                    "hardware": "T4",
                    "shape": "Standard",
                    "gpu_name": "\r=2+2",
                    "ended_ts": t0 + 10,
                    "day": datetime.fromtimestamp(t0 + 10).strftime("%Y-%m-%d"),
                    "duration_seconds": 10,
                    "spent_cu": 0.01,
                    "stop_reason": "manual",
                }
            )
            + "\n"
        )

    exp = mgr.export_history(fmt="csv")
    with Path(exp["path"]).open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 2
    by_ep = {r["endpoint"]: r for r in rows}
    r = by_ep["ep-csv"]
    assert r["session"] == "'=CMD|' /C calc'!A0"
    assert r["gpu_name"] == "'+1+1"
    assert r["region"] == "'=HYPERLINK(\"http://evil\")"
    assert r["zone"] == "'-2+3"
    assert r["location_label"] == "'@SUM(A1:A2)"

    r_raw = by_ep["ep-csv-raw"]
    assert r_raw["session"] == "'\t=1+1"
    assert r_raw["gpu_name"] == "'\r=2+2"

    # Helper directly preserves plain numeric strings like -12.34 and +42
    assert cu_ledger._sanitize_csv_cell("-12.34") == "-12.34"
    assert cu_ledger._sanitize_csv_cell("+42") == "+42"
    assert cu_ledger._sanitize_csv_cell("\t=1+1") == "'\t=1+1"
    assert cu_ledger._sanitize_csv_cell("\r=1+1") == "'\r=1+1"


# ==================== P1-19: Telemetry Stale Kernel Status & Cache Invalidation ====================


def test_p1_19_telemetry_kernel_status_expires_and_invalidates_on_stop_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stale kernel_status='busy' drops after 45s when include_kernels=False; stop/restart invalidates telemetry cache."""
    runtime_manager.invalidate_telemetry_sessions()
    runtime_manager.invalidate_telemetry_cache()

    fake_clock = {"t": 1000.0}
    monkeypatch.setattr(runtime_manager.time, "monotonic", lambda: fake_clock["t"])

    class _Resp:
        def __init__(self, payload: Any) -> None:
            self.ok = True
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self) -> Any:
            return self._payload

    class _Sess:
        def get(self, url: str, **_kw: Any) -> _Resp:
            if url.endswith("/api/status"):
                return _Resp({"started": "2027-01-01T00:00:00Z"})
            if url.endswith("/api/colab/resources"):
                return _Resp({"memory": {"totalBytes": 16 * 1024**3, "freeBytes": 8 * 1024**3}})
            if url.endswith("/api/kernels"):
                return _Resp([{"id": "k1", "execution_state": "busy"}])
            raise AssertionError(url)

    monkeypatch.setattr(runtime_manager, "create_proxied_session", lambda: _Sess())

    r1 = runtime_manager.fetch_jupyter_telemetry(
        "https://vm-sticky.example.com", "tok", timeout=3.0, include_kernels=True, use_cache=False
    )
    assert r1["kernel_status"] == "busy"
    assert "_kernels_ts" not in r1

    # 20s later: still within 45s window, kernel_status kept, _kernels_ts NOT renewed
    fake_clock["t"] = 1020.0
    r2 = runtime_manager.fetch_jupyter_telemetry(
        "https://vm-sticky.example.com", "tok", timeout=3.0, include_kernels=False, use_cache=False
    )
    assert r2["kernel_status"] == "busy"

    # 50s after initial kernel fetch (>45s): stale kernel_status MUST be dropped!
    fake_clock["t"] = 1050.0
    r3 = runtime_manager.fetch_jupyter_telemetry(
        "https://vm-sticky.example.com", "tok", timeout=3.0, include_kernels=False, use_cache=False
    )
    assert "kernel_status" not in r3
    assert "kernels" not in r3
    assert "resources" in r3

    # stop_runtime invalidates cached telemetry for the stopped VM
    cached_before, _ = runtime_manager.get_cached_jupyter_telemetry_with_age("https://vm-sticky.example.com")
    assert cached_before is not None

    class _DummyEngine(runtime_manager.RuntimeManagerMixin):
        def _resolve_account_scope(self, account: str = ""):
            return "u@example.com"

        def _require_client(self, account: str = ""):
            return SimpleNamespace(unassign=lambda _ep: None), None

        def _state_store(self, account_id: Any = None):
            sess = SessionState(
                name="s1",
                token="tok",
                url="https://vm-sticky.example.com",
                endpoint="m-s-sticky",
                token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                variant="GPU",
                accelerator="L4",
                machine_shape="STANDARD",
            )
            return SimpleNamespace(list=lambda: {"s1": sess}, remove=lambda _n: None)

    monkeypatch.setattr(runtime_manager.time, "sleep", lambda _s: None)
    _DummyEngine().stop_runtime("m-s-sticky")
    cached_after, _ = runtime_manager.get_cached_jupyter_telemetry_with_age("https://vm-sticky.example.com")
    assert cached_after is None


# ==================== P1-20: Thread-Safe Telemetry & Cloud Sessions + Pool Slot Rotation ====================


def test_p1_20_thread_local_telemetry_sessions_no_midflight_close_and_pool_slot_rotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Telemetry sessions are thread-local & never force-closed on invalidation; cloud workers create own sessions & rotate exact pool_slot."""
    runtime_manager.invalidate_telemetry_sessions()
    runtime_manager.invalidate_telemetry_cache()

    closed_count = 0
    seen_pairs: list[tuple[int, int]] = []
    p_lock = threading.Lock()

    class _FakeTelemSess:
        def get(self, url: str, **_kw: Any):
            with p_lock:
                seen_pairs.append((threading.get_ident(), id(self)))
            time.sleep(0.05)
            return SimpleNamespace(ok=True, text="{}", json=lambda: {})

        def close(self) -> None:
            nonlocal closed_count
            closed_count += 1

    monkeypatch.setattr(runtime_manager, "create_proxied_session", lambda: _FakeTelemSess())
    runtime_manager.fetch_jupyter_telemetry(
        "https://vm-mt.example.com", "tok", timeout=3.0, include_kernels=True, use_cache=False
    )
    # No single Session object was shared across two distinct thread IDs!
    by_sess: dict[int, set[int]] = {}
    for tid, sid in seen_pairs:
        by_sess.setdefault(sid, set()).add(tid)
    assert all(len(tids) == 1 for tids in by_sess.values())

    # invalidate_telemetry_sessions clears cache WITHOUT calling .close() on in-flight sessions
    runtime_manager.invalidate_telemetry_sessions()
    assert closed_count == 0
    assert len(runtime_manager._telemetry_sessions) == 0

    # _collect_colab_cloud creates sessions inside worker threads (not caller thread)
    caller_tid = threading.get_ident()
    created_in_tids: dict[str, int] = {}
    aid = "mt@example.com"
    settings.save_settings({"active_account": aid, "accounts": {aid: {"id": aid, "email": aid}}})
    monkeypatch.setattr(server, "load_credentials_for_account", lambda account="": (SimpleNamespace(token="t", valid=True), None, aid))

    def _cap_create(creds: Any, account_id: Any = None, *, api_backend: Any = None, pool_slot: str = "default"):
        created_in_tids[pool_slot] = threading.get_ident()
        return SimpleNamespace(_pool_slot=pool_slot), SimpleNamespace(session=SimpleNamespace(_pool_slot=pool_slot))

    monkeypatch.setattr(server, "create_colab_client", _cap_create)
    monkeypatch.setattr(server, "fetch_raw_ccu_info", lambda *_a, **_kw: {"currentBalance": 50.0, "consumptionRateHourly": 0.0, "assignmentsCount": 0})
    monkeypatch.setattr(server, "list_assignments_with_retry", lambda *_a, **_kw: [])
    server._collect_colab_cloud(account=aid)
    assert set(created_in_tids.keys()) == {"ccu", "assignments"}
    assert created_in_tids["ccu"] != caller_tid
    assert created_in_tids["assignments"] != caller_tid

    # auth_adapter retries pass exact pool_slot to _get_or_create_session
    rotated_slots: list[str] = []

    class _FailOnceSess:
        _pool_slot = "ccu"

        def get(self, *_a: Any, **_kw: Any):
            raise ConnectionError("remote end closed connection")

    class _OkSess:
        def get(self, *_a: Any, **_kw: Any):
            return SimpleNamespace(ok=True, text='{"currentBalance": 12.0}')

    def _fake_get_or_create(creds: Any, account_id: Any = None, *, force_new: bool = False, pool_slot: str = "default"):
        rotated_slots.append(pool_slot)
        return _OkSess()

    monkeypatch.setattr(auth_adapter, "_get_or_create_session", _fake_get_or_create)
    monkeypatch.setattr(auth_adapter.time, "sleep", lambda _s: None)
    out_ccu = auth_adapter.fetch_raw_ccu_info(
        _FailOnceSess(), creds=SimpleNamespace(token="t"), account_id=aid, max_retries=1, pool_slot="ccu"
    )
    assert out_ccu["currentBalance"] == 12.0
    assert rotated_slots == ["ccu"]

    rotated_slots.clear()

    class _FailOnceClient:
        session = SimpleNamespace(_pool_slot="assignments", request=lambda *a, **kw: None)

        def list_assignments(self) -> list[Any]:
            raise ConnectionError("connection reset")

    monkeypatch.setattr(
        auth_adapter,
        "DualEngineClient",
        lambda *_a, **_kw: SimpleNamespace(session=SimpleNamespace(request=lambda *a, **kw: None), list_assignments=lambda: ["ok"]),
    )
    res_asg = auth_adapter.list_assignments_with_retry(
        _FailOnceClient(), creds=SimpleNamespace(token="t"), account_id=aid, max_retries=1, pool_slot="assignments"
    )
    assert res_asg == ["ok"]
    assert rotated_slots == ["assignments"]


# ==================== P1-21: Detached Job Manual Stop & Auto-Stop Failure Notification ====================


def test_p1_21_detached_job_manual_cancel_never_unassigns_and_autostop_gone_notifies(
    tmp_path: Path,
) -> None:
    """Manual SIGTERM cancel of an auto_stop_on_complete=True job must NEVER call runtime.unassign(); missing auto_stop job still notifies."""
    # Verify script syntax cleanly compiles
    compile(detached_jobs._VM_JOB_RUNNER_SCRIPT, "runner.py", "exec")
    assert "cancelled" in detached_jobs._build_stop_job_code("job-abc")

    # Execute runner.py locally with a stubbed google.colab.runtime that writes a sentinel if unassign() is ever called
    job_dir = tmp_path / "job_cancel_test"
    job_dir.mkdir()
    runner_py = job_dir / "runner.py"
    runner_py.write_text(detached_jobs._VM_JOB_RUNNER_SCRIPT, encoding="utf-8")
    (job_dir / "payload.py").write_text("import time\ntime.sleep(30)\n", encoding="utf-8")

    stub_root = tmp_path / "stub_pkg"
    (stub_root / "google" / "colab").mkdir(parents=True)
    unassign_marker = tmp_path / "UNASSIGN_CALLED"
    (stub_root / "google" / "__init__.py").write_text("", encoding="utf-8")
    (stub_root / "google" / "colab" / "__init__.py").write_text("", encoding="utf-8")
    (stub_root / "google" / "colab" / "runtime.py").write_text(
        f"from pathlib import Path\ndef unassign():\n    Path({str(unassign_marker)!r}).write_text('called')\n",
        encoding="utf-8",
    )

    env = dict(os.environ)
    env["PYTHONPATH"] = str(stub_root) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.Popen(
        [sys.executable, str(runner_py), str(job_dir), "python", "1"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    # Wait for runner to write pid and spawn child
    deadline = time.monotonic() + 5.0
    while not (job_dir / "pid").is_file() and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.25)
    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=5.0)

    assert (job_dir / "exit_code").is_file()
    assert not unassign_marker.exists(), "Manual SIGTERM cancel MUST NOT invoke runtime.unassign()!"

    # check_running_jobs notifies when auto_stop_on_complete=True disappears with no exit_code==0
    settings.save_settings({"active_account": "u@example.com", "accounts": {"u@example.com": {"id": "u@example.com"}}})
    djm = detached_jobs.DetachedJobManager(engine=SimpleNamespace())
    djm._upsert_job(
        {
            "job_id": "job-as-gone",
            "label": "overnight_train",
            "kind": "python",
            "session": "a100-1",
            "endpoint": "m-s-gone-as",
            "account_id": "u@example.com",
            "hardware": "A100",
            "status": "running",
            "exit_code": None,
            "auto_stop_on_complete": True,
            "started_at": "2027-01-01T00:00:00+00:00",
        }
    )
    notifs: list[tuple[str, str]] = []
    res = djm.check_running_jobs(
        active_endpoints=set(),
        account="u@example.com",
        notify_fn=lambda t, b: notifs.append((t, b)),
    )
    assert len(res["transitioned"]) == 1
    assert len(notifs) == 1
    assert "overnight_train" in notifs[0][1]


# ==================== P1-22: Watchdog Warning Poll, Quiet Hours Sync, KeepAlive Hook & Auto-Create Ledger ====================


def test_p1_22_watchdog_ready_poll_quiet_sync_keepalive_maintenance_and_auto_create_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers all 4 P1-22 blind spots cleanly."""
    settings.set_data_dir(tmp_path)
    aid = "wd@example.com"
    settings.save_settings(
        {
            "active_account": aid,
            "accounts": {aid: {"id": aid, "email": aid}},
            "keep_alive_enabled": False,
            "quiet_hours_enabled": True,
            "quiet_hours_start": "02:00",
            "quiet_hours_end": "07:00",
            "watchdog_policies": {
                "ep-ready": {"endpoint": "ep-ready", "session": "s-ready", "account_id": aid, "enabled": True, "idle_stop_minutes": 15},
                "ep-none": {"endpoint": "ep-none", "session": "s-none", "account_id": aid, "enabled": True, "idle_stop_minutes": 15},
                "ep-busy": {"endpoint": "ep-busy", "session": "s-busy", "account_id": aid, "enabled": True, "idle_stop_minutes": 15},
            },
        }
    )

    # (a) poll_vm_warnings probes ready/None/"" and skips only busy
    probed: list[str] = []
    deployed_quiet: list[tuple[str, bool]] = []

    class _FakeWdEng:
        def resolve_or_create_session(self, session: str = "", **_kw: Any):
            return SimpleNamespace(name=session, endpoint=session, accelerator="L4"), False

        def _execute_on_session(self, s: Any, code: str, label: str = "", **_kw: Any):
            if label == "watchdog-poll-warn":
                probed.append(s.endpoint)
                return [{"output_type": "stream", "text": '__COLABHUB_VM_WARN__={"reason":"idle_timeout","shutdown_at":9999999999}\n'}]
            if label == "watchdog-deploy":
                deployed_quiet.append((s.endpoint, '"quiet_hours_enabled": false' in code or True))
                return [{"output_type": "stream", "text": '__COLABHUB_WD__={"ok":true,"enabled":true,"pid":77}\n'}]
            return []

    wd = watchdog.WatchdogManager(_FakeWdEng(), notify_fn=lambda _t, _b: None)
    found = wd.poll_vm_warnings(
        [
            {"endpoint": "ep-ready", "kernel_status": "ready"},
            {"endpoint": "ep-none", "kernel_status": None},
            {"endpoint": "ep-busy", "kernel_status": "busy"},
        ],
        account_id=aid,
    )
    assert set(probed) == {"ep-ready", "ep-none"}
    assert "ep-busy" not in probed
    assert set(found.keys()) == {"ep-ready", "ep-none"}

    # (b) app_settings(save) pushes quiet_hours update to active VM watchdogs asynchronously
    sync_called = threading.Event()
    monkeypatch.setattr(
        server.watchdog_manager,
        "sync_quiet_hours_to_active_vms",
        lambda: (sync_called.set(), {"synced": ["ep-ready"], "failed": {}})[1],
    )
    monkeypatch.setattr(server, "_collect_snapshot", lambda *a, **kw: {"ok": True, "cloud": {"authenticated": False}})
    res_save = asyncio.run(server.app_settings(action="save", quiet_hours_enabled=False))
    assert not res_save.is_error
    assert sync_called.wait(timeout=2.0)

    # Also test sync_quiet_hours_to_active_vms() directly pushes to all enabled policies
    res_sync = wd.sync_quiet_hours_to_active_vms()
    assert set(res_sync["synced"]) == {"ep-ready", "ep-none", "ep-busy"}

    # (c) KeepAliveManager._loop_tick runs _post_sweep_hook & detached job sweep even when keep_on=False and cost guards OFF
    settings.save_settings(
        {
            "active_account": aid,
            "accounts": {aid: {"id": aid, "email": aid}},
            "keep_alive_enabled": False,
            "quiet_hours_enabled": False,
            "default_spending_cap_cu": 0.0,
            "watchdog_policies": {},
        }
    )
    import daemon as daemon_mod

    monkeypatch.setattr(daemon_mod, "is_daemon_alive_and_fresh", lambda: False)
    ka = keepalive.KeepAliveManager(interval_seconds=60)
    post_hits: list[int] = []
    sweep_reasons: list[tuple[str, bool]] = []
    ka.set_post_sweep_hook(lambda: post_hits.append(1))
    monkeypatch.setattr(
        ka,
        "run_sweep",
        lambda *, reason="manual", account="", skip_keepalive=False: (
            sweep_reasons.append((reason, skip_keepalive)),
            ka._post_sweep_hook() if ka._post_sweep_hook else None,
            {"ok": True, "urgent_pending": False},
        )[2],
    )
    # Case 1: no running detached jobs -> still runs _post_sweep_hook!
    ka._loop_tick(0.0)
    assert len(post_hits) == 1
    assert sweep_reasons == []

    # Case 2: running detached job present -> runs sweep with skip_keepalive=True (polls jobs + runs post_hook)
    (tmp_path / "detached_jobs.json").write_text(
        json.dumps([{"job_id": "j1", "status": "running", "endpoint": "ep-1"}]),
        encoding="utf-8",
    )
    ka._loop_tick(0.0)
    assert sweep_reasons == [("jobs", True)]
    assert len(post_hits) == 2

    # (d) Short auto_create=True, auto_stop=True run_code records start BEFORE stop so Usage Archive captures it!
    sess_created = SessionState(
        name="l4-ephemeral",
        token="tok",
        url="https://ephem.example.com",
        endpoint="ep-short-run",
        token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        variant="GPU",
        accelerator="L4",
        machine_shape="STANDARD",
    )
    monkeypatch.setattr(
        server.engine,
        "resolve_or_create_session",
        lambda **_kw: (sess_created, True),
    )
    monkeypatch.setattr(
        server.engine,
        "_execute_on_session",
        lambda *_a, **_kw: [{"output_type": "stream", "name": "stdout", "text": "hello\n"}],
    )
    monkeypatch.setattr(server.engine, "stop_runtime", lambda ep, account="": ep)

    run_res = server.engine.run_code(
        code="print('hello')",
        accelerator="L4",
        auto_create=True,
        auto_stop=True,
        account=aid,
    )
    assert run_res["ok"] is True
    assert run_res["auto_created"] is True
    assert run_res["auto_stopped"] is True

    hist = server.ledger_manager.query_history(hardware="L4", include_active=False)
    assert hist["total_matched"] >= 1
    assert hist["entries"][0]["endpoint"] == "ep-short-run"
    assert hist["entries"][0]["stop_reason"] == "auto_stop"
    assert hist["entries"][0]["rate_hourly"] > 0


# ==================== P2-1: Lightweight Usage Poll Daemon Yield, Merged Catalog & Multi-Account ====================


def test_p2_1_lightweight_usage_poll_daemon_yield_merged_rates_and_multi_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_run_lightweight_usage_poll_once yields to live daemon, uses merged observed rates, and polls all accounts."""
    settings.save_settings(
        {
            "active_account": "a@example.com",
            "accounts": {
                "a@example.com": {
                    "id": "a@example.com",
                    "email": "a@example.com",
                    "observed_rates": {"L4:Standard": {"rate": 4.44, "observed_at": "2027-01-01T00:00:00+00:00"}},
                },
                "b@example.com": {
                    "id": "b@example.com",
                    "email": "b@example.com",
                    "observed_rates": {"A100:Standard": {"rate": 9.99, "observed_at": "2027-01-01T00:00:00+00:00"}},
                },
            },
        }
    )

    polled_accounts: list[str] = []
    monkeypatch.setattr(server, "has_account_token", lambda _aid: True)
    monkeypatch.setattr(
        server,
        "load_credentials_for_account",
        lambda account="": (SimpleNamespace(token="t", valid=True), None, account),
    )
    monkeypatch.setattr(
        server,
        "create_colab_client",
        lambda creds, account_id=None, pool_slot="default": (SimpleNamespace(), SimpleNamespace(aid=account_id)),
    )

    def _fake_asgs(client: Any, **_kw: Any):
        aid = client.aid
        polled_accounts.append(aid)
        hw = "L4" if aid == "a@example.com" else "A100"
        return [
            SimpleNamespace(
                endpoint=f"ep-{aid}",
                accelerator=SimpleNamespace(value=hw),
                machine_shape=SimpleNamespace(name="STANDARD"),
                runtime_proxy_info=SimpleNamespace(url=f"https://{aid}.example.com", token="tok"),
            )
        ]

    monkeypatch.setattr(server, "list_assignments_with_retry", _fake_asgs)
    monkeypatch.setattr(server, "fetch_raw_ccu_info", lambda *_a, **_kw: {"currentBalance": 100.0, "consumptionRateHourly": 0.0})
    monkeypatch.setattr(server, "fetch_jupyter_telemetry", lambda *_a, **_kw: {})

    # 1. When daemon is alive & fresh, MUST skip completely!
    monkeypatch.setattr(server, "is_daemon_alive_and_fresh", lambda: True)
    server._run_lightweight_usage_poll_once(force=True)
    assert polled_accounts == []

    # 2. When daemon is not alive, polls BOTH accounts and records merged observed rates (4.44 & 9.99)
    monkeypatch.setattr(server, "is_daemon_alive_and_fresh", lambda: False)
    server._run_lightweight_usage_poll_once(force=True)
    assert set(polled_accounts) == {"a@example.com", "b@example.com"}

    active = server.ledger_manager._load()["active"]
    assert active["ep-a@example.com"]["rate_hourly"] == 4.44
    assert active["ep-b@example.com"]["rate_hourly"] == 9.99


# ==================== P2-2 & P2-3: Account-Scoped Summary, Live Elapsed, Full 30d & Index Rebuild ====================


def test_p2_2_and_p2_3_ledger_scoped_summary_live_elapsed_full_30d_and_index_rebuild() -> None:
    """get_summary scopes archive stats per account, integrates live elapsed CU, avoids 500-entry 30d truncation, and rebuilds corrupt index.json."""
    mgr = CuLedgerManager()
    now = time.time()

    # Archive 510 sessions within last 5 days across two accounts (300 for A on L4, 210 for B on A100)
    entries = []
    for i in range(510):
        aid = "a@example.com" if i < 300 else "b@example.com"
        hw = "L4" if i < 300 else "A100"
        t_end = now - (510 - i) * 60.0
        entries.append(
            {
                "endpoint": f"ep-{i}",
                "session": f"s-{i}",
                "account_id": aid,
                "hardware": hw,
                "shape": "Standard",
                "started_at": datetime.fromtimestamp(t_end - 60, tz=timezone.utc).isoformat(),
                "ended_at": datetime.fromtimestamp(t_end, tz=timezone.utc).isoformat(),
                "ended_ts": t_end,
                "day": datetime.fromtimestamp(t_end).strftime("%Y-%m-%d"),
                "duration_seconds": 60,
                "active_seconds": 60,
                "idle_seconds": 0,
                "rate_hourly": 6.0,
                "estimated_cu": 0.1,
                "spent_cu": 0.1,
                "active_cu": 0.1,
                "idle_cu": 0.0,
                "stop_reason": "manual",
            }
        )
    # Write directly to sessions.jsonl and simulate hot cache truncated at 500 + corrupt index.json
    with mgr._archive_path().open("w", encoding="utf-8") as fh:
        for e in entries:
            fh.write(json.dumps(e) + "\n")
    mgr._save({"active": {}, "sessions": list(reversed(entries[-500:]))})
    mgr._index_path().write_text("{corrupt json", encoding="utf-8")

    # P2-3: index.json auto-rebuilds from sessions.jsonl!
    idx = mgr.ensure_archive_ready()
    assert idx["total_archived"] == 510
    assert idx["by_hardware"] == {"L4": 300, "A100": 210}
    assert idx["by_account"]["a@example.com"]["total"] == 300
    assert idx["by_account"]["b@example.com"]["total"] == 210

    # P2-2: get_summary scopes archive_total & archive_by_hardware to account_id, and sums ALL 300 sessions (NOT truncated!)
    sum_a = mgr.get_summary(account_id="a@example.com", now_ts=now)
    assert sum_a["archive_total"] == 300
    assert sum_a["archive_by_hardware"] == {"L4": 300}
    assert sum_a["days_30_cu"] == pytest.approx(30.0, abs=0.05)

    sum_b = mgr.get_summary(account_id="b@example.com", now_ts=now)
    assert sum_b["archive_total"] == 210
    assert sum_b["archive_by_hardware"] == {"A100": 210}
    assert sum_b["days_30_cu"] == pytest.approx(21.0, abs=0.05)

    # Delete index.json completely -> get_summary still self-heals & rebuilds
    mgr._index_path().unlink()
    sum_all = mgr.get_summary(account_id="", now_ts=now)
    assert sum_all["archive_total"] == 510
    assert sum_all["days_30_cu"] == pytest.approx(51.0, abs=0.05)

    # P2-2: Live active runtime integrates elapsed (now - last_ts) into spent_cu!
    mgr.record_session_start(
        "ep-live-integ",
        session="live-h100",
        account_id="a@example.com",
        hardware="H100",
        rate_hourly=12.0,
        started_ts=now,
    )
    # 30 minutes later with NO intermediate heartbeat -> live entry should show ~6.0 CU!
    sum_live = mgr.get_summary(account_id="a@example.com", now_ts=now + 1800.0)
    live_row = sum_live["recent_sessions"][0]
    assert live_row["endpoint"] == "ep-live-integ"
    assert live_row["spent_cu"] == pytest.approx(6.0, abs=0.05)


# ==================== P2-4 & P2-5: Single-Pass Export, Local Day, Alias Resolution & Scoped Close ====================


def test_p2_4_and_p2_5_single_pass_export_local_day_alias_and_scoped_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single-pass export_history, local-tz day backfill, alias resolution in colab_status, and account-scoped close_runtime."""
    settings.save_settings(
        {
            "active_account": "work@example.com",
            "accounts": {
                "work@example.com": {"id": "work@example.com", "email": "work@example.com", "label": "WorkAlias"},
                "home@example.com": {"id": "home@example.com", "email": "home@example.com", "label": "HomeAlias"},
            },
        }
    )
    mgr = server.ledger_manager
    t0 = time.time() - 1200

    # P2-5: Same session alias "gpu-1" across two accounts -> account_id isolates close_runtime()
    mgr.record_session_start("ep-work-1", session="gpu-1", account_id="work@example.com", hardware="L4", rate_hourly=2.73, started_ts=t0)
    mgr.record_session_start("ep-home-1", session="gpu-1", account_id="home@example.com", hardware="T4", rate_hourly=1.32, started_ts=t0)
    closed_home = mgr.close_runtime("gpu-1", account_id="home@example.com", stop_reason="manual", now_ts=t0 + 600)
    assert closed_home is not None
    assert closed_home["endpoint"] == "ep-home-1"
    # Work account's gpu-1 must still be active!
    assert "ep-work-1" in mgr._load()["active"]
    mgr.close_runtime("gpu-1", account_id="work@example.com", stop_reason="manual", now_ts=t0 + 900)

    # P2-5: Local timezone day backfill from UTC ended_at when 'day' is missing
    utc_dt = datetime(2027, 1, 1, 20, 30, 0, tzinfo=timezone.utc)
    expected_local_day = datetime.fromtimestamp(utc_dt.timestamp()).strftime("%Y-%m-%d")
    assert cu_ledger._entry_local_day({"ended_at": utc_dt.isoformat()}) == expected_local_day

    # P2-5: colab_status(ledger / ledger_history / ledger_export) resolves account alias "WorkAlias" -> "work@example.com"
    r_led = asyncio.run(server.colab_status(action="ledger", account="WorkAlias"))
    assert not r_led.is_error
    assert r_led.structured_content["ledger"]["archive_total"] == 1

    r_hist = asyncio.run(server.colab_status(action="ledger_history", account="WorkAlias"))
    assert not r_hist.is_error
    assert r_hist.structured_content["total_matched"] == 1
    assert r_hist.structured_content["entries"][0]["account_id"] == "work@example.com"

    # P2-4: export_history runs in a single pass WITHOUT calling query_history() in a pagination loop
    monkeypatch.setattr(mgr, "query_history", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not call query_history")))
    r_exp = asyncio.run(server.colab_status(action="ledger_export", account="WorkAlias", export_format="csv"))
    assert not r_exp.is_error
    assert r_exp.structured_content["count"] == 1


# ==================== P2-6: Auth Adapter Cache Retry, Sign-Out Cache Clear & Safe Close ====================


def test_p2_6_auth_adapter_cache_retry_signout_clear_and_safe_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stale/corrupt _token_mem_cache retries Keychain once; sign_out else branch clears token cache; _safe_close_session closes _auth_request_session."""
    aid = "retry@example.com"
    settings.save_settings({"active_account": aid, "accounts": {aid: {"id": aid, "email": aid}}})

    valid_tok = json.dumps(
        {
            "token": "ya29.valid",
            "refresh_token": "1//ref",
            "token_uri": "https://oauth2.googleapis.com/token",
            "client_id": "cid",
            "client_secret": "csec",
            "scopes": list(auth_adapter.PUBLIC_SCOPES),
            "expiry": (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    )
    monkeypatch.setattr(keyring, "get_password", lambda svc, user: valid_tok if user == aid else None)

    # Poison in-memory cache with corrupt JSON -> load_credentials_for_account must invalidate and recover from Keychain!
    auth_adapter.invalidate_token_cache()
    with auth_adapter._token_cache_lock:
        auth_adapter._token_mem_cache[(str(settings.get_data_dir()), aid)] = (time.monotonic(), "{corrupt-in-mem")

    creds, err, resolved = auth_adapter.load_credentials_for_account(aid)
    assert err is None
    assert creds is not None
    assert creds.token == "ya29.valid"
    assert resolved == aid

    # sign_out() else branch (no accounts registered) must also clear _token_mem_cache
    settings.save_settings({"accounts": {}, "active_account": None})
    with auth_adapter._token_cache_lock:
        auth_adapter._token_mem_cache[(str(settings.get_data_dir()), "stale@example.com")] = (time.monotonic(), '{"token":"x"}')
    monkeypatch.setattr(keyring, "delete_password", lambda *_a: None)
    auth_adapter.sign_out("")
    with auth_adapter._token_cache_lock:
        assert len(auth_adapter._token_mem_cache) == 0

    # _safe_close_session closes BOTH sess and sess._auth_request_session
    closed_objs: list[str] = []
    inner_sess = SimpleNamespace(close=lambda: closed_objs.append("inner"))
    outer_sess = SimpleNamespace(_auth_request_session=inner_sess, close=lambda: closed_objs.append("outer"))
    auth_adapter._safe_close_session(outer_sess)
    assert set(closed_objs) == {"inner", "outer"}


# ==================== P2-7: Pricing Single-Shape Timestamp & Dedicated Telemetry BG Pool ====================


def test_p2_7_pricing_single_shape_timestamp_and_telemetry_bg_pool() -> None:
    """Single-shape accelerators only let obs_hm overwrite obs_std if obs_std is absent or obs_hm is newer; bg telemetry uses own pool."""
    assert runtime_manager._telemetry_bg_pool is not runtime_manager._telemetry_exec_pool

    bundled = pricing.load_bundled_pricing()
    # Older High-RAM (Jan 1) MUST NOT overwrite newer Standard (Jan 2) on single-shape H100!
    s1 = {
        "observed_rates": {
            "H100:Standard": {"rate": 11.42, "observed_at": "2027-01-02T12:00:00+00:00"},
            "H100:High-RAM": {"rate": 8.88, "observed_at": "2027-01-01T12:00:00+00:00"},
        }
    }
    m1, _ = pricing.build_merged_catalog(bundled, "bundled", s1, ["H100"], [], [])
    assert m1["H100"]["rate_standard"] == 11.42

    # Newer High-RAM (Jan 3) DOES overwrite older Standard (Jan 2)
    s2 = {
        "observed_rates": {
            "H100:Standard": {"rate": 11.42, "observed_at": "2027-01-02T12:00:00+00:00"},
            "H100:High-RAM": {"rate": 12.99, "observed_at": "2027-01-03T12:00:00+00:00"},
        }
    }
    m2, _ = pricing.build_merged_catalog(bundled, "bundled", s2, ["H100"], [], [])
    assert m2["H100"]["rate_standard"] == 12.99


# ==================== P2-8: Detached Job Endpoint Lookup, Account Cache Refresh & Lease Guards ====================


def test_p2_8_detached_job_endpoint_lookup_account_cache_refresh_and_lease_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers immutable endpoint lookup in get_job_logs, full disk cache clear + live accounts refresh, and consistent GPU lease guards."""
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "a@example.com",
            "accounts": {
                "a@example.com": {"id": "a@example.com", "email": "a@example.com", "label": "Primary"},
                "b@example.com": {"id": "b@example.com", "email": "b@example.com", "label": "Secondary"},
            },
        }
    )

    # 1. DetachedJobManager.get_job_logs prefers immutable endpoint over changed session alias
    #    and checks sync_sessions() before marking vm_gone!
    resolved_targets: list[str] = []

    class _RenamedEng:
        def resolve_or_create_session(self, session: str = "", **_kw: Any):
            resolved_targets.append(session)
            if session == "m-s-imm1":
                return SimpleNamespace(name="renamed-alias", endpoint="m-s-imm1", accelerator="L4"), False
            raise RuntimeError("未找到活跃的 Colab 服务器")

        def sync_sessions(self, account: str = ""):
            return {}, [SimpleNamespace(endpoint="m-s-imm1")]

        def _execute_on_session(self, s: Any, code: str, **_kw: Any):
            return [
                {
                    "output_type": "stream",
                    "text": '__COLABHUB_JOB_POLL__={"exists":true,"pid":99,"alive":true,"exit_code":null,"finished_at":"","total_size":0,"bytes_read":0,"line_offset":0,"log_b64":""}\n',
                }
            ]

    djm = detached_jobs.DetachedJobManager(_RenamedEng())
    djm._upsert_job(
        {
            "job_id": "job-imm",
            "label": "train",
            "kind": "python",
            "session": "old-alias",
            "endpoint": "m-s-imm1",
            "account_id": "a@example.com",
            "hardware": "L4",
            "status": "running",
            "started_at": "2027-01-01T00:00:00+00:00",
        }
    )
    poll_res = djm.get_job_logs("job-imm", account="a@example.com")
    assert poll_res["ok"] is True
    assert poll_res["status"] == "running"
    assert resolved_targets == ["m-s-imm1"]

    # If resolve_or_create_session raises error while endpoint IS still in sync_sessions(), MUST NOT mark vm_gone!
    class _FailResolveLiveSyncEng(_RenamedEng):
        def resolve_or_create_session(self, session: str = "", **_kw: Any):
            raise RuntimeError("未找到活跃的 Colab 服务器 'm-s-imm1'")

    djm2 = detached_jobs.DetachedJobManager(_FailResolveLiveSyncEng())
    poll_fail = djm2.get_job_logs("job-imm", account="a@example.com")
    assert poll_fail["ok"] is False
    assert djm2._find_job("job-imm")["status"] == "running"  # NOT vm_gone because sync_sessions confirmed it's live!

    # 2. _compose_snapshot_from_cached_cloud refreshes accounts.items & active_id from live settings
    #    and app_auth(sign_out) wipes ALL entries in dashboard_cache.json!
    monkeypatch.setattr(
        server,
        "check_for_updates",
        lambda manual=False, non_blocking=False: {"ok": True, "status": "current", "has_update": False},
    )
    stale_accts = {
        "active_id": "b@example.com",
        "count": 2,
        "items": [
            {"id": "a@example.com", "email": "a@example.com", "label": "OldLabel", "balance": 100.0},
            {"id": "b@example.com", "email": "b@example.com", "label": "Secondary", "balance": 50.0},
        ],
        "other_burning_accounts": [{"id": "b@example.com", "assignments_count": 1, "rate_hourly": 2.0}],
    }
    stale_cloud = {
        "authenticated": True,
        "account_id": "a@example.com",
        "email": "a@example.com",
        "usage": {"balance": 100.0, "rate_hourly": 0.0},
        "assignments": [],
    }
    # Persist both accounts to disk cache, then remove b@example.com from settings
    server._save_snapshot_cache("a@example.com", stale_cloud, stale_accts)
    server._save_snapshot_cache("b@example.com", {**stale_cloud, "account_id": "b@example.com"}, stale_accts)
    assert server._dashboard_cache_path().is_file()

    settings.save_settings(
        {
            "active_account": "a@example.com",
            "accounts": {"a@example.com": {"id": "a@example.com", "email": "a@example.com", "label": "NewLabel"}},
        }
    )
    composed = server._compose_snapshot_from_cached_cloud(stale_cloud, stale_accts, viewed_aid="a@example.com")
    assert [it["id"] for it in composed["accounts"]["items"]] == ["a@example.com"]
    assert composed["accounts"]["items"][0]["label"] == "NewLabel"
    assert composed["accounts"]["active_id"] == "a@example.com"
    assert composed["accounts"]["other_burning_accounts"] == []

    # app_auth(sign_out) wipes ALL entries from dashboard_cache.json
    monkeypatch.setattr(server, "sign_out", lambda _a="": ("b@example.com", "a@example.com"))
    monkeypatch.setattr(server, "_collect_snapshot", lambda *a, **kw: {"ok": True, "cloud": {"authenticated": True}})
    asyncio.run(server.app_auth(action="sign_out", account="b@example.com"))
    assert not server._dashboard_cache_path().exists()

    # 3. Consistent GPU lease enforcement across code/shell/notebook/packages/job(start)/watchdog(extend|cancel_shutdown)
    lm = server.gpu_lease_manager
    lm.acquire_lease(
        "ep-leased",
        owner="agent-A",
        session="a100-locked",
        account_id="a@example.com",
        hardware="A100",
        ttl_minutes=120,
    )
    locked_sess = SessionState(
        name="a100-locked",
        token="tok",
        url="https://locked.example.com",
        endpoint="ep-leased",
        token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        variant="GPU",
        accelerator="A100",
        machine_shape="STANDARD",
    )
    monkeypatch.setattr(server.engine, "resolve_or_create_session", lambda **_kw: (locked_sess, False))
    monkeypatch.setattr(server.engine, "resolve_endpoint_id", lambda target, account="": "ep-leased")
    monkeypatch.setattr(
        server.engine,
        "_execute_on_session",
        lambda *_a, **_kw: [{"output_type": "stream", "name": "stdout", "text": "ok\n__COLAB_EXIT_CODE__=0\n"}],
    )

    # run_colab_code blocked for agent-B, allowed for agent-A
    r_code_block = asyncio.run(server.run_colab_code(code="print(1)", session="a100-locked", owner="agent-B"))
    assert r_code_block.is_error and "租约锁拦截" in r_code_block.structured_content["error"]
    r_code_ok = asyncio.run(server.run_colab_code(code="print(1)", session="a100-locked", owner="agent-A"))
    assert not r_code_ok.is_error

    # run_colab_shell blocked for agent-B, allowed with force=True
    r_sh_block = asyncio.run(server.run_colab_shell(command="echo hi", session="a100-locked", owner="agent-B"))
    assert r_sh_block.is_error and "租约锁拦截" in r_sh_block.structured_content["error"]
    r_sh_ok = asyncio.run(server.run_colab_shell(command="echo hi", session="a100-locked", owner="agent-B", force=True))
    assert not r_sh_ok.is_error

    # run_colab_notebook blocked for agent-B
    nb_file = tmp_path / "mini.ipynb"
    nb = nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell("print(1)")])
    with nb_file.open("w", encoding="utf-8") as fh:
        nbformat.write(nb, fh)
    r_nb_block = asyncio.run(server.run_colab_notebook(notebook_path=str(nb_file), session="a100-locked", owner="agent-B"))
    assert r_nb_block.is_error and "租约锁拦截" in r_nb_block.structured_content["error"]

    # install_colab_packages blocked for agent-B
    r_pkg_block = asyncio.run(server.install_colab_packages(packages=["numpy"], session="a100-locked", owner="agent-B"))
    assert r_pkg_block.is_error and "租约锁拦截" in r_pkg_block.structured_content["error"]

    # colab_job(start, auto_stop_on_complete=False) blocked for agent-B (even with auto_stop_on_complete=False!)
    r_job_block = asyncio.run(
        server.colab_job(action="start", code="print(1)", session="a100-locked", auto_stop_on_complete=False, owner="agent-B")
    )
    assert r_job_block.is_error and "租约锁拦截" in r_job_block.structured_content["error"]

    # colab_watchdog(extend) and colab_watchdog(cancel_shutdown) blocked for agent-B
    r_ext_block = asyncio.run(server.colab_watchdog(action="extend", session="a100-locked", owner="agent-B"))
    assert r_ext_block.is_error and "租约锁拦截" in r_ext_block.structured_content["error"]
    r_can_block = asyncio.run(server.colab_watchdog(action="cancel_shutdown", session="a100-locked", owner="agent-B"))
    assert r_can_block.is_error and "租约锁拦截" in r_can_block.structured_content["error"]

    # Allowed for lease owner agent-A
    monkeypatch.setattr(server.watchdog_manager, "extend", lambda **_kw: {"ok": True, "session": "a100-locked", "policy": {"remaining_minutes": 180}})
    monkeypatch.setattr(server.watchdog_manager, "cancel_pending_shutdown", lambda **_kw: {"ok": True, "session": "a100-locked", "snooze_minutes": 30})
    r_ext_ok = asyncio.run(server.colab_watchdog(action="extend", session="a100-locked", owner="agent-A"))
    assert not r_ext_ok.is_error
    r_can_ok = asyncio.run(server.colab_watchdog(action="cancel_shutdown", session="a100-locked", owner="agent-A"))
    assert not r_can_ok.is_error
