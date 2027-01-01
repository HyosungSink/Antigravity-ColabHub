"""Shared constants, hardware catalog, region/hardware probe, and helpers for ColabHub."""

from __future__ import annotations

import json
import logging
import posixpath
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import quote

from colab_cli.client import (
    Accelerator,
    ColabRequestError,
    RuntimeProxyInfo,
    Shape,
    TooManyAssignmentsError,
    Variant,
    resolve_assign_shape,
)
from colab_cli.state import SessionState
from colab_cli.utils import get_status_code

logger = logging.getLogger("colabhub.engine.utils")

TOKEN_REFRESH_MARGIN = timedelta(minutes=5)
MAX_OUTPUT_CHARS = 24000
COLAB_IDLE_TIMEOUT_MINUTES = 90
TITLE_REGEX = re.compile(r"^\s*#\s*@title\s+(.*)", re.MULTILINE)
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
ENV_KEY_REGEX = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

GPU_MAP: dict[str, Accelerator] = {
    "T4": Accelerator.T4,
    "L4": Accelerator.L4,
    "G4": Accelerator.G4,
    "A100": Accelerator.A100,
    "H100": Accelerator.H100,
}
TPU_MAP: dict[str, Accelerator] = {
    "V5E1": Accelerator.V5E1,
    "V6E1": Accelerator.V6E1,
}

# Only these accelerators offer a distinct High-RAM (shape=hm) machine shape on /tun/m/assign.
HIGH_MEM_SUPPORTED_ACCELERATORS = frozenset(
    {Accelerator.NONE, Accelerator.T4, Accelerator.A100}
)

GCP_REGION_LABELS: dict[str, str] = {
    "us-central1": "美国中北部 (Iowa)",
    "us-east1": "美国东部 (South Carolina)",
    "us-east4": "美国东部 (Virginia)",
    "us-west1": "美国西部 (Oregon)",
    "us-west4": "美国西部 (Las Vegas)",
    "europe-west1": "欧洲西部 (Belgium)",
    "europe-west4": "欧洲西部 (Netherlands)",
    "asia-east1": "亚洲东部 (Taiwan)",
    "asia-northeast1": "亚洲东北 (Tokyo)",
    "asia-southeast1": "亚洲东南 (Singapore)",
    "asia-south1": "亚洲南部 (Mumbai)",
    "southamerica-east1": "南美东部 (Sao Paulo)",
}

HARDWARE_CATALOG: dict[str, dict[str, Any]] = {
    "CPU": {
        "vram": "无 GPU",
        "ram_standard": "~12.7 GB",
        "ram_high_mem": "~51 GB",
        "supports_high_mem": True,
        "note": "轻量脚本、数据清洗与调试",
    },
    "T4": {
        "vram": "15 GB",
        "ram_standard": "~12.7 GB",
        "ram_high_mem": "~51 GB",
        "supports_high_mem": True,
        "note": "入门 GPU · 推理与中小模型",
    },
    "L4": {
        "vram": "22.5 GB",
        "ram_standard": "~53 GB",
        "ram_high_mem": None,
        "supports_high_mem": False,
        "note": "高性价比 GPU · 固定高内存规格",
    },
    "G4": {
        "vram": "96 GB (RTX PRO 6000)",
        "ram_standard": "固定高内存",
        "ram_high_mem": None,
        "supports_high_mem": False,
        "note": "新一代工作站级 GPU · 固定单一规格",
    },
    "A100": {
        "vram": "40 / 80 GB",
        "ram_standard": "~83.5 GB",
        "ram_high_mem": "~167 GB",
        "supports_high_mem": True,
        "note": "旗舰训练 GPU · 大模型微调",
    },
    "H100": {
        "vram": "80 GB",
        "ram_standard": "~167 GB",
        "ram_high_mem": None,
        "supports_high_mem": False,
        "note": "超大规模训练与推理 · 固定高内存规格",
    },
    "V5E1": {
        "vram": "16 GB HBM",
        "ram_standard": "~47 GB",
        "ram_high_mem": None,
        "supports_high_mem": False,
        "note": "TPU v5e-1 · JAX / PyTorch XLA",
    },
    "V6E1": {
        "vram": "32 GB HBM",
        "ram_standard": "~170 GB",
        "ram_high_mem": None,
        "supports_high_mem": False,
        "note": "TPU v6e-1 · 高带宽矩阵加速",
    },
}

