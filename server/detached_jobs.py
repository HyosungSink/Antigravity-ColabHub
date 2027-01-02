"""Detached cloud background jobs on Colab VMs + 0-LLM-Token progress/ETA/loss parser (P0-2).

Solves the 180s synchronous execution limit for long training/inference runs:
- Launches Python scripts or Bash commands detached via `start_new_session=True` under
  `/tmp/colabhub_jobs/<job_id>/` on the Colab VM so jobs survive WebSocket drops, MCP
  restarts, and Mac sleep.
- Persists job metadata locally in `<data_dir>/detached_jobs.json`.
- Pure-Python local telemetry parser extracts tqdm/Epoch/Step/custom progress, Auto-ETA
  (synced back to VM `eta_until` so the Watchdog respects active training windows),
  live Loss / Val-Loss / LR series for inline SVG curves, and highlighted error lines
  with 0 LLM token overhead.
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
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from engine_utils import build_env_prelude, hardware_label, strip_ansi
from keepalive import append_hub_log
from notifications import send_macos_notification
from secrets_vault import get_enabled_secrets, scrub_secrets
from settings import (
    atomic_write_json,
    file_lock,
    get_data_dir,
    load_settings,
    normalize_account_id,
    resolve_account_id,
)

logger = logging.getLogger("colabhub.detached-jobs")


def _send_job_notification(title: str, body: str) -> None:
    send_macos_notification(title, body, sound="Glass")

MAX_PERSISTED_JOBS = 50
MAX_LOSS_POINTS = 80
MAX_ERROR_HIGHLIGHTS = 15

# Regexes for 0-Token training telemetry extraction
_TQDM_RE = re.compile(
    r"(?P<pct>\d{1,3})%\|[^|]*\|\s*(?P<cur>\d+)\s*/\s*(?P<tot>\d+)"
    r"(?:\s*\[(?P<elapsed>[0-9:]+)<(?P<eta>[0-9:?]+)(?:,\s*(?P<rate>[^\]]+))?\])?"
)
_EPOCH_RE = re.compile(
    r"\b(?:epoch|ep)\s*[:=#\s]?\s*(?P<cur>\d+)\s*(?:/|of)\s*(?P<tot>\d+)\b",
    flags=re.I,
)
_STEP_RE = re.compile(
    r"\b(?:step|iter|iteration|batch)\s*[:=#\s]?\s*(?P<cur>\d+)\s*(?:/|of)\s*(?P<tot>\d+)\b",
    flags=re.I,
)
_CUSTOM_PCT_RE = re.compile(
    r"\b(?:COLABHUB_PROGRESS|PROGRESS)\s*[:=]\s*(?P<pct>\d+(?:\.\d+)?)\s*%?\b",
    flags=re.I,
)
_CUSTOM_FRAC_RE = re.compile(
    r"\b(?:COLABHUB_PROGRESS|PROGRESS)\s*[:=]\s*(?P<cur>\d+)\s*/\s*(?P<tot>\d+)\b",
    flags=re.I,
)
_FLOAT_PAT = r"[-+]?(?:\d+\.\d+|\d+)(?:[eE][-+]?\d+)?"
_TRAIN_LOSS_RE = re.compile(
    rf"(?<![A-Za-z0-9_])(?:['\"]?(?:train_loss|training_loss|loss)['\"]?\s*[:=]\s*)(?P<val>{_FLOAT_PAT})(?![A-Za-z0-9_])",
    flags=re.I,
)
_VAL_LOSS_RE = re.compile(
    rf"(?<![A-Za-z0-9_])(?:['\"]?(?:val_loss|eval_loss|valid_loss|validation_loss)['\"]?\s*[:=]\s*)(?P<val>{_FLOAT_PAT})(?![A-Za-z0-9_])",
    flags=re.I,
)
_LR_RE = re.compile(
    rf"(?<![A-Za-z0-9_])(?:['\"]?(?:learning_rate|lr)['\"]?\s*[:=]\s*)(?P<val>{_FLOAT_PAT})(?![A-Za-z0-9_])",
    flags=re.I,
)
_ACC_RE = re.compile(
    rf"(?<![A-Za-z0-9_])(?:['\"]?(?:val_acc|eval_acc|accuracy|acc)['\"]?\s*[:=]\s*)(?P<val>{_FLOAT_PAT})(?![A-Za-z0-9_])",
    flags=re.I,
)
_STEP_ONLY_RE = re.compile(r"\b(?:step|iter|iteration)\s*[:=#\s]?\s*(\d+)\b", flags=re.I)
_EPOCH_ONLY_RE = re.compile(r"\b(?:epoch|ep)\s*[:=#\s]?\s*(\d+)\b", flags=re.I)
_ERROR_LINE_RE = re.compile(
    r"(?:Traceback \(most recent call last\):|"
    r"CUDA out of memory|OutOfMemoryError|"
    r"\b(?:RuntimeError|ValueError|TypeError|KeyError|IndexError|ImportError|"
    r"ModuleNotFoundError|FileNotFoundError|AssertionError|OSError|PermissionError|"
    r"ZeroDivisionError|MemoryError|SyntaxError)\s*:|"
    r"\b(?:ERROR|CRITICAL|FATAL)\b|Segmentation fault|\bKilled\b)",
    flags=re.I,
)


def _parse_hms_seconds(raw: str) -> Optional[int]:
    cleaned = (raw or "").strip()
    if not cleaned or "?" in cleaned:
        return None
    parts = cleaned.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    return None


def format_duration_short(seconds: Optional[int]) -> str:
    if seconds is None or seconds < 0:
        return ""
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h > 0:
        return f"{h}h{m:02d}m"
    if m > 0:
        return f"{m}m{sec:02d}s"
    return f"{sec}s"


def _downsample_series(series: list[dict[str, Any]], max_points: int = MAX_LOSS_POINTS) -> list[dict[str, Any]]:
    if len(series) <= max_points:
        return series
    stride = (len(series) - 1) / float(max_points - 1)
    picked = [series[int(round(i * stride))] for i in range(max_points - 1)]
    picked.append(series[-1])
    return picked


def parse_training_telemetry(
    log_text: str,
    *,
    started_epoch: Optional[float] = None,
    now_epoch: Optional[float] = None,
    line_offset: int = 0,
) -> dict[str, Any]:
    """Zero-LLM-Token parser extracting progress, Auto-ETA, loss curve series, and error highlights."""
    now = now_epoch if now_epoch is not None else time.time()
    clean = strip_ansi(log_text or "")
    # Split tqdm carriage returns so inline progress updates become inspectable frames
    raw_lines = clean.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    progress_pct: Optional[float] = None
    progress_cur: Optional[int] = None
    progress_tot: Optional[int] = None
    progress_unit = ""
    rate_text = ""
    native_eta_sec: Optional[int] = None

    loss_series: list[dict[str, Any]] = []
    latest_metrics: dict[str, float] = {}
    error_lines: list[dict[str, Any]] = []
    seen_err_texts: set[str] = set()
    auto_step = 0

    for idx, line in enumerate(raw_lines):
        stripped = line.strip()
        if not stripped:
            continue
        lineno = line_offset + idx + 1

        # 1. Progress signals (tqdm > custom > step > epoch)
        m_tqdm = _TQDM_RE.search(stripped)
        if m_tqdm:
            cur = int(m_tqdm.group("cur"))
            tot = int(m_tqdm.group("tot"))
            pct = float(m_tqdm.group("pct"))
            if tot > 0:
                pct = round(min(100.0, max(0.0, (cur / tot) * 100.0)), 1)
            progress_pct = pct
            progress_cur = cur
            progress_tot = tot
            progress_unit = "step"
            rate_text = (m_tqdm.group("rate") or "").strip()
            eta_parsed = _parse_hms_seconds(m_tqdm.group("eta") or "")
            if eta_parsed is not None:
                native_eta_sec = eta_parsed
        else:
            m_cf = _CUSTOM_FRAC_RE.search(stripped)
            m_cp = _CUSTOM_PCT_RE.search(stripped)
            m_st = _STEP_RE.search(stripped)
            m_ep = _EPOCH_RE.search(stripped)
            if m_cf:
                cur, tot = int(m_cf.group("cur")), int(m_cf.group("tot"))
                if tot > 0:
                    new_pct = round(min(100.0, (cur / tot) * 100.0), 1)
                    if new_pct != progress_pct:
                        native_eta_sec = None
                    progress_cur, progress_tot = cur, tot
                    progress_pct = new_pct
                    progress_unit = "progress"
            elif m_cp:
                new_pct = round(min(100.0, max(0.0, float(m_cp.group("pct")))), 1)
                if new_pct != progress_pct:
                    native_eta_sec = None
                progress_pct = new_pct
                progress_unit = "progress"
            elif m_st:
                cur, tot = int(m_st.group("cur")), int(m_st.group("tot"))
                if tot > 0 and cur <= tot:
                    new_pct = round((cur / tot) * 100.0, 1)
                    if new_pct != progress_pct:
                        native_eta_sec = None
                    progress_cur, progress_tot = cur, tot
                    progress_pct = new_pct
                    progress_unit = "step"
            elif m_ep:
                cur, tot = int(m_ep.group("cur")), int(m_ep.group("tot"))
                if tot > 0 and cur <= tot:
                    new_pct = round((cur / tot) * 100.0, 1)
                    if new_pct != progress_pct:
                        native_eta_sec = None
                    progress_cur, progress_tot = cur, tot
                    progress_pct = new_pct
                    progress_unit = "epoch"

        # 2. Loss / Val-Loss / LR / Accuracy metrics
        m_vl = _VAL_LOSS_RE.search(stripped)
        # Avoid matching val_loss as train_loss by stripping val_loss match before checking train_loss
        line_for_tl = _VAL_LOSS_RE.sub("", stripped) if m_vl else stripped
        m_tl = _TRAIN_LOSS_RE.search(line_for_tl)
        m_lr = _LR_RE.search(stripped)
        m_acc = _ACC_RE.search(stripped)

        point: dict[str, Any] = {}
        if m_tl:
            try:
                v = float(m_tl.group("val"))
                if -1e7 < v < 1e7:
                    point["loss"] = round(v, 5)
                    latest_metrics["loss"] = round(v, 5)
            except ValueError:
                pass
        if m_vl:
            try:
                v = float(m_vl.group("val"))
                if -1e7 < v < 1e7:
                    point["val_loss"] = round(v, 5)
                    latest_metrics["val_loss"] = round(v, 5)
            except ValueError:
                pass
        if m_lr:
            try:
                latest_metrics["lr"] = float(m_lr.group("val"))
            except ValueError:
                pass
        if m_acc:
            try:
                latest_metrics["acc"] = round(float(m_acc.group("val")), 5)
            except ValueError:
                pass

        if point:
            auto_step += 1
            m_snum = _STEP_ONLY_RE.search(stripped) or _EPOCH_ONLY_RE.search(stripped)
            step_val = int(m_snum.group(1)) if m_snum else (progress_cur or auto_step)
            point["step"] = step_val
            loss_series.append(point)

        # 3. Error / Traceback line highlighting
        if _ERROR_LINE_RE.search(stripped):
            snippet = stripped[:220]
            if snippet not in seen_err_texts and len(error_lines) < MAX_ERROR_HIGHLIGHTS:
                seen_err_texts.add(snippet)
                error_lines.append({"line": lineno, "text": snippet})

    # Compute Auto-ETA (prefer native tqdm ETA; fall back to elapsed-rate extrapolation)
    eta_seconds = native_eta_sec
    if (
        eta_seconds is None
        and progress_pct is not None
        and 0.5 <= progress_pct < 100.0
        and started_epoch is not None
        and now > started_epoch
    ):
        elapsed = now - started_epoch
        eta_seconds = max(1, int(elapsed * (100.0 - progress_pct) / progress_pct))

    eta_until_epoch = (now + eta_seconds) if (eta_seconds is not None and eta_seconds > 0) else None
    eta_iso = (
        datetime.fromtimestamp(eta_until_epoch, tz=timezone.utc).isoformat()
        if eta_until_epoch
        else ""
    )

    return {
        "progress_pct": progress_pct,
        "current": progress_cur,
        "total": progress_tot,
        "unit": progress_unit,
        "rate": rate_text,
        "eta_seconds": eta_seconds,
        "eta_human": format_duration_short(eta_seconds),
        "eta_iso": eta_iso,
        "eta_until_epoch": eta_until_epoch,
        "latest_metrics": latest_metrics,
        "loss_series": _downsample_series(loss_series),
        "loss_points_total": len(loss_series),
        "error_lines": error_lines,
    }


# Detached cloud runner wrapper written into /tmp/colabhub_jobs/<job_id>/runner.py
_VM_JOB_RUNNER_SCRIPT = r'''#!/usr/bin/env python3
import json, os, shutil, signal, subprocess, sys, time
from datetime import datetime, timezone
from pathlib import Path

job_dir = Path(sys.argv[1])
kind = sys.argv[2]
auto_stop = sys.argv[3] == "1"
payload = job_dir / ("payload.py" if kind == "python" else "payload.sh")
log_path = job_dir / "output.log"
pid_path = job_dir / "pid"
exit_path = job_dir / "exit_code"
done_path = job_dir / "finished_at"


def _sync_watchdog_keep_paths() -> None:
    wd_state_path = Path("/tmp/colabhub_watchdog/state.json")
    if not wd_state_path.is_file():
        return
    try:
        state = json.loads(wd_state_path.read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(state, dict):
        return
    keep_paths = state.get("keep_paths") or []
    dest_root = str(state.get("keep_dest_dir") or "/content/drive/MyDrive/colabhub_keep").strip()
    if not keep_paths or not dest_root:
        return
    if dest_root.startswith("/content/drive") and not Path("/content/drive/MyDrive").exists():
        return
    dest_parent = Path(dest_root).parent
    try:
        dest_parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    sess_name = str(state.get("session") or job_dir.name).replace("/", "_")
    target_dir = Path(dest_root) / f"{sess_name}_{stamp}"
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    src_items = [Path(str(raw_p).strip().rstrip("/") or "/") for raw_p in keep_paths if str(raw_p or "").strip()]
    name_counts: dict[str, int] = {}
    for _sp in src_items:
        name_counts[_sp.name] = name_counts.get(_sp.name, 0) + 1
    for src in src_items:
        if not src.exists():
            continue
        if name_counts.get(src.name, 0) > 1:
            rel_parts = [p for p in str(src).lstrip("/").split("/") if p and p not in (".", "..")]
            dst = target_dir.joinpath(*rel_parts) if rel_parts else (target_dir / src.name)
        else:
            dst = target_dir / src.name
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if shutil.which("rsync"):
                subprocess.run(
                    ["rsync", "-a", str(src), str(dst.parent) + "/"],
                    capture_output=True,
                    text=True,
                    timeout=180,
                    check=False,
                )
            elif src.is_dir():
                shutil.copytree(src, dst, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dst)
        except Exception:
            pass


def _is_pid_live(pid: int) -> bool:
    if pid <= 0:
        return False
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            raw = stat_path.read_text(encoding="utf-8", errors="replace")
            rp = raw.rfind(")")
            if rp >= 0 and raw[rp + 1 :].lstrip().split(" ", 1)[0] in ("Z", "X", "x"):
                return False
        except OSError:
            pass
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _has_active_sibling_jobs(jobs_root: Path, current_job_dir: Path) -> list[str]:
    active = []
    if not jobs_root.is_dir():
        return active
    try:
        cur_resolved = current_job_dir.resolve()
    except OSError:
        cur_resolved = current_job_dir
    for sib in jobs_root.iterdir():
        if not sib.is_dir():
            continue
        try:
            if sib.resolve() == cur_resolved:
                continue
        except OSError:
            if sib.name == current_job_dir.name:
                continue
        if (sib / "exit_code").is_file():
            continue
        pf = sib / "pid"
        if pf.is_file():
            try:
                spid = int(pf.read_text(encoding="utf-8").strip())
                if spid != os.getpid() and _is_pid_live(spid):
                    active.append(sib.name)
            except Exception:
                pass
    return active


def _has_busy_jupyter_kernel() -> bool:
    import urllib.request

    for port in (8080, 9000, 8888):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/kernels", timeout=1.5) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(data, list) and any(
                    isinstance(k, dict) and str(k.get("execution_state") or "").lower() == "busy"
                    for k in data
                ):
                    return True
        except Exception:
            continue
    return False


pid_path.write_text(str(os.getpid()), encoding="utf-8")
env = dict(os.environ)
env["PYTHONUNBUFFERED"] = "1"
env["TQDM_MININTERVAL"] = env.get("TQDM_MININTERVAL", "1.0")
cmd = [sys.executable, "-u", str(payload)] if kind == "python" else ["/bin/bash", str(payload)]

cancelled = False
cancel_path = job_dir / "cancelled"
rc = 1
with open(log_path, "ab", buffering=0) as log_fh:
    proc = subprocess.Popen(
        cmd,
        cwd="/content" if os.path.isdir("/content") else None,
        stdin=subprocess.DEVNULL,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        env=env,
    )
    def _fwd(signum, _frame):
        global cancelled
        cancelled = True
        try:
            proc.terminate()
        except Exception:
            pass
    signal.signal(signal.SIGTERM, _fwd)
    rc = proc.wait()

exit_path.write_text(str(rc), encoding="utf-8")
done_path.write_text(datetime.now(timezone.utc).isoformat(), encoding="utf-8")

if auto_stop and not cancelled and not cancel_path.exists():
    try:
        _sync_watchdog_keep_paths()
    except Exception:
        pass
    if rc != 0:
        # Brief grace window so host polling can capture non-zero failure logs & exit code before unassign
        time.sleep(5)
    if not cancelled and not cancel_path.exists():
        active_sibs = _has_active_sibling_jobs(job_dir.parent, job_dir)
        busy_kernel = _has_busy_jupyter_kernel()
        if active_sibs or busy_kernel:
            reasons = []
            if active_sibs:
                reasons.append(f"active sibling job(s): {', '.join(active_sibs)}")
            if busy_kernel:
                reasons.append("busy Jupyter kernel")
            try:
                with open(log_path, "ab") as log_fh:
                    log_fh.write(
                        f"\n[ColabHub] Skipping auto_stop_on_complete runtime.unassign(): {'; '.join(reasons)}\n".encode("utf-8")
                    )
            except OSError:
                pass
        else:
            try:
                subprocess.run(
                    [sys.executable, "-c", "from google.colab import runtime; runtime.unassign()"],
                    timeout=15,
                    check=False,
                )
            except Exception:
                pass
'''


def _build_start_job_code(
    job_id: str,
    kind: str,
    payload_text: str,
    auto_stop_on_complete: bool,
) -> str:
    """Build VM launcher snippet (double-forked so runner.py never becomes a zombie; inherits os.environ)."""
    runner_b64 = base64.b64encode(_VM_JOB_RUNNER_SCRIPT.encode("utf-8")).decode("ascii")
    payload_b64 = base64.b64encode(payload_text.encode("utf-8")).decode("ascii")
    auto_flag = "1" if auto_stop_on_complete else "0"
    return f"""
