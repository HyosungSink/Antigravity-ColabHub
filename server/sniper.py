"""Advanced 15-300s background GPU/TPU/CPU auto-queue sniper (P0-3).

Upgraded capabilities:
- Min VRAM Guard (`min_vram_gb`): probes real `nvidia-smi` VRAM after allocation and
  auto-releases downgraded GPUs (e.g. rejects 40GB A100 when `min_vram_gb=80`) to retry.
- Multi-Hardware Priority Fallback Queue (`fallback_accelerators`): e.g. `H100 -> A100 -> L4`
  tried in strict priority order on each round.
- Multi-Account Rotation (`accounts="all"` or comma-separated list): scans across
  connected Keychain accounts and stops immediately once any account wins a valid GPU.
- Anti-Duplicate Allocation Guard: snapshots `list_assignments` before every create call
  and reconciles after uncertain timeout/connection errors so a slow allocation never
  causes a duplicate paid GPU.
- Scheduled Start (`start_at` in `HH:MM` or ISO 8601) & Post-Acquire Init Script (`init_script`).
- Automatic HTTP 429 / Retry-After exponential backoff capped at 300s + native macOS alerts.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from colab_cli.client import shape_display_label

from auth_adapter import (
    create_colab_client,
    list_assignments_with_retry,
    load_credentials_for_account,
)
from engine_utils import (
    HIGH_MEM_SUPPORTED_ACCELERATORS,
    build_colab_web_url,
    hardware_label,
    resolve_hardware,
)
from keepalive import append_hub_log
from settings import (
    MAX_SNIPER_INTERVAL_SEC,
    MIN_SNIPER_INTERVAL_SEC,
    atomic_write_json,
    collect_preferences,
    get_active_account_id,
    get_data_dir,
    list_registered_accounts,
    load_settings,
    resolve_account_id,
    update_settings,
)
from sniper_heatmap import (
    COLD_STREAK_THRESHOLD,
    get_heatmap_summary,
    record_sniper_outcome,
    should_probe_target_in_round,
)

logger = logging.getLogger("colabhub.sniper")

MAX_SNIPER_LOGS = 60
MAX_SNIPER_RESUME_AGE_SEC = 12 * 3600  # Auto-resume active queues across reloads/restarts within 12h


def _sniper_state_path() -> Path:
    return get_data_dir() / "sniper_state.json"


def _iter_exception_chain(exc: Optional[BaseException]) -> list[BaseException]:
    """Traverse exc, __cause__, and __context__ without cycles."""
    chain: list[BaseException] = []
    seen: set[int] = set()
    queue: list[Optional[BaseException]] = [exc]
    while queue:
        cur = queue.pop(0)
        if cur is None or id(cur) in seen:
            continue
        seen.add(id(cur))
        chain.append(cur)
        if cur.__cause__ is not None:
            queue.append(cur.__cause__)
        if cur.__context__ is not None:
            queue.append(cur.__context__)
    return chain


def _is_public_api_stockout(exc: BaseException) -> bool:
    """Return True if any exception in the chain represents a Public API gRPC code 8 (RESOURCE_EXHAUSTED) stock-out."""
    for cur in _iter_exception_chain(exc):
        resp = getattr(cur, "response", None)
        if resp is not None:
            hdrs = getattr(resp, "headers", None) or {}
            for hk, hv in hdrs.items():
                if str(hk).lower() == "x-colabhub-grpc-code" and str(hv).strip() == "8":
                    return True
            reason = str(getattr(resp, "reason", "") or "").upper()
            if "RESOURCE_EXHAUSTED" in reason:
                return True
        body = str(getattr(cur, "response_body", "") or "")
        if body:
            if "RESOURCE_EXHAUSTED" in body.upper():
                return True
            if re.search(r'"code"\s*:\s*8\b', body) and ('"error"' in body or '"done"' in body):
                return True
        msg = str(cur or "").upper()
        if "RESOURCE_EXHAUSTED" in msg or "X-COLABHUB-GRPC-CODE: 8" in msg:
            return True
    return False


def _extract_retry_after_seconds(exc: Exception) -> Optional[int]:
    chain = _iter_exception_chain(exc)
    for cur in chain:
        resp = getattr(cur, "response", None)
        if resp is not None:
            hdrs = getattr(resp, "headers", None) or {}
            for hk, hv in hdrs.items():
                if str(hk).lower() == "retry-after":
                    val = str(hv).strip()
                    if val.isdigit():
                        return int(val)
    for cur in chain:
        msg = str(cur or "")
        m = re.search(r"retry[- ]after[:=\s]+(\d+)", msg, flags=re.I)
        if m:
            return int(m.group(1))
    return None


def _is_rate_limit_error(exc: Exception) -> bool:
    # Public API gRPC code 8 (RESOURCE_EXHAUSTED) indicates per-hardware stock-out, not an account-wide HTTP 429 ban.
    if _is_public_api_stockout(exc):
        return False
    for cur in _iter_exception_chain(exc):
        resp = getattr(cur, "response", None)
        if resp is not None and getattr(resp, "status_code", None) == 429:
            return True
        msg = str(cur or "").lower()
        if "429" in msg or "rate limit" in msg or "too many requests" in msg:
            return True
    return False


def _format_sniper_attempt_error(exc: Exception, hw_name: str) -> str:
    """Turn raw HTTP/gRPC exceptions into concise, readable Chinese sniper logs."""
    msg = str(exc or "").strip()
    low = msg.lower()
    if _is_public_api_stockout(exc) or any(
        k in low for k in ("resource_exhausted", "no backend", "currently unavailable", "capacity")
    ):
        return f"当前暂无 {hw_name} 库存（RESOURCE_EXHAUSTED）"
    if _is_rate_limit_error(exc):
        ra = _extract_retry_after_seconds(exc)
        return f"触发 Google 速率限制 HTTP 429{f'（建议冷却 {ra}s）' if ra else ''}"
    if "412" in low or "too many" in low or "上限" in msg or getattr(exc, "grpc_code", None) == 9:
        return "账号已达同时运行实例数量上限"
    if "/tun/m/assign" in low and any(k in low for k in ("503", "502", "504", "timed out", "timeout")):
        return "旧通道 /tun/m/assign 超时 503（建议初始化 Public API v1beta 或切「网页抢卡」）"
    if "timed out" in low or "timeout" in low:
        return "请求超时（已自动检查防重复开卡）"
    return msg[:140] or "未获得分配"


def _is_uncertain_network_error(exc: Exception) -> bool:
    """Return True if the error might have occurred AFTER Google created the runtime."""
    if _is_rate_limit_error(exc) or _is_public_api_stockout(exc):
        return False
    chain = _iter_exception_chain(exc)
    for cur in chain:
        resp = getattr(cur, "response", None)
        status = getattr(resp, "status_code", None) if resp is not None else None
        if isinstance(status, int) and 400 <= status < 500:
            return False
        msg = str(cur or "").lower()
        if any(
            k in msg
            for k in (
                "capacity",
                "quota",
                "unavailable",
                "ineligible",
                "too many assignments",
                "resource_exhausted",
            )
        ):
            return False
    for cur in chain:
        if isinstance(cur, (TimeoutError, ConnectionError, OSError)):
            return True
        msg = str(cur or "").lower()
        if any(
            k in msg
            for k in (
                "timeout",
                "timed out",
                "connection",
                "eof",
                "reset",
                "broken pipe",
                "ssl",
                "proxy",
                "502",
                "503",
                "504",
            )
        ):
            return True
    return False


def compute_backoff_seconds(
    base_interval: int,
    consecutive_429: int,
    retry_after: Optional[int] = None,
) -> int:
    """Compute next wait interval honoring Retry-After and exponential backoff capped at 300s."""
    base = max(MIN_SNIPER_INTERVAL_SEC, min(MAX_SNIPER_INTERVAL_SEC, int(base_interval)))
    if consecutive_429 <= 0 and not retry_after:
        return base
    exp_wait = base * (2 ** min(max(1, consecutive_429), 4))
    chosen = max(base, exp_wait, int(retry_after or 0))
    return min(MAX_SNIPER_INTERVAL_SEC, chosen)


def parse_target_chain(
    primary_accelerator: str,
    *,
    high_mem: bool = False,
    fallback_accelerators: Any = "",
) -> list[dict[str, Any]]:
    """Build ordered, deduplicated hardware target queue (supports `H100,A100:highmem,L4`)."""
    raw_items: list[str] = [str(primary_accelerator or "L4").strip()]
    if isinstance(fallback_accelerators, str) and fallback_accelerators.strip():
        raw_items.extend(re.split(r"[,;>\s]+", fallback_accelerators.strip()))
    elif isinstance(fallback_accelerators, (list, tuple)):
        raw_items.extend(str(x).strip() for x in fallback_accelerators if str(x).strip())

    targets: list[dict[str, Any]] = []
    seen: set[tuple[str, bool]] = set()
    for idx, token in enumerate(raw_items):
        cleaned = token.strip()
        if not cleaned:
            continue
        item_hm = high_mem
        hw_part = cleaned
        if ":" in cleaned:
            hw_part, mod = cleaned.split(":", 1)
            mod_l = mod.strip().lower()
            if mod_l in ("highmem", "hm", "high-ram", "high_mem"):
                item_hm = True
            elif mod_l in ("std", "standard"):
                item_hm = False
        variant, accel, _shape = resolve_hardware(hw_part, high_mem=item_hm)
        hw_name = hardware_label(accel.value)
        eff_hm = bool(item_hm) and accel in HIGH_MEM_SUPPORTED_ACCELERATORS
        key = (hw_name, eff_hm)
        if key in seen:
            continue
        seen.add(key)
        targets.append(
            {
                "priority": len(targets) + 1,
                "accelerator": hw_name,
                "variant": variant.value,
                "high_mem": eff_hm,
                "shape": "High-RAM" if eff_hm else "Standard",
            }
        )
    if not targets:
        raise ValueError("请指定至少一个有效的目标硬件规格")
    return targets


def parse_scheduled_start(raw: str, *, now: Optional[datetime] = None) -> Optional[datetime]:
    """Parse `start_at` (`HH:MM` local time or ISO 8601 timestamp) into an aware UTC datetime."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    local_now = now or datetime.now().astimezone()
    m_hm = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", cleaned)
    if m_hm:
        hh, mm, ss = int(m_hm.group(1)), int(m_hm.group(2)), int(m_hm.group(3) or 0)
        if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
            raise ValueError(f"无效的预约时间：{raw}")
        cand = local_now.replace(hour=hh, minute=mm, second=ss, microsecond=0)
        if cand <= local_now:
            cand = cand + timedelta(days=1)
        return cand.astimezone(timezone.utc)
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=local_now.tzinfo)
        return dt.astimezone(timezone.utc)
    except ValueError as exc:
        raise ValueError(f"预约时间格式无效（请使用 HH:MM 或 ISO 时间）：{raw}") from exc


