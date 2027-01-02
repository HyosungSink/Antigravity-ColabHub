"""Cloud-side VM auto-stop watchdog & local cost hard circuit breaker (P0-1).

Provides a complete closed-loop safety net alongside the 4-minute keep-alive daemon:
1. Cloud-side VM watchdog (`/tmp/colabhub_watchdog/watchdog.py` + `state.json`):
   - Runs detached on the Colab VM itself, continuing to enforce deadlines and idle
     auto-shutdown even if Antigravity closes or the Mac sleeps.
   - Supports scheduled max lifetime with one-click `+2h` extension (`extend_runtime`).
   - Supports idle auto-shutdown by checking active detached jobs (`/tmp/colabhub_jobs/*/pid`),
     detached job ETA grace windows, and real GPU utilization (`nvidia-smi`), so active
     training is never killed while forgotten idle GPUs self-terminate.
   - Runs a pre-shutdown artifact sync guard (`keep_paths` -> `keep_dest_dir`, e.g. mounted
     Google Drive) before shutting down so checkpoints are preserved.
2. Local cost hard circuit breaker:
   - Enforces per-runtime Spending Cap (`spending_cap_cu`) and account Balance Floor
     (`balance_floor_cu`) during background sweeps and status checks, automatically
     syncing `keep_paths` and stopping paid runtimes when a hard limit is breached.
"""

from __future__ import annotations

import base64
import inspect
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

from gpu_leases import GpuLeaseManager
from keepalive import append_hub_log
from notifications import send_macos_notification
from settings import (
    DEFAULT_KEEP_DEST_DIR,
    atomic_write_json,
    collect_preferences,
    file_lock,
    get_account_settings,
    get_data_dir,
    load_settings,
    normalize_account_id,
    resolve_account_id,
    update_settings,
)

logger = logging.getLogger("colabhub.watchdog")

MAX_WATCHDOG_EVENTS = 30
PRE_SHUTDOWN_WARNING_SEC = 60
_SAFE_REMOTE_PATH_RE = re.compile(r"^/[A-Za-z0-9_./@-]+$")


def is_in_quiet_hours(
    now_dt: Optional[datetime],
    start_hhmm: str,
    end_hhmm: str,
) -> bool:
    """Return True if local wall-clock time falls inside [start_hhmm, end_hhmm) (supports midnight wrap)."""
    m1 = re.fullmatch(r"(\d{1,2}):(\d{2})", (start_hhmm or "").strip())
    m2 = re.fullmatch(r"(\d{1,2}):(\d{2})", (end_hhmm or "").strip())
    if not m1 or not m2:
        return False
    sh, sm = int(m1.group(1)), int(m1.group(2))
    eh, em = int(m2.group(1)), int(m2.group(2))
    if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
        return False
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    if start_m == end_m:
        return False
    local_dt = (now_dt or datetime.now().astimezone()).astimezone()
    cur_m = local_dt.hour * 60 + local_dt.minute
    if start_m < end_m:
        return start_m <= cur_m < end_m
    return cur_m >= start_m or cur_m < end_m

# Self-contained pure-stdlib Python daemon deployed directly onto the Colab VM.
VM_WATCHDOG_SCRIPT = r'''#!/usr/bin/env python3
"""Antigravity-ColabHub cloud-side auto-stop watchdog (survives client disconnect/sleep)."""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path("/tmp/colabhub_watchdog")
STATE_PATH = BASE_DIR / "state.json"
LOG_PATH = BASE_DIR / "watchdog.log"
PID_PATH = BASE_DIR / "pid"
TRIGGERED_PATH = BASE_DIR / "triggered.json"
JOBS_DIR = Path("/tmp/colabhub_jobs")


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).isoformat()
    try:
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {msg}\n")
    except OSError:
        pass


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _is_pid_live(pid: int) -> bool:
    if pid <= 0:
        return False
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            raw = stat_path.read_text(encoding="utf-8", errors="replace")
            rparen = raw.rfind(")")
            if rparen >= 0:
                state = raw[rparen + 1 :].lstrip().split(" ", 1)[0]
                if state in ("Z", "X", "x"):
                    return False
        except OSError:
            pass
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def has_active_detached_job(now: float) -> bool:
    if not JOBS_DIR.is_dir():
        return False
    for job_dir in JOBS_DIR.iterdir():
        if not job_dir.is_dir():
            continue
        if (job_dir / "exit_code").is_file():
            continue
        pid_file = job_dir / "pid"
        if pid_file.is_file():
            try:
                pid = int(pid_file.read_text(encoding="utf-8").strip())
                if _is_pid_live(pid):
                    return True
            except Exception:
                pass
        eta_file = job_dir / "eta_until"
        if eta_file.is_file():
            try:
                eta_ts = float(eta_file.read_text(encoding="utf-8").strip())
                if eta_ts > now and not (job_dir / "exit_code").is_file():
                    return True
            except Exception:
                pass
    return False


def max_gpu_utilization() -> int:
    if not shutil.which("nvidia-smi"):
        return -1
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return -1
        vals = []
        for line in (proc.stdout or "").splitlines():
            s = line.strip()
            if s.isdigit():
                vals.append(int(s))
        return max(vals) if vals else 0
    except Exception:
        return -1


def cpu_utilization_pct() -> float:
    """Measure 1-second CPU utilization via /proc/stat for CPU-only Colab VMs."""
    try:
        def _read_stat():
            with open("/proc/stat", "r", encoding="utf-8") as fh:
                parts = [int(x) for x in fh.readline().split()[1:]]
            idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
            return sum(parts), idle

        t1, i1 = _read_stat()
        time.sleep(1.0)
        t2, i2 = _read_stat()
        dt = max(1, t2 - t1)
        di = max(0, i2 - i1)
        return round(((dt - di) / dt) * 100.0, 1)
    except Exception:
        return 0.0


def has_busy_jupyter_kernel() -> bool:
    """Best-effort check of local Jupyter kernels API for busy execution state (CPU fallback)."""
    import urllib.request

    for port in (8080, 9000, 8888):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/kernels", timeout=1.5) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(data, list) and any(
                    str(k.get("execution_state") or "").lower() == "busy" for k in data if isinstance(k, dict)
                ):
                    return True
        except Exception:
            continue
    return False


def sync_keep_paths(state: dict) -> list[str]:
    keep_paths = state.get("keep_paths") or []
    dest_root = str(state.get("keep_dest_dir") or "/content/drive/MyDrive/colabhub_keep").strip()
    if not keep_paths or not dest_root:
        return []
    dest_parent = Path(dest_root).parent
    if dest_root.startswith("/content/drive") and not Path("/content/drive/MyDrive").exists():
        log("Keep Plan skipped: /content/drive/MyDrive is not mounted")
        return []
    if not dest_parent.exists():
        try:
            dest_parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log(f"Keep Plan failed creating parent {dest_parent}: {exc}")
            return []
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    sess_name = str(state.get("session") or "runtime").replace("/", "_")
    target_dir = Path(dest_root) / f"{sess_name}_{stamp}"
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log(f"Keep Plan failed creating target dir {target_dir}: {exc}")
        return []
    synced = []
    src_items = [Path(str(raw_p).strip().rstrip("/") or "/") for raw_p in keep_paths if str(raw_p or "").strip()]
    name_counts: dict[str, int] = {}
    for _sp in src_items:
        name_counts[_sp.name] = name_counts.get(_sp.name, 0) + 1
    for src in src_items:
        if not src.exists():
            log(f"Keep Plan path missing: {src}")
            continue
        if name_counts.get(src.name, 0) > 1:
            rel_parts = [p for p in str(src).lstrip("/").split("/") if p and p not in (".", "..")]
            dst = target_dir.joinpath(*rel_parts) if rel_parts else (target_dir / src.name)
        else:
            dst = target_dir / src.name
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if shutil.which("rsync"):
                res = subprocess.run(
                    ["rsync", "-a", str(src), str(dst.parent) + "/"],
                    capture_output=True,
                    text=True,
                    timeout=180,
                    check=False,
                )
                if res.returncode != 0:
                    err_txt = (res.stderr or res.stdout or f"rc={res.returncode}").strip()[:200]
                    log(f"Keep Plan rsync failed for {src}: {err_txt}")
                    continue
            elif src.is_dir():
                shutil.copytree(src, dst, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dst)
            synced.append(str(src))
            log(f"Keep Plan synced {src} -> {dst}")
        except Exception as exc:
            log(f"Keep Plan error syncing {src}: {exc}")
    return synced


def trigger_self_destruct(reason: str, state: dict) -> None:
    log(f"TRIGGERING AUTO-STOP: reason={reason}")
    synced = sync_keep_paths(state)
    try:
        TRIGGERED_PATH.write_text(
            json.dumps(
                {
                    "reason": reason,
                    "triggered_at": datetime.now(timezone.utc).isoformat(),
                    "synced_paths": synced,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except OSError:
        pass
    # Attempt graceful Colab runtime termination so CCU billing halts even offline
    try:
        subprocess.run(
            [
                sys.executable,
                "-c",
                "from google.colab import runtime; runtime.unassign()",
            ],
            timeout=15,
            check=False,
        )
    except Exception:
        pass
    time.sleep(2)
    try:
        os.kill(1, signal.SIGTERM)
    except Exception:
        pass
    time.sleep(3)
    try:
        os.kill(1, signal.SIGKILL)
    except Exception:
        pass
    sys.exit(0)


def is_in_quiet_hours_vm(now_epoch: float, state: dict) -> bool:
    """Evaluate host-configured Quiet Hours inside the VM using host UTC offset seconds."""
    if not state.get("quiet_hours_enabled"):
        return False
    start_s = str(state.get("quiet_hours_start") or "").strip()
    end_s = str(state.get("quiet_hours_end") or "").strip()
    try:
        sh, sm = [int(x) for x in start_s.split(":", 1)]
        eh, em = [int(x) for x in end_s.split(":", 1)]
    except Exception:
        return False
    if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
        return False
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    if start_m == end_m:
        return False
    try:
        tz_off = int(state.get("quiet_tz_offset_sec") or 0)
    except (TypeError, ValueError):
        tz_off = 0
    local_dt = datetime.fromtimestamp(now_epoch + tz_off, tz=timezone.utc)
    cur_m = local_dt.hour * 60 + local_dt.minute
    if start_m < end_m:
        return start_m <= cur_m < end_m
    return cur_m >= start_m or cur_m < end_m


def is_vm_busy(now: float, state: dict, *, include_cpu: bool = True) -> bool:
    """Return True if detached jobs, GPU utilization, busy Jupyter kernel, or (optionally) CPU load are active."""
    if has_active_detached_job(now):
        return True
    gpu_thresh = int(state.get("gpu_idle_threshold_pct") or 5)
    gpu_u = max_gpu_utilization()
    if gpu_u >= 0:
        if (gpu_u >= gpu_thresh) or has_busy_jupyter_kernel():
            return True
        return (cpu_utilization_pct() >= 25.0) if include_cpu else False
    if has_busy_jupyter_kernel():
        return True
    return (cpu_utilization_pct() >= 15.0) if include_cpu else False


def _check_shutdown_cancelled(reason: str, init_cancel_seq: int) -> bool:
    fresh = load_state()
    if not fresh or not fresh.get("enabled", True):
        log("Pre-shutdown cancelled: watchdog disabled")
        return True
    if int(fresh.get("cancel_seq") or 0) > init_cancel_seq:
        log("Pre-shutdown cancelled by user cancel_seq")
        return True
    if reason == "max_runtime_deadline":
        new_dl = float(fresh.get("deadline_epoch") or 0)
        if new_dl <= 0 or new_dl > time.time() + 10:
            log("Pre-shutdown cancelled: deadline extended")
            return True
    if reason == "quiet_hours":
        if not fresh.get("quiet_hours_enabled"):
            log("Pre-shutdown cancelled: quiet hours disabled")
            return True
        if float(fresh.get("snooze_quiet_until") or 0) > time.time():
            log("Pre-shutdown cancelled: quiet hours snoozed")
            return True
    if reason.startswith("idle_timeout_"):
        if int(fresh.get("idle_stop_minutes") or 0) <= 0:
            log("Pre-shutdown cancelled: idle_stop_minutes disabled")
            return True
        if is_vm_busy(time.time(), fresh, include_cpu=False):
            log("Pre-shutdown cancelled: VM became active during idle grace period")
            return True
    return False


def wait_pre_shutdown_grace(reason: str, state: dict, grace_sec: int = 60) -> bool:
    """Write warning.json and wait up to 60s so user can cancel shutdown via updated state.json."""
    warn_path = BASE_DIR / "warning.json"
    init_cancel_seq = int(state.get("cancel_seq") or 0)
    cur_dl = float(state.get("deadline_epoch") or 0)

    already_warned = False
    if warn_path.is_file():
        try:
            prev_w = json.loads(warn_path.read_text(encoding="utf-8"))
            if isinstance(prev_w, dict) and prev_w.get("reason") == reason:
                if reason != "max_runtime_deadline" or abs(float(prev_w.get("deadline_epoch") or 0) - cur_dl) < 1.0:
                    already_warned = True
        except Exception:
            pass

    eff_grace = max(0, int(grace_sec))
    if eff_grace == 0 and not already_warned:
        eff_grace = min(max(1, int(state.get("pre_shutdown_grace_sec") or 60)), 60)

    shutdown_at = time.time() + eff_grace
    log(f"PRE-SHUTDOWN WARNING ({eff_grace}s buffer): reason={reason}")
    try:
        warn_path.write_text(
            json.dumps(
                {
                    "reason": reason,
                    "deadline_epoch": cur_dl,
                    "shutdown_at": shutdown_at,
                    "warned_at": datetime.now(timezone.utc).isoformat(),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except OSError:
        pass

    # Always reload state.json at least once even if eff_grace == 0
    if _check_shutdown_cancelled(reason, init_cancel_seq):
        warn_path.unlink(missing_ok=True)
        return False

    while time.time() < shutdown_at:
        time.sleep(min(2, max(0.05, shutdown_at - time.time())))
        if _check_shutdown_cancelled(reason, init_cancel_seq):
            warn_path.unlink(missing_ok=True)
            return False

    # Final state.json reload right before self-destruct so last-moment cancels/extends are honored
    if _check_shutdown_cancelled(reason, init_cancel_seq):
        warn_path.unlink(missing_ok=True)
        return False

    warn_path.unlink(missing_ok=True)
    return True


def main() -> None:
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    log(f"ColabHub VM watchdog started (pid={os.getpid()})")
    last_active = time.time()
    prev_idle_stop_min = 0

    while True:
        state = load_state()
        if not state or not state.get("enabled", True):
            log("Watchdog disabled in state.json; exiting cleanly.")
            break

        now = time.time()
        deadline = float(state.get("deadline_epoch") or 0)
        if deadline > 0 and now >= (deadline - 60):
            rem = max(0, int(deadline - now))
            if wait_pre_shutdown_grace("max_runtime_deadline", state, grace_sec=rem):
                if not _check_shutdown_cancelled("max_runtime_deadline", int(state.get("cancel_seq") or 0)):
                    trigger_self_destruct("max_runtime_deadline", load_state() or state)
                    return
            last_active = time.time()
            continue

        snooze_quiet_until = float(state.get("snooze_quiet_until") or 0)
        if is_in_quiet_hours_vm(now, state) and now >= snooze_quiet_until:
            if wait_pre_shutdown_grace("quiet_hours", state, grace_sec=60):
                trigger_self_destruct("quiet_hours", load_state() or state)
                return
            last_active = time.time()
            continue

        idle_stop_min = int(state.get("idle_stop_minutes") or 0)
        if idle_stop_min > 0 and prev_idle_stop_min <= 0:
            # Reset idle timer when idle_stop_minutes is freshly enabled
            last_active = now
        prev_idle_stop_min = idle_stop_min

        if idle_stop_min > 0:
            busy = is_vm_busy(now, state, include_cpu=True)
            if busy:
                last_active = now
            elif (now - last_active) >= idle_stop_min * 60:
                idle_reason = f"idle_timeout_{idle_stop_min}m"
                if wait_pre_shutdown_grace(idle_reason, state, grace_sec=60):
                    if not _check_shutdown_cancelled(idle_reason, int(state.get("cancel_seq") or 0)):
                        trigger_self_destruct(idle_reason, load_state() or state)
                        return
                last_active = time.time()
                continue

        time.sleep(15)


if __name__ == "__main__":
    main()
'''


