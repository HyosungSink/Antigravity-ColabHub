"""Standalone detached local background daemon for ColabHub (P1-3).

Runs independently of Antigravity / MCP Server lifecycle:
- Continues 4-minute silent WebSocket keep-alive sweeps after Antigravity closes or reloads.
- Continues enforcing local CU Spending Cap, Balance Floor, and scheduled deadlines.
- Continues updating the persistent CU Ledger (`cu_ledger.json`) in the background.
- Enforces single-instance execution via cross-platform non-blocking file lock (`daemon.lock`).
- Auto-exits cleanly after `max_empty_sweeps` consecutive error-free sweeps with 0 active runtimes.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

_SERVER_DIR = Path(__file__).resolve().parent
if str(_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(_SERVER_DIR))

from settings import atomic_write_json, get_data_dir, load_settings, logs_dir, save_settings, set_data_dir  # noqa: E402

logger = logging.getLogger("colabhub.daemon")

DEFAULT_DAEMON_INTERVAL_SEC = 240
DEFAULT_MAX_EMPTY_SWEEPS = 3
DAEMON_SNIPER_TAKEOVER_GRACE_SEC = 12.0  # Avoid hijacking sniper during ~1s MCP hot-reloads


def daemon_pid_path() -> Path:
    return get_data_dir() / "daemon.pid"


def daemon_status_path() -> Path:
    return get_data_dir() / "daemon_status.json"


def daemon_lock_path() -> Path:
    return get_data_dir() / "daemon.lock"


def reload_trigger_path() -> Path:
    return get_data_dir() / "reload.trigger"


def mcp_server_lock_path() -> Path:
    return get_data_dir() / "mcp_server.lock"


def sniper_worker_lock_path() -> Path:
    return get_data_dir() / "sniper_worker.lock"


def _is_flock_held(lp: Path) -> bool:
    """Return True if another live process currently holds an exclusive flock on `lp`."""
    if not lp.is_file():
        return False
    fh = None
    try:
        fh = open(lp, "r+b")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    except OSError:
        return True
    finally:
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass


def _is_daemon_lock_held() -> bool:
    """Return True if another live process currently holds the exclusive flock on daemon.lock."""
    return _is_flock_held(daemon_lock_path())


def acquire_mcp_server_lock() -> Optional[Any]:
    """Acquire exclusive OS flock while the MCP Server process is alive (auto-released on exit/crash)."""
    return _acquire_single_instance_lock(mcp_server_lock_path())


def release_mcp_server_lock(lock_fh: Any) -> None:
    if lock_fh is not None:
        _release_single_instance_lock(lock_fh)


def is_mcp_server_alive() -> bool:
    """Return True if an Antigravity MCP Server process currently holds mcp_server.lock."""
    return _is_flock_held(mcp_server_lock_path())


def try_acquire_sniper_lock() -> Optional[Any]:
    """Acquire single-owner flock ensuring only MCP Server OR Standalone Daemon snipes at once."""
    return _acquire_single_instance_lock(sniper_worker_lock_path())


def release_sniper_lock(lock_fh: Any) -> None:
    if lock_fh is not None:
        _release_single_instance_lock(lock_fh)


def _inspect_offline_work_state() -> dict[str, Any]:
    """Read persisted disk state to detect active sniper, DriveFS mounts, SSH forwards, and running jobs."""
    data_dir = get_data_dir()
    now = time.time()
    sniper_running = False
    drive_mounts_count = 0
    drive_dfs_ssh_count = 0
    ssh_forwards_count = 0
    running_jobs_count = 0

    try:
        sp = data_dir / "sniper_state.json"
        if sp.is_file():
            raw = json.loads(sp.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("running"):
                upd = float(raw.get("updated_at") or 0.0)
                has_offpeak_or_sched = bool(
                    str(raw.get("off_peak_mode") or "off") != "off"
                    or str(raw.get("scheduled_start_at") or "").strip()
                )
                max_age = (48 * 3600) if has_offpeak_or_sched else (12 * 3600)
                if upd <= 0 or (now - upd) <= max_age:
                    sniper_running = True
    except Exception:
        pass

    try:
        dp = data_dir / "drive_mounts.json"
        if dp.is_file():
            raw = json.loads(dp.read_text(encoding="utf-8"))
            mounts = raw.get("mounts") if isinstance(raw, dict) else None
            if isinstance(mounts, dict):
                for rec in mounts.values():
                    if not isinstance(rec, dict):
                        continue
                    saved = float(rec.get("saved_at") or raw.get("updated_at") or 0.0)
                    if saved > 0 and (now - saved) > 24 * 3600:
                        continue
                    drive_mounts_count += 1
                    if rec.get("transport") == "dfs_ssh":
                        drive_dfs_ssh_count += 1
    except Exception:
        pass

    try:
        fp = data_dir / "ssh_forwards.json"
        if fp.is_file():
            raw = json.loads(fp.read_text(encoding="utf-8"))
            fwds = raw.get("forwards") if isinstance(raw, dict) else None
            if isinstance(fwds, dict):
                for items in fwds.values():
                    if isinstance(items, list):
                        ssh_forwards_count += len(items)
    except Exception:
        pass

    try:
        jp = data_dir / "detached_jobs.json"
        if jp.is_file():
            raw = json.loads(jp.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                running_jobs_count = sum(
                    1 for it in raw if isinstance(it, dict) and it.get("status") == "running"
                )
    except Exception:
        pass

    return {
        "sniper_running": sniper_running,
        "drive_mounts_count": drive_mounts_count,
        "drive_dfs_ssh_count": drive_dfs_ssh_count,
        "ssh_forwards_count": ssh_forwards_count,
        "running_jobs_count": running_jobs_count,
        "has_offline_work": bool(
            sniper_running
            or drive_mounts_count > 0
            or ssh_forwards_count > 0
            or running_jobs_count > 0
        ),
    }


def _is_pid_alive(pid: int) -> bool:
    """macOS PID liveness probe verifying process is non-zombie and actually running daemon.py."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False
    except (OSError, SystemError, ValueError):
        return False

    try:
        out = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat=,command="],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        line = (out.stdout or "").strip()
        if out.returncode != 0 or not line:
            return False
        parts = line.split(None, 1)
        st = parts[0] if parts else ""
        cmd = parts[1] if len(parts) > 1 else ""
        if not st or st.startswith("Z"):
            return False
        if "daemon.py" not in cmd:
            return False
    except Exception:
        return False
    return True


