"""Regression tests for v1.7.0 unlimited machine usage archive, hardware/load peaks, short-session capture & export."""

from __future__ import annotations

import asyncio
import csv
import json
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

import cu_ledger
import server
import web_sniper_bridge
from cu_ledger import CuLedgerManager, map_watchdog_stop_reason


def test_unlimited_archive_migration_and_no_500_truncation() -> None:
    """Legacy cu_ledger.json entries migrate idempotently and >500 sessions are preserved without truncation."""
    mgr = CuLedgerManager()
    base_ts = time.time() - 86400 * 3

    # Seed legacy cu_ledger.json with 515 pre-existing sessions
    legacy_sessions = []
    for i in range(515):
        t_end = base_ts + i * 60
        legacy_sessions.append(
            {
                "endpoint": f"ep-legacy-{i}",
                "session": f"sess-{i}",
                "account_id": "a@example.com" if i % 2 == 0 else "b@example.com",
                "hardware": "L4" if i % 3 else "G4",
                "shape": "Standard",
                "started_at": datetime.fromtimestamp(t_end - 30, tz=timezone.utc).isoformat(),
                "ended_at": datetime.fromtimestamp(t_end, tz=timezone.utc).isoformat(),
                "ended_ts": t_end,
                "day": datetime.fromtimestamp(t_end).strftime("%Y-%m-%d"),
                "duration_seconds": 30,
                "active_seconds": 10,
                "idle_seconds": 20,
                "rate_hourly": 2.73,
                "estimated_cu": 0.023,
                "actual_drop_cu": None,
                "spent_cu": 0.023,
                "active_cu": 0.008,
                "idle_cu": 0.015,
                "stop_reason": "manual",
            }
        )
    # Newest first in cu_ledger.json
    legacy_sessions.reverse()
    mgr._path().write_text(json.dumps({"active": {}, "sessions": legacy_sessions}), encoding="utf-8")

    # Migrate and close 10 additional sessions
    mgr.ensure_archive_ready()
    for j in range(10):
        ep = f"ep-new-{j}"
        ts0 = base_ts + (600 + j) * 60
        mgr.record_session_start(
            ep, session=f"new-{j}", account_id="a@example.com", hardware="A100", started_ts=ts0
        )
        mgr.close_runtime(ep, stop_reason="manual", now_ts=ts0 + 120)

    # cu_ledger.json stays bounded at 500 hot entries, while sessions.jsonl keeps all 525!
    hot = json.loads(mgr._path().read_text(encoding="utf-8"))
    assert len(hot["sessions"]) == 500

    res_p1 = mgr.query_history(limit=200, offset=0)
    assert res_p1["total_archived"] == 525
    assert res_p1["total_matched"] == 525
    assert res_p1["has_more"] is True
    assert len(res_p1["entries"]) == 200
    assert res_p1["entries"][0]["session"] == "new-9"

    res_p3 = mgr.query_history(limit=200, offset=400)
    assert res_p3["has_more"] is False
    assert len(res_p3["entries"]) == 125
    assert res_p3["entries"][-1]["session"] == "sess-0"

    # Re-running migration must be idempotent (still 525)
    mgr.ensure_archive_ready()
    assert mgr.query_history(limit=10)["total_archived"] == 525