def _send_macos_notification(title: str, body: str) -> None:
    send_macos_notification(title, body, sound="Basso")


def normalize_keep_paths(raw: Any) -> list[str]:
    """Validate and normalize remote keep_paths list (CSV string or list[str])."""
    if not raw:
        return []
    items = re.split(r"[,;\n]+", raw) if isinstance(raw, str) else list(raw)
    out: list[str] = []
    seen: set[str] = set()
    for it in items:
        p = str(it or "").strip().replace("\\", "/")
        if not p:
            continue
        if not p.startswith("/"):
            p = f"/content/{p.lstrip('./')}"
        p = re.sub(r"/{2,}", "/", p).rstrip("/") or "/"
        if ".." in p.split("/") or not _SAFE_REMOTE_PATH_RE.match(p):
            raise ValueError(f"非法的远端同步路径：{it}")
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def normalize_keep_dest_dir(raw: str = "") -> str:
    p = (raw or DEFAULT_KEEP_DEST_DIR).strip().replace("\\", "/")
    if not p:
        return DEFAULT_KEEP_DEST_DIR
    if not p.startswith("/"):
        p = f"/content/{p.lstrip('./')}"
    p = re.sub(r"/{2,}", "/", p).rstrip("/") or DEFAULT_KEEP_DEST_DIR
    if ".." in p.split("/") or not _SAFE_REMOTE_PATH_RE.match(p):
        raise ValueError(f"非法的同步目标目录：{raw}")
    return p


def build_deploy_watchdog_code(state_payload: dict[str, Any]) -> str:
    """Build safe Python snippet to deploy/update and start the detached VM watchdog (double-forked)."""
    script_b64 = base64.b64encode(VM_WATCHDOG_SCRIPT.encode("utf-8")).decode("ascii")
    state_b64 = base64.b64encode(
        json.dumps(state_payload, ensure_ascii=False, indent=2).encode("utf-8")
    ).decode("ascii")
    return f"""
import base64, json, os, signal, subprocess, sys
from pathlib import Path

_wd_dir = Path("/tmp/colabhub_watchdog")
_wd_dir.mkdir(parents=True, exist_ok=True)
_script = _wd_dir / "watchdog.py"
_state = _wd_dir / "state.json"
_pid_f = _wd_dir / "pid"
_log_f = _wd_dir / "watchdog.log"

_script.write_bytes(base64.b64decode("{script_b64}"))
_state_tmp = _wd_dir / "state.json.tmp"
_state_tmp.write_bytes(base64.b64decode("{state_b64}"))
os.replace(_state_tmp, _state)

def _pid_is_live(_p):
    if _p <= 0:
        return False
    _sp = Path(f"/proc/{{_p}}/stat")
    if _sp.is_file():
        try:
            _raw = _sp.read_text(encoding="utf-8", errors="replace")
            _rp = _raw.rfind(")")
            if _rp >= 0 and _raw[_rp + 1 :].lstrip().split(" ", 1)[0] in ("Z", "X", "x"):
                return False
        except OSError:
            pass
    try:
        os.kill(_p, 0)
        return True
    except OSError:
        return False

_alive_pid = None
if _pid_f.is_file():
    try:
        _p = int(_pid_f.read_text(encoding="utf-8").strip())
        if _pid_is_live(_p):
            _alive_pid = _p
    except Exception:
        _alive_pid = None

_enabled = bool(json.loads(_state.read_text(encoding="utf-8")).get("enabled", True))
if _enabled and _alive_pid is None:
    _launcher = (
        "import subprocess, sys; "
        "fh = open(sys.argv[2], 'a', encoding='utf-8'); "
        "p = subprocess.Popen([sys.executable, sys.argv[1]], stdin=subprocess.DEVNULL, "
        "stdout=fh, stderr=fh, start_new_session=True, close_fds=True); "
        "print(p.pid)"
    )
    _res = subprocess.run(
        [sys.executable, "-c", _launcher, str(_script), str(_log_f)],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    _pid_txt = (_res.stdout or "").strip().splitlines()[-1].strip()
    _alive_pid = int(_pid_txt) if _pid_txt.isdigit() else None
elif (not _enabled) and _alive_pid is not None:
    try:
        os.kill(_alive_pid, signal.SIGTERM)
    except Exception:
        pass
    try:
        _pid_f.unlink(missing_ok=True)
    except Exception:
        pass
    _alive_pid = None

print("__COLABHUB_WD__=" + json.dumps({{"ok": True, "enabled": _enabled, "pid": _alive_pid}}))
"""


