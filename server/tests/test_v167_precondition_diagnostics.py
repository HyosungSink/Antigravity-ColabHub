"""Regression tests for v1.6.7 FAILED_PRECONDITION raw Google error visibility and 0-active cooldown."""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from colab_cli.client import Accelerator, ColabRequestError, Shape, TooManyAssignmentsError, Variant

import engine_utils
import public_api
import settings
import sniper


def _make_dual_client(monkeypatch: pytest.MonkeyPatch, op_response: dict) -> public_api.DualEngineClient:
    client = public_api.DualEngineClient.__new__(public_api.DualEngineClient)
    client._account_id = "u@example.com"
    client._api_backend_override = "public"
    client._runtime_names_local = {}
    monkeypatch.setattr(client, "_issue_public_request", lambda *a, **kw: op_response)
    return client


def test_public_api_code9_non_concurrency_preserves_raw_google_error(monkeypatch: pytest.MonkeyPatch):
    """gRPC code 9 (FAILED_PRECONDITION) for non-concurrency reasons must NOT be mislabeled as TooManyAssignmentsError."""
    op_resp = {
        "name": "operations/op-123",
        "done": True,
        "error": {
            "code": 9,
            "message": "Dynamic usage limit temporarily reached for this accelerator.",
            "status": "FAILED_PRECONDITION",
            "details": [
                {
                    "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                    "reason": "USAGE_LIMIT_EXCEEDED",
                }
            ],
        },
    }
    client = _make_dual_client(monkeypatch, op_resp)
    with pytest.raises(ColabRequestError) as exc_info:
        client._assign_public_v1beta(
            uuid.uuid4(), Variant.GPU, Accelerator.A100, Shape.STANDARD, single_attempt=True
        )
    exc = exc_info.value
    assert not isinstance(exc, TooManyAssignmentsError)
    assert getattr(exc, "grpc_code", None) == 9
    assert "Dynamic usage limit temporarily reached" in getattr(exc, "raw_error_detail", "")
    assert "USAGE_LIMIT_EXCEEDED" in getattr(exc, "raw_error_detail", "")

    formatted = sniper._format_sniper_attempt_error(exc, "A100", active_count=0)
    assert "FAILED_PRECONDITION" in formatted
    assert "Dynamic usage limit temporarily reached" in formatted
    assert "USAGE_LIMIT_EXCEEDED" in formatted
    assert "活跃实例为 0" in formatted
    assert "账号已达同时运行实例数量上限" not in formatted

    ui_msg = engine_utils.format_assignment_error(exc, Accelerator.A100)
    assert "FAILED_PRECONDITION" in ui_msg
    assert "Dynamic usage limit temporarily reached" in ui_msg


def test_public_api_code9_explicit_too_many_preserves_raw_detail(monkeypatch: pytest.MonkeyPatch):
    """Explicit concurrency limit code 9 raises TooManyAssignmentsError while preserving raw Google text."""
    op_resp = {
        "name": "operations/op-456",
        "done": True,
        "error": {
            "code": 9,
            "message": "Too many active runtimes for user.",
            "details": [{"reason": "TOO_MANY_RUNTIMES"}],
        },
    }
    client = _make_dual_client(monkeypatch, op_resp)
    with pytest.raises(TooManyAssignmentsError) as exc_info:
        client._assign_public_v1beta(
            uuid.uuid4(), Variant.GPU, Accelerator.A100, Shape.STANDARD, single_attempt=True
        )
    exc = exc_info.value
    assert getattr(exc, "grpc_code", None) == 9
    assert "Too many active runtimes" in getattr(exc, "raw_error_detail", "")

    formatted_zero = sniper._format_sniper_attempt_error(exc, "A100", active_count=0)
    assert "账号已达同时运行实例数量上限" in formatted_zero
    assert "Too many active runtimes" in formatted_zero
    assert "活跃实例为 0" in formatted_zero

    formatted_active = sniper._format_sniper_attempt_error(exc, "A100", active_count=2)
    assert "账号已达同时运行实例数量上限" in formatted_active
    assert "Too many active runtimes" in formatted_active
    assert "活跃实例为 0" not in formatted_active


def test_precondition_cooldown_progression_and_silent_notify():
    """Progressive cooldown escalates 30 -> 60 -> 120 -> 300 -> 600 -> 900 -> 1800s on consecutive 0-active FAILED_PRECONDITION."""
    assert sniper.compute_precondition_cooldown_seconds(30, 1) == 30
    assert sniper.compute_precondition_cooldown_seconds(30, 2) == 60
    assert sniper.compute_precondition_cooldown_seconds(30, 3) == 120
    assert sniper.compute_precondition_cooldown_seconds(30, 4) == 300
    assert sniper.compute_precondition_cooldown_seconds(30, 5) == 600
    assert sniper.compute_precondition_cooldown_seconds(30, 6) == 900
    assert sniper.compute_precondition_cooldown_seconds(30, 7) == 1800
    assert sniper.compute_precondition_cooldown_seconds(30, 12) == 1800
    # Respect larger user-configured base interval
    assert sniper.compute_precondition_cooldown_seconds(90, 2) == 90

    # Ensure _send_macos_notification imports os cleanly and silently no-ops under pytest
    sniper._send_macos_notification("Test Title", "Test Body")


def test_sniper_zero_active_precondition_triggers_cooldown_and_logs_raw_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """When 0 active runtimes hit consecutive FAILED_PRECONDITION, sniper logs raw Google error and applies 60s cooldown."""
    settings.set_data_dir(tmp_path)
    settings.update_settings(
        lambda s: s.update(
            {
                "active_account": "u@example.com",
                "accounts": {"u@example.com": {"email": "u@example.com", "label": "u@example.com"}},
            }
        )
    )

    err = public_api._make_precondition_exception("Account temporarily restricted from GPU allocation [COOLDOWN]")
    call_count = 0

    class _FakeEngine:
        def create_runtime(self, **kwargs):
            nonlocal call_count
            call_count += 1
            raise err

    waits: list[float] = []
    mgr = sniper.SniperQueueManager(
        engine=_FakeEngine(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _aid: set(),  # 0 active runtimes
    )

    # Intercept _wait_interruptible to record waits and stop after 2 rounds
    def _fake_wait(stop_ev, seconds: float) -> str:
        waits.append(seconds)
        if len(waits) >= 2:
            stop_ev.set()
            return "stop"
        return "timeout"

    monkeypatch.setattr(mgr, "_wait_interruptible", _fake_wait)
    monkeypatch.setattr(sniper, "load_credentials_for_account", lambda _aid: (None, None, _aid))

    mgr._worker(
        run_id=mgr._run_id,
        stop_ev=mgr._stop_event,
        acct_pool=[{"id": "u@example.com", "label": "u@example.com"}],
        targets=[{"priority": 1, "accelerator": "A100", "variant": "GPU", "high_mem": False, "shape": "Standard"}],
        base_interval=30,
        session_name="",
        min_vram_gb=0.0,
        sched_dt=None,
        init_script="",
        off_peak_mode="off",
    )

    assert call_count == 2
    assert waits == [30.0, 60.0]
    logs = [row["message"] for row in mgr._logs]
    assert any("Account temporarily restricted from GPU allocation" in m for m in logs)
    assert any("自动延长冷却至 60s" in m for m in logs)
