"""Google Drive mount manager supporting Zero-Browser DriveFS + Official credentials-propagation.

3-tier mount architecture (refresh tokens NEVER leave macOS Keychain):
1. **Reverse SSH Metadata Server (`dfs_ssh`, preferred zero-browser)**:
   Runs a local `127.0.0.1:<ephemeral>` GCE-Metadata-compatible HTTP server on Mac backed
   by macOS Keychain (`colabhub-drive-accounts`) and tunnels it into the Colab VM over
   ColabHub's existing OpenSSH `ControlMaster` via `-R`. Launches `/opt/google/drive/drive`
   directly with native `--features=...,read_only_mode:true|false`. Zero tokens on VM disk.
2. **Short-Lived Token Push Shim (`dfs_push`, zero-SSH fallback)**:
   If SSH ControlMaster is unavailable, launches a minimal memory-only GCE Metadata shim
   on VM loopback receiving ONLY a short-lived (~60m) `access_token` via stdin (NEVER
   written to `/tmp/dfs_creds.json`, NEVER sends `refresh_token` or `client_secret`).
   ColabHub's 4-minute Keep-Alive sweep silently refreshes the token in RAM before expiry.
3. **Official `credentials-propagation` (`official`, fallback / overnight offline mode)**:
   Preserves Google Colab's native browser consent protocol (`start` -> Allow -> `confirm`)
   when zero-browser DriveFS OAuth is not configured or overnight offline runs are needed.

Safety invariant:
- Before removing any mountpoint directory on teardown/remount, strictly checks `/proc/mounts`
  (`in_mounts()`) and refuses to delete files if FUSE is still mounted (prevents wiping Drive).
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import inspect
import json
import logging
import re
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from colab_cli.client import Prod
from colab_cli.runtime import ColabRuntime
from colab_cli.utils import get_status_code

from auth_adapter import create_colab_client
from drive_creds import (
    get_drive_auth_summary,
    mint_drive_access_token,
    resolve_effective_drive_target,
)
from engine_utils import get_endpoint_lock
from proxy_tunnel import sync_process_proxy_env
from settings import (
    atomic_write_json,
    file_lock,
    get_data_dir,
    load_settings,
    normalize_account_id,
    resolve_account_id,
)

logger = logging.getLogger("colabhub.drive-mount")

DEFAULT_MOUNT_PATH = "/content/drive"
AUTH_WAIT_TIMEOUT_SEC = 300.0
EXEC_TIMEOUT_SEC = 360.0
DFS_MOUNT_TIMEOUT_SEC = 90
START_WAIT_SEC = 25.0
CONFIRM_WAIT_SEC = 40.0
_SAFE_MOUNT_PATH_RE = re.compile(r"^/[A-Za-z0-9_./-]+$")
_DFS_PUSH_REFRESH_MARGIN_SEC = 900.0  # Refresh in-memory push shim when < 15 min remain
MAX_DRIVE_MOUNT_STATE_AGE_SEC = 24 * 3600
_PROTECTED_MOUNT_ROOTS = frozenset({
    "/",
    "/content",
    "/root",
    "/etc",
    "/usr",
    "/var",
    "/tmp",
    "/home",
    "/opt",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/mnt",
    "/proc",
    "/sys",
    "/dev",
    "/boot",
})


def _drive_mounts_state_path() -> Path:
    return get_data_dir() / "drive_mounts.json"


def _drive_mounts_lock_path() -> Path:
    return get_data_dir() / ".drive_mounts.lock"


def _fn_accepts_kwarg(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
        return name in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        return False


def normalize_mount_path(raw: str = DEFAULT_MOUNT_PATH) -> str:
    raw_str = (raw or "").strip().replace("\\", "/")
    if not raw_str:
        return DEFAULT_MOUNT_PATH
    p = raw_str
    if not p.startswith("/"):
        p = f"/content/{p.lstrip('./')}"
    p = re.sub(r"/{2,}", "/", p)
    if p != "/":
        p = p.rstrip("/")
    parts = [seg for seg in p.split("/") if seg]
    if any(seg in (".", "..") for seg in parts) or not _SAFE_MOUNT_PATH_RE.match(p):
        raise ValueError(f"无效的挂载路径 '{raw}'，请使用类似 /content/drive 的路径")
    if p in _PROTECTED_MOUNT_ROOTS or len(parts) < 2:
        raise ValueError(
            f"禁止将 Google Drive 挂载到根目录或受保护的系统/工作区根目录 '{p}'，"
            "请指定专用子目录（例如 /content/drive 或 /mnt/gdrive）"
        )
    return p


def parse_propagation_response(resp: Any) -> dict[str, Any]:
    """Safely extract JSON from Colab's XSSI-prefixed credentials-propagation response."""
    text = getattr(resp, "text", "") or ""
    for candidate in (text, text.split("\n", 1)[-1], text.rsplit("\n", 1)[-1]):
        candidate = candidate.strip()
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return {}


def _send_colab_reply(wsclient: Any, deserialize_msg: dict[str, Any], msg_id: Any) -> None:
    reply = wsclient.session.msg(
        "input_reply",
        {"value": {"type": "colab_reply", "colab_msg_id": msg_id}},
    )
    if "header" in deserialize_msg:
        reply["parent_header"] = deserialize_msg["header"]
    wsclient.stdin_channel.send(reply)


def _format_propagation_error(
    status: Optional[int], data: dict[str, Any], account_email: str
) -> str:
    detail = data.get("error") or data.get("message")
    base = f"Google Drive 凭证下发失败（HTTP {status}）" if status else "Google Drive 凭证下发失败"
    if isinstance(detail, str) and detail.strip():
        base += f"：{detail.strip()[:180]}"
    if account_email:
        base += f"。请确认浏览器授权时选择了与当前插件一致的账号（{account_email}）"
    return base


def _pick_vm_reverse_port(endpoint: str) -> int:
    digest = int(hashlib.sha256((endpoint or "colab").encode("utf-8")).hexdigest()[:4], 16)
    return 18012 + (digest % 400)


class _LocalDriveMetadataServer:
    """Mac-side localhost GCE Metadata server backed by macOS Keychain DriveFS credentials."""

    def __init__(
        self,
        drive_account: str,
        mint_fn: Callable[..., dict[str, Any]],
    ) -> None:
        self.drive_account = drive_account
        self._mint_fn = mint_fn
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def _send(self, code: int, body: str | bytes, ctype: str = "text/plain") -> None:
                raw = body.encode("utf-8") if isinstance(body, str) else body
                self.send_response(code)
                self.send_header("Metadata-Flavor", "Google")
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                if raw:
                    self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                flavor = (self.headers.get("Metadata-Flavor") or "").strip()
                if flavor != "Google":
                    self._send(403, "Missing Metadata-Flavor: Google")
                    return
                path = (self.path or "").split("?", 1)[0]
                try:
                    tok_info = parent._mint_fn(parent.drive_account)
                except Exception as exc:
                    self._send(500, f"token mint error: {type(exc).__name__}")
                    return

                if path.endswith("/instance/service-accounts/default/token"):
                    payload = json.dumps(
                        {
                            "access_token": tok_info["access_token"],
                            "expires_in": max(60, int(tok_info.get("expires_in", 3000))),
                            "token_type": "Bearer",
                            "scope": " ".join(tok_info.get("scopes") or []),
                        }
                    )
                    self._send(200, payload, "application/json")
                elif path.endswith("/guest-attributes/auth/user-id"):
                    self._send(200, str(tok_info.get("user_id") or ""))
                elif path.endswith("/email"):
                    self._send(200, str(tok_info.get("email") or ""))
                elif path.endswith("/guest-attributes/auth/scopes"):
                    self._send(200, " ".join(tok_info.get("scopes") or []))
                else:
                    self._send(404, "")

            def log_message(self, *_args: Any) -> None:
                pass

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._httpd.daemon_threads = True
        self.port: int = int(self._httpd.server_address[1])
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name=f"colabhub-dfs-meta-{self.port}",
            daemon=True,
        )
        self._thread.start()

    def close(self) -> None:
        try:
            self._httpd.shutdown()
        except Exception:
            pass
        try:
            self._httpd.server_close()
        except Exception:
            pass


# Stdlib-only memory-only VM shim (ONLY used in dfs_push fallback when SSH -R is unavailable).
# Receives short-lived access_token via stdin; NEVER writes tokens to disk; NEVER holds refresh_token.
_VM_PUSH_SHIM_SOURCE = r'''
import hmac, http.server, json, os, sys, threading, time

_raw = sys.stdin.read()
_init = json.loads(_raw) if _raw.strip() else {}
LOCK = threading.Lock()
STATE = {
    "access_token": str(_init.get("access_token") or ""),
    "expires_at": float(_init.get("expires_at") or (time.time() + 3300)),
    "user_id": str(_init.get("user_id") or ""),
    "email": str(_init.get("email") or ""),
    "scopes": list(_init.get("scopes") or []),
}
SHIM_SECRET = str(_init.get("shim_secret") or "")
PORT = int(os.environ.get("COLABHUB_DFS_SHIM_PORT", "18112"))

class Handler(http.server.BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="text/plain"):
        b = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Metadata-Flavor", "Google")
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        if b:
            self.wfile.write(b)

    def do_GET(self):
        if (self.headers.get("Metadata-Flavor") or "").strip() != "Google":
            self._send(403, "forbidden")
            return
        p = (self.path or "").split("?", 1)[0]
        with LOCK:
            st = dict(STATE)
        if p.endswith("/instance/service-accounts/default/token"):
            self._send(200, json.dumps({
                "access_token": st["access_token"],
                "expires_in": max(60, int(st["expires_at"] - time.time())),
                "token_type": "Bearer",
                "scope": " ".join(st["scopes"]),
            }), "application/json")
        elif p.endswith("/guest-attributes/auth/user-id"):
            self._send(200, st["user_id"])
        elif p.endswith("/email"):
            self._send(200, st["email"])
        elif p.endswith("/guest-attributes/auth/scopes"):
            self._send(200, " ".join(st["scopes"]))
        else:
            self._send(404, "")

    def do_POST(self):
        p = (self.path or "").split("?", 1)[0]
        if p != "/_colabhub/refresh":
            self._send(404, "")
            return
        hdr = str(self.headers.get("X-ColabHub-Shim-Secret") or "")
        if not SHIM_SECRET or not hmac.compare_digest(hdr, SHIM_SECRET):
            self._send(403, "forbidden")
            return
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0 or length > 65536:
            self._send(400, "bad length")
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self._send(400, "bad json")
            return
        tok = str(body.get("access_token") or "").strip()
        if not tok:
            self._send(400, "missing token")
            return
        with LOCK:
            STATE["access_token"] = tok
            if body.get("expires_at"):
                STATE["expires_at"] = float(body["expires_at"])
        self._send(200, json.dumps({"ok": True}), "application/json")

    def log_message(self, *args):
        pass

srv = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
srv.serve_forever()
'''