def get_daemon_status() -> dict[str, Any]:
    """Return live status of the standalone detached daemon (verifying OS PID, command & flock)."""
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

    if pid <= 0 and raw_status.get("running") and isinstance(raw_status.get("pid"), int):
        pid = int(raw_status["pid"])

    lock_file = daemon_lock_path()
    lock_ok = _is_daemon_lock_held() if lock_file.is_file() else True
    alive = (_is_pid_alive(pid) and lock_ok) if pid > 0 else False
    offline = _inspect_offline_work_state()
    return {
        "running": alive,
        "pid": pid if alive else None,
        "supervised_mcp": os.environ.get("COLABHUB_SUPERVISED") == "1",
        "mcp_alive": is_mcp_server_alive(),
        "started_at": str(raw_status.get("started_at") or "") if alive else "",
        "last_sweep_at": str(raw_status.get("last_sweep_at") or ""),
        "last_heartbeat_epoch": float(raw_status.get("last_heartbeat_epoch") or 0.0),
        "sweeps": int(raw_status.get("sweeps") or 0),
        "active_runtimes": int(raw_status.get("active_runtimes") or 0),
        "sniper_active": bool(raw_status.get("sniper_active", False)) if alive else False,
        "sniper_queued_on_disk": bool(offline["sniper_running"]),
        "drive_mounts_count": int(raw_status.get("drive_mounts_count", offline["drive_mounts_count"])),
        "ssh_forwards_count": int(raw_status.get("ssh_forwards_count", offline["ssh_forwards_count"])),
        "running_jobs_count": int(raw_status.get("running_jobs_count", offline["running_jobs_count"])),
        "empty_streak": int(raw_status.get("empty_streak") or 0),
        "interval_seconds": int(raw_status.get("interval_seconds") or DEFAULT_DAEMON_INTERVAL_SEC),
        "last_error": str(raw_status.get("last_error") or ""),
        "exit_reason": str(raw_status.get("exit_reason") or "") if not alive else "",
    }