import base64, json, os, subprocess, sys
from pathlib import Path

_jdir = Path("/tmp/colabhub_jobs/{job_id}")
_jdir.mkdir(parents=True, exist_ok=True)
_runner = _jdir / "runner.py"
_runner.write_bytes(base64.b64decode("{runner_b64}"))
_pname = "payload.py" if "{kind}" == "python" else "payload.sh"
(_jdir / _pname).write_bytes(base64.b64decode("{payload_b64}"))
(_jdir / "output.log").touch()

_launcher = (
    "import subprocess, sys; "
    "p = subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]], "
    "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
    "start_new_session=True, close_fds=True); "
    "print(p.pid)"
)
_res = subprocess.run(
    [sys.executable, "-c", _launcher, str(_runner), str(_jdir), "{kind}", "{auto_flag}"],
    capture_output=True,
    text=True,
    check=True,
    timeout=15,
)
_pid = int((_res.stdout or "").strip().splitlines()[-1].strip())
(_jdir / "pid").write_text(str(_pid), encoding="utf-8")
print("__COLABHUB_JOB_START__=" + json.dumps({{"job_id": "{job_id}", "pid": _pid, "log_path": str(_jdir / "output.log")}}))
"""


def _build_poll_job_code(
    job_id: str,
    tail_lines: int = 120,
    offset_bytes: int = 0,
    max_bytes: int = 131072,
    eta_until_epoch: Optional[float] = None,
) -> str:
    eta_str = f"{eta_until_epoch:.1f}" if eta_until_epoch else ""
    return f"""
