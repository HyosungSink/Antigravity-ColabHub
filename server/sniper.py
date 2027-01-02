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
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from colab_cli.client import TooManyAssignmentsError, shape_display_label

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
from secrets_vault import scrub_secrets
from settings import (
    MAX_SNIPER_INTERVAL_SEC,
    MIN_SNIPER_INTERVAL_SEC,
    atomic_write_json,
    collect_preferences,
    file_lock,
    get_active_account_id,
    get_data_dir,
    list_registered_accounts,
    load_settings,
    lookup_endpoint_by_runtime_name,
    lookup_runtime_name,
    resolve_account_id,
    update_settings,
)
from sniper_heatmap import (
    COLD_STREAK_THRESHOLD,
    evaluate_off_peak_window,
    get_heatmap_summary,
    next_off_peak_start,
    normalize_off_peak_mode,
    record_sniper_outcome,
    should_probe_target_in_round,
)
from sniper_logs import append_sniper_log, get_sniper_log_summary

logger = logging.getLogger("colabhub.sniper")

MAX_SNIPER_LOGS = 60
MAX_SNIPER_RESUME_AGE_SEC = 12 * 3600  # Auto-resume active queues across reloads/restarts within 12h
MAX_OFFPEAK_RESUME_AGE_SEC = 48 * 3600  # Extended window for scheduled / off-peak overnight waiting
MAX_PRECONDITION_COOLDOWN_SEC = 1800  # Up to 30m cooldown so repeated probes don't renew Google soft-throttling
SNIPER_LOCK_ACQUIRE_TIMEOUT_SEC = 150.0  # Survive slow ~135s Public API LROs during same-process handoff

_RATE_LIMIT_PHRASE_RE = re.compile(
    r"rate[_ ]limit(?:ed|_exceeded)?|too[_ ]many[_ ]requests",
    flags=re.I,
)
_RATE_LIMIT_HTTP_RE = re.compile(
    r"\b(?:http(?:\s+status)?|status(?:\s+code)?)\s*[:=]?\s*429\b|"
    r"\b429\s+too\s+many\b|"
    r"^\s*429\s*$",
    flags=re.I,
)
_HTTP_412_TEXT_RE = re.compile(
    r"\b(?:http(?:\s+status)?|status(?:\s+code)?)\s*[:=]?\s*412\b|"
    r"\b412\s+precondition\b",
    flags=re.I,
)
_EXPLICIT_CONCURRENCY_RE = re.compile(
    r"too\s+many\s+(?:active\s+|concurrent\s+)?(?:sessions?|runtimes?|assignments?|backends?)|"
    r"too_many_(?:active_)?(?:runtimes?|assignments?|sessions?)|"
    r"max(?:imum)?\s+(?:concurrent\s+)?(?:active\s+)?(?:sessions?|runtimes?|assignments?)|"
    r"concurrent\s+(?:sessions?|runtimes?|assignments?)\s+limit|"
    r"(?:sessions?|runtimes?|assignments?)\s+limit\s+(?:reached|exceeded)|"
    r"terminate\s+(?:other|an\s+existing)\s+sessions?",
    flags=re.I,
)


def _format_cooldown_human(seconds: int) -> str:
    sec = max(0, int(seconds or 0))
    if sec >= 120 and sec % 60 == 0:
        return f"{sec}s（{sec // 60} 分钟）"
    return f"{sec}s"


def _parse_resume_wait_dt(
    raw: dict[str, Any],
    fallback_interval: int,
    *,
    now: Optional[datetime] = None,
) -> Optional[datetime]:
    """Compute remaining carry-over cooldown deadline from persisted state across reloads/handoffs."""
    now_dt = now or datetime.now(timezone.utc)
    max_horizon = now_dt + timedelta(seconds=MAX_PRECONDITION_COOLDOWN_SEC + 60)

    def _parse_iso(val: Any) -> Optional[datetime]:
        text = str(val or "").strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except ValueError:
            return None

    best_dt: Optional[datetime] = None
    next_dt = _parse_iso(raw.get("next_attempt_at"))
    if next_dt is not None and now_dt < next_dt <= max_horizon:
        best_dt = next_dt

    last_started = _parse_iso(raw.get("last_attempt_started_at"))
    if last_started is not None and last_started <= now_dt:
        age_sec = (now_dt - last_started).total_seconds()
        if 0.0 <= age_sec <= MAX_PRECONDITION_COOLDOWN_SEC:
            carry_wait = max(
                int(fallback_interval or MIN_SNIPER_INTERVAL_SEC),
                int(raw.get("backoff_seconds") or 0),
            )
            carry_wait = min(MAX_PRECONDITION_COOLDOWN_SEC, max(MIN_SNIPER_INTERVAL_SEC, carry_wait))
            cand = last_started + timedelta(seconds=carry_wait)
            if cand > now_dt and (best_dt is None or cand > best_dt):
                best_dt = min(cand, max_horizon)

    return best_dt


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
    chain = _iter_exception_chain(exc)
    # Outer FAILED_PRECONDITION (gRPC code 9 / HTTP 412) is a soft-throttle/precondition refusal even when
    # Google's inner backend text contains "generic::resource_exhausted [NO_RUNTIMES]". Never misclassify it as code 8 stockout.
    if isinstance(exc, Exception) and _is_precondition_error(exc):
        return False
    # Explicit HTTP 429 or rate-limit / too-many-requests MUST NEVER be classified as per-card stockout
    # (even when Google's 429 JSON body also contains "RESOURCE_EXHAUSTED").
    for cur in chain:
        resp = getattr(cur, "response", None)
        if resp is not None and getattr(resp, "status_code", None) == 429:
            return False
        combined_low = " ".join(
            [
                str(cur or ""),
                str(getattr(cur, "raw_error_detail", "") or ""),
                str(getattr(cur, "response_body", "") or ""),
                str(getattr(resp, "reason", "") or "") if resp is not None else "",
            ]
        ).lower()
        if _RATE_LIMIT_PHRASE_RE.search(combined_low):
            return False
    for cur in chain:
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
        combined = " ".join(
            [
                str(cur or ""),
                str(getattr(cur, "raw_error_detail", "") or ""),
                str(getattr(cur, "response_body", "") or ""),
                str(getattr(resp, "reason", "") or "") if resp is not None else "",
            ]
        )
        if _RATE_LIMIT_PHRASE_RE.search(combined) or _RATE_LIMIT_HTTP_RE.search(str(cur or "")):
            return True
    return False


def _extract_raw_error_detail(exc: Exception) -> str:
    """Return the most informative raw Google error message/reason from an exception chain."""
    for cur in _iter_exception_chain(exc):
        raw = str(getattr(cur, "raw_error_detail", "") or "").strip()
        if raw:
            return re.sub(r"\s+", " ", raw)[:180]
        body = str(getattr(cur, "response_body", "") or "").strip()
        if body:
            try:
                parsed = json.loads(body.lstrip(")]}'\n "))
                if isinstance(parsed, dict):
                    err_obj = parsed.get("error") if isinstance(parsed.get("error"), dict) else parsed
                    m = str(err_obj.get("message") or "").strip()
                    reasons: list[str] = []
                    for item in (err_obj.get("details") or []):
                        if isinstance(item, dict) and item.get("reason"):
                            r = str(item["reason"]).strip()
                            if r and r not in reasons:
                                reasons.append(r)
                    if m:
                        if reasons:
                            return re.sub(r"\s+", " ", f"{m} [{', '.join(reasons[:2])}]")[:180]
                        return re.sub(r"\s+", " ", m)[:180]
            except Exception:
                pass
    text = re.sub(r"\s+", " ", str(exc or "")).strip()
    return text[:180]


def _get_header_grpc_code(resp: Any) -> Optional[str]:
    if resp is None:
        return None
    hdrs = getattr(resp, "headers", None) or {}
    for hk, hv in hdrs.items():
        if str(hk).lower() == "x-colabhub-grpc-code":
            val = str(hv).strip()
            if val:
                return val
    return None


def _is_precondition_error(exc: Exception) -> bool:
    chain = _iter_exception_chain(exc)
    # Stage 1: Explicit positive FAILED_PRECONDITION / 412 signals
    for cur in chain:
        if isinstance(cur, TooManyAssignmentsError):
            return True
        if getattr(cur, "grpc_code", None) == 9:
            return True
        resp = getattr(cur, "response", None)
        if resp is not None:
            if getattr(resp, "status_code", None) == 412:
                return True
            if _get_header_grpc_code(resp) == "9":
                return True

    # Stage 2: Explicit non-9 gRPC code (e.g. code 8 RESOURCE_EXHAUSTED) is NOT FAILED_PRECONDITION
    for cur in chain:
        g_code = getattr(cur, "grpc_code", None)
        if isinstance(g_code, int) and g_code != 9:
            return False
        hdr_code = _get_header_grpc_code(getattr(cur, "response", None))
        if hdr_code is not None and hdr_code != "9":
            return False

    # Stage 3: Structured body/text heuristics (never match network/OS errors like OSError("Too many open files"))
    for cur in chain:
        if isinstance(cur, (TimeoutError, ConnectionError, OSError)):
            continue
        resp = getattr(cur, "response", None)
        if resp is not None:
            reason_low = str(getattr(resp, "reason", "") or "").lower()
            if "failed_precondition" in reason_low:
                return True
        body_low = str(getattr(cur, "response_body", "") or "").lower()
        if body_low:
            if "failed_precondition" in body_low:
                return True
            if re.search(r'"code"\s*:\s*9\b', body_low) and ('"error"' in body_low or '"done"' in body_low):
                return True
        raw_detail = str(getattr(cur, "raw_error_detail", "") or "")
        if raw_detail:
            if "failed_precondition" in raw_detail.lower() or _EXPLICIT_CONCURRENCY_RE.search(raw_detail):
                return True
        cur_text = str(cur or "")
        if (
            "failed_precondition" in cur_text.lower()
            or _HTTP_412_TEXT_RE.search(cur_text)
            or _EXPLICIT_CONCURRENCY_RE.search(cur_text)
        ):
            return True
    return False


def _is_explicit_too_many_error(exc: Exception, raw_detail: str) -> bool:
    for cur in _iter_exception_chain(exc):
        if isinstance(cur, TooManyAssignmentsError):
            return True
    return bool(_EXPLICIT_CONCURRENCY_RE.search(raw_detail or ""))


def compute_precondition_cooldown_seconds(base_interval: int, consecutive_zero_active: int) -> int:
    """Progressive cooldown when Google returns FAILED_PRECONDITION while API reports 0 active runtimes.

    Escalates 30s -> 60s -> 120s -> 300s (5m) -> 600s (10m) -> 900s (15m) -> 1800s (30m) so repeated
    probes don't keep renewing Google Colab's dynamic soft-cooldown window.
    """
    base = max(MIN_SNIPER_INTERVAL_SEC, min(MAX_SNIPER_INTERVAL_SEC, int(base_interval or 30)))
    streak = max(0, int(consecutive_zero_active or 0))
    if streak <= 1:
        return base
    tiers = (60, 120, 300, 600, 900, MAX_PRECONDITION_COOLDOWN_SEC)
    target = tiers[min(streak - 2, len(tiers) - 1)]
    return min(MAX_PRECONDITION_COOLDOWN_SEC, max(base, target))