def build_keep_plan_sync_code(keep_paths: list[str], keep_dest_dir: str, session_name: str) -> str:
    """Build a quick VM snippet to run Keep Plan artifact sync before local-initiated stop."""
    payload_b64 = base64.b64encode(
        json.dumps(
            {"keep_paths": keep_paths, "keep_dest_dir": keep_dest_dir, "session": session_name},
            ensure_ascii=False,
        ).encode("utf-8")
    ).decode("ascii")
    return f"""
import base64, json, shutil, subprocess
from datetime import datetime, timezone
from pathlib import Path

_cfg = json.loads(base64.b64decode("{payload_b64}").decode("utf-8"))
_paths = _cfg.get("keep_paths") or []
_dest = str(_cfg.get("keep_dest_dir") or "/content/drive/MyDrive/colabhub_keep")
_synced = []
_errors = []
if _paths and (not _dest.startswith("/content/drive") or Path("/content/drive/MyDrive").exists()):
    _stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    _sess = str(_cfg.get("session") or "runtime").replace("/", "_")
    _target = Path(_dest) / f"{{_sess}}_{{_stamp}}"
    _target.mkdir(parents=True, exist_ok=True)
    _src_items = [Path(str(_rp).strip().rstrip("/") or "/") for _rp in _paths if str(_rp or "").strip()]
    _name_counts = {{}}
    for _sp in _src_items:
        _name_counts[_sp.name] = _name_counts.get(_sp.name, 0) + 1
    for _src in _src_items:
        if not _src.exists():
            continue
        if _name_counts.get(_src.name, 0) > 1:
            _rel_parts = [p for p in str(_src).lstrip("/").split("/") if p and p not in (".", "..")]
            _dst = _target.joinpath(*_rel_parts) if _rel_parts else (_target / _src.name)
        else:
            _dst = _target / _src.name
        try:
            _dst.parent.mkdir(parents=True, exist_ok=True)
            if shutil.which("rsync"):
                _r = subprocess.run(["rsync", "-a", str(_src), str(_dst.parent) + "/"], capture_output=True, text=True, timeout=120, check=False)
                if _r.returncode != 0:
                    _errors.append(f"{{_src}}: rsync rc={{_r.returncode}} {{(_r.stderr or _r.stdout or '').strip()[:120]}}")
                    continue
            elif _src.is_dir():
                shutil.copytree(_src, _dst, dirs_exist_ok=True)
            else:
                shutil.copy2(_src, _dst)
            _synced.append(str(_src))
        except Exception as _e:
            _errors.append(f"{{_src}}: {{_e}}")
print("__COLABHUB_SYNC__=" + json.dumps({{"synced": _synced, "errors": _errors}}))
"""