def _build_dfs_mount_script(
    *,
    mount_path: str,
    transport: str,
    read_only: bool,
    force_remount: bool,
    purge_state: bool,
    timeout_sec: int,
    vm_port: int,
    push_init_payload: Optional[dict[str, Any]] = None,
) -> str:
    """Build stdlib-only VM script for zero-browser DriveFS launch with strict /proc/mounts safety."""
    cfg: dict[str, Any] = {
        "mountpoint": mount_path,
        "transport": transport,
        "readonly": bool(read_only),
        "force": bool(force_remount),
        "purge_state": bool(purge_state),
        "timeout": int(timeout_sec),
        "port": int(vm_port),
    }
    if transport == "dfs_push" and push_init_payload is not None:
        # Short-lived access_token ONLY — never contains refresh_token or client_secret
        cfg["push_init"] = push_init_payload
        cfg["shim_src"] = _VM_PUSH_SHIM_SOURCE
    cfg_b64 = base64.b64encode(json.dumps(cfg).encode("utf-8")).decode("ascii")

    return (
        "def _decode_mount_path(raw_p):\n"
        "    return raw_p.replace('\\\\040', ' ').rstrip('/') or '/'\n"
        "\n"
        "def _in_mounts(mp):\n"
        "    import os\n"
        "    target = mp.rstrip('/') or '/'\n"
        "    try:\n"
        "        target_real = os.path.realpath(target) if os.path.exists(target) else target\n"
        "        target_real = target_real.rstrip('/') or '/'\n"
        "        prefixes = {target, target_real}\n"
        "        with open('/proc/mounts', 'r', encoding='utf-8', errors='replace') as fh:\n"
        "            for line in fh:\n"
        "                parts = line.split()\n"
        "                if len(parts) > 1:\n"
        "                    cur = _decode_mount_path(parts[1])\n"
        "                    for p in prefixes:\n"
        "                        if p == '/' or cur == p or cur.startswith(p + '/'):\n"
        "                            return True\n"
        "    except OSError:\n"
        "        pass\n"
        "    return False\n"
        "\n"
        "def _has_mydrive(mp):\n"
        "    import os\n"
        "    return _in_mounts(mp) and any(os.path.isdir(os.path.join(mp, d)) for d in ('MyDrive', 'My Drive'))\n"
        "\n"
        "def _colabhub_dfs_mount_run():\n"
        "    import base64, json, os, shutil, socket, subprocess, sys, time, urllib.request\n"
        "    _cfg = None\n"
        "    try:\n"
        f"        _cfg = json.loads(base64.b64decode({cfg_b64!r}).decode('utf-8'))\n"
        "        _mp = _cfg['mountpoint']\n"
        "        _transport = _cfg['transport']\n"
        "        _readonly = bool(_cfg['readonly'])\n"
        "        _force = bool(_cfg['force'])\n"
        "        _purge = bool(_cfg['purge_state'])\n"
        "        _timeout = int(_cfg['timeout'])\n"
        "        _port = int(_cfg['port'])\n"
        "        _drive_dir = '/opt/google/drive'\n"
        "        _drive_bin = os.path.join(_drive_dir, 'drive')\n"
        "        _dfs_log = '/root/.config/Google/DriveFS/Logs/drive_fs.txt'\n"
        "        _shim_src_path = '/tmp/colabhub_dfs_shim.py'\n"
        "\n"
        "        def _emit(ok, **extra):\n"
        "            print('COLABHUB_DFS_RESULT ' + json.dumps(dict(ok=ok, **extra), ensure_ascii=False))\n"
        "            sys.stdout.flush()\n"
        "\n"
        "        def _kill_drivefs_and_shim():\n"
        "            try:\n"
        "                import psutil\n"
        "                for p in psutil.process_iter(['pid', 'name', 'cmdline', 'exe']):\n"
        "                    try:\n"
        "                        if p.pid == os.getpid():\n"
        "                            continue\n"
        "                        exe = p.info.get('exe') or ''\n"
        "                        name = p.info.get('name') or ''\n"
        "                        cmd = ' '.join(p.info.get('cmdline') or [])\n"
        "                        if exe == _drive_bin or name == 'drive' or 'colabhub_dfs_shim.py' in cmd:\n"
        "                            p.kill()\n"
        "                    except Exception:\n"
        "                        pass\n"
        "            except ImportError:\n"
        "                subprocess.run(['pkill', '-9', '-x', 'drive'], capture_output=True, check=False)\n"
        "                subprocess.run(['pkill', '-9', '-f', '[c]olabhub_dfs_shim.py'], capture_output=True, check=False)\n"
        "\n"
        "        def _probe_meta(port):\n"
        "            req = urllib.request.Request(\n"
        "                f'http://127.0.0.1:{port}/computeMetadata/v1/instance/service-accounts/default/token',\n"
        "                headers={'Metadata-Flavor': 'Google'},\n"
        "            )\n"
        "            with urllib.request.urlopen(req, timeout=5) as resp:\n"
        "                data = json.loads(resp.read().decode('utf-8'))\n"
        "            return bool(data.get('access_token'))\n"
        "\n"
        "        if not os.path.isfile(_drive_bin):\n"
        "            _emit(False, stage='binary', error='未找到 /opt/google/drive/drive，当前镜像不支持 DriveFS')\n"
        "        elif _has_mydrive(_mp) and not _force:\n"
        "            _emit(True, already_mounted=True, mountpoint=_mp, port=_port, transport=_transport, readonly=_readonly)\n"
        "        else:\n"
        "            _kill_drivefs_and_shim()\n"
        "            time.sleep(0.8)\n"
        "            for _ucmd in (['fusermount', '-uz', _mp], ['umount', '-f', _mp], ['umount', _mp]):\n"
        "                try:\n"
        "                    subprocess.run(_ucmd, capture_output=True, check=False)\n"
        "                except OSError:\n"
        "                    pass\n"
        "            time.sleep(0.4)\n"
        "            if _in_mounts(_mp) or os.path.ismount(_mp):\n"
        "                _emit(False, stage='teardown', error=f'挂载点 {_mp} 仍处于挂载状态，为防止误删真实云盘文件已拒绝清理目录，请先卸载')\n"
        "            else:\n"
        "                _teardown_blocked = False\n"
        "                if os.path.isdir(_mp):\n"
        "                    try:\n"
        "                        _existing_items = os.listdir(_mp)\n"
        "                    except OSError as _le:\n"
        "                        _emit(False, stage='teardown', error=f'无法检查挂载点目录 {_mp} 内容（{_le}），为保护本地数据已拒绝清理')\n"
        "                        _teardown_blocked = True\n"
        "                    else:\n"
        "                        if _existing_items:\n"
        "                            _emit(False, stage='teardown', error=f'挂载点 {_mp} 为非空本地目录（包含 {len(_existing_items)} 项，如 {_existing_items[:3]}），为防止误删本地文件已拒绝删除，请手动清空或更换挂载路径')\n"
        "                            _teardown_blocked = True\n"
        "                        else:\n"
        "                            try:\n"
        "                                os.rmdir(_mp)\n"
        "                            except OSError:\n"
        "                                pass\n"
        "                if not _teardown_blocked:\n"
        "                    os.makedirs(_mp, exist_ok=True)\n"
        "                    if _purge:\n"
        "                        for _sd in ('/root/.config/Google/DriveFS', os.path.join(os.environ.get('HOME', '/root'), '.config/Google/DriveFS')):\n"
        "                            if os.path.isdir(_sd):\n"
        "                                shutil.rmtree(_sd, ignore_errors=True)\n"
        "                    _meta_ok = False\n"
        "                    _meta_err = ''\n"
        "                    if _transport == 'dfs_push':\n"
        "                        _chosen_port = None\n"
        "                        for _cand in range(_port, _port + 30):\n"
        "                            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as _sk:\n"
        "                                try:\n"
        "                                    _sk.bind(('127.0.0.1', _cand))\n"
        "                                    _chosen_port = _cand\n"
        "                                    break\n"
        "                                except OSError:\n"
        "                                    continue\n"
        "                        if _chosen_port is None:\n"
        "                            _emit(False, stage='port', error='VM 本地无可用回环端口用于 DriveFS Metadata Shim')\n"
        "                        else:\n"
        "                            _port = _chosen_port\n"
        "                            _fd = os.open(_shim_src_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)\n"
        "                            with os.fdopen(_fd, 'w', encoding='utf-8') as _sf:\n"
        "                                _sf.write(_cfg['shim_src'])\n"
        "                            _senv = dict(os.environ, COLABHUB_DFS_SHIM_PORT=str(_port))\n"
        "                            with open('/tmp/colabhub_dfs_shim.log', 'w') as _slog:\n"
        "                                _sp = subprocess.Popen(\n"
        "                                    [sys.executable, _shim_src_path],\n"
        "                                    stdin=subprocess.PIPE,\n"
        "                                    stdout=_slog,\n"
        "                                    stderr=subprocess.STDOUT,\n"
        "                                    start_new_session=True,\n"
        "                                    env=_senv,\n"
        "                                )\n"
        "                            _sp.stdin.write(json.dumps(_cfg['push_init']).encode('utf-8'))\n"
        "                            _sp.stdin.close()\n"
        "                            for _ in range(20):\n"
        "                                try:\n"
        "                                    if _probe_meta(_port):\n"
        "                                        _meta_ok = True\n"
        "                                        break\n"
        "                                except Exception as _pe:\n"
        "                                    _meta_err = str(_pe)\n"
        "                                time.sleep(0.3)\n"
        "                    else:\n"
        "                        for _ in range(10):\n"
        "                            try:\n"
        "                                if _probe_meta(_port):\n"
        "                                    _meta_ok = True\n"
        "                                    break\n"
        "                            except Exception as _pe:\n"
        "                                _meta_err = str(_pe)\n"
        "                            time.sleep(0.4)\n"
        "                    if not _meta_ok:\n"
        "                        _emit(False, stage='metadata', error=f'Metadata 服务探测失败（{_transport} / port {_port}）：{_meta_err[:220]}')\n"
        "                    else:\n"
        "                        _features = (\n"
        "                            f'crash_throttle_percentage:100,fuse_max_background:1000,max_read_qps:1000,'\n"
        "                            f'max_write_qps:1000,max_operation_batch_size:15,max_parallel_push_task_instances:10,'\n"
        "                            f'opendir_timeout_ms:{_timeout * 1000},virtual_folders_omit_spaces:true,'\n"
        "                            f'read_only_mode:{\"true\" if _readonly else \"false\"}'\n"
        "                        )\n"
        "                        _prefs = (\n"
        "                            f'trusted_root_certs_file_path:{_drive_dir}/roots.pem,'\n"
        "                            f'feature_flag_restart_seconds:129600,mount_point_path:{_mp}'\n"
        "                        )\n"
        "                        _cmd = [\n"
        "                            _drive_bin,\n"
        "                            '--features=' + _features,\n"
        "                            f'--metadata_server_auth_uri=127.0.0.1:{_port}/computeMetadata/v1',\n"
        "                            '--preferences=' + _prefs,\n"
        "                            _mp,\n"
        "                        ]\n"
        "                        with open('/tmp/colabhub_dfs_drive.log', 'w') as _dlog:\n"
        "                            _dp = subprocess.Popen(\n"
        "                                _cmd,\n"
        "                                stdout=_dlog,\n"
        "                                stderr=subprocess.STDOUT,\n"
        "                                start_new_session=True,\n"
        "                                env={\n"
        "                                    'HOME': os.environ.get('HOME', '/root'),\n"
        "                                    'FUSE_DEV_NAME': '/dev/fuse',\n"
        "                                    'PATH': '/usr/local/bin:/usr/local/sbin:/usr/bin:/usr/sbin:/bin:/sbin:.',\n"
        "                                },\n"
        "                            )\n"
        "                        _deadline = time.time() + _timeout\n"
        "                        _dfs_err = ''\n"
        "                        while time.time() < _deadline:\n"
        "                            if _has_mydrive(_mp):\n"
        "                                break\n"
        "                            if _dp.poll() is not None:\n"
        "                                try:\n"
        "                                    if os.path.isfile(_dfs_log):\n"
        "                                        with open(_dfs_log, 'r', errors='replace') as _lf:\n"
        "                                            _lines = _lf.read().splitlines()\n"
        "                                        _dfs_err = ' | '.join([l for l in _lines if any(k in l for k in ('PERMISSION_DENIED', 'insufficient_scope', 'AUTH_ERROR', 'Failed to', 'CANNOT_'))][-4:])\n"
        "                                except Exception:\n"
        "                                    pass\n"
        "                                break\n"
        "                            time.sleep(0.8)\n"
        "                        if _has_mydrive(_mp):\n"
        "                            _myd = os.path.join(_mp, 'MyDrive') if os.path.isdir(os.path.join(_mp, 'MyDrive')) else os.path.join(_mp, 'My Drive')\n"
        "                            try:\n"
        "                                _cnt = len(os.listdir(_myd))\n"
        "                            except Exception:\n"
        "                                _cnt = None\n"
        "                            _emit(True, mountpoint=_mp, entries=_cnt, port=_port, transport=_transport, readonly=_readonly)\n"
        "                        else:\n"
        "                            _tail = ''\n"
        "                            try:\n"
        "                                with open('/tmp/colabhub_dfs_drive.log', 'r', errors='replace') as _tlf:\n"
        "                                    _tail = _tlf.read()[-800:]\n"
        "                            except Exception:\n"
        "                                pass\n"
        "                            _emit(False, stage='drive', rc=_dp.poll(), error=(_dfs_err or _tail or 'DriveFS 挂载超时')[:400])\n"
        "    finally:\n"
        "        if isinstance(_cfg, dict):\n"
        "            _pi = _cfg.get('push_init')\n"
        "            if isinstance(_pi, dict):\n"
        "                _pi.clear()\n"
        "            _cfg.clear()\n"
        "        del _cfg\n"
        "\n"
        "try:\n"
        "    _colabhub_dfs_mount_run()\n"
        "finally:\n"
        "    del _colabhub_dfs_mount_run, _decode_mount_path, _in_mounts, _has_mydrive\n"
    )


