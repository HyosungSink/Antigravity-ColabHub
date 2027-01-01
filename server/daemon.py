"""Standalone detached local background daemon for ColabHub (P1-3).

Runs independently of Antigravity / MCP Server lifecycle (`start_new_session=True`):
- Continues 4-minute silent WebSocket keep-alive sweeps after Antigravity closes or reloads.
- Continues enforcing local CU Spending Cap, Balance Floor, and scheduled deadlines.
- Continues updating the persistent CU Ledger (`cu_ledger.json`) in the background.
- Enforces single-instance execution via non-blocking file lock (`daemon.lock`).
- Auto-exits cleanly after `max_empty_sweeps` consecutive sweeps with 0 active runtimes
  so no idle background process lingers unnecessarily.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

_SERVER_DIR = Path(__file__).resolve().parent
if str(_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(_SERVER_DIR))

from settings import atomic_write_json, get_data_dir, logs_dir, set_data_dir  # noqa: E402

logger = logging.getLogger("colabhub.daemon")

DEFAULT_DAEMON_INTERVAL_SEC = 240
DEFAULT_MAX_EMPTY_SWEEPS = 3


def daemon_pid_path() -> Path:
    return get_data_dir() / "daemon.pid"


def daemon_status_path() -> Path:
    return get_data_dir() / "daemon_status.json"


def daemon_lock_path() -> Path:
    return get_data_dir() / "daemon.lock"


def reload_trigger_path() -> Path:
    return get_data_dir() / "reload.trigger"


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, SystemError, ValueError):
        return False


def get_daemon_status() -> dict[str, Any]:
    """Return live status of the standalone detached daemon (verifying OS PID liveness)."""
    pid = 0
    pid_file = daemon_pid_path()
    if pid_file.is_file():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
        except Exception:
            pid = 0

    raw_status: dict[str, Any] = {}
    st_file = daemon_status_path()
    if st_file.is_file():
        try:
            parsed = json.loads(st_file.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                raw_status = parsed
        except Exception:
            pass

    if pid <= 0 and isinstance(raw_status.get("pid"), int):
        pid = int(raw_status["pid"])

    alive = _is_pid_alive(pid) if pid > 0 else False
    return {
        "running": alive,
        "pid": pid if alive else None,
        "supervised_mcp": os.environ.get("COLABHUB_SUPERVISED") == "1",
        "started_at": str(raw_status.get("started_at") or "") if alive else "",
        "last_sweep_at": str(raw_status.get("last_sweep_at") or ""),
        "last_heartbeat_epoch": float(raw_status.get("last_heartbeat_epoch") or 0.0),
        "sweeps": int(raw_status.get("sweeps") or 0),
        "active_runtimes": int(raw_status.get("active_runtimes") or 0),
        "empty_streak": int(raw_status.get("empty_streak") or 0),
        "interval_seconds": int(raw_status.get("interval_seconds") or DEFAULT_DAEMON_INTERVAL_SEC),
        "last_error": str(raw_status.get("last_error") or ""),
        "exit_reason": str(raw_status.get("exit_reason") or "") if not alive else "",
    }


def is_daemon_alive_and_fresh(max_age_sec: float = 360.0) -> bool:
    st = get_daemon_status()
    if not st["running"]:
        return False
    hb = float(st.get("last_heartbeat_epoch") or 0.0)
    return hb > 0 and (time.time() - hb) <= max_age_sec


def start_detached_daemon(
    *,
    interval_sec: int = DEFAULT_DAEMON_INTERVAL_SEC,
    max_empty_sweeps: int = DEFAULT_MAX_EMPTY_SWEEPS,
) -> dict[str, Any]:
    """Launch the standalone detached daemon (idempotent if already running)."""
    cur = get_daemon_status()
    if cur["running"]:
        return {"ok": True, "already_running": True, **cur}

    data_dir = get_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir() / "daemon.log"
    daemon_script = str((_SERVER_DIR / "daemon.py").resolve())

    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        popen_kwargs["start_new_session"] = True

    with open(log_path, "a", encoding="utf-8") as log_fh:
        proc = subprocess.Popen(
            [
                sys.executable,
                daemon_script,
                "--data-dir",
                str(data_dir.resolve()),
                "--interval",
                str(max(1, int(interval_sec))),
                "--max-empty-sweeps",
                str(max(1, int(max_empty_sweeps))),
            ],
            stdout=log_fh,
            stderr=log_fh,
            **popen_kwargs,
        )

    # Wait briefly for child to write pid/status
    deadline = time.monotonic() + 2.5
    while time.monotonic() < deadline:
        st = get_daemon_status()
        if st["running"]:
            return {"ok": True, "already_running": False, **st}
        if proc.poll() is not None:
            break
        time.sleep(0.1)

    return {"ok": _is_pid_alive(proc.pid), "pid": proc.pid, **get_daemon_status()}


def stop_detached_daemon() -> dict[str, Any]:
    """Gracefully stop the standalone detached daemon."""
    st = get_daemon_status()
    pid = st.get("pid")
    stopped = False
    if isinstance(pid, int) and pid > 0 and _is_pid_alive(pid):
        try:
            os.kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and _is_pid_alive(pid):
                time.sleep(0.1)
            if _is_pid_alive(pid):
                os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
            stopped = True
        except OSError:
            pass
    for p in (daemon_pid_path(),):
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass
    return {"ok": True, "stopped": stopped, **get_daemon_status()}


def trigger_supervisor_hot_reload(reason: str = "manual") -> dict[str, Any]:
    """Write reload sentinel watched by `supervisor.py` to perform ~150ms zero-restart hot-swap."""
    supervised = os.environ.get("COLABHUB_SUPERVISED") == "1"
    trig = reload_trigger_path()
    trig.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "reason": reason,
        "requested_at": datetime.now(timezone.utc).isoformat(),
        "nonce": time.time_ns(),
    }
    atomic_write_json(trig, payload)
    return {
        "ok": True,
        "supervised": supervised,
        "trigger_path": str(trig),
        "message": (
            "已触发 Supervisor 零重启热重载（~150ms 内无感切换，不中断 SSH 隧道与独立守护进程）"
            if supervised
            else "已写入热重载信号（当前未在 Supervisor 模式下运行，重载插件后即可启用零重启热更新）"
        ),
    }


def _acquire_single_instance_lock(lock_path: Path) -> Optional[Any]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+b")
    try:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"0")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fh.seek(0)
            fh.truncate()
            fh.write(str(os.getpid()).encode("ascii"))
            fh.flush()
        return fh
    except OSError:
        try:
            fh.close()
        except OSError:
            pass
        return None


def _release_single_instance_lock(lock_fh: Any) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt

            lock_fh.seek(0)
            msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    try:
        lock_fh.close()
    except OSError:
        pass


def _run_daemon_loop(
    *,
    interval_sec: int,
    max_empty_sweeps: int,
    dry_run: bool = False,
) -> int:
    lock_fh = _acquire_single_instance_lock(daemon_lock_path())
    if lock_fh is None:
        return 0  # Another daemon instance already holds the lock

    stop_requested = {"flag": False}

    def _on_signal(_signum: int, _frame: Any) -> None:
        stop_requested["flag"] = True

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    pid = os.getpid()
    started_at = datetime.now(timezone.utc).isoformat()
    daemon_pid_path().write_text(str(pid), encoding="utf-8")

    sweeps = 0
    empty_streak = 0
    last_error = ""
    exit_reason = "signal"

    def _write_status(active_count: int = 0, running: bool = True, reason: str = "") -> None:
        try:
            atomic_write_json(
                daemon_status_path(),
                {
                    "pid": pid,
                    "running": running,
                    "started_at": started_at,
                    "last_sweep_at": datetime.now(timezone.utc).isoformat() if sweeps > 0 else "",
                    "last_heartbeat_epoch": time.time(),
                    "sweeps": sweeps,
                    "active_runtimes": active_count,
                    "empty_streak": empty_streak,
                    "interval_seconds": interval_sec,
                    "last_error": last_error,
                    "exit_reason": reason,
                },
            )
        except OSError:
            pass

    _write_status(0, running=True)

    # Lazy imports for real sweep mode
    keepalive_mgr = None
    if not dry_run:
        from auth_adapter import create_colab_client, fetch_raw_ccu_info
        from colab_engine import ColabEngine
        from cu_ledger import CuLedgerManager
        from engine_utils import hardware_label
        from keepalive import KeepAliveManager
        from proxy_tunnel import sync_process_proxy_env
        from watchdog import WatchdogManager

        sync_process_proxy_env()
        eng = ColabEngine(get_data_dir)
        wd_mgr = WatchdogManager(engine=eng)
        ledger_mgr = CuLedgerManager()
        keepalive_mgr = KeepAliveManager(interval_seconds=interval_sec)

        def _hook(account_id: str, creds: Any, assignments: list[Any]) -> None:
            try:
                sess, _cl = create_colab_client(creds, account_id=account_id)
                raw_ccu = fetch_raw_ccu_info(
                    sess, timeout=6.0, creds=creds, account_id=account_id, max_retries=1, total_budget=8.0
                )
                usage_d = {
                    "balance": raw_ccu.get("currentBalance"),
                    "rate_hourly": raw_ccu.get("consumptionRateHourly"),
                }
                items = [
                    {
                        "endpoint": a.endpoint,
                        "name": a.endpoint,
                        "hardware": hardware_label(a.accelerator.value),
                        "rate_hourly": (
                            float(raw_ccu.get("consumptionRateHourly")) / max(1, len(assignments))
                            if isinstance(raw_ccu.get("consumptionRateHourly"), (int, float))
                            else None
                        ),
                    }
                    for a in assignments
                ]
                ledger_mgr.record_heartbeat(items, usage_d, account_id=account_id)
                wd_eval = wd_mgr.evaluate_cost_breakers(items, usage_d, account_id=account_id)
                for trig in wd_eval.get("triggered") or []:
                    if trig.get("stopped"):
                        ledger_mgr.close_runtime(
                            str(trig.get("endpoint") or ""),
                            stop_reason="cost_breaker",
                            balance_val=usage_d.get("balance"),
                        )
            except Exception as exc:
                logger.debug("Daemon cost/ledger hook error: %s", exc)

        keepalive_mgr.set_cost_breaker_hook(_hook)

    try:
        while not stop_requested["flag"]:
            active_cnt = 0
            try:
                if dry_run:
                    sweeps += 1
                    active_cnt = 0
                else:
                    assert keepalive_mgr is not None
                    keep_on = keepalive_mgr.is_enabled()
                    res = keepalive_mgr.run_sweep(
                        reason="daemon",
                        skip_keepalive=not keep_on,
                    )
                    sweeps += 1
                    active_cnt = int(res.get("active_runtimes") or 0)
                    errs = res.get("errors") or []
                    last_error = "; ".join(str(e) for e in errs[:2]) if errs else ""
            except Exception as exc:
                sweeps += 1
                last_error = str(exc)[:200]

            if active_cnt == 0:
                empty_streak += 1
            else:
                empty_streak = 0

            _write_status(active_cnt, running=True)

            if empty_streak >= max_empty_sweeps:
                exit_reason = f"auto_exit_idle_{empty_streak}_sweeps"
                break

            # Interruptible sleep so SIGTERM responds promptly
            sleep_until = time.monotonic() + float(interval_sec)
            while not stop_requested["flag"] and time.monotonic() < sleep_until:
                time.sleep(min(0.5, max(0.05, sleep_until - time.monotonic())))
    finally:
        _write_status(0, running=False, reason=exit_reason)
        try:
            if daemon_pid_path().exists():
                daemon_pid_path().unlink()
        except OSError:
            pass
        _release_single_instance_lock(lock_fh)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="ColabHub standalone detached keep-alive & watchdog daemon")
    parser.add_argument("--data-dir", default="", help="Persistent ColabHub data directory")
    parser.add_argument("--interval", type=int, default=DEFAULT_DAEMON_INTERVAL_SEC)
    parser.add_argument("--max-empty-sweeps", type=int, default=DEFAULT_MAX_EMPTY_SWEEPS)
    parser.add_argument("--dry-run", action="store_true", help="Test mode (no Colab API calls)")
    args = parser.parse_args()
    if args.data_dir:
        set_data_dir(args.data_dir)
    return _run_daemon_loop(
        interval_sec=max(1, int(args.interval)),
        max_empty_sweeps=max(1, int(args.max_empty_sweeps)),
        dry_run=bool(args.dry_run),
    )


if __name__ == "__main__":
    raise SystemExit(main())