def test_hardware_profile_region_and_load_telemetry_peaks_sticky() -> None:
    """Ledger captures region/zone/GPU model and tracks peak VRAM, peak/avg GPU util, peak temp & peak RAM."""
    mgr = CuLedgerManager()
    t0 = time.time() - 600

    mgr.record_session_start(
        "ep-gpu-1",
        session="train-g4",
        account_id="user@example.com",
        hardware="G4",
        shape="Standard",
        rate_hourly=12.35,
        source="colabhub",
        specs={
            "gpu_name": "NVIDIA RTX PRO 6000",
            "gpu_vram_total_gb": 96.0,
            "ram_total_gb": 167.0,
            "region": "us-central1",
            "zone": "us-central1-a",
            "location_label": "美国中北部 (Iowa)",
        },
        started_ts=t0,
    )

    samples = [
        {"gpu_vram_used_gb": 12.4, "gpu_util_pct": 20, "gpu_temp_c": 52, "ram_used_gb": 14.2},
        {"gpu_vram_used_gb": 68.5, "gpu_util_pct": 92, "gpu_temp_c": 74, "ram_used_gb": 38.6},
        {"gpu_vram_used_gb": 41.0, "gpu_util_pct": 68, "gpu_temp_c": 65, "ram_used_gb": 29.1},
    ]
    for i, sp in enumerate(samples, start=1):
        mgr.record_heartbeat(
            [
                {
                    "endpoint": "ep-gpu-1",
                    "name": "train-g4",
                    "hardware": "G4",
                    "shape": "Standard",
                    "rate_hourly": 12.35,
                    "kernel_status": "busy",
                    "specs": sp,
                }
            ],
            {"balance": 100.0 - i * 0.2, "rate_hourly": 12.35},
            account_id="user@example.com",
            now_ts=t0 + i * 60,
        )

    # A subsequent heartbeat with empty specs must NEVER wipe sticky profile or peaks
    mgr.record_heartbeat(
        [
            {
                "endpoint": "ep-gpu-1",
                "name": "train-g4",
                "hardware": "G4",
                "shape": "Standard",
                "rate_hourly": 12.35,
                "kernel_status": "idle",
                "specs": None,
            }
        ],
        {"balance": 99.0, "rate_hourly": 12.35},
        account_id="user@example.com",
        now_ts=t0 + 240,
    )

    closed = mgr.close_runtime("ep-gpu-1", stop_reason="manual", now_ts=t0 + 300)
    assert closed is not None
    assert closed["gpu_name"] == "NVIDIA RTX PRO 6000"
    assert closed["gpu_vram_total_gb"] == 96.0
    assert closed["ram_total_gb"] == 167.0
    assert closed["region"] == "us-central1"
    assert closed["zone"] == "us-central1-a"
    assert closed["location_label"] == "美国中北部 (Iowa)"
    assert closed["peak_vram_used_gb"] == 68.5
    assert closed["peak_gpu_util_pct"] == 92
    assert closed["avg_gpu_util_pct"] == 60.0  # (20 + 92 + 68) / 3
    assert closed["peak_gpu_temp_c"] == 74
    assert closed["peak_ram_used_gb"] == 38.6
    assert closed["telemetry_samples"] == 3
    assert closed["start_precision"] == "exact_colabhub"
    assert closed["source"] == "colabhub"


def test_jupyter_started_back_anchors_external_session_start() -> None:
    """An external VM discovered late back-anchors started_at to exact Jupyter /api/status boot time."""
    mgr = CuLedgerManager()
    boot_ts = time.time() - 400
    discover_ts = boot_ts + 180  # Discovered 3 minutes after actual boot
    boot_iso = datetime.fromtimestamp(boot_ts, tz=timezone.utc).isoformat()

    mgr.record_heartbeat(
        [
            {
                "endpoint": "ep-ext-1",
                "name": "ep-ext-1",
                "hardware": "L4",
                "shape": "Standard",
                "rate_hourly": 2.73,
                "kernel_status": "idle",
                "jupyter_started": boot_iso,
                "specs": {"gpu_name": "NVIDIA L4", "gpu_vram_total_gb": 22.5},
            }
        ],
        {"balance": 500.0, "rate_hourly": 2.73},
        account_id="ext@example.com",
        now_ts=discover_ts,
    )
    closed = mgr.close_runtime("ep-ext-1", stop_reason="reclaimed_or_external", now_ts=discover_ts + 60)
    assert closed is not None
    assert closed["start_precision"] == "exact_jupyter"
    assert abs(closed["duration_seconds"] - 240) <= 2  # 180s pre-discovery + 60s tracked
    assert closed["estimated_cu"] > 0.17  # ~4 min * 2.73 / 60 = 0.182 CU