SPECS_PROBE_CODE = r"""
import importlib.metadata as _cm_meta
import json as _cm_json
import os as _cm_os
import platform as _cm_plat
import re as _cm_re
import shutil as _cm_shutil
import subprocess as _cm_sub
import urllib.request as _cm_req

_cm_info = {
    "hostname": _cm_plat.node(),
    "cwd": _cm_os.getcwd(),
    "python_version": _cm_plat.python_version(),
    "cpu_count": _cm_os.cpu_count(),
    "ram_used_gb": None,
    "ram_total_gb": None,
    "disk_used_gb": None,
    "disk_total_gb": None,
    "gpu_name": None,
    "gpu_vram_used_gb": None,
    "gpu_vram_total_gb": None,
    "gpu_util_pct": None,
    "gpu_temp_c": None,
    "cuda_version": None,
    "torch_version": None,
    "region": None,
    "zone": None,
    "location_label": None,
}

try:
    _mem = {}
    with open("/proc/meminfo", "r", encoding="utf-8") as _f:
        for _line in _f:
            if ":" in _line:
                _k, _v = _line.split(":", 1)
                _parts = _v.strip().split()
                if _parts:
                    _mem[_k.strip()] = int(_parts[0])
    if "MemTotal" in _mem:
        _tot = _mem["MemTotal"] / (1024 * 1024)
        _avail = _mem.get("MemAvailable", _mem.get("MemFree", 0)) / (1024 * 1024)
        _cm_info["ram_total_gb"] = round(_tot, 1)
        _cm_info["ram_used_gb"] = round(max(0.0, _tot - _avail), 1)
except Exception:
    pass

try:
    _du = _cm_shutil.disk_usage("/content" if _cm_os.path.exists("/content") else "/")
    _cm_info["disk_total_gb"] = round(_du.total / (1024 ** 3), 1)
    _cm_info["disk_used_gb"] = round(_du.used / (1024 ** 3), 1)
except Exception:
    pass

try:
    _cm_info["torch_version"] = _cm_meta.version("torch")
except Exception:
    pass

if _cm_shutil.which("nvidia-smi"):
    try:
        _q = _cm_sub.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.used,memory.total,utilization.gpu,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=6,
        )
        if _q.returncode == 0 and _q.stdout.strip():
            _cols = [c.strip() for c in _q.stdout.strip().splitlines()[0].split(",")]
            if len(_cols) >= 1 and _cols[0] and "N/A" not in _cols[0].upper():
                _cm_info["gpu_name"] = _cols[0]
            if len(_cols) >= 2:
                try:
                    _cm_info["gpu_vram_used_gb"] = round(float(_cols[1]) / 1024.0, 2)
                except Exception:
                    pass
            if len(_cols) >= 3:
                try:
                    _cm_info["gpu_vram_total_gb"] = round(float(_cols[2]) / 1024.0, 2)
                except Exception:
                    pass
            if len(_cols) >= 4:
                try:
                    _cm_info["gpu_util_pct"] = int(float(_cols[3]))
                except Exception:
                    pass
            if len(_cols) >= 5:
                try:
                    _cm_info["gpu_temp_c"] = int(float(_cols[4]))
                except Exception:
                    pass
    except Exception:
        pass
    try:
        _hdr = _cm_sub.run(["nvidia-smi"], capture_output=True, text=True, timeout=6)
        _m = _cm_re.search(r"CUDA Version:\s*([0-9.]+)", _hdr.stdout or "")
        if _m:
            _cm_info["cuda_version"] = _m.group(1)
    except Exception:
        pass

# Probe GCP zone/region via fast internal GCE metadata, fallback to ipinfo.io
try:
    _r = _cm_req.Request(
        "http://metadata.google.internal/computeMetadata/v1/instance/zone",
        headers={"Metadata-Flavor": "Google"},
    )
    with _cm_req.urlopen(_r, timeout=1.5) as _resp:
        _zraw = _resp.read().decode("utf-8", errors="ignore").strip()
        if _zraw:
            _zone = _zraw.rsplit("/", 1)[-1]
            _cm_info["zone"] = _zone
            _parts = _zone.split("-")
            if len(_parts) >= 2:
                _cm_info["region"] = "-".join(_parts[:-1]) if len(_parts) >= 3 else _zone
except Exception:
    pass

if not _cm_info["region"]:
    try:
        with _cm_req.urlopen("https://ipinfo.io/json", timeout=2.0) as _resp:
            _ipd = _cm_json.loads(_resp.read().decode("utf-8", errors="ignore"))
            _loc = ", ".join(x for x in (_ipd.get("city"), _ipd.get("region"), _ipd.get("country")) if x)
            if _loc:
                _cm_info["location_label"] = _loc
                _cm_info["region"] = _ipd.get("country") or _loc
    except Exception:
        pass

print("__COLAB_SPECS_JSON__=" + _cm_json.dumps(_cm_info, ensure_ascii=False))
"""

_endpoint_locks_guard = threading.Lock()
_endpoint_locks: dict[str, threading.Lock] = {}