import base64, json, os
from pathlib import Path

_jdir = Path("/tmp/colabhub_jobs/{job_id}")
_exists = _jdir.is_dir()
_pid = None
_alive = False
_exit_code = None
_finished_at = ""
_log_bytes = b""
_total_size = 0
_line_offset = 0
_bytes_read = 0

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

if _exists:
    _ef = _jdir / "exit_code"
    if _ef.is_file():
        try:
            _exit_code = int(_ef.read_text(encoding="utf-8").strip())
        except Exception:
            pass
    _pf = _jdir / "pid"
    if _pf.is_file():
        try:
            _pid = int(_pf.read_text(encoding="utf-8").strip())
            _alive = (_exit_code is None) and _pid_is_live(_pid)
        except Exception:
            _alive = False
    _df = _jdir / "finished_at"
    if _df.is_file():
        _finished_at = _df.read_text(encoding="utf-8").strip()
    if "{eta_str}":
        try:
            (_jdir / "eta_until").write_text("{eta_str}", encoding="utf-8")
        except Exception:
            pass
    _lf = _jdir / "output.log"
    if _lf.is_file():
        _total_size = _lf.stat().st_size
        _off = int({int(offset_bytes)})
        _maxb = int({int(max_bytes)})
        _tail = int({int(tail_lines)})
        with open(_lf, "rb") as _fh:
            if _off > 0:
                _seek_pos = min(_off, _total_size)
                _rem = _seek_pos
                while _rem > 0:
                    _buf = _fh.read(min(65536, _rem))
                    if not _buf:
                        break
                    _line_offset += _buf.count(b"\\n")
                    _rem -= len(_buf)
                _fh.seek(_seek_pos)
                _log_bytes = _fh.read(_maxb)
                _bytes_read = len(_log_bytes)
            else:
                if _total_size > _maxb:
                    _seek_pos = _total_size - _maxb
                    _rem = _seek_pos
                    while _rem > 0:
                        _buf = _fh.read(min(65536, _rem))
                        if not _buf:
                            break
                        _line_offset += _buf.count(b"\\n")
                        _rem -= len(_buf)
                    _fh.seek(_seek_pos)
                _chunk = _fh.read(_maxb)
                _bytes_read = len(_chunk)
                _norm_txt = _chunk.decode("utf-8", errors="replace").replace("\\r\\n", "\\n").replace("\\r", "\\n")
                _lines = _norm_txt.split("\\n")
                if _tail > 0 and len(_lines) > _tail:
                    _line_offset += len(_lines) - _tail
                    _log_bytes = "\\n".join(_lines[-_tail:]).encode("utf-8")
                else:
                    _log_bytes = _norm_txt.encode("utf-8")

