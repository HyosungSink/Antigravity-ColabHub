"""7-day rolling (Hardware x 24h) stock release heatmap & dynamic hot-pool weighting for Sniper."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from settings import atomic_write_json, file_lock, get_data_dir

logger = logging.getLogger("colabhub.heatmap")

HEATMAP_WINDOW_DAYS = 7
COLD_STREAK_THRESHOLD = 12
COLD_PROBE_EVERY_N_ROUNDS = 3
ALLOWED_OFF_PEAK_MODES = ("off", "adaptive", "offpeak_only")

# Global GCP / Colab diurnal supply windows anchored in UTC (converted dynamically to local timezone):
# - Peak (EU workday + US East/West workday): Weekdays UTC 08:00-20:00 (Beijing 16:00-04:00 next day)
# - Prime Off-Peak (EU midnight + US East off-work release wave + US/EU weekends):
#     Weekdays UTC 23:00-02:00 (Beijing 07:00-10:00), plus Saturday/Sunday UTC
# - Standard Off-Peak (transition / deep US night):
#     Weekdays UTC 20:00-23:00 (Beijing 04:00-07:00) & UTC 02:00-08:00 (Beijing 10:00-16:00)
_PEAK_UTC_START = 8
_PEAK_UTC_END = 20
_PRIME_UTC_HOURS = frozenset({23, 0, 1})  # 23:00-02:00 UTC -> 07:00-10:00 UTC+8
_HEATMAP_PRIME_MIN_ATTEMPTS = 3
_HEATMAP_PRIME_MIN_RATE = 0.20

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


def normalize_off_peak_mode(raw: Any) -> str:
    val = str(raw or "off").strip().lower()
    if val in ("adaptive", "smart", "auto"):
        return "adaptive"
    if val in ("offpeak_only", "off_peak_only", "only", "strict"):
        return "offpeak_only"
    return "off"


def _utc_hour_to_local_hhmm(utc_hour: int, tzinfo: Any) -> str:
    ref = datetime(2027, 1, 4, utc_hour % 24, 0, tzinfo=timezone.utc).astimezone(tzinfo)
    return ref.strftime("%H:%M")


def _classify_utc_slot(utc_dt: datetime) -> str:
    """Classify a UTC timestamp into 'prime_offpeak', 'offpeak', or 'peak'."""
    wd = utc_dt.weekday()  # Mon=0 .. Sat=5, Sun=6
    hr = utc_dt.hour
    # Weekend window: Friday 23:00 UTC through Sunday 23:59 UTC (Saturday 07:00 - Monday 07:59 Beijing)
    if wd in (5, 6) or (wd == 4 and hr >= 23):
        return "prime_offpeak"
    # Monday morning early carry-over: Monday 00:00-02:00 UTC is still Sunday evening US / Monday 08:00-10:00 Beijing
    if hr in _PRIME_UTC_HOURS:
        return "prime_offpeak"
    if _PEAK_UTC_START <= hr < _PEAK_UTC_END:
        return "peak"
    return "offpeak"


def next_off_peak_start(
    mode: str = "offpeak",
    *,
    now_dt: Optional[datetime] = None,
) -> datetime:
    """Return the next UTC datetime when an off-peak (or prime off-peak) window begins.

    If `now_dt` is already inside the requested window, returns `now_dt` (UTC).
    """
    if now_dt is None:
        local_now = datetime.now().astimezone()
    elif now_dt.tzinfo is None:
        local_now = now_dt.astimezone()
    else:
        local_now = now_dt
    utc_now = local_now.astimezone(timezone.utc)
    want_prime = str(mode or "offpeak").strip().lower() in ("prime", "prime_offpeak", "golden")

    cur_phase = _classify_utc_slot(utc_now)
    if (want_prime and cur_phase == "prime_offpeak") or (not want_prime and cur_phase != "peak"):
        return utc_now

    # Step hour-by-hour up to 7 days (168h) from the next whole UTC hour
    cand = utc_now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    for _ in range(168):
        p = _classify_utc_slot(cand)
        if (want_prime and p == "prime_offpeak") or (not want_prime and p != "peak"):
            return cand
        cand += timedelta(hours=1)
    return utc_now + timedelta(hours=1)


def compute_adaptive_interval(
    base_interval: int,
    phase: str,
    *,
    off_peak_mode: str = "off",
    min_sec: int = 15,
    max_sec: int = 300,
) -> int:
    """Compute effective polling interval based on current global GPU supply phase."""
    base = max(min_sec, min(max_sec, int(base_interval or 30)))
    mode = normalize_off_peak_mode(off_peak_mode)
    if mode == "off":
        return base
    if phase == "prime_offpeak":
        # Speed up in golden release windows (e.g. 30s -> 15s, 60s -> 20s) without hammering below min_sec
        return max(min_sec, min(base, max(min_sec, base // 2)))
    if phase == "peak":
        # Slow down during EU+US workday peak to preserve quota and avoid HTTP 429
        return min(max_sec, max(base * 3, 90))
    return base


def evaluate_off_peak_window(
    hardware: str = "",
    *,
    base_interval: int = 30,
    off_peak_mode: str = "off",
    now_dt: Optional[datetime] = None,
    heatmap_summary: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Evaluate current global GCP/Colab off-peak supply phase in the user's local timezone.

    Fuses UTC-anchored EU/US diurnal demand curves with the user's own 7-day rolling heatmap
    (upgrading any locally proven >=20% hit-rate hour to `prime_offpeak`).
    """
    if now_dt is None:
        local_now = datetime.now().astimezone()
    elif now_dt.tzinfo is None:
        local_now = now_dt.astimezone()
    else:
        local_now = now_dt
    utc_now = local_now.astimezone(timezone.utc)
    tz = local_now.tzinfo or timezone.utc
    hw = (hardware or "").strip().upper()

    phase = _classify_utc_slot(utc_now)
    is_weekend = utc_now.weekday() in (5, 6) or (utc_now.weekday() == 4 and utc_now.hour >= 23)
    heatmap_boosted = False
    heatmap_hour_rate: Optional[float] = None

    if hw:
        hm = heatmap_summary if heatmap_summary is not None else get_heatmap_summary(now_dt=local_now)
        cells = (hm.get("matrix") or {}).get(hw) or []
        if 0 <= local_now.hour < len(cells):
            cell = cells[local_now.hour]
            att = int(cell.get("attempts") or 0)
            ht = int(cell.get("hits") or 0)
            rate = float(cell.get("rate") or 0.0)
            if att >= _HEATMAP_PRIME_MIN_ATTEMPTS and ht > 0 and rate >= _HEATMAP_PRIME_MIN_RATE:
                heatmap_hour_rate = round(rate, 4)
                if phase != "prime_offpeak":
                    phase = "prime_offpeak"
                    heatmap_boosted = True

    mode = normalize_off_peak_mode(off_peak_mode)
    eff_interval = compute_adaptive_interval(base_interval, phase, off_peak_mode=mode)

    next_offpeak_utc = next_off_peak_start("offpeak", now_dt=local_now)
    next_prime_utc = next_off_peak_start("prime", now_dt=local_now)
    next_offpeak_local = next_offpeak_utc.astimezone(tz)
    next_prime_local = next_prime_utc.astimezone(tz)

    sec_to_offpeak = max(0, int((next_offpeak_utc - utc_now).total_seconds()))
    sec_to_prime = max(0, int((next_prime_utc - utc_now).total_seconds()))

    prime_start_s = _utc_hour_to_local_hhmm(23, tz)
    prime_end_s = _utc_hour_to_local_hhmm(2, tz)
    offpeak_start_s = _utc_hour_to_local_hhmm(20, tz)
    offpeak_end_s = _utc_hour_to_local_hhmm(8, tz)
    peak_start_s = _utc_hour_to_local_hhmm(8, tz)
    peak_end_s = _utc_hour_to_local_hhmm(20, tz)

    if phase == "prime_offpeak":
        if heatmap_boosted:
            label_zh = "实测高命中窗口"
            label_en = "Proven High-Hit Window"
            advice_zh = f"本地 7 天热力图显示当前时段 {hw} 命中率 {round((heatmap_hour_rate or 0)*100)}%，已自动提速探测"
            advice_en = f"7-day heatmap shows {round((heatmap_hour_rate or 0)*100)}% hit rate for {hw} right now; polling boosted"
        elif is_weekend:
            label_zh = "周末全天黄金错峰"
            label_en = "Weekend Prime Off-Peak"
            advice_zh = "欧美周末算力负载显著回落，适合持续高频率蹲卡"
            advice_en = "US/EU weekend low demand; ideal for high-frequency sniping"
        else:
            label_zh = f"黄金错峰窗口 ({prime_start_s}–{prime_end_s})"
            label_en = f"Prime Off-Peak ({prime_start_s}–{prime_end_s})"
            advice_zh = "北美下班释放潮 + 欧洲深夜，H100/A100 槽位释放最频繁"
            advice_en = "US off-hours release wave + EU night; highest H100/A100 release frequency"
    elif phase == "offpeak":
        label_zh = f"错峰低谷窗口 ({offpeak_start_s}–{offpeak_end_s})"
        label_en = f"Off-Peak Window ({offpeak_start_s}–{offpeak_end_s})"
        advice_zh = f"处于欧美非高峰时段，距离黄金窗口 ({prime_start_s}) 约 {max(1, round(sec_to_prime / 60))} 分钟"
        advice_en = f"Outside EU/US work peak; ~{max(1, round(sec_to_prime / 60))}m until prime window ({prime_start_s})"
    else:
        label_zh = f"欧美工作高峰 ({peak_start_s}–{peak_end_s})"
        label_en = f"EU/US Work Peak ({peak_start_s}–{peak_end_s})"
        hrs_rem = round(sec_to_offpeak / 3600.0, 1)
        advice_zh = (
            f"当前依次叠加欧洲与北美工作高峰，H100 最难抢；建议启用「智能错峰变频」或预约至 {next_prime_local.strftime('%H:%M')} 黄金窗（距低谷约 {hrs_rem}h）"
        )
        advice_en = (
            f"EU & US workday peak (hardest window for H100); use Adaptive Off-Peak or schedule for {next_prime_local.strftime('%H:%M')} (~{hrs_rem}h to off-peak)"
        )

    return {
        "phase": phase,
        "is_peak": phase == "peak",
        "is_prime": phase == "prime_offpeak",
        "is_weekend": is_weekend,
        "heatmap_boosted": heatmap_boosted,
        "heatmap_hour_rate": heatmap_hour_rate,
        "off_peak_mode": mode,
        "base_interval": max(15, min(300, int(base_interval or 30))),
        "effective_interval": eff_interval,
        "label_zh": label_zh,
        "label_en": label_en,
        "advice_zh": advice_zh,
        "advice_en": advice_en,
        "windows_local": {
            "prime": f"{prime_start_s}–{prime_end_s}",
            "offpeak": f"{offpeak_start_s}–{offpeak_end_s}",
            "peak": f"{peak_start_s}–{peak_end_s}",
            "prime_start_hhmm": prime_start_s,
            "offpeak_start_hhmm": offpeak_start_s,
        },
        "next_offpeak_at": next_offpeak_utc.isoformat(),
        "next_offpeak_local": next_offpeak_local.strftime("%m-%d %H:%M"),
        "seconds_to_offpeak": sec_to_offpeak,
        "next_prime_at": next_prime_utc.isoformat(),
        "next_prime_local": next_prime_local.strftime("%m-%d %H:%M"),
        "seconds_to_prime": sec_to_prime,
    }
