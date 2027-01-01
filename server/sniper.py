"""15-300s background GPU/TPU/CPU auto-queue sniper with automatic 429/Retry-After backoff.

Runs independently inside the MCP server process even when the MCP App UI is closed:
- Supports targeting any connected Keychain account (or active account).
- Polls at 15-300s intervals; backs off automatically on HTTP 429 / Retry-After / capacity exhaustion.
- Upon acquisition, warms up the kernel, probes hardware/region telemetry, persists the session,
  emits an optional native macOS notification, and stops cleanly.
"""

from __future__ import annotations

import logging
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from colab_cli.client import shape_display_label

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
    get_active_account_id,
    load_settings,
    resolve_account_id,
    update_settings,
)

logger = logging.getLogger("colabhub.sniper")

MAX_SNIPER_LOGS = 40


def _extract_retry_after_seconds(exc: Exception) -> Optional[int]:
    resp = getattr(exc, "response", None)
    if resp is not None:
        hdrs = getattr(resp, "headers", None) or {}
        ra = hdrs.get("Retry-After") or hdrs.get("retry-after")
        if ra and str(ra).strip().isdigit():
            return int(str(ra).strip())
    msg = str(exc or "")
    m = re.search(r"retry[- ]after[:=\s]+(\d+)", msg, flags=re.I)
    if m:
        return int(m.group(1))
    return None


def _is_rate_limit_error(exc: Exception) -> bool:
    resp = getattr(exc, "response", None)
    if resp is not None and getattr(resp, "status_code", None) == 429:
        return True
    msg = str(exc or "").lower()
    return "429" in msg or "rate limit" in msg or "too many requests" in msg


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