def _build_unmount_script(mount_path: str) -> str:
    return (
        "import json, os, subprocess, sys, time\n"
        f"_mp = {mount_path!r}\n"
        "def _in_mounts(mp):\n"
        "    target = mp.rstrip('/') or '/'\n"
        "    try:\n"
        "        target_real = os.path.realpath(target) if os.path.exists(target) else target\n"
        "        target_real = target_real.rstrip('/') or '/'\n"
        "        prefixes = {target, target_real}\n"
        "        with open('/proc/mounts', 'r', encoding='utf-8', errors='replace') as fh:\n"
        "            for line in fh:\n"
        "                parts = line.split()\n"
        "                if len(parts) > 1:\n"
        "                    cur = parts[1].replace('\\\\040', ' ').rstrip('/') or '/'\n"
        "                    for p in prefixes:\n"
        "                        if p == '/' or cur == p or cur.startswith(p + '/'):\n"
        "                            return True\n"
        "    except OSError:\n"
        "        pass\n"
        "    return False\n"
        "try:\n"
        "    import psutil\n"
        "    for p in psutil.process_iter(['pid', 'name', 'cmdline', 'exe']):\n"
        "        try:\n"
        "            if p.pid == os.getpid():\n"
        "                continue\n"
        "            exe = p.info.get('exe') or ''\n"
        "            name = p.info.get('name') or ''\n"
        "            cmd = ' '.join(p.info.get('cmdline') or [])\n"
        "            if exe == '/opt/google/drive/drive' or name == 'drive' or 'colabhub_dfs_shim.py' in cmd:\n"
        "                p.kill()\n"
        "        except Exception:\n"
        "            pass\n"
        "except ImportError:\n"
        "    subprocess.run(['pkill', '-9', '-x', 'drive'], capture_output=True, check=False)\n"
        "    subprocess.run(['pkill', '-9', '-f', '[c]olabhub_dfs_shim.py'], capture_output=True, check=False)\n"
        "time.sleep(0.5)\n"
        "for _cmd in (['fusermount', '-uz', _mp], ['umount', '-f', _mp], ['umount', _mp]):\n"
        "    subprocess.run(_cmd, capture_output=True, check=False)\n"
        "time.sleep(0.3)\n"
        "still = _in_mounts(_mp) or os.path.ismount(_mp)\n"
        "print('COLABHUB_DFS_UNMOUNT ' + json.dumps({'ok': not still, 'still_mounted': still, 'mountpoint': _mp}))\n"
    )


@dataclass
class DriveMountJob:
    job_id: str
    endpoint: str
    session: str
    account_id: str
    account_email: str
    mount_path: str = DEFAULT_MOUNT_PATH
    force_remount: bool = False
    mode: str = "official"  # dfs | official
    transport: str = "official"  # dfs_ssh | dfs_push | official
    read_only: bool = False
    drive_account: str = ""
    status: str = "starting"  # starting | awaiting_auth | mounting | mounted | error | cancelled
    auth_url: Optional[str] = None
    message: str = "正在准备挂载 Google Drive…"
    error: Optional[str] = None
    started_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    ready_event: threading.Event = field(default_factory=threading.Event, repr=False)
    confirm_event: threading.Event = field(default_factory=threading.Event, repr=False)
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    done_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _runtime: Any = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "endpoint": self.endpoint,
            "session": self.session,
            "account_id": self.account_id,
            "account_email": self.account_email,
            "mount_path": self.mount_path,
            "mode": self.mode,
            "transport": self.transport,
            "read_only": self.read_only,
            "drive_account": self.drive_account,
            "status": self.status,
            "auth_url": self.auth_url,
            "message": self.message,
            "error": self.error,
            "finished": self.status in ("mounted", "error", "cancelled"),
        }