def get_endpoint_lock(endpoint: str) -> threading.Lock:
    with _endpoint_locks_guard:
        if len(_endpoint_locks) > 256:
            stale = [k for k, lk in _endpoint_locks.items() if k != endpoint and not lk.locked()]
            for k in stale[: len(stale) // 2 + 1]:
                _endpoint_locks.pop(k, None)
        lock = _endpoint_locks.get(endpoint)
        if lock is None:
            lock = threading.Lock()
            _endpoint_locks[endpoint] = lock
        return lock


def execute_no_history(
    rt: Any,
    code: str,
    *,
    silent: bool = False,
    timeout: float = 60.0,
) -> list[dict[str, Any]]:
    """Execute code on a ColabRuntime with `store_history=False` so secrets never hit IPython history.sqlite."""
    import queue as _q
    import time as _t

    if not code or not code.strip():
        return []

    # Use underlying KernelWebSocketClient directly when available so store_history=False is honored.
    # Only fall back to rt.execute_code() for pure test fakes/mocks without a kernel_client attribute.
    # Never swallow exceptions from a real ColabRuntime.kernel_client and silently downgrade to store_history=True.
    has_kc_attr = hasattr(type(rt), "kernel_client") or "kernel_client" in getattr(
        rt, "__dict__", {}
    )
    if not has_kc_attr:
        return list(rt.execute_code(code, timeout=timeout))

    kc = rt.kernel_client
    mgr = getattr(kc, "_manager", None) if kc is not None else None
    ws_client = getattr(mgr, "client", None) if mgr is not None else None
    if ws_client is None or not hasattr(ws_client, "execute"):
        raise RuntimeError(
            "Colab kernel_client 缺少底层 execute(store_history=False) 接口，已拒绝降级执行以防密钥写入远端历史记录"
        )

    msg_id = ws_client.execute(code, silent=silent, store_history=False, allow_stdin=False)
    outputs: list[dict[str, Any]] = []
    deadline = (_t.monotonic() + float(timeout)) if timeout and timeout > 0 else None

    def _next_msg(getter: Any, label: str) -> dict[str, Any]:
        while True:
            if hasattr(ws_client, "connection_ready") and not ws_client.connection_ready.is_set():
                raise RuntimeError("Connection was lost.")
            wait = 0.5
            if deadline is not None:
                left = deadline - _t.monotonic()
                if left <= 0:
                    raise TimeoutError(f"Timeout waiting for {label} after {timeout:g}s")
                wait = min(wait, left)
            try:
                msg = getter(timeout=wait)
            except _q.Empty:
                continue
            mtype = (msg.get("header") or {}).get("msg_type")
            content = msg.get("content") or {}
            if mtype == "status" and content.get("execution_state") in ("dead", "restarting"):
                raise RuntimeError(f"Kernel {content.get('execution_state')} before execution finished.")
            if (msg.get("parent_header") or {}).get("msg_id") == msg_id:
                return msg

    while True:
        msg = _next_msg(ws_client.get_iopub_msg, "output")
        mtype = (msg.get("header") or {}).get("msg_type")
        content = msg.get("content") or {}
        if mtype == "stream":
            outputs.append({"output_type": "stream", "name": content.get("name", "stdout"), "text": content.get("text", "")})
        elif mtype in ("display_data", "execute_result"):
            outputs.append({"output_type": mtype, "data": content.get("data", {}), "metadata": content.get("metadata", {})})
        elif mtype == "error":
            outputs.append({"output_type": "error", "ename": content.get("ename", "Error"), "evalue": content.get("evalue", ""), "traceback": content.get("traceback", [])})
        elif mtype == "status" and content.get("execution_state") == "idle":
            reply = _next_msg(ws_client.get_shell_msg, "reply")
            reply_content = reply.get("content") or {}
            if reply_content.get("status") == "error" and not any(
                o.get("output_type") == "error" for o in outputs
            ):
                outputs.append(
                    {
                        "output_type": "error",
                        "ename": reply_content.get("ename", "Error"),
                        "evalue": reply_content.get("evalue", ""),
                        "traceback": reply_content.get("traceback", []),
                    }
                )
            return outputs


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text or "")


def hardware_label(accel: str) -> str:
    val = (accel or "NONE").upper()
    return "CPU" if val in ("NONE", "") else val


def format_region_display(region: Optional[str] = None, zone: Optional[str] = None, location_label: Optional[str] = None) -> Optional[str]:
    if region and region in GCP_REGION_LABELS:
        return f"{GCP_REGION_LABELS[region]} · {zone or region}"
    if zone:
        return zone
    if location_label:
        return location_label
    if region:
        return region
    return None