def _send_macos_notification(title: str, body: str) -> None:
    if sys.platform != "darwin":
        return
    try:
        safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
        safe_body = body.replace("\\", "\\\\").replace('"', '\\"')
        subprocess.Popen(
            [
                "osascript",
                "-e",
                f'display notification "{safe_body}" with title "{safe_title}" sound name "Glass"',
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


class SniperQueueManager:
    """Background GPU/TPU/CPU sniper queue synchronized between MCP tools and MCP App UI."""

    def __init__(
        self,
        engine: Any,
        *,
        on_acquired: Optional[Callable[[dict[str, Any]], None]] = None,
        notify_fn: Callable[[str, str], None] = _send_macos_notification,
    ) -> None:
        self._engine = engine
        self._on_acquired = on_acquired
        self._notify_fn = notify_fn
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._run_id = 0
        self._running = False
        self._account_id = ""
        self._account_label = ""
        self._target: Optional[dict[str, Any]] = None
        self._interval = 30
        self._attempts = 0
        self._consecutive_429 = 0
        self._backoff_seconds = 0
        self._next_attempt_at = ""
        self._status_text = "空闲"
        self._last_error = ""
        self._acquired_runtime: Optional[dict[str, Any]] = None
        self._logs: list[dict[str, Any]] = []

    def _push_log(self, message: str, level: str = "info") -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        with self._lock:
            self._logs.insert(0, {"time": ts, "level": level, "message": message})
            del self._logs[MAX_SNIPER_LOGS:]
        append_hub_log(level, "sniper", message)

    def start(
        self,
        *,
        accelerator: str,
        high_mem: bool = False,
        interval: int = 30,
        account: str = "",
        session_name: str = "",
    ) -> dict[str, Any]:
        variant, accel, shape = resolve_hardware(accelerator, high_mem=high_mem)
        hw_name = hardware_label(accel.value)
        effective_hm = bool(high_mem) and accel in HIGH_MEM_SUPPORTED_ACCELERATORS
        clamped_interval = max(
            MIN_SNIPER_INTERVAL_SEC, min(MAX_SNIPER_INTERVAL_SEC, int(interval or 30))
        )

        settings = load_settings()
        target_aid = resolve_account_id(settings, account, strict=bool(account.strip()))
        if not target_aid:
            target_aid = get_active_account_id(settings)
        if not target_aid:
            raise ValueError("尚未登录 Google Colab 账号，请先授权后再启动抢卡队列")
        acct_entry = (settings.get("accounts") or {}).get(target_aid) or {}
        acct_label = str(acct_entry.get("label") or acct_entry.get("email") or target_aid)

        def _persist_prefs(s: dict[str, Any]) -> None:
            s["sniper_accelerator"] = hw_name
            s["sniper_high_mem"] = effective_hm
            s["sniper_interval_sec"] = clamped_interval

        try:
            update_settings(_persist_prefs)
        except OSError:
            pass

        with self._lock:
            self._stop_event.set()
            self._run_id += 1
            my_run_id = self._run_id
            my_stop = threading.Event()
            self._stop_event = my_stop
            self._running = True
            self._account_id = target_aid
            self._account_label = acct_label
            self._target = {
                "accelerator": hw_name,
                "variant": variant.value,
                "high_mem": effective_hm,
                "shape": "High-RAM" if effective_hm else "Standard",
                "session_name": (session_name or "").strip(),
            }
            self._interval = clamped_interval
            self._attempts = 0
            self._consecutive_429 = 0
            self._backoff_seconds = 0
            self._next_attempt_at = ""
            self._status_text = f"正在排队申请 {hw_name}（{'高内存' if effective_hm else '标准'}）"
            self._last_error = ""
            self._acquired_runtime = None

        self._push_log(
            f"启动排队抢卡：目标 {hw_name} ({'High-RAM' if effective_hm else 'Standard'}) · 账号 {acct_label} · 间隔 {clamped_interval}s"
        )
        threading.Thread(
            target=self._worker,
            args=(my_run_id, my_stop, target_aid, hw_name, effective_hm, clamped_interval, session_name),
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
            self._backoff_seconds = 0
            if was_running:
                self._status_text = "已手动停止"
        if was_running:
            self._push_log("已停止当前排队抢卡任务")
        return {"ok": True, **self.get_status()}

    def _worker(
        self,
        run_id: int,
        stop_ev: threading.Event,
        account_id: str,
        hw_name: str,
        high_mem: bool,
        base_interval: int,
        session_name: str,
    ) -> None:
        while not stop_ev.is_set():
            with self._lock:
                if run_id != self._run_id:
                    return
                self._attempts += 1
                attempt_no = self._attempts
                self._status_text = f"第 {attempt_no} 次尝试申请 {hw_name}…"
                self._next_attempt_at = ""

            try:
                sess = self._engine.create_runtime(
                    accelerator=hw_name,
                    name=session_name,
                    high_mem=high_mem,
                    init_kernel=True,
                    probe_specs=True,
                    account=account_id,
                )
                acquired = {
                    "session": sess.name,
                    "endpoint": sess.endpoint,
                    "hardware": hardware_label(sess.accelerator),
                    "shape": shape_display_label(sess.machine_shape),
                    "account_id": account_id,
                    "web_url": build_colab_web_url(sess.endpoint),
                    "acquired_at": datetime.now(timezone.utc).isoformat(),
                }
                self._push_log(
                    f"成功抢到算力：{acquired['hardware']} / {acquired['shape']} -> {sess.name} ({sess.endpoint})",
                    "success",
                )
                self._notify_fn(
                    "ColabHub 抢卡成功",
                    f"已成功分配 {acquired['hardware']} ({sess.name})，可直接连接使用！",
                )
                with self._lock:
                    if run_id != self._run_id:
                        return
                    self._consecutive_429 = 0
                    self._backoff_seconds = 0
                    self._next_attempt_at = ""
                    self._last_error = ""
                    self._acquired_runtime = acquired
                    self._status_text = f"已抢到 {acquired['hardware']} ({sess.name})！"
                    self._running = False
                if self._on_acquired is not None:
                    try:
                        self._on_acquired(acquired)
                    except Exception:
                        pass
                return
            except Exception as exc:
                err_msg = str(exc)
                is_429 = _is_rate_limit_error(exc)
                retry_after = _extract_retry_after_seconds(exc)
                with self._lock:
                    if run_id != self._run_id:
                        return
                    if is_429:
                        self._consecutive_429 += 1
                    else:
                        self._consecutive_429 = 0
                    wait_sec = compute_backoff_seconds(
                        base_interval, self._consecutive_429, retry_after=retry_after
                    )
                    self._backoff_seconds = wait_sec if (is_429 or retry_after) else 0
                    next_dt = datetime.now(timezone.utc) + timedelta(seconds=wait_sec)
                    self._next_attempt_at = next_dt.isoformat()
                    self._last_error = err_msg[:260]
                    backoff_hint = f"（触发 429 退避至 {wait_sec}s）" if is_429 else f"（{wait_sec}s 后重试）"
                    self._status_text = f"第 {attempt_no} 次未获分配 {backoff_hint}"

                self._push_log(
                    f"第 {attempt_no} 次失败{(' [429退避 ' + str(wait_sec) + 's]') if is_429 else ''}：{err_msg[:180]}",
                    "warn" if is_429 else "info",
                )
                if stop_ev.wait(float(wait_sec)):
                    return

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "account_id": self._account_id,
                "account_label": self._account_label,
                "target": dict(self._target) if self._target else None,
                "interval": self._interval,
                "attempts": self._attempts,
                "consecutive_429": self._consecutive_429,
                "backoff_seconds": self._backoff_seconds,
                "next_attempt_at": self._next_attempt_at,
                "status_text": self._status_text,
                "last_error": self._last_error,
                "acquired_runtime": dict(self._acquired_runtime) if self._acquired_runtime else None,
                "logs": list(self._logs),
            }