def vram_meets_minimum(actual_vram_gb: Optional[float], min_vram_gb: float) -> bool:
    """Return True if actual GPU VRAM meets the requested floor (2 GB tolerance for 80GB=79.x reporting)."""
    if min_vram_gb <= 0:
        return True
    if actual_vram_gb is None:
        return False
    tolerance = 2.0 if min_vram_gb >= 20.0 else 0.5
    return float(actual_vram_gb) >= max(0.0, float(min_vram_gb) - tolerance)


def _send_macos_notification(title: str, body: str) -> None:
    if sys.platform != "darwin":
        return
    try:
        safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
        safe_body = body.replace("\\", "\\\\").replace('"', '\\"')
        proc = subprocess.Popen(
            [
                "osascript",
                "-e",
                f'display notification "{safe_body}" with title "{safe_title}" sound name "Glass"',
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        threading.Thread(target=proc.wait, name="colabhub-notify-reap", daemon=True).start()
    except Exception:
        pass


def _default_list_endpoints(account_id: str) -> Optional[set[str]]:
    """Fetch active cloud endpoint IDs for Anti-Duplicate Allocation Guard."""
    try:
        creds, _err, _ = load_credentials_for_account(account=account_id)
        if creds is None:
            return None
        _sess, client = create_colab_client(creds, account_id=account_id)
        assignments = list_assignments_with_retry(
            client, creds=creds, account_id=account_id, max_retries=1, total_budget=8.0
        )
        return {str(a.endpoint) for a in assignments if getattr(a, "endpoint", None)}
    except Exception as exc:
        logger.debug("Anti-duplicate endpoint snapshot skipped for %s: %s", account_id, exc)
        return None


class SniperQueueManager:
    """Background GPU/TPU/CPU sniper queue synchronized between MCP tools and MCP App UI."""

    def __init__(
        self,
        engine: Any,
        *,
        on_acquired: Optional[Callable[[dict[str, Any]], None]] = None,
        notify_fn: Callable[[str, str], None] = _send_macos_notification,
        list_endpoints_fn: Callable[[str], Optional[set[str]]] = _default_list_endpoints,
        detached_jobs: Any = None,
    ) -> None:
        self._engine = engine
        self._on_acquired = on_acquired
        self._notify_fn = notify_fn
        self._list_endpoints_fn = list_endpoints_fn
        self._detached_jobs = detached_jobs
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._run_id = 0
        self._running = False
        self._account_id = ""
        self._account_label = ""
        self._accounts_pool: list[dict[str, str]] = []
        self._target: Optional[dict[str, Any]] = None
        self._targets_queue: list[dict[str, Any]] = []
        self._min_vram_gb: float = 0.0
        self._vram_rejections: int = 0
        self._anti_dup_recoveries: int = 0
        self._scheduled_start_at: str = ""
        self._init_script: str = ""
        self._card_miss_streak: dict[str, int] = {}
        self._throttled_cards: list[str] = []
        self._ineligible_skipped: list[str] = []
        self._interval = 30
        self._attempts = 0
        self._consecutive_429 = 0
        self._backoff_seconds = 0
        self._next_attempt_at = ""
        self._active_engine = ""
        self._attempt_started_at = ""
        self._attempt_started_mono = 0.0
        self._status_text = "空闲"
        self._last_error = ""
        self._acquired_runtime: Optional[dict[str, Any]] = None
        self._logs: list[dict[str, Any]] = []
        self._start_params: dict[str, Any] = {}

    def _save_state(self) -> None:
        """Atomically persist sniper queue state & recent logs so reloads/restarts never lose active queues."""
        with self._lock:
            payload: dict[str, Any] = {
                "version": 1,
                "running": bool(self._running),
                "updated_at": time.time(),
                "params": dict(self._start_params),
                "scheduled_start_at": self._scheduled_start_at,
                "account_id": self._account_id,
                "account_label": self._account_label,
                "accounts_pool": list(self._accounts_pool),
                "target": dict(self._target) if self._target else None,
                "targets_queue": list(self._targets_queue),
                "min_vram_gb": self._min_vram_gb,
                "vram_rejections": self._vram_rejections,
                "anti_dup_recoveries": self._anti_dup_recoveries,
                "interval": self._interval,
                "attempts": self._attempts,
                "consecutive_429": self._consecutive_429,
                "active_engine": self._active_engine,
                "status_text": self._status_text,
                "last_error": self._last_error,
                "acquired_runtime": dict(self._acquired_runtime) if self._acquired_runtime else None,
                "card_miss_streak": dict(self._card_miss_streak),
                "logs": list(self._logs[:MAX_SNIPER_LOGS]),
            }
        try:
            atomic_write_json(_sniper_state_path(), payload, mode=0o600)
        except Exception as exc:
            logger.debug("Skipping sniper_state.json write: %s", exc)

    def restore_from_disk(self, *, max_age_sec: float = MAX_SNIPER_RESUME_AGE_SEC) -> dict[str, Any]:
        """Restore recent logs/status and auto-resume an active sniper queue after reload/restart."""
        path = _sniper_state_path()
        if not path.is_file():
            return {"restored": False, "resumed": False}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.debug("Ignoring unreadable sniper_state.json: %s", exc)
            return {"restored": False, "resumed": False}
        if not isinstance(raw, dict):
            return {"restored": False, "resumed": False}

        saved_logs = [
            row
            for row in (raw.get("logs") or [])
            if isinstance(row, dict) and isinstance(row.get("message"), str)
        ][:MAX_SNIPER_LOGS]
        was_running = bool(raw.get("running"))
        updated_at = float(raw.get("updated_at") or 0.0)
        age = max(0.0, time.time() - updated_at) if updated_at > 0 else float("inf")

        with self._lock:
            if self._running:
                return {"restored": False, "resumed": False, "reason": "already_running"}
            self._logs = saved_logs
            self._attempts = max(0, int(raw.get("attempts") or 0))
            self._vram_rejections = max(0, int(raw.get("vram_rejections") or 0))
            self._anti_dup_recoveries = max(0, int(raw.get("anti_dup_recoveries") or 0))
            self._consecutive_429 = max(0, int(raw.get("consecutive_429") or 0))
            self._active_engine = str(raw.get("active_engine") or "")
            self._last_error = str(raw.get("last_error") or "")
            self._status_text = str(raw.get("status_text") or "空闲")
            self._acquired_runtime = (
                dict(raw["acquired_runtime"]) if isinstance(raw.get("acquired_runtime"), dict) else None
            )
            self._card_miss_streak = (
                {str(k): int(v) for k, v in raw["card_miss_streak"].items()}
                if isinstance(raw.get("card_miss_streak"), dict)
                else {}
            )
            self._account_id = str(raw.get("account_id") or "")
            self._account_label = str(raw.get("account_label") or "")
            self._target = dict(raw["target"]) if isinstance(raw.get("target"), dict) else None
            self._targets_queue = (
                list(raw["targets_queue"]) if isinstance(raw.get("targets_queue"), list) else []
            )
            self._min_vram_gb = float(raw.get("min_vram_gb") or 0.0)
            self._interval = max(
                MIN_SNIPER_INTERVAL_SEC,
                min(MAX_SNIPER_INTERVAL_SEC, int(raw.get("interval") or 30)),
            )
            self._start_params = dict(raw["params"]) if isinstance(raw.get("params"), dict) else {}

        if not was_running:
            return {"restored": True, "resumed": False, "reason": "idle"}

        if age > float(max_age_sec):
            with self._lock:
                self._running = False
                self._status_text = "上次排队已超时未自动恢复（超过 12 小时，防误扣费）"
            self._push_log(
                "检测到上次抢卡队列距今已超过 12 小时，为防止误扣费已暂停自动恢复；如需继续请重新点击启动",
                "warn",
            )
            self._save_state()
            return {"restored": True, "resumed": False, "reason": "stale"}

        params = dict(raw.get("params") or {})
        accel = str(params.get("accelerator") or (self._target or {}).get("accelerator") or "").strip()
        if not accel:
            with self._lock:
                self._running = False
            self._save_state()
            return {"restored": True, "resumed": False, "reason": "missing_target"}

        try:
            targets = parse_target_chain(
                accel,
                high_mem=bool(params.get("high_mem", False)),
                fallback_accelerators=params.get("fallback_accelerators", ""),
            )
            settings = load_settings()
            acct_pool = self._resolve_accounts_pool(
                settings,
                str(params.get("account") or ""),
                params.get("accounts", ""),
            )
        except Exception as exc:
            with self._lock:
                self._running = False
                self._status_text = f"重启恢复排队失败：{str(exc)[:120]}"
            self._push_log(f"重启恢复排队抢卡失败：{exc}", "warn")
            self._save_state()
            return {"restored": True, "resumed": False, "reason": str(exc)}

        sched_dt: Optional[datetime] = None
        raw_sched = str(raw.get("scheduled_start_at") or "").strip()
        if raw_sched:
            try:
                cand_dt = datetime.fromisoformat(raw_sched.replace("Z", "+00:00"))
                if cand_dt > datetime.now(timezone.utc):
                    sched_dt = cand_dt
            except ValueError:
                sched_dt = None

        clamped_interval = max(
            MIN_SNIPER_INTERVAL_SEC,
            min(MAX_SNIPER_INTERVAL_SEC, int(params.get("interval") or self._interval or 30)),
        )
        vram_floor = round(max(0.0, min(512.0, float(params.get("min_vram_gb") or 0.0))), 1)
        clean_init = str(params.get("init_script") or "").strip()
        session_name = str(params.get("session_name") or "").strip()
        chain_label = " → ".join(t["accelerator"] for t in targets)
        acct_summary = (
            f"全部 {len(acct_pool)} 个账号轮询" if len(acct_pool) > 1 else acct_pool[0]["label"]
        )

        with self._lock:
            self._stop_event.set()
            self._run_id += 1
            my_run_id = self._run_id
            my_stop = threading.Event()
            self._stop_event = my_stop
            self._running = True
            self._account_id = acct_pool[0]["id"]
            self._account_label = acct_summary
            self._accounts_pool = list(acct_pool)
            self._targets_queue = list(targets)
            self._min_vram_gb = vram_floor
            self._scheduled_start_at = sched_dt.isoformat() if sched_dt else ""
            self._init_script = clean_init
            self._target = {
                **targets[0],
                "session_name": session_name,
                "fallback_chain": [t["accelerator"] for t in targets],
                "min_vram_gb": vram_floor,
            }
            self._interval = clamped_interval
            self._backoff_seconds = 0
            self._next_attempt_at = sched_dt.isoformat() if sched_dt else ""
            self._attempt_started_at = ""
            self._attempt_started_mono = 0.0
            prev_attempts = self._attempts
            self._status_text = (
                f"已自动恢复排队申请 {chain_label}（接续第 {prev_attempts + 1} 轮）"
            )

        self._push_log(
            f"插件重载/重启后已自动恢复排队抢卡：目标 {chain_label} · 账号 {acct_summary} · 间隔 {clamped_interval}s（接续第 {prev_attempts + 1} 轮）",
            "info",
        )
        self._save_state()
        threading.Thread(
            target=self._worker,
            args=(
                my_run_id,
                my_stop,
                acct_pool,
                targets,
                clamped_interval,
                session_name,
                vram_floor,
                sched_dt,
                clean_init,
            ),
            name=f"colabhub-sniper-{my_run_id}",
            daemon=True,
        ).start()
        return {"restored": True, "resumed": True, "attempts": prev_attempts}

    def set_detached_jobs(self, detached_jobs: Any) -> None:
        self._detached_jobs = detached_jobs

    def _push_log(self, message: str, level: str = "info") -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        with self._lock:
            self._logs.insert(0, {"time": ts, "level": level, "message": message})
            del self._logs[MAX_SNIPER_LOGS:]
        append_hub_log(level, "sniper", message)

    def _resolve_accounts_pool(
        self, settings: dict[str, Any], account: str, accounts: Any
    ) -> list[dict[str, str]]:
        reg = list_registered_accounts(settings)
        pool: list[dict[str, str]] = []
        seen: set[str] = set()

        def _add_aid(aid: str) -> None:
            if not aid or aid in seen:
                return
            seen.add(aid)
            entry = (settings.get("accounts") or {}).get(aid) or {}
            lbl = str(entry.get("label") or entry.get("email") or aid)
            pool.append({"id": aid, "label": lbl})

        raw_multi = (
            accounts.strip()
            if isinstance(accounts, str)
            else ",".join(str(x).strip() for x in (accounts or []) if str(x).strip())
        )
        if raw_multi.lower() == "all":
            for a in reg:
                _add_aid(a["id"])
        elif raw_multi:
            for tok in re.split(r"[,;\s]+", raw_multi):
                if tok.strip():
                    aid = resolve_account_id(settings, tok.strip(), strict=True)
                    if aid:
                        _add_aid(aid)
        else:
            target_aid = resolve_account_id(settings, account, strict=bool((account or "").strip()))
            if not target_aid:
                target_aid = get_active_account_id(settings)
            if target_aid:
                _add_aid(target_aid)

        if not pool:
            raise ValueError("尚未登录 Google Colab 账号，请先授权后再启动抢卡队列")
        return pool

    def start(
        self,
        *,
        accelerator: str,
        high_mem: bool = False,
        interval: int = 30,
        account: str = "",
        session_name: str = "",
        fallback_accelerators: Any = "",
        min_vram_gb: float = 0.0,
        accounts: Any = "",
        start_at: str = "",
        init_script: str = "",
    ) -> dict[str, Any]:
        targets = parse_target_chain(
            accelerator, high_mem=high_mem, fallback_accelerators=fallback_accelerators
        )
        primary = targets[0]
        clamped_interval = max(
            MIN_SNIPER_INTERVAL_SEC, min(MAX_SNIPER_INTERVAL_SEC, int(interval or 30))
        )
        vram_floor = round(max(0.0, min(512.0, float(min_vram_gb or 0.0))), 1)
        sched_dt = parse_scheduled_start(start_at)
        clean_init = (init_script or "").strip()

        settings = load_settings()
        acct_pool = self._resolve_accounts_pool(settings, account, accounts)
        primary_acct = acct_pool[0]

        def _persist_prefs(s: dict[str, Any]) -> None:
            s["sniper_accelerator"] = primary["accelerator"]
            s["sniper_high_mem"] = primary["high_mem"]
            s["sniper_interval_sec"] = clamped_interval

        try:
            update_settings(_persist_prefs)
        except OSError:
            pass

        chain_label = " → ".join(t["accelerator"] for t in targets)
        acct_summary = (
            f"全部 {len(acct_pool)} 个账号轮询"
            if len(acct_pool) > 1
            else primary_acct["label"]
        )

        with self._lock:
            self._stop_event.set()
            self._run_id += 1
            my_run_id = self._run_id
            my_stop = threading.Event()
            self._stop_event = my_stop
            self._running = True
            self._account_id = primary_acct["id"]
            self._account_label = acct_summary
            self._accounts_pool = list(acct_pool)
            self._targets_queue = list(targets)
            self._min_vram_gb = vram_floor
            self._vram_rejections = 0
            self._anti_dup_recoveries = 0
            self._card_miss_streak = {}
            self._throttled_cards = []
            self._ineligible_skipped = []
            self._scheduled_start_at = sched_dt.isoformat() if sched_dt else ""
            self._init_script = clean_init
            self._target = {
                **primary,
                "session_name": (session_name or "").strip(),
                "fallback_chain": [t["accelerator"] for t in targets],
                "min_vram_gb": vram_floor,
            }
            self._interval = clamped_interval
            self._attempts = 0
            self._consecutive_429 = 0
            self._backoff_seconds = 0
            self._next_attempt_at = sched_dt.isoformat() if sched_dt else ""
            self._active_engine = ""
            self._attempt_started_at = ""
            self._attempt_started_mono = 0.0
            self._status_text = (
                f"已预约开抢（{sched_dt.astimezone().strftime('%H:%M:%S')}）：{chain_label}"
                if sched_dt
                else f"正在排队申请 {chain_label}（{'高内存' if primary['high_mem'] else '标准'}）"
            )
            self._last_error = ""
            self._acquired_runtime = None
            self._start_params = {
                "accelerator": primary["accelerator"],
                "high_mem": bool(high_mem),
                "interval": clamped_interval,
                "account": (account or "").strip(),
                "session_name": (session_name or "").strip(),
                "fallback_accelerators": (
                    fallback_accelerators
                    if isinstance(fallback_accelerators, str)
                    else ",".join(str(x).strip() for x in (fallback_accelerators or []) if str(x).strip())
                ),
                "min_vram_gb": vram_floor,
                "accounts": (
                    accounts
                    if isinstance(accounts, str)
                    else ",".join(str(x).strip() for x in (accounts or []) if str(x).strip())
                ),
                "init_script": clean_init,
            }

        extras: list[str] = []
        if len(targets) > 1:
            extras.append(f"回退队列 {chain_label}")
        if vram_floor > 0:
            extras.append(f"显存验收 ≥{vram_floor:g}GB")
        if sched_dt:
            extras.append(f"预约 {sched_dt.astimezone().strftime('%H:%M:%S')}")
        if clean_init:
            extras.append("含抢后初始化脚本")
        extra_str = (" · " + " · ".join(extras)) if extras else ""
        self._push_log(
            f"启动排队抢卡：目标 {chain_label} · 账号 {acct_summary} · 间隔 {clamped_interval}s{extra_str}"
        )
        self._save_state()
        threading.Thread(
            target=self._worker,
            args=(
                my_run_id,
                my_stop,
                acct_pool,
                targets,
                clamped_interval,
                session_name,
                vram_floor,
                sched_dt,
                clean_init,
            ),
            name=f"colabhub-sniper-{my_run_id}",
            daemon=True,
        ).start()
        return {"ok": True, **self.get_status()}

    def stop(self) -> dict[str, Any]:
        with self._lock:
            was_running = self._running
            self._run_id += 1
            self._stop_event.set()
            self._running = False
            self._next_attempt_at = ""
            self._scheduled_start_at = ""
            self._backoff_seconds = 0
            self._attempt_started_at = ""
            self._attempt_started_mono = 0.0
            if was_running:
                self._status_text = "已手动停止"
        if was_running:
            self._push_log("已停止当前排队抢卡任务")
        self._save_state()
        return {"ok": True, **self.get_status()}

    def _inspect_vram_gb(self, sess: Any, account_id: str) -> Optional[float]:
        specs = None
        if hasattr(self._engine, "get_cached_specs"):
            try:
                specs = self._engine.get_cached_specs(sess.endpoint, account_id=account_id)
            except Exception:
                specs = None
        if not specs and hasattr(sess, "specs"):
            specs = getattr(sess, "specs", None)
        if not specs and hasattr(self._engine, "probe_runtime_specs"):
            try:
                insp = self._engine.probe_runtime_specs(session=sess.endpoint, account=account_id)
                specs = insp.get("specs") if isinstance(insp, dict) else None
            except Exception:
                specs = None
        if isinstance(specs, dict):
            val = specs.get("gpu_vram_total_gb")
            if isinstance(val, (int, float)) and val > 0:
                return float(val)
        return None

    def _run_post_acquire_init(
        self, init_script: str, sess: Any, account_id: str
    ) -> dict[str, Any]:
        if not init_script:
            return {}
        try:
            if self._detached_jobs is not None:
                job = self._detached_jobs.start_job(
                    command=init_script,
                    label="sniper-init",
                    session=sess.name,
                    auto_create=False,
                    account=account_id,
                )
                self._push_log(f"已自动启动抢后初始化后台任务：{job['job_id']}", "info")
                return {"init_job_id": job["job_id"], "init_status": "running"}
            if hasattr(self._engine, "run_shell"):
                res = self._engine.run_shell(
                    command=init_script,
                    session=sess.name,
                    auto_create=False,
                    timeout=90,
                    account=account_id,
                )
                ok = bool(res.get("ok"))
                self._push_log(
                    f"抢后初始化脚本执行{'成功' if ok else '出现错误'}",
                    "success" if ok else "warn",
                )
                return {"init_status": "ok" if ok else "error"}
        except Exception as exc:
            self._push_log(f"抢后初始化脚本启动失败：{str(exc)[:160]}", "warn")
            return {"init_status": "error", "init_error": str(exc)[:160]}
        return {}

    def _try_acquire_once(
        self,
        *,
        acct: dict[str, str],
        target: dict[str, Any],
        session_name: str,
        min_vram_gb: float,
    ) -> tuple[Optional[Any], Optional[float], Optional[Exception], bool]:
        """Attempt one allocation with Anti-Duplicate Guard & Min VRAM Guard.

        Returns `(session_or_none, vram_gb, error_or_none, rejected_for_vram)`.
        """
        aid = acct["id"]
        hw_name = target["accelerator"]
        high_mem = bool(target["high_mem"])
        before_eps = self._list_endpoints_fn(aid)

        sess = None
        create_kw: dict[str, Any] = {
            "accelerator": hw_name,
            "name": session_name,
            "high_mem": high_mem,
            "init_kernel": True,
            "probe_specs": True,
            "account": aid,
        }
        try:
            import inspect as _inspect

            sig = _inspect.signature(self._engine.create_runtime)
            if "single_attempt" in sig.parameters:
                create_kw["single_attempt"] = True
        except Exception:
            pass
        try:
            sess = self._engine.create_runtime(**create_kw)
        except Exception as exc:
            # Anti-Duplicate Allocation Guard: reconcile before retrying on uncertain timeouts
            if before_eps is not None and _is_uncertain_network_error(exc):
                after_eps = self._list_endpoints_fn(aid)
                if after_eps is not None:
                    new_eps = sorted(after_eps - before_eps)
                    if new_eps:
                        adopted_ep = new_eps[0]
                        with self._lock:
                            self._anti_dup_recoveries += 1
                        self._push_log(
                            f"防重复开卡对账命中：超时请求已在云端分配 {adopted_ep}（账号 {acct['label']}），直接接管",
                            "warn",
                        )
                        try:
                            sess, _ = self._engine.resolve_or_create_session(
                                session=adopted_ep, auto_create=False, account=aid
                            )
                            if min_vram_gb > 0 and hasattr(self._engine, "probe_runtime_specs"):
                                try:
                                    self._engine.probe_runtime_specs(session=adopted_ep, account=aid)
                                except Exception:
                                    pass
                        except Exception:
                            return None, None, exc, False
            if sess is None:
                return None, None, exc, False

        # Min VRAM Guard (e.g. reject A100 40GB when min_vram_gb=80)
        vram_gb = self._inspect_vram_gb(sess, aid) if min_vram_gb > 0 else self._inspect_vram_gb(sess, aid)
        if min_vram_gb > 0 and not vram_meets_minimum(vram_gb, min_vram_gb):
            with self._lock:
                self._vram_rejections += 1
            actual_str = f"{vram_gb:.1f} GB" if vram_gb is not None else "未知"
            self._push_log(
                f"显存验收未通过：{hw_name} 实测 {actual_str} < 最低要求 {min_vram_gb:g} GB，自动释放 {sess.endpoint} 重抽",
                "warn",
            )
            try:
                self._engine.stop_runtime(sess.endpoint, account=aid)
            except Exception as stop_exc:
                self._push_log(f"自动释放不达标实例失败：{stop_exc}", "warn")
            return None, vram_gb, RuntimeError(f"显存不达标（{actual_str} < {min_vram_gb:g} GB）"), True

        return sess, vram_gb, None, False

    def _worker(
        self,
        run_id: int,
        stop_ev: threading.Event,
        acct_pool: list[dict[str, str]],
        targets: list[dict[str, Any]],
        base_interval: int,
        session_name: str,
        min_vram_gb: float,
        sched_dt: Optional[datetime],
        init_script: str,
    ) -> None:
        # 1. Scheduled start wait (if configured)
        if sched_dt is not None:
            while not stop_ev.is_set():
                rem = (sched_dt - datetime.now(timezone.utc)).total_seconds()
                if rem <= 0:
                    break
                if stop_ev.wait(min(5.0, rem)):
                    return
            with self._lock:
                if run_id != self._run_id:
                    return
                self._scheduled_start_at = ""
            self._push_log("已到达预约时间，正式开始排队抢卡", "info")

        # 2. Main priority-queue & multi-account polling loop
        while not stop_ev.is_set():
            with self._lock:
                if run_id != self._run_id:
                    return
                self._attempts += 1
                attempt_no = self._attempts
                self._next_attempt_at = ""

            round_errors: list[str] = []
            saw_429 = False
            max_retry_after: Optional[int] = None
            rate_limited_accounts: set[str] = set()
            abort_round = False
            hot_pool_on = bool(collect_preferences(load_settings()).get("hot_pool_focus", True))
            round_throttled: list[str] = []
            round_ineligible: list[str] = []
            attempted_this_round = 0

            with self._lock:
                any_warm = any(
                    int(
                        self._card_miss_streak.get(
                            f"{t['accelerator']}:{'hm' if t['high_mem'] else 'std'}", 0
                        )
                    )
                    < COLD_STREAK_THRESHOLD
                    for t in targets
                )

            # Strict priority order: try highest-priority hardware across accounts before falling back
            for target in targets:
                if abort_round:
                    break
                hw_name = target["accelerator"]
                hw_key = f"{hw_name}:{'hm' if target['high_mem'] else 'std'}"
                with self._lock:
                    cur_streak = int(self._card_miss_streak.get(hw_key, 0))
                if not should_probe_target_in_round(
                    cur_streak,
                    attempt_no,
                    len(targets),
                    hot_pool_focus=hot_pool_on,
                    any_warm_target=any_warm,
                ):
                    round_throttled.append(hw_name)
                    continue

                target_attempted = False
                for acct in acct_pool:
                    if stop_ev.is_set():
                        return
                    if acct["id"] in rate_limited_accounts:
                        continue

                    # Optional Public API /v1beta/runtimespecs eligibility pre-check + active engine detection
                    engine_label = "旧通道 /tun/m/assign"
                    try:
                        creds, _cerr, _aid = load_credentials_for_account(acct["id"])
                        if creds is not None:
                            _, pub_client = create_colab_client(creds, account_id=acct["id"])
                            if hasattr(pub_client, "should_use_public_api") and pub_client.should_use_public_api():
                                engine_label = "Public API v1beta"
                            elig = pub_client.is_spec_eligible(hw_name, high_mem=bool(target["high_mem"]))
                            if elig is False:
                                round_ineligible.append(f"{hw_name}/{acct['label']}")
                                continue
                    except Exception:
                        pass

                    target_attempted = True
                    attempted_this_round += 1
                    attempt_t0 = time.monotonic()
                    attempt_iso = datetime.now(timezone.utc).isoformat()
                    with self._lock:
                        if run_id != self._run_id:
                            return
                        self._active_engine = engine_label
                        self._attempt_started_mono = attempt_t0
                        self._attempt_started_at = attempt_iso
                        self._status_text = (
                            f"第 {attempt_no} 轮：正在经 {engine_label} 申请 {hw_name}（{acct['label']}）…"
                        )
                    self._push_log(
                        f"第 {attempt_no} 轮开始：经 {engine_label} 申请 {hw_name}（{acct['label']}）…",
                        "info",
                    )

                    sess, vram_gb, exc, rejected_vram = self._try_acquire_once(
                        acct=acct,
                        target=target,
                        session_name=session_name,
                        min_vram_gb=min_vram_gb,
                    )
                    attempt_elapsed = round(max(0.0, time.monotonic() - attempt_t0), 1)
                    with self._lock:
                        self._attempt_started_mono = 0.0
                        self._attempt_started_at = ""
                    record_sniper_outcome(hw_name, hit=(sess is not None), source="api")
                    if sess is not None:
                        with self._lock:
                            self._card_miss_streak[hw_key] = 0
                        init_meta = self._run_post_acquire_init(init_script, sess, acct["id"])
                        acquired = {
                            "session": sess.name,
                            "endpoint": sess.endpoint,
                            "hardware": hardware_label(sess.accelerator),
                            "shape": shape_display_label(sess.machine_shape),
                            "account_id": acct["id"],
                            "account_label": acct["label"],
                            "vram_gb": round(vram_gb, 1) if vram_gb is not None else None,
                            "web_url": build_colab_web_url(sess.endpoint),
                            "acquired_at": datetime.now(timezone.utc).isoformat(),
                            **init_meta,
                        }
                        vram_note = f" · 显存 {vram_gb:.1f} GB" if vram_gb is not None else ""
                        self._push_log(
                            f"成功抢到算力：{acquired['hardware']} / {acquired['shape']}{vram_note} -> {sess.name} ({acct['label']})",
                            "success",
                        )
                        self._notify_fn(
                            "ColabHub 抢卡成功",
                            f"已成功分配 {acquired['hardware']}{vram_note} ({sess.name})，可直接连接使用！",
                        )
                        with self._lock:
                            if run_id != self._run_id:
                                return
                            self._consecutive_429 = 0
                            self._backoff_seconds = 0
                            self._next_attempt_at = ""
                            self._last_error = ""
                            self._acquired_runtime = acquired
                            self._status_text = f"已抢到 {acquired['hardware']}{vram_note} ({sess.name})！"
                            self._running = False
                        self._save_state()
                        if self._on_acquired is not None:
                            try:
                                self._on_acquired(acquired)
                            except Exception:
                                pass
                        return

                    if exc is not None:
                        if _is_rate_limit_error(exc):
                            saw_429 = True
                            rate_limited_accounts.add(acct["id"])
                            ra = _extract_retry_after_seconds(exc)
                            if ra is not None:
                                max_retry_after = max(max_retry_after or 0, ra)
                        tag = f"{hw_name}/{acct['label']}"
                        clean_err = _format_sniper_attempt_error(exc, hw_name)
                        round_errors.append(f"[{tag} · {attempt_elapsed:.1f}s] {clean_err}")
                        # If VRAM was rejected for a high-tier card (e.g. A100 40G < 80G), end this round
                        # instead of immediately downgrading to lower-VRAM fallback GPUs on the same tick.
                        if rejected_vram:
                            abort_round = True
                            break

                if target_attempted:
                    with self._lock:
                        self._card_miss_streak[hw_key] = int(self._card_miss_streak.get(hw_key, 0)) + 1

            with self._lock:
                self._throttled_cards = round_throttled
                self._ineligible_skipped = round_ineligible

            if attempted_this_round == 0 and round_ineligible:
                inelig_list = ", ".join(round_ineligible[:6])
                err_summary = (
                    f"目标规格全部无分配资格（Public API runtimespecs ineligible）：{inelig_list}。"
                    "请检查套餐/配额、切换账号或更换目标硬件规格后重启抢卡。"
                )
                with self._lock:
                    if run_id != self._run_id:
                        return
                    self._running = False
                    self._next_attempt_at = ""
                    self._backoff_seconds = 0
                    self._last_error = err_summary[:260]
                    self._status_text = f"已自动停止：目标规格均无分配资格（{inelig_list}）"
                self._push_log(err_summary, "warn")
                self._save_state()
                self._notify_fn("ColabHub 抢卡已停止（无规格资格）", err_summary[:180])
                return

            err_summary = "; ".join(round_errors[:2]) or "未获得分配"
            with self._lock:
                if run_id != self._run_id:
                    return
                if saw_429:
                    self._consecutive_429 += 1
                else:
                    self._consecutive_429 = 0
                wait_sec = compute_backoff_seconds(
                    base_interval, self._consecutive_429, retry_after=max_retry_after
                )
                self._backoff_seconds = wait_sec if (saw_429 or max_retry_after) else 0
                next_dt = datetime.now(timezone.utc) + timedelta(seconds=wait_sec)
                self._next_attempt_at = next_dt.isoformat()
                self._last_error = err_summary[:260]
                backoff_hint = (
                    f"（触发 429 退避至 {wait_sec}s）" if saw_429 else f"（{wait_sec}s 后重试）"
                )
                self._status_text = f"第 {attempt_no} 轮未获分配 {backoff_hint}"

            self._push_log(
                f"第 {attempt_no} 轮未获分配{(' [429退避 ' + str(wait_sec) + 's]') if saw_429 else ''}：{err_summary[:180]}",
                "warn" if saw_429 else "info",
            )
            self._save_state()
            if stop_ev.wait(float(wait_sec)):
                return

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            elapsed_sec = (
                round(max(0.0, time.monotonic() - self._attempt_started_mono), 1)
                if (self._running and self._attempt_started_mono > 0)
                else None
            )
            return {
                "running": self._running,
                "account_id": self._account_id,
                "account_label": self._account_label,
                "accounts_count": len(self._accounts_pool) or (1 if self._account_id else 0),
                "target": dict(self._target) if self._target else None,
                "targets_queue": list(self._targets_queue),
                "min_vram_gb": self._min_vram_gb,
                "vram_rejections": self._vram_rejections,
                "anti_dup_recoveries": self._anti_dup_recoveries,
                "scheduled_start_at": self._scheduled_start_at,
                "has_init_script": bool(self._init_script),
                "interval": self._interval,
                "attempts": self._attempts,
                "consecutive_429": self._consecutive_429,
                "backoff_seconds": self._backoff_seconds,
                "next_attempt_at": self._next_attempt_at,
                "active_engine": self._active_engine,
                "attempt_started_at": self._attempt_started_at,
                "attempt_elapsed_sec": elapsed_sec,
                "status_text": self._status_text,
                "last_error": self._last_error,
                "acquired_runtime": dict(self._acquired_runtime) if self._acquired_runtime else None,
                "hot_pool_focus": bool(collect_preferences(load_settings()).get("hot_pool_focus", True)),
                "cold_streak_threshold": COLD_STREAK_THRESHOLD,
                "card_miss_streak": dict(self._card_miss_streak),
                "throttled_cards": list(self._throttled_cards),
                "ineligible_skipped": list(self._ineligible_skipped),
                "heatmap": get_heatmap_summary(),
                "logs": list(self._logs),
            }
