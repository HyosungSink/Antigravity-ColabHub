"""Regression tests for v1.6.4 Web Sniper silent-downgrade auto-release and '会话太多' handling."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

SERVER_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SERVER_DIR.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import gpu_leases
import settings
import sniper_heatmap
import sniper_logs
import web_sniper_bridge


def _make_assignment(endpoint: str, accelerator: str, runtime_name: str = "") -> SimpleNamespace:
    acc_obj = SimpleNamespace(value=accelerator)
    return SimpleNamespace(
        endpoint=endpoint,
        accelerator=acc_obj,
        runtime_name=runtime_name,
        variant=SimpleNamespace(name="GPU" if accelerator != "NONE" else "DEFAULT"),
        machine_shape=SimpleNamespace(name="STANDARD"),
        runtime_proxy_info=SimpleNamespace(
            token="tok", url="https://proxy.example.invalid", expires_at=lambda: 9999999999
        ),
    )


def _setup_account(tmp_path: Path) -> None:
    settings.set_data_dir(tmp_path)
    settings.update_settings(
        lambda s: s.update(
            {
                "active_account": "u@example.com",
                "accounts": {
                    "u@example.com": {
                        "email": "u@example.com",
                        "label": "u@example.com",
                    }
                },
            }
        )
    )


def test_auto_release_newly_downgraded_gpu_protects_baseline_managed_and_leased(tmp_path: Path):
    """WebSniperManager auto-releases newly spawned downgraded GPUs while strictly protecting baseline, managed, and leased runtimes."""
    _setup_account(tmp_path)

    baseline_a100 = _make_assignment("ep-baseline-a100", "A100", "runtimes/r-base")
    managed_l4 = _make_assignment("ep-managed-l4", "L4", "runtimes/r-managed")
    leased_t4 = _make_assignment("ep-leased-t4", "T4", "runtimes/r-leased")
    downgraded_t4 = _make_assignment("ep-downgraded-t4", "T4", "runtimes/r-down-t4")
    downgraded_l4 = _make_assignment("ep-downgraded-l4", "L4", "runtimes/r-down-l4")

    # Initially only baseline_a100 exists before watching starts
    live_list: list[SimpleNamespace] = [baseline_a100]
    unassigned: list[tuple[str, str, str]] = []

    engine = MagicMock()
    managed_store = MagicMock()
    managed_store.list.return_value = {
        "user-l4": SimpleNamespace(endpoint="ep-managed-l4"),
    }
    engine._state_store.return_value = managed_store

    # Register an active GPU lease on ep-leased-t4
    gpu_leases.GpuLeaseManager().acquire_lease(
        endpoint="ep-leased-t4",
        session="leased-t4",
        owner="agent-worker-1",
        account_id="u@example.com",
        hardware="T4",
    )

    mgr = web_sniper_bridge.WebSniperManager(
        engine=engine,
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _aid: list(live_list),
        unassign_endpoint_fn=lambda aid, ep, rn: (unassigned.append((aid, ep, rn)) or True),
        open_url_fn=lambda _u, _bg=False: False,
        preferred_port=0,
        auto_start_bridge=False,
    )
    try:
        mgr.start_watch(accelerator="H100", account="u@example.com")
        # Stop background worker thread so we drive _scan_and_adopt_once deterministically
        with mgr._lock:
            mgr._stop_event.set()
            run_id = mgr._run_id

        # Now Colab Web silently downgrades two H100 attempts into T4 and L4 alongside managed & leased runtimes
        live_list.extend([managed_l4, leased_t4, downgraded_t4, downgraded_l4])

        adopted = mgr._scan_and_adopt_once(run_id, source="poll")
        assert adopted is False

        # Only the two newly-spawned unprotected downgraded GPUs must be released!
        released_eps = [ep for (_aid, ep, _rn) in unassigned]
        assert released_eps == ["ep-downgraded-t4", "ep-downgraded-l4"]
        assert ("u@example.com", "ep-downgraded-t4", "runtimes/r-down-t4") in unassigned
        assert ("u@example.com", "ep-downgraded-l4", "runtimes/r-down-l4") in unassigned

        st = mgr.get_status()
        assert st["downgrade_releases"] == 2
        assert any("静默降级为 T4" in row["message"] for row in st["logs"])
        assert any("静默降级为 L4" in row["message"] for row in st["logs"])

        # Full per-chip archive under H100.jsonl captures both releases
        h100_archive = sniper_logs.query_sniper_logs(hardware="H100", mode="web")
        assert any("静默降级为 T4" in e["message"] for e in h100_archive["entries"])
        assert any("静默降级为 L4" in e["message"] for e in h100_archive["entries"])

        # Heatmap records 2 misses for H100
        hm = sniper_heatmap.get_heatmap_summary()
        assert hm["total_attempts"] == 2
        assert hm["total_hits"] == 0
    finally:
        mgr.shutdown()


def test_allowed_fallback_card_is_not_released_as_downgrade(tmp_path: Path):
    """When user explicitly configures fallback H100 -> A100, a new A100 is adopted and NEVER auto-released."""
    _setup_account(tmp_path)

    live_list: list[SimpleNamespace] = []
    unassigned: list[tuple[str, str, str]] = []

    engine = MagicMock()
    engine._state_store.return_value = MagicMock(list=MagicMock(return_value={}))
    engine.adopt_web_assignment.return_value = (
        SimpleNamespace(
            name="a100-web",
            endpoint="ep-fallback-a100",
            hardware="A100",
            accelerator="A100",
            machine_shape="STANDARD",
            url="https://proxy.example.invalid",
        ),
        {"gpu_vram_total_gb": 40.0, "gpu_name": "NVIDIA A100-SXM4-40GB"},
    )

    mgr = web_sniper_bridge.WebSniperManager(
        engine=engine,
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _aid: list(live_list),
        unassign_endpoint_fn=lambda aid, ep, rn: (unassigned.append((aid, ep, rn)) or True),
        open_url_fn=lambda _u, _bg=False: False,
        preferred_port=0,
        auto_start_bridge=False,
    )
    try:
        mgr.start_watch(accelerator="H100", fallback_accelerators="A100", account="u@example.com")
        with mgr._lock:
            mgr._stop_event.set()
            run_id = mgr._run_id

        live_list.append(_make_assignment("ep-fallback-a100", "A100", "runtimes/r-fb"))
        adopted = mgr._scan_and_adopt_once(run_id, source="poll")
        assert adopted is True
        assert unassigned == []
        assert mgr.get_status()["downgrade_releases"] == 0
    finally:
        mgr.shutdown()


def test_extension_too_many_sessions_heartbeat_triggers_immediate_recovery(tmp_path: Path):
    """Heartbeat reporting 'too_many_sessions' sweeps downgraded GPUs and returns recovered_downgraded without double-counting misses."""
    _setup_account(tmp_path)

    live_list: list[SimpleNamespace] = []
    unassigned: list[tuple[str, str, str]] = []

    engine = MagicMock()
    engine._state_store.return_value = MagicMock(list=MagicMock(return_value={}))

    mgr = web_sniper_bridge.WebSniperManager(
        engine=engine,
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _aid: list(live_list),
        unassign_endpoint_fn=lambda aid, ep, rn: (unassigned.append((aid, ep, rn)) or True),
        open_url_fn=lambda _u, _bg=False: False,
        preferred_port=0,
        auto_start_bridge=False,
    )
    try:
        mgr.start_watch(accelerator="H100", account="u@example.com")
        with mgr._lock:
            mgr._stop_event.set()

        # A silently downgraded L4 sits active while Colab pops "会话太多"
        live_list.append(_make_assignment("ep-down-l4", "L4", "runtimes/r-down-l4"))

        resp = mgr.on_extension_heartbeat(
            {
                "state": "sniping",
                "reply_status": "too_many_sessions",
                "outcome": "miss",
                "attempt": 5,
                "current_target": "H100",
                "too_many_sessions": True,
                "cleanup_downgraded": True,
                "downgraded_to": "L4",
                "extension_version": "1.6.4",
                "message": "Colab 弹出「会话太多」上限提示（同时检测到静默降级为 L4），已关闭弹窗并通知后端检查清理降级会话",
            }
        )

        assert resp["recovered_downgraded"] == 1
        assert [ep for (_a, ep, _r) in unassigned] == ["ep-down-l4"]

        # Miss is recorded ONCE (from the heartbeat, not double-counted by cleanup_downgraded_runtimes)
        hm = sniper_heatmap.get_heatmap_summary()
        assert hm["total_attempts"] == 1
        assert hm["total_hits"] == 0
    finally:
        mgr.shutdown()


def test_extension_state_exposes_backend_downgraded_hardwares(tmp_path: Path):
    """get_extension_state exposes non-baseline downgraded GPUs so content.js never misclicks when toolbar hides model name."""
    _setup_account(tmp_path)

    baseline_t4 = _make_assignment("ep-base-t4", "T4", "runtimes/r-base")
    down_l4 = _make_assignment("ep-new-l4", "L4", "runtimes/r-l4")
    live_list = [baseline_t4]

    mgr = web_sniper_bridge.WebSniperManager(
        engine=MagicMock(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _aid: list(live_list),
        unassign_endpoint_fn=lambda _a, _e, _r: True,
        open_url_fn=lambda _u, _bg=False: False,
        preferred_port=0,
        auto_start_bridge=False,
    )
    try:
        mgr.start_watch(accelerator="H100", account="u@example.com")
        with mgr._lock:
            mgr._stop_event.set()

        live_list.append(down_l4)
        st = mgr.get_extension_state()
        assert st["backend_has_new_gpu"] is False
        assert st["backend_downgraded_hardwares"] == ["L4"]
        assert "L4" in st["backend_active_hardwares"]
        # Pre-existing baseline T4 must NOT be listed in backend_downgraded_hardwares
        assert "T4" not in st["backend_downgraded_hardwares"]
    finally:
        mgr.shutdown()


def test_extension_content_and_background_guard_ordering():
    """Verify extension/content.js checks '会话太多', Manage Sessions auto-cleanup, and anti-misclick conn.connected guard BEFORE openChangeRuntimeDialog."""
    content_js = (REPO_ROOT / "extension" / "content.js").read_text(encoding="utf-8")
    bg_js = (REPO_ROOT / "extension" / "background.js").read_text(encoding="utf-8")
    manifest = json.loads((REPO_ROOT / "extension" / "manifest.json").read_text(encoding="utf-8"))

    assert manifest["version"] == "1.7.10"
    assert 'EXT_VERSION = "1.7.10"' in bg_js

    # Key handlers present in content.js
    for symbol in (
        "function detectTooManySessionsDialog()",
        "function detectDowngradeToast()",
        "function getConnectWidgetMeta()",
        "function detectManageSessionsDialog()",
        "function classifySessionRowForCleanup(",
        "async function autoCleanManageSessionsDialog(",
        "async function confirmRuntimeChangeDialog()",
        "async function disconnectAndDeleteCurrentRuntime()",
        "async function handleUnwantedDowngrade(",
        "async function handleTooManySessions(",
        "function resolveBackendHwHint(",
        "所选的 gpu 类型不可用",
        "会话太多",
        "too many sessions",
        "管理会话",
        "断开连接并删除运行时",
    ):
        assert symbol in content_js, f"Missing expected symbol/pattern in content.js: {symbol}"

    # Verify ordering inside runAttempt:
    # 1. detectTooManySessionsDialog & detectBackendErrorDialog come BEFORE conn.connecting
    # 2. Anti-misclick `if (conn.connected)` guard comes BEFORE openChangeRuntimeDialog()
    run_body = content_js.split("async function runAttempt(", 1)[1]
    idx_too_many = run_body.index("detectTooManySessionsDialog()")
    idx_stale_err = run_body.index("detectBackendErrorDialog()")
    idx_conn_guard = run_body.index("if (conn.connected)")
    idx_connecting = run_body.index("if (conn.connecting)")
    idx_open_change = run_body.index("await openChangeRuntimeDialog()")
    assert idx_too_many < idx_connecting
    assert idx_stale_err < idx_connecting
    assert idx_conn_guard < idx_open_change

    # Verify background.js passes allowedTargets & backendHints, triggers cleanup_downgraded, and handles autoCleanedSessions
    for symbol in (
        "allowedTargets: targets",
        "backendHints",
        "downgradedHardwares",
        "cleanup_downgraded = true",
        "auto_cleaned_sessions",
        "autoCleanedSessions",
        "recovered_downgraded",
        "tooManySessionsStreak",
        'reason: "too_many_sessions"',
    ):
        assert symbol in bg_js, f"Missing expected symbol in background.js: {symbol}"