def is_daemon_alive_and_fresh(max_age_sec: Optional[float] = None) -> bool:
    st = get_daemon_status()
    if not st["running"]:
        return False
    hb = float(st.get("last_heartbeat_epoch") or 0.0)
    interval = max(60.0, float(st.get("interval_seconds") or DEFAULT_DAEMON_INTERVAL_SEC))
    limit = float(max_age_sec) if max_age_sec is not None else max(360.0, interval * 1.6)
    return hb > 0 and (time.time() - hb) <= limit


def _child_env_preserving_external_proxy() -> dict[str, str]:
    try:
        from proxy_tunnel import build_child_proxy_env

        return build_child_proxy_env()
    except Exception:
        return dict(os.environ)


def start_detached_daemon(
    *,
    interval_sec: int = DEFAULT_DAEMON_INTERVAL_SEC,
    max_empty_sweeps: int = DEFAULT_MAX_EMPTY_SWEEPS,
) -> dict[str, Any]:
    """Launch the standalone detached daemon (idempotent if already running; zero-zombie double-fork on POSIX)."""
    cur = get_daemon_status()
    if cur["running"]:
        return {"ok": True, "already_running": True, **cur}

    data_dir = get_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir() / "daemon.log"
    daemon_script = str((_SERVER_DIR / "daemon.py").resolve())
    child_cmd = [
        sys.executable,
        daemon_script,
        "--data-dir",
        str(data_dir.resolve()),
        "--interval",
        str(max(1, int(interval_sec))),
        "--max-empty-sweeps",
        str(max(1, int(max_empty_sweeps))),
    ]
    child_env = _child_env_preserving_external_proxy()

    spawned_pid: Optional[int] = None
    # Use a short-lived launcher subprocess that spawns the grandchild with start_new_session=True
    # and immediately exits; we wait() the launcher so launchd adopts the daemon (zero zombies).
    launcher_code = (
        "import json, subprocess, sys\n"
        "cmd = json.loads(sys.argv[1])\n"
        "log_p = sys.argv[2]\n"
        "with open(log_p, 'a', encoding='utf-8') as lf:\n"
        "    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=lf, stderr=lf, start_new_session=True, close_fds=True)\n"
        "    print(p.pid)\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", launcher_code, json.dumps(child_cmd), str(log_path)],
        capture_output=True,
        text=True,
        env=child_env,
        timeout=5.0,
        check=False,
    )
    try:
        spawned_pid = int((res.stdout or "").strip().splitlines()[-1])
    except Exception:
        spawned_pid = None

    # Wait briefly for child to write pid/status
    deadline = time.monotonic() + 2.5
    while time.monotonic() < deadline:
        st = get_daemon_status()
        if st["running"]:
            return {"ok": True, "already_running": False, **st}
        time.sleep(0.1)

    st = get_daemon_status()
    effective_pid = st.get("pid") or spawned_pid
    ok = bool(st["running"]) or (isinstance(effective_pid, int) and _is_pid_alive(effective_pid))
    return {**st, "ok": ok, "pid": effective_pid}


def stop_detached_daemon() -> dict[str, Any]:
    """Gracefully stop the standalone detached daemon after verifying PID command and lock ownership."""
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
                os.kill(pid, signal.SIGKILL)
                time.sleep(0.15)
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
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        lock_fh.close()
    except OSError:
        pass