def _format_sniper_attempt_error(
    exc: Exception, hw_name: str, *, active_count: Optional[int] = None
) -> str:
    """Turn raw HTTP/gRPC exceptions into concise, readable Chinese sniper logs without hiding Google's raw reason."""
    msg = str(exc or "").strip()
    low = msg.lower()
    if _is_rate_limit_error(exc):
        ra = _extract_retry_after_seconds(exc)
        return f"触发 Google 速率限制 HTTP 429{f'（建议冷却 {ra}s）' if ra else ''}"
    if _is_precondition_error(exc):
        raw_detail = _extract_raw_error_detail(exc)
        raw_low = raw_detail.lower()
        zero_hint = (
            "；API 当前查得活跃实例为 0，可能是近期高频开关卡触发动态冷却或 Colab 网页端残留会话"
            if active_count == 0
            else ""
        )
        if _is_explicit_too_many_error(exc, raw_detail):
            detail_part = f"（Google 原始返回：{raw_detail}）" if raw_detail else ""
            return f"账号已达同时运行实例数量上限{detail_part}{zero_hint}"
        detail_part = raw_detail or msg[:140] or "FAILED_PRECONDITION"
        if active_count == 0 and any(k in raw_low for k in ("resource_exhausted", "no_runtimes")):
            return (
                f"Google 前置条件拦截（FAILED_PRECONDITION / 412 · 疑似动态冷却或软限流）："
                f"{detail_part}{zero_hint}"
            )
        return f"Google 前置条件拦截（FAILED_PRECONDITION / 412）：{detail_part}{zero_hint}"
    if _is_public_api_stockout(exc) or any(
        k in low for k in ("resource_exhausted", "no backend", "currently unavailable", "capacity")
    ):
        return f"当前暂无 {hw_name} 库存（RESOURCE_EXHAUSTED）"
    if "/tun/m/assign" in low and any(k in low for k in ("503", "502", "504", "timed out", "timeout")):
        return "旧通道 /tun/m/assign 超时 503（建议初始化 Public API v1beta 或切「网页抢卡」）"
    if "timed out" in low or "timeout" in low:
        return "请求超时（已自动检查防重复开卡）"
    return msg[:140] or "未获得分配"


