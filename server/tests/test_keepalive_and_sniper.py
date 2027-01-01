"""Unit tests for 4-minute silent WebSocket keep-alive and 15-300s GPU sniper with 429 backoff."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import sniper
from keepalive import KeepAliveManager, touch_kernel_via_websocket
from settings import set_data_dir, update_settings
from sniper import SniperQueueManager, compute_backoff_seconds


class _FakeWebSocket:
    def __init__(self, reply_type: str) -> None:
        self.sent: list[dict] = []
        self._reply_type = reply_type
        self.closed = False

    def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))

    def recv_text(self, timeout: float = 5.0) -> str:
        msg_id = self.sent[-1]["header"]["msg_id"]
        return json.dumps(
            {
                "msg_type": self._reply_type,
                "parent_header": {"msg_id": msg_id},
                "content": {"status": "ok"},
            }
        )

    def close(self) -> None:
        self.closed = True


def test_keepalive_idle_vs_busy_websocket_protocol(tmp_path: Path) -> None:
    set_data_dir(tmp_path)

    # Idle kernel MUST receive silent execute_request (`_agy_keepalive = 1`, store_history=False)
    idle_ws = _FakeWebSocket("execute_reply")
    res_idle = touch_kernel_via_websocket(
        "https://runtime.colab.example",
        "proxy-tok",
        {"id": "k-idle", "execution_state": "idle"},
        ws_opener=lambda *a, **kw: idle_ws,
    )
    assert res_idle["ok"] is True
    assert res_idle["mode"] == "execute_silent"
    assert idle_ws.sent[0]["header"]["msg_type"] == "execute_request"
    assert idle_ws.sent[0]["content"]["code"] == "_agy_keepalive = 1"
    assert idle_ws.sent[0]["content"]["silent"] is True
    assert idle_ws.sent[0]["content"]["store_history"] is False
    assert idle_ws.closed is True

    # Busy kernel MUST receive kernel_info_request only (zero interference with running training)
    busy_ws = _FakeWebSocket("kernel_info_reply")
    res_busy = touch_kernel_via_websocket(
        "https://runtime.colab.example",
        "proxy-tok",
        {"id": "k-busy", "execution_state": "busy"},
        ws_opener=lambda *a, **kw: busy_ws,
    )
    assert res_busy["ok"] is True
    assert res_busy["mode"] == "kernel_info"
    assert busy_ws.sent[0]["header"]["msg_type"] == "kernel_info_request"
    assert busy_ws.closed is True


def test_keepalive_default_enabled_and_toggle(tmp_path: Path) -> None:
    set_data_dir(tmp_path)
    mgr = KeepAliveManager(interval_seconds=240)
    assert mgr.is_enabled() is True  # Default anti-disconnect mode per spec
    st_off = mgr.set_enabled(False)
    assert st_off["enabled"] is False
    st_on = mgr.set_enabled(True)
    assert st_on["enabled"] is True


def test_sniper_429_backoff_math() -> None:
    assert compute_backoff_seconds(30, 0) == 30
    assert compute_backoff_seconds(30, 1) == 60
    assert compute_backoff_seconds(30, 2) == 120
    assert compute_backoff_seconds(30, 3) == 240
    assert compute_backoff_seconds(30, 4) == 300  # capped at 300s
    assert compute_backoff_seconds(20, 1, retry_after=95) == 95
    assert compute_backoff_seconds(5, 0) == 15  # clamped to min 15s


def test_sniper_acquires_runtime_and_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_data_dir(tmp_path)
    monkeypatch.setattr(sniper, "load_credentials_for_account", lambda _a: (None, None, _a))
    update_settings(
        lambda s: s.update(
            {
                "active_account": "user@example.com",
                "accounts": {
                    "user@example.com": {"id": "user@example.com", "email": "user@example.com", "label": "主号"}
                },
            }
        )
    )

    calls = {"n": 0}
    notifications: list[tuple[str, str]] = []

    class _FakeEngine:
        def create_runtime(self, **kwargs):
            calls["n"] += 1
            return SimpleNamespace(
                name="l4-sniped",
                endpoint="m-s-sniped123",
                accelerator="L4",
                machine_shape="STANDARD",
            )

    mgr = SniperQueueManager(
        engine=_FakeEngine(),
        notify_fn=lambda title, body: notifications.append((title, body)),
        list_endpoints_fn=lambda _a: set(),
    )
    mgr.start(accelerator="L4", high_mem=True, interval=15)

    deadline = time.time() + 3.0
    while time.time() < deadline:
        st = mgr.get_status()
        if not st["running"] and st["acquired_runtime"]:
            break
        time.sleep(0.05)

    final_st = mgr.get_status()
    assert calls["n"] == 1
    assert final_st["running"] is False
    assert final_st["acquired_runtime"]["endpoint"] == "m-s-sniped123"
    assert final_st["target"]["high_mem"] is False  # L4 single-shape auto-clamped
    assert len(notifications) == 1
    assert len(final_st["logs"]) >= 2
