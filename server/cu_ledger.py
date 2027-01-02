"""Persistent Compute Unit (CU) Billing Ledger & Full Machine Usage Archive.

Stores active runtime accumulators in `<data_dir>/cu_ledger.json` and appends EVERY
closed machine session permanently (zero truncation) to `<data_dir>/logs/usage/sessions.jsonl`
with an O(1) `<data_dir>/logs/usage/index.json` summary:
- Dual-rail CU accounting: rate*duration estimates reconciled against solo balance delta.
- Active vs. Idle breakdown: splits runtime & CU into active compute vs. idle standby.
- Sticky hardware profile & load peaks: captures `gpu_name`, `gpu_vram_total_gb`,
  `ram_total_gb`, `region`, `zone`, `location_label`, `peak_vram_used_gb`,
  `peak_gpu_util_pct`, `avg_gpu_util_pct`, `peak_gpu_temp_c`, `peak_ram_used_gb`.
- Second-level start/end accuracy: supports `record_session_start()` on create/snipe,
  automatic back-anchoring to Jupyter `/api/status` `started` timestamp, and ephemeral
  short-session capture from Chrome companion extension lifecycle events.
- Full filterable/paginated history query (`query_history`) and UTF-8-BOM CSV / JSON export.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from settings import (
    atomic_write_json,
    file_lock,
    get_data_dir,
    normalize_account_id,
    parse_iso_timestamp,
)

logger = logging.getLogger("colabhub.ledger")

MAX_HOT_LEDGER_SESSIONS = 500  # Hot cache in cu_ledger.json; sessions.jsonl is UNLIMITED
MAX_LEDGER_SESSIONS = MAX_HOT_LEDGER_SESSIONS  # Backward-compatible alias
MAX_HEARTBEAT_GAP_SEC = 1800.0  # Cap single heartbeat integration step at 30 min
MAX_JUPYTER_BACKANCHOR_SEC = 24 * 3600.0
KNOWN_HARDWARE_ORDER: tuple[str, ...] = (
    "H100",
    "G4",
    "A100",
    "L4",
    "T4",
    "V6E1",
    "V5E1",
    "V2-8",
    "CPU",
)

EXPORT_CSV_COLUMNS: tuple[str, ...] = (
    "started_at",
    "ended_at",
    "day",
    "account_id",
    "session",
    "endpoint",
    "hardware",
    "shape",
    "gpu_name",
    "gpu_vram_total_gb",
    "peak_vram_used_gb",
    "peak_gpu_util_pct",
    "avg_gpu_util_pct",
    "peak_gpu_temp_c",
    "ram_total_gb",
    "peak_ram_used_gb",
    "region",
    "zone",
    "location_label",
    "duration_seconds",
    "active_seconds",
    "idle_seconds",
    "rate_hourly",
    "spent_cu",
    "active_cu",
    "idle_cu",
    "actual_drop_cu",
    "stop_reason",
    "source",
    "start_precision",
)


def _iso_from_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _local_day_key(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def _entry_local_day(entry: dict[str, Any]) -> str:
    """Resolve an entry's local YYYY-MM-DD day, converting UTC ended_at to local tz when day is missing."""
    raw_day = str(entry.get("day") or "").strip()
    if len(raw_day) >= 10:
        return raw_day[:10]
    ended_ts = _safe_float(entry.get("ended_ts"))
    if ended_ts is not None and ended_ts > 0:
        return _local_day_key(ended_ts)
    ended_at = str(entry.get("ended_at") or "").strip()
    if ended_at:
        dt_obj = parse_iso_timestamp(ended_at)
        if dt_obj is not None:
            return _local_day_key(dt_obj.timestamp())
        return ended_at[:10]
    return ""


_PLAIN_NUMBER_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")


def _sanitize_csv_cell(val: Any) -> Any:
    """Neutralize Excel/Numbers CSV formula injection while preserving plain numeric values."""
    if val is None:
        return ""
    if not isinstance(val, str):
        return val
    if not val:
        return ""
    if val[0] in ("=", "+", "-", "@", "\t", "\r"):
        if val[0] in ("+", "-") and _PLAIN_NUMBER_RE.match(val.strip()):
            return val
        return "'" + val
    return val


def _is_tpu_hw(hw: str) -> bool:
    u = str(hw or "").strip().upper()
    return u in ("V5E1", "V6E1", "V2-8", "TPU") or u.startswith("V5") or u.startswith("V6")


def _web_hw_matches(web_hw: str, rec_hw: str) -> bool:
    """Match Colab Web hardware labels against tracked runtime hardware without cross-matching CPU/GPU/TPU."""
    wh = str(web_hw or "").strip().upper()
    rh = str(rec_hw or "").strip().upper()
    if not wh or not rh:
        return False
    if wh == "GPU":
        return rh != "CPU" and not _is_tpu_hw(rh)
    if wh == "TPU":
        return _is_tpu_hw(rh)
    return rh == wh


def _safe_float(val: Any) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    try:
        return float(str(val).strip())
    except (TypeError, ValueError):
        return None


def _safe_int(val: Any) -> Optional[int]:
    f = _safe_float(val)
    return int(round(f)) if f is not None else None


def _clean_str(val: Any, max_len: int = 120) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    return s[:max_len] if s else None


def map_watchdog_stop_reason(reason_text: str) -> str:
    """Map watchdog trigger text to a granular machine-readable stop_reason."""
    low = str(reason_text or "").strip().lower()
    if not low:
        return "cost_breaker"
    if "balance_floor" in low or "余额底线" in low or "底线" in low:
        return "balance_floor"
    if "spending_cap" in low or "预算" in low or "消费上限" in low or "熔断" in low:
        return "spending_cap"
    if "quiet_hours" in low or "静默时段" in low:
        return "quiet_hours"
    if "watchdog_idle" in low or "闲置" in low or "idle" in low:
        return "watchdog_idle"
    if (
        "watchdog_deadline" in low
        or "定时" in low
        or "最长运行" in low
        or "超时" in low
        or "deadline" in low
        or "max_runtime" in low
    ):
        return "watchdog_deadline"
    return "cost_breaker"


def _make_session_id(rec: dict[str, Any]) -> str:
    existing = str(rec.get("session_id") or "").strip()
    if existing:
        return existing
    ep = str(rec.get("endpoint") or "vm").strip()[:16]
    st = str(rec.get("started_at") or "").strip()[:19]
    en = str(rec.get("ended_at") or "").strip()[:19]
    return f"{ep}|{st}|{en}"


def _scrub_record(rec: dict[str, Any]) -> dict[str, Any]:
    try:
        from secrets_vault import scrub_secrets
    except Exception:
        return rec
    out = dict(rec)
    for k in ("session", "endpoint", "gpu_name", "region", "zone", "location_label", "account_id"):
        v = out.get(k)
        if isinstance(v, str) and v:
            out[k] = scrub_secrets(v)
    return out


