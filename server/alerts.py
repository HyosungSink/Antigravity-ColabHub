"""Idle runtime duration tracking, 90-min disconnect countdown, and low-balance alert evaluation."""

from __future__ import annotations

import threading
import time
from datetime import timezone
from typing import Any, Optional

from engine_utils import COLAB_IDLE_TIMEOUT_MINUTES
from settings import parse_iso_timestamp

_activity_lock = threading.Lock()
_endpoint_activity: dict[str, dict[str, Any]] = {}


def reset_tracker() -> None:
    with _activity_lock:
        _endpoint_activity.clear()


def mark_endpoint_active(
    endpoint: str,
    now_ts: Optional[float] = None,
    account_id: Optional[str] = None,
) -> None:
    if not endpoint:
        return
    ts = now_ts if now_ts is not None else time.time()
    scope = (account_id or "").strip().lower()
    with _activity_lock:
        rec = _endpoint_activity.get(endpoint) or {}
        rec["last_active_ts"] = ts
        if scope:
            rec["account_id"] = scope
        _endpoint_activity[endpoint] = rec


def _extract_exec_timestamp(last_execution: Optional[str]) -> Optional[float]:
    if not last_execution or " @ " not in last_execution:
        return None
    _, ts_part = last_execution.rsplit(" @ ", 1)
    dt = parse_iso_timestamp(ts_part.strip())
    if dt is None:
        return None
    # Legacy timestamps without tzinfo were recorded in local time; aware timestamps use UTC
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.timestamp()


def _parse_iso_epoch(ts: Optional[str]) -> Optional[float]:
    dt = parse_iso_timestamp(ts)
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def evaluate_alerts(
    assignments_data: list[dict[str, Any]],
    usage_data: Optional[dict[str, Any]],
    preferences: dict[str, Any],
    now_ts: Optional[float] = None,
    account_id: Optional[str] = None,
) -> dict[str, Any]:
    """Annotate assignments with idle duration, 90-min disconnect countdown, and compute alerts."""
    now = now_ts if now_ts is not None else time.time()
    idle_threshold = int(preferences.get("idle_alert_minutes") or 0)
    low_bal_threshold = float(preferences.get("low_balance_threshold") or 0.0)
    keep_alive_on = bool(preferences.get("keep_alive_enabled", True))
    scope = (account_id or "").strip().lower()

    active_endpoints = {str(a.get("endpoint") or "") for a in assignments_data}
    idle_alerts: list[dict[str, Any]] = []

    with _activity_lock:
        for stale_ep, stale_rec in list(_endpoint_activity.items()):
            rec_scope = str((stale_rec or {}).get("account_id") or "")
            if stale_ep not in active_endpoints and rec_scope == scope:
                _endpoint_activity.pop(stale_ep, None)

        for a in assignments_data:
            ep = str(a.get("endpoint") or "")
            kstatus = str(a.get("kernel_status") or "ready")
            last_exec = a.get("last_execution")
            jupyter_last_act = _parse_iso_epoch(a.get("jupyter_last_activity"))
            rec = _endpoint_activity.get(ep)

            if kstatus == "busy":
                _endpoint_activity[ep] = {
                    "last_active_ts": now,
                    "last_exec_sig": last_exec,
                    "account_id": scope,
                }
                a["idle_minutes"] = 0
                a["idle_countdown_minutes"] = COLAB_IDLE_TIMEOUT_MINUTES
                a["is_idle_alert"] = False
                continue

            if rec is None:
                exec_ts = _extract_exec_timestamp(last_exec)
                candidates = [t for t in (exec_ts, jupyter_last_act) if t is not None and t <= now]
                initial_ts = max(candidates) if candidates else now
                rec = {
                    "last_active_ts": initial_ts,
                    "last_exec_sig": last_exec,
                    "account_id": scope,
                }
                _endpoint_activity[ep] = rec
            else:
                rec["account_id"] = scope
                if jupyter_last_act is not None and jupyter_last_act <= now:
                    rec["last_active_ts"] = max(float(rec["last_active_ts"]), jupyter_last_act)
                if last_exec and last_exec != rec.get("last_exec_sig"):
                    exec_ts = _extract_exec_timestamp(last_exec)
                    cand_ts = exec_ts if (exec_ts is not None and exec_ts <= now) else now
                    rec["last_active_ts"] = max(float(rec["last_active_ts"]), cand_ts)
                    rec["last_exec_sig"] = last_exec

            idle_mins = max(0, int((now - float(rec["last_active_ts"])) // 60))
            countdown_mins = max(0, COLAB_IDLE_TIMEOUT_MINUTES - idle_mins)
            # When keep-alive is disabled, surface forgotten-idle alert once threshold exceeded
            is_alert = bool((not keep_alive_on) and idle_threshold > 0 and idle_mins >= idle_threshold)
            a["idle_minutes"] = idle_mins
            a["idle_countdown_minutes"] = countdown_mins
            a["is_idle_alert"] = is_alert

            if is_alert:
                idle_alerts.append(
                    {
                        "endpoint": ep,
                        "name": a.get("name"),
                        "hardware": a.get("hardware") or "CPU",
                        "idle_minutes": idle_mins,
                        "idle_countdown_minutes": countdown_mins,
                        "rate_hourly": a.get("rate_hourly"),
                    }
                )

    balance = usage_data.get("balance") if isinstance(usage_data, dict) else None
    low_bal_active = bool(
        low_bal_threshold > 0
        and isinstance(balance, (int, float))
        and float(balance) <= low_bal_threshold
    )

    return {
        "low_balance": {
            "active": low_bal_active,
            "balance": round(float(balance), 2) if isinstance(balance, (int, float)) else None,
            "threshold": round(low_bal_threshold, 2),
        },
        "idle_runtimes": idle_alerts,
        "idle_threshold_minutes": idle_threshold,
        "keep_alive_enabled": keep_alive_on,
    }