print("__COLABHUB_JOB_POLL__=" + json.dumps({{
    "exists": _exists,
    "pid": _pid,
    "alive": _alive,
    "exit_code": _exit_code,
    "finished_at": _finished_at,
    "total_size": _total_size,
    "bytes_read": _bytes_read,
    "line_offset": _line_offset,
    "log_b64": base64.b64encode(_log_bytes).decode("ascii"),
}}))
"""


def _build_stop_job_code(job_id: str) -> str:
    return f"""
import json, os, signal, time
from datetime import datetime, timezone
from pathlib import Path

_jdir = Path("/tmp/colabhub_jobs/{job_id}")
_killed = False
_pid = None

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

if _jdir.is_dir():
    try:
        (_jdir / "cancelled").write_text("1", encoding="utf-8")
    except Exception:
        pass
    _pf = _jdir / "pid"
    if _pf.is_file():
        try:
            _pid = int(_pf.read_text(encoding="utf-8").strip())
            if _pid_is_live(_pid):
                try:
                    os.killpg(_pid, signal.SIGTERM)
                except Exception:
                    os.kill(_pid, signal.SIGTERM)
                time.sleep(1.5)
                if _pid_is_live(_pid):
                    try:
                        os.killpg(_pid, signal.SIGKILL)
                    except Exception:
                        os.kill(_pid, signal.SIGKILL)
                    time.sleep(0.3)
            _killed = not _pid_is_live(_pid)
        except Exception:
            _killed = False
    if _killed and not (_jdir / "exit_code").is_file():
        (_jdir / "exit_code").write_text("-15", encoding="utf-8")
        (_jdir / "finished_at").write_text(datetime.now(timezone.utc).isoformat(), encoding="utf-8")
