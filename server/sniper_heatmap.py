"""7-day rolling (Hardware x 24h) stock release heatmap & dynamic hot-pool weighting for Sniper."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from settings import atomic_write_json, file_lock, get_data_dir

logger = logging.getLogger("colabhub.heatmap")

HEATMAP_WINDOW_DAYS = 7
COLD_STREAK_THRESHOLD = 12
COLD_PROBE_EVERY_N_ROUNDS = 3

_heatmap_lock = threading.RLock()


def heatmap_path() -> Path:
    return get_data_dir() / "sniper_heatmap.json"


def _load_raw_locked() -> dict[str, Any]:
    p = heatmap_path()
    if not p.exists():
        return {"version": 1, "days": {}}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("days"), dict):
            return data
    except Exception as exc:
        logger.debug("Failed loading sniper_heatmap.json: %s", exc)
    return {"version": 1, "days": {}}


def _prune_old_days(days_map: dict[str, Any], today_local: datetime, keep_days: int = HEATMAP_WINDOW_DAYS) -> None:
    cutoff = (today_local.date() - timedelta(days=max(1, keep_days) - 1)).isoformat()
    for dk in list(days_map.keys()):
        if not isinstance(dk, str) or dk < cutoff:
            days_map.pop(dk, None)


def record_sniper_outcome(
    hardware: str,
    hit: bool,
    *,
    source: str = "api",
    now_dt: Optional[datetime] = None,
) -> None:
    """Record a single sniper attempt/hit into the 7-day rolling (Hardware x Hour) heatmap."""
    hw = (hardware or "GPU").strip().upper()
    if hw in ("", "NONE"):
        hw = "CPU"
    dt = now_dt if now_dt is not None else datetime.now().astimezone()
    day_key = dt.date().isoformat()
    hour_key = f"{dt.hour:02d}"

    with _heatmap_lock:
        with file_lock(get_data_dir() / ".sniper_heatmap.lock"):
            data = _load_raw_locked()
            days_map = data.setdefault("days", {})
            _prune_old_days(days_map, dt)
            hw_map = days_map.setdefault(day_key, {})
            hours_map = hw_map.setdefault(hw, {})
            cell = hours_map.get(hour_key)
            if not isinstance(cell, list) or len(cell) < 2:
                cell = [0, 0]
            cell[0] = int(cell[0]) + 1
            if hit:
                cell[1] = int(cell[1]) + 1
            hours_map[hour_key] = cell
            data["updated_at"] = dt.isoformat()
            data["last_source"] = source
            try:
                atomic_write_json(heatmap_path(), data)
            except OSError as exc:
                logger.debug("Failed saving sniper_heatmap.json: %s", exc)


def get_heatmap_summary(
    *,
    days: int = HEATMAP_WINDOW_DAYS,
    now_dt: Optional[datetime] = None,
) -> dict[str, Any]:
    """Aggregate 7-day rolling (Hardware x 24h) stock release hit rates for dashboard display."""
    dt = now_dt if now_dt is not None else datetime.now().astimezone()
    cutoff = (dt.date() - timedelta(days=max(1, int(days)) - 1)).isoformat()

    with _heatmap_lock:
        data = _load_raw_locked()

    agg: dict[str, list[list[int]]] = {}
    total_attempts = 0
    total_hits = 0
    days_map = data.get("days") if isinstance(data.get("days"), dict) else {}

    for day_key, hw_map in days_map.items():
        if not isinstance(day_key, str) or day_key < cutoff or not isinstance(hw_map, dict):
            continue
        for hw, hours_map in hw_map.items():
            if not isinstance(hours_map, dict):
                continue
            hw_name = str(hw).upper()
            row = agg.setdefault(hw_name, [[0, 0] for _ in range(24)])
            for hr_str, cell in hours_map.items():
                if not isinstance(cell, list) or len(cell) < 2:
                    continue
                try:
                    hr = int(hr_str)
                except ValueError:
                    continue
                if 0 <= hr < 24:
                    att = max(0, int(cell[0]))
                    ht = max(0, int(cell[1]))
                    row[hr][0] += att
                    row[hr][1] += ht
                    total_attempts += att
                    total_hits += ht

    hw_order = ["H100", "G4", "A100", "L4", "T4", "V6E1", "V5E1", "CPU"]
    ordered_hws = sorted(
        agg.keys(),
        key=lambda x: (hw_order.index(x) if x in hw_order else 99, x),
    )

    matrix: dict[str, list[dict[str, Any]]] = {}
    best_windows: list[dict[str, Any]] = []
    for hw in ordered_hws:
        cells: list[dict[str, Any]] = []
        for hr in range(24):
            att, ht = agg[hw][hr]
            rate = round(ht / att, 4) if att > 0 else 0.0
            cells.append({"hour": hr, "attempts": att, "hits": ht, "rate": rate})
            if ht > 0:
                best_windows.append(
                    {
                        "hardware": hw,
                        "hour": hr,
                        "hour_label": f"{hr:02d}:00",
                        "attempts": att,
                        "hits": ht,
                        "rate": rate,
                    }
                )
        matrix[hw] = cells

    best_windows.sort(key=lambda x: (x["rate"], x["hits"]), reverse=True)
    return {
        "window_days": max(1, int(days)),
        "total_attempts": total_attempts,
        "total_hits": total_hits,
        "overall_hit_rate": round(total_hits / total_attempts, 4) if total_attempts > 0 else 0.0,
        "hardwares": ordered_hws,
        "matrix": matrix,
        "best_windows": best_windows[:6],
    }


def should_probe_target_in_round(
    miss_streak: int,
    attempt_no: int,
    total_targets: int,
    *,
    hot_pool_focus: bool = True,
    cold_threshold: int = COLD_STREAK_THRESHOLD,
    cold_stride: int = COLD_PROBE_EVERY_N_ROUNDS,
    any_warm_target: bool = True,
) -> bool:
    """Dynamic hot-pool weighting: throttle chronically empty cold cards to 1-in-3 rounds when multiple cards are queued."""
    if not hot_pool_focus or total_targets <= 1 or not any_warm_target:
        return True
    if miss_streak < cold_threshold:
        return True
    return (attempt_no % max(2, cold_stride)) == 0
