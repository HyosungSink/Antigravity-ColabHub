"""Persistent Compute Unit (CU) Billing Ledger with Active vs. Idle breakdown (P1-2).

Stores reconciled runtime sessions in `<data_dir>/cu_ledger.json`:
- Dual-rail CU accounting: tracks both rate*duration estimates AND actual balance
  delta (when a single runtime is active), reconciling on every heartbeat & close.
- Active vs. Idle breakdown: splits elapsed runtime & CU burned into active compute
  (kernel busy, GPU util >= 5%, or active detached job) vs. idle standby.
- Records exact stop reason (`manual`, `watchdog_deadline`, `watchdog_idle`,
  `spending_cap`, `balance_floor`, `auto_stop`, `reclaimed_or_external`).
- Computes today / 7-day / 30-day totals, idle waste percentage, and daily trend
  buckets for inline SVG stacked charts in the ColabHub dashboard.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from settings import atomic_write_json, file_lock, get_data_dir, normalize_account_id

logger = logging.getLogger("colabhub.ledger")

MAX_LEDGER_SESSIONS = 500
MAX_HEARTBEAT_GAP_SEC = 1800.0  # Cap single heartbeat integration step at 30 min


def _iso_from_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _local_day_key(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


class CuLedgerManager:
    """Thread-safe persistent CU ledger with dual-rail accounting and daily trend analytics."""

    def __init__(self) -> None:
        self._lock = threading.RLock()

    def _path(self) -> Path:
        return get_data_dir() / "cu_ledger.json"

    def _lock_path(self) -> Path:
        return get_data_dir() / ".cu_ledger.lock"

    def _load(self) -> dict[str, Any]:
        p = self._path()
        if not p.is_file():
            return {"active": {}, "sessions": []}
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                active = raw.get("active") if isinstance(raw.get("active"), dict) else {}
                sessions = raw.get("sessions") if isinstance(raw.get("sessions"), list) else []
                return {"active": active, "sessions": sessions}
        except Exception as exc:
            logger.debug("Failed loading cu_ledger.json: %s", exc)
        return {"active": {}, "sessions": []}

    def _save(self, data: dict[str, Any]) -> None:
        sessions = data.get("sessions") or []
        if len(sessions) > MAX_LEDGER_SESSIONS:
            data["sessions"] = sessions[:MAX_LEDGER_SESSIONS]
        atomic_write_json(self._path(), data)

    def _is_runtime_active(self, a: dict[str, Any], active_job_eps: set[str]) -> bool:
        ep = str(a.get("endpoint") or "")
        if ep and ep in active_job_eps:
            return True
        if str(a.get("kernel_status") or "").lower() == "busy":
            return True
        specs = a.get("specs")
        if isinstance(specs, dict):
            util = specs.get("gpu_util_pct")
            if isinstance(util, (int, float)) and float(util) >= 5.0:
                return True
        return False

    def _reconcile_spent(
        self,
        rec: dict[str, Any],
        *,
        balance_val: Optional[float],
        is_single_runtime: bool,
    ) -> float:
        est = float(rec.get("estimated_cu") or 0.0)
        had_concurrent = bool(rec.get("had_concurrent_siblings"))
        if (
            is_single_runtime
            and not had_concurrent
            and balance_val is not None
            and rec.get("start_balance") is not None
        ):
            actual_drop = max(0.0, float(rec["start_balance"]) - balance_val)
            rec["actual_drop_cu"] = round(actual_drop, 4)
            # Dual-rail: prefer larger of actual balance drop vs rate estimate when solo VM
            return round(max(est, actual_drop), 3)
        prev_actual = rec.get("actual_drop_cu")
        if not had_concurrent and isinstance(prev_actual, (int, float)):
            return round(max(est, float(prev_actual)), 3)
        return round(est, 3)

    def _finalize_record(
        self,
        rec: dict[str, Any],
        *,
        now: float,
        stop_reason: str,
        balance_val: Optional[float] = None,
        is_single_runtime: bool = False,
    ) -> dict[str, Any]:
        started = float(rec.get("started_ts") or now)
        duration_sec = max(0, int(round(now - started)))
        active_sec = float(rec.get("active_seconds") or 0.0)
        idle_sec = float(rec.get("idle_seconds") or 0.0)
        total_tracked = active_sec + idle_sec

        spent_cu = self._reconcile_spent(
            rec, balance_val=balance_val, is_single_runtime=is_single_runtime
        )
        if total_tracked > 0:
            active_ratio = min(1.0, max(0.0, active_sec / total_tracked))
        else:
            active_ratio = 1.0
        active_cu = round(spent_cu * active_ratio, 3)
        idle_cu = round(max(0.0, spent_cu - active_cu), 3)

        return {
            "endpoint": str(rec.get("endpoint") or ""),
            "session": str(rec.get("session") or rec.get("endpoint") or ""),
            "account_id": str(rec.get("account_id") or ""),
            "hardware": str(rec.get("hardware") or "CPU"),
            "shape": str(rec.get("shape") or "Standard"),
            "started_at": str(rec.get("started_at") or _iso_from_ts(started)),
            "ended_at": _iso_from_ts(now),
            "ended_ts": now,
            "day": _local_day_key(now),
            "duration_seconds": duration_sec,
            "active_seconds": int(round(active_sec)),
            "idle_seconds": int(round(idle_sec)),
            "rate_hourly": float(rec.get("rate_hourly") or 0.0),
            "estimated_cu": round(float(rec.get("estimated_cu") or 0.0), 3),
            "actual_drop_cu": rec.get("actual_drop_cu"),
            "spent_cu": spent_cu,
            "active_cu": active_cu,
            "idle_cu": idle_cu,
            "stop_reason": stop_reason,
        }

    def record_heartbeat(
        self,
        assignments_data: list[dict[str, Any]],
        usage_data: Optional[dict[str, Any]],
        *,
        account_id: str = "",
        active_job_endpoints: Optional[set[str]] = None,
        now_ts: Optional[float] = None,
    ) -> None:
        """Update active runtime ledger accumulators and auto-close vanished runtimes."""
        now = now_ts if now_ts is not None else time.time()
        scope = normalize_account_id(account_id)
        balance = usage_data.get("balance") if isinstance(usage_data, dict) else None
        balance_val = float(balance) if isinstance(balance, (int, float)) else None
        total_rate = usage_data.get("rate_hourly") if isinstance(usage_data, dict) else None
        active_job_eps = active_job_endpoints or set()
        live_eps = {str(a.get("endpoint") or "") for a in assignments_data if a.get("endpoint")}
        is_single = len(live_eps) == 1
        has_concurrent = len(live_eps) > 1

        with self._lock, file_lock(self._lock_path()):
            data = self._load()
            active: dict[str, dict[str, Any]] = data["active"]
            sessions: list[dict[str, Any]] = data["sessions"]
            changed = False

            # Count active runtimes strictly in this account scope
            scope_active_eps = [
                ep
                for ep, rec in active.items()
                if normalize_account_id(rec.get("account_id")) == scope
            ]

            # 1. Close any runtime in THIS exact scope that disappeared without explicit close
            for ep, rec in list(active.items()):
                rec_scope = normalize_account_id(rec.get("account_id"))
                if rec_scope != scope:
                    continue
                if ep not in live_eps:
                    closed = self._finalize_record(
                        rec,
                        now=now,
                        stop_reason="reclaimed_or_external",
                        balance_val=balance_val if len(live_eps) == 0 else None,
                        is_single_runtime=(len(live_eps) == 0 and len(scope_active_eps) == 1),
                    )
                    sessions.insert(0, closed)
                    active.pop(ep, None)
                    changed = True

            # 2. Create or update active runtime accumulators
            for a in assignments_data:
                ep = str(a.get("endpoint") or "")
                if not ep:
                    continue
                hw = str(a.get("hardware") or "CPU")
                shape = str(a.get("shape") or "Standard")
                sess_name = str(a.get("name") or ep)
                rate = a.get("rate_hourly")
                if not isinstance(rate, (int, float)) or rate <= 0:
                    if is_single and isinstance(total_rate, (int, float)) and total_rate > 0:
                        rate = float(total_rate)
                    else:
                        rate = 0.0
                else:
                    rate = float(rate)

                is_busy = self._is_runtime_active(a, active_job_eps)
                rec = active.get(ep)
                if rec is None:
                    active[ep] = {
                        "endpoint": ep,
                        "session": sess_name,
                        "account_id": scope,
                        "hardware": hw,
                        "shape": shape,
                        "started_ts": now,
                        "started_at": _iso_from_ts(now),
                        "last_ts": now,
                        "start_balance": balance_val,
                        "rate_hourly": rate,
                        "estimated_cu": 0.0,
                        "actual_drop_cu": None,
                        "active_seconds": 0.0,
                        "idle_seconds": 0.0,
                        "last_state": "active" if is_busy else "idle",
                        "had_concurrent_siblings": has_concurrent,
                    }
                    changed = True
                else:
                    if has_concurrent:
                        rec["had_concurrent_siblings"] = True
                    dt = min(MAX_HEARTBEAT_GAP_SEC, max(0.0, now - float(rec.get("last_ts") or now)))
                    if dt > 0:
                        eff_rate = rate if rate > 0 else float(rec.get("rate_hourly") or 0.0)
                        rec["estimated_cu"] = float(rec.get("estimated_cu") or 0.0) + (dt / 3600.0) * eff_rate
                        if is_busy:
                            rec["active_seconds"] = float(rec.get("active_seconds") or 0.0) + dt
                        else:
                            rec["idle_seconds"] = float(rec.get("idle_seconds") or 0.0) + dt
                    if rec.get("start_balance") is None and balance_val is not None:
                        rec["start_balance"] = balance_val
                    if rate > 0:
                        rec["rate_hourly"] = rate
                    if sess_name and sess_name != ep:
                        rec["session"] = sess_name
                    rec["hardware"] = hw
                    rec["shape"] = shape
                    rec["last_ts"] = now
                    rec["last_state"] = "active" if is_busy else "idle"
                    self._reconcile_spent(rec, balance_val=balance_val, is_single_runtime=is_single)
                    changed = True

            if changed:
                try:
                    self._save(data)
                except OSError as exc:
                    logger.debug("Failed saving cu_ledger.json: %s", exc)

    def close_runtime(
        self,
        endpoint_or_name: str,
        *,
        stop_reason: str = "manual",
        balance_val: Optional[float] = None,
        now_ts: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        """Explicitly finalize an active runtime entry with a known stop reason."""
        now = now_ts if now_ts is not None else time.time()
        target = (endpoint_or_name or "").strip()
        if not target:
            return None

        with self._lock, file_lock(self._lock_path()):
            data = self._load()
            active: dict[str, dict[str, Any]] = data["active"]
            match_ep = None
            if target in active:
                match_ep = target
            else:
                for ep, rec in active.items():
                    if rec.get("session") == target:
                        match_ep = ep
                        break
            if not match_ep:
                return None

            rec = active.pop(match_ep)
            rec_scope = normalize_account_id(rec.get("account_id"))
            same_scope_left = sum(
                1 for r in active.values() if normalize_account_id(r.get("account_id")) == rec_scope
            )
            # Integrate final slice since last heartbeat
            dt = min(MAX_HEARTBEAT_GAP_SEC, max(0.0, now - float(rec.get("last_ts") or now)))
            if dt > 0:
                eff_rate = float(rec.get("rate_hourly") or 0.0)
                rec["estimated_cu"] = float(rec.get("estimated_cu") or 0.0) + (dt / 3600.0) * eff_rate
                if rec.get("last_state") == "active":
                    rec["active_seconds"] = float(rec.get("active_seconds") or 0.0) + dt
                else:
                    rec["idle_seconds"] = float(rec.get("idle_seconds") or 0.0) + dt

            closed = self._finalize_record(
                rec,
                now=now,
                stop_reason=stop_reason,
                balance_val=balance_val,
                is_single_runtime=(same_scope_left == 0),
            )
            data["sessions"].insert(0, closed)
            try:
                self._save(data)
            except OSError as exc:
                logger.debug("Failed saving closed ledger entry: %s", exc)
            return closed

    def get_summary(
        self,
        *,
        days: int = 14,
        account_id: str = "",
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        """Compute today/7d/30d totals, active vs idle split, daily trend points, and recent sessions."""
        now = now_ts if now_ts is not None else time.time()
        trend_days = max(7, min(30, int(days or 14)))
        scope = normalize_account_id(account_id)

        with self._lock:
            data = self._load()
            active_raw = dict(data["active"])
            closed_raw = list(data["sessions"])

        today_dt = datetime.fromtimestamp(now)
        today_str = today_dt.strftime("%Y-%m-%d")
        cutoff_7d = (today_dt - timedelta(days=6)).strftime("%Y-%m-%d")
        cutoff_30d = (today_dt - timedelta(days=29)).strftime("%Y-%m-%d")

        # Include live active sessions as live estimates so today's chart updates in real time
        live_entries: list[dict[str, Any]] = []
        for ep, rec in active_raw.items():
            if scope and normalize_account_id(rec.get("account_id")) not in ("", scope):
                continue
            live_entries.append(
                self._finalize_record(
                    dict(rec),
                    now=now,
                    stop_reason="running",
                    balance_val=None,
                    is_single_runtime=(len(active_raw) == 1),
                )
            )

        closed_filtered = [
            s
            for s in closed_raw
            if isinstance(s, dict)
            and (not scope or normalize_account_id(s.get("account_id")) in ("", scope))
        ]
        all_entries = [*live_entries, *closed_filtered]

        # Build daily buckets for the trend window
        day_buckets: dict[str, dict[str, Any]] = {}
        ordered_days: list[str] = []
        for i in range(trend_days - 1, -1, -1):
            d_str = (today_dt - timedelta(days=i)).strftime("%Y-%m-%d")
            ordered_days.append(d_str)
            day_buckets[d_str] = {
                "date": d_str,
                "label": d_str[5:],
                "cu": 0.0,
                "active_cu": 0.0,
                "idle_cu": 0.0,
                "sessions": 0,
            }

        today_cu = 0.0
        week_cu = 0.0
        month_cu = 0.0
        month_active_cu = 0.0
        month_idle_cu = 0.0

        for entry in all_entries:
            day = str(entry.get("day") or str(entry.get("ended_at") or "")[:10])
            spent = float(entry.get("spent_cu") or 0.0)
            act_cu = float(entry.get("active_cu") or 0.0)
            idl_cu = float(entry.get("idle_cu") or 0.0)

            if day == today_str:
                today_cu += spent
            if day >= cutoff_7d:
                week_cu += spent
            if day >= cutoff_30d:
                month_cu += spent
                month_active_cu += act_cu
                month_idle_cu += idl_cu
            if day in day_buckets:
                b = day_buckets[day]
                b["cu"] = round(b["cu"] + spent, 3)
                b["active_cu"] = round(b["active_cu"] + act_cu, 3)
                b["idle_cu"] = round(b["idle_cu"] + idl_cu, 3)
                b["sessions"] += 1

        idle_pct = round((month_idle_cu / month_cu) * 100.0, 1) if month_cu > 0 else 0.0
        return {
            "today_cu": round(today_cu, 2),
            "days_7_cu": round(week_cu, 2),
            "days_30_cu": round(month_cu, 2),
            "active_30_cu": round(month_active_cu, 2),
            "idle_30_cu": round(month_idle_cu, 2),
            "idle_pct": idle_pct,
            "total_sessions": len(closed_filtered),
            "active_sessions": len(live_entries),
            "daily_trend": [day_buckets[d] for d in ordered_days],
            "recent_sessions": all_entries[:20],
        }