def test_chrome_extension_usage_event_captures_short_ephemeral_web_session() -> None:
    """A 22-second Colab Web session between API heartbeats is captured via POST /api/usage-event."""
    mgr = CuLedgerManager()
    wsm = web_sniper_bridge.WebSniperManager(
        engine=None,
        auto_start_bridge=True,
        preferred_port=0,
    )
    wsm.set_usage_event_hook(
        lambda payload: mgr.handle_web_usage_event(
            payload,
            account_id="web@example.com",
            rate_lookup_fn=lambda hw: 2.73 if hw == "L4" else 1.0,
        )
    )
    try:
        creds = wsm.get_bridge_credentials()
        base_url = creds["bridge_url"]
        token = creds["bridge_token"]

        def _post(body: dict[str, Any]) -> dict[str, Any]:
            req = urllib.request.Request(
                f"{base_url}/api/usage-event",
                data=json.dumps(body).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8"))

        t0 = time.time() - 25
        r1 = _post(
            {
                "event": "connected",
                "tab_id": "tab-42",
                "hardware": "L4",
                "title": "QuickTest.ipynb",
                "ts": t0 * 1000,
            }
        )
        assert r1["ok"] is True
        assert r1["trigger_sync"] is True

        r2 = _post(
            {
                "event": "disconnected",
                "tab_id": "tab-42",
                "hardware": "L4",
                "title": "QuickTest.ipynb",
                "ts": (t0 + 22) * 1000,
            }
        )
        assert r2["ok"] is True
        assert r2["recorded_ephemeral"] is True

        hist = mgr.query_history(hardware="L4")
        assert hist["total_matched"] == 1
        row = hist["entries"][0]
        assert row["session"] == "QuickTest.ipynb"
        assert row["hardware"] == "L4"
        assert row["duration_seconds"] == 22
        assert row["stop_reason"] == "web_disconnect"
        assert row["source"] == "web_browser"
        assert row["start_precision"] == "exact_web"
        assert row["spent_cu"] > 0
    finally:
        wsm.shutdown()


def test_filter_export_csv_json_and_mcp_tool_actions() -> None:
    """colab_status(ledger_history / ledger_export) filters accurately and exports valid UTF-8-BOM CSV & JSON."""
    mgr = server.ledger_manager
    t0 = time.time() - 3600

    mgr.record_session_start(
        "ep-a100",
        session="finetune-qwen",
        account_id="acct1@example.com",
        hardware="A100",
        rate_hourly=9.59,
        specs={"gpu_name": "NVIDIA A100-SXM4-40GB", "gpu_vram_total_gb": 40.0, "region": "asia-northeast1", "location_label": "亚洲东北 (Tokyo)"},
        started_ts=t0,
    )
    mgr.close_runtime("ep-a100", stop_reason="watchdog_deadline", now_ts=t0 + 600)

    mgr.record_session_start(
        "ep-t4",
        session="eval-t4",
        account_id="acct2@example.com",
        hardware="T4",
        rate_hourly=1.32,
        specs={"gpu_name": "Tesla T4", "gpu_vram_total_gb": 15.0, "region": "us-east1", "location_label": "美国东部 (South Carolina)"},
        started_ts=t0 + 700,
    )
    mgr.close_runtime("ep-t4", stop_reason="manual", now_ts=t0 + 1000)

    res_hist = asyncio.run(
        server.colab_status(action="ledger_history", search="Tokyo")
    )
    assert not res_hist.is_error
    sc = res_hist.structured_content
    assert sc["total_matched"] == 1
    assert sc["entries"][0]["session"] == "finetune-qwen"
    assert sc["entries"][0]["stop_reason"] == "watchdog_deadline"

    res_csv = asyncio.run(
        server.colab_status(action="ledger_export", export_format="csv", hardware="A100")
    )
    assert not res_csv.is_error
    csv_path = Path(res_csv.structured_content["path"])
    assert csv_path.is_file()
    raw_bytes = csv_path.read_bytes()
    assert raw_bytes.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM for macOS Numbers / Excel
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    assert rows[0]["session"] == "finetune-qwen"
    assert rows[0]["gpu_name"] == "NVIDIA A100-SXM4-40GB"
    assert rows[0]["region"] == "asia-northeast1"

    res_json = asyncio.run(
        server.colab_status(action="ledger_export", export_format="json")
    )
    assert not res_json.is_error
    json_path = Path(res_json.structured_content["path"])
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["count"] == 2
    assert len(data["sessions"]) == 2


def test_map_watchdog_stop_reason_granular() -> None:
    assert map_watchdog_stop_reason("触发账号余额底线保护") == "balance_floor"
    assert map_watchdog_stop_reason("超出单次预算上限") == "spending_cap"
    assert map_watchdog_stop_reason("进入静默时段自动关机") == "quiet_hours"
    assert map_watchdog_stop_reason("持续闲置超过 30 分钟") == "watchdog_idle"
    assert map_watchdog_stop_reason("达到定时关机截止时间") == "watchdog_deadline"
    assert map_watchdog_stop_reason("unknown") == "cost_breaker"
