"""Tests for v1.6.0 Off-Peak Smart Sniping (timezone-aware GCP diurnal windows, adaptive cadence, offpeak_only sleep & heatmap boost)."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import daemon
import settings
import sniper
import sniper_heatmap
import web_sniper_bridge

TZ_BEIJING = timezone(timedelta(hours=8))


def test_off_peak_windows_match_beijing_and_weekend_schedules() -> None:
    """Verify UTC-anchored GCP diurnal phases map accurately to Beijing local windows and weekends."""
    # 1. Weekday 08:30 Beijing (00:30 UTC, Tuesday) -> Prime Off-Peak (07:00-10:00 Beijing)
    t_prime = datetime(2027, 1, 5, 8, 30, tzinfo=TZ_BEIJING)
    ev_prime = sniper_heatmap.evaluate_off_peak_window(
        "H100", base_interval=30, off_peak_mode="adaptive", now_dt=t_prime, heatmap_summary={"matrix": {}}
    )
    assert ev_prime["phase"] == "prime_offpeak"
    assert ev_prime["is_prime"] is True
    assert ev_prime["is_peak"] is False
    assert ev_prime["effective_interval"] == 15  # 30s boosted to 15s
    assert ev_prime["windows_local"]["prime"] == "07:00–10:00"
    assert ev_prime["windows_local"]["peak"] == "16:00–04:00"

    # 2. Weekday 11:15 Beijing (03:15 UTC, Tuesday) -> Standard Off-Peak (10:00-16:00 Beijing)
    t_off = datetime(2027, 1, 5, 11, 15, tzinfo=TZ_BEIJING)
    ev_off = sniper_heatmap.evaluate_off_peak_window(
        "H100", base_interval=30, off_peak_mode="adaptive", now_dt=t_off, heatmap_summary={"matrix": {}}
    )
    assert ev_off["phase"] == "offpeak"
    assert ev_off["is_peak"] is False
    assert ev_off["effective_interval"] == 30

    # 3. Weekday 18:00 Beijing (10:00 UTC, Tuesday) -> EU/US Work Peak (16:00-04:00 Beijing)
    t_peak = datetime(2027, 1, 5, 18, 0, tzinfo=TZ_BEIJING)
    ev_peak = sniper_heatmap.evaluate_off_peak_window(
        "H100", base_interval=30, off_peak_mode="adaptive", now_dt=t_peak, heatmap_summary={"matrix": {}}
    )
    assert ev_peak["phase"] == "peak"
    assert ev_peak["is_peak"] is True
    assert ev_peak["effective_interval"] == 90  # slowed to 90s during peak
    # Next off-peak is 04:00 Beijing next morning (10h away), next prime is 07:00 Beijing (13h away)
    assert ev_peak["seconds_to_offpeak"] == 10 * 3600
    assert ev_peak["seconds_to_prime"] == 13 * 3600

    # 4. Saturday 19:00 Beijing (11:00 UTC, Saturday) -> Weekend Prime Off-Peak
    t_weekend = datetime(2027, 1, 9, 19, 0, tzinfo=TZ_BEIJING)
    ev_wknd = sniper_heatmap.evaluate_off_peak_window(
        "H100", base_interval=30, off_peak_mode="adaptive", now_dt=t_weekend, heatmap_summary={"matrix": {}}
    )
    assert ev_wknd["phase"] == "prime_offpeak"
    assert ev_wknd["is_weekend"] is True
    assert ev_wknd["effective_interval"] == 15

    # 5. off_peak_mode='off' always preserves exact base_interval even during peak
    ev_fixed = sniper_heatmap.evaluate_off_peak_window(
        "H100", base_interval=45, off_peak_mode="off", now_dt=t_peak, heatmap_summary={"matrix": {}}
    )
    assert ev_fixed["effective_interval"] == 45


def test_off_peak_heatmap_self_learning_upgrade() -> None:
    """When 7-day heatmap proves >=20% hit rate (>=3 attempts) at the current local hour, upgrade to prime_offpeak."""
    t_peak = datetime(2027, 1, 5, 18, 0, tzinfo=TZ_BEIJING)
    cells = [{"hour": h, "attempts": 0, "hits": 0, "rate": 0.0} for h in range(24)]
    cells[18] = {"hour": 18, "attempts": 5, "hits": 2, "rate": 0.4}
    ev = sniper_heatmap.evaluate_off_peak_window(
        "H100",
        base_interval=30,
        off_peak_mode="adaptive",
        now_dt=t_peak,
        heatmap_summary={"matrix": {"H100": cells}},
    )
    assert ev["phase"] == "prime_offpeak"
    assert ev["heatmap_boosted"] is True
    assert ev["heatmap_hour_rate"] == 0.4
    assert ev["effective_interval"] == 15


def test_parse_scheduled_start_magic_offpeak_keywords() -> None:
    """parse_scheduled_start supports 'next_offpeak' and 'next_prime' shortcuts."""
    # During weekday peak (18:00 Beijing) -> resolves to 04:00 / 07:00 next morning
    t_peak = datetime(2027, 1, 5, 18, 0, tzinfo=TZ_BEIJING)
    dt_off = sniper.parse_scheduled_start("next_offpeak", now=t_peak)
    dt_prime = sniper.parse_scheduled_start("next_prime", now=t_peak)
    assert dt_off is not None and dt_off.astimezone(TZ_BEIJING).hour == 4
    assert dt_prime is not None and dt_prime.astimezone(TZ_BEIJING).hour == 7

    # Already inside prime window (08:30 Beijing) -> returns None (start immediately)
    t_prime = datetime(2027, 1, 5, 8, 30, tzinfo=TZ_BEIJING)
    assert sniper.parse_scheduled_start("next_offpeak", now=t_prime) is None
    assert sniper.parse_scheduled_start("next_prime", now=t_prime) is None


def test_api_sniper_offpeak_only_sleeps_during_peak_and_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """off_peak_mode='offpeak_only' puts API sniper into off-peak sleep during EU/US peak without wasting attempts."""
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {"active_account": "u@example.com", "accounts": {"u@example.com": {"id": "u@example.com"}}}
    )

    create_calls = 0

    class _NoCallEngine:
        def create_runtime(self, **kw: Any):
            nonlocal create_calls
            create_calls += 1
            raise RuntimeError("RESOURCE_EXHAUSTED")

    fake_peak_window = {
        "phase": "peak",
        "is_peak": True,
        "is_prime": False,
        "is_weekend": False,
        "off_peak_mode": "offpeak_only",
        "base_interval": 30,
        "effective_interval": 90,
        "label_zh": "欧美工作高峰 (16:00–04:00)",
        "label_en": "EU/US Work Peak (16:00–04:00)",
        "advice_zh": "peak",
        "advice_en": "peak",
        "windows_local": {"prime": "07:00–10:00", "offpeak": "04:00–16:00", "peak": "16:00–04:00", "prime_start_hhmm": "07:00", "offpeak_start_hhmm": "04:00"},
        "next_offpeak_at": "2027-01-05T20:00:00+00:00",
        "next_offpeak_local": "01-06 04:00",
        "seconds_to_offpeak": 36000,
        "next_prime_at": "2027-01-05T23:00:00+00:00",
        "next_prime_local": "01-06 07:00",
        "seconds_to_prime": 46800,
    }
    monkeypatch.setattr(sniper, "evaluate_off_peak_window", lambda *a, **kw: dict(fake_peak_window))
    monkeypatch.setattr(sniper, "load_credentials_for_account", lambda _a: (None, None, _a))

    mgr = sniper.SniperQueueManager(
        engine=_NoCallEngine(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _a: set(),
    )
    mgr.start(accelerator="H100", interval=30, off_peak_mode="offpeak_only")

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and not mgr.get_status().get("off_peak_sleeping"):
        time.sleep(0.05)

    st = mgr.get_status()
    assert st["running"] is True
    assert st["off_peak_mode"] == "offpeak_only"
    assert st["off_peak_sleeping"] is True
    assert st["attempts"] == 0
    assert create_calls == 0

    # Verify disk persistence preserves off_peak_mode and passes 48h staleness check in daemon
    disk = json.loads((tmp_path / "sniper_state.json").read_text(encoding="utf-8"))
    assert disk["off_peak_mode"] == "offpeak_only"
    disk["updated_at"] = time.time() - 18 * 3600  # 18 hours old (>12h normal cap, <48h off-peak cap)
    (tmp_path / "sniper_state.json").write_text(json.dumps(disk), encoding="utf-8")
    assert daemon._inspect_offline_work_state()["sniper_running"] is True

    mgr.stop()


def test_web_sniper_extension_state_applies_off_peak_cadence_and_sleep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WebSniperManager.get_extension_state adapts interval_seconds and sets scheduled_start_at during offpeak_only peak."""
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {"active_account": "u@example.com", "accounts": {"u@example.com": {"id": "u@example.com"}}}
    )
    fake_peak = {
        "phase": "peak",
        "is_peak": True,
        "is_prime": False,
        "is_weekend": False,
        "off_peak_mode": "offpeak_only",
        "base_interval": 30,
        "effective_interval": 90,
        "label_zh": "欧美工作高峰 (16:00–04:00)",
        "label_en": "EU/US Work Peak (16:00–04:00)",
        "advice_zh": "peak",
        "advice_en": "peak",
        "windows_local": {"prime": "07:00–10:00", "offpeak": "04:00–16:00", "peak": "16:00–04:00", "prime_start_hhmm": "07:00", "offpeak_start_hhmm": "04:00"},
        "next_offpeak_at": "2027-01-05T20:00:00+00:00",
        "next_offpeak_local": "01-06 04:00",
        "seconds_to_offpeak": 36000,
        "next_prime_at": "2027-01-05T23:00:00+00:00",
        "next_prime_local": "01-06 07:00",
        "seconds_to_prime": 46800,
    }
    monkeypatch.setattr(web_sniper_bridge, "evaluate_off_peak_window", lambda *a, **kw: dict(fake_peak))

    ws = web_sniper_bridge.WebSniperManager(
        engine=SimpleNamespace(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [],
        open_url_fn=lambda _u, _bg: True,
        preferred_port=0,
        auto_start_bridge=False,
    )
    try:
        ws.start_watch(accelerator="H100", extension_interval=30, off_peak_mode="offpeak_only", auto_launch_chrome=False)
        ext_st = ws.get_extension_state()
        assert ext_st["paused_off_peak"] is True
        assert ext_st["interval_seconds"] == 90
        assert ext_st["scheduled_start_at"] == "2027-01-05T20:00:00+00:00"
        ws.stop_watch()
    finally:
        ws.shutdown()