class DriveMountManager:
    """Coordinates Zero-Browser DriveFS (Reverse SSH / Token Push) and Official Drive mounting."""

    def __init__(
        self,
        engine: Any,
        get_credentials_for_account_fn: Callable[[str], tuple[Any, Optional[str], Optional[str]]],
        get_user_email_fn: Callable[[Any], Optional[str]],
        on_mounted: Optional[Callable[[str, str], None]] = None,
        *,
        runtime_cls: Any = ColabRuntime,
        ssh_tunnel_manager: Any = None,
        mint_token_fn: Callable[..., dict[str, Any]] = mint_drive_access_token,
        auth_wait_timeout: float = AUTH_WAIT_TIMEOUT_SEC,
        start_wait_timeout: float = START_WAIT_SEC,
        confirm_wait_timeout: float = CONFIRM_WAIT_SEC,
    ) -> None:
        self._engine = engine
        self._get_credentials_for_account = get_credentials_for_account_fn
        self._get_user_email = get_user_email_fn
        self._on_mounted = on_mounted
        self._runtime_cls = runtime_cls
        self._ssh_tunnel_manager = ssh_tunnel_manager
        self._mint_token_fn = mint_token_fn
        self._auth_wait_timeout = float(auth_wait_timeout)
        self._start_wait_timeout = float(start_wait_timeout)
        self._confirm_wait_timeout = float(confirm_wait_timeout)
        self._lock = threading.RLock()
        self._jobs_by_id: dict[str, DriveMountJob] = {}
        self._active_by_endpoint: dict[str, DriveMountJob] = {}
        # endpoint -> (mount_path, account_id)
        self._mounted_by_endpoint: dict[str, tuple[str, str]] = {}
        # endpoint -> rich mount metadata (internal; shim_secret never returned to callers)
        self._mount_info_by_endpoint: dict[str, dict[str, Any]] = {}
        # endpoint -> Mac _LocalDriveMetadataServer instance
        self._local_meta_servers: dict[str, _LocalDriveMetadataServer] = {}
        # Dedicated per-endpoint locks serializing _LocalDriveMetadataServer setup/teardown
        self._endpoint_meta_locks: dict[str, threading.RLock] = {}

    def _get_endpoint_meta_lock(self, endpoint: str) -> threading.RLock:
        ep = (endpoint or "").strip()
        with self._lock:
            if len(self._endpoint_meta_locks) > 256:
                stale = [
                    k
                    for k, lk in self._endpoint_meta_locks.items()
                    if k != ep and k not in self._local_meta_servers and k not in self._mount_info_by_endpoint
                ]
                for k in stale[: len(stale) // 2 + 1]:
                    self._endpoint_meta_locks.pop(k, None)
            lock = self._endpoint_meta_locks.get(ep)
            if lock is None:
                lock = threading.RLock()
                self._endpoint_meta_locks[ep] = lock
            return lock

    def _set_local_meta_server(self, endpoint: str, srv: _LocalDriveMetadataServer) -> None:
        """Assign a _LocalDriveMetadataServer for endpoint, closing any replaced server outside self._lock."""
        old_srv: Optional[_LocalDriveMetadataServer] = None
        with self._lock:
            existing = self._local_meta_servers.get(endpoint)
            if existing is not None and existing is not srv:
                old_srv = self._local_meta_servers.pop(endpoint, None)
            self._local_meta_servers[endpoint] = srv
        if old_srv is not None:
            try:
                old_srv.close()
            except Exception:
                pass

    def set_ssh_tunnel_manager(self, ssh_tunnel_manager: Any) -> None:
        self._ssh_tunnel_manager = ssh_tunnel_manager

    def _save_mounts_state(
        self,
        *,
        upsert_endpoints: Optional[set[str]] = None,
        remove_endpoints: Optional[set[str]] = None,
    ) -> None:
        """Atomically read-modify-write active Drive mount metadata (0o600; never writes OAuth tokens).

        Only updates `upsert_endpoints` (or currently tracked in-memory endpoints when both args
        are omitted) and removes `remove_endpoints`, preserving live entries from sibling processes.
        """
        remove_set = {e.strip() for e in (remove_endpoints or set()) if e and e.strip()}
        with self._lock:
            if upsert_endpoints is None and not remove_set:
                target_upserts = set(self._mount_info_by_endpoint.keys())
            else:
                target_upserts = {e.strip() for e in (upsert_endpoints or set()) if e and e.strip()}
            now = time.time()
            local_updates: dict[str, dict[str, Any]] = {}
            for ep in target_upserts:
                info = self._mount_info_by_endpoint.get(ep)
                if not isinstance(info, dict):
                    remove_set.add(ep)
                    continue
                local_updates[ep] = {
                    "endpoint": ep,
                    "mount_path": str(info.get("mount_path") or DEFAULT_MOUNT_PATH),
                    "account_id": str(info.get("account_id") or ""),
                    "session": str(info.get("session") or ""),
                    "drive_account": str(info.get("drive_account") or ""),
                    "mode": str(info.get("mode") or "official"),
                    "transport": str(info.get("transport") or "official"),
                    "read_only": bool(info.get("read_only", False)),
                    "vm_port": info.get("vm_port"),
                    "local_port": info.get("local_port"),
                    "shim_secret": info.get("shim_secret") if info.get("transport") == "dfs_push" else None,
                    "token_expires_at": info.get("token_expires_at"),
                    "mounted_at": str(info.get("mounted_at") or datetime.now(timezone.utc).isoformat()),
                    "saved_at": now,
                }

        if not local_updates and not remove_set:
            return

        state_path = _drive_mounts_state_path()
        try:
            with file_lock(_drive_mounts_lock_path()):
                if not local_updates and not state_path.is_file():
                    return
                disk_mounts = self._load_disk_mounts()
                changed = bool(local_updates)
                for ep in remove_set:
                    if ep in disk_mounts:
                        disk_mounts.pop(ep, None)
                        changed = True
                for ep, rec in local_updates.items():
                    disk_mounts[ep] = rec
                if not changed and state_path.is_file():
                    return
                atomic_write_json(
                    state_path,
                    {"version": 1, "updated_at": time.time(), "mounts": disk_mounts},
                    mode=0o600,
                )
        except Exception as exc:
            logger.debug("Skipping drive_mounts.json write: %s", exc)

    def _load_disk_mounts_checked(
        self, *, max_age_sec: float = MAX_DRIVE_MOUNT_STATE_AGE_SEC
    ) -> tuple[dict[str, dict[str, Any]], bool]:
        """Return `(valid_mounts, authoritative)` where `authoritative` is True when drive_mounts.json exists and parsed."""
        path = _drive_mounts_state_path()
        if not path.is_file():
            return {}, False
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}, False
        mounts = raw.get("mounts") if isinstance(raw, dict) else None
        if not isinstance(mounts, dict):
            return {}, False
        now = time.time()
        valid: dict[str, dict[str, Any]] = {}
        for ep, rec in mounts.items():
            if not isinstance(ep, str) or not ep.strip() or not isinstance(rec, dict):
                continue
            saved_at = float(rec.get("saved_at") or raw.get("updated_at") or 0.0)
            if saved_at > 0 and (now - saved_at) > float(max_age_sec):
                continue
            valid[ep.strip()] = dict(rec)
        return valid, True

    def _load_disk_mounts(self, *, max_age_sec: float = MAX_DRIVE_MOUNT_STATE_AGE_SEC) -> dict[str, dict[str, Any]]:
        valid, _auth = self._load_disk_mounts_checked(max_age_sec=max_age_sec)
        return valid

    def reattach_dfs_ssh_tunnel(self, endpoint: str) -> dict[str, Any]:
        """Ensure Mac-side _LocalDriveMetadataServer + SSH -R reverse forward are alive for a dfs_ssh mount."""
        ep = (endpoint or "").strip()
        if not ep or self._ssh_tunnel_manager is None:
            return {"ok": False, "endpoint": ep, "reason": "missing_ssh_manager"}

        with self._get_endpoint_meta_lock(ep):
            with self._lock:
                info = dict(self._mount_info_by_endpoint.get(ep) or {})
                existing_srv = self._local_meta_servers.get(ep)
            if not info or info.get("transport") != "dfs_ssh":
                return {"ok": False, "endpoint": ep, "reason": "not_dfs_ssh"}

            vm_port = int(info.get("vm_port") or _pick_vm_reverse_port(ep))
            old_local_port = info.get("local_port")
            drive_aid = str(info.get("drive_account") or info.get("account_id") or "")
            compute_aid = str(info.get("account_id") or "")
            if not drive_aid:
                return {"ok": False, "endpoint": ep, "reason": "missing_drive_account"}

            # If existing server serves a different Google account or its server thread died, replace cleanly.
            if existing_srv is not None:
                srv_acct = (
                    getattr(existing_srv, "drive_account", "")
                    or getattr(existing_srv, "_drive_account", "")
                )
                srv_thr = getattr(existing_srv, "_thread", None)
                srv_dead = srv_thr is not None and not srv_thr.is_alive()
                if srv_dead or normalize_account_id(srv_acct) != normalize_account_id(drive_aid):
                    with self._lock:
                        stale_srv = self._local_meta_servers.pop(ep, None)
                    if stale_srv is not None:
                        try:
                            stale_srv.close()
                        except Exception:
                            pass
                    existing_srv = None

            # Check if both local metadata server and reverse SSH tunnel are already healthy
            if existing_srv is not None and hasattr(self._ssh_tunnel_manager, "is_reverse_forward_alive"):
                try:
                    if self._ssh_tunnel_manager.is_reverse_forward_alive(ep, vm_port):
                        return {"ok": True, "endpoint": ep, "already_alive": True, "vm_port": vm_port}
                except Exception:
                    pass

            try:
                s, _ = self._engine.resolve_or_create_session(
                    session=ep, auto_create=False, account=compute_aid
                )
            except Exception as exc:
                return {"ok": False, "endpoint": ep, "reason": f"session_unavailable: {exc}"}

            # Start fresh local metadata server if needed and bind -R <vm_port> -> <local_port>
            srv = existing_srv
            created_srv = False
            if srv is None:
                srv = _LocalDriveMetadataServer(drive_aid, self._mint_token_fn)
                created_srv = True
            try:
                start_rev_fn = self._ssh_tunnel_manager.start_reverse_forward
                start_kwargs: dict[str, Any] = {
                    "remote_port": vm_port,
                    "local_port": srv.port,
                    "session_state": s,
                    "account": compute_aid,
                }
                if old_local_port:
                    if _fn_accepts_kwarg(start_rev_fn, "prev_local_port"):
                        start_kwargs["prev_local_port"] = int(old_local_port)
                    elif hasattr(self._ssh_tunnel_manager, "stop_reverse_forward"):
                        stop_rev_fn = self._ssh_tunnel_manager.stop_reverse_forward
                        try:
                            if _fn_accepts_kwarg(stop_rev_fn, "local_port"):
                                stop_rev_fn(ep, remote_port=vm_port, local_port=int(old_local_port))
                            else:
                                stop_rev_fn(ep, remote_port=vm_port)
                        except Exception:
                            pass
                start_rev_fn(**start_kwargs)
                still_tracked = False
                replaced_srv: Optional[_LocalDriveMetadataServer] = None
                with self._lock:
                    cur_info = self._mount_info_by_endpoint.get(ep)
                    if isinstance(cur_info, dict) and cur_info.get("transport") == "dfs_ssh":
                        existing_stored = self._local_meta_servers.get(ep)
                        if existing_stored is not None and existing_stored is not srv:
                            replaced_srv = self._local_meta_servers.pop(ep, None)
                        self._local_meta_servers[ep] = srv
                        cur_info["local_port"] = srv.port
                        still_tracked = True
                if replaced_srv is not None:
                    try:
                        replaced_srv.close()
                    except Exception:
                        pass
                if not still_tracked:
                    try:
                        srv.close()
                    except Exception:
                        pass
                    if hasattr(self._ssh_tunnel_manager, "stop_reverse_forward"):
                        stop_rev_fn = self._ssh_tunnel_manager.stop_reverse_forward
                        try:
                            if _fn_accepts_kwarg(stop_rev_fn, "local_port"):
                                stop_rev_fn(ep, remote_port=vm_port, local_port=int(srv.port))
                            else:
                                stop_rev_fn(ep, remote_port=vm_port)
                        except Exception:
                            pass
                    return {"ok": False, "endpoint": ep, "reason": "endpoint_cleared"}
                self._save_mounts_state(upsert_endpoints={ep})
                logger.info("Re-attached DriveFS Reverse SSH metadata server on %s (vm_port=%d, local_port=%d)", ep, vm_port, srv.port)
                return {"ok": True, "endpoint": ep, "reattached": True, "vm_port": vm_port, "local_port": srv.port}
            except Exception as exc:
                if created_srv:
                    srv.close()
                logger.debug("Failed re-attaching DriveFS Reverse SSH on %s: %s", ep, exc)
                return {"ok": False, "endpoint": ep, "reason": str(exc)[:200]}

    def restore_from_disk(
        self,
        *,
        reattach_tunnels: bool = True,
        sync: bool = False,
        live_endpoints: Optional[set[str]] = None,
    ) -> dict[str, Any]:
        """Synchronize active Drive mount metadata with drive_mounts.json and re-attach dfs_ssh tunnels."""
        disk_mounts, authoritative = self._load_disk_mounts_checked()
        if not disk_mounts and not authoritative:
            return {"restored": 0, "updated": 0, "pruned": 0, "dfs_ssh_targets": []}

        restored = 0
        updated = 0
        pruned = 0
        dfs_ssh_targets: list[str] = []
        # (ep, srv, vm_port, srv_port, completely_removed)
        stale_tunnels_to_close: list[tuple[str, _LocalDriveMetadataServer, Optional[int], Optional[int], bool]] = []

        with self._lock:
            if authoritative:
                tracked_eps = set(self._mount_info_by_endpoint.keys()) | set(self._mounted_by_endpoint.keys())
                for ep in tracked_eps:
                    if ep not in disk_mounts:
                        old_info = self._mount_info_by_endpoint.pop(ep, None) or {}
                        self._mounted_by_endpoint.pop(ep, None)
                        old_srv = self._local_meta_servers.pop(ep, None)
                        if old_srv is not None:
                            stale_tunnels_to_close.append(
                                (
                                    ep,
                                    old_srv,
                                    old_info.get("vm_port") if old_info.get("transport") == "dfs_ssh" else None,
                                    getattr(old_srv, "port", None),
                                    True,
                                )
                            )
                        pruned += 1

            for ep, rec in disk_mounts.items():
                if live_endpoints is not None and ep not in live_endpoints:
                    continue
                mp = str(rec.get("mount_path") or DEFAULT_MOUNT_PATH)
                aid = str(rec.get("account_id") or "").strip().lower()
                new_info: dict[str, Any] = {
                    "mount_path": mp,
                    "account_id": aid,
                    "session": str(rec.get("session") or ep),
                    "drive_account": str(rec.get("drive_account") or aid),
                    "mode": str(rec.get("mode") or "official"),
                    "transport": str(rec.get("transport") or "official"),
                    "read_only": bool(rec.get("read_only", False)),
                    "vm_port": rec.get("vm_port"),
                    "local_port": rec.get("local_port"),
                    "shim_secret": rec.get("shim_secret"),
                    "token_expires_at": rec.get("token_expires_at"),
                    "mounted_at": str(rec.get("mounted_at") or ""),
                }
                cur = self._mount_info_by_endpoint.get(ep)
                if cur is None:
                    self._mounted_by_endpoint[ep] = (mp, aid)
                    self._mount_info_by_endpoint[ep] = new_info
                    restored += 1
                else:
                    cur_ma = str(cur.get("mounted_at") or "")
                    new_ma = str(new_info.get("mounted_at") or "")
                    # Only apply disk update if disk mounted_at is not strictly older than in-memory
                    if not (cur_ma and new_ma and new_ma < cur_ma):
                        structural_keys = (
                            "mounted_at",
                            "drive_account",
                            "read_only",
                            "mount_path",
                            "transport",
                            "mode",
                            "vm_port",
                            "account_id",
                        )
                        structural_changed = any(cur.get(k) != new_info.get(k) for k in structural_keys)
                        push_changed = (
                            cur.get("shim_secret") != new_info.get("shim_secret")
                            or cur.get("token_expires_at") != new_info.get("token_expires_at")
                            or cur.get("session") != new_info.get("session")
                        )
                        if structural_changed:
                            old_srv = self._local_meta_servers.pop(ep, None)
                            if old_srv is not None:
                                stale_tunnels_to_close.append(
                                    (
                                        ep,
                                        old_srv,
                                        cur.get("vm_port") if cur.get("transport") == "dfs_ssh" else None,
                                        getattr(old_srv, "port", None),
                                        False,
                                    )
                                )
                            self._mounted_by_endpoint[ep] = (mp, aid)
                            self._mount_info_by_endpoint[ep] = new_info
                            updated += 1
                        elif push_changed or (
                            ep not in self._local_meta_servers and cur.get("local_port") != new_info.get("local_port")
                        ):
                            merged = dict(new_info)
                            if ep in self._local_meta_servers and cur.get("local_port"):
                                merged["local_port"] = cur["local_port"]
                            self._mounted_by_endpoint[ep] = (mp, aid)
                            self._mount_info_by_endpoint[ep] = merged
                            updated += 1

                if self._mount_info_by_endpoint[ep].get("transport") == "dfs_ssh":
                    dfs_ssh_targets.append(ep)

        for ep, old_srv, old_vm_port, old_srv_port, completely_removed in stale_tunnels_to_close:
            try:
                old_srv.close()
            except Exception:
                pass
            if old_vm_port and self._ssh_tunnel_manager is not None:
                try:
                    stop_rev_fn = self._ssh_tunnel_manager.stop_reverse_forward
                    if old_srv_port and _fn_accepts_kwarg(stop_rev_fn, "local_port"):
                        stop_rev_fn(ep, remote_port=int(old_vm_port), local_port=int(old_srv_port))
                    elif completely_removed:
                        stop_rev_fn(ep, remote_port=int(old_vm_port))
                except Exception:
                    pass

        if not disk_mounts:
            return {"restored": 0, "updated": 0, "pruned": pruned, "dfs_ssh_targets": [], "reattached": []}

        reattached: list[str] = []
        if reattach_tunnels and dfs_ssh_targets and self._ssh_tunnel_manager is not None:
            def _do_reattach() -> None:
                for ep in dfs_ssh_targets:
                    res = self.reattach_dfs_ssh_tunnel(ep)
                    if res.get("ok"):
                        reattached.append(ep)

            if sync:
                _do_reattach()
            else:
                threading.Thread(
                    target=_do_reattach,
                    name="colabhub-drive-restore",
                    daemon=True,
                ).start()

        return {
            "restored": restored,
            "updated": updated,
            "pruned": pruned,
            "dfs_ssh_targets": dfs_ssh_targets,
            "reattached": reattached,
        }

    def teardown_local_tunnels_only(self) -> int:
        """Close local _LocalDriveMetadataServer sockets & -R forwards and clear in-memory mount cache WITHOUT wiping disk."""
        with self._lock:
            eps = list(self._local_meta_servers.keys())
        for ep in eps:
            self._teardown_local_meta(ep)
        with self._lock:
            self._mount_info_by_endpoint.clear()
            self._mounted_by_endpoint.clear()
        return len(eps)

    def shutdown(self) -> None:
        """Graceful process exit / hot-reload: close local sockets while preserving drive_mounts.json on disk."""
        self.teardown_local_tunnels_only()
        with self._lock:
            for job in list(self._active_by_endpoint.values()):
                if not job.done_event.is_set():
                    job.cancel_event.set()
                    job.confirm_event.set()
                    job.ready_event.set()
                    job.done_event.set()
            self._active_by_endpoint.clear()

    def get_mounted_path(self, endpoint: str) -> Optional[str]:
        with self._lock:
            entry = self._mounted_by_endpoint.get(endpoint)
            if isinstance(entry, tuple):
                return entry[0]
            return entry if isinstance(entry, str) else None

    def get_mount_info(self, endpoint: str) -> Optional[dict[str, Any]]:
        """Return sanitized mount metadata for an endpoint (strips shim_secret)."""
        with self._lock:
            info = self._mount_info_by_endpoint.get(endpoint)
            if not info:
                mp = self.get_mounted_path(endpoint)
                if not mp:
                    return None
                return {
                    "mounted": True,
                    "mount_path": mp,
                    "mode": "official",
                    "transport": "official",
                    "read_only": False,
                    "drive_account": "",
                }
            return {
                "mounted": True,
                "mount_path": info.get("mount_path", DEFAULT_MOUNT_PATH),
                "mode": info.get("mode", "official"),
                "transport": info.get("transport", "official"),
                "read_only": bool(info.get("read_only", False)),
                "drive_account": str(info.get("drive_account") or ""),
                "mounted_at": str(info.get("mounted_at") or ""),
            }

    def get_job_for_endpoint(self, endpoint: str) -> Optional[dict[str, Any]]:
        with self._lock:
            job = self._active_by_endpoint.get(endpoint)
            if job is None:
                return None
            return job.to_dict()

    def get_job(self, job_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            job = self._jobs_by_id.get(job_id)
            return job.to_dict() if job else None

    def _teardown_local_meta(self, endpoint: str) -> None:
        ep = (endpoint or "").strip()
        if not ep:
            return
        srv = None
        rev_port = None
        rev_local_port = None
        with self._lock:
            srv = self._local_meta_servers.pop(ep, None)
            info = self._mount_info_by_endpoint.get(ep)
            if info and info.get("transport") == "dfs_ssh":
                rev_port = info.get("vm_port")
                rev_local_port = info.get("local_port")
        if srv is not None:
            if not rev_local_port:
                rev_local_port = getattr(srv, "port", None)
            srv.close()
        if rev_port and self._ssh_tunnel_manager is not None:
            try:
                stop_rev_fn = self._ssh_tunnel_manager.stop_reverse_forward
                if rev_local_port and _fn_accepts_kwarg(stop_rev_fn, "local_port"):
                    stop_rev_fn(ep, remote_port=int(rev_port), local_port=int(rev_local_port))
                else:
                    stop_rev_fn(ep, remote_port=int(rev_port))
            except Exception:
                pass

    def clear_endpoint(self, endpoint: str) -> None:
        ep = (endpoint or "").strip()
        if not ep:
            return
        # Always acquire per-endpoint meta lock OUTSIDE self._lock to match reattach/mount ordering.
        with self._get_endpoint_meta_lock(ep):
            self._teardown_local_meta(ep)
            with self._lock:
                self._mounted_by_endpoint.pop(ep, None)
                self._mount_info_by_endpoint.pop(ep, None)
                job = self._active_by_endpoint.pop(ep, None)
                if job is not None and not job.done_event.is_set():
                    job.cancel_event.set()
                    job.confirm_event.set()
                    job.status = "cancelled"
                    job.message = "已取消挂载（实例已停止）"
                    job.finished_at = time.time()
                    job.ready_event.set()
                    job.done_event.set()
            self._save_mounts_state(remove_endpoints={ep})

    def prune_endpoints(self, active_endpoints: set[str], account_id: Optional[str] = None) -> None:
        scope = normalize_account_id(
            resolve_account_id(load_settings(), account_id, strict=False) or account_id
        ) if account_id else ""
        disk_mounts = self._load_disk_mounts()
        to_clear: list[str] = []
        seen: set[str] = set()
        with self._lock:
            for ep, job in list(self._active_by_endpoint.items()):
                if ep not in active_endpoints and (not scope or job.account_id == scope):
                    if ep not in seen:
                        to_clear.append(ep)
                        seen.add(ep)
            for ep, entry in list(self._mounted_by_endpoint.items()):
                if ep not in active_endpoints:
                    rec_scope = entry[1] if isinstance(entry, tuple) else ""
                    if not scope or rec_scope == scope:
                        if ep not in seen:
                            to_clear.append(ep)
                            seen.add(ep)
            for ep, rec in disk_mounts.items():
                if ep not in active_endpoints:
                    rec_scope = str(rec.get("account_id") or "").strip().lower()
                    if not scope or rec_scope == scope:
                        if ep not in seen:
                            to_clear.append(ep)
                            seen.add(ep)
        for ep in to_clear:
            self.clear_endpoint(ep)

    def cancel_for_account(self, account_id: str) -> None:
        scope = normalize_account_id(
            resolve_account_id(load_settings(), account_id, strict=False) or account_id
        )
        if not scope:
            return
        to_clear: list[str] = []
        seen: set[str] = set()
        with self._lock:
            for ep, job in list(self._active_by_endpoint.items()):
                if job.account_id == scope and ep not in seen:
                    to_clear.append(ep)
                    seen.add(ep)
            for ep, entry in list(self._mounted_by_endpoint.items()):
                rec_scope = entry[1] if isinstance(entry, tuple) else ""
                if rec_scope == scope and ep not in seen:
                    to_clear.append(ep)
                    seen.add(ep)
        for ep in to_clear:
            self.clear_endpoint(ep)

    def _is_existing_dfs_transport_healthy(
        self, endpoint: str, prev_info: dict[str, Any], prev_local_meta: Any
    ) -> bool:
        tr = str(prev_info.get("transport") or "")
        if tr == "dfs_ssh":
            if prev_local_meta is None:
                return False
            thr = getattr(prev_local_meta, "_thread", None)
            if thr is not None and not thr.is_alive():
                return False
            if self._ssh_tunnel_manager is None:
                return False
            if hasattr(self._ssh_tunnel_manager, "is_reverse_forward_alive"):
                try:
                    vm_port = int(prev_info.get("vm_port") or _pick_vm_reverse_port(endpoint))
                    return bool(self._ssh_tunnel_manager.is_reverse_forward_alive(endpoint, vm_port))
                except Exception:
                    return False
            return True
        if tr == "dfs_push":
            exp = float(prev_info.get("token_expires_at") or 0.0)
            return bool(prev_info.get("vm_port")) and (exp <= 0.0 or (exp - time.time()) > 60.0)
        return False

    def _run_dfs_zero_browser_mount(
        self,
        *,
        s: Any,
        compute_aid: str,
        drive_aid: str,
        clean_path: str,
        read_only: bool,
        force_remount: bool,
        purge_state: bool,
    ) -> dict[str, Any]:
        """Execute zero-browser DriveFS mount (Reverse SSH preferred, memory-only token push fallback)."""
        with self._get_endpoint_meta_lock(s.endpoint):
            return self._run_dfs_zero_browser_mount_locked(
                s=s,
                compute_aid=compute_aid,
                drive_aid=drive_aid,
                clean_path=clean_path,
                read_only=read_only,
                force_remount=force_remount,
                purge_state=purge_state,
            )

    def _run_dfs_zero_browser_mount_locked(
        self,
        *,
        s: Any,
        compute_aid: str,
        drive_aid: str,
        clean_path: str,
        read_only: bool,
        force_remount: bool,
        purge_state: bool,
    ) -> dict[str, Any]:
        # 1. Verify Keychain DriveFS token is valid on Mac BEFORE touching the VM
        tok_info = self._mint_token_fn(drive_aid)

        # Inspect existing tracked mount BEFORE tearing down local metadata server!
        with self._lock:
            prev_info = dict(self._mount_info_by_endpoint.get(s.endpoint) or {})
            prev_local_meta = self._local_meta_servers.get(s.endpoint)

        matches_existing = (
            not force_remount
            and not purge_state
            and bool(prev_info)
            and str(prev_info.get("mode") or "") == "dfs"
            and str(prev_info.get("mount_path") or "") == clean_path
            and normalize_account_id(prev_info.get("drive_account")) == normalize_account_id(drive_aid)
            and bool(prev_info.get("read_only", False)) == bool(read_only)
            and self._is_existing_dfs_transport_healthy(s.endpoint, prev_info, prev_local_meta)
        )

        # If existing mount differs (RO/account/path/dead transport) or is untracked, force a clean remount
        # so the VM script never short-circuits `already_mounted=True` with stale/wrong state.
        eff_force_remount = bool(force_remount) or (not matches_existing)
        reusing_existing = matches_existing

        transport = "dfs_push"
        vm_port = _pick_vm_reverse_port(s.endpoint)
        local_meta: Optional[_LocalDriveMetadataServer] = None
        shim_secret: Optional[str] = None
        push_init_payload: Optional[dict[str, Any]] = None

        if reusing_existing:
            transport = str(prev_info.get("transport") or "dfs_push")
            vm_port = int(prev_info.get("vm_port") or vm_port)
            local_meta = prev_local_meta if transport == "dfs_ssh" else None
            if transport == "dfs_push":
                # Prepare fallback init payload only in case the VM lost the mount and needs remounting
                shim_secret = secrets.token_urlsafe(32)
                push_init_payload = {
                    "access_token": tok_info["access_token"],
                    "expires_at": float(tok_info["expires_at"]),
                    "user_id": str(tok_info["user_id"]),
                    "email": str(tok_info["email"]),
                    "scopes": list(tok_info.get("scopes") or []),
                    "shim_secret": shim_secret,
                }
        else:
            # Clean up any previous local metadata server for this endpoint now that we are remounting
            self._teardown_local_meta(s.endpoint)

            # 2. Try Mode 1: Reverse SSH Metadata Server (zero tokens on VM!)
            if self._ssh_tunnel_manager is not None:
                try:
                    local_meta = _LocalDriveMetadataServer(drive_aid, self._mint_token_fn)
                    self._ssh_tunnel_manager.start_reverse_forward(
                        remote_port=vm_port,
                        local_port=local_meta.port,
                        session_state=s,
                        account=compute_aid,
                    )
                    transport = "dfs_ssh"
                except Exception as ssh_exc:
                    logger.info(
                        "Reverse SSH DriveFS transport unavailable on %s (%s); falling back to memory-only short-lived token push",
                        s.endpoint,
                        ssh_exc,
                    )
                    if local_meta is not None:
                        local_meta.close()
                        local_meta = None
                    transport = "dfs_push"

            # 3. Fallback Mode 2: Short-lived access_token memory-only VM shim (NO refresh_token!)
            if transport == "dfs_push":
                vm_port = 18112
                shim_secret = secrets.token_urlsafe(32)
                push_init_payload = {
                    "access_token": tok_info["access_token"],
                    "expires_at": float(tok_info["expires_at"]),
                    "user_id": str(tok_info["user_id"]),
                    "email": str(tok_info["email"]),
                    "scopes": list(tok_info.get("scopes") or []),
                    "shim_secret": shim_secret,
                }

        script = _build_dfs_mount_script(
            mount_path=clean_path,
            transport=transport,
            read_only=read_only,
            force_remount=eff_force_remount,
            purge_state=purge_state,
            timeout_sec=DFS_MOUNT_TIMEOUT_SEC,
            vm_port=vm_port,
            push_init_payload=push_init_payload,
        )

        # Execute with store_history=False so even short-lived access_token never enters IPython history
        try:
            outs = self._execute_silent(
                s,
                script,
                label="drive-dfs-mount",
                timeout=float(DFS_MOUNT_TIMEOUT_SEC + 30),
                account=compute_aid,
            )
        except Exception as exc:
            if local_meta is not None and not reusing_existing:
                local_meta.close()
                if self._ssh_tunnel_manager is not None:
                    try:
                        self._ssh_tunnel_manager.stop_reverse_forward(s.endpoint, remote_port=vm_port)
                    except Exception:
                        pass
            raise RuntimeError(f"零浏览器 DriveFS 挂载执行失败：{exc}") from exc

        text = "".join(
            str(o.get("text") or "") for o in (outs or []) if o.get("output_type") == "stream"
        )
        res = None
        for line in text.splitlines():
            if line.startswith("COLABHUB_DFS_RESULT "):
                try:
                    res = json.loads(line[len("COLABHUB_DFS_RESULT "):])
                except ValueError:
                    res = None

        # If Reverse SSH metadata probe failed inside VM (e.g. sshd disallowed -R), retry via dfs_push
        if (
            transport == "dfs_ssh"
            and (not isinstance(res, dict) or (not res.get("ok") and res.get("stage") == "metadata"))
        ):
            if reusing_existing:
                self._teardown_local_meta(s.endpoint)
                local_meta = None
                reusing_existing = False
            else:
                if local_meta is not None:
                    local_meta.close()
                    local_meta = None
                if self._ssh_tunnel_manager is not None:
                    try:
                        self._ssh_tunnel_manager.stop_reverse_forward(s.endpoint, remote_port=vm_port)
                    except Exception:
                        pass
            transport = "dfs_push"
            vm_port = 18112
            shim_secret = secrets.token_urlsafe(32)
            push_init_payload = {
                "access_token": tok_info["access_token"],
                "expires_at": float(tok_info["expires_at"]),
                "user_id": str(tok_info["user_id"]),
                "email": str(tok_info["email"]),
                "scopes": list(tok_info.get("scopes") or []),
                "shim_secret": shim_secret,
            }
            script = _build_dfs_mount_script(
                mount_path=clean_path,
                transport=transport,
                read_only=read_only,
                force_remount=True,
                purge_state=purge_state,
                timeout_sec=DFS_MOUNT_TIMEOUT_SEC,
                vm_port=vm_port,
                push_init_payload=push_init_payload,
            )
            outs = self._execute_silent(
                s,
                script,
                label="drive-dfs-mount-push",
                timeout=float(DFS_MOUNT_TIMEOUT_SEC + 30),
                account=compute_aid,
            )
            text = "".join(
                str(o.get("text") or "") for o in (outs or []) if o.get("output_type") == "stream"
            )
            res = None
            for line in text.splitlines():
                if line.startswith("COLABHUB_DFS_RESULT "):
                    try:
                        res = json.loads(line[len("COLABHUB_DFS_RESULT "):])
                    except ValueError:
                        res = None

        if not isinstance(res, dict) or not res.get("ok"):
            if local_meta is not None and not reusing_existing:
                local_meta.close()
            if transport == "dfs_ssh" and not reusing_existing and self._ssh_tunnel_manager is not None:
                try:
                    self._ssh_tunnel_manager.stop_reverse_forward(s.endpoint, remote_port=vm_port)
                except Exception:
                    pass
            err_msg = (res or {}).get("error") or "零浏览器 DriveFS 挂载未返回成功状态"
            raise RuntimeError(f"零浏览器 DriveFS 挂载失败：{err_msg}")

        already_mounted = bool(res.get("already_mounted", False))
        if already_mounted and reusing_existing:
            # Legitimate idempotent hit: preserve the live local metadata server & existing mount info!
            actual_port = int(prev_info.get("vm_port") or vm_port)
            effective_info = dict(prev_info)
            if local_meta is not None:
                self._set_local_meta_server(s.endpoint, local_meta)
            with self._lock:
                self._mounted_by_endpoint[s.endpoint] = (clean_path, compute_aid)
                self._mount_info_by_endpoint[s.endpoint] = effective_info
        else:
            actual_port = int(res.get("port") or vm_port)
            now_iso = datetime.now(timezone.utc).isoformat()
            if local_meta is not None:
                self._set_local_meta_server(s.endpoint, local_meta)
            with self._lock:
                self._mounted_by_endpoint[s.endpoint] = (clean_path, compute_aid)
                self._mount_info_by_endpoint[s.endpoint] = {
                    "mount_path": clean_path,
                    "account_id": compute_aid,
                    "session": s.name,
                    "drive_account": drive_aid,
                    "mode": "dfs",
                    "transport": transport,
                    "read_only": bool(read_only),
                    "vm_port": actual_port,
                    "local_port": local_meta.port if local_meta is not None else None,
                    "shim_secret": shim_secret,
                    "token_expires_at": float(tok_info["expires_at"]) if transport == "dfs_push" else None,
                    "mounted_at": now_iso,
                }
            self._save_mounts_state(upsert_endpoints={s.endpoint})

        if self._on_mounted is not None:
            try:
                self._on_mounted(s.endpoint, clean_path)
            except Exception:
                pass

        ro_tag = "只读 (RO)" if read_only else "读写 (RW)"
        tr_tag = "Reverse SSH 零落盘" if transport == "dfs_ssh" else "短期令牌内存 Shim"
        cross_tag = f" · 跨账号盘 {drive_aid}" if (compute_aid and drive_aid != compute_aid) else f" · {drive_aid}"
        entries_note = f"（顶层 {res['entries']} 项）" if isinstance(res.get("entries"), int) else ""
        msg = f"零浏览器挂载 Google Drive 成功：{clean_path}/MyDrive{entries_note} [{ro_tag} · {tr_tag}{cross_tag}]"
        return {
            "job_id": uuid.uuid4().hex[:10],
            "endpoint": s.endpoint,
            "session": s.name,
            "account_id": compute_aid,
            "account_email": tok_info.get("email") or drive_aid,
            "mount_path": clean_path,
            "mode": "dfs",
            "transport": transport,
            "read_only": bool(read_only),
            "drive_account": drive_aid,
            "entries": res.get("entries"),
            "already_mounted": already_mounted,
            "status": "mounted",
            "auth_url": None,
            "message": msg,
            "error": None,
            "finished": True,
        }

    def _execute_silent(
        self, s: Any, code: str, *, label: str, timeout: float, account: str
    ) -> list[dict[str, Any]]:
        """Execute VM code without writing to IPython history.sqlite when supported.

        Only signature inspection is guarded by try/except; any runtime/security/network
        exception raised by `_execute_on_session` MUST propagate cleanly without retrying.
        """
        exec_fn = getattr(self._engine, "_execute_on_session", None)
        if not callable(exec_fn):
            raise RuntimeError("当前引擎不支持远端执行")

        params: dict[str, Any] = {}
        try:
            import inspect as _inspect

            params = dict(_inspect.signature(exec_fn).parameters)
        except Exception:
            params = {}

        if "no_history" in params:
            return exec_fn(
                s, code, label=label, timeout=timeout, account=account, no_history=True
            )
        if "store_history" in params:
            return exec_fn(
                s, code, label=label, timeout=timeout, account=account, store_history=False
            )
        return exec_fn(
            s, code, label=label, timeout=timeout, account=account
        )

    def refresh_expiring_shims(
        self,
        *,
        include_dfs_ssh: bool = True,
        reload_from_disk: bool = True,
    ) -> dict[str, Any]:
        """Push fresh 60m access_tokens to active `dfs_push` VM shims and self-heal `dfs_ssh` reverse tunnels."""
        if reload_from_disk:
            self.restore_from_disk(reattach_tunnels=False)

        now = time.time()
        candidates: list[tuple[str, dict[str, Any]]] = []
        dfs_ssh_eps: list[str] = []
        with self._lock:
            for ep, info in self._mount_info_by_endpoint.items():
                tr = info.get("transport")
                if tr == "dfs_push":
                    exp = float(info.get("token_expires_at") or 0.0)
                    if exp > 0 and (exp - now) <= _DFS_PUSH_REFRESH_MARGIN_SEC:
                        candidates.append((ep, dict(info)))
                elif tr == "dfs_ssh" and include_dfs_ssh:
                    dfs_ssh_eps.append(ep)

        refreshed = 0
        refreshed_eps: set[str] = set()
        reattached = 0
        errors: list[str] = []
        for ep, info in candidates:
            drive_aid = str(info.get("drive_account") or "")
            compute_aid = str(info.get("account_id") or "")
            vm_port = int(info.get("vm_port") or 0)
            shim_secret = str(info.get("shim_secret") or "")
            if not (drive_aid and vm_port and shim_secret):
                continue
            try:
                tok_info = self._mint_token_fn(drive_aid, force_refresh=True)
                s, _ = self._engine.resolve_or_create_session(
                    session=ep, auto_create=False, account=compute_aid
                )
                payload = json.dumps(
                    {
                        "access_token": tok_info["access_token"],
                        "expires_at": float(tok_info["expires_at"]),
                    }
                )
                push_code = (
                    "def _colabhub_dfs_refresh_run():\n"
                    "    import urllib.request as _ur\n"
                    "    _req = None\n"
                    "    try:\n"
                    f"        _req = _ur.Request('http://127.0.0.1:{vm_port}/_colabhub/refresh', "
                    f"data={payload.encode('utf-8')!r}, "
                    f"headers={{'Content-Type': 'application/json', 'X-ColabHub-Shim-Secret': {shim_secret!r}}}, "
                    "method='POST')\n"
                    "        with _ur.urlopen(_req, timeout=5) as _resp:\n"
                    "            _resp.read()\n"
                    "    finally:\n"
                    "        del _req\n"
                    "try:\n"
                    "    _colabhub_dfs_refresh_run()\n"
                    "finally:\n"
                    "    del _colabhub_dfs_refresh_run\n"
                )
                outs = self._execute_silent(
                    s, push_code, label="drive-dfs-token-refresh", timeout=15.0, account=compute_aid
                )
                err_items = [
                    o for o in (outs or []) if isinstance(o, dict) and o.get("output_type") == "error"
                ]
                if err_items:
                    first_err = err_items[0]
                    ename = str(first_err.get("ename") or "Error")
                    evalue = str(first_err.get("evalue") or first_err.get("text") or "").strip()
                    detail = f"{ename}: {evalue}" if evalue else ename
                    errors.append(f"{ep}: {detail[:200]}")
                    continue
                with self._lock:
                    cur = self._mount_info_by_endpoint.get(ep)
                    if cur:
                        cur["token_expires_at"] = float(tok_info["expires_at"])
                refreshed += 1
                refreshed_eps.add(ep)
            except Exception as exc:
                errors.append(f"{ep}: {exc}")

        if refreshed_eps:
            self._save_mounts_state(upsert_endpoints=refreshed_eps)

        if include_dfs_ssh and self._ssh_tunnel_manager is not None:
            for ep in dfs_ssh_eps:
                res = self.reattach_dfs_ssh_tunnel(ep)
                if res.get("reattached"):
                    reattached += 1
                elif not res.get("ok") and res.get("reason") not in ("not_dfs_ssh", "missing_ssh_manager"):
                    errors.append(f"{ep}(dfs_ssh): {res.get('reason')}")

        return {"refreshed": refreshed, "reattached": reattached, "errors": errors}

    def start_mount(
        self,
        session: str = "",
        mount_path: str = DEFAULT_MOUNT_PATH,
        account: str = "",
        force_remount: bool = False,
        *,
        mode: str = "auto",
        read_only: Optional[bool] = None,
        drive_account: str = "",
        purge_state: bool = False,
    ) -> dict[str, Any]:
        clean_path = normalize_mount_path(mount_path)
        clean_mode = (mode or "auto").strip().lower()
        if clean_mode not in ("auto", "dfs", "official"):
            raise ValueError(f"不支持的挂载模式 '{mode}'，请使用 auto、dfs 或 official")

        s, _ = self._engine.resolve_or_create_session(
            session=session,
            auto_create=False,
            account=account,
        )
        creds, err, resolved_aid = self._get_credentials_for_account(account)
        if creds is None:
            raise RuntimeError(err or "尚未完成 Google Colab 授权，请先在 ColabHub 面板登录")

        aid = (resolved_aid or "").strip().lower()
        target = resolve_effective_drive_target(
            compute_account=aid,
            explicit_drive_account=drive_account,
            explicit_read_only=read_only,
        )
        eff_read_only = bool(target["read_only"])
        eff_drive_aid = str(target["drive_account"] or aid)
        has_dfs_creds = bool(target["has_dfs_creds"])
        is_cross = bool(target["is_cross_account"])

        if clean_mode == "official":
            if eff_read_only or is_cross:
                raise RuntimeError(
                    "官方 credentials-propagation 模式不支持只读挂载（read_only=True）或跨账号挂载共享 Drive；"
                    "请改用 mode='dfs'（或 mode='auto'）并完成一次性零浏览器 Drive 授权"
                )
        elif clean_mode == "dfs" or (clean_mode == "auto" and has_dfs_creds):
            if not has_dfs_creds:
                raise RuntimeError(
                    f"账号 {eff_drive_aid or '(未指定)'} 尚未完成一次性零浏览器 Drive 授权，"
                    "请先在 ColabHub 面板「账号管理 → 零浏览器 Google Drive 授权」中授权一次"
                )
            return self._run_dfs_zero_browser_mount(
                s=s,
                compute_aid=aid,
                drive_aid=eff_drive_aid,
                clean_path=clean_path,
                read_only=eff_read_only,
                force_remount=bool(force_remount),
                purge_state=bool(purge_state),
            )
        else:
            # mode == "auto" and no DFS credentials yet: NEVER silently downgrade RO or cross-account!
            if eff_read_only or is_cross or (drive_account or "").strip():
                raise RuntimeError(
                    f"已请求{'只读挂载' if eff_read_only else ''}{'与' if (eff_read_only and is_cross) else ''}"
                    f"{f'跨账号共享盘 ({eff_drive_aid})' if (is_cross or (drive_account or '').strip()) else ''}，"
                    f"但账号 {eff_drive_aid} 尚未完成零浏览器 Drive 授权（为保护安全不会静默降级为读写或错误账号）。"
                    "请先在 ColabHub 面板「账号管理」完成一次零浏览器 Drive 授权。"
                )

        # Official credentials-propagation flow
        email = self._get_user_email(creds) or aid or ""

        with self._lock:
            existing = self._active_by_endpoint.get(s.endpoint)
            if existing is not None and not existing.done_event.is_set():
                return existing.to_dict()

            job = DriveMountJob(
                job_id=uuid.uuid4().hex[:10],
                endpoint=s.endpoint,
                session=s.name,
                account_id=aid,
                account_email=email,
                mount_path=clean_path,
                force_remount=bool(force_remount),
                mode="official",
                transport="official",
                read_only=False,
                drive_account=aid,
                status="starting",
                message=f"正在向云端实例 {s.name} 请求{'原地重挂' if force_remount else '挂载'} {clean_path}…",
            )
            self._jobs_by_id[job.job_id] = job
            if len(self._jobs_by_id) > 64:
                finished_ids = [
                    jid
                    for jid, j in self._jobs_by_id.items()
                    if j.done_event.is_set() and jid != job.job_id
                ]
                for old_id in finished_ids[: len(self._jobs_by_id) - 64]:
                    self._jobs_by_id.pop(old_id, None)
            self._active_by_endpoint[s.endpoint] = job

        threading.Thread(
            target=self._run_mount_worker,
            args=(job, s, creds),
            name=f"colab-drive-{job.job_id}",
            daemon=True,
        ).start()

        job.ready_event.wait(timeout=self._start_wait_timeout)
        with self._lock:
            return job.to_dict()

    def unmount_drive(
        self,
        session: str = "",
        mount_path: str = DEFAULT_MOUNT_PATH,
        account: str = "",
    ) -> dict[str, Any]:
        """Safely unmount Google Drive on the VM (verifies /proc/mounts) and clean up Mac metadata server."""
        s, _ = self._engine.resolve_or_create_session(
            session=session,
            auto_create=False,
            account=account,
        )
        raw_mp = (mount_path or "").strip()
        if not raw_mp or raw_mp == DEFAULT_MOUNT_PATH:
            tracked_info = self.get_mount_info(s.endpoint) or {}
            tracked_mp = str(tracked_info.get("mount_path") or "").strip()
            clean_path = normalize_mount_path(tracked_mp or raw_mp or DEFAULT_MOUNT_PATH)
        else:
            clean_path = normalize_mount_path(raw_mp)
        script = _build_unmount_script(clean_path)
        outs = self._execute_silent(
            s, script, label="drive-unmount", timeout=25.0, account=account
        )
        text = "".join(
            str(o.get("text") or "") for o in (outs or []) if o.get("output_type") == "stream"
        )
        err_items = [
            o for o in (outs or []) if isinstance(o, dict) and o.get("output_type") == "error"
        ]
        has_error = bool(err_items)
        res = None
        for line in text.splitlines():
            if line.startswith("COLABHUB_DFS_UNMOUNT "):
                try:
                    parsed = json.loads(line[len("COLABHUB_DFS_UNMOUNT "):])
                    if isinstance(parsed, dict):
                        res = parsed
                except ValueError:
                    res = None

        ok = isinstance(res, dict) and bool(res.get("ok")) and not has_error
        if ok:
            with self._get_endpoint_meta_lock(s.endpoint):
                self._teardown_local_meta(s.endpoint)
                with self._lock:
                    self._mounted_by_endpoint.pop(s.endpoint, None)
                    self._mount_info_by_endpoint.pop(s.endpoint, None)
                self._save_mounts_state(remove_endpoints={s.endpoint})
        if ok:
            still_mounted = False
            msg = f"已安全卸载 {s.name} 上的 Google Drive ({clean_path})"
        elif has_error:
            first_err = err_items[0]
            ename = str(first_err.get("ename") or "Error")
            evalue = str(first_err.get("evalue") or first_err.get("text") or "").strip()
            detail = f"{ename}: {evalue}" if evalue else ename
            still_mounted = bool(res.get("still_mounted", True)) if isinstance(res, dict) else True
            msg = f"卸载 {clean_path} 执行失败（{detail[:200]}），已保留挂载保护状态"
        elif isinstance(res, dict) and res.get("still_mounted"):
            still_mounted = True
            msg = f"卸载 {clean_path} 未完全释放（/proc/mounts 仍有挂载项，请检查占用进程）"
        else:
            still_mounted = bool(res.get("still_mounted", True)) if isinstance(res, dict) else True
            msg = f"卸载 {clean_path} 未收到确认状态，已保留挂载保护状态"
        return {
            "ok": ok,
            "endpoint": s.endpoint,
            "session": s.name,
            "mount_path": clean_path,
            "still_mounted": still_mounted,
            "status": "unmounted" if ok else "error",
            "message": msg,
        }

    def get_mount_status(
        self,
        session: str = "",
        mount_path: str = DEFAULT_MOUNT_PATH,
        account: str = "",
    ) -> dict[str, Any]:
        """Return Drive mount state for a runtime plus authorized zero-browser Drive accounts."""
        auth_summary = get_drive_auth_summary(account=account)
        ep = ""
        if (session or "").strip():
            ep = self._engine.resolve_endpoint_id(session, account=account) or session.strip()
        mount_info = self.get_mount_info(ep) if ep else None
        active_job = self.get_job_for_endpoint(ep) if ep else None
        return {
            "ok": True,
            "endpoint": ep,
            "mount_path": (mount_info or {}).get("mount_path") or normalize_mount_path(mount_path),
            "mounted": bool(mount_info and mount_info.get("mounted")),
            "mount_info": mount_info,
            "active_job": active_job,
            "drive_auth": auth_summary,
        }

    def heal_mount(
        self,
        session: str = "",
        mount_path: str = DEFAULT_MOUNT_PATH,
        account: str = "",
        *,
        purge_state: bool = False,
        mode: str = "auto",
        read_only: Optional[bool] = None,
        drive_account: str = "",
    ) -> dict[str, Any]:
        """Probe Drive FUSE health and perform in-place remount if hung/stale (no GPU/kernel restart)."""
        s, _ = self._engine.resolve_or_create_session(
            session=session,
            auto_create=False,
            account=account,
        )
        prev_info = self.get_mount_info(s.endpoint) or {}
        raw_mp = (mount_path or "").strip()
        if not raw_mp or raw_mp == DEFAULT_MOUNT_PATH:
            tracked_mp = str(prev_info.get("mount_path") or "").strip()
            clean_path = normalize_mount_path(tracked_mp or raw_mp or DEFAULT_MOUNT_PATH)
        else:
            clean_path = normalize_mount_path(raw_mp)
        eff_mode = mode if mode != "auto" else str(prev_info.get("mode") or "auto")
        eff_ro = read_only if read_only is not None else (
            bool(prev_info["read_only"]) if "read_only" in prev_info else None
        )
        eff_drv = (drive_account or "").strip() or str(prev_info.get("drive_account") or "")

        child_probe = (
            "import os, sys; "
            "mp = sys.argv[1]; "
            "cand = os.path.join(mp, 'MyDrive'); "
            "myd = cand if os.path.isdir(cand) else os.path.join(mp, 'My Drive'); "
            "assert os.path.isdir(myd), 'MyDrive missing'; "
            "print(len(os.listdir(myd)))"
        )
        probe_code = (
            "import json, os, subprocess, sys\n"
            f"_mp = {clean_path!r}\n"
            f"_child = {child_probe!r}\n"
            "_status = 'stale'\n"
            "_detail = ''\n"
            "try:\n"
            "    _p = subprocess.run([sys.executable, '-c', _child, _mp], capture_output=True, text=True, timeout=8)\n"
            "    if _p.returncode == 0:\n"
            "        _status = 'healthy'\n"
            "        _detail = f'entries={_p.stdout.strip()}'\n"
            "    else:\n"
            "        _detail = (_p.stderr or _p.stdout or '').strip()[:160]\n"
            "except subprocess.TimeoutExpired:\n"
            "    _status = 'hung'\n"
            "    _detail = 'FUSE stat/listdir timed out (>8s)'\n"
            "except Exception as _e:\n"
            "    _detail = str(_e)[:160]\n"
            "if _status != 'healthy':\n"
            "    subprocess.run(['fusermount', '-uz', _mp], capture_output=True, timeout=8, check=False)\n"
            "    subprocess.run(['pkill', '-9', '-x', 'drive'], capture_output=True, timeout=5, check=False)\n"
            "    subprocess.run(['pkill', '-9', '-f', '[c]olabhub_dfs_shim.py'], capture_output=True, timeout=5, check=False)\n"
            "print('__CM_DRIVE_HEAL__=' + json.dumps({'status': _status, 'detail': _detail}))\n"
        )
        outs = self._engine._execute_on_session(
            s, probe_code, label="drive-fuse-heal", timeout=25.0, account=account
        )
        text = "".join(
            str(o.get("text") or "") for o in (outs or []) if o.get("output_type") == "stream"
        )
        m = re.search(r"__CM_DRIVE_HEAL__=(\{.*\})", text)
        probe = json.loads(m.group(1)) if m else {"status": "stale", "detail": "probe_inconclusive"}
        if probe.get("status") == "healthy" and not purge_state:
            with self._lock:
                existing_entry = self._mounted_by_endpoint.get(s.endpoint)
                existing_aid = (
                    existing_entry[1]
                    if isinstance(existing_entry, tuple) and len(existing_entry) > 1
                    else ""
                )
                if not existing_aid:
                    existing_aid = str(
                        (self._mount_info_by_endpoint.get(s.endpoint) or {}).get("account_id") or ""
                    )
            if (account or "").strip():
                aid_scope = normalize_account_id(
                    resolve_account_id(load_settings(), account, strict=False)
                    or existing_aid
                    or account
                )
            else:
                aid_scope = normalize_account_id(
                    existing_aid
                    or resolve_account_id(load_settings(), "", strict=False)
                    or ""
                )
            with self._lock:
                self._mounted_by_endpoint[s.endpoint] = (clean_path, aid_scope)
            return {
                "ok": True,
                "healthy": True,
                "healed": False,
                "status": "mounted",
                "endpoint": s.endpoint,
                "session": s.name,
                "mount_path": clean_path,
                "message": f"Google Drive FUSE 健康正常（{clean_path}/MyDrive，{probe.get('detail', '')}），无需修复",
            }

        self._teardown_local_meta(s.endpoint)
        with self._lock:
            self._mounted_by_endpoint.pop(s.endpoint, None)
            self._mount_info_by_endpoint.pop(s.endpoint, None)
        self._save_mounts_state(remove_endpoints={s.endpoint})

        remount = self.start_mount(
            session=s.name or s.endpoint,
            mount_path=clean_path,
            account=account,
            force_remount=True,
            mode=eff_mode,
            read_only=eff_ro,
            drive_account=eff_drv,
            purge_state=purge_state,
        )
        return {
            "ok": remount.get("status") in ("mounted", "awaiting_auth", "mounting"),
            "healthy": False,
            "healed": remount.get("status") == "mounted",
            "previous_state": probe.get("status"),
            "previous_detail": probe.get("detail"),
            **remount,
        }

    def confirm_auth(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs_by_id.get((job_id or "").strip())
            if job is None:
                raise ValueError("未找到对应的 Google Drive 挂载任务，请重新点击「挂载 Drive」")
            if job.status == "awaiting_auth":
                job.status = "mounting"
                job.message = "正在向云端 VM 注入 Drive 凭证并完成挂载…"
                job.confirm_event.set()
            elif job.done_event.is_set():
                return job.to_dict()

        job.done_event.wait(timeout=self._confirm_wait_timeout)
        with self._lock:
            return job.to_dict()

    def cancel_mount(self, job_id: str = "", endpoint: str = "") -> dict[str, Any]:
        rt_to_stop = None
        with self._lock:
            job: Optional[DriveMountJob] = None
            if job_id:
                job = self._jobs_by_id.get(job_id.strip())
            elif endpoint:
                job = self._active_by_endpoint.get(endpoint.strip())
            if job is None:
                return {"ok": True, "status": "cancelled", "message": "已取消挂载"}
            if not job.done_event.is_set():
                job.cancel_event.set()
                job.confirm_event.set()
                job.status = "cancelled"
                job.message = "已取消挂载 Google Drive"
                job.finished_at = time.time()
                job.ready_event.set()
                job.done_event.set()
                rt_to_stop = job._runtime
            if self._active_by_endpoint.get(job.endpoint) is job:
                self._active_by_endpoint.pop(job.endpoint, None)
            snap = job.to_dict()
        if rt_to_stop is not None:
            try:
                rt_to_stop.stop(shutdown_kernel=False)
            except Exception:
                pass
        return snap

    def _run_mount_worker(self, job: DriveMountJob, s: Any, creds: Any) -> None:
        aid = job.account_id
        store = self._engine._state_store(aid)
        lock = get_endpoint_lock(s.endpoint)
        sync_process_proxy_env()
        auth_session, _ = create_colab_client(creds, account_id=aid)
        prop_error: list[str] = []

        with lock:
            try:
                s = self._engine._refresh_session_token_if_needed(s, account=aid)
            except Exception as exc:
                self._fail_job(job, f"刷新云端实例令牌失败：{exc}")
                return

            def on_started(kid: str) -> None:
                s.kernel_id = kid
                store.add(s)

            def on_sess_started(sid: str) -> None:
                s.session_id = sid
                store.add(s)

            rt = self._runtime_cls(
                s.url,
                s.token,
                session_name=s.name,
                kernel_id=s.kernel_id,
                session_id=s.session_id,
                on_kernel_started=on_started,
                on_session_started=on_sess_started,
            )
            with self._lock:
                job._runtime = rt

            def drivefs_hook(deserialize_msg: dict[str, Any], wsclient: Any) -> bool:
                content = deserialize_msg.get("content", {})
                if content.get("request", {}).get("authType") != "dfs_ephemeral":
                    return False

                msg_id = deserialize_msg.get("metadata", {}).get("colab_msg_id")
                url = f"{Prod().domain}/tun/m/credentials-propagation/{s.endpoint}"
                params = {
                    "authuser": "0",
                    "authtype": "dfs_ephemeral",
                    "version": "2",
                    "dryrun": "true",
                    "propagate": "true",
                    "record": "false",
                }

                def _finish_propagation(headers: dict[str, str], needs_wait: bool) -> None:
                    try:
                        if needs_wait:
                            confirmed = job.confirm_event.wait(timeout=self._auth_wait_timeout)
                            if not confirmed or job.cancel_event.is_set():
                                if not job.cancel_event.is_set():
                                    prop_error.append("等待浏览器授权超时（超过 5 分钟），请重试")
                                return

                        with self._lock:
                            job.status = "mounting"
                            job.message = f"正在将 Google Drive 挂载至 {job.mount_path}…"

                        prop_params = {**params, "dryrun": "false"}
                        r_prop = auth_session.request(
                            "POST",
                            url,
                            params=prop_params,
                            headers=headers,
                            files={"file_id": (None, "empty.ipynb")},
                            timeout=20,
                        )
                        prop_status = get_status_code(r_prop)
                        if prop_status != 200:
                            prop_error.append(
                                _format_propagation_error(
                                    prop_status,
                                    parse_propagation_response(r_prop),
                                    job.account_email,
                                )
                            )
                    except Exception as exc:
                        prop_error.append(f"Drive 凭证交互异常：{exc}")
                    finally:
                        try:
                            _send_colab_reply(wsclient, deserialize_msg, msg_id)
                        except Exception as reply_exc:
                            logger.debug("Failed sending colab_reply: %s", reply_exc)

                try:
                    r_get = auth_session.request("GET", url, params=params, timeout=15)
                    d_get = parse_propagation_response(r_get)
                    token = d_get.get("token") if get_status_code(r_get) == 200 else None
                    if not token:
                        prop_error.append(
                            _format_propagation_error(
                                get_status_code(r_get), d_get, job.account_email
                            )
                        )
                        try:
                            _send_colab_reply(wsclient, deserialize_msg, msg_id)
                        except Exception:
                            pass
                        return True

                    headers = {"x-goog-colab-token": token}
                    r_dry = auth_session.request(
                        "POST",
                        url,
                        params=params,
                        headers=headers,
                        files={"file_id": (None, "empty.ipynb")},
                        timeout=15,
                    )
                    d_dry = parse_propagation_response(r_dry)

                    if not d_dry.get("success"):
                        uri = d_dry.get("unauthorized_redirect_uri")
                        if not uri:
                            prop_error.append(
                                _format_propagation_error(
                                    get_status_code(r_dry), d_dry, job.account_email
                                )
                            )
                            try:
                                _send_colab_reply(wsclient, deserialize_msg, msg_id)
                            except Exception:
                                pass
                            return True

                        with self._lock:
                            if job.cancel_event.is_set():
                                try:
                                    _send_colab_reply(wsclient, deserialize_msg, msg_id)
                                except Exception:
                                    pass
                                return True
                            job.status = "awaiting_auth"
                            job.auth_url = str(uri)
                            job.message = (
                                f"请在浏览器中选择 {job.account_email or '当前账号'} 点击「Continue / 允许」，"
                                "完成后回到此面板点「我已允许，完成挂载」"
                            )
                        job.ready_event.set()
                        threading.Thread(
                            target=_finish_propagation,
                            args=(headers, True),
                            name=f"colab-drive-wait-{job.job_id}",
                            daemon=True,
                        ).start()
                        return True

                    _finish_propagation(headers, False)
                except Exception as exc:
                    prop_error.append(f"Drive 凭证交互异常：{exc}")
                    try:
                        _send_colab_reply(wsclient, deserialize_msg, msg_id)
                    except Exception:
                        pass
                return True

            rt.colab_request_hook = drivefs_hook
            s.running = "mounting_drive"
            s.last_execution = (
                "drive_mount",
                None,
                datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            )
            store.add(s)

            try:
                force_flag = "True" if job.force_remount else "False"
                mount_code = (
                    "import os\n"
                    f"_cm_mp = {job.mount_path!r}\n"
                    f"_cm_force = {force_flag}\n"
                    "if (not _cm_force) and os.path.isdir(os.path.join(_cm_mp, 'MyDrive')):\n"
                    "    print('__CM_DRIVE_OK__=already_mounted')\n"
                    "else:\n"
                    "    from google.colab import drive\n"
                    "    drive.mount(_cm_mp, force_remount=_cm_force)\n"
                    "    if os.path.isdir(os.path.join(_cm_mp, 'MyDrive')):\n"
                    "        print('__CM_DRIVE_OK__=mounted')\n"
                    "    else:\n"
                    "        raise RuntimeError('Mount command finished but MyDrive directory not found')\n"
                )
                outputs = rt.execute_code(
                    mount_code, allow_stdin=True, timeout=EXEC_TIMEOUT_SEC
                )

                if job.cancel_event.is_set():
                    with self._lock:
                        job.status = "cancelled"
                        job.message = "已取消挂载 Google Drive"
                        job.finished_at = time.time()
                        if self._active_by_endpoint.get(job.endpoint) is job:
                            self._active_by_endpoint.pop(job.endpoint, None)
                    return

                stdout_all = "".join(
                    str(o.get("text") or "")
                    for o in outputs
                    if o.get("output_type") == "stream"
                )
                errors = [o for o in outputs if o.get("output_type") == "error"]

                if "__CM_DRIVE_OK__=already_mounted" in stdout_all:
                    self._succeed_job(
                        job,
                        f"Google Drive 已处于挂载状态（{job.mount_path}/MyDrive）",
                    )
                elif "__CM_DRIVE_OK__=mounted" in stdout_all and not errors:
                    self._succeed_job(
                        job,
                        f"Google Drive 挂载成功：{job.mount_path}/MyDrive",
                    )
                else:
                    if prop_error:
                        err_msg = prop_error[0]
                    elif errors:
                        first = errors[0]
                        err_msg = f"挂载失败：{first.get('ename', 'Error')}: {first.get('evalue', '')}"
                    else:
                        err_msg = "Google Drive 挂载未完成，请重试"
                    self._fail_job(job, err_msg)
            except Exception as exc:
                if job.cancel_event.is_set():
                    return
                err_msg = prop_error[0] if prop_error else f"挂载 Google Drive 失败：{exc}"
                self._fail_job(job, err_msg)
            finally:
                s.running = None
                with self._lock:
                    job._runtime = None
                try:
                    store.add(s)
                except Exception:
                    pass
                try:
                    rt.stop(shutdown_kernel=False)
                except Exception:
                    pass
                job.ready_event.set()
                job.done_event.set()

    def _succeed_job(self, job: DriveMountJob, message: str) -> None:
        with self._lock:
            job.status = "mounted"
            job.auth_url = None
            job.error = None
            job.message = message
            job.finished_at = time.time()
            self._mounted_by_endpoint[job.endpoint] = (job.mount_path, job.account_id)
            self._mount_info_by_endpoint[job.endpoint] = {
                "mount_path": job.mount_path,
                "account_id": job.account_id,
                "session": job.session,
                "drive_account": job.drive_account or job.account_id,
                "mode": "official",
                "transport": "official",
                "read_only": False,
                "vm_port": None,
                "shim_secret": None,
                "token_expires_at": None,
                "mounted_at": datetime.now(timezone.utc).isoformat(),
            }
            if self._active_by_endpoint.get(job.endpoint) is job:
                self._active_by_endpoint.pop(job.endpoint, None)
        self._save_mounts_state(upsert_endpoints={job.endpoint})
        if self._on_mounted is not None:
            try:
                self._on_mounted(job.endpoint, job.mount_path)
            except Exception as exc:
                logger.debug("on_mounted hook warning: %s", exc)

    def _fail_job(self, job: DriveMountJob, error_message: str) -> None:
        with self._lock:
            job.status = "error"
            job.error = error_message
            job.message = error_message
            job.finished_at = time.time()
            if self._active_by_endpoint.get(job.endpoint) is job:
                self._active_by_endpoint.pop(job.endpoint, None)
        job.ready_event.set()
        job.done_event.set()