class WatchdogManager:
    """Manages per-runtime VM watchdogs and local CU Spending Cap / Balance Floor circuit breakers."""

    def __init__(
        self,
        engine: Any,
        *,
        notify_fn: Callable[[str, str], None] = _send_macos_notification,
        lease_manager: Any = None,
    ) -> None:
        self._engine = engine
        self._notify_fn = notify_fn
        self._lease_manager = lease_manager if lease_manager is not None else GpuLeaseManager()
        self._lock = threading.RLock()
        self._events: list[dict[str, Any]] = []
        # Track first-seen timestamp & starting balance per active endpoint for Spending Cap math
        self._runtime_baselines: dict[str, dict[str, Any]] = {}
        # endpoint -> {"scope": account_id, "tripped_at": epoch} (bounded TTL prevents stuck breakers after crash/reload)
        self._tripped_endpoints: dict[str, dict[str, Any]] = {}
        # endpoint -> {endpoint, session, hardware, account_id, reason, kind, shutdown_at, notified}
        self._pending_warnings: dict[str, dict[str, Any]] = {}
        # endpoint -> epoch until which quiet-hours shutdown is snoozed after user cancellation
        self._snooze_quiet_until: dict[str, float] = {}

    TRIPPED_ENDPOINT_TTL_SEC = 180.0
    PENDING_WARNING_STALE_SEC = 180.0

    @staticmethod
    def _runtime_state_path() -> Path:
        return get_data_dir() / "watchdog_runtime.json"

    @staticmethod
    def _runtime_lock_path() -> Path:
        return get_data_dir() / ".watchdog_runtime.lock"

    def _load_runtime_state_locked(self) -> None:
        """Load cross-process runtime watchdog state from watchdog_runtime.json (caller holds lock + file_lock)."""
        p = self._runtime_state_path()
        if not p.is_file():
            self._runtime_baselines = {}
            self._tripped_endpoints = {}
            self._pending_warnings = {}
            self._snooze_quiet_until = {}
            return
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            rb = data.get("runtime_baselines")
            te = data.get("tripped_endpoints")
            pw = data.get("pending_warnings")
            sq = data.get("snooze_quiet_until")
            self._runtime_baselines = (
                {str(k): dict(v) for k, v in rb.items() if isinstance(v, dict)}
                if isinstance(rb, dict)
                else {}
            )
            loaded_tripped: dict[str, dict[str, Any]] = {}
            if isinstance(te, dict):
                for k, v in te.items():
                    ep_k = str(k)
                    if isinstance(v, dict):
                        loaded_tripped[ep_k] = {
                            "scope": str(v.get("scope") or ""),
                            "tripped_at": float(v.get("tripped_at") or 0.0),
                        }
                    else:
                        # Legacy string entries carry no timestamp -> treat as expired so stuck breakers self-heal
                        loaded_tripped[ep_k] = {
                            "scope": str(v or ""),
                            "tripped_at": 0.0,
                        }
            self._tripped_endpoints = loaded_tripped
            self._pending_warnings = (
                {str(k): dict(v) for k, v in pw.items() if isinstance(v, dict)}
                if isinstance(pw, dict)
                else {}
            )
            self._snooze_quiet_until = (
                {str(k): float(v) for k, v in sq.items() if isinstance(v, (int, float))}
                if isinstance(sq, dict)
                else {}
            )
        except Exception as exc:
            logger.debug("Failed reading watchdog_runtime.json: %s", exc)

    def _save_runtime_state_locked(self) -> None:
        """Atomically persist cross-process runtime watchdog state (caller holds lock + file_lock)."""
        payload = {
            "version": 1,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "runtime_baselines": self._runtime_baselines,
            "tripped_endpoints": self._tripped_endpoints,
            "pending_warnings": self._pending_warnings,
            "snooze_quiet_until": self._snooze_quiet_until,
        }
        try:
            atomic_write_json(self._runtime_state_path(), payload)
        except OSError as exc:
            logger.debug("Failed saving watchdog_runtime.json: %s", exc)

    @staticmethod
    def _resolve_validated_account(settings: dict[str, Any], account: str) -> str:
        """Resolve canonical account_id without ever injecting a phantom account into settings."""
        cleaned = (account or "").strip()
        accounts = settings.get("accounts")
        has_accounts = isinstance(accounts, dict) and len(accounts) > 0
        resolved = resolve_account_id(settings, cleaned, strict=False)
        if cleaned:
            if resolved:
                return normalize_account_id(resolved)
            if has_accounts:
                raise ValueError(f"未找到账号 '{cleaned}'，拒绝写入看门狗配置")
            return normalize_account_id(cleaned)
        return normalize_account_id(resolved)

    @staticmethod
    def _resolve_scope_non_strict(settings: dict[str, Any], account_id: str) -> str:
        cleaned = (account_id or "").strip()
        resolved = resolve_account_id(settings, cleaned, strict=False)
        if cleaned:
            return normalize_account_id(resolved or cleaned)
        return normalize_account_id(resolved)

    def has_urgent_pending(self, now_ts: Optional[float] = None) -> bool:
        """Return True if any non-expired 60s shutdown warning is active or any enabled deadline is within 120s."""
        now = now_ts if now_ts is not None else time.time()
        settings = load_settings()
        accts_map = settings.get("accounts")
        reg_aids: Optional[set[str]] = (
            {normalize_account_id(k) for k in accts_map.keys() if str(k).strip()}
            if isinstance(accts_map, dict) and len(accts_map) > 0
            else None
        )
        with self._lock:
            with file_lock(self._runtime_lock_path()):
                self._load_runtime_state_locked()
                pruned = False
                for ep, w in list(self._pending_warnings.items()):
                    if not isinstance(w, dict):
                        self._pending_warnings.pop(ep, None)
                        pruned = True
                        continue
                    sh_at = float(w.get("shutdown_at") or 0.0)
                    w_acct = normalize_account_id(w.get("account_id"))
                    is_expired = sh_at > 0.0 and (now - sh_at) > self.PENDING_WARNING_STALE_SEC
                    is_orphan = bool(reg_aids is not None and w_acct and w_acct not in reg_aids)
                    if is_expired or is_orphan:
                        self._pending_warnings.pop(ep, None)
                        pruned = True
                if pruned:
                    self._save_runtime_state_locked()
                if self._pending_warnings:
                    return True
        policies = settings.get("watchdog_policies")
        if isinstance(policies, dict):
            for pol in policies.values():
                if not isinstance(pol, dict) or not pol.get("enabled"):
                    continue
                pol_acct = normalize_account_id(pol.get("account_id"))
                if reg_aids is not None and pol_acct and pol_acct not in reg_aids:
                    continue
                dl = float(pol.get("deadline_epoch") or 0.0)
                if dl > 0 and (dl - now) <= 120.0:
                    return True
        return False

    def _exec_vm(
        self,
        session_state: Any,
        code: str,
        *,
        label: str,
        timeout: float,
        account: str = "",
    ) -> list[dict[str, Any]]:
        fn = self._engine._execute_on_session
        try:
            params = inspect.signature(fn).parameters
            if "no_history" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                return fn(
                    session_state,
                    code,
                    label=label,
                    timeout=timeout,
                    account=account,
                    no_history=True,
                )
        except (TypeError, ValueError):
            pass
        return fn(session_state, code, label=label, timeout=timeout, account=account)

    @staticmethod
    def _get_balance_floor(settings: dict[str, Any], account_id: str = "") -> float:
        acct_cfg = get_account_settings(settings, account_id)
        if "balance_floor_cu" in acct_cfg:
            raw = acct_cfg.get("balance_floor_cu")
        else:
            raw = settings.get("balance_floor_cu")
        if isinstance(raw, (int, float)) and 0.0 <= float(raw) <= 100000.0:
            return round(float(raw), 2)
        return 0.0

    def _record_event(self, message: str, level: str = "info") -> None:
        ev = {
            "time": datetime.now(timezone.utc).isoformat(),
            "level": level,
            "message": message,
        }
        with self._lock:
            self._events.insert(0, ev)
            del self._events[MAX_WATCHDOG_EVENTS:]
        append_hub_log(level, "watchdog", message)

    def _load_policies(self) -> dict[str, dict[str, Any]]:
        raw = load_settings().get("watchdog_policies")
        return dict(raw) if isinstance(raw, dict) else {}

    def _save_policy(self, endpoint: str, policy: Optional[dict[str, Any]]) -> None:
        def _mut(s: dict[str, Any]) -> None:
            pols = s.get("watchdog_policies")
            if not isinstance(pols, dict):
                pols = {}
                s["watchdog_policies"] = pols
            if policy is None:
                pols.pop(endpoint, None)
            else:
                pols[endpoint] = policy

        update_settings(_mut)

    def clear_endpoint(self, endpoint: str) -> None:
        ep = (endpoint or "").strip()
        if not ep:
            return
        with self._lock:
            with file_lock(self._runtime_lock_path()):
                self._load_runtime_state_locked()
                self._runtime_baselines.pop(ep, None)
                self._tripped_endpoints.pop(ep, None)
                self._pending_warnings.pop(ep, None)
                self._snooze_quiet_until.pop(ep, None)
                self._save_runtime_state_locked()
        try:
            self._save_policy(ep, None)
        except OSError:
            pass

    def clear_for_account(self, account_id: str) -> None:
        """Clear runtime watchdog state (warnings, baselines, tripped, snoozes) for a signed-out account."""
        scope = normalize_account_id(account_id)
        if not scope:
            return
        removed_eps: set[str] = set()
        try:
            for ep, pol in self._load_policies().items():
                if isinstance(pol, dict) and normalize_account_id(pol.get("account_id")) == scope:
                    removed_eps.add(ep)
        except Exception:
            pass
        with self._lock:
            with file_lock(self._runtime_lock_path()):
                self._load_runtime_state_locked()
                for ep, w in list(self._pending_warnings.items()):
                    if isinstance(w, dict) and normalize_account_id(w.get("account_id")) == scope:
                        self._pending_warnings.pop(ep, None)
                        removed_eps.add(ep)
                for ep, b in list(self._runtime_baselines.items()):
                    if isinstance(b, dict) and normalize_account_id(b.get("account_id")) == scope:
                        self._runtime_baselines.pop(ep, None)
                        removed_eps.add(ep)
                for ep, t in list(self._tripped_endpoints.items()):
                    t_scope = normalize_account_id(
                        t.get("scope") if isinstance(t, dict) else str(t or "")
                    )
                    if t_scope == scope or ep in removed_eps:
                        self._tripped_endpoints.pop(ep, None)
                        removed_eps.add(ep)
                for ep in removed_eps:
                    self._snooze_quiet_until.pop(ep, None)
                self._save_runtime_state_locked()

    def cancel_pending_shutdown(
        self,
        *,
        session: str = "",
        account: str = "",
        snooze_minutes: int = 30,
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        """Cancel an imminent 60s pre-shutdown warning, bump cancel_seq on VM, and snooze for +30m."""
        now = now_ts if now_ts is not None else time.time()
        snooze_m = max(5, min(240, int(snooze_minutes or 30)))
        acct_scope = self._resolve_validated_account(load_settings(), account)
        s, _ = self._engine.resolve_or_create_session(
            session=session, auto_create=False, account=account
        )
        ep = s.endpoint
        with self._lock:
            with file_lock(self._runtime_lock_path()):
                self._load_runtime_state_locked()
                prev_warn = self._pending_warnings.pop(ep, None)
                self._tripped_endpoints.pop(ep, None)
                prev_snooze = float(self._snooze_quiet_until.get(ep) or 0.0)
                new_snooze = max(prev_snooze, now + snooze_m * 60.0)
                self._snooze_quiet_until[ep] = new_snooze
                self._save_runtime_state_locked()

        existing = self._load_policies().get(ep) or {}
        vm_result: dict[str, Any] = {
            "ok": True,
            "enabled": bool(existing.get("enabled", False)),
            "pid": existing.get("vm_pid"),
        }
        vm_synced = True
        vm_sync_error = ""
        if existing:
            cancel_seq = int(existing.get("cancel_seq") or 0) + 1
            dl = float(existing.get("deadline_epoch") or 0.0)
            new_dl = dl
            if dl > 0 and (dl - now) <= 600:
                # Never shorten an existing deadline that is already further out than snooze_m
                new_dl = max(dl, now + snooze_m * 60.0)
            updated = {
                **existing,
                "cancel_seq": cancel_seq,
                "deadline_epoch": new_dl,
                "deadline_iso": (
                    datetime.fromtimestamp(new_dl, tz=timezone.utc).isoformat() if new_dl > 0 else ""
                ),
                "max_runtime_minutes": (
                    max(1, int(round((new_dl - now) / 60.0))) if new_dl > 0 else int(existing.get("max_runtime_minutes") or 0)
                ),
                "snooze_quiet_until": new_snooze,
                "updated_at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
            }
            try:
                vm_result = self._deploy_policy_to_vm(s, updated, account=account)
                updated["vm_pid"] = vm_result.get("pid")
            except Exception as exc:
                vm_synced = False
                vm_sync_error = str(exc)[:240]
                vm_result = {
                    "ok": False,
                    "enabled": bool(updated.get("enabled", False)),
                    "pid": existing.get("vm_pid"),
                    "error": vm_sync_error,
                }
                logger.warning("VM cancel_seq push failed for %s: %s", ep, exc)
                self._record_event(
                    f"[{s.name}] 本机已取消/顺延关机，但同步取消信号到云端 VM 失败（Kernel 可能正忙）：{vm_sync_error}",
                    "warn",
                )
            self._save_policy(ep, updated)

        reason_label = prev_warn.get("reason") if isinstance(prev_warn, dict) else "本次定时/静默关机"
        self._record_event(
            f"[{s.name}] 已取消即将执行的关机（{reason_label}），已顺延/静默缓冲 +{snooze_m} 分钟",
            "info",
        )
        res: dict[str, Any] = {
            "ok": True,
            "session": s.name,
            "endpoint": ep,
            "cancelled": True,
            "snooze_minutes": snooze_m,
            "vm": vm_result,
            "vm_synced": vm_synced,
            "vm_sync_error": vm_sync_error,
            **self.get_status(account_id=acct_scope, now_ts=now),
        }
        if not vm_synced:
            res["warning"] = (
                f"本机已保留 +{snooze_m} 分钟缓冲，但未能同步取消信号至云端 VM 看门狗（可能因 Kernel 正忙）：{vm_sync_error}。"
                "若云端倒计时已启动，请在 Kernel 空闲后重试取消或延长。"
            )
        return res

    def _deploy_policy_to_vm(
        self,
        session_state: Any,
        policy: dict[str, Any],
        *,
        account: str = "",
    ) -> dict[str, Any]:
        prefs = collect_preferences(load_settings())
        local_offset = datetime.now().astimezone().utcoffset()
        tz_offset_sec = int(local_offset.total_seconds()) if local_offset is not None else 0
        ep = str(policy.get("endpoint") or getattr(session_state, "endpoint", "") or "")
        snooze_until = float(policy.get("snooze_quiet_until") or 0.0)
        if ep:
            with self._lock:
                with file_lock(self._runtime_lock_path()):
                    self._load_runtime_state_locked()
                    snooze_until = max(snooze_until, float(self._snooze_quiet_until.get(ep) or 0.0))
        vm_payload = {
            **policy,
            "quiet_hours_enabled": bool(prefs.get("quiet_hours_enabled", False)),
            "quiet_hours_start": str(prefs.get("quiet_hours_start") or "02:00"),
            "quiet_hours_end": str(prefs.get("quiet_hours_end") or "07:00"),
            "quiet_tz_offset_sec": tz_offset_sec,
            "snooze_quiet_until": snooze_until,
        }
        code = build_deploy_watchdog_code(vm_payload)
        raw_outputs = self._exec_vm(
            session_state,
            code,
            label="watchdog-deploy",
            timeout=30.0,
            account=account,
        )
        text = "".join(
            str(o.get("text") or "")
            for o in (raw_outputs or [])
            if o.get("output_type") == "stream"
        )
        m = re.search(r"__COLABHUB_WD__=(\{.*\})", text)
        if m:
            try:
                return json.loads(m.group(1))
            except ValueError:
                pass
        return {"ok": True, "enabled": bool(policy.get("enabled", True)), "pid": None}

    def sync_quiet_hours_to_active_vms(self) -> dict[str, Any]:
        """Best-effort push of updated quiet_hours_* preferences to all active cloud VM watchdogs."""
        policies = self._load_policies()
        synced: list[str] = []
        failed: dict[str, str] = {}
        for ep, pol in policies.items():
            if not isinstance(pol, dict) or not pol.get("enabled"):
                continue
            acct = str(pol.get("account_id") or "")
            try:
                s, _ = self._engine.resolve_or_create_session(
                    session=ep, auto_create=False, account=acct
                )
                self._deploy_policy_to_vm(s, pol, account=acct)
                synced.append(ep)
            except Exception as exc:
                failed[ep] = str(exc)[:180]
                logger.debug("Quiet-hours VM watchdog sync skipped for %s: %s", ep, exc)
        return {"synced": synced, "failed": failed}

    def configure(
        self,
        *,
        session: str = "",
        account: str = "",
        max_runtime_minutes: Optional[int] = None,
        idle_stop_minutes: Optional[int] = None,
        spending_cap_cu: Optional[float] = None,
        balance_floor_cu: Optional[float] = None,
        keep_paths: Any = None,
        keep_dest_dir: Optional[str] = None,
        keep_local_dir: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        """Configure cloud-side VM watchdog and/or account cost circuit breakers."""
        now = now_ts if now_ts is not None else time.time()
        settings_now = load_settings()
        acct_scope = self._resolve_validated_account(settings_now, account)

        # Update account-scoped balance floor if provided (never inject a phantom account)
        if balance_floor_cu is not None:
            floor_val = round(max(0.0, min(100000.0, float(balance_floor_cu))), 2)

            def _mut_floor(s: dict[str, Any]) -> None:
                accounts_map = s.get("accounts")
                if isinstance(accounts_map, dict) and accounts_map:
                    target_aid = resolve_account_id(s, acct_scope, strict=False)
                    if not target_aid or not isinstance(accounts_map.get(target_aid), dict):
                        raise ValueError(f"未找到账号 '{account or acct_scope}'，无法更新余额熔断底线")
                    accounts_map[target_aid]["balance_floor_cu"] = floor_val
                else:
                    s["balance_floor_cu"] = floor_val

            update_settings(_mut_floor)
            self._record_event(
                f"账户余额熔断底线已设为 {floor_val:.2f} CU"
                if floor_val > 0
                else "账户余额熔断底线已关闭",
                "info",
            )

        has_runtime_cfg = any(
            v is not None
            for v in (
                max_runtime_minutes,
                idle_stop_minutes,
                spending_cap_cu,
                keep_paths,
                keep_dest_dir,
                keep_local_dir,
            )
        )
        if not has_runtime_cfg:
            return {"ok": True, **self.get_status(account_id=acct_scope, now_ts=now)}

        s, _ = self._engine.resolve_or_create_session(
            session=session, auto_create=False, account=account
        )
        existing = self._load_policies().get(s.endpoint) or {}
        prefs = collect_preferences(load_settings())

        max_min = (
            max(0, min(1440, int(max_runtime_minutes)))
            if max_runtime_minutes is not None
            else int(existing.get("max_runtime_minutes") or 0)
        )
        idle_min = (
            max(0, min(720, int(idle_stop_minutes)))
            if idle_stop_minutes is not None
            else int(existing.get("idle_stop_minutes") or 0)
        )
        cap_cu = (
            round(max(0.0, min(100000.0, float(spending_cap_cu))), 2)
            if spending_cap_cu is not None
            else float(existing.get("spending_cap_cu") or 0.0)
        )
        paths = (
            normalize_keep_paths(keep_paths)
            if keep_paths is not None
            else list(existing.get("keep_paths") or normalize_keep_paths(prefs.get("default_keep_paths")))
        )
        dest_dir = (
            normalize_keep_dest_dir(keep_dest_dir)
            if keep_dest_dir is not None
            else str(existing.get("keep_dest_dir") or prefs.get("default_keep_dest_dir") or DEFAULT_KEEP_DEST_DIR)
        )
        local_pull_dir = (
            str(keep_local_dir).strip()
            if keep_local_dir is not None
            else str(existing.get("keep_local_dir") or prefs.get("default_keep_local_dir") or "").strip()
        )

        if max_runtime_minutes is not None:
            deadline_epoch = (now + max_min * 60.0) if max_min > 0 else 0.0
        else:
            existing_dl = float(existing.get("deadline_epoch") or 0.0)
            deadline_epoch = existing_dl if (max_min > 0 and existing_dl > 0) else (
                (now + max_min * 60.0) if max_min > 0 else 0.0
            )
        enabled = bool(max_min > 0 or idle_min > 0 or cap_cu > 0)
        default_paths = normalize_keep_paths(prefs.get("default_keep_paths"))
        default_dest = str(prefs.get("default_keep_dest_dir") or DEFAULT_KEEP_DEST_DIR)
        default_local = str(prefs.get("default_keep_local_dir") or "").strip()
        explicit_keep_arg = any(v is not None for v in (keep_paths, keep_dest_dir, keep_local_dir))
        has_keep_data = bool(
            paths
            or (dest_dir and dest_dir != DEFAULT_KEEP_DEST_DIR)
            or local_pull_dir
        )
        has_custom_keep = bool(
            (paths and (explicit_keep_arg or paths != default_paths))
            or (dest_dir and dest_dir != DEFAULT_KEEP_DEST_DIR and (explicit_keep_arg or dest_dir != default_dest))
            or (local_pull_dir and (explicit_keep_arg or local_pull_dir != default_local))
        )
        was_keep_only = bool(existing and not existing.get("enabled") and has_keep_data)
        has_policy_data = bool(enabled or has_custom_keep or was_keep_only)

        policy: dict[str, Any] = {
            "endpoint": s.endpoint,
            "session": s.name,
            "account_id": acct_scope,
            "enabled": enabled,
            "cancel_seq": int(existing.get("cancel_seq") or 0),
            "max_runtime_minutes": max_min,
            "deadline_epoch": deadline_epoch,
            "deadline_iso": (
                datetime.fromtimestamp(deadline_epoch, tz=timezone.utc).isoformat()
                if deadline_epoch > 0
                else ""
            ),
            "idle_stop_minutes": idle_min,
            "gpu_idle_threshold_pct": 5,
            "spending_cap_cu": cap_cu,
            "keep_paths": paths,
            "keep_dest_dir": dest_dir,
            "keep_local_dir": local_pull_dir,
            "updated_at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
        }

        vm_result = {"ok": True, "enabled": enabled, "pid": None}
        if max_min > 0 or idle_min > 0 or existing.get("vm_pid") or (enabled and bool(prefs.get("quiet_hours_enabled"))):
            vm_result = self._deploy_policy_to_vm(s, policy, account=account)
            policy["vm_pid"] = vm_result.get("pid")

        self._save_policy(s.endpoint, policy if has_policy_data else None)
        with self._lock:
            with file_lock(self._runtime_lock_path()):
                self._load_runtime_state_locked()
                self._pending_warnings.pop(s.endpoint, None)
                self._tripped_endpoints.pop(s.endpoint, None)
                if s.endpoint not in self._runtime_baselines:
                    self._runtime_baselines[s.endpoint] = {
                        "account_id": acct_scope,
                        "started_ts": now,
                        "start_balance": None,
                        "last_ts": now,
                        "estimated_spent_cu": 0.0,
                        "had_concurrent_siblings": False,
                    }
                self._save_runtime_state_locked()

        parts = []
        if max_min > 0:
            parts.append(f"定时关机 {max_min}m")
        if idle_min > 0:
            parts.append(f"闲置 {idle_min}m 自动停机")
        if cap_cu > 0:
            parts.append(f"消费上限 {cap_cu:.2f} CU")
        if paths:
            parts.append(f"停机前同步 {len(paths)} 项产物")
        summary = " · ".join(parts) if parts else "已关闭看门狗"
        self._record_event(f"[{s.name}] 看门狗已更新：{summary}", "info")

        return {
            "ok": True,
            "session": s.name,
            "endpoint": s.endpoint,
            "policy": self._format_policy_view(policy, now=now),
            "vm": vm_result,
            **self.get_status(account_id=acct_scope, now_ts=now),
        }

    def extend(
        self,
        *,
        session: str = "",
        account: str = "",
        extend_hours: float = 2.0,
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        """One-click extend scheduled VM shutdown deadline (default +2h)."""
        now = now_ts if now_ts is not None else time.time()
        hrs = max(0.25, min(24.0, float(extend_hours or 2.0)))
        acct_scope = self._resolve_validated_account(load_settings(), account)
        s, _ = self._engine.resolve_or_create_session(
            session=session, auto_create=False, account=account
        )
        existing = self._load_policies().get(s.endpoint) or {}
        prefs = collect_preferences(load_settings())
        base_epoch = max(now, float(existing.get("deadline_epoch") or now))
        new_deadline = base_epoch + hrs * 3600.0
        remaining_min = max(1, int(round((new_deadline - now) / 60.0)))

        policy = {
            **existing,
            "endpoint": s.endpoint,
            "session": s.name,
            "account_id": acct_scope or normalize_account_id(existing.get("account_id")),
            "enabled": True,
            "cancel_seq": int(existing.get("cancel_seq") or 0),
            "max_runtime_minutes": remaining_min,
            "deadline_epoch": new_deadline,
            "deadline_iso": datetime.fromtimestamp(new_deadline, tz=timezone.utc).isoformat(),
            "idle_stop_minutes": int(existing.get("idle_stop_minutes") or 0),
            "gpu_idle_threshold_pct": int(existing.get("gpu_idle_threshold_pct") or 5),
            "spending_cap_cu": float(existing.get("spending_cap_cu") or 0.0),
            "keep_paths": list(
                existing.get("keep_paths") or normalize_keep_paths(prefs.get("default_keep_paths"))
            ),
            "keep_dest_dir": str(
                existing.get("keep_dest_dir") or prefs.get("default_keep_dest_dir") or DEFAULT_KEEP_DEST_DIR
            ),
            "keep_local_dir": str(
                existing.get("keep_local_dir") or prefs.get("default_keep_local_dir") or ""
            ).strip(),
            "updated_at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
        }
        vm_result = self._deploy_policy_to_vm(s, policy, account=account)
        policy["vm_pid"] = vm_result.get("pid")
        self._save_policy(s.endpoint, policy)
        with self._lock:
            with file_lock(self._runtime_lock_path()):
                self._load_runtime_state_locked()
                self._pending_warnings.pop(s.endpoint, None)
                self._tripped_endpoints.pop(s.endpoint, None)
                self._save_runtime_state_locked()

        self._record_event(
            f"[{s.name}] 看门狗定时关机已延长 +{hrs:g}h（新剩余 {remaining_min} 分钟）",
            "info",
        )
        return {
            "ok": True,
            "session": s.name,
            "endpoint": s.endpoint,
            "extended_hours": hrs,
            "policy": self._format_policy_view(policy, now=now),
            "vm": vm_result,
            **self.get_status(account_id=acct_scope, now_ts=now),
        }

    def disable(
        self,
        *,
        session: str = "",
        account: str = "",
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        """Disable and cleanly stop the cloud VM watchdog for a runtime."""
        now = now_ts if now_ts is not None else time.time()
        acct_scope = self._resolve_validated_account(load_settings(), account)
        s, _ = self._engine.resolve_or_create_session(
            session=session, auto_create=False, account=account
        )
        off_policy = {
            "endpoint": s.endpoint,
            "session": s.name,
            "enabled": False,
            "deadline_epoch": 0.0,
            "idle_stop_minutes": 0,
            "spending_cap_cu": 0.0,
            "keep_paths": [],
            "keep_dest_dir": DEFAULT_KEEP_DEST_DIR,
        }
        vm_result: dict[str, Any] = {"ok": True, "enabled": False, "pid": None}
        vm_synced = True
        vm_sync_error = ""
        try:
            vm_result = self._deploy_policy_to_vm(s, off_policy, account=account)
        except Exception as exc:
            vm_synced = False
            vm_sync_error = str(exc)[:240]
            vm_result = {"ok": False, "enabled": False, "pid": None, "error": vm_sync_error}
            logger.warning("VM watchdog disable sync failed for %s: %s", s.endpoint, exc)
            self._record_event(
                f"[{s.name}] 已关闭本地看门狗策略，但通知云端 VM 停用看门狗失败（Kernel 可能正忙）：{vm_sync_error}",
                "warn",
            )
        self._save_policy(s.endpoint, None)
        with self._lock:
            with file_lock(self._runtime_lock_path()):
                self._load_runtime_state_locked()
                self._pending_warnings.pop(s.endpoint, None)
                self._tripped_endpoints.pop(s.endpoint, None)
                self._save_runtime_state_locked()
        self._record_event(f"[{s.name}] 已关闭自动停机看门狗", "info")
        res: dict[str, Any] = {
            "ok": True,
            "session": s.name,
            "endpoint": s.endpoint,
            "vm": vm_result,
            "vm_synced": vm_synced,
            "vm_sync_error": vm_sync_error,
            **self.get_status(account_id=acct_scope, now_ts=now),
        }
        if not vm_synced:
            res["warning"] = (
                f"本地看门狗策略已关闭，但未能通知云端 VM 进程退出（可能因 Kernel 正忙）：{vm_sync_error}。"
                "请在 Kernel 空闲后再次执行关闭以确保云端进程已停用。"
            )
        return res

    def _run_keep_plan_best_effort(
        self,
        endpoint: str,
        session_name: str,
        keep_paths: list[str],
        keep_dest_dir: str,
        account_id: str,
        keep_local_dir: str = "",
    ) -> list[str]:
        if not keep_paths:
            return []
        synced: list[str] = []
        # 1. Cloud Drive / remote directory sync
        if keep_dest_dir:
            try:
                s, _ = self._engine.resolve_or_create_session(
                    session=session_name or endpoint, auto_create=False, account=account_id
                )
                code = build_keep_plan_sync_code(keep_paths, keep_dest_dir, s.name)
                outs = self._exec_vm(
                    s, code, label="keep-plan-sync", timeout=90.0, account=account_id
                )
                text = "".join(
                    str(o.get("text") or "") for o in (outs or []) if o.get("output_type") == "stream"
                )
                m = re.search(r"__COLABHUB_SYNC__=(\{.*\})", text)
                if m:
                    data = json.loads(m.group(1))
                    synced.extend(list(data.get("synced") or []))
            except Exception as exc:
                logger.warning("Keep Plan Drive sync failed for %s: %s", endpoint, exc)

        # 2. Local Mac pull-back (P1-5: works even when Google Drive is NOT mounted!)
        clean_local = (keep_local_dir or "").strip()
        if clean_local and hasattr(self._engine, "download_file"):
            from pathlib import Path

            stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            safe_sess = re.sub(r"[^A-Za-z0-9_.-]+", "_", session_name or endpoint)
            dest_root = Path(clean_local).expanduser().resolve() / f"{safe_sess}_{stamp}"
            try:
                dest_root.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                logger.warning("Keep Plan local dir create failed (%s): %s", dest_root, exc)
                return synced
            name_counts: dict[str, int] = {}
            for rp in keep_paths:
                bn = Path(str(rp).strip().rstrip("/") or "/").name
                name_counts[bn] = name_counts.get(bn, 0) + 1
            for rp in keep_paths:
                try:
                    clean_rp = str(rp).strip().rstrip("/") or "/"
                    bn = Path(clean_rp).name
                    if name_counts.get(bn, 0) > 1:
                        rel_parts = [
                            p for p in clean_rp.lstrip("/").split("/") if p and p not in (".", "..")
                        ]
                        parent_parts = rel_parts[:-1]
                        item_dest = dest_root.joinpath(*parent_parts) if parent_parts else dest_root
                        item_dest.mkdir(parents=True, exist_ok=True)
                    else:
                        item_dest = dest_root
                    self._engine.download_file(
                        remote_path=rp,
                        local_path=str(item_dest),
                        session=session_name or endpoint,
                        account=account_id,
                    )
                    synced.append(f"local:{rp}")
                except Exception as exc:
                    logger.warning("Keep Plan local pull failed for %s: %s", rp, exc)
        return synced

    @staticmethod
    def _read_vm_warning_via_contents_api(
        proxy_url: str,
        proxy_token: str,
        *,
        timeout: float = 4.0,
    ) -> Optional[dict[str, Any]]:
        """Read /tmp/colabhub_watchdog/warning.json via non-executing Jupyter Contents HTTP API."""
        base = (proxy_url or "").rstrip("/")
        token = (proxy_token or "").strip()
        if not base or not token:
            return None
        from auth_adapter import create_proxied_session

        sess = create_proxied_session()
        try:
            url = f"{base}/api/contents/tmp/colabhub_watchdog/warning.json"
            headers = {
                "X-Colab-Runtime-Proxy-Token": token,
                "X-Colab-Client-Agent": "colab-cli",
            }
            params = {
                "content": "1",
                "type": "file",
                "authuser": "0",
                "colab-runtime-proxy-token": token,
            }
            resp = sess.get(url, headers=headers, params=params, timeout=timeout)
            if getattr(resp, "status_code", None) == 404:
                return None
            if not getattr(resp, "ok", False):
                return None
            payload = resp.json()
            if not isinstance(payload, dict):
                return None
            raw_content = payload.get("content")
            fmt = str(payload.get("format") or "").lower()
            if isinstance(raw_content, dict):
                parsed = raw_content
            elif fmt == "base64" and isinstance(raw_content, str):
                parsed = json.loads(base64.b64decode(raw_content).decode("utf-8"))
            elif isinstance(raw_content, str) and raw_content.strip():
                parsed = json.loads(raw_content)
            else:
                return None
            return parsed if isinstance(parsed, dict) and parsed.get("reason") else None
        finally:
            close_fn = getattr(sess, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    def poll_vm_warnings(
        self,
        assignments_data: list[dict[str, Any]],
        *,
        account_id: str = "",
    ) -> dict[str, dict[str, Any]]:
        """Non-blockingly inspect /tmp/colabhub_watchdog/warning.json on idle VMs via Contents REST API (zero kernel execution)."""
        policies = self._load_policies()
        found: dict[str, dict[str, Any]] = {}
        for a in assignments_data:
            ep = str(a.get("endpoint") or "")
            if not ep:
                continue
            if isinstance(a.get("vm_warning"), dict):
                found[ep] = dict(a["vm_warning"])
                continue
            pol = policies.get(ep)
            idle_min = int((pol or {}).get("idle_stop_minutes") or (pol or {}).get("idle_timeout_minutes") or 0)
            if not (isinstance(pol, dict) and pol.get("enabled") and idle_min > 0):
                continue
            # Skip only when kernel is explicitly busy so we never disturb active training;
            # still poll VMs whose kernel_status is idle, ready, None, or "".
            if str(a.get("kernel_status") or "").strip().lower() == "busy":
                continue
            try:
                s, _ = self._engine.resolve_or_create_session(
                    session=ep, auto_create=False, account=account_id
                )
                refresh_fn = getattr(self._engine, "_refresh_session_token_if_needed", None)
                if callable(refresh_fn) and getattr(s, "url", None) and getattr(s, "token", None):
                    try:
                        s = refresh_fn(s, account=account_id)
                    except Exception:
                        pass
                proxy_url = str(getattr(s, "url", "") or a.get("proxy_url") or "").strip()
                proxy_token = str(getattr(s, "token", "") or "").strip()
                if proxy_url and proxy_token:
                    parsed = self._read_vm_warning_via_contents_api(
                        proxy_url, proxy_token, timeout=4.0
                    )
                    if parsed:
                        a["vm_warning"] = parsed
                        found[ep] = parsed
                    continue
                # Fallback only for bare session stubs lacking proxy url/token (e.g. unit-test doubles)
                code = (
                    "from pathlib import Path\n"
                    "_p = Path('/tmp/colabhub_watchdog/warning.json')\n"
                    "print('__COLABHUB_VM_WARN__=' + (_p.read_text(encoding='utf-8').strip() if _p.is_file() else 'null'))\n"
                )
                outs = self._exec_vm(
                    s, code, label="watchdog-poll-warn", timeout=6.0, account=account_id
                )
                txt = "".join(
                    str(o.get("text") or "") for o in (outs or []) if o.get("output_type") == "stream"
                )
                m = re.search(r"__COLABHUB_VM_WARN__=(\{.*\})", txt)
                if m:
                    parsed = json.loads(m.group(1))
                    if isinstance(parsed, dict) and parsed.get("reason"):
                        a["vm_warning"] = parsed
                        found[ep] = parsed
            except Exception as exc:
                logger.debug("Non-blocking VM warning probe skipped for %s: %s", ep, exc)
        return found

    def evaluate_cost_breakers(
        self,
        assignments_data: list[dict[str, Any]],
        usage_data: Optional[dict[str, Any]],
        *,
        account_id: str = "",
        now_ts: Optional[float] = None,
        stop_fn: Optional[Callable[[str, str], Any]] = None,
    ) -> dict[str, Any]:
        """Annotate assignments with watchdog status & enforce Spending Cap / Balance Floor hard stops."""
        now = now_ts if now_ts is not None else time.time()
        settings = load_settings()
        scope = self._resolve_scope_non_strict(settings, account_id)
        prefs = collect_preferences(settings)
        policies = self._load_policies()
        balance_floor = self._get_balance_floor(settings, scope)
        default_cap = float(prefs.get("default_spending_cap_cu") or 0.0)
        default_keep_paths = normalize_keep_paths(prefs.get("default_keep_paths") or "")
        default_keep_dest = str(prefs.get("default_keep_dest_dir") or DEFAULT_KEEP_DEST_DIR)
        default_keep_local = str(prefs.get("default_keep_local_dir") or "").strip()
        quiet_enabled = bool(prefs.get("quiet_hours_enabled", False))
        quiet_start = str(prefs.get("quiet_hours_start") or "02:00")
        quiet_end = str(prefs.get("quiet_hours_end") or "07:00")
        local_now_dt = datetime.fromtimestamp(now, tz=timezone.utc).astimezone()
        in_quiet = quiet_enabled and is_in_quiet_hours(local_now_dt, quiet_start, quiet_end)

        # Non-blockingly gather VM idle warnings on idle kernels if present
        self.poll_vm_warnings(assignments_data, account_id=account_id)

        # Snapshot active GPU leases once so Quiet Hours warnings can surface active lease owners
        active_leases: dict[str, dict[str, Any]] = {}
        try:
            active_leases = self._lease_manager.list_leases(now_ts=now)
        except Exception:
            active_leases = {}

        balance = usage_data.get("balance") if isinstance(usage_data, dict) else None
        has_balance = isinstance(balance, (int, float))
        balance_val = float(balance) if has_balance else None

        active_eps = {str(a.get("endpoint") or "") for a in assignments_data}
        has_concurrent = len(active_eps) > 1
        pending_notifs: list[tuple[str, str, str, str]] = []
        stop_candidates: list[dict[str, Any]] = []

        with self._lock:
            with file_lock(self._runtime_lock_path()):
                self._load_runtime_state_locked()
                for ep, base_rec in list(self._runtime_baselines.items()):
                    rec_scope = normalize_account_id(base_rec.get("account_id"))
                    if rec_scope != scope:
                        continue
                    if ep not in active_eps:
                        self._runtime_baselines.pop(ep, None)
                        self._tripped_endpoints.pop(ep, None)
                for ep, trip_info in list(self._tripped_endpoints.items()):
                    if isinstance(trip_info, dict):
                        trip_scope = normalize_account_id(trip_info.get("scope"))
                        tripped_at = float(trip_info.get("tripped_at") or 0.0)
                    else:
                        trip_scope = normalize_account_id(str(trip_info or ""))
                        tripped_at = 0.0
                    # Expire legacy/stale tripped entries (>180s) so crash/reload during Keep Plan rsync never locks out breakers
                    if tripped_at <= 0.0 or (now - tripped_at) > self.TRIPPED_ENDPOINT_TTL_SEC:
                        self._tripped_endpoints.pop(ep, None)
                    elif trip_scope == scope and ep not in active_eps:
                        self._tripped_endpoints.pop(ep, None)
                for ep, w in list(self._pending_warnings.items()):
                    if normalize_account_id(w.get("account_id")) == scope and ep not in active_eps:
                        self._pending_warnings.pop(ep, None)

                for a in assignments_data:
                    ep = str(a.get("endpoint") or "")
                    if not ep:
                        continue
                    hw = str(a.get("hardware") or "CPU")
                    sess_name = str(a.get("name") or ep)
                    rate_hr = a.get("rate_hourly")
                    rate_f = float(rate_hr) if isinstance(rate_hr, (int, float)) and rate_hr > 0 else 0.0
                    pol = policies.get(ep)

                    base = self._runtime_baselines.get(ep)
                    if base is None:
                        base = {
                            "account_id": scope,
                            "started_ts": now,
                            "start_balance": balance_val,
                            "last_ts": now,
                            "estimated_spent_cu": 0.0,
                            "had_concurrent_siblings": has_concurrent,
                        }
                        self._runtime_baselines[ep] = base
                    else:
                        if scope:
                            base["account_id"] = scope
                        if has_concurrent:
                            base["had_concurrent_siblings"] = True
                        if base.get("start_balance") is None and balance_val is not None:
                            base["start_balance"] = balance_val
                        dt_hr = max(0.0, (now - float(base.get("last_ts") or now)) / 3600.0)
                        base["estimated_spent_cu"] = float(base.get("estimated_spent_cu") or 0.0) + dt_hr * rate_f
                        base["last_ts"] = now

                    est_spent = float(base["estimated_spent_cu"])
                    if (
                        len(assignments_data) == 1
                        and not base.get("had_concurrent_siblings")
                        and balance_val is not None
                        and base.get("start_balance") is not None
                    ):
                        actual_drop = max(0.0, float(base["start_balance"]) - balance_val)
                        spent_cu = round(max(est_spent, actual_drop), 3)
                    else:
                        spent_cu = round(est_spent, 3)

                    eff_cap = float((pol or {}).get("spending_cap_cu") or 0.0) or default_cap
                    keep_paths = list((pol or {}).get("keep_paths") or default_keep_paths)
                    keep_dest = str((pol or {}).get("keep_dest_dir") or default_keep_dest)
                    keep_local = str((pol or {}).get("keep_local_dir") or default_keep_local)

                    wd_view = self._format_policy_view(pol, now=now) if pol else None
                    if wd_view is None and (eff_cap > 0 or balance_floor > 0):
                        wd_view = {
                            "enabled": True,
                            "endpoint": ep,
                            "session": sess_name,
                            "max_runtime_minutes": 0,
                            "remaining_minutes": None,
                            "deadline_iso": "",
                            "idle_stop_minutes": 0,
                            "spending_cap_cu": eff_cap,
                            "keep_paths": keep_paths,
                            "keep_dest_dir": keep_dest,
                            "keep_local_dir": keep_local,
                        }
                    elif wd_view is not None:
                        if eff_cap > 0 and not wd_view.get("spending_cap_cu"):
                            wd_view["spending_cap_cu"] = eff_cap
                        if keep_paths and not wd_view.get("keep_paths"):
                            wd_view["keep_paths"] = keep_paths
                        if keep_local and not wd_view.get("keep_local_dir"):
                            wd_view["keep_local_dir"] = keep_local
                        if eff_cap > 0 or balance_floor > 0:
                            wd_view["enabled"] = True
                    if wd_view is not None:
                        wd_view["session_spent_cu"] = spent_cu
                    a["watchdog"] = wd_view

                    # Check pre-shutdown 60s warning buffer (deadline, Quiet Hours, or VM idle_warning)
                    deadline_ep = float((pol or {}).get("deadline_epoch") or 0.0)
                    warn_entry: Optional[dict[str, Any]] = None
                    snoozed_until = float(self._snooze_quiet_until.get(ep) or 0.0)
                    existing_warn = self._pending_warnings.get(ep)
                    vm_warn = a.get("vm_warning") if isinstance(a.get("vm_warning"), dict) else None

                    lease_entry = active_leases.get(ep)
                    lease_owner = (
                        str(lease_entry.get("owner") or "").strip()
                        if isinstance(lease_entry, dict)
                        and not lease_entry.get("expired")
                        and lease_entry.get("state") == "in_use"
                        else ""
                    )

                    if pol and pol.get("enabled") and deadline_ep > 0 and 0 < (deadline_ep - now) <= PRE_SHUTDOWN_WARNING_SEC:
                        rem_sec = max(1, int(round(deadline_ep - now)))
                        warn_reason = f"定时关机倒计时剩余 {rem_sec} 秒"
                        notify_now = existing_warn is None or existing_warn.get("kind") != "deadline"
                        warn_entry = {
                            "endpoint": ep,
                            "session": sess_name,
                            "hardware": hw,
                            "account_id": scope,
                            "kind": "deadline",
                            "reason": warn_reason,
                            "shutdown_at": deadline_ep,
                            "remaining_sec": rem_sec,
                            "notified": True,
                        }
                        self._pending_warnings[ep] = warn_entry
                        if notify_now:
                            pending_notifs.append((
                                f"[{sess_name}/{hw}] 预警：{warn_reason}（可在面板一键取消本次关机）",
                                "warn",
                                "ColabHub 关机前 60 秒预警",
                                f"{sess_name} ({hw}) 将在 {rem_sec} 秒后自动关机，可在面板取消",
                            ))
                    elif in_quiet and now >= snoozed_until:
                        lease_suffix = f"（当前 GPU 租约持有者：{lease_owner}）" if lease_owner else ""
                        if existing_warn is not None and existing_warn.get("kind") == "quiet_hours":
                            rem_sec = max(0, int(round(float(existing_warn["shutdown_at"]) - now)))
                            warn_entry = {
                                **existing_warn,
                                "account_id": scope,
                                "remaining_sec": rem_sec,
                            }
                            if lease_owner:
                                warn_entry["lease_owner"] = lease_owner
                            self._pending_warnings[ep] = warn_entry
                        else:
                            sh_at = now + PRE_SHUTDOWN_WARNING_SEC
                            warn_reason = f"进入静默时段 ({quiet_start}–{quiet_end})，将在 60 秒后自动清场{lease_suffix}"
                            warn_entry = {
                                "endpoint": ep,
                                "session": sess_name,
                                "hardware": hw,
                                "account_id": scope,
                                "kind": "quiet_hours",
                                "reason": warn_reason,
                                "shutdown_at": sh_at,
                                "remaining_sec": PRE_SHUTDOWN_WARNING_SEC,
                                "notified": True,
                            }
                            if lease_owner:
                                warn_entry["lease_owner"] = lease_owner
                            self._pending_warnings[ep] = warn_entry
                            pending_notifs.append((
                                f"[{sess_name}/{hw}] 静默时段预警：{warn_reason}",
                                "warn",
                                "ColabHub 静默时段清场预警",
                                f"{sess_name} ({hw}) 进入静默时段{lease_suffix}，60 秒后自动停机，可在面板取消",
                            ))
                    elif vm_warn and float(vm_warn.get("shutdown_at") or 0.0) > now:
                        vm_sh_at = float(vm_warn["shutdown_at"])
                        rem_sec = max(1, int(round(vm_sh_at - now)))
                        raw_reason = str(vm_warn.get("reason") or "idle_timeout")
                        kind_name = "idle_warning" if "idle" in raw_reason.lower() else "vm_warning"
                        warn_reason = f"云端看门狗停机预警 ({raw_reason})，剩余 {rem_sec} 秒"
                        notify_now = existing_warn is None or existing_warn.get("kind") != kind_name
                        warn_entry = {
                            "endpoint": ep,
                            "session": sess_name,
                            "hardware": hw,
                            "account_id": scope,
                            "kind": kind_name,
                            "reason": warn_reason,
                            "shutdown_at": vm_sh_at,
                            "remaining_sec": rem_sec,
                            "vm_warning": True,
                            "notified": True,
                        }
                        self._pending_warnings[ep] = warn_entry
                        if notify_now:
                            pending_notifs.append((
                                f"[{sess_name}/{hw}] {warn_reason}",
                                "warn",
                                "ColabHub 云端闲置关机预警",
                                f"{sess_name} ({hw}) 将在 {rem_sec} 秒后因闲置自动停机，可在面板取消",
                            ))
                    else:
                        if existing_warn is not None:
                            self._pending_warnings.pop(ep, None)

                    if warn_entry is not None:
                        if wd_view is None:
                            wd_view = {
                                "enabled": True,
                                "endpoint": ep,
                                "session": sess_name,
                                "max_runtime_minutes": 0,
                                "remaining_minutes": 0,
                                "deadline_iso": "",
                                "idle_stop_minutes": 0,
                                "spending_cap_cu": eff_cap,
                                "keep_paths": keep_paths,
                                "keep_dest_dir": keep_dest,
                                "keep_local_dir": keep_local,
                                "session_spent_cu": spent_cu,
                            }
                        wd_view["warning_countdown_sec"] = warn_entry["remaining_sec"]
                        wd_view["warning_reason"] = warn_entry["reason"]
                        if warn_entry.get("lease_owner"):
                            wd_view["lease_owner"] = warn_entry["lease_owner"]
                        a["watchdog"] = wd_view

                    if ep in self._tripped_endpoints:
                        continue

                    reason = ""
                    # 1. Local belt-and-suspenders check for expired max_runtime_deadline
                    if pol and pol.get("enabled") and deadline_ep > 0 and now >= deadline_ep:
                        reason = f"已到达定时关机截止时间（{pol.get('max_runtime_minutes')} 分钟）"
                    # 2. Quiet hours grace buffer expired
                    elif warn_entry is not None and warn_entry.get("kind") == "quiet_hours" and now >= float(warn_entry["shutdown_at"]):
                        lease_tag = f"（已通知租约持有者 {lease_owner}）" if lease_owner else ""
                        reason = f"静默时段 ({quiet_start}–{quiet_end}) 60 秒缓冲已到期，自动清场{lease_tag}"
                    # 3. Per-runtime Spending Cap hard breaker
                    elif eff_cap > 0 and spent_cu >= eff_cap:
                        reason = f"触发单次会话消费上限熔断（已消耗 {spent_cu:.2f} CU ≥ 上限 {eff_cap:.2f} CU）"
                    # 4. Account Balance Floor hard breaker (stops paid GPU/TPU runtimes)
                    elif balance_floor > 0 and balance_val is not None and balance_val <= balance_floor and hw != "CPU":
                        reason = f"触发账户余额底线硬熔断（余额 {balance_val:.2f} CU ≤ 底线 {balance_floor:.2f} CU）"

                    if reason:
                        self._tripped_endpoints[ep] = {"scope": scope, "tripped_at": now}
                        self._pending_warnings.pop(ep, None)
                        stop_candidates.append(
                            {
                                "endpoint": ep,
                                "session": sess_name,
                                "hardware": hw,
                                "reason": reason,
                                "keep_paths": keep_paths,
                                "keep_dest": keep_dest,
                                "keep_local": keep_local,
                            }
                        )

                self._save_runtime_state_locked()

        for ev_msg, ev_lvl, n_title, n_body in pending_notifs:
            self._record_event(ev_msg, ev_lvl)
            self._notify_fn(n_title, n_body)

        triggered: list[dict[str, Any]] = []
        do_stop = stop_fn or (lambda ep, aid: self._engine.stop_runtime(ep, account=aid))
        for cand in stop_candidates:
            ep = cand["endpoint"]
            sess_name = cand["session"]
            hw = cand["hardware"]
            reason = cand["reason"]
            synced = self._run_keep_plan_best_effort(
                ep,
                sess_name,
                cand["keep_paths"],
                cand["keep_dest"],
                account_id,
                keep_local_dir=cand["keep_local"],
            )
            try:
                do_stop(ep, account_id)
                # Always release any GPU lease held on the stopped endpoint
                try:
                    self._lease_manager.clear_endpoint(ep)
                except Exception:
                    pass
                sync_note = f"（已提前同步 {len(synced)} 项产物）" if synced else ""
                msg = f"[{sess_name}/{hw}] {reason}，已自动停机止损{sync_note}"
                self._record_event(msg, "warn")
                self._notify_fn("ColabHub 自动停机止损", msg)
                self._save_policy(ep, None)
                triggered.append(
                    {"endpoint": ep, "session": sess_name, "reason": reason, "synced_paths": synced, "stopped": True}
                )
            except Exception as exc:
                err_msg = f"[{sess_name}/{hw}] {reason}，自动停机执行失败：{exc}"
                self._record_event(err_msg, "error")
                with self._lock:
                    with file_lock(self._runtime_lock_path()):
                        self._load_runtime_state_locked()
                        self._tripped_endpoints.pop(ep, None)
                        self._save_runtime_state_locked()
                triggered.append(
                    {"endpoint": ep, "session": sess_name, "reason": reason, "stopped": False, "error": str(exc)}
                )

        return {
            "balance_floor_cu": balance_floor,
            "default_spending_cap_cu": default_cap,
            "triggered": triggered,
        }

    def _format_policy_view(self, pol: dict[str, Any], *, now: float) -> dict[str, Any]:
        deadline_ep = float(pol.get("deadline_epoch") or 0.0)
        rem_min = max(0, int((deadline_ep - now) // 60)) if deadline_ep > 0 else None
        return {
            "enabled": bool(pol.get("enabled", False)),
            "endpoint": str(pol.get("endpoint") or ""),
            "session": str(pol.get("session") or ""),
            "account_id": normalize_account_id(pol.get("account_id")),
            "max_runtime_minutes": int(pol.get("max_runtime_minutes") or 0),
            "remaining_minutes": rem_min,
            "deadline_iso": str(pol.get("deadline_iso") or ""),
            "idle_stop_minutes": int(pol.get("idle_stop_minutes") or 0),
            "spending_cap_cu": float(pol.get("spending_cap_cu") or 0.0),
            "keep_paths": list(pol.get("keep_paths") or []),
            "keep_dest_dir": str(pol.get("keep_dest_dir") or DEFAULT_KEEP_DEST_DIR),
            "keep_local_dir": str(pol.get("keep_local_dir") or ""),
            "vm_pid": pol.get("vm_pid"),
        }

    def get_status(
        self,
        account_id: str = "",
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        now = now_ts if now_ts is not None else time.time()
        settings = load_settings()
        prefs = collect_preferences(settings)
        policies = self._load_policies()
        acct_filter = (
            self._resolve_scope_non_strict(settings, account_id)
            if (account_id or "").strip()
            else ""
        )
        accts_map = settings.get("accounts")
        reg_aids: Optional[set[str]] = (
            {normalize_account_id(k) for k in accts_map.keys() if str(k).strip()}
            if isinstance(accts_map, dict) and len(accts_map) > 0
            else None
        )
        active_views: dict[str, dict[str, Any]] = {}
        for ep, p in policies.items():
            if not isinstance(p, dict):
                continue
            has_keep = bool(
                p.get("keep_paths")
                or (p.get("keep_dest_dir") and p.get("keep_dest_dir") != DEFAULT_KEEP_DEST_DIR)
                or p.get("keep_local_dir")
            )
            if not (p.get("enabled") or has_keep):
                continue
            pol_acct = normalize_account_id(p.get("account_id"))
            if acct_filter and pol_acct not in ("", acct_filter):
                continue
            active_views[ep] = self._format_policy_view(p, now=now)

        with self._lock:
            with file_lock(self._runtime_lock_path()):
                self._load_runtime_state_locked()
                pending_snapshot = list(self._pending_warnings.values())
            events = list(self._events[:15])

        pending_list: list[dict[str, Any]] = []
        for w in pending_snapshot:
            if not isinstance(w, dict):
                continue
            w_acct = normalize_account_id(w.get("account_id"))
            sh_at = float(w.get("shutdown_at") or 0.0)
            if sh_at > 0.0 and (now - sh_at) > self.PENDING_WARNING_STALE_SEC:
                continue
            if reg_aids is not None and w_acct and w_acct not in reg_aids:
                continue
            if acct_filter and w_acct not in ("", acct_filter):
                continue
            rem = max(0, int(round((sh_at if sh_at > 0.0 else now) - now)))
            item: dict[str, Any] = {
                "endpoint": w["endpoint"],
                "session": w["session"],
                "hardware": w.get("hardware", "GPU"),
                "account_id": w_acct,
                "kind": w.get("kind", "deadline"),
                "reason": w.get("reason", ""),
                "remaining_sec": rem,
            }
            if w.get("lease_owner"):
                item["lease_owner"] = w["lease_owner"]
            if w.get("vm_warning"):
                item["vm_warning"] = True
            pending_list.append(item)

        q_enabled = bool(prefs.get("quiet_hours_enabled", False))
        q_start = str(prefs.get("quiet_hours_start") or "02:00")
        q_end = str(prefs.get("quiet_hours_end") or "07:00")
        local_dt = datetime.fromtimestamp(now, tz=timezone.utc).astimezone()
        return {
            "balance_floor_cu": self._get_balance_floor(settings, acct_filter or account_id),
            "default_spending_cap_cu": float(prefs.get("default_spending_cap_cu") or 0.0),
            "default_keep_paths": str(prefs.get("default_keep_paths") or ""),
            "default_keep_dest_dir": str(prefs.get("default_keep_dest_dir") or DEFAULT_KEEP_DEST_DIR),
            "default_keep_local_dir": str(prefs.get("default_keep_local_dir") or ""),
            "quiet_hours": {
                "enabled": q_enabled,
                "start": q_start,
                "end": q_end,
                "active_now": q_enabled and is_in_quiet_hours(local_dt, q_start, q_end),
            },
            "pending_shutdowns": pending_list,
            "policies": active_views,
            "recent_events": events,
        }