def _is_uncertain_network_error(exc: Exception) -> bool:
    """Return True if the error might have occurred AFTER Google created the runtime."""
    if _is_rate_limit_error(exc) or _is_precondition_error(exc) or _is_public_api_stockout(exc):
        return False
    chain = _iter_exception_chain(exc)
    for cur in chain:
        resp = getattr(cur, "response", None)
        status = getattr(resp, "status_code", None) if resp is not None else None
        if isinstance(status, int) and status in (502, 503, 504):
            return True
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
                "currently unavailable",
                "no backend",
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
    """Compute next wait interval honoring Retry-After (up to 30m) and exponential backoff."""
    base = max(MIN_SNIPER_INTERVAL_SEC, min(MAX_SNIPER_INTERVAL_SEC, int(base_interval)))
    if consecutive_429 <= 0 and not retry_after:
        return base
    exp_wait = base * (2 ** min(max(1, consecutive_429), 4))
    ra_val = int(retry_after or 0)
    cap = MAX_PRECONDITION_COOLDOWN_SEC if ra_val > MAX_SNIPER_INTERVAL_SEC else MAX_SNIPER_INTERVAL_SEC
    chosen = max(base, exp_wait, ra_val)
    return min(cap, chosen)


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
    """Parse `start_at` (`HH:MM`, ISO 8601, `next_offpeak`, or `next_prime`) into an aware UTC datetime."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    local_now = now or datetime.now().astimezone()
    low = cleaned.lower()
    if low in ("next_offpeak", "offpeak", "off_peak"):
        target = next_off_peak_start("offpeak", now_dt=local_now)
        return target if target > local_now.astimezone(timezone.utc) else None
    if low in ("next_prime", "prime", "prime_offpeak", "golden"):
        target = next_off_peak_start("prime", now_dt=local_now)
        return target if target > local_now.astimezone(timezone.utc) else None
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
        raise ValueError(f"预约时间格式无效（请使用 HH:MM、next_offpeak、next_prime 或 ISO 时间）：{raw}") from exc


def vram_meets_minimum(actual_vram_gb: Optional[float], min_vram_gb: float) -> bool:
    """Return True if actual GPU VRAM meets the requested floor (2 GB tolerance for 80GB=79.x reporting)."""
    if min_vram_gb <= 0:
        return True
    if actual_vram_gb is None:
        return False
    tolerance = 2.0 if min_vram_gb >= 20.0 else 0.5
    return float(actual_vram_gb) >= max(0.0, float(min_vram_gb) - tolerance)


def _send_macos_notification(title: str, body: str) -> None:
    if (
        sys.platform != "darwin"
        or os.environ.get("PYTEST_CURRENT_TEST")
        or os.environ.get("COLABHUB_DISABLE_NOTIFICATIONS") == "1"
    ):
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


def _validate_persisted_targets(raw_targets: Any) -> list[dict[str, Any]]:
    """Re-validate persisted targets_queue entries so per-target high_mem flags survive restarts cleanly."""
    if not isinstance(raw_targets, list) or not raw_targets:
        return []
    validated: list[dict[str, Any]] = []
    seen: set[tuple[str, bool]] = set()
    for entry in raw_targets:
        if not isinstance(entry, dict):
            continue
        raw_hw = str(entry.get("accelerator") or "").strip()
        if not raw_hw:
            continue
        raw_hm = bool(entry.get("high_mem", False))
        try:
            variant, accel, _shape = resolve_hardware(raw_hw, high_mem=raw_hm)
        except Exception:
            continue
        hw_name = hardware_label(accel.value)
        eff_hm = raw_hm and accel in HIGH_MEM_SUPPORTED_ACCELERATORS
        key = (hw_name, eff_hm)
        if key in seen:
            continue
        seen.add(key)
        validated.append(
            {
                "priority": len(validated) + 1,
                "accelerator": hw_name,
                "variant": variant.value,
                "high_mem": eff_hm,
                "shape": "High-RAM" if eff_hm else "Standard",
            }
        )
    return validated


def _default_list_assignments(account_id: str) -> Optional[list[Any]]:
    """Fetch active cloud assignments (with hardware/runtime_name metadata) for Anti-Duplicate Guard."""
    try:
        creds, _err, _ = load_credentials_for_account(account=account_id)
        if creds is None:
            return None
        _sess, client = create_colab_client(creds, account_id=account_id)
        return list_assignments_with_retry(
            client, creds=creds, account_id=account_id, max_retries=1, total_budget=8.0
        )
    except Exception as exc:
        logger.debug("Anti-duplicate assignment snapshot skipped for %s: %s", account_id, exc)
        return None


def _default_list_endpoints(account_id: str) -> Optional[set[str]]:
    """Fetch active cloud endpoint IDs for Anti-Duplicate Allocation Guard."""
    assignments = _default_list_assignments(account_id)
    if assignments is None:
        return None
    return {str(a.endpoint) for a in assignments if getattr(a, "endpoint", None)}


class _VramStopFailedError(RuntimeError):
    """Raised internally when releasing a low-VRAM rejected runtime fails across all retries."""

    def __init__(self, message: str, *, endpoint: str = "") -> None:
        super().__init__(message)
        self.endpoint = endpoint


class SniperQueueManager:
    """Background GPU/TPU/CPU sniper queue synchronized between MCP tools, standalone daemon, and MCP App UI."""

    def __init__(
        self,
        engine: Any,
        *,
        on_acquired: Optional[Callable[[dict[str, Any]], None]] = None,
        notify_fn: Callable[[str, str], None] = _send_macos_notification,
        list_endpoints_fn: Optional[Callable[[str], Optional[Any]]] = None,
        list_assignments_fn: Optional[Callable[[str], Optional[list[Any]]]] = None,
        detached_jobs: Any = None,
        watchdog_manager: Any = None,
        drive_mount_manager: Any = None,
        yield_when_fn: Optional[Callable[[], bool]] = None,
        use_process_lock: bool = False,
        ensure_daemon_fn: Optional[Callable[[], Any]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        vram_probe_retry_delay_sec: float = 2.0,
        vram_stop_backoff_sec: tuple[float, ...] = (1.0, 2.0),
    ) -> None:
        self._engine = engine
        self._on_acquired = on_acquired
        self._notify_fn = notify_fn
        self._list_endpoints_fn = list_endpoints_fn
        self._list_assignments_fn = list_assignments_fn
        self._detached_jobs = detached_jobs
        self._watchdog = watchdog_manager
        self._drive_mount_manager = drive_mount_manager
        self._yield_when_fn = yield_when_fn
        self._use_process_lock = bool(use_process_lock)
        self._ensure_daemon_fn = ensure_daemon_fn
        self._sleep_fn = sleep_fn
        self._vram_probe_retry_delay_sec = float(vram_probe_retry_delay_sec)
        self._vram_stop_backoff_sec = tuple(vram_stop_backoff_sec)
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._run_id = 0
        self._run_uuid = ""
        self._run_started_at: float = 0.0
        self._running = False
        self._yielding = False
        self._last_inspected_specs_pair: tuple[str, Optional[dict[str, Any]]] = ("", None)
        self._account_id = ""
        self._account_label = ""
        self._accounts_pool: list[dict[str, str]] = []
        self._target: Optional[dict[str, Any]] = None
        self._targets_queue: list[dict[str, Any]] = []
        self._min_vram_gb: float = 0.0
        self._vram_rejections: int = 0
        self._anti_dup_recoveries: int = 0
        self._scheduled_start_at: str = ""
        self._off_peak_mode: str = "off"
        self._off_peak_sleeping: bool = False
        self._init_script: str = ""
        self._init_auto_stop: bool = False
        self._init_label: str = ""
        self._watchdog_preset: dict[str, Any] = {}
        self._drive_preset: dict[str, Any] = {}
        self._card_miss_streak: dict[str, int] = {}
        self._throttled_cards: list[str] = []
        self._ineligible_skipped: list[str] = []
        self._interval = 30
        self._attempts = 0
        self._consecutive_429 = 0
        self._consecutive_zero_precondition = 0
        self._last_attempt_active_count: Optional[int] = None
        self._backoff_seconds = 0
        self._next_attempt_at = ""
        self._active_engine = ""
        self._attempt_started_at = ""
        self._attempt_started_mono = 0.0
        self._last_attempt_started_at = ""
        self._status_text = "空闲"
        self._last_error = ""
        self._acquired_runtime: Optional[dict[str, Any]] = None
        self._logs: list[dict[str, Any]] = []
        self._start_params: dict[str, Any] = {}

    @staticmethod
    def _build_watchdog_preset(
        *,
        max_runtime_minutes: Optional[int] = None,
        idle_stop_minutes: Optional[int] = None,
        spending_cap_cu: Optional[float] = None,
        keep_paths: str = "",
        keep_dest_dir: str = "",
        keep_local_dir: str = "",
    ) -> dict[str, Any]:
        preset: dict[str, Any] = {}
        if max_runtime_minutes is not None and int(max_runtime_minutes) > 0:
            preset["max_runtime_minutes"] = int(max_runtime_minutes)
        if idle_stop_minutes is not None and int(idle_stop_minutes) > 0:
            preset["idle_stop_minutes"] = int(idle_stop_minutes)
        if spending_cap_cu is not None and float(spending_cap_cu) > 0:
            preset["spending_cap_cu"] = round(float(spending_cap_cu), 2)
        if (keep_paths or "").strip():
            preset["keep_paths"] = str(keep_paths).strip()
        if (keep_dest_dir or "").strip():
            preset["keep_dest_dir"] = str(keep_dest_dir).strip()
        if (keep_local_dir or "").strip():
            preset["keep_local_dir"] = str(keep_local_dir).strip()
        return preset

    @staticmethod
    def _build_drive_preset(
        *,
        auto_mount_drive: bool = False,
        drive_mount_path: str = "/content/drive",
        drive_read_only: Optional[bool] = None,
        drive_account: str = "",
        drive_mode: str = "auto",
    ) -> dict[str, Any]:
        if not auto_mount_drive:
            return {}
        return {
            "enabled": True,
            "mount_path": (drive_mount_path or "/content/drive").strip() or "/content/drive",
            "read_only": None if drive_read_only is None else bool(drive_read_only),
            "drive_account": (drive_account or "").strip(),
            "mode": (drive_mode or "auto").strip().lower() or "auto",
        }

    def _save_state(
        self,
        *,
        force: bool = False,
        expected_run_id: Optional[int] = None,
        preserve_running_on_yield: bool = False,
        expected_run_uuid: Optional[str] = None,
    ) -> bool:
        """Atomically persist sniper queue state & recent logs under file_lock without resurrecting stopped runs."""
        with self._lock:
            if expected_run_id is not None and expected_run_id != self._run_id:
                return False
            if expected_run_uuid is not None and expected_run_uuid != self._run_uuid:
                return False
            payload: dict[str, Any] = {
                "version": 2,
                "run_uuid": self._run_uuid,
                "started_at": self._run_started_at,
                "running": True if preserve_running_on_yield else bool(self._running),
                "updated_at": time.time(),
                "params": dict(self._start_params),
                "scheduled_start_at": self._scheduled_start_at,
                "off_peak_mode": self._off_peak_mode,
                "watchdog_preset": dict(self._watchdog_preset),
                "drive_preset": dict(self._drive_preset),
                "init_auto_stop": bool(self._init_auto_stop),
                "init_label": self._init_label,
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
                "consecutive_zero_precondition": self._consecutive_zero_precondition,
                "backoff_seconds": self._backoff_seconds,
                "next_attempt_at": self._next_attempt_at,
                "last_attempt_started_at": self._last_attempt_started_at,
                "active_engine": self._active_engine,
                "status_text": self._status_text,
                "last_error": self._last_error,
                "acquired_runtime": dict(self._acquired_runtime) if self._acquired_runtime else None,
                "card_miss_streak": dict(self._card_miss_streak),
                "logs": list(self._logs[:MAX_SNIPER_LOGS]),
            }
        my_uuid = str(payload.get("run_uuid") or "").strip()
        is_running = bool(payload["running"])
        try:
            with file_lock(get_data_dir() / ".sniper_state.lock"):
                sp = _sniper_state_path()
                if not force and sp.is_file():
                    try:
                        disk = json.loads(sp.read_text(encoding="utf-8"))
                    except Exception:
                        disk = None
                    if isinstance(disk, dict):
                        disk_uuid = str(disk.get("run_uuid") or "").strip()
                        disk_running = bool(disk.get("running", False))
                        if disk_uuid and my_uuid and disk_uuid != my_uuid:
                            return False
                        if is_running:
                            if disk_uuid and my_uuid and disk_uuid == my_uuid and not disk_running:
                                return False
                            if not disk_uuid and disk.get("running") is False:
                                return False
                        if (
                            disk_running
                            and disk_uuid == my_uuid
                            and int(disk.get("attempts") or 0) > int(payload.get("attempts") or 0)
                        ):
                            return False
                atomic_write_json(sp, payload, mode=0o600)
                return True
        except Exception as exc:
            logger.debug("Skipping sniper_state.json write: %s", exc)
            return False

    def restore_from_disk(self, *, max_age_sec: float = MAX_SNIPER_RESUME_AGE_SEC) -> dict[str, Any]:
        """Restore recent logs/status and auto-resume an active sniper queue after reload/restart."""
        try:
            with file_lock(get_data_dir() / ".sniper_state.lock"):
                path = _sniper_state_path()
                if not path.is_file():
                    return {"restored": False, "resumed": False}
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
        restored_uuid = str(raw.get("run_uuid") or "").strip() or uuid.uuid4().hex

        with self._lock:
            if self._running:
                return {"restored": False, "resumed": False, "reason": "already_running"}
            self._yielding = False
            self._run_uuid = restored_uuid
            self._run_started_at = float(
                raw.get("started_at") or raw.get("updated_at") or time.time()
            )
            self._logs = saved_logs
            self._attempts = max(0, int(raw.get("attempts") or 0))
            self._vram_rejections = max(0, int(raw.get("vram_rejections") or 0))
            self._anti_dup_recoveries = max(0, int(raw.get("anti_dup_recoveries") or 0))
            self._consecutive_429 = max(0, int(raw.get("consecutive_429") or 0))
            self._consecutive_zero_precondition = max(0, int(raw.get("consecutive_zero_precondition") or 0))
            self._backoff_seconds = max(0, int(raw.get("backoff_seconds") or 0))
            self._next_attempt_at = str(raw.get("next_attempt_at") or "")
            self._last_attempt_started_at = str(raw.get("last_attempt_started_at") or "")
            self._active_engine = str(raw.get("active_engine") or "")
            self._last_error = scrub_secrets(str(raw.get("last_error") or ""), use_cache_only=True)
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
            self._off_peak_mode = normalize_off_peak_mode(
                raw.get("off_peak_mode") or (raw.get("params") or {}).get("off_peak_mode") or "off"
            )
            self._off_peak_sleeping = False
            self._watchdog_preset = (
                dict(raw["watchdog_preset"]) if isinstance(raw.get("watchdog_preset"), dict) else {}
            )
            self._drive_preset = (
                dict(raw["drive_preset"]) if isinstance(raw.get("drive_preset"), dict) else {}
            )
            self._init_auto_stop = bool(raw.get("init_auto_stop", False))
            self._init_label = str(raw.get("init_label") or "")
            self._interval = max(
                MIN_SNIPER_INTERVAL_SEC,
                min(MAX_SNIPER_INTERVAL_SEC, int(raw.get("interval") or 30)),
            )
            self._start_params = dict(raw["params"]) if isinstance(raw.get("params"), dict) else {}

        if not was_running:
            return {"restored": True, "resumed": False, "reason": "idle"}

        has_future_sched = False
        raw_sched_check = str(raw.get("scheduled_start_at") or "").strip()
        if raw_sched_check:
            try:
                if datetime.fromisoformat(raw_sched_check.replace("Z", "+00:00")) > datetime.now(timezone.utc):
                    has_future_sched = True
            except ValueError:
                pass
        effective_max_age = (
            max(float(max_age_sec), float(MAX_OFFPEAK_RESUME_AGE_SEC))
            if (self._off_peak_mode != "off" or has_future_sched)
            else float(max_age_sec)
        )
        if age > effective_max_age:
            with self._lock:
                self._running = False
                self._status_text = "上次排队已超时未自动恢复（防误扣费）"
            self._push_log(
                "检测到上次抢卡队列距今已超时，为防止误扣费已暂停自动恢复；如需继续请重新点击启动",
                "warn",
            )
            self._save_state()
            return {"restored": True, "resumed": False, "reason": "stale"}

        params = dict(raw.get("params") or {})
        accel = str(params.get("accelerator") or (self._target or {}).get("accelerator") or "").strip()
        validated_targets = _validate_persisted_targets(raw.get("targets_queue"))
        if not validated_targets and not accel:
            with self._lock:
                self._running = False
            self._save_state()
            return {"restored": True, "resumed": False, "reason": "missing_target"}

        try:
            targets = validated_targets or parse_target_chain(
                accel,
                high_mem=bool(
                    params.get(
                        "high_mem",
                        (self._target or {}).get("high_mem", False),
                    )
                ),
                fallback_accelerators=params.get("fallback_accelerators", ""),
            )
            settings = load_settings()
            acct_pool = self._resolve_accounts_pool(
                settings,
                str(params.get("account") or ""),
                params.get("accounts", ""),
            )
        except Exception as exc:
            safe_err = scrub_secrets(str(exc), use_cache_only=True)
            with self._lock:
                self._running = False
                self._status_text = f"重启恢复排队失败：{safe_err[:120]}"
            self._push_log(f"重启恢复排队抢卡失败：{safe_err}", "warn")
            self._save_state()
            return {"restored": True, "resumed": False, "reason": safe_err}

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
        init_auto_stop = bool(params.get("init_auto_stop", raw.get("init_auto_stop", False)))
        init_label = str(params.get("init_label") or raw.get("init_label") or "").strip()
        eff_off_peak_mode = normalize_off_peak_mode(
            params.get("off_peak_mode") or raw.get("off_peak_mode") or "off"
        )
        wd_preset = (
            dict(raw["watchdog_preset"])
            if isinstance(raw.get("watchdog_preset"), dict) and raw.get("watchdog_preset")
            else self._build_watchdog_preset(
                max_runtime_minutes=params.get("max_runtime_minutes"),
                idle_stop_minutes=params.get("idle_stop_minutes"),
                spending_cap_cu=params.get("spending_cap_cu"),
                keep_paths=str(params.get("keep_paths") or ""),
                keep_dest_dir=str(params.get("keep_dest_dir") or ""),
                keep_local_dir=str(params.get("keep_local_dir") or ""),
            )
        )
        drv_preset = (
            dict(raw["drive_preset"])
            if isinstance(raw.get("drive_preset"), dict) and raw.get("drive_preset")
            else self._build_drive_preset(
                auto_mount_drive=bool(params.get("auto_mount_drive", False)),
                drive_mount_path=str(params.get("drive_mount_path") or "/content/drive"),
                drive_read_only=params.get("drive_read_only"),
                drive_account=str(params.get("drive_account") or ""),
                drive_mode=str(params.get("drive_mode") or "auto"),
            )
        )
        session_name = str(params.get("session_name") or "").strip()
        chain_label = " → ".join(t["accelerator"] for t in targets)
        acct_summary = (
            f"全部 {len(acct_pool)} 个账号轮询" if len(acct_pool) > 1 else acct_pool[0]["label"]
        )
        resume_wait_dt = _parse_resume_wait_dt(raw, clamped_interval)
        effective_next_dt = max(
            (dt for dt in (sched_dt, resume_wait_dt) if dt is not None),
            default=None,
        )

        with self._lock:
            self._stop_event.set()
            self._run_id += 1
            my_run_id = self._run_id
            self._run_uuid = restored_uuid
            my_stop = threading.Event()
            self._stop_event = my_stop
            self._yielding = False
            self._running = True
            self._account_id = acct_pool[0]["id"]
            self._account_label = acct_summary
            self._accounts_pool = list(acct_pool)
            self._targets_queue = list(targets)
            self._min_vram_gb = vram_floor
            self._scheduled_start_at = sched_dt.isoformat() if sched_dt else ""
            self._off_peak_mode = eff_off_peak_mode
            self._off_peak_sleeping = False
            self._init_script = clean_init
            self._init_auto_stop = init_auto_stop
            self._init_label = init_label
            self._watchdog_preset = dict(wd_preset)
            self._drive_preset = dict(drv_preset)
            self._target = {
                **targets[0],
                "session_name": session_name,
                "fallback_chain": [t["accelerator"] for t in targets],
                "min_vram_gb": vram_floor,
            }
            self._interval = clamped_interval
            self._next_attempt_at = effective_next_dt.isoformat() if effective_next_dt else ""
            self._attempt_started_at = ""
            self._attempt_started_mono = 0.0
            prev_attempts = self._attempts
            carry_precond = self._consecutive_zero_precondition
            carry_429 = self._consecutive_429
            owner_note = "独立守护进程接管" if self._yield_when_fn is not None else "插件重载/重启后已自动恢复"
            rem_cd_sec = (
                max(0, int(round((resume_wait_dt - datetime.now(timezone.utc)).total_seconds())))
                if resume_wait_dt is not None
                else 0
            )
            cd_bits: list[str] = []
            if rem_cd_sec > 1:
                cd_bits.append(f"继承冷却剩余 {rem_cd_sec}s")
            if carry_precond > 0:
                cd_bits.append(f"连续前置条件拦截 {carry_precond} 轮")
            elif carry_429 > 0:
                cd_bits.append(f"连续 429 退避 {carry_429} 轮")
            cd_suffix = f"；{'，'.join(cd_bits)}" if cd_bits else ""
            self._status_text = (
                f"{owner_note}排队申请 {chain_label}（接续第 {prev_attempts + 1} 轮{cd_suffix}）"
            )

        self._push_log(
            f"{owner_note}排队抢卡：目标 {chain_label} · 账号 {acct_summary} · 间隔 {clamped_interval}s（接续第 {prev_attempts + 1} 轮{cd_suffix}）",
            "info",
        )
        if self._use_process_lock:
            # Never clobber sniper_state.json before holding sniper_worker.lock; only verify run is still active.
            aborted = False
            try:
                with file_lock(get_data_dir() / ".sniper_state.lock"):
                    sp = _sniper_state_path()
                    if sp.is_file():
                        disk = json.loads(sp.read_text(encoding="utf-8"))
                        if isinstance(disk, dict):
                            disk_uuid = str(disk.get("run_uuid") or "").strip()
                            disk_running = bool(disk.get("running", False))
                            if (disk_uuid and restored_uuid and disk_uuid != restored_uuid) or not disk_running:
                                aborted = True
            except Exception:
                pass
            if aborted:
                with self._lock:
                    if my_run_id == self._run_id:
                        self._running = False
                return {"restored": True, "resumed": False, "reason": "superseded_or_stopped"}
        elif not self._save_state(expected_run_id=my_run_id):
            still_active_newer = False
            try:
                with file_lock(get_data_dir() / ".sniper_state.lock"):
                    sp = _sniper_state_path()
                    if sp.is_file():
                        disk = json.loads(sp.read_text(encoding="utf-8"))
                        if isinstance(disk, dict):
                            disk_uuid = str(disk.get("run_uuid") or "").strip()
                            disk_running = bool(disk.get("running", False))
                            if disk_running and (not disk_uuid or disk_uuid == restored_uuid):
                                still_active_newer = True
                                disk_att = max(0, int(disk.get("attempts") or 0))
                                with self._lock:
                                    if my_run_id == self._run_id and disk_att > self._attempts:
                                        self._attempts = disk_att
                                        prev_attempts = disk_att
                                        self._consecutive_429 = max(0, int(disk.get("consecutive_429") or 0))
                                        self._consecutive_zero_precondition = max(
                                            0, int(disk.get("consecutive_zero_precondition") or 0)
                                        )
                                        self._backoff_seconds = max(0, int(disk.get("backoff_seconds") or 0))
                                        if disk.get("last_attempt_started_at"):
                                            self._last_attempt_started_at = str(disk["last_attempt_started_at"])
                                        if isinstance(disk.get("logs"), list):
                                            self._logs = [
                                                r for r in disk["logs"]
                                                if isinstance(r, dict) and isinstance(r.get("message"), str)
                                            ][:MAX_SNIPER_LOGS]
                                        fresh_wait = _parse_resume_wait_dt(disk, clamped_interval)
                                        resume_wait_dt = fresh_wait
                                        self._next_attempt_at = (
                                            resume_wait_dt.isoformat() if resume_wait_dt else ""
                                        )
            except Exception:
                pass
            if not still_active_newer:
                with self._lock:
                    if my_run_id == self._run_id:
                        self._running = False
                return {"restored": True, "resumed": False, "reason": "superseded_or_stopped"}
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
                wd_preset,
                drv_preset,
                init_auto_stop,
                init_label,
                eff_off_peak_mode,
                True,
                resume_wait_dt,
            ),
            name=f"colabhub-sniper-{my_run_id}",
            daemon=True,
        ).start()
        return {"restored": True, "resumed": True, "attempts": prev_attempts}

    def set_detached_jobs(self, detached_jobs: Any) -> None:
        self._detached_jobs = detached_jobs

    def set_watchdog_manager(self, watchdog_manager: Any) -> None:
        self._watchdog = watchdog_manager

    def set_drive_mount_manager(self, drive_mount_manager: Any) -> None:
        self._drive_mount_manager = drive_mount_manager

    def set_ensure_daemon_fn(self, fn: Optional[Callable[[], Any]]) -> None:
        self._ensure_daemon_fn = fn

    def yield_to_primary(self) -> None:
        """Stop this worker cleanly WITHOUT clearing running=True in sniper_state.json (for daemon->MCP handoff)."""
        with self._lock:
            if not self._running:
                return
            self._yielding = True
            self._run_id += 1
            self._stop_event.set()
            self._running = False
            self._attempt_started_at = ""
            self._attempt_started_mono = 0.0

    def shutdown(self) -> None:
        """Graceful process exit: stop in-process thread WITHOUT clearing running=True on disk so daemon/reload resumes."""
        with self._lock:
            self._yielding = False
            self._run_id += 1
            self._stop_event.set()
            self._running = False
            self._attempt_started_at = ""
            self._attempt_started_mono = 0.0

    def _push_log(
        self,
        message: str,
        level: str = "info",
        *,
        hardware: str = "",
        hardwares: Optional[list[str]] = None,
        attempt: Optional[int] = None,
        account: str = "",
    ) -> None:
        safe_message = scrub_secrets(str(message or ""), use_cache_only=True)
        now_local = datetime.now().astimezone()
        ts = now_local.strftime("%H:%M:%S")
        date_str = now_local.strftime("%Y-%m-%d")
        with self._lock:
            eff_hws: list[str] = []
            if hardwares:
                eff_hws = [str(h) for h in hardwares if str(h).strip()]
            elif hardware:
                eff_hws = [str(hardware)]
            elif self._targets_queue:
                eff_hws = [str(t.get("accelerator") or "") for t in self._targets_queue if t.get("accelerator")]
            elif self._target and self._target.get("accelerator"):
                eff_hws = [str(self._target["accelerator"])]
            eff_acct = (account or self._account_label or "").strip()
            eff_attempt = attempt if attempt is not None else (self._attempts if self._attempts > 0 else None)
            primary_hw = eff_hws[0] if eff_hws else ""
            row: dict[str, Any] = {"time": ts, "date": date_str, "level": level, "message": safe_message}
            if primary_hw:
                row["hardware"] = primary_hw
            self._logs.insert(0, row)
            del self._logs[MAX_SNIPER_LOGS:]
        try:
            append_sniper_log(
                safe_message,
                level=level,
                mode="poll",
                hardware=hardware,
                hardwares=eff_hws or None,
                attempt=eff_attempt,
                account=eff_acct,
                ts_dt=now_local,
            )
        except Exception as exc:
            logger.debug("Skipping sniper_logs append: %s", exc)
        append_hub_log(level, "sniper", safe_message)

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
        off_peak_mode: str = "off",
        init_script: str = "",
        init_auto_stop: bool = False,
        init_label: str = "",
        max_runtime_minutes: Optional[int] = None,
        idle_stop_minutes: Optional[int] = None,
        spending_cap_cu: Optional[float] = None,
        keep_paths: str = "",
        keep_dest_dir: str = "",
        keep_local_dir: str = "",
        auto_mount_drive: bool = False,
        drive_mount_path: str = "/content/drive",
        drive_read_only: Optional[bool] = None,
        drive_account: str = "",
        drive_mode: str = "auto",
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
        eff_off_peak_mode = normalize_off_peak_mode(off_peak_mode)
        clean_init = (init_script or "").strip()
        clean_init_auto_stop = bool(init_auto_stop) and bool(clean_init)
        clean_init_label = (init_label or "").strip()
        wd_preset = self._build_watchdog_preset(
            max_runtime_minutes=max_runtime_minutes,
            idle_stop_minutes=idle_stop_minutes,
            spending_cap_cu=spending_cap_cu,
            keep_paths=keep_paths,
            keep_dest_dir=keep_dest_dir,
            keep_local_dir=keep_local_dir,
        )
        drv_preset = self._build_drive_preset(
            auto_mount_drive=bool(auto_mount_drive),
            drive_mount_path=drive_mount_path,
            drive_read_only=drive_read_only,
            drive_account=drive_account,
            drive_mode=drive_mode,
        )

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
            self._run_uuid = uuid.uuid4().hex
            self._run_started_at = time.time()
            my_stop = threading.Event()
            self._stop_event = my_stop
            self._yielding = False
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
            self._off_peak_mode = eff_off_peak_mode
            self._off_peak_sleeping = False
            self._init_script = clean_init
            self._init_auto_stop = clean_init_auto_stop
            self._init_label = clean_init_label
            self._watchdog_preset = dict(wd_preset)
            self._drive_preset = dict(drv_preset)
            self._target = {
                **primary,
                "session_name": (session_name or "").strip(),
                "fallback_chain": [t["accelerator"] for t in targets],
                "min_vram_gb": vram_floor,
            }
            self._interval = clamped_interval
            self._attempts = 0
            self._consecutive_429 = 0
            self._consecutive_zero_precondition = 0
            self._backoff_seconds = 0
            self._next_attempt_at = sched_dt.isoformat() if sched_dt else ""
            self._active_engine = ""
            self._attempt_started_at = ""
            self._attempt_started_mono = 0.0
            self._last_attempt_started_at = ""
            self._status_text = (
                f"已预约开抢（{sched_dt.astimezone().strftime('%H:%M:%S')}）：{chain_label}"
                if sched_dt
                else f"正在排队申请 {chain_label}（{'高内存' if primary['high_mem'] else '标准'}）"
            )
            self._last_error = ""
            self._acquired_runtime = None
            self._start_params = {
                "accelerator": primary["accelerator"],
                "high_mem": bool(primary["high_mem"]),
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
                "init_auto_stop": clean_init_auto_stop,
                "init_label": clean_init_label,
                "off_peak_mode": eff_off_peak_mode,
                "auto_mount_drive": bool(drv_preset.get("enabled", False)),
                "drive_mount_path": drv_preset.get("mount_path", "/content/drive"),
                "drive_read_only": drv_preset.get("read_only"),
                "drive_account": drv_preset.get("drive_account", ""),
                "drive_mode": drv_preset.get("mode", "auto"),
                **wd_preset,
            }

        extras: list[str] = []
        if len(targets) > 1:
            extras.append(f"回退队列 {chain_label}")
        if vram_floor > 0:
            extras.append(f"显存验收 ≥{vram_floor:g}GB")
        if sched_dt:
            extras.append(f"预约 {sched_dt.astimezone().strftime('%H:%M:%S')}")
        if eff_off_peak_mode == "adaptive":
            extras.append("智能错峰变频")
        elif eff_off_peak_mode == "offpeak_only":
            extras.append("仅错峰窗口抢")
        if drv_preset.get("enabled"):
            ro_note = "只读" if drv_preset.get("read_only") else ("默认权限" if drv_preset.get("read_only") is None else "读写")
            acct_note = f"/{drv_preset['drive_account']}" if drv_preset.get("drive_account") else ""
            extras.append(f"抢后自动挂 Drive({ro_note}{acct_note})")
        if wd_preset:
            wd_bits: list[str] = []
            if wd_preset.get("max_runtime_minutes"):
                wd_bits.append(f"定时{wd_preset['max_runtime_minutes']}m")
            if wd_preset.get("idle_stop_minutes"):
                wd_bits.append(f"闲置{wd_preset['idle_stop_minutes']}m")
            if wd_preset.get("spending_cap_cu"):
                wd_bits.append(f"上限{wd_preset['spending_cap_cu']}CU")
            extras.append(f"看门狗({','.join(wd_bits) or 'KeepPlan'})")
        if clean_init:
            extras.append("含抢后脱钩脚本" + ("(完结自停)" if clean_init_auto_stop else ""))
        extra_str = (" · " + " · ".join(extras)) if extras else ""
        self._push_log(
            f"启动排队抢卡：目标 {chain_label} · 账号 {acct_summary} · 间隔 {clamped_interval}s{extra_str}"
        )
        self._save_state(force=True)
        if self._ensure_daemon_fn is not None:
            threading.Thread(
                target=self._safe_ensure_daemon,
                name="colabhub-sniper-daemon-ensure",
                daemon=True,
            ).start()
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
                wd_preset,
                drv_preset,
                clean_init_auto_stop,
                clean_init_label,
                eff_off_peak_mode,
                False,
            ),
            name=f"colabhub-sniper-{my_run_id}",
            daemon=True,
        ).start()
        return {"ok": True, **self.get_status()}

    def _safe_ensure_daemon(self) -> None:
        if self._ensure_daemon_fn is None:
            return
        try:
            self._ensure_daemon_fn()
        except Exception as exc:
            logger.debug("Optional background daemon ensure skipped: %s", exc)

    def stop(self) -> dict[str, Any]:
        with self._lock:
            was_running = self._running
            self._yielding = False
            self._run_id += 1
            self._stop_event.set()
            self._running = False
            self._next_attempt_at = ""
            self._scheduled_start_at = ""
            self._off_peak_sleeping = False
            self._backoff_seconds = 0
            self._attempt_started_at = ""
            self._attempt_started_mono = 0.0
            if was_running:
                self._status_text = "已手动停止"
        if was_running:
            self._push_log("已停止当前排队抢卡任务")
        self._save_state(force=True)
        return {"ok": True, **self.get_status()}

    def _inspect_specs_and_vram(
        self,
        sess: Any,
        account_id: str,
        *,
        min_vram_gb: Optional[float] = None,
    ) -> tuple[Optional[dict[str, Any]], Optional[float]]:
        def _extract_vram(sp: Any) -> Optional[float]:
            if isinstance(sp, dict):
                val = sp.get("gpu_vram_total_gb")
                if isinstance(val, (int, float)) and val > 0:
                    return float(val)
            return None

        eff_min_vram = float(min_vram_gb) if min_vram_gb is not None else float(self._min_vram_gb)
        best_specs: Optional[dict[str, Any]] = None
        if hasattr(self._engine, "get_cached_specs"):
            try:
                sp = self._engine.get_cached_specs(sess.endpoint, account_id=account_id)
                if isinstance(sp, dict) and sp:
                    best_specs = dict(sp)
            except Exception:
                pass
        vram = _extract_vram(best_specs)
        if vram is not None:
            return best_specs, vram
        if hasattr(sess, "specs"):
            sp = getattr(sess, "specs", None)
            if isinstance(sp, dict) and sp:
                best_specs = dict(sp)
            vram = _extract_vram(sp)
            if vram is not None:
                return best_specs, vram
        if hasattr(self._engine, "probe_runtime_specs"):
            max_attempts = 3 if eff_min_vram > 0 else 1
            for attempt_idx in range(max_attempts):
                try:
                    insp = self._engine.probe_runtime_specs(
                        session=sess.endpoint, account=account_id
                    )
                    sp = insp.get("specs") if isinstance(insp, dict) else None
                    if isinstance(sp, dict) and sp:
                        best_specs = dict(sp)
                    vram = _extract_vram(sp)
                    if vram is not None:
                        return best_specs, vram
                except Exception:
                    pass
                if attempt_idx + 1 < max_attempts:
                    delay = float(self._vram_probe_retry_delay_sec)
                    if delay > 0:
                        self._sleep_fn(delay)
        return best_specs, None

    def _inspect_vram_gb(
        self,
        sess: Any,
        account_id: str,
        *,
        min_vram_gb: Optional[float] = None,
    ) -> Optional[float]:
        specs, vram = self._inspect_specs_and_vram(
            sess, account_id, min_vram_gb=min_vram_gb
        )
        ep = str(getattr(sess, "endpoint", "") or "").strip()
        self._last_inspected_specs_pair = (
            ep,
            dict(specs) if isinstance(specs, dict) and specs else None,
        )
        return vram

    def _run_post_acquire_pipeline(
        self,
        sess: Any,
        account_id: str,
        *,
        watchdog_preset: Optional[dict[str, Any]] = None,
        drive_preset: Optional[dict[str, Any]] = None,
        init_script: str = "",
        init_auto_stop: bool = False,
        init_label: str = "",
    ) -> dict[str, Any]:
        """Run turnkey post-acquire pipeline: 1) Auto-Mount Drive -> 2) Arm Watchdog -> 3) Start Detached Job."""
        meta: dict[str, Any] = {}
        drv = dict(drive_preset or {})
        wd = dict(watchdog_preset or {})
        mounted_ro = False

        # 1. Auto-Mount Google Drive (Zero-browser DriveFS / RO / cross-account) BEFORE training starts
        if drv.get("enabled") and self._drive_mount_manager is not None:
            try:
                dres = self._drive_mount_manager.start_mount(
                    session=sess.name or sess.endpoint,
                    mount_path=str(drv.get("mount_path") or "/content/drive"),
                    account=account_id,
                    mode=str(drv.get("mode") or "auto"),
                    read_only=drv.get("read_only"),
                    drive_account=str(drv.get("drive_account") or ""),
                )
                dstatus = str(dres.get("status") or "")
                if dstatus == "mounted":
                    mounted_ro = bool(dres.get("read_only", False))
                    meta["drive_mounted"] = str(dres.get("mount_path") or "/content/drive")
                    meta["drive_read_only"] = mounted_ro
                    meta["drive_account"] = str(dres.get("drive_account") or "")
                    self._push_log(
                        f"已为 {sess.name} 自动挂载 Google Drive：{meta['drive_mounted']}/MyDrive"
                        f"（{'只读 RO' if mounted_ro else '读写 RW'}）",
                        "info",
                    )
                else:
                    meta["drive_status"] = dstatus or "pending"
                    self._push_log(
                        f"抢后自动挂载 Drive 状态：{dstatus or '等待授权'}（{str(dres.get('message') or '')[:120]}）",
                        "warn",
                    )
            except Exception as drv_exc:
                safe_drv_err = scrub_secrets(str(drv_exc), use_cache_only=True)
                meta["drive_error"] = safe_drv_err[:180]
                self._push_log(f"抢后自动挂载 Drive 失败（实例已保留）：{safe_drv_err[:160]}", "warn")

        # 2. Deploy Cloud Watchdog & Cost Cap BEFORE running long scripts
        if wd and self._watchdog is not None:
            if mounted_ro and wd.get("keep_paths"):
                dest_dir = str(wd.get("keep_dest_dir") or "/content/drive/MyDrive/colabhub_keep")
                if dest_dir.startswith("/content/drive") and not wd.get("keep_local_dir"):
                    self._push_log(
                        "提醒：当前自动挂载的 Drive 为只读 (RO)，停前 Keep Plan 写入 /content/drive 可能失败，建议配置本机拉回目录 keep_local_dir",
                        "warn",
                    )
            try:
                self._watchdog.configure(
                    session=sess.endpoint,
                    account=account_id,
                    **wd,
                )
                meta["watchdog_applied"] = True
                self._push_log(f"已为 {sess.name} 自动部署云端看门狗与止损策略", "info")
            except Exception as wd_exc:
                safe_wd_err = scrub_secrets(str(wd_exc), use_cache_only=True)
                meta["watchdog_error"] = safe_wd_err[:180]
                self._push_log(f"自动部署看门狗失败（实例已保留）：{safe_wd_err[:160]}", "warn")

        # 3. Launch detached init / training job
        if init_script:
            meta.update(
                self._run_post_acquire_init(
                    init_script,
                    sess,
                    account_id,
                    auto_stop_on_complete=bool(init_auto_stop),
                    label=init_label or "sniper-init",
                )
            )
        return meta

    def _run_post_acquire_init(
        self,
        init_script: str,
        sess: Any,
        account_id: str,
        *,
        auto_stop_on_complete: bool = False,
        label: str = "sniper-init",
    ) -> dict[str, Any]:
        if not init_script:
            return {}
        try:
            if self._detached_jobs is not None:
                job = self._detached_jobs.start_job(
                    command=init_script,
                    label=label or "sniper-init",
                    session=sess.name,
                    auto_create=False,
                    auto_stop_on_complete=bool(auto_stop_on_complete),
                    account=account_id,
                )
                stop_hint = "（完结自动停机）" if auto_stop_on_complete else ""
                self._push_log(f"已自动启动抢后后台任务：{job['job_id']}{stop_hint}", "info")
                return {
                    "init_job_id": job["job_id"],
                    "init_status": "running",
                    "init_auto_stop": bool(auto_stop_on_complete),
                }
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
            safe_init_err = scrub_secrets(str(exc), use_cache_only=True)
            self._push_log(f"抢后初始化脚本启动失败：{safe_init_err[:160]}", "warn")
            return {"init_status": "error", "init_error": safe_init_err[:160]}
        return {}

    def _snapshot_assignments(self, account_id: str) -> tuple[Optional[set[str]], dict[str, str]]:
        """Return `(endpoint_set_or_none, endpoint_to_hw_map)` supporting both rich assignments and legacy endpoint sets."""
        raw: Any
        if self._list_assignments_fn is not None:
            raw = self._list_assignments_fn(account_id)
        elif self._list_endpoints_fn is not None:
            raw = self._list_endpoints_fn(account_id)
        else:
            raw = _default_list_assignments(account_id)
        if raw is None:
            return None, {}
        eps: set[str] = set()
        hw_map: dict[str, str] = {}
        if isinstance(raw, dict):
            for k, v in raw.items():
                ep = str(k or "").strip()
                if not ep:
                    continue
                eps.add(ep)
                if isinstance(v, str) and v.strip():
                    hw_map[ep] = hardware_label(v).upper()
                elif hasattr(v, "accelerator"):
                    acc = getattr(v, "accelerator", None)
                    acc_val = acc.value if hasattr(acc, "value") else str(acc or "NONE")
                    hw_map[ep] = hardware_label(acc_val).upper()
            return eps, hw_map
        if isinstance(raw, (list, tuple, set, frozenset)):
            for item in raw:
                if isinstance(item, str):
                    ep = item.strip()
                    if ep:
                        eps.add(ep)
                else:
                    ep = str(getattr(item, "endpoint", "") or "").strip()
                    if not ep:
                        continue
                    eps.add(ep)
                    acc = getattr(item, "accelerator", None)
                    if acc is not None:
                        acc_val = acc.value if hasattr(acc, "value") else str(acc or "NONE")
                        hw_map[ep] = hardware_label(acc_val).upper()
            return eps, hw_map
        return None, {}

    def _expand_id_set(self, raw_ids: set[str], account_id: str) -> set[str]:
        out: set[str] = set()
        aid = (account_id or "").strip() or None
        for item in raw_ids:
            clean = (item or "").strip()
            if not clean:
                continue
            out.add(clean)
            if clean.startswith("runtimes/"):
                stripped = clean.removeprefix("runtimes/").strip()
                if stripped:
                    out.add(stripped)
            else:
                rn = lookup_runtime_name(clean, account_id=aid)
                if rn:
                    out.add(rn)
                    stripped = rn.removeprefix("runtimes/").strip()
                    if stripped:
                        out.add(stripped)
            rev = lookup_endpoint_by_runtime_name(clean, account_id=aid)
            if rev:
                out.add(rev)
        return out

    def _get_managed_and_leased_endpoints(self, account_id: str) -> tuple[set[str], set[str]]:
        """Return `(managed_ids, leased_ids)` from StateStore and GpuLeaseManager with dual-key expansion."""
        managed_raw: set[str] = set()
        try:
            store_fn = getattr(self._engine, "_state_store", None)
            if callable(store_fn):
                store = store_fn(account_id)
                sessions = store.list() if hasattr(store, "list") else {}
                if isinstance(sessions, dict):
                    for s in sessions.values():
                        ep = str(getattr(s, "endpoint", "") or "").strip()
                        rn = str(getattr(s, "runtime_name", "") or "").strip()
                        if ep:
                            managed_raw.add(ep)
                        if rn:
                            managed_raw.add(rn)
        except Exception:
            pass

        leased_raw: set[str] = set()
        try:
            from gpu_leases import GpuLeaseManager

            leases = GpuLeaseManager().list_leases(account_id=account_id, filter_by_account=True)
            if isinstance(leases, dict):
                for lep, lentry in leases.items():
                    if lep:
                        leased_raw.add(str(lep).strip())
                    if isinstance(lentry, dict) and lentry.get("runtime_name"):
                        leased_raw.add(str(lentry["runtime_name"]).strip())
        except Exception:
            pass

        return (
            self._expand_id_set(managed_raw, account_id),
            self._expand_id_set(leased_raw, account_id),
        )

    def _try_acquire_once_with_meta(
        self,
        *,
        acct: dict[str, str],
        target: dict[str, Any],
        session_name: str,
        min_vram_gb: float,
    ) -> tuple[Optional[Any], Optional[float], Optional[Exception], bool, Optional[int]]:
        """Attempt one allocation with Anti-Duplicate Guard & Min VRAM Guard.

        Returns `(session_or_none, vram_gb, error_or_none, rejected_for_vram, active_count)`.
        """
        aid = acct["id"]
        hw_name = target["accelerator"]
        high_mem = bool(target["high_mem"])
        before_eps, _before_hw = self._snapshot_assignments(aid)
        active_count = len(before_eps) if before_eps is not None else None
        self._last_attempt_active_count = active_count

        sess = None
        recovered_via_reconcile = False
        pre_reconcile_managed: set[str] = set()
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
                after_eps, after_hw = self._snapshot_assignments(aid)
                if after_eps is not None:
                    pre_reconcile_managed, pre_reconcile_leased = self._get_managed_and_leased_endpoints(aid)
                    want_hw = hardware_label(hw_name).upper()
                    before_expanded = self._expand_id_set(before_eps, aid)
                    candidates: list[str] = []
                    for ep in sorted(after_eps - before_eps):
                        ep_ids = self._expand_id_set({ep}, aid)
                        if ep_ids & before_expanded:
                            continue
                        # (a) Skip endpoints already registered in StateStore
                        if ep_ids & pre_reconcile_managed:
                            continue
                        # (b) Skip endpoints actively leased in GpuLeaseManager
                        if ep_ids & pre_reconcile_leased:
                            continue
                        # (c) Skip endpoints whose hardware doesn't match target hw_name
                        if ep in after_hw and after_hw[ep] != want_hw:
                            continue
                        candidates.append(ep)

                    for adopted_ep in candidates:
                        try:
                            cand_sess, _ = self._engine.resolve_or_create_session(
                                session=adopted_ep, auto_create=False, account=aid
                            )
                        except Exception:
                            continue
                        cand_acc = getattr(cand_sess, "accelerator", None)
                        if cand_acc is not None:
                            cand_hw_val = cand_acc.value if hasattr(cand_acc, "value") else str(cand_acc)
                            cand_hw = hardware_label(cand_hw_val).upper()
                            if cand_hw and cand_hw != want_hw:
                                continue
                        cand_ep_ids = self._expand_id_set(
                            {str(getattr(cand_sess, "endpoint", "") or adopted_ep)}, aid
                        )
                        if (cand_ep_ids & pre_reconcile_managed) or (cand_ep_ids & pre_reconcile_leased):
                            continue
                        sess = cand_sess
                        recovered_via_reconcile = True
                        with self._lock:
                            self._anti_dup_recoveries += 1
                        self._push_log(
                            f"防重复开卡对账命中：超时请求已在云端分配 {adopted_ep}（账号 {acct['label']}），直接接管",
                            "warn",
                            hardware=hw_name,
                            account=acct["label"],
                        )
                        if min_vram_gb > 0 and hasattr(self._engine, "probe_runtime_specs"):
                            try:
                                self._engine.probe_runtime_specs(session=adopted_ep, account=aid)
                            except Exception:
                                pass
                        break
            if sess is None:
                return None, None, exc, False, active_count

        # Min VRAM Guard (e.g. reject A100 40GB when min_vram_gb=80)
        self._last_inspected_specs_pair = ("", None)
        vram_gb = self._inspect_vram_gb(sess, aid, min_vram_gb=min_vram_gb)
        if min_vram_gb > 0 and not vram_meets_minimum(vram_gb, min_vram_gb):
            with self._lock:
                self._vram_rejections += 1
            actual_str = f"{vram_gb:.1f} GB" if vram_gb is not None else "未知"
            # Never auto-stop a VM recovered via reconciliation if it is leased or was already managed
            stop_blocked = False
            if recovered_via_reconcile:
                _, leased_now = self._get_managed_and_leased_endpoints(aid)
                sess_ids = self._expand_id_set({str(getattr(sess, "endpoint", "") or "")}, aid)
                if (sess_ids & pre_reconcile_managed) or (sess_ids & leased_now):
                    stop_blocked = True
            if stop_blocked:
                self._push_log(
                    f"显存验收未通过：{hw_name} 实测 {actual_str} < 最低要求 {min_vram_gb:g} GB，但对账实例 {sess.endpoint} 已被托管或租用，已跳过自动释放",
                    "warn",
                    hardware=hw_name,
                    account=acct["label"],
                )
            else:
                stop_ok = False
                last_stop_exc: Optional[Exception] = None
                backoff_delays = self._vram_stop_backoff_sec
                for attempt_idx in range(3):
                    try:
                        self._engine.stop_runtime(sess.endpoint, account=aid)
                        stop_ok = True
                        break
                    except Exception as stop_exc:
                        last_stop_exc = stop_exc
                        if attempt_idx < 2:
                            delay = (
                                backoff_delays[attempt_idx]
                                if attempt_idx < len(backoff_delays)
                                else 2.0
                            )
                            if delay > 0:
                                self._sleep_fn(delay)
                if stop_ok:
                    self._push_log(
                        f"显存验收未通过：{hw_name} 实测 {actual_str} < 最低要求 {min_vram_gb:g} GB，自动释放 {sess.endpoint} 重抽",
                        "warn",
                        hardware=hw_name,
                        account=acct["label"],
                    )
                else:
                    safe_stop_err = scrub_secrets(
                        str(last_stop_exc or "unknown"), use_cache_only=True
                    )[:180]
                    halt_msg = (
                        f"显存验收未通过：{hw_name} 实测 {actual_str} < 最低要求 {min_vram_gb:g} GB，"
                        f"但连续 3 次自动释放实例 {sess.endpoint} 均失败（{safe_stop_err}）。"
                        "为防止重复开卡与计费泄漏，已立即中止抢卡队列，请手动停止该实例！"
                    )
                    return (
                        None,
                        vram_gb,
                        _VramStopFailedError(halt_msg, endpoint=sess.endpoint),
                        True,
                        active_count,
                    )
            return None, vram_gb, RuntimeError(f"显存不达标（{actual_str} < {min_vram_gb:g} GB）"), True, active_count

        return sess, vram_gb, None, False, active_count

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
        sess, vram_gb, exc, rejected_vram, _active_cnt = self._try_acquire_once_with_meta(
            acct=acct,
            target=target,
            session_name=session_name,
            min_vram_gb=min_vram_gb,
        )
        return sess, vram_gb, exc, rejected_vram

    def _should_yield(self) -> bool:
        if self._yield_when_fn is None:
            return False
        try:
            return bool(self._yield_when_fn())
        except Exception:
            return False

    def _wait_interruptible(self, stop_ev: threading.Event, seconds: float) -> str:
        """Wait up to `seconds`, returning 'stop', 'yield', or 'timeout'."""
        deadline = time.monotonic() + max(0.0, float(seconds))
        while True:
            if stop_ev.is_set():
                return "stop"
            if self._should_yield():
                return "yield"
            rem = deadline - time.monotonic()
            if rem <= 0:
                return "timeout"
            step = min(1.0, rem) if self._yield_when_fn is not None else min(5.0, rem)
            if stop_ev.wait(step):
                return "stop"

    def _record_and_persist_yield_failure(
        self,
        *,
        exc: Exception,
        hw_name: str,
        acct_label: str,
        active_cnt: Optional[int],
        attempt_no: int,
        attempt_elapsed: float,
        base_interval: int,
        eff_off_peak_mode: str,
        primary_hw: str,
        my_run_uuid: str,
    ) -> None:
        """Persist 429 / 0-active FAILED_PRECONDITION cooldown before releasing sniper_worker.lock on yield."""
        is_429 = _is_rate_limit_error(exc)
        ra = _extract_retry_after_seconds(exc) if is_429 else None
        is_zero_precond = (not is_429) and _is_precondition_error(exc) and active_cnt == 0
        if not is_429 and not is_zero_precond:
            return

        op_after = (
            evaluate_off_peak_window(
                primary_hw,
                base_interval=base_interval,
                off_peak_mode=eff_off_peak_mode,
            )
            if eff_off_peak_mode != "off"
            else None
        )
        effective_base = (
            int(op_after["effective_interval"]) if op_after is not None else base_interval
        )

        with self._lock:
            if my_run_uuid and self._run_uuid != my_run_uuid:
                return
            if is_429:
                self._consecutive_429 += 1
                self._consecutive_zero_precondition = 0
            else:
                self._consecutive_429 = 0
                self._consecutive_zero_precondition += 1
            wait_sec = compute_backoff_seconds(
                effective_base, self._consecutive_429, retry_after=ra
            )
            precond_wait = 0
            if self._consecutive_zero_precondition >= 2 and not is_429:
                precond_wait = compute_precondition_cooldown_seconds(
                    effective_base, self._consecutive_zero_precondition
                )
                if precond_wait > wait_sec:
                    wait_sec = precond_wait
            self._backoff_seconds = (
                wait_sec if (is_429 or ra or precond_wait > effective_base) else 0
            )
            next_dt = datetime.now(timezone.utc) + timedelta(seconds=wait_sec)
            self._next_attempt_at = next_dt.isoformat()
            clean_err = _format_sniper_attempt_error(exc, hw_name, active_count=active_cnt)
            err_item = f"[{hw_name}/{acct_label} · {attempt_elapsed:.1f}s] {clean_err}"
            self._last_error = scrub_secrets(err_item, use_cache_only=True)[:260]
            if is_429:
                self._status_text = f"第 {attempt_no} 轮未获分配（触发 429 退避至 {wait_sec}s，已移交冷却）"
            elif precond_wait > effective_base:
                self._status_text = f"第 {attempt_no} 轮未获分配（前置条件冷却 {wait_sec}s，已移交冷却）"
            else:
                self._status_text = f"第 {attempt_no} 轮未获分配（{wait_sec}s 后重试，已移交冷却）"

        self._push_log(
            f"让权移交前已持久化冷却状态（第 {attempt_no} 轮）：{err_item[:240]}（冷却 {wait_sec}s）",
            "warn",
            hardware=hw_name,
            attempt=attempt_no,
            account=acct_label,
        )
        self._save_state(
            preserve_running_on_yield=True,
            expected_run_uuid=my_run_uuid or None,
        )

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
        watchdog_preset: Optional[dict[str, Any]] = None,
        drive_preset: Optional[dict[str, Any]] = None,
        init_auto_stop: bool = False,
        init_label: str = "",
        off_peak_mode: str = "off",
        resumed: bool = False,
        resume_wait_dt: Optional[datetime] = None,
    ) -> None:
        with self._lock:
            my_run_uuid = self._run_uuid
            my_run_started_at = self._run_started_at
        proc_lock_fh: Any = None
        if self._use_process_lock:
            from daemon import release_sniper_lock, try_acquire_sniper_lock

            lock_deadline = time.monotonic() + SNIPER_LOCK_ACQUIRE_TIMEOUT_SEC
            while not stop_ev.is_set():
                if self._should_yield():
                    with self._lock:
                        if run_id == self._run_id:
                            self._running = False
                    return
                proc_lock_fh = try_acquire_sniper_lock()
                if proc_lock_fh is not None:
                    break
                if time.monotonic() >= lock_deadline:
                    should_save = False
                    with self._lock:
                        if run_id == self._run_id:
                            self._running = False
                            self._status_text = "等待另一进程移交抢卡锁超时"
                            should_save = True
                    if should_save:
                        self._save_state(expected_run_id=run_id)
                    return
                if stop_ev.wait(0.4):
                    return

            # Reconcile latest disk state after acquiring sniper_worker.lock for BOTH resumed and fresh runs
            if resumed:
                try:
                    fresh = None
                    with file_lock(get_data_dir() / ".sniper_state.lock"):
                        sp = _sniper_state_path()
                        if sp.is_file():
                            fresh = json.loads(sp.read_text(encoding="utf-8"))
                    if isinstance(fresh, dict):
                        with self._lock:
                            if run_id != self._run_id:
                                release_sniper_lock(proc_lock_fh)
                                return
                            disk_uuid = str(fresh.get("run_uuid") or "").strip()
                            if disk_uuid and self._run_uuid and disk_uuid != self._run_uuid:
                                self._running = False
                                release_sniper_lock(proc_lock_fh)
                                return
                            disk_attempts = max(0, int(fresh.get("attempts") or 0))
                            if disk_attempts >= self._attempts:
                                if disk_attempts > self._attempts:
                                    self._attempts = disk_attempts
                                    if isinstance(fresh.get("logs"), list):
                                        self._logs = [
                                            r for r in fresh["logs"]
                                            if isinstance(r, dict) and isinstance(r.get("message"), str)
                                        ][:MAX_SNIPER_LOGS]
                                    if isinstance(fresh.get("card_miss_streak"), dict):
                                        self._card_miss_streak = {
                                            str(k): int(v) for k, v in fresh["card_miss_streak"].items()
                                        }
                                    self._consecutive_429 = max(0, int(fresh.get("consecutive_429") or 0))
                                    self._consecutive_zero_precondition = max(
                                        0, int(fresh.get("consecutive_zero_precondition") or 0)
                                    )
                                    self._backoff_seconds = max(0, int(fresh.get("backoff_seconds") or 0))
                                    fresh_wait = _parse_resume_wait_dt(fresh, base_interval)
                                    resume_wait_dt = fresh_wait
                                    self._next_attempt_at = (
                                        resume_wait_dt.isoformat() if resume_wait_dt else ""
                                    )
                                else:
                                    self._consecutive_429 = max(
                                        self._consecutive_429, int(fresh.get("consecutive_429") or 0)
                                    )
                                    self._consecutive_zero_precondition = max(
                                        self._consecutive_zero_precondition,
                                        int(fresh.get("consecutive_zero_precondition") or 0),
                                    )
                                    self._backoff_seconds = max(
                                        self._backoff_seconds, int(fresh.get("backoff_seconds") or 0)
                                    )
                                    fresh_wait = _parse_resume_wait_dt(fresh, base_interval)
                                    if fresh_wait is not None and (
                                        resume_wait_dt is None or fresh_wait > resume_wait_dt
                                    ):
                                        resume_wait_dt = fresh_wait
                                        self._next_attempt_at = resume_wait_dt.isoformat()
                                if fresh.get("last_attempt_started_at"):
                                    self._last_attempt_started_at = str(fresh["last_attempt_started_at"])
                            if not fresh.get("running"):
                                self._running = False
                                self._status_text = str(fresh.get("status_text") or self._status_text)
                                if isinstance(fresh.get("acquired_runtime"), dict):
                                    self._acquired_runtime = dict(fresh["acquired_runtime"])
                                release_sniper_lock(proc_lock_fh)
                                return
                except Exception:
                    pass
            else:
                try:
                    fresh = None
                    with file_lock(get_data_dir() / ".sniper_state.lock"):
                        sp = _sniper_state_path()
                        if sp.is_file():
                            fresh = json.loads(sp.read_text(encoding="utf-8"))
                    if isinstance(fresh, dict):
                        reclaim_disk = False
                        should_abort = False
                        abort_log = ""
                        with self._lock:
                            if run_id != self._run_id or stop_ev.is_set():
                                release_sniper_lock(proc_lock_fh)
                                return
                            disk_uuid = str(fresh.get("run_uuid") or "").strip()
                            disk_running = bool(fresh.get("running", False))
                            disk_acq = (
                                dict(fresh["acquired_runtime"])
                                if isinstance(fresh.get("acquired_runtime"), dict)
                                else None
                            )
                            disk_started_at = float(
                                fresh.get("started_at") or fresh.get("updated_at") or 0.0
                            )
                            if disk_uuid and my_run_uuid and disk_uuid == my_run_uuid:
                                if not disk_running:
                                    self._running = False
                                    self._status_text = str(
                                        fresh.get("status_text") or self._status_text
                                    )
                                    if disk_acq is not None:
                                        self._acquired_runtime = disk_acq
                                    should_abort = True
                            elif disk_uuid and my_run_uuid and disk_uuid != my_run_uuid:
                                if disk_running and disk_started_at >= my_run_started_at:
                                    self._running = False
                                    self._status_text = "已被更新的抢卡队列接替"
                                    should_abort = True
                                elif (not disk_running) and disk_acq is not None:
                                    acq_hw = str(disk_acq.get("hardware") or "").strip().upper()
                                    acq_aid = str(disk_acq.get("account_id") or "").strip()
                                    want_hws = {
                                        str(t.get("accelerator") or "").strip().upper()
                                        for t in targets
                                    }
                                    want_aids = {
                                        str(a.get("id") or "").strip() for a in acct_pool
                                    }
                                    acq_vram = disk_acq.get("vram_gb")
                                    vram_ok = vram_meets_minimum(
                                        float(acq_vram)
                                        if isinstance(acq_vram, (int, float))
                                        else None,
                                        min_vram_gb,
                                    )
                                    if (
                                        (not want_hws or acq_hw in want_hws)
                                        and (not want_aids or not acq_aid or acq_aid in want_aids)
                                        and vram_ok
                                    ):
                                        self._running = False
                                        self._acquired_runtime = disk_acq
                                        self._status_text = str(
                                            fresh.get("status_text")
                                            or f"上一轮在途抢卡已成功分配 {acq_hw} ({disk_acq.get('session') or disk_acq.get('endpoint')})，已自动停止防重复开卡"
                                        )
                                        abort_log = (
                                            f"检测到上一轮在途抢卡刚刚成功获取目标实例 {acq_hw} "
                                            f"({disk_acq.get('session') or disk_acq.get('endpoint')})，"
                                            "为防止重复开卡已自动终止本次重复排队"
                                        )
                                        should_abort = True
                                    else:
                                        reclaim_disk = True
                                else:
                                    reclaim_disk = True
                        if should_abort:
                            if abort_log:
                                self._push_log(abort_log, "info")
                            release_sniper_lock(proc_lock_fh)
                            return
                        if reclaim_disk:
                            self._save_state(force=True, expected_run_id=run_id)
                except Exception:
                    pass

        try:
            # 1. Scheduled start wait (if configured)
            if sched_dt is not None:
                last_heartbeat_save = time.monotonic()
                while not stop_ev.is_set():
                    rem = (sched_dt - datetime.now(timezone.utc)).total_seconds()
                    if rem <= 0:
                        break
                    w = self._wait_interruptible(stop_ev, min(5.0, rem))
                    if w == "stop":
                        return
                    if w == "yield":
                        self._save_state(expected_run_id=run_id)
                        with self._lock:
                            if run_id == self._run_id:
                                self._running = False
                        return
                    if (time.monotonic() - last_heartbeat_save) >= 1800.0:
                        last_heartbeat_save = time.monotonic()
                        self._save_state(expected_run_id=run_id)
                with self._lock:
                    if run_id != self._run_id:
                        return
                    self._scheduled_start_at = ""
                self._push_log("已到达预约时间，正式开始排队抢卡", "info")

            # 1b. Carry-over cooldown wait on reload / daemon handoff (prevents resetting backoff to 30s)
            if resumed and resume_wait_dt is not None:
                rem_cd = (resume_wait_dt - datetime.now(timezone.utc)).total_seconds()
                if rem_cd > 1.0:
                    with self._lock:
                        if run_id != self._run_id:
                            return
                        self._next_attempt_at = resume_wait_dt.isoformat()
                        self._status_text = (
                            f"继承冷却等待中（剩余 {int(round(rem_cd))}s · 接续第 {self._attempts + 1} 轮）"
                        )
                    w = self._wait_interruptible(stop_ev, rem_cd)
                    if w == "stop":
                        return
                    if w == "yield":
                        self._save_state(expected_run_id=run_id)
                        with self._lock:
                            if run_id == self._run_id:
                                self._running = False
                        return

            eff_off_peak_mode = normalize_off_peak_mode(off_peak_mode)
            primary_hw = targets[0]["accelerator"] if targets else ""
            last_phase = ""
            known_ineligible_keys: set[str] = set()

            # 2. Main priority-queue & multi-account polling loop
            while not stop_ev.is_set():
                if self._should_yield():
                    self._save_state(expected_run_id=run_id)
                    with self._lock:
                        if run_id == self._run_id:
                            self._running = False
                    return

                # 2a. Off-Peak strict sleep gate (offpeak_only sleeps during EU/US workday peak)
                if eff_off_peak_mode == "offpeak_only":
                    op_now = evaluate_off_peak_window(
                        primary_hw,
                        base_interval=base_interval,
                        off_peak_mode=eff_off_peak_mode,
                    )
                    if op_now["is_peak"]:
                        wake_sec = max(15, int(op_now["seconds_to_offpeak"] or 60))
                        with self._lock:
                            if run_id != self._run_id:
                                return
                            was_sleeping = self._off_peak_sleeping
                            self._off_peak_sleeping = True
                            self._next_attempt_at = op_now["next_offpeak_at"]
                            self._status_text = (
                                f"错峰休眠中（{op_now['label_zh']} · 将于 {op_now['next_offpeak_local']} 自动开抢）"
                            )
                        if not was_sleeping:
                            self._push_log(
                                f"当前处于{op_now['label_zh']}，「仅错峰窗口抢」已自动休眠，将于 {op_now['next_offpeak_local']} 进入错峰后自动唤醒开抢",
                                "info",
                            )
                        self._save_state(expected_run_id=run_id)
                        w = self._wait_interruptible(stop_ev, min(1800.0, float(wake_sec)))
                        if w == "stop":
                            return
                        if w == "yield":
                            self._save_state(expected_run_id=run_id)
                            with self._lock:
                                if run_id == self._run_id:
                                    self._running = False
                            return
                        continue
                    else:
                        with self._lock:
                            was_sleeping = self._off_peak_sleeping
                            self._off_peak_sleeping = False
                        if was_sleeping:
                            self._push_log(
                                f"已进入{op_now['label_zh']}，错峰自动唤醒并开始抢卡（{op_now['effective_interval']}s 间隔）",
                                "info",
                            )

                with self._lock:
                    if run_id != self._run_id:
                        return
                    self._attempts += 1
                    attempt_no = self._attempts
                    self._next_attempt_at = ""

                round_errors: list[str] = []
                round_failures: list[tuple[str, str, str]] = []
                saw_429 = False
                saw_zero_active_precondition = False
                max_retry_after: Optional[int] = None
                rate_limited_accounts: set[str] = set()
                abort_round = False
                hot_pool_on = bool(collect_preferences(load_settings()).get("hot_pool_focus", True))
                round_throttled: list[str] = []
                round_ineligible: list[str] = []
                attempted_this_round = 0

                eligible_targets = [
                    t
                    for t in targets
                    if f"{t['accelerator']}:{'hm' if t['high_mem'] else 'std'}" not in known_ineligible_keys
                ]
                active_targets_count = len(eligible_targets) if eligible_targets else len(targets)
                with self._lock:
                    any_warm = any(
                        int(
                            self._card_miss_streak.get(
                                f"{t['accelerator']}:{'hm' if t['high_mem'] else 'std'}", 0
                            )
                        )
                        < COLD_STREAK_THRESHOLD
                        for t in eligible_targets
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
                        active_targets_count,
                        hot_pool_focus=hot_pool_on,
                        any_warm_target=any_warm,
                    ):
                        round_throttled.append(hw_name)
                        continue

                    target_attempted = False
                    target_ineligible_count = 0
                    for acct in acct_pool:
                        if stop_ev.is_set():
                            return
                        if self._should_yield():
                            self._save_state(expected_run_id=run_id)
                            with self._lock:
                                if run_id == self._run_id:
                                    self._running = False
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
                                    target_ineligible_count += 1
                                    continue
                        except Exception:
                            pass

                        known_ineligible_keys.discard(hw_key)
                        target_attempted = True
                        attempted_this_round += 1
                        attempt_t0 = time.monotonic()
                        attempt_iso = datetime.now(timezone.utc).isoformat()
                        with self._lock:
                            if run_id != self._run_id or stop_ev.is_set():
                                return
                            self._active_engine = engine_label
                            self._attempt_started_mono = attempt_t0
                            self._attempt_started_at = attempt_iso
                            self._last_attempt_started_at = attempt_iso
                            self._status_text = (
                                f"第 {attempt_no} 轮：正在经 {engine_label} 申请 {hw_name}（{acct['label']}）…"
                            )
                        self._save_state(expected_run_id=run_id)
                        self._push_log(
                            f"第 {attempt_no} 轮开始：经 {engine_label} 申请 {hw_name}（{acct['label']}）…",
                            "info",
                            hardware=hw_name,
                            attempt=attempt_no,
                            account=acct["label"],
                        )

                        sess, vram_gb, exc, rejected_vram, active_cnt = self._try_acquire_once_with_meta(
                            acct=acct,
                            target=target,
                            session_name=session_name,
                            min_vram_gb=min_vram_gb,
                        )
                        attempt_elapsed = round(max(0.0, time.monotonic() - attempt_t0), 1)
                        # If releasing a low-VRAM rejected GPU failed across all retries, ALWAYS halt
                        # and alert (even under concurrent yield/stop) to prevent leaking & double-allocating.
                        if isinstance(exc, _VramStopFailedError):
                            halt_msg = str(exc)
                            with self._lock:
                                self._stop_event.set()
                                self._running = False
                                self._next_attempt_at = ""
                                self._backoff_seconds = 0
                                self._attempt_started_mono = 0.0
                                self._attempt_started_at = ""
                                self._last_error = scrub_secrets(halt_msg, use_cache_only=True)[:260]
                                self._status_text = (
                                    f"已自动停止：释放低显存实例 {exc.endpoint} 失败，请手动停机防扣费"
                                )
                            self._push_log(
                                halt_msg,
                                "error",
                                hardware=hw_name,
                                attempt=attempt_no,
                                account=acct["label"],
                            )
                            self._save_state(force=True)
                            self._notify_fn(
                                "ColabHub 告警：低显存 GPU 释放失败，已停止抢卡",
                                halt_msg[:180],
                            )
                            return

                        # Guard stale/stopped worker ONLY when no live billing runtime was allocated.
                        # If a live GPU `sess` was just acquired while stop()/yield_to_primary()/shutdown() ran,
                        # we MUST still arm Watchdog/Drive/init, notify the user, and persist running=False +
                        # acquired_runtime BEFORE releasing sniper_worker.lock so it is never leaked or double-allocated.
                        stopped_early = False
                        yielding_on_fail = False
                        with self._lock:
                            if sess is None and (run_id != self._run_id or stop_ev.is_set()):
                                stopped_early = True
                                yielding_on_fail = bool(self._yielding) and (
                                    not my_run_uuid or self._run_uuid == my_run_uuid
                                )
                            elif sess is None and self._should_yield():
                                stopped_early = True
                                yielding_on_fail = True
                            if run_id == self._run_id:
                                self._attempt_started_mono = 0.0
                                self._attempt_started_at = ""
                        if stopped_early:
                            if yielding_on_fail and exc is not None:
                                self._record_and_persist_yield_failure(
                                    exc=exc,
                                    hw_name=hw_name,
                                    acct_label=acct["label"],
                                    active_cnt=active_cnt,
                                    attempt_no=attempt_no,
                                    attempt_elapsed=attempt_elapsed,
                                    base_interval=base_interval,
                                    eff_off_peak_mode=eff_off_peak_mode,
                                    primary_hw=primary_hw,
                                    my_run_uuid=my_run_uuid,
                                )
                            with self._lock:
                                if run_id == self._run_id:
                                    self._running = False
                            return
                        record_sniper_outcome(hw_name, hit=(sess is not None), source="api")
                        if sess is not None:
                            with self._lock:
                                self._card_miss_streak[hw_key] = 0
                            post_meta = self._run_post_acquire_pipeline(
                                sess,
                                acct["id"],
                                watchdog_preset=watchdog_preset,
                                drive_preset=drive_preset,
                                init_script=init_script,
                                init_auto_stop=init_auto_stop,
                                init_label=init_label,
                            )
                            acq_specs: Optional[dict[str, Any]] = None
                            insp_ep, insp_sp = self._last_inspected_specs_pair
                            if (
                                insp_ep == str(getattr(sess, "endpoint", "") or "").strip()
                                and isinstance(insp_sp, dict)
                                and insp_sp
                            ):
                                acq_specs = dict(insp_sp)
                            elif hasattr(self._engine, "get_cached_specs"):
                                try:
                                    sp = self._engine.get_cached_specs(
                                        sess.endpoint, account_id=acct["id"]
                                    )
                                    if isinstance(sp, dict) and sp:
                                        acq_specs = dict(sp)
                                except Exception:
                                    pass
                            if acq_specs is None:
                                sp_attr = getattr(sess, "specs", None)
                                if isinstance(sp_attr, dict) and sp_attr:
                                    acq_specs = dict(sp_attr)
                            shape_lbl = shape_display_label(sess.machine_shape)
                            acquired = {
                                "session": sess.name,
                                "endpoint": sess.endpoint,
                                "hardware": hardware_label(sess.accelerator),
                                "shape": shape_lbl,
                                "high_mem": shape_lbl == "High-RAM",
                                "account_id": acct["id"],
                                "account_label": acct["label"],
                                "vram_gb": round(vram_gb, 1) if vram_gb is not None else None,
                                **({"specs": acq_specs} if acq_specs else {}),
                                "web_url": build_colab_web_url(sess.endpoint),
                                "acquired_at": datetime.now(timezone.utc).isoformat(),
                                **post_meta,
                            }
                            vram_note = f" · 显存 {vram_gb:.1f} GB" if vram_gb is not None else ""
                            self._push_log(
                                f"成功抢到算力：{acquired['hardware']} / {acquired['shape']}{vram_note} -> {sess.name} ({acct['label']})",
                                "success",
                                hardware=acquired["hardware"],
                                attempt=attempt_no,
                                account=acct["label"],
                            )
                            self._notify_fn(
                                "ColabHub 抢卡成功",
                                f"已成功分配 {acquired['hardware']}{vram_note} ({sess.name})，可直接连接使用！",
                            )
                            with self._lock:
                                self._stop_event.set()
                                self._consecutive_429 = 0
                                self._consecutive_zero_precondition = 0
                                self._backoff_seconds = 0
                                self._next_attempt_at = ""
                                self._attempt_started_mono = 0.0
                                self._attempt_started_at = ""
                                self._last_error = ""
                                self._acquired_runtime = acquired
                                self._status_text = f"已抢到 {acquired['hardware']}{vram_note} ({sess.name})！"
                                self._running = False
                            self._save_state(force=True)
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
                            elif _is_precondition_error(exc) and active_cnt == 0:
                                saw_zero_active_precondition = True
                            tag = f"{hw_name}/{acct['label']}"
                            clean_err = _format_sniper_attempt_error(
                                exc, hw_name, active_count=active_cnt
                            )
                            err_item = f"[{tag} · {attempt_elapsed:.1f}s] {clean_err}"
                            round_errors.append(err_item)
                            round_failures.append((hw_name, acct["label"], err_item))
                            if rejected_vram:
                                abort_round = True
                                break

                    if not target_attempted and target_ineligible_count >= len(acct_pool) and len(acct_pool) > 0:
                        known_ineligible_keys.add(hw_key)
                    if target_attempted:
                        with self._lock:
                            if run_id != self._run_id or stop_ev.is_set():
                                return
                            self._card_miss_streak[hw_key] = int(self._card_miss_streak.get(hw_key, 0)) + 1

                with self._lock:
                    if run_id != self._run_id or stop_ev.is_set():
                        return
                    self._throttled_cards = round_throttled
                    self._ineligible_skipped = round_ineligible

                if attempted_this_round == 0 and round_ineligible and not round_throttled:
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
                        self._last_error = scrub_secrets(err_summary, use_cache_only=True)[:260]
                        self._status_text = f"已自动停止：目标规格均无分配资格（{inelig_list}）"
                    self._push_log(err_summary, "warn")
                    self._save_state(expected_run_id=run_id)
                    self._notify_fn("ColabHub 抢卡已停止（无规格资格）", err_summary[:180])
                    return

                err_summary = "; ".join(round_errors[:2]) or "未获得分配"
                op_after = (
                    evaluate_off_peak_window(
                        primary_hw,
                        base_interval=base_interval,
                        off_peak_mode=eff_off_peak_mode,
                    )
                    if eff_off_peak_mode != "off"
                    else None
                )
                effective_base = (
                    int(op_after["effective_interval"])
                    if op_after is not None
                    else base_interval
                )
                phase_log_msg = ""
                if op_after is not None and op_after["phase"] != last_phase:
                    last_phase = op_after["phase"]
                    if eff_off_peak_mode == "adaptive":
                        if op_after["phase"] == "prime_offpeak":
                            phase_log_msg = f"错峰变频：进入{op_after['label_zh']}，轮询提速至 {effective_base}s"
                        elif op_after["phase"] == "peak":
                            phase_log_msg = f"错峰变频：当前处于{op_after['label_zh']}，自动降频至 {effective_base}s 省配额（低谷 {op_after['next_offpeak_local']} 恢复提速）"
                        else:
                            phase_log_msg = f"错峰变频：进入{op_after['label_zh']}，采用标准 {effective_base}s 轮询"

                precondition_cooldown_note = ""
                with self._lock:
                    if run_id != self._run_id:
                        return
                    if saw_429:
                        self._consecutive_429 += 1
                    else:
                        self._consecutive_429 = 0
                    if saw_zero_active_precondition and not saw_429:
                        self._consecutive_zero_precondition += 1
                    else:
                        self._consecutive_zero_precondition = 0
                    wait_sec = compute_backoff_seconds(
                        effective_base, self._consecutive_429, retry_after=max_retry_after
                    )
                    precond_wait = 0
                    if self._consecutive_zero_precondition >= 2 and not saw_429:
                        precond_wait = compute_precondition_cooldown_seconds(
                            effective_base, self._consecutive_zero_precondition
                        )
                        if precond_wait > wait_sec:
                            wait_sec = precond_wait
                            precondition_cooldown_note = (
                                f"连续 {self._consecutive_zero_precondition} 轮在 0 台活跃实例下触发 Google 前置条件拦截（FAILED_PRECONDITION），"
                                f"自动延长冷却至 {_format_cooldown_human(wait_sec)}（避免续期动态冷却；也可检查 Colab 网页端「管理会话」）"
                            )
                    self._backoff_seconds = (
                        wait_sec if (saw_429 or max_retry_after or precond_wait > effective_base) else 0
                    )
                    next_dt = datetime.now(timezone.utc) + timedelta(seconds=wait_sec)
                    self._next_attempt_at = next_dt.isoformat()
                    self._last_error = scrub_secrets(err_summary, use_cache_only=True)[:260]
                    phase_tag = (
                        f" · {op_after['label_zh']}"
                        if (op_after is not None and eff_off_peak_mode != "off")
                        else ""
                    )
                    if saw_429:
                        backoff_hint = f"（触发 429 退避至 {wait_sec}s）"
                    elif precond_wait > effective_base:
                        backoff_hint = f"（前置条件冷却 {wait_sec}s）"
                    else:
                        backoff_hint = f"（{wait_sec}s 后重试{phase_tag}）"
                    self._status_text = f"第 {attempt_no} 轮未获分配 {backoff_hint}"

                if phase_log_msg:
                    self._push_log(phase_log_msg, "info", attempt=attempt_no)
                if precondition_cooldown_note:
                    self._push_log(precondition_cooldown_note, "warn", hardware=primary_hw, attempt=attempt_no)
                if len(round_failures) > 1:
                    # Archive every chip/account failure in multi-target rounds so no chip log is truncated
                    for fail_hw, fail_acct, fail_detail in round_failures:
                        self._push_log(
                            f"第 {attempt_no} 轮未获分配{(' [429退避 ' + str(wait_sec) + 's]') if saw_429 else ''}：{fail_detail}",
                            "warn" if (saw_429 or saw_zero_active_precondition) else "info",
                            hardware=fail_hw,
                            attempt=attempt_no,
                            account=fail_acct,
                        )
                else:
                    single_hw = round_failures[0][0] if round_failures else primary_hw
                    single_acct = round_failures[0][1] if round_failures else ""
                    self._push_log(
                        f"第 {attempt_no} 轮未获分配{(' [429退避 ' + str(wait_sec) + 's]') if saw_429 else ''}：{err_summary[:280]}",
                        "warn" if (saw_429 or saw_zero_active_precondition) else "info",
                        hardware=single_hw,
                        attempt=attempt_no,
                        account=single_acct,
                    )
                self._save_state(expected_run_id=run_id)
                w = self._wait_interruptible(stop_ev, float(wait_sec))
                if w == "stop":
                    return
                if w == "yield":
                    self._save_state(expected_run_id=run_id)
                    with self._lock:
                        if run_id == self._run_id:
                            self._running = False
                    return
        finally:
            if proc_lock_fh is not None:
                try:
                    from daemon import release_sniper_lock

                    release_sniper_lock(proc_lock_fh)
                except Exception:
                    pass

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            elapsed_sec = (
                round(max(0.0, time.monotonic() - self._attempt_started_mono), 1)
                if (self._running and self._attempt_started_mono > 0)
                else None
            )
            primary_hw = (
                str((self._target or {}).get("accelerator") or "")
                or (str(self._targets_queue[0]["accelerator"]) if self._targets_queue else "")
            )
            hm = get_heatmap_summary()
            op_win = evaluate_off_peak_window(
                primary_hw,
                base_interval=self._interval,
                off_peak_mode=self._off_peak_mode,
                heatmap_summary=hm,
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
                "off_peak_mode": self._off_peak_mode,
                "off_peak_sleeping": self._off_peak_sleeping,
                "off_peak_window": op_win,
                "has_init_script": bool(self._init_script),
                "init_auto_stop": bool(self._init_auto_stop),
                "init_label": self._init_label,
                "watchdog_preset": dict(self._watchdog_preset),
                "drive_preset": dict(self._drive_preset),
                "interval": self._interval,
                "attempts": self._attempts,
                "consecutive_429": self._consecutive_429,
                "consecutive_zero_precondition": self._consecutive_zero_precondition,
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
                "heatmap": hm,
                "log_archive": get_sniper_log_summary(),
                "logs": list(self._logs),
            }