print("__COLABHUB_JOB_STOP__=" + json.dumps({{"job_id": "{job_id}", "pid": _pid, "killed": _killed}}))
"""


class DetachedJobManager:
    """Manages detached cloud jobs across Colab VMs with persistent metadata & 0-Token telemetry."""

    def __init__(self, engine: Any) -> None:
        self._engine = engine
        self._lock = threading.RLock()

    def _registry_path(self) -> Path:
        return get_data_dir() / "detached_jobs.json"

    def _registry_lock_path(self) -> Path:
        return get_data_dir() / ".detached_jobs.lock"

    def _load_registry_unlocked(self) -> list[dict[str, Any]]:
        path = self._registry_path()
        if not path.is_file():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, list) else []
        except Exception:
            return []

    def _load_registry(self) -> list[dict[str, Any]]:
        with self._lock:
            with file_lock(self._registry_lock_path()):
                return self._load_registry_unlocked()

    def _save_registry(self, items: list[dict[str, Any]]) -> None:
        with self._lock:
            with file_lock(self._registry_lock_path()):
                atomic_write_json(self._registry_path(), items[:MAX_PERSISTED_JOBS])

    def _upsert_job(self, entry: dict[str, Any]) -> None:
        with self._lock:
            with file_lock(self._registry_lock_path()):
                items = self._load_registry_unlocked()
                items = [it for it in items if it.get("job_id") != entry.get("job_id")]
                items.insert(0, entry)
                atomic_write_json(self._registry_path(), items[:MAX_PERSISTED_JOBS])

    def _find_job(self, job_id: str) -> Optional[dict[str, Any]]:
        jid = (job_id or "").strip()
        if not jid:
            return None
        for it in self._load_registry():
            if it.get("job_id") == jid:
                return dict(it)
        return None

    def _exec_vm(
        self,
        s: Any,
        code: str,
        *,
        label: str,
        timeout: float,
        account: str = "",
        env_prelude: str = "",
        no_history: bool = True,
    ) -> list[dict[str, Any]]:
        fn = self._engine._execute_on_session
        kwargs: dict[str, Any] = {"label": label, "timeout": timeout, "account": account}
        try:
            params = inspect.signature(fn).parameters
            has_var = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if env_prelude and (has_var or "env_prelude" in params):
                kwargs["env_prelude"] = env_prelude
            if no_history and (has_var or "no_history" in params):
                kwargs["no_history"] = True
        except (TypeError, ValueError):
            pass
        return fn(s, code, **kwargs)

    @staticmethod
    def _merge_incremental_telemetry(
        prev: Optional[dict[str, Any]], delta: dict[str, Any]
    ) -> dict[str, Any]:
        if not isinstance(prev, dict):
            return delta
        merged = dict(prev)
        if delta.get("progress_pct") is not None:
            for k in (
                "progress_pct",
                "current",
                "total",
                "unit",
                "rate",
                "eta_seconds",
                "eta_human",
                "eta_iso",
                "eta_until_epoch",
            ):
                merged[k] = delta.get(k)
        merged_metrics = dict(prev.get("latest_metrics") or {})
        merged_metrics.update(delta.get("latest_metrics") or {})
        merged["latest_metrics"] = merged_metrics
        combined_series = [
            *(prev.get("loss_series") or []),
            *(delta.get("loss_series") or []),
        ]
        merged["loss_series"] = _downsample_series(combined_series)
        merged["loss_points_total"] = int(prev.get("loss_points_total") or 0) + int(
            delta.get("loss_points_total") or 0
        )
        prev_errs = list(prev.get("error_lines") or [])
        seen = {e.get("text") for e in prev_errs if isinstance(e, dict)}
        for err in delta.get("error_lines") or []:
            if isinstance(err, dict) and err.get("text") not in seen:
                prev_errs.append(err)
                seen.add(err.get("text"))
        merged["error_lines"] = prev_errs[:MAX_ERROR_HIGHLIGHTS]
        return merged

    def start_job(
        self,
        *,
        code: str = "",
        command: str = "",
        file_path: str = "",
        label: str = "",
        session: str = "",
        accelerator: str = "",
        high_mem: bool = False,
        auto_create: bool = True,
        auto_stop_on_complete: bool = False,
        account: str = "",
        owner: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        """Launch a detached Python or Bash background job on a Colab VM (returns immediately)."""
        payload_text = ""
        kind = "python"
        derived_label = (label or "").strip()

        if (file_path or "").strip():
            fp = Path(file_path).expanduser().resolve()
            if not fp.is_file():
                raise FileNotFoundError(f"本地脚本文件不存在：{file_path}")
            payload_text = fp.read_text(encoding="utf-8")
            kind = "bash" if fp.suffix.lower() == ".sh" else "python"
            derived_label = derived_label or fp.name
        elif (command or "").strip():
            payload_text = command
            kind = "bash"
            derived_label = derived_label or command.strip().splitlines()[0][:60]
        elif (code or "").strip():
            payload_text = code
            kind = "python"
            derived_label = derived_label or code.strip().splitlines()[0][:60]
        else:
            raise ValueError("请提供 code（Python代码）、command（Shell命令）或 file_path（本地脚本路径）")

        s, auto_created = self._engine.resolve_or_create_session(
            session=session,
            accelerator=accelerator,
            high_mem=high_mem,
            auto_create=auto_create,
            account=account,
        )
        if auto_created:
            on_create_cb = getattr(self._engine, "_on_auto_create", None)
            if callable(on_create_cb):
                try:
                    on_create_cb(s, account=account, source="colabhub")
                except Exception:
                    pass
        lease_mgr = getattr(self._engine, "_gpu_lease_manager", None)
        if lease_mgr is None:
            from gpu_leases import GpuLeaseManager

            lease_mgr = GpuLeaseManager()
        lease_mgr.check_mutation_allowed(
            s.endpoint,
            caller_owner=owner,
            force=force,
            action_label="启用完成后自动停机的后台任务" if auto_stop_on_complete else "启动后台任务",
        )
        job_id = f"job-{uuid.uuid4().hex[:8]}"
        start_code = _build_start_job_code(
            job_id,
            kind,
            payload_text,
            auto_stop_on_complete,
        )
        env_prelude = build_env_prelude(get_enabled_secrets())
        outs = self._exec_vm(
            s,
            start_code,
            label=f"start-{job_id}",
            timeout=45.0,
            account=account,
            env_prelude=env_prelude,
            no_history=True,
        )
        text = "".join(
            str(o.get("text") or "") for o in (outs or []) if o.get("output_type") == "stream"
        )
        m = re.search(r"__COLABHUB_JOB_START__=(\{.*\})", text)
        if not m:
            raise RuntimeError(f"云端启动后台任务失败：{scrub_secrets(text[:300])}")
        vm_meta = json.loads(m.group(1))

        now_epoch = time.time()
        canonical_acct = normalize_account_id(
            resolve_account_id(load_settings(), account, strict=False) or account
        )
        entry = {
            "job_id": job_id,
            "label": derived_label or job_id,
            "kind": kind,
            "session": s.name,
            "endpoint": s.endpoint,
            "account_id": canonical_acct,
            "hardware": hardware_label(s.accelerator),
            "pid": vm_meta.get("pid"),
            "log_path": vm_meta.get("log_path", f"/tmp/colabhub_jobs/{job_id}/output.log"),
            "status": "running",
            "exit_code": None,
            "auto_stop_on_complete": bool(auto_stop_on_complete),
            "auto_created": auto_created,
            "started_at": datetime.fromtimestamp(now_epoch, tz=timezone.utc).isoformat(),
            "started_epoch": now_epoch,
            "finished_at": "",
            "telemetry": None,
        }
        self._upsert_job(entry)
        append_hub_log(
            "info",
            "detached-job",
            f"started {job_id} ({kind}) on {s.name}/{entry['hardware']} pid={entry['pid']}",
        )
        return {"ok": True, **entry}

    @staticmethod
    def _is_transient_or_auth_error(exc: Exception) -> bool:
        if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
            return True
        msg_l = str(exc or "").lower()
        return any(
            k in msg_l
            for k in (
                "timeout",
                "timed out",
                "connection",
                "network",
                "proxy",
                "ssl",
                "auth",
                "token",
                "授权",
                "登录",
                "未找到账号",
                "401",
                "403",
                "429",
                "502",
                "503",
                "504",
            )
        )

    def get_job_logs(
        self,
        job_id: str,
        *,
        tail_lines: int = 120,
        offset_bytes: int = 0,
        account: str = "",
    ) -> dict[str, Any]:
        """Poll detached job status, tail/offset logs, and run 0-Token telemetry parsing."""
        rec = self._find_job(job_id)
        if rec is None:
            raise ValueError(f"未找到后台任务 '{job_id}'")

        # Always prefer the job's own canonical account_id so switching active_account never breaks polling
        raw_acct = str(rec.get("account_id") or "").strip() or (account or "").strip()
        acct = normalize_account_id(
            resolve_account_id(load_settings(), raw_acct, strict=False) or raw_acct
        )
        target_ident = str(rec.get("endpoint") or rec.get("session") or "").strip()
        try:
            s, _ = self._engine.resolve_or_create_session(
                session=target_ident,
                auto_create=False,
                account=acct,
            )
        except Exception as exc:
            # Only mark vm_gone if listing this job's own canonical account confirmed the endpoint is absent
            confirmed_gone = False
            exc_msg = str(exc or "")
            if not self._is_transient_or_auth_error(exc):
                if hasattr(self._engine, "sync_sessions") and rec.get("endpoint"):
                    try:
                        _synced, assignments = self._engine.sync_sessions(account=acct)
                        live_eps = {
                            str(getattr(a, "endpoint", "") or "")
                            for a in (assignments or [])
                        }
                        confirmed_gone = str(rec.get("endpoint")) not in live_eps
                    except Exception:
                        confirmed_gone = False
                elif "未找到活跃的 Colab 服务器" in exc_msg or "当前没有运行中的" in exc_msg:
                    confirmed_gone = True

            if confirmed_gone and rec.get("status") not in ("succeeded", "failed", "stopped"):
                rec["status"] = "vm_gone"
                self._upsert_job(rec)
            return {
                "ok": False,
                "error": f"实例已停止或不可达：{exc}",
                **rec,
                "log_text": "",
            }

        prev_eta = ((rec.get("telemetry") or {}).get("eta_until_epoch"))
        off_bytes = max(0, int(offset_bytes or 0))
        poll_code = _build_poll_job_code(
            job_id,
            tail_lines=max(1, min(1000, int(tail_lines or 120))),
            offset_bytes=off_bytes,
            eta_until_epoch=prev_eta if isinstance(prev_eta, (int, float)) else None,
        )
        outs = self._exec_vm(
            s, poll_code, label=f"poll-{job_id}", timeout=30.0, account=acct, no_history=True
        )
        text = "".join(
            str(o.get("text") or "") for o in (outs or []) if o.get("output_type") == "stream"
        )
        m = re.search(r"__COLABHUB_JOB_POLL__=(\{.*\})", text)
        if not m:
            raise RuntimeError(f"读取云端任务日志失败：{scrub_secrets(text[:300])}")
        vm_data = json.loads(m.group(1))

        raw_bytes = base64.b64decode(vm_data.get("log_b64") or "")
        decoded_log = raw_bytes.decode("utf-8", errors="replace")
        total_size = int(vm_data.get("total_size") or 0)
        bytes_read = vm_data.get("bytes_read")
        if off_bytes > 0:
            step_bytes = (
                int(bytes_read)
                if isinstance(bytes_read, int) and bytes_read >= 0
                else len(raw_bytes)
            )
            next_offset_bytes = min(total_size, off_bytes + step_bytes)
        else:
            next_offset_bytes = total_size

        # Strip ANSI escape codes BEFORE scrubbing secrets so colored tokens cannot bypass redaction
        clean_log = scrub_secrets(strip_ansi(decoded_log))
        exit_code = vm_data.get("exit_code")
        alive = bool(vm_data.get("alive"))
        if not vm_data.get("exists"):
            status = "missing"
        elif alive:
            status = "running"
        elif exit_code == 0:
            status = "succeeded"
        elif exit_code == -15:
            status = "stopped"
        elif exit_code is not None:
            status = "failed"
        else:
            status = "stopped"

        line_offset = int(vm_data.get("line_offset") or 0)
        delta_telemetry = parse_training_telemetry(
            clean_log,
            started_epoch=rec.get("started_epoch"),
            line_offset=line_offset,
        )
        telemetry = (
            self._merge_incremental_telemetry(rec.get("telemetry"), delta_telemetry)
            if off_bytes > 0
            else delta_telemetry
        )

        # Push freshly computed ETA back to VM watchdog immediately when changed
        new_eta = telemetry.get("eta_until_epoch")
        if (
            status == "running"
            and isinstance(new_eta, (int, float))
            and (not isinstance(prev_eta, (int, float)) or abs(new_eta - prev_eta) >= 15.0)
        ):
            try:
                eta_code = (
                    "from pathlib import Path\n"
                    f"Path('/tmp/colabhub_jobs/{job_id}/eta_until').write_text('{new_eta:.1f}', encoding='utf-8')\n"
                )
                self._exec_vm(
                    s, eta_code, label=f"eta-{job_id}", timeout=10.0, account=acct, no_history=True
                )
            except Exception:
                pass

        rec["status"] = status
        rec["exit_code"] = exit_code
        rec["pid"] = vm_data.get("pid") or rec.get("pid")
        rec["finished_at"] = vm_data.get("finished_at") or rec.get("finished_at") or ""
        rec["total_bytes"] = total_size
        rec["telemetry"] = telemetry
        rec["updated_at"] = datetime.now(timezone.utc).isoformat()
        self._upsert_job(rec)

        return {
            "ok": True,
            **rec,
            "log_text": clean_log,
            "line_offset": line_offset,
            "next_offset_bytes": next_offset_bytes,
        }

    def get_job_meta(self, job_id: str) -> Optional[dict[str, Any]]:
        """Look up persisted job metadata across all accounts by job_id."""
        return self._find_job(job_id)

    def stop_job(
        self,
        job_id: str,
        *,
        account: str = "",
        owner: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        """Gracefully terminate (SIGTERM -> SIGKILL) a detached cloud job process group."""
        rec = self._find_job(job_id)
        if rec is None:
            raise ValueError(f"未找到后台任务 '{job_id}'")
        lease_mgr = getattr(self._engine, "_gpu_lease_manager", None)
        if lease_mgr is None:
            from gpu_leases import GpuLeaseManager

            lease_mgr = GpuLeaseManager()
        ep_to_check = str(rec.get("endpoint") or "").strip()
        if ep_to_check:
            lease_mgr.check_mutation_allowed(
                ep_to_check,
                caller_owner=owner,
                force=force,
                action_label="停止后台任务",
            )
        raw_acct = str(rec.get("account_id") or "").strip() or (account or "").strip()
        acct = normalize_account_id(
            resolve_account_id(load_settings(), raw_acct, strict=False) or raw_acct
        )
        s, _ = self._engine.resolve_or_create_session(
            session=rec.get("endpoint") or rec.get("session") or "",
            auto_create=False,
            account=acct,
        )
        if s.endpoint and s.endpoint != ep_to_check:
            lease_mgr.check_mutation_allowed(
                s.endpoint,
                caller_owner=owner,
                force=force,
                action_label="停止后台任务",
            )
        outs = self._exec_vm(
            s, _build_stop_job_code(job_id), label=f"stop-{job_id}", timeout=30.0, account=acct, no_history=True
        )
        text = "".join(
            str(o.get("text") or "") for o in (outs or []) if o.get("output_type") == "stream"
        )
        m = re.search(r"__COLABHUB_JOB_STOP__=(\{.*\})", text)
        killed = True
        if m:
            try:
                killed = bool(json.loads(m.group(1)).get("killed", True))
            except ValueError:
                pass
        if killed:
            rec["status"] = "stopped"
            rec["exit_code"] = -15
            rec["finished_at"] = datetime.now(timezone.utc).isoformat()
            self._upsert_job(rec)
            append_hub_log("info", "detached-job", f"stopped {job_id} on {s.name}")
        return {"ok": killed, "killed": killed, **rec, "raw": scrub_secrets(text[:200])}

    def list_jobs(
        self, *, session: str = "", account: str = "", limit: int = 20
    ) -> list[dict[str, Any]]:
        items = self._load_registry()
        sess_f = (session or "").strip().lower()
        acct_f = normalize_account_id(
            resolve_account_id(load_settings(), account, strict=False) or account
        )
        out = []
        for it in items:
            if sess_f and str(it.get("session") or "").lower() != sess_f and str(it.get("endpoint") or "").lower() != sess_f:
                continue
            if acct_f and normalize_account_id(it.get("account_id")) != acct_f:
                continue
            out.append(it)
            if len(out) >= limit:
                break
        return out

    def check_running_jobs(
        self,
        *,
        active_endpoints: Optional[set[str]] = None,
        account: str = "",
        notify_fn: Callable[[str, str], None] = _send_job_notification,
    ) -> dict[str, Any]:
        """Background sweep for running detached jobs: updates status/ETA and alerts on finish or failure."""
        acct_f = normalize_account_id(
            resolve_account_id(load_settings(), account, strict=False) or account
        )
        running = [
            it
            for it in self._load_registry()
            if it.get("status") == "running"
            and (not acct_f or normalize_account_id(it.get("account_id")) == acct_f)
        ]
        checked = 0
        transitioned: list[dict[str, Any]] = []
        errors: list[str] = []

        for job in running:
            ep = str(job.get("endpoint") or "")
            jid = str(job.get("job_id") or "")
            if not jid:
                continue
            # If caller passed confirmed active endpoints and VM is gone, mark vm_gone & notify once
            if active_endpoints is not None and ep and ep not in active_endpoints:
                rec = self._find_job(jid)
                if rec and rec.get("status") == "running":
                    rec["status"] = "vm_gone"
                    rec["updated_at"] = datetime.now(timezone.utc).isoformat()
                    if not rec.get("notified_terminal"):
                        rec["notified_terminal"] = True
                        self._upsert_job(rec)
                        rc_val = rec.get("exit_code")
                        if not rec.get("auto_stop_on_complete"):
                            notify_fn(
                                "ColabHub 后台任务实例已离线",
                                f"任务 {rec.get('label') or jid} 所在的 {rec.get('hardware') or 'VM'} ({rec.get('session')}) 已停止或释放",
                            )
                        elif rc_val != 0:
                            rc_hint = f"exit={rc_val}" if rc_val is not None else "未捕获退出码"
                            notify_fn(
                                "ColabHub 后台任务实例已离线（未确认成功）",
                                f"任务 {rec.get('label') or jid} 所在的 {rec.get('hardware') or 'VM'} ({rec.get('session')}) 已释放（{rc_hint}），请检查日志与输出产物",
                            )
                        transitioned.append({"job_id": jid, "status": "vm_gone"})
                    else:
                        self._upsert_job(rec)
                continue

            try:
                checked += 1
                res = self.get_job_logs(jid, tail_lines=80, account=str(job.get("account_id") or acct_f))
                new_status = str(res.get("status") or "running")
                if new_status in ("succeeded", "failed", "stopped"):
                    rec = self._find_job(jid)
                    if rec and not rec.get("notified_terminal"):
                        rec["notified_terminal"] = True
                        self._upsert_job(rec)
                        lbl = str(rec.get("label") or jid)
                        hw = str(rec.get("hardware") or "VM")
                        sess = str(rec.get("session") or ep)
                        rc = res.get("exit_code")
                        if new_status == "succeeded":
                            stop_note = "（已触发完结自动停机）" if rec.get("auto_stop_on_complete") else ""
                            notify_fn(
                                "ColabHub 后台任务已完成",
                                f"{lbl} 在 {hw} ({sess}) 执行成功 (exit=0){stop_note}",
                            )
                            append_hub_log("info", "detached-job", f"Job {jid} ({lbl}) succeeded on {sess}")
                        elif new_status == "failed":
                            err_lines = (res.get("telemetry") or {}).get("error_lines") or []
                            hint = f"：{err_lines[-1]['text'][:90]}" if err_lines else ""
                            notify_fn(
                                "ColabHub 后台任务执行失败",
                                f"{lbl} 在 {hw} ({sess}) 异常退出 (exit={rc}){hint}",
                            )
                            append_hub_log("warn", "detached-job", f"Job {jid} ({lbl}) failed (rc={rc}) on {sess}")
                        transitioned.append({"job_id": jid, "status": new_status, "exit_code": rc})
            except Exception as exc:
                errors.append(f"{jid}: {exc}")

        return {"checked": checked, "transitioned": transitioned, "errors": errors}