def _compute_daemon_sleep_seconds(wd_mgr: Any, interval_sec: int) -> float:
    """Shorten sleep cadence to 15s when a 60s pre-shutdown warning or imminent deadline is active."""
    base = float(max(1, int(interval_sec)))
    urgent_cap = min(15.0, base)
    if wd_mgr is not None:
        if hasattr(wd_mgr, "next_urgent_sleep_seconds"):
            try:
                nxt = wd_mgr.next_urgent_sleep_seconds()
                if isinstance(nxt, (int, float)) and float(nxt) > 0:
                    return min(base, max(1.0, float(nxt)))
            except Exception:
                pass
        if hasattr(wd_mgr, "has_urgent_pending"):
            try:
                if wd_mgr.has_urgent_pending():
                    return urgent_cap
            except Exception:
                pass
        try:
            if getattr(wd_mgr, "_pending_warnings", None):
                return urgent_cap
        except Exception:
            pass
    try:
        rt_path = get_data_dir() / "watchdog_runtime.json"
        if rt_path.is_file():
            raw = json.loads(rt_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for key in ("pending_warnings", "pending_shutdowns"):
                    pw = raw.get(key)
                    if isinstance(pw, (dict, list)) and len(pw) > 0:
                        return urgent_cap
    except Exception:
        pass
    try:
        now = time.time()
        pols = load_settings().get("watchdog_policies")
        if isinstance(pols, dict):
            for pol in pols.values():
                if not isinstance(pol, dict) or not pol.get("enabled"):
                    continue
                dl = float(pol.get("deadline_epoch") or 0.0)
                if dl > 0 and (dl - now) <= 120.0:
                    return urgent_cap
    except Exception:
        pass
    try:
        offline = _inspect_offline_work_state()
        if offline["sniper_running"] or offline["drive_dfs_ssh_count"] > 0:
            return min(base, urgent_cap)
    except Exception:
        pass
    return base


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
    sweeps = 0
    empty_streak = 0
    last_error = ""
    exit_reason = "signal"

    def _write_status(
        active_count: int = 0,
        running: bool = True,
        reason: str = "",
        *,
        sniper_active: bool = False,
        mcp_alive: bool = False,
        offline_state: Optional[dict[str, Any]] = None,
    ) -> None:
        off = offline_state if offline_state is not None else _inspect_offline_work_state()
        try:
            atomic_write_json(
                daemon_status_path(),
                {
                    "pid": pid,
                    "running": running,
                    "mcp_alive": mcp_alive,
                    "started_at": started_at,
                    "last_sweep_at": datetime.now(timezone.utc).isoformat() if sweeps > 0 else "",
                    "last_heartbeat_epoch": time.time(),
                    "sweeps": sweeps,
                    "active_runtimes": active_count,
                    "sniper_active": sniper_active,
                    "drive_mounts_count": int(off.get("drive_mounts_count") or 0),
                    "ssh_forwards_count": int(off.get("ssh_forwards_count") or 0),
                    "running_jobs_count": int(off.get("running_jobs_count") or 0),
                    "empty_streak": empty_streak,
                    "interval_seconds": interval_sec,
                    "last_error": last_error,
                    "exit_reason": reason,
                },
            )
        except OSError:
            pass

    keepalive_mgr = None
    wd_mgr = None
    sniper_mgr = None
    drive_mgr = None
    ssh_mgr = None
    jobs_mgr = None
    sniper_acquired_wake = threading.Event()
    try:
        daemon_pid_path().write_text(str(pid), encoding="utf-8")
        _write_status(0, running=True, mcp_alive=is_mcp_server_alive())

        observed_live_eps_by_acct: dict[str, set[str]] = {}
        if not dry_run:
            from auth_adapter import (
                create_colab_client,
                fetch_raw_ccu_info,
                get_user_email,
                load_credentials_for_account,
                load_credentials_silent,
                shape_display_label,
            )
            from colab_engine import ColabEngine
            from cu_ledger import CuLedgerManager
            from detached_jobs import DetachedJobManager
            from drive_mount import DriveMountManager
            from engine_utils import hardware_label
            from gpu_leases import GpuLeaseManager
            from keepalive import KeepAliveManager
            from pricing import build_merged_catalog, load_pricing_catalog
            from proxy_tunnel import sync_process_proxy_env
            from runtime_manager import fetch_jupyter_telemetry, parse_colab_resources_to_specs
            from sniper import SniperQueueManager
            from ssh_tunnel import SshTunnelManager
            from watchdog import WatchdogManager

            sync_process_proxy_env()
            eng = ColabEngine(
                get_credentials=load_credentials_silent,
                get_data_dir=get_data_dir,
                load_settings=load_settings,
                save_settings=save_settings,
                get_credentials_for_account=load_credentials_for_account,
            )
            ssh_mgr = SshTunnelManager(engine=eng)
            eng.set_ssh_tunnel_manager(ssh_mgr)
            drive_mgr = DriveMountManager(
                engine=eng,
                get_credentials_for_account_fn=load_credentials_for_account,
                get_user_email_fn=get_user_email,
                ssh_tunnel_manager=ssh_mgr,
            )
            gpu_lease_manager = GpuLeaseManager()
            eng._gpu_lease_manager = gpu_lease_manager  # type: ignore[attr-defined]
            wd_mgr = WatchdogManager(engine=eng, lease_manager=gpu_lease_manager)
            ledger_mgr = CuLedgerManager()
            jobs_mgr = DetachedJobManager(engine=eng)

            def _lookup_daemon_catalog_rate(
                hw: str, *, high_mem: bool = False, account_id: str = ""
            ) -> float:
                try:
                    base_cat, pricing_meta = load_pricing_catalog(force_remote=False)
                    merged_cat, _ = build_merged_catalog(
                        base_cat,
                        pricing_meta["source"],
                        load_settings(),
                        [],
                        [],
                        [],
                        account_id=account_id or None,
                    )
                    m = merged_cat.get(str(hw or "").upper()) or {}
                    use_hm = (
                        high_mem
                        and m.get("supports_high_mem")
                        and m.get("rate_high_mem") is not None
                    )
                    r = m.get("rate_high_mem") if use_hm else m.get("rate_standard")
                    return float(r) if isinstance(r, (int, float)) and float(r) > 0 else 0.0
                except Exception:
                    return 0.0

            def _on_daemon_sniper_acquired(acq: dict[str, Any]) -> None:
                try:
                    ep = str(acq.get("endpoint") or "").strip()
                    if ep:
                        aid = str(acq.get("account_id") or acq.get("account") or "").strip()
                        hw = str(acq.get("hardware") or "GPU").strip().upper()
                        is_hm = bool(acq.get("high_mem")) or (
                            str(acq.get("shape") or "").strip().lower() == "high-ram"
                        )
                        sh = "High-RAM" if is_hm else "Standard"
                        ledger_mgr.record_session_start(
                            ep,
                            session=str(acq.get("session") or ep),
                            account_id=aid,
                            hardware=hw,
                            shape=sh,
                            rate_hourly=_lookup_daemon_catalog_rate(
                                hw, high_mem=is_hm, account_id=aid
                            ),
                            source="api_sniper",
                            specs=acq.get("specs") if isinstance(acq.get("specs"), dict) else None,
                        )
                except Exception as exc:
                    logger.warning("Daemon sniper on_acquired ledger hook failed: %s", exc)
                sniper_acquired_wake.set()

            sniper_mgr = SniperQueueManager(
                engine=eng,
                on_acquired=_on_daemon_sniper_acquired,
                detached_jobs=jobs_mgr,
                watchdog_manager=wd_mgr,
                drive_mount_manager=drive_mgr,
                yield_when_fn=is_mcp_server_alive,
                use_process_lock=True,
            )
            keepalive_mgr = KeepAliveManager(interval_seconds=interval_sec)

            def _hook(account_id: str, creds: Any, assignments: list[Any]) -> None:
                try:
                    acct_live_eps = {
                        str(getattr(a, "endpoint", "") or "")
                        for a in (assignments or [])
                        if getattr(a, "endpoint", None)
                    }
                    observed_live_eps_by_acct[account_id] = acct_live_eps
                    if drive_mgr is not None:
                        drive_mgr.prune_endpoints(acct_live_eps, account_id=account_id)
                    if ssh_mgr is not None:
                        ssh_mgr.prune_endpoints(acct_live_eps, account_id=account_id)

                    raw_ccu: Optional[dict[str, Any]] = None
                    try:
                        sess, _cl = create_colab_client(creds, account_id=account_id)
                        raw_ccu = fetch_raw_ccu_info(
                            sess,
                            timeout=6.0,
                            creds=creds,
                            account_id=account_id,
                            max_retries=1,
                            total_budget=8.0,
                        )
                    except Exception as ccu_exc:
                        logger.debug(
                            "Daemon CCU fetch failed for %s (continuing with ccu=None): %s",
                            account_id,
                            ccu_exc,
                        )
                        raw_ccu = None

                    usage_d: Optional[dict[str, Any]] = (
                        {
                            "balance": raw_ccu.get("currentBalance"),
                            "rate_hourly": raw_ccu.get("consumptionRateHourly"),
                        }
                        if isinstance(raw_ccu, dict)
                        else None
                    )
                    total_rate = (
                        float(raw_ccu["consumptionRateHourly"])
                        if isinstance(raw_ccu, dict)
                        and isinstance(raw_ccu.get("consumptionRateHourly"), (int, float))
                        else None
                    )

                    # Weight per-VM hourly rates by hardware catalog (matching server.py)
                    base_cat, _ = load_pricing_catalog(force_remote=False)
                    models = base_cat.get("models") or {}
                    weights: list[float] = []
                    hw_labels: list[str] = []
                    shapes: list[str] = []
                    for a in assignments:
                        hw = hardware_label(a.accelerator.value)
                        sh = shape_display_label(a.machine_shape)
                        hw_labels.append(hw)
                        shapes.append(sh)
                        m = models.get(hw) or {}
                        r = (
                            m.get("rate_high_mem")
                            if (sh == "High-RAM" and m.get("rate_high_mem") is not None)
                            else m.get("rate_standard")
                        )
                        weights.append(
                            float(r)
                            if isinstance(r, (int, float)) and float(r) > 0
                            else (0.07 if hw == "CPU" else 1.0)
                        )
                    sum_w = sum(weights) or 1.0

                    items: list[dict[str, Any]] = []
                    for idx, a in enumerate(assignments):
                        est_rate = (
                            round(total_rate * (weights[idx] / sum_w), 3)
                            if total_rate is not None
                            else weights[idx]
                        )

                        specs = None
                        kernel_status = None
                        cached_telem = keepalive_mgr.get_cached_telemetry(a.endpoint) or {}
                        telem: dict[str, Any] = dict(cached_telem)
                        if not telem.get("kernel_status") or not telem.get("resources"):
                            rpi = getattr(a, "runtime_proxy_info", None)
                            if rpi and getattr(rpi, "url", None) and getattr(rpi, "token", None):
                                fetched = fetch_jupyter_telemetry(rpi.url, rpi.token, timeout=3.0)
                                telem.update(fetched)
                        live_specs = parse_colab_resources_to_specs(telem.get("resources") or {})
                        cached_sp = eng.get_cached_specs(a.endpoint, account_id=account_id)
                        if cached_sp or live_specs:
                            specs = dict(cached_sp or {})
                            for sk, sv in live_specs.items():
                                if sv is not None:
                                    specs[sk] = sv
                        jstatus = telem.get("jupyter_status") or {}
                        if isinstance(telem.get("kernel_status"), str) and telem["kernel_status"]:
                            kernel_status = telem["kernel_status"]
                        elif isinstance(telem.get("kernels"), list):
                            states = [
                                str(k.get("execution_state") or "").strip().lower()
                                for k in telem["kernels"]
                                if isinstance(k, dict) and k.get("execution_state")
                            ]
                            if "busy" in states:
                                kernel_status = "busy"
                            elif "starting" in states:
                                kernel_status = "starting"
                            elif states:
                                kernel_status = states[0]

                        items.append(
                            {
                                "endpoint": a.endpoint,
                                "name": a.endpoint,
                                "hardware": hw_labels[idx],
                                "shape": shapes[idx],
                                "rate_hourly": est_rate,
                                "specs": specs,
                                "kernel_status": kernel_status,
                                "jupyter_started": jstatus.get("started"),
                            }
                        )

                    # Monitor detached jobs for completion/failure alerts
                    try:
                        jobs_mgr.check_running_jobs(
                            active_endpoints=acct_live_eps,
                            account=account_id,
                        )
                    except Exception as j_exc:
                        logger.debug("Daemon detached job check skipped for %s: %s", account_id, j_exc)

                    active_job_eps = {
                        str(j.get("endpoint") or "")
                        for j in jobs_mgr.list_jobs(account=account_id, limit=20)
                        if j.get("status") == "running"
                    }
                    ledger_mgr.record_heartbeat(
                        items,
                        usage_d,
                        account_id=account_id,
                        active_job_endpoints=active_job_eps,
                    )
                    res = wd_mgr.evaluate_cost_breakers(items, usage_d, account_id=account_id)
                    bal_val = usage_d.get("balance") if isinstance(usage_d, dict) else None
                    for trig in res.get("triggered") or []:
                        if trig.get("stopped"):
                            stopped_ep = str(trig.get("endpoint") or "")
                            if ssh_mgr is not None:
                                ssh_mgr.stop_endpoint(stopped_ep)
                            if drive_mgr is not None:
                                drive_mgr.clear_endpoint(stopped_ep)
                            gpu_lease_manager.clear_endpoint(stopped_ep)
                            from cu_ledger import map_watchdog_stop_reason
                            ledger_mgr.close_runtime(
                                stopped_ep,
                                stop_reason=map_watchdog_stop_reason(str(trig.get("reason") or "")),
                                balance_val=bal_val,
                            )
                except Exception as exc:
                    logger.warning("Daemon cost-breaker hook failed for %s: %s", account_id, exc)

            keepalive_mgr.set_cost_breaker_hook(_hook)

        last_keepalive_mono = 0.0
        mcp_offline_since_mono: Optional[float] = None
        while not stop_requested["flag"]:
            active_cnt = 0
            had_sweep_error = False
            mcp_alive = is_mcp_server_alive()
            if mcp_alive:
                mcp_offline_since_mono = None
            elif mcp_offline_since_mono is None:
                mcp_offline_since_mono = time.monotonic()
            offline_state = _inspect_offline_work_state()

            # 1. Single-owner handoff for Sniper, DriveFS Reverse SSH, and SSH Port Forwards
            if not dry_run:
                if not mcp_alive:
                    # Antigravity is closed: daemon seamlessly takes over active offline workflows.
                    # Wait a brief grace window before taking over Sniper, DriveFS, or SSH so ~1s MCP
                    # hot-reloads never cause double-firing or ControlMaster -R/-L tunnel collisions.
                    offline_elapsed = (
                        (time.monotonic() - mcp_offline_since_mono)
                        if mcp_offline_since_mono is not None
                        else 0.0
                    )
                    if offline_elapsed >= DAEMON_SNIPER_TAKEOVER_GRACE_SEC:
                        try:
                            if sniper_mgr is not None:
                                sniper_st = sniper_mgr.get_status()
                                if offline_state["sniper_running"] and not sniper_st.get("running"):
                                    sniper_mgr.restore_from_disk()
                        except Exception as handoff_exc:
                            logger.warning("Daemon sniper takeover warning: %s", handoff_exc)
                        try:
                            if drive_mgr is not None and offline_state["drive_mounts_count"] > 0:
                                drive_mgr.refresh_expiring_shims(
                                    include_dfs_ssh=True, reload_from_disk=True
                                )
                        except Exception as handoff_exc:
                            logger.warning("Daemon DriveFS takeover warning: %s", handoff_exc)
                        try:
                            if ssh_mgr is not None and offline_state["ssh_forwards_count"] > 0:
                                ssh_mgr.restore_from_disk(reestablish=True, sync=True)
                        except Exception as handoff_exc:
                            logger.warning("Daemon SSH takeover warning: %s", handoff_exc)
                else:
                    # Antigravity MCP Server is online: yield sniper, dfs_ssh & SSH ownership back cleanly
                    try:
                        if sniper_mgr is not None and sniper_mgr.get_status().get("running"):
                            sniper_mgr.yield_to_primary()
                    except Exception as handoff_exc:
                        logger.warning("Daemon sniper yield warning: %s", handoff_exc)
                    try:
                        if drive_mgr is not None:
                            drive_mgr.teardown_local_tunnels_only()
                    except Exception as handoff_exc:
                        logger.warning("Daemon DriveFS yield warning: %s", handoff_exc)
                    try:
                        if ssh_mgr is not None and hasattr(ssh_mgr, "yield_to_primary"):
                            ssh_mgr.yield_to_primary()
                    except Exception as handoff_exc:
                        logger.warning("Daemon SSH yield warning: %s", handoff_exc)

            # 2. Periodic keep-alive / cost-breaker / ledger / detached-job sweep
            now_mono = time.monotonic()
            sniper_wake_now = (not dry_run) and sniper_acquired_wake.is_set()
            if sniper_wake_now:
                sniper_acquired_wake.clear()
            should_run_keepalive = (
                dry_run
                or sniper_wake_now
                or last_keepalive_mono <= 0.0
                or (now_mono - last_keepalive_mono) >= float(interval_sec)
                or (wd_mgr is not None and wd_mgr.has_urgent_pending())
            )
            if should_run_keepalive:
                last_keepalive_mono = now_mono
                try:
                    if dry_run:
                        sweeps += 1
                        active_cnt = 0
                        last_error = ""
                    else:
                        assert keepalive_mgr is not None
                        keep_on = bool(keepalive_mgr.is_enabled())
                        res = keepalive_mgr.run_sweep(
                            reason="daemon",
                            skip_keepalive=not keep_on,
                        )
                        sweeps += 1
                        active_cnt = int(res.get("active_runtimes") or 0)
                        errs = res.get("errors") or []
                        had_sweep_error = bool(errs)
                        last_error = "; ".join(str(e) for e in errs[:2]) if errs else ""
                except Exception as exc:
                    sweeps += 1
                    had_sweep_error = True
                    last_error = str(exc)[:200]
            else:
                active_cnt = sum(len(s) for s in observed_live_eps_by_acct.values())

            offline_state = _inspect_offline_work_state()
            sniper_taking_over = bool(
                (not dry_run) and sniper_mgr is not None and sniper_mgr.get_status().get("running")
            )
            has_any_work = (
                active_cnt > 0
                or sniper_taking_over
                or bool(offline_state["has_offline_work"])
            )

            # Do NOT count transient network/proxy errors OR active offline sniper/jobs/mounts toward idle auto-exit.
            if not has_any_work and not had_sweep_error:
                if should_run_keepalive:
                    empty_streak += 1
            elif has_any_work:
                empty_streak = 0

            _write_status(
                active_cnt,
                running=True,
                sniper_active=sniper_taking_over,
                mcp_alive=mcp_alive,
                offline_state=offline_state,
            )

            if empty_streak >= max_empty_sweeps:
                exit_reason = f"auto_exit_idle_{empty_streak}_sweeps"
                break

            next_sleep = (
                float(interval_sec)
                if dry_run
                else _compute_daemon_sleep_seconds(wd_mgr, interval_sec)
            )
            pending_takeover_work = bool(
                (offline_state["sniper_running"] and not sniper_taking_over)
                or offline_state["drive_mounts_count"] > 0
                or offline_state["ssh_forwards_count"] > 0
            )
            if (
                not dry_run
                and not mcp_alive
                and pending_takeover_work
                and mcp_offline_since_mono is not None
            ):
                grace_rem = DAEMON_SNIPER_TAKEOVER_GRACE_SEC - (
                    time.monotonic() - mcp_offline_since_mono
                )
                if grace_rem > 0:
                    next_sleep = min(next_sleep, grace_rem + 0.15)
            sleep_until = time.monotonic() + next_sleep
            last_disk_poll_mono = time.monotonic()
            while not stop_requested["flag"] and time.monotonic() < sleep_until:
                # Wake promptly if MCP Server state flips, sniper acquires a GPU, or newly queued offline work appears on disk
                if not dry_run:
                    if sniper_acquired_wake.is_set():
                        break
                    now_loop = time.monotonic()
                    due_periodic = (now_loop - last_disk_poll_mono) >= 2.0
                    if offline_state["has_offline_work"] or due_periodic:
                        cur_mcp = is_mcp_server_alive()
                        if cur_mcp != mcp_alive:
                            break
                    if due_periodic:
                        last_disk_poll_mono = now_loop
                        if not offline_state["sniper_running"] or not offline_state["has_offline_work"]:
                            cur_offline = _inspect_offline_work_state()
                            if (
                                (not offline_state["has_offline_work"] and cur_offline["has_offline_work"])
                                or (not offline_state["sniper_running"] and cur_offline["sniper_running"])
                            ):
                                break
                time.sleep(min(0.5, max(0.05, sleep_until - time.monotonic())))
    except Exception as exc:
        last_error = str(exc)[:200]
        exit_reason = f"crash:{type(exc).__name__}"
        logger.exception("Standalone daemon crashed: %s", exc)
        return 1
    finally:
        if sniper_mgr is not None:
            try:
                sniper_mgr.shutdown()
            except Exception:
                pass
        if drive_mgr is not None:
            try:
                drive_mgr.shutdown()
            except Exception:
                pass
        if ssh_mgr is not None:
            try:
                ssh_mgr.shutdown(preserve_masters=True)
            except Exception:
                pass
        _write_status(0, running=False, reason=exit_reason, mcp_alive=is_mcp_server_alive())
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