def resolve_hardware(
    accelerator: str, high_mem: bool = False
) -> tuple[Variant, Accelerator, Optional[Shape]]:
    hw = (accelerator or "CPU").strip().upper()
    hw = hw.removeprefix("ACCELERATOR_").removeprefix("NVIDIA_")
    if hw in ("", "CPU", "NONE"):
        variant = Variant.DEFAULT
        accel = Accelerator.NONE
    elif hw == "TPU":
        variant = Variant.TPU
        accel = Accelerator.V5E1
    elif hw in GPU_MAP:
        variant = Variant.GPU
        accel = GPU_MAP[hw]
    elif hw in TPU_MAP:
        variant = Variant.TPU
        accel = TPU_MAP[hw]
    else:
        supported = ", ".join(["CPU", *GPU_MAP.keys(), *TPU_MAP.keys()])
        raise ValueError(f"不支持的硬件型号 '{accelerator}'，可选值：{supported}")
    effective_high_mem = bool(high_mem) and accel in HIGH_MEM_SUPPORTED_ACCELERATORS
    shape = resolve_assign_shape(accel, high_mem=effective_high_mem)
    return variant, accel, shape


def build_colab_web_url(
    endpoint: str, host: str = "https://colab.research.google.com"
) -> str:
    host_clean = host.rstrip("/")
    backend_path = f"/tun/m/{endpoint}"
    dbu_value = quote(backend_path, safe="")
    fragment_value = f"{host_clean}{backend_path}"
    return (
        f"{host_clean}/notebooks/empty.ipynb"
        f"?dbu={dbu_value}"
        f"#datalabBackendUrl={fragment_value}"
    )


def normalize_remote_path(remote_path: str) -> str:
    p = (remote_path or "").strip().replace("\\", "/")
    if not p or p in (".", "./"):
        return "content"
    if p.startswith("/"):
        norm = posixpath.normpath("/" + p.lstrip("/"))
    else:
        if p.startswith("./"):
            p = p[2:]
        if p == "content" or p.startswith("content/"):
            norm = posixpath.normpath("/" + p)
        else:
            norm = posixpath.normpath("/content/" + p)
    cleaned = norm.lstrip("/")
    if cleaned in ("", "."):
        return ""
    return cleaned


def apply_proxy_info(s: SessionState, info: RuntimeProxyInfo) -> None:
    s.token = info.token
    s.url = info.url
    s.token_expires_at = info.expires_at()


def truncate_text(text: str, limit: int = MAX_OUTPUT_CHARS) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    head = limit // 2
    tail = limit - head
    omitted = len(text) - limit
    return (
        f"{text[:head]}\n\n... [omitted {omitted} chars] ...\n\n{text[-tail:]}",
        True,
    )


def format_assignment_error(exc: Exception, accel: Accelerator) -> str:
    raw_detail = str(getattr(exc, "raw_error_detail", "") or str(exc) or "").strip()
    if isinstance(exc, TooManyAssignmentsError):
        detail_suffix = f"（Google 原始返回：{raw_detail[:160]}）" if raw_detail else ""
        return (
            f"创建被拒绝（412）：当前活跃实例数达到上限，或该型号暂时无可用配额{detail_suffix}。"
            "请先停止闲置服务器或检查 Colab 网页端「管理会话」后重试。"
        )
    if isinstance(exc, ColabRequestError):
        status = get_status_code(exc)
        if status == 412 or getattr(exc, "grpc_code", None) == 9:
            return (
                f"创建被 Google 前置条件拒绝（FAILED_PRECONDITION / 412）：{raw_detail[:180]}"
            )
        if status == 400 and accel != Accelerator.NONE:
            return (
                f"当前账号套餐不支持或暂无配额创建 {accel.value}，"
                "请尝试其他可用型号（如 T4 / L4 / CPU）。"
            )
    return f"创建 Colab 服务器失败：{exc}"


def build_env_prelude(env: Optional[dict[str, str]]) -> str:
    if not env:
        return ""
    lines = ["import os"]
    for k, v in env.items():
        if not ENV_KEY_REGEX.fullmatch(str(k)):
            raise ValueError(f"无效的环境变量名：{k!r}")
        lines.append(f"os.environ[{str(k)!r}] = {str(v)!r}")
    return "\n".join(lines) + "\n"


def parse_specs_outputs(raw_outputs: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    text_parts: list[str] = []
    for out in raw_outputs:
        if out.get("output_type") == "stream" and out.get("name") != "stderr":
            text_parts.append(out.get("text", ""))
    combined = "".join(text_parts)
    marker = "__COLAB_SPECS_JSON__="
    if marker not in combined:
        return None
    _, _, after = combined.rpartition(marker)
    line = after.strip().splitlines()[0] if after.strip() else ""
    if not line:
        return None
    try:
        data = json.loads(line)
        if isinstance(data, dict):
            if not data.get("location_label"):
                data["location_label"] = format_region_display(
                    data.get("region"), data.get("zone")
                )
            data["probed_at"] = datetime.now(timezone.utc).isoformat()
            return data
    except (json.JSONDecodeError, ValueError) as exc:
        logger.debug("Failed parsing specs JSON: %s", exc)
    return None