def _merge_specs_into_record(rec: dict[str, Any], specs: Any) -> bool:
    """Merge sticky hardware profile & load telemetry peaks/averages into an active record."""
    if not isinstance(specs, dict) or not specs:
        return False
    changed = False

    # Sticky hardware & region profile (preserve once captured)
    for str_key in ("gpu_name", "region", "zone", "location_label"):
        val = _clean_str(specs.get(str_key))
        if val and rec.get(str_key) != val:
            rec[str_key] = val
            changed = True

    vram_tot = _safe_float(specs.get("gpu_vram_total_gb"))
    if vram_tot is not None and vram_tot > 0:
        v_r = round(vram_tot, 2)
        if rec.get("gpu_vram_total_gb") != v_r:
            rec["gpu_vram_total_gb"] = v_r
            changed = True

    ram_tot = _safe_float(specs.get("ram_total_gb"))
    if ram_tot is not None and ram_tot > 0:
        r_r = round(ram_tot, 1)
        if rec.get("ram_total_gb") != r_r:
            rec["ram_total_gb"] = r_r
            changed = True

    disk_tot = _safe_float(specs.get("disk_total_gb"))
    if disk_tot is not None and disk_tot > 0:
        d_r = round(disk_tot, 1)
        if rec.get("disk_total_gb") != d_r:
            rec["disk_total_gb"] = d_r
            changed = True

    # Load telemetry peaks & averages
    saw_live_metric = False
    vram_used = _safe_float(specs.get("gpu_vram_used_gb"))
    if vram_used is not None and vram_used >= 0:
        saw_live_metric = True
        vu_r = round(vram_used, 2)
        prev = _safe_float(rec.get("peak_vram_used_gb"))
        if prev is None or vu_r > prev:
            rec["peak_vram_used_gb"] = vu_r
            changed = True

    gpu_util = _safe_float(specs.get("gpu_util_pct"))
    if gpu_util is not None and 0.0 <= gpu_util <= 100.0:
        saw_live_metric = True
        u_int = int(round(gpu_util))
        prev_u = _safe_int(rec.get("peak_gpu_util_pct"))
        if prev_u is None or u_int > prev_u:
            rec["peak_gpu_util_pct"] = u_int
        rec["gpu_util_sum"] = round(float(rec.get("gpu_util_sum") or 0.0) + float(gpu_util), 2)
        rec["gpu_util_samples"] = int(rec.get("gpu_util_samples") or 0) + 1
        changed = True

    gpu_temp = _safe_int(specs.get("gpu_temp_c"))
    if gpu_temp is not None and 0 < gpu_temp < 150:
        saw_live_metric = True
        prev_t = _safe_int(rec.get("peak_gpu_temp_c"))
        if prev_t is None or gpu_temp > prev_t:
            rec["peak_gpu_temp_c"] = gpu_temp
            changed = True

    ram_used = _safe_float(specs.get("ram_used_gb"))
    if ram_used is not None and ram_used >= 0:
        saw_live_metric = True
        ru_r = round(ram_used, 1)
        prev_ru = _safe_float(rec.get("peak_ram_used_gb"))
        if prev_ru is None or ru_r > prev_ru:
            rec["peak_ram_used_gb"] = ru_r
            changed = True

    if saw_live_metric:
        rec["telemetry_samples"] = int(rec.get("telemetry_samples") or 0) + 1
        changed = True

    return changed


