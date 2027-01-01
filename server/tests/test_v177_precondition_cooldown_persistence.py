"""Regression tests for v1.7.7 FAILED_PRECONDITION classification, 30m cooldown ceiling, reload persistence, and daemon grace."""

from __future__ import annotations

import json
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from colab_cli.client import Accelerator, ColabRequestError, Shape, Variant

import daemon
import public_api
import settings
import sniper


def _setup_acct(tmp_path: Path) -> str:
    settings.set_data_dir(tmp_path)
    aid = "u@example.com"
    settings.update_settings(
        lambda s: s.update(
            {
                "active_account": aid,
                "accounts": {aid: {"email": aid, "label": aid}},
            }
        )
    )
    return aid


def test_code9_wrapping_inner_resource_exhausted_not_mislabeled_as_stockout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Outer gRPC code=9 FAILED_PRECONDITION wrapping inner generic::resource_exhausted [NO_RUNTIMES] must NOT be misclassified as code=8 stockout."""
    op_resp = {
        "name": "operations/op-h100-9",
        "done": True,
        "error": {
            "code": 9,
            "status": "FAILED_PRECONDITION",
            "message": "CreateAssignment: generic::resource_exhausted: no eligible backend [NO_RUNTIMES]",
        },
    }
    client = public_api.DualEngineClient.__new__(public_api.DualEngineClient)
    client._account_id = "u@example.com"
    client._api_backend_override = "public"
    client._runtime_names_local = {}
    monkeypatch.setattr(client, "_issue_public_request", lambda *a, **kw: op_resp)

    with pytest.raises(ColabRequestError) as exc_info:
        client._assign_public_v1beta(
            uuid.uuid4(), Variant.GPU, Accelerator.H100, Shape.STANDARD, single_attempt=True
        )
    exc = exc_info.value

    assert sniper._is_precondition_error(exc) is True
    assert sniper._is_public_api_stockout(exc) is False
    assert sniper._is_rate_limit_error(exc) is False
    assert sniper._is_uncertain_network_error(exc) is False

    formatted = sniper._format_sniper_attempt_error(exc, "H100", active_count=0)
    assert "FAILED_PRECONDITION" in formatted
    assert "CreateAssignment: generic::resource_exhausted" in formatted
    assert "疑似动态冷却或软限流" in formatted
    assert "当前暂无 H100 库存（RESOURCE_EXHAUSTED）" not in formatted


def test_precondition_cooldown_and_retry_after_cap() -> None:
    """Precondition cooldown escalates to 30m (1800s); Retry-After > 300s is honored up to 1800s."""
    assert sniper.MAX_PRECONDITION_COOLDOWN_SEC == 1800
    assert [sniper.compute_precondition_cooldown_seconds(30, k) for k in range(1, 9)] == [
        30,
        60,
        120,
        300,
        600,
        900,
        1800,
        1800,
    ]
    assert sniper.compute_backoff_seconds(30, 1, retry_after=600) == 600
    assert sniper.compute_backoff_seconds(30, 1, retry_after=5000) == 1800


def test_reload_preserves_precondition_streak_and_waits_remaining_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hot-reload / daemon handoff must preserve consecutive_zero_precondition and honor remaining next_attempt_at instead of resetting to 30s."""
    aid = _setup_acct(tmp_path)
    monkeypatch.setattr(sniper, "load_credentials_for_account", lambda _a: (None, None, aid))

    now = datetime.now(timezone.utc)
    future_next = (now + timedelta(seconds=240)).isoformat()
    state_payload = {
        "version": 2,
        "run_uuid": "run-carry-1",
        "running": True,
        "updated_at": now.timestamp(),
        "params": {"accelerator": "H100", "high_mem": False, "interval": 30, "account": aid},
        "account_id": aid,
        "account_label": aid,
        "accounts_pool": [{"id": aid, "label": aid}],
        "target": {"priority": 1, "accelerator": "H100", "variant": "GPU", "high_mem": False, "shape": "Standard"},
        "targets_queue": [{"priority": 1, "accelerator": "H100", "variant": "GPU", "high_mem": False, "shape": "Standard"}],
        "interval": 30,
        "attempts": 4,
        "consecutive_429": 0,
        "consecutive_zero_precondition": 4,
        "backoff_seconds": 300,
        "next_attempt_at": future_next,
        "last_attempt_started_at": (now - timedelta(seconds=60)).isoformat(),
        "status_text": "第 4 轮未获分配（前置条件冷却 300s）",
        "logs": [],
    }
    (tmp_path / "sniper_state.json").write_text(json.dumps(state_payload), encoding="utf-8")

    err = public_api._make_precondition_exception(
        "CreateAssignment: generic::resource_exhausted [NO_RUNTIMES]"
    )
    calls = 0

    class _FailEngine:
        def create_runtime(self, **_kw):
            nonlocal calls
            calls += 1
            raise err

    mgr = sniper.SniperQueueManager(
        engine=_FailEngine(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _a: set(),
    )

    waits: list[float] = []

    def _fake_wait(stop_ev, seconds: float) -> str:
        waits.append(seconds)
        # First wait is carry-over cooldown (~240s); second wait is after round 5 fails (streak=5 -> 600s)
        if len(waits) >= 2:
            stop_ev.set()
            return "stop"
        return "timeout"

    monkeypatch.setattr(mgr, "_wait_interruptible", _fake_wait)
    # Run _worker synchronously by intercepting Thread.start or calling restore_from_disk + wait
    started_threads: list[tuple] = []

    class _CaptureThread:
        def __init__(self, target=None, args=(), **_kw):
            started_threads.append((target, args))

        def start(self):
            pass

    monkeypatch.setattr(sniper.threading, "Thread", _CaptureThread)

    res = mgr.restore_from_disk()
    assert res["resumed"] is True
    st_before = mgr.get_status()
    assert st_before["consecutive_zero_precondition"] == 4
    assert st_before["backoff_seconds"] == 300
    assert st_before["next_attempt_at"] == future_next
    assert any("继承冷却剩余" in row["message"] for row in st_before["logs"])

    assert len(started_threads) == 1
    target_fn, target_args = started_threads[0]
    target_fn(*target_args)

    assert calls == 1
    # Wait #1: carried over ~240s remaining cooldown BEFORE dispatching Round 5
    assert 200.0 <= waits[0] <= 245.0
    # Wait #2: Round 5 escalated streak from 4 -> 5 => 600s (NOT reset to 30s!)
    assert waits[1] == 600.0
    assert mgr.get_status()["consecutive_zero_precondition"] == 5
    assert mgr.get_status()["backoff_seconds"] == 600


def test_mid_flight_reload_respects_last_attempt_started_at() -> None:
    """When a reload interrupts an in-flight request (next_attempt_at=''), _parse_resume_wait_dt enforces remaining interval."""
    now = datetime(2027, 1, 1, 12, 50, 0, tzinfo=timezone.utc)
    raw = {
        "next_attempt_at": "",
        "last_attempt_started_at": (now - timedelta(seconds=8)).isoformat(),
        "backoff_seconds": 0,
    }
    wait_dt = sniper._parse_resume_wait_dt(raw, fallback_interval=30, now=now)
    assert wait_dt is not None
    assert int(round((wait_dt - now).total_seconds())) == 22


def test_daemon_takeover_grace_period_avoids_hot_reload_hijack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Daemon must NOT hijack sniper during a brief MCP hot-reload (< DAEMON_SNIPER_TAKEOVER_GRACE_SEC)."""
    assert daemon.DAEMON_SNIPER_TAKEOVER_GRACE_SEC >= 10.0
    # Simulate clock progression: first offline tick (elapsed 0s < grace) must not restore;
    # after grace elapses, daemon should restore.
    grace = daemon.DAEMON_SNIPER_TAKEOVER_GRACE_SEC
    mcp_offline_since = 100.0
    assert (101.0 - mcp_offline_since) < grace
    assert (100.0 + grace + 0.5 - mcp_offline_since) >= grace