class CuLedgerManager:
    """Thread-safe persistent CU ledger + unlimited machine usage archive."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._web_tabs: dict[str, dict[str, Any]] = {}

    def _path(self) -> Path:
        return get_data_dir() / "cu_ledger.json"

    def _lock_path(self) -> Path:
        return get_data_dir() / ".cu_ledger.lock"

    def _usage_dir(self) -> Path:
        d = get_data_dir() / "logs" / "usage"
        d.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
        return d

    def _archive_path(self) -> Path:
        return self._usage_dir() / "sessions.jsonl"

    def _index_path(self) -> Path:
        return self._usage_dir() / "index.json"

    def _exports_dir(self) -> Path:
        d = get_data_dir() / "exports"
        d.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
        return d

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
        if len(sessions) > MAX_HOT_LEDGER_SESSIONS:
            data["sessions"] = sessions[:MAX_HOT_LEDGER_SESSIONS]
        atomic_write_json(self._path(), data)

    def _read_index(self) -> dict[str, Any]:
        ip = self._index_path()
        if ip.is_file():
            try:
                raw = json.loads(ip.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return raw
            except Exception:
                pass
        return {
            "schema_version": 1,
            "total_archived": 0,
            "by_hardware": {},
            "by_account": {},
            "accounts": [],
            "migrated_from_ledger": False,
        }

    def _is_index_missing_or_corrupt(self) -> bool:
        ip = self._index_path()
        if not ip.is_file():
            return True
        try:
            raw = json.loads(ip.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return True
            if not isinstance(raw.get("by_hardware"), dict) or not isinstance(raw.get("by_account"), dict):
                return True
            ap = self._archive_path()
            if int(raw.get("total_archived") or 0) <= 0 and ap.is_file() and ap.stat().st_size > 0:
                return True
            return False
        except Exception:
            return True

    def _rebuild_index_from_archive_locked(self, *, migrated_from_ledger: bool = True) -> dict[str, Any]:
        """Rebuild total_archived, by_hardware, and by_account directly from sessions.jsonl."""
        ap = self._archive_path()
        total = 0
        by_hw: dict[str, int] = {}
        by_acct: dict[str, dict[str, Any]] = {}
        accts: set[str] = set()
        if ap.is_file():
            try:
                with ap.open("r", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        if not isinstance(obj, dict):
                            continue
                        total += 1
                        hw = str(obj.get("hardware") or "CPU").strip().upper() or "CPU"
                        by_hw[hw] = int(by_hw.get(hw) or 0) + 1
                        aid = normalize_account_id(obj.get("account_id"))
                        if aid:
                            accts.add(aid)
                        acct_bucket = by_acct.setdefault(aid, {"total": 0, "by_hardware": {}})
                        acct_bucket["total"] = int(acct_bucket.get("total") or 0) + 1
                        acct_hw = acct_bucket["by_hardware"]
                        acct_hw[hw] = int(acct_hw.get(hw) or 0) + 1
            except OSError as exc:
                logger.debug("Failed rebuilding usage archive index.json: %s", exc)
        idx = {
            "schema_version": 1,
            "total_archived": total,
            "by_hardware": by_hw,
            "by_account": by_acct,
            "accounts": sorted(accts),
            "migrated_from_ledger": migrated_from_ledger,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        self._write_index(idx)
        return idx

    def _write_index(self, idx: dict[str, Any]) -> None:
        try:
            atomic_write_json(self._index_path(), idx)
        except OSError as exc:
            logger.debug("Failed writing usage archive index.json: %s", exc)

    def _append_archive_lines_locked(self, entries: list[dict[str, Any]]) -> None:
        if not entries:
            return
        ap = self._archive_path()
        if ap.is_file() and ap.stat().st_size > 0 and self._is_index_missing_or_corrupt():
            idx = self._rebuild_index_from_archive_locked(migrated_from_ledger=True)
        else:
            idx = self._read_index()
        by_hw = dict(idx.get("by_hardware") or {})
        raw_by_acct = idx.get("by_account")
        by_acct: dict[str, dict[str, Any]] = {}
        if isinstance(raw_by_acct, dict):
            for k, v in raw_by_acct.items():
                if isinstance(v, dict):
                    by_acct[str(k)] = {
                        "total": int(v.get("total") or 0),
                        "by_hardware": dict(v.get("by_hardware") or {}),
                    }
        accts = set(str(a) for a in (idx.get("accounts") or []) if a)
        total = int(idx.get("total_archived") or 0)

        try:
            with ap.open("a", encoding="utf-8") as fh:
                for raw_entry in entries:
                    clean = _scrub_record(dict(raw_entry))
                    clean["session_id"] = _make_session_id(clean)
                    fh.write(json.dumps(clean, ensure_ascii=False) + "\n")
                    hw = str(clean.get("hardware") or "CPU").strip().upper() or "CPU"
                    by_hw[hw] = int(by_hw.get(hw) or 0) + 1
                    aid = normalize_account_id(clean.get("account_id"))
                    if aid:
                        accts.add(aid)
                    acct_bucket = by_acct.setdefault(aid, {"total": 0, "by_hardware": {}})
                    acct_bucket["total"] = int(acct_bucket.get("total") or 0) + 1
                    acct_hw = acct_bucket["by_hardware"]
                    acct_hw[hw] = int(acct_hw.get(hw) or 0) + 1
                    total += 1
            try:
                os.chmod(ap, 0o600)
            except OSError:
                pass
            idx["schema_version"] = 1
            idx["total_archived"] = total
            idx["by_hardware"] = by_hw
            idx["by_account"] = by_acct
            idx["accounts"] = sorted(accts)
            idx["updated_at"] = datetime.now(timezone.utc).isoformat()
            self._write_index(idx)
        except OSError as exc:
            logger.debug("Failed appending to usage archive: %s", exc)

    def _ensure_archive_migrated_locked(self, data: dict[str, Any]) -> None:
        """Idempotently import pre-existing cu_ledger.json sessions and rebuild index.json if missing/corrupt."""
        ap = self._archive_path()
        idx_corrupt = self._is_index_missing_or_corrupt()
        idx = self._read_index()
        if idx.get("migrated_from_ledger") and not idx_corrupt:
            return
        existing_sessions = [s for s in (data.get("sessions") or []) if isinstance(s, dict)]
        existing_ids: set[str] = set()
        if ap.is_file():
            try:
                with ap.open("r", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                            if isinstance(obj, dict):
                                existing_ids.add(_make_session_id(obj))
                        except Exception:
                            continue
            except OSError:
                pass

        # Rebuild index first when missing/corrupt and sessions.jsonl already has records
        if idx_corrupt and ap.is_file() and ap.stat().st_size > 0:
            self._rebuild_index_from_archive_locked(migrated_from_ledger=bool(idx.get("migrated_from_ledger")))

        # Append in chronological order (oldest first, newest last)
        to_append: list[dict[str, Any]] = []
        for s in reversed(existing_sessions):
            sid = _make_session_id(s)
            if sid not in existing_ids:
                existing_ids.add(sid)
                s_copy = dict(s)
                s_copy["session_id"] = sid
                to_append.append(s_copy)

        if to_append:
            self._append_archive_lines_locked(to_append)
        if self._is_index_missing_or_corrupt():
            self._rebuild_index_from_archive_locked(migrated_from_ledger=True)
        else:
            idx2 = self._read_index()
            idx2["migrated_from_ledger"] = True
            self._write_index(idx2)

    def get_active_account_ids(self) -> list[str]:
        """Return distinct normalized account IDs that currently have active ledger records."""
        with self._lock:
            data = self._load()
            active = data.get("active") or {}
            out: list[str] = []
            seen: set[str] = set()
            for rec in active.values():
                if not isinstance(rec, dict):
                    continue
                aid = normalize_account_id(rec.get("account_id"))
                if aid and aid not in seen:
                    seen.add(aid)
                    out.append(aid)
            return out

    def ensure_archive_ready(self) -> dict[str, Any]:
        """Public idempotent startup/query hook ensuring legacy ledger entries are backfilled."""
        with self._lock, file_lock(self._lock_path()):
            data = self._load()
            self._ensure_archive_migrated_locked(data)
            return self._read_index()

    def _read_all_archived_sessions(self) -> list[dict[str, Any]]:
        """Read all archived closed sessions in newest-first order."""
        ap = self._archive_path()
        if not ap.is_file():
            return []
        out: list[dict[str, Any]] = []
        try:
            with ap.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        if isinstance(obj, dict):
                            out.append(obj)
                    except Exception:
                        continue
        except OSError as exc:
            logger.debug("Failed reading usage archive: %s", exc)
        out.reverse()
        return out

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

    def _maybe_anchor_jupyter_start(
        self,
        rec: dict[str, Any],
        jupyter_started: Any,
        *,
        now: float,
        eff_rate: float,
        is_busy: bool,
    ) -> bool:
        """Back-anchor started_ts to exact Jupyter /api/status boot time when discovered late."""
        if not jupyter_started:
            return False
        if rec.get("start_precision") in ("exact_colabhub", "exact_web", "exact_jupyter"):
            return False
        dt_obj = parse_iso_timestamp(str(jupyter_started))
        if dt_obj is None:
            return False
        j_ts = dt_obj.timestamp()
        cur_start = float(rec.get("started_ts") or now)
        if j_ts >= cur_start - 1.0:
            return False
        if (now - j_ts) > MAX_JUPYTER_BACKANCHOR_SEC or j_ts > now + 60.0:
            return False
        gap = min(MAX_JUPYTER_BACKANCHOR_SEC, cur_start - j_ts)
        rec["started_ts"] = j_ts
        rec["started_at"] = _iso_from_ts(j_ts)
        rec["start_precision"] = "exact_jupyter"
        if gap > 0:
            if eff_rate > 0:
                rec["estimated_cu"] = float(rec.get("estimated_cu") or 0.0) + (gap / 3600.0) * eff_rate
            if is_busy:
                rec["active_seconds"] = float(rec.get("active_seconds") or 0.0) + gap
            else:
                rec["idle_seconds"] = float(rec.get("idle_seconds") or 0.0) + gap
        return True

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

        util_samples = int(rec.get("gpu_util_samples") or 0)
        avg_util: Optional[float] = None
        if util_samples > 0:
            avg_util = round(float(rec.get("gpu_util_sum") or 0.0) / util_samples, 1)

        out: dict[str, Any] = {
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
            "source": str(rec.get("source") or "external"),
            "start_precision": str(rec.get("start_precision") or "heartbeat"),
            "gpu_name": rec.get("gpu_name"),
            "gpu_vram_total_gb": rec.get("gpu_vram_total_gb"),
            "ram_total_gb": rec.get("ram_total_gb"),
            "disk_total_gb": rec.get("disk_total_gb"),
            "region": rec.get("region"),
            "zone": rec.get("zone"),
            "location_label": rec.get("location_label"),
            "peak_vram_used_gb": rec.get("peak_vram_used_gb"),
            "peak_gpu_util_pct": rec.get("peak_gpu_util_pct"),
            "avg_gpu_util_pct": avg_util,
            "peak_gpu_temp_c": rec.get("peak_gpu_temp_c"),
            "peak_ram_used_gb": rec.get("peak_ram_used_gb"),
            "telemetry_samples": int(rec.get("telemetry_samples") or 0),
        }
        out["session_id"] = _make_session_id(out)
        return out

    def record_session_start(
        self,
        endpoint: str,
        *,
        session: str = "",
        account_id: str = "",
        hardware: str = "CPU",
        shape: str = "Standard",
        rate_hourly: float = 0.0,
        balance_val: Optional[float] = None,
        source: str = "colabhub",
        specs: Optional[dict[str, Any]] = None,
        started_ts: Optional[float] = None,
    ) -> None:
        """Record exact runtime creation/adoption timestamp & initial hardware profile immediately."""
        ep = (endpoint or "").strip()
        if not ep:
            return
        now = started_ts if started_ts is not None else time.time()
        scope = normalize_account_id(account_id)
        hw = str(hardware or "CPU").strip().upper() or "CPU"
        sh = str(shape or "Standard").strip() or "Standard"
        sess_name = (session or "").strip() or ep
        precision = "exact_web" if source in ("web_browser", "web_sniper") else "exact_colabhub"

        with self._lock, file_lock(self._lock_path()):
            data = self._load()
            self._ensure_archive_migrated_locked(data)
            active: dict[str, dict[str, Any]] = data["active"]
            rec = active.get(ep)
            if rec is None:
                same_scope = [
                    k
                    for k, r in active.items()
                    if normalize_account_id(r.get("account_id")) == scope
                ]
                for sibling_ep in same_scope:
                    active[sibling_ep]["had_concurrent_siblings"] = True
                rec = {
                    "endpoint": ep,
                    "session": sess_name,
                    "account_id": scope,
                    "hardware": hw,
                    "shape": sh,
                    "started_ts": now,
                    "started_at": _iso_from_ts(now),
                    "last_ts": now,
                    "start_balance": balance_val,
                    "rate_hourly": float(rate_hourly or 0.0),
                    "estimated_cu": 0.0,
                    "actual_drop_cu": None,
                    "active_seconds": 0.0,
                    "idle_seconds": 0.0,
                    "last_state": "idle",
                    "had_concurrent_siblings": len(same_scope) > 0,
                    "source": source,
                    "start_precision": precision,
                }
                active[ep] = rec
            else:
                if sess_name and sess_name != ep:
                    rec["session"] = sess_name
                if hw and hw != "CPU":
                    rec["hardware"] = hw
                if sh:
                    rec["shape"] = sh
                if rate_hourly and rate_hourly > 0:
                    rec["rate_hourly"] = float(rate_hourly)
                if source and rec.get("source") in (None, "", "external"):
                    rec["source"] = source
                if rec.get("start_precision") == "heartbeat" and now < float(rec.get("started_ts") or now):
                    rec["started_ts"] = now
                    rec["started_at"] = _iso_from_ts(now)
                    rec["start_precision"] = precision
            if specs:
                _merge_specs_into_record(rec, specs)
            try:
                self._save(data)
            except OSError as exc:
                logger.debug("Failed saving record_session_start: %s", exc)

    def enrich_active_runtime(
        self,
        endpoint: str,
        specs: Optional[dict[str, Any]],
        *,
        session: str = "",
        account_id: str = "",
    ) -> bool:
        """Persist freshly probed hardware specs (region, GPU model, temp, VRAM) into active record."""
        ep = (endpoint or "").strip()
        if not ep or not isinstance(specs, dict) or not specs:
            return False
        with self._lock, file_lock(self._lock_path()):
            data = self._load()
            rec = data["active"].get(ep)
            if rec is None:
                return False
            changed = _merge_specs_into_record(rec, specs)
            if session and rec.get("session") in ("", ep):
                rec["session"] = session
                changed = True
            if account_id and not rec.get("account_id"):
                rec["account_id"] = normalize_account_id(account_id)
                changed = True
            if changed:
                try:
                    self._save(data)
                except OSError as exc:
                    logger.debug("Failed saving enriched specs: %s", exc)
            return changed

    def record_heartbeat(
        self,
        assignments_data: list[dict[str, Any]],
        usage_data: Optional[dict[str, Any]],
        *,
        account_id: str = "",
        active_job_endpoints: Optional[set[str]] = None,
        now_ts: Optional[float] = None,
    ) -> None:
        """Update active runtime ledger accumulators, hardware/load peaks, and auto-close vanished VMs."""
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
            self._ensure_archive_migrated_locked(data)
            active: dict[str, dict[str, Any]] = data["active"]
            sessions: list[dict[str, Any]] = data["sessions"]
            newly_closed: list[dict[str, Any]] = []
            changed = False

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
                    # 15s grace window for brand-new ColabHub/Web sessions so an out-of-order
                    # poll never prematurely archives a 0s session as reclaimed_or_external.
                    if (
                        rec.get("start_precision") in ("exact_colabhub", "exact_web")
                        and not rec.get("pending_web_disconnect")
                        and (now - float(rec.get("started_ts") or 0.0)) < 15.0
                    ):
                        continue
                    # Integrate final slice since last heartbeat before closing
                    dt = min(MAX_HEARTBEAT_GAP_SEC, max(0.0, now - float(rec.get("last_ts") or now)))
                    if dt > 0:
                        eff_rate = float(rec.get("rate_hourly") or 0.0)
                        rec["estimated_cu"] = float(rec.get("estimated_cu") or 0.0) + (dt / 3600.0) * eff_rate
                        if rec.get("last_state") == "active":
                            rec["active_seconds"] = float(rec.get("active_seconds") or 0.0) + dt
                        else:
                            rec["idle_seconds"] = float(rec.get("idle_seconds") or 0.0) + dt
                    stop_r = (
                        "web_disconnect"
                        if rec.get("pending_web_disconnect")
                        else "reclaimed_or_external"
                    )
                    # Deduplicate dying external VMs already archived as ephemeral web-* disconnects
                    dup_web = False
                    if stop_r == "reclaimed_or_external" and rec.get("source") == "external":
                        rec_hw_u = str(rec.get("hardware") or "").strip().upper()
                        rec_start_ts = float(rec.get("started_ts") or now)
                        if (now - rec_start_ts) <= 120.0:
                            for prev_s in sessions[:15]:
                                if not isinstance(prev_s, dict):
                                    continue
                                if not str(prev_s.get("endpoint") or "").startswith("web-"):
                                    continue
                                if prev_s.get("stop_reason") != "web_disconnect":
                                    continue
                                if scope and normalize_account_id(prev_s.get("account_id")) != scope:
                                    continue
                                prev_hw = str(prev_s.get("hardware") or "").strip().upper()
                                prev_end = _safe_float(prev_s.get("ended_ts")) or 0.0
                                if (
                                    _web_hw_matches(prev_hw, rec_hw_u)
                                    and abs(prev_end - rec_start_ts) <= 30.0
                                ):
                                    dup_web = True
                                    break
                    if not dup_web:
                        closed = self._finalize_record(
                            rec,
                            now=now,
                            stop_reason=stop_r,
                            balance_val=balance_val if len(live_eps) == 0 else None,
                            is_single_runtime=(len(live_eps) == 0 and len(scope_active_eps) == 1),
                        )
                        sessions.insert(0, closed)
                        newly_closed.append(closed)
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
                    # Check if a recently connected Chrome extension tab matches this newly seen VM
                    matched_tab = self._match_pending_web_tab(scope, hw, now)
                    start_ts = now
                    source = "external"
                    precision = "heartbeat"
                    if matched_tab is not None:
                        matched_tab["matched_endpoint"] = ep
                        t_conn = float(matched_tab.get("connected_ts") or now)
                        if 0.0 <= (now - t_conn) <= 300.0:
                            start_ts = t_conn
                            source = "web_browser"
                            precision = "exact_web"
                            if matched_tab.get("title") and sess_name == ep:
                                sess_name = str(matched_tab["title"])

                    pre_gap = max(0.0, now - start_ts)
                    rec = {
                        "endpoint": ep,
                        "session": sess_name,
                        "account_id": scope,
                        "hardware": hw,
                        "shape": shape,
                        "started_ts": start_ts,
                        "started_at": _iso_from_ts(start_ts),
                        "last_ts": now,
                        "start_balance": balance_val,
                        "rate_hourly": rate,
                        "estimated_cu": (pre_gap / 3600.0) * rate if (pre_gap > 0 and rate > 0) else 0.0,
                        "actual_drop_cu": None,
                        "active_seconds": pre_gap if is_busy else 0.0,
                        "idle_seconds": 0.0 if is_busy else pre_gap,
                        "last_state": "active" if is_busy else "idle",
                        "had_concurrent_siblings": has_concurrent,
                        "source": source,
                        "start_precision": precision,
                    }
                    active[ep] = rec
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

                # Back-anchor start timestamp to exact Jupyter boot time if discovered late
                eff_rate_now = rate if rate > 0 else float(rec.get("rate_hourly") or 0.0)
                if self._maybe_anchor_jupyter_start(
                    rec,
                    a.get("jupyter_started"),
                    now=now,
                    eff_rate=eff_rate_now,
                    is_busy=is_busy,
                ):
                    changed = True

                # Merge live specs & load peaks (GPU model, VRAM, util, temp, RAM, region/zone)
                if _merge_specs_into_record(rec, a.get("specs")):
                    changed = True

            if newly_closed:
                self._append_archive_lines_locked(newly_closed)
            if changed:
                try:
                    self._save(data)
                except OSError as exc:
                    logger.debug("Failed saving cu_ledger.json: %s", exc)

    def _match_pending_web_tab(
        self, scope: str, hw: str, now: float
    ) -> Optional[dict[str, Any]]:
        norm_hw = str(hw or "").strip().upper()
        for tab in self._web_tabs.values():
            if tab.get("matched_endpoint"):
                continue
            t_conn = float(tab.get("connected_ts") or 0.0)
            if now - t_conn > 300.0:
                continue
            t_scope = normalize_account_id(tab.get("account_id"))
            if scope and t_scope and t_scope != scope:
                continue
            t_hw = str(tab.get("hardware") or "").strip().upper()
            if t_hw and not _web_hw_matches(t_hw, norm_hw):
                continue
            return tab
        return None

    def handle_web_usage_event(
        self,
        payload: dict[str, Any],
        *,
        account_id: str = "",
        rate_lookup_fn: Optional[Any] = None,
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        """Process passive Colab Web connect/hardware_update/disconnect/tab_closed events from Chrome extension.

        Captures exact web start/end timestamps, upgrades generic GPU/TPU hardware labels once
        resolved in Colab UI, and synthesizes an archived usage record for ephemeral short sessions
        (<45s) on explicit runtime disconnect.
        """
        now = now_ts if now_ts is not None else time.time()
        ev = str(payload.get("event") or "").strip().lower()
        tab_key = str(payload.get("tab_id") or payload.get("tab_url") or "default").strip()[:120]
        raw_hw = str(payload.get("hardware") or "").strip().upper()
        if not raw_hw:
            raw_hw = "CPU" if payload.get("is_cpu") else "GPU"
        title = _clean_str(payload.get("title") or payload.get("notebook_title"), 80) or ""
        scope = normalize_account_id(account_id or str(payload.get("account_id") or ""))
        ev_ts = _safe_float(payload.get("ts"))
        if ev_ts is not None and ev_ts > 1e12:
            ev_ts = ev_ts / 1000.0
        ts = ev_ts if (ev_ts is not None and abs(now - ev_ts) < 600.0) else now

        with self._lock:
            # Prune stale tab entries older than 12h
            for k in list(self._web_tabs.keys()):
                if now - float(self._web_tabs[k].get("connected_ts") or now) > 12 * 3600:
                    self._web_tabs.pop(k, None)

            if ev == "connected":
                self._web_tabs[tab_key] = {
                    "tab_key": tab_key,
                    "connected_ts": ts,
                    "hardware": raw_hw,
                    "account_id": scope,
                    "title": title,
                    "tab_url": str(payload.get("tab_url") or "")[:240],
                    "matched_endpoint": None,
                }
                return {"ok": True, "event": "connected", "trigger_sync": True, "recorded_ephemeral": False}

            if ev == "hardware_update":
                tracked = self._web_tabs.get(tab_key)
                if tracked is None:
                    p_conn = _safe_float(payload.get("connected_ts"))
                    c_ts = (p_conn / 1000.0 if p_conn > 1e12 else p_conn) if p_conn is not None else ts
                    tracked = {
                        "tab_key": tab_key,
                        "connected_ts": c_ts,
                        "hardware": raw_hw,
                        "account_id": scope,
                        "title": title,
                        "tab_url": str(payload.get("tab_url") or "")[:240],
                        "matched_endpoint": None,
                    }
                    self._web_tabs[tab_key] = tracked
                else:
                    if raw_hw and (raw_hw not in ("GPU", "TPU") or not tracked.get("hardware")):
                        tracked["hardware"] = raw_hw
                    if title:
                        tracked["title"] = title
                    if scope and not tracked.get("account_id"):
                        tracked["account_id"] = scope

                eff_hw = str(tracked.get("hardware") or raw_hw).strip().upper()
                new_rate = 0.0
                if callable(rate_lookup_fn) and eff_hw not in ("", "GPU", "TPU"):
                    try:
                        r_val = rate_lookup_fn(eff_hw)
                        if isinstance(r_val, (int, float)) and float(r_val) > 0:
                            new_rate = float(r_val)
                    except Exception:
                        pass

                matched_ep = str(tracked.get("matched_endpoint") or "")
                updated_active = False
                if eff_hw not in ("", "GPU", "TPU"):
                    with file_lock(self._lock_path()):
                        data = self._load()
                        active: dict[str, dict[str, Any]] = data["active"]
                        target_rec = active.get(matched_ep) if matched_ep else None
                        if target_rec is None:
                            for ep_cand, rec_cand in active.items():
                                rec_scope = normalize_account_id(rec_cand.get("account_id"))
                                if scope and rec_scope and rec_scope != scope:
                                    continue
                                if rec_cand.get("start_precision") == "exact_web" and str(rec_cand.get("hardware") or "").upper() in ("GPU", "TPU"):
                                    if _web_hw_matches(str(rec_cand.get("hardware") or ""), eff_hw):
                                        target_rec = rec_cand
                                        tracked["matched_endpoint"] = ep_cand
                                        break
                        if target_rec is not None:
                            prev_rate = float(target_rec.get("rate_hourly") or 0.0)
                            target_rec["hardware"] = eff_hw
                            if new_rate > 0:
                                if prev_rate <= 0.0 and float(target_rec.get("estimated_cu") or 0.0) <= 0.0:
                                    elapsed_zero = max(
                                        0.0,
                                        float(target_rec.get("last_ts") or now)
                                        - float(target_rec.get("started_ts") or now),
                                    )
                                    if elapsed_zero > 0:
                                        target_rec["estimated_cu"] = (elapsed_zero / 3600.0) * new_rate
                                target_rec["rate_hourly"] = new_rate
                            updated_active = True
                            try:
                                self._save(data)
                            except OSError:
                                pass

                return {
                    "ok": True,
                    "event": "hardware_update",
                    "hardware": eff_hw,
                    "rate_hourly": new_rate,
                    "updated_active": updated_active,
                    "trigger_sync": not bool(tracked.get("matched_endpoint")),
                    "recorded_ephemeral": False,
                }

            if ev == "tab_closed":
                reason = str(payload.get("reason") or "").strip().lower()
                if reason == "pagehide_reload" or "reload" in reason:
                    # Page reload does not terminate the Colab VM; keep tracking intact
                    return {
                        "ok": True,
                        "event": "tab_closed",
                        "reason": reason,
                        "trigger_sync": False,
                        "recorded_ephemeral": False,
                    }
                # Closing a browser tab does NOT guarantee the Colab VM stopped;
                # drop tab tracking and trigger a real API sync instead of synthesizing a fake disconnect.
                self._web_tabs.pop(tab_key, None)
                return {
                    "ok": True,
                    "event": "tab_closed",
                    "reason": reason or "tab_removed",
                    "trigger_sync": True,
                    "recorded_ephemeral": False,
                }

            if ev == "disconnected":
                tracked = self._web_tabs.pop(tab_key, None)
                conn_ts = float((tracked or {}).get("connected_ts") or 0.0)
                if conn_ts <= 0.0:
                    p_conn = _safe_float(payload.get("connected_ts"))
                    if p_conn is not None:
                        conn_ts = p_conn / 1000.0 if p_conn > 1e12 else p_conn
                tracked_hw = str((tracked or {}).get("hardware") or "").strip().upper()
                if raw_hw and raw_hw not in ("GPU", "TPU"):
                    hw = raw_hw
                elif tracked_hw and tracked_hw not in ("GPU", "TPU"):
                    hw = tracked_hw
                else:
                    hw = tracked_hw or raw_hw or "CPU"
                sess_title = title or str((tracked or {}).get("title") or "")
                matched_ep = str((tracked or {}).get("matched_endpoint") or "")

                # If an active API-tracked runtime matches, mark pending_web_disconnect so next fast sync labels it accurately
                with file_lock(self._lock_path()):
                    data = self._load()
                    self._ensure_archive_migrated_locked(data)
                    active: dict[str, dict[str, Any]] = data["active"]
                    if matched_ep and matched_ep in active:
                        active[matched_ep]["pending_web_disconnect"] = True
                        try:
                            self._save(data)
                        except OSError:
                            pass
                        return {"ok": True, "event": ev, "trigger_sync": True, "recorded_ephemeral": False}

                    # Match active runtimes in this scope using strict GPU/TPU/CPU rules;
                    # prefer external/web sessions over ColabHub-managed VMs unless exact hardware match.
                    hw_matches: list[tuple[str, dict[str, Any]]] = []
                    for ep, rec in active.items():
                        rec_scope = normalize_account_id(rec.get("account_id"))
                        if scope and rec_scope and rec_scope != scope:
                            continue
                        rec_hw = str(rec.get("hardware") or "").strip().upper()
                        if _web_hw_matches(hw, rec_hw):
                            hw_matches.append((ep, rec))

                    chosen_match: Optional[tuple[str, dict[str, Any]]] = None
                    external_matches = [
                        item for item in hw_matches if item[1].get("start_precision") != "exact_colabhub"
                    ]
                    if external_matches:
                        exact_ext = [
                            item
                            for item in external_matches
                            if hw not in ("GPU", "TPU")
                            and str(item[1].get("hardware") or "").strip().upper() == hw
                        ]
                        chosen_match = exact_ext[0] if exact_ext else external_matches[0]
                    elif hw not in ("GPU", "TPU"):
                        exact_ch = [
                            item
                            for item in hw_matches
                            if str(item[1].get("hardware") or "").strip().upper() == hw
                        ]
                        if exact_ch:
                            chosen_match = exact_ch[0]

                    if chosen_match is not None:
                        chosen_match[1]["pending_web_disconnect"] = True
                        try:
                            self._save(data)
                        except OSError:
                            pass
                        return {"ok": True, "event": ev, "trigger_sync": True, "recorded_ephemeral": False}

                    # Also avoid duplicating if a recent closed session already overlaps [conn_ts-15s, ts+15s]
                    if conn_ts > 0.0:
                        for s in (data.get("sessions") or [])[:10]:
                            if not isinstance(s, dict):
                                continue
                            s_end = _safe_float(s.get("ended_ts")) or 0.0
                            s_hw = str(s.get("hardware") or "").strip().upper()
                            if (
                                abs(s_end - ts) <= 20.0
                                and (not scope or normalize_account_id(s.get("account_id")) == scope)
                                and _web_hw_matches(hw, s_hw)
                            ):
                                return {"ok": True, "event": ev, "trigger_sync": False, "recorded_ephemeral": False}

                        dur_sec = max(1, int(round(max(0.0, ts - conn_ts))))
                        if dur_sec >= 2:
                            rate_hr = 0.0
                            if callable(rate_lookup_fn):
                                try:
                                    r_val = rate_lookup_fn(hw)
                                    if isinstance(r_val, (int, float)) and float(r_val) > 0:
                                        rate_hr = float(r_val)
                                except Exception:
                                    pass
                            est_cu = round((dur_sec / 3600.0) * rate_hr, 3)
                            ep_synth = f"web-{hw.lower()}-{int(conn_ts)}"
                            closed = {
                                "endpoint": ep_synth,
                                "session": sess_title or f"Colab Web ({hw})",
                                "account_id": scope,
                                "hardware": hw,
                                "shape": "Standard",
                                "started_at": _iso_from_ts(conn_ts),
                                "ended_at": _iso_from_ts(ts),
                                "ended_ts": ts,
                                "day": _local_day_key(ts),
                                "duration_seconds": dur_sec,
                                "active_seconds": 0,
                                "idle_seconds": dur_sec,
                                "rate_hourly": rate_hr,
                                "estimated_cu": est_cu,
                                "actual_drop_cu": None,
                                "spent_cu": est_cu,
                                "active_cu": 0.0,
                                "idle_cu": est_cu,
                                "stop_reason": "web_disconnect",
                                "source": "web_browser",
                                "start_precision": "exact_web",
                                "gpu_name": None,
                                "gpu_vram_total_gb": None,
                                "ram_total_gb": None,
                                "disk_total_gb": None,
                                "region": None,
                                "zone": None,
                                "location_label": None,
                                "peak_vram_used_gb": None,
                                "peak_gpu_util_pct": None,
                                "avg_gpu_util_pct": None,
                                "peak_gpu_temp_c": None,
                                "peak_ram_used_gb": None,
                                "telemetry_samples": 0,
                            }
                            closed["session_id"] = _make_session_id(closed)
                            data["sessions"].insert(0, closed)
                            self._append_archive_lines_locked([closed])
                            try:
                                self._save(data)
                            except OSError:
                                pass
                            return {
                                "ok": True,
                                "event": ev,
                                "trigger_sync": False,
                                "recorded_ephemeral": True,
                                "session": closed,
                            }
                return {"ok": True, "event": ev, "trigger_sync": True, "recorded_ephemeral": False}

        return {"ok": False, "error": f"Unknown usage event: {ev}"}

    def close_runtime(
        self,
        endpoint_or_name: str,
        *,
        account_id: str = "",
        stop_reason: str = "manual",
        balance_val: Optional[float] = None,
        now_ts: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        """Explicitly finalize an active runtime entry with a known stop reason and archive it permanently."""
        now = now_ts if now_ts is not None else time.time()
        target = (endpoint_or_name or "").strip()
        if not target:
            return None
        scope = normalize_account_id(account_id)

        with self._lock, file_lock(self._lock_path()):
            data = self._load()
            self._ensure_archive_migrated_locked(data)
            active: dict[str, dict[str, Any]] = data["active"]
            match_ep = None
            if target in active:
                rec_scope = normalize_account_id(active[target].get("account_id"))
                if not scope or not rec_scope or rec_scope == scope:
                    match_ep = target
            if match_ep is None:
                for ep, rec in active.items():
                    if rec.get("session") == target:
                        rec_scope = normalize_account_id(rec.get("account_id"))
                        if scope and rec_scope and rec_scope != scope:
                            continue
                        match_ep = ep
                        break
            if not match_ep:
                return None

            rec = active.pop(match_ep)
            rec_scope = normalize_account_id(rec.get("account_id"))
            same_scope_left = sum(
                1 for r in active.values() if normalize_account_id(r.get("account_id")) == rec_scope
            )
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
            self._append_archive_lines_locked([closed])
            try:
                self._save(data)
            except OSError as exc:
                logger.debug("Failed saving closed ledger entry: %s", exc)
            return closed

    def _build_live_entries(
        self, active_raw: dict[str, dict[str, Any]], *, scope: str, now: float
    ) -> list[dict[str, Any]]:
        live_entries: list[dict[str, Any]] = []
        same_scope_count: dict[str, int] = {}
        for _ep, rec in active_raw.items():
            r_scope = normalize_account_id(rec.get("account_id"))
            same_scope_count[r_scope] = same_scope_count.get(r_scope, 0) + 1
        for _ep, rec in active_raw.items():
            r_scope = normalize_account_id(rec.get("account_id"))
            if scope and r_scope not in ("", scope):
                continue
            rec_copy = dict(rec)
            dt = min(MAX_HEARTBEAT_GAP_SEC, max(0.0, now - float(rec_copy.get("last_ts") or now)))
            if dt > 0:
                eff_rate = float(rec_copy.get("rate_hourly") or 0.0)
                rec_copy["estimated_cu"] = float(rec_copy.get("estimated_cu") or 0.0) + (dt / 3600.0) * eff_rate
                if rec_copy.get("last_state") == "active":
                    rec_copy["active_seconds"] = float(rec_copy.get("active_seconds") or 0.0) + dt
                else:
                    rec_copy["idle_seconds"] = float(rec_copy.get("idle_seconds") or 0.0) + dt
            live_entries.append(
                self._finalize_record(
                    rec_copy,
                    now=now,
                    stop_reason="running",
                    balance_val=None,
                    is_single_runtime=(same_scope_count.get(r_scope, 0) == 1),
                )
            )
        return live_entries

    def get_summary(
        self,
        *,
        days: int = 14,
        account_id: str = "",
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        """Compute today/7d/30d totals, active vs idle split, daily trend points, and account-scoped archive stats."""
        now = now_ts if now_ts is not None else time.time()
        trend_days = max(7, min(30, int(days or 14)))
        scope = normalize_account_id(account_id)

        with self._lock, file_lock(self._lock_path()):
            data = self._load()
            idx = self._read_index()
            needs_rebuild = self._is_index_missing_or_corrupt()
            if (not idx.get("migrated_from_ledger") and (data.get("sessions") or [])) or needs_rebuild:
                self._ensure_archive_migrated_locked(data)
                idx = self._read_index()
            active_raw = dict(data["active"])
            closed_raw = list(data["sessions"])
            # When hot cache hits 500 cap (or archive has more entries), scan full archive so 30d totals never truncate
            use_full_archive = (
                len(closed_raw) >= MAX_HOT_LEDGER_SESSIONS
                or int(idx.get("total_archived") or 0) > len(closed_raw)
            )
            if use_full_archive:
                full_archived = self._read_all_archived_sessions()
                if full_archived:
                    closed_raw = full_archived

        today_dt = datetime.fromtimestamp(now)
        today_str = today_dt.strftime("%Y-%m-%d")
        cutoff_7d = (today_dt - timedelta(days=6)).strftime("%Y-%m-%d")
        cutoff_30d = (today_dt - timedelta(days=29)).strftime("%Y-%m-%d")

        live_entries = self._build_live_entries(active_raw, scope=scope, now=now)
        closed_filtered = [
            s
            for s in closed_raw
            if isinstance(s, dict)
            and (not scope or normalize_account_id(s.get("account_id")) in ("", scope))
        ]
        all_entries = [*live_entries, *closed_filtered]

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
            day = _entry_local_day(entry)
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
        by_account_idx = idx.get("by_account") if isinstance(idx.get("by_account"), dict) else {}
        if scope:
            acct_entry = by_account_idx.get(scope) if isinstance(by_account_idx.get(scope), dict) else {}
            arch_total = max(
                int(acct_entry.get("total") or 0),
                sum(1 for s in closed_filtered if normalize_account_id(s.get("account_id")) == scope),
            )
            arch_by_hw = dict(acct_entry.get("by_hardware") or {})
        else:
            arch_total = max(int(idx.get("total_archived") or 0), len(closed_raw))
            arch_by_hw = dict(idx.get("by_hardware") or {})

        return {
            "today_cu": round(today_cu, 2),
            "days_7_cu": round(week_cu, 2),
            "days_30_cu": round(month_cu, 2),
            "active_30_cu": round(month_active_cu, 2),
            "idle_30_cu": round(month_idle_cu, 2),
            "idle_pct": idle_pct,
            "total_sessions": len(closed_filtered),
            "active_sessions": len(live_entries),
            "archive_total": arch_total + len(live_entries),
            "archive_by_hardware": arch_by_hw,
            "archive_file_path": str(self._archive_path()),
            "daily_trend": [day_buckets[d] for d in ordered_days],
            "recent_sessions": all_entries[:20],
        }

    @staticmethod
    def _filter_history_rows(
        all_rows: list[dict[str, Any]],
        *,
        hardware: str = "",
        account: str = "",
        stop_reason: str = "",
        date_from: str = "",
        date_to: str = "",
        search: str = "",
    ) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, int], set[str], dict[str, int]]:
        hw_filter = (hardware or "").strip().upper()
        acct_filter = normalize_account_id(account)
        reason_filter = (stop_reason or "").strip().lower()
        df = (date_from or "").strip()[:10]
        dt_to = (date_to or "").strip()[:10]
        q = (search or "").strip().lower()

        by_hw_all: dict[str, int] = {}
        accounts_all: set[str] = set()
        stop_reasons_all: dict[str, int] = {}

        for row in all_rows:
            rhw = str(row.get("hardware") or "CPU").strip().upper() or "CPU"
            by_hw_all[rhw] = by_hw_all.get(rhw, 0) + 1
            raid = normalize_account_id(row.get("account_id"))
            if raid:
                accounts_all.add(raid)
            rr = str(row.get("stop_reason") or "unknown").strip().lower()
            stop_reasons_all[rr] = stop_reasons_all.get(rr, 0) + 1

        matched: list[dict[str, Any]] = []
        tot_dur = 0
        tot_act_sec = 0
        tot_idl_sec = 0
        tot_spent = 0.0
        tot_act_cu = 0.0
        tot_idl_cu = 0.0

        for row in all_rows:
            rhw = str(row.get("hardware") or "CPU").strip().upper() or "CPU"
            if hw_filter and rhw != hw_filter:
                continue
            raid = normalize_account_id(row.get("account_id"))
            if acct_filter and raid != acct_filter:
                continue
            rr = str(row.get("stop_reason") or "").strip().lower()
            if reason_filter and rr != reason_filter:
                continue
            rday = _entry_local_day(row)[:10]
            if df and rday and rday < df:
                continue
            if dt_to and rday and rday > dt_to:
                continue
            if q:
                hay = " ".join(
                    str(row.get(k) or "")
                    for k in (
                        "session",
                        "endpoint",
                        "hardware",
                        "shape",
                        "gpu_name",
                        "region",
                        "zone",
                        "location_label",
                        "account_id",
                        "stop_reason",
                        "source",
                    )
                ).lower()
                if q not in hay:
                    continue
            matched.append(row)
            tot_dur += int(row.get("duration_seconds") or 0)
            tot_act_sec += int(row.get("active_seconds") or 0)
            tot_idl_sec += int(row.get("idle_seconds") or 0)
            tot_spent += float(row.get("spent_cu") or 0.0)
            tot_act_cu += float(row.get("active_cu") or 0.0)
            tot_idl_cu += float(row.get("idle_cu") or 0.0)

        totals = {
            "sessions": len(matched),
            "duration_seconds": tot_dur,
            "active_seconds": tot_act_sec,
            "idle_seconds": tot_idl_sec,
            "spent_cu": round(tot_spent, 3),
            "active_cu": round(tot_act_cu, 3),
            "idle_cu": round(tot_idl_cu, 3),
        }
        return matched, totals, by_hw_all, accounts_all, stop_reasons_all

    def query_history(
        self,
        *,
        hardware: str = "",
        account: str = "",
        stop_reason: str = "",
        date_from: str = "",
        date_to: str = "",
        search: str = "",
        limit: int = 50,
        offset: int = 0,
        include_active: bool = True,
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        """Query the unlimited machine usage archive with filters, totals, and pagination."""
        now = now_ts if now_ts is not None else time.time()
        lim = max(1, min(1000, int(limit or 50)))
        off = max(0, int(offset or 0))

        with self._lock, file_lock(self._lock_path()):
            data = self._load()
            self._ensure_archive_migrated_locked(data)
            active_raw = dict(data["active"])
            archived = self._read_all_archived_sessions()

        live_entries = self._build_live_entries(active_raw, scope="", now=now) if include_active else []
        all_rows = [*live_entries, *archived]

        matched, totals, by_hw_all, accounts_all, stop_reasons_all = self._filter_history_rows(
            all_rows,
            hardware=hardware,
            account=account,
            stop_reason=stop_reason,
            date_from=date_from,
            date_to=date_to,
            search=search,
        )

        page = matched[off : off + lim]
        has_more = (off + len(page)) < len(matched)

        # Sort hardware facets nicely (known chips first, then any extra)
        ordered_hw: dict[str, int] = {}
        for chip in KNOWN_HARDWARE_ORDER:
            if chip in by_hw_all:
                ordered_hw[chip] = by_hw_all[chip]
        for chip, cnt in sorted(by_hw_all.items()):
            if chip not in ordered_hw:
                ordered_hw[chip] = cnt

        return {
            "ok": True,
            "total_archived": len(all_rows),
            "total_matched": len(matched),
            "has_more": has_more,
            "next_offset": off + len(page),
            "limit": lim,
            "offset": off,
            "entries": page,
            "by_hardware": ordered_hw,
            "accounts": sorted(accounts_all),
            "stop_reasons": stop_reasons_all,
            "file_path": str(self._archive_path()),
            "totals": totals,
        }

    def export_history(
        self,
        *,
        fmt: str = "csv",
        hardware: str = "",
        account: str = "",
        stop_reason: str = "",
        date_from: str = "",
        date_to: str = "",
        search: str = "",
        include_active: bool = True,
    ) -> dict[str, Any]:
        """Export filtered unlimited machine usage history as UTF-8-BOM CSV or JSON in a single locked pass."""
        clean_fmt = (fmt or "csv").strip().lower()
        if clean_fmt not in ("csv", "json"):
            raise ValueError(f"不支持的导出格式：{fmt}（仅支持 csv 或 json）")

        now = time.time()
        with self._lock, file_lock(self._lock_path()):
            data = self._load()
            self._ensure_archive_migrated_locked(data)
            active_raw = dict(data["active"])
            archived = self._read_all_archived_sessions()

        live_entries = self._build_live_entries(active_raw, scope="", now=now) if include_active else []
        all_rows = [*live_entries, *archived]
        rows, totals, _by_hw, _accts, _reasons = self._filter_history_rows(
            all_rows,
            hardware=hardware,
            account=account,
            stop_reason=stop_reason,
            date_from=date_from,
            date_to=date_to,
            search=search,
        )

        ts_tag = datetime.now().strftime("%Y%m%d-%H%M%S")
        hw_clean = re.sub(r"[^A-Z0-9_-]+", "", (hardware or "").strip().upper())[:24]
        hw_tag = f"-{hw_clean}" if hw_clean else ""
        exports_dir = self._exports_dir()
        out_path = exports_dir / f"colabhub-usage{hw_tag}-{ts_tag}.{clean_fmt}"
        if out_path.resolve().parent != exports_dir.resolve():
            raise ValueError("非法的导出目标路径")

        if clean_fmt == "json":
            payload = {
                "exported_at": datetime.now(timezone.utc).isoformat(),
                "count": len(rows),
                "filters": {
                    "hardware": hardware or None,
                    "account": account or None,
                    "stop_reason": stop_reason or None,
                    "date_from": date_from or None,
                    "date_to": date_to or None,
                    "search": search or None,
                },
                "totals": totals,
                "sessions": rows,
            }
            atomic_write_json(out_path, payload)
        else:
            tmp_path = out_path.parent / f".{out_path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
            try:
                with tmp_path.open("w", encoding="utf-8-sig", newline="") as fh:
                    writer = csv.DictWriter(fh, fieldnames=list(EXPORT_CSV_COLUMNS), extrasaction="ignore")
                    writer.writeheader()
                    for row in rows:
                        writer.writerow(
                            {k: _sanitize_csv_cell(row.get(k)) for k in EXPORT_CSV_COLUMNS}
                        )
                os.replace(tmp_path, out_path)
            except Exception:
                try:
                    if tmp_path.exists():
                        tmp_path.unlink()
                except OSError:
                    pass
                raise
            try:
                os.chmod(out_path, 0o600)
            except OSError:
                pass

        return {
            "ok": True,
            "format": clean_fmt,
            "path": str(out_path),
            "count": len(rows),
            "size_bytes": out_path.stat().st_size if out_path.is_file() else 0,
            "totals": totals,
        }
