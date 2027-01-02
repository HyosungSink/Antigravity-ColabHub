"""OpenSSH ControlMaster manager & multiplexed local port forwarding for Colab VMs (P0-4).

Key engineering features:
- Uses a SINGLE OpenSSH `ControlMaster` connection per Colab runtime (`ControlPath`
  under 96 bytes for macOS `sun_path` limit), solving Google Colab's HTTP 429
  `already-active-session` limit even when forwarding 5+ ports + interactive SSH!
- Uses `ssh_bridge.py` as OpenSSH `ProxyCommand`, inheriting ColabHub's multi-account
  Keychain auth and zero-dependency no-TUN proxy engine.
- Auto-provisions an Ed25519 keypair (never RSA) when `~/.ssh/id_ed25519` is missing.
- One-click local port forwarding presets: TensorBoard (6006), ComfyUI (8188),
  Gradio (7860), vLLM/OpenAI API (8000), Jupyter (8888), or any custom port.
- Optional safe upsert into `~/.ssh/config` for terminal and IDE Remote-SSH.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from engine_utils import hardware_label
from keepalive import append_hub_log
from settings import (
    SERVER_DIR,
    atomic_write_json,
    file_lock,
    get_data_dir,
    load_settings,
    normalize_account_id,
    resolve_account_id,
)
from ssh_bridge import ensure_ssh_keypair

logger = logging.getLogger("colabhub.ssh")

SSH_TARGET_HOST = "root@colab-runtime"
MAX_SSH_FORWARDS_STATE_AGE_SEC = 24 * 3600


def _ssh_forwards_state_path() -> Path:
    return get_data_dir() / "ssh_forwards.json"


def _ssh_forwards_lock_path() -> Path:
    return get_data_dir() / ".ssh_forwards.lock"
PORT_PRESETS: tuple[dict[str, Any], ...] = (
    {"label": "TensorBoard", "port": 6006, "desc": "训练可视化曲线"},
    {"label": "Gradio", "port": 7860, "desc": "Web Demo 界面"},
    {"label": "vLLM / OpenAI", "port": 8000, "desc": "大模型推理 API"},
    {"label": "ComfyUI", "port": 8188, "desc": "生图工作流界面"},
    {"label": "Jupyter", "port": 8888, "desc": "Notebook 服务"},
)


_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def _validate_ssh_config_token(
    value: str, field_name: str, *, forbid_quotes: bool = False
) -> str:
    text = str(value or "")
    if _CONTROL_CHAR_RE.search(text):
        raise ValueError(f"{field_name} 包含非法控制字符或换行符")
    if forbid_quotes and '"' in text:
        raise ValueError(f"{field_name} 不能包含双引号字符")
    return text


def _safe_alias(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", (name or "runtime").strip()).strip("-").lower()
    return f"colabhub-{slug or 'runtime'}"[:48]


def build_control_socket_path(endpoint: str) -> Path:
    """Return a short Unix domain socket path (<=86 UTF-8 bytes for macOS 104-byte sun_path + OpenSSH 17-byte suffix)."""
    digest = hashlib.sha256((endpoint or "default").encode("utf-8")).hexdigest()[:12]
    preferred = get_data_dir() / "ssh" / f"cm-{digest}.sock"
    if len(str(preferred).encode("utf-8")) <= 86:
        preferred.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(preferred.parent, 0o700)
        except OSError:
            pass
        return preferred
    # Fallback to per-user /tmp dir when home path is unusually long (macOS)
    uid = os.getuid()
    fb_dir = Path("/tmp") / f"ch-ssh-{uid}"
    if fb_dir.exists() or fb_dir.is_symlink():
        st = os.lstat(fb_dir)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
            raise PermissionError(
                f"不安全的 SSH 控制套接字临时目录（为符号链接或非当前用户所有）：{fb_dir}"
            )
    else:
        fb_dir.mkdir(mode=0o700, parents=False, exist_ok=True)
        st = os.lstat(fb_dir)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
            raise PermissionError(
                f"不安全的 SSH 控制套接字临时目录（为符号链接或非当前用户所有）：{fb_dir}"
            )
    try:
        os.chmod(fb_dir, 0o700)
    except OSError:
        pass
    return fb_dir / f"cm-{digest}.sock"


def build_proxy_command(
    session_name: str,
    *,
    account: str = "",
    identity: Optional[Path] = None,
    mode: str = "proxy",
) -> str:
    clean_session = _validate_ssh_config_token(session_name, "session_name").strip()
    if not clean_session:
        raise ValueError("session_name 不能为空")
    clean_account = _validate_ssh_config_token(account, "account").strip()
    clean_mode = _validate_ssh_config_token(mode, "mode").strip() or "proxy"
    bridge_script = _validate_ssh_config_token(
        str((SERVER_DIR / "ssh_bridge.py").resolve()), "bridge_script"
    )
    data_dir_str = _validate_ssh_config_token(
        str(get_data_dir().resolve()), "data_dir"
    )
    argv = [
        sys.executable,
        bridge_script,
        "--session",
        clean_session,
        "--data-dir",
        data_dir_str,
        "--mode",
        clean_mode,
    ]
    if clean_account:
        argv.extend(["--account", clean_account])
    if identity is not None:
        id_str = _validate_ssh_config_token(str(identity), "identity")
        argv.extend(["--identity", id_str])
    # OpenSSH expands % tokens (%h, %p, %r, etc.) in ProxyCommand before running /bin/sh
    return shlex.join(argv).replace("%", "%%")


def _is_local_port_in_use(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.settimeout(0.2)
        return s.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return False
    finally:
        try:
            s.close()
        except OSError:
            pass


def upsert_ssh_config_block(
    host_alias: str,
    block_body: str,
    *,
    config_path: Optional[Path] = None,
) -> Path:
    """Safely insert or replace a marked ColabHub Host stanza in `~/.ssh/config`."""
    _validate_ssh_config_token(host_alias, "host_alias")
    if re.search(r"\s", host_alias):
        raise ValueError("host_alias 不能包含空白字符")
    path = config_path or (Path.home() / ".ssh" / "config")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass

    start_marker = f"# >>> colabhub:{host_alias} >>>"
    end_marker = f"# <<< colabhub:{host_alias} <<<"
    marked = f"{start_marker}\n{block_body.strip()}\n{end_marker}\n"

    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    pattern = re.compile(
        rf"{re.escape(start_marker)}[\s\S]*?{re.escape(end_marker)}\n?",
        flags=re.MULTILINE,
    )
    if pattern.search(existing):
        updated = pattern.sub(lambda _m: marked, existing, count=1)
    else:
        sep = "\n" if existing and not existing.endswith("\n") else ""
        pad = "\n" if existing.strip() else ""
        updated = f"{existing}{sep}{pad}{marked}"

    path.write_text(updated, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


class SshTunnelManager:
    """Manages ControlMaster SSH connections and multiplexed local port forwards per runtime."""

    def __init__(
        self,
        engine: Any,
        *,
        run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self._engine = engine
        self._run_cmd = run_cmd
        self._lock = threading.RLock()
        # endpoint -> dict[local_port, forward_meta]
        self._forwards: dict[str, dict[int, dict[str, Any]]] = {}
        # endpoint -> dict[remote_port, reverse_forward_meta]
        self._reverse_forwards: dict[str, dict[int, dict[str, Any]]] = {}
        # endpoint -> control_path
        self._masters: dict[str, Path] = {}
        # Dedicated per-endpoint master creation locks (separate from engine_utils.get_endpoint_lock
        # so kill_stale_sshd -> _execute_on_session never deadlocks against _ensure_master).
        self._master_locks: dict[str, threading.Lock] = {}

    def _get_master_lock(self, endpoint: str) -> threading.Lock:
        with self._lock:
            if len(self._master_locks) > 256:
                stale = [
                    k
                    for k, lk in self._master_locks.items()
                    if k != endpoint and not lk.locked()
                ]
                for k in stale[: len(stale) // 2 + 1]:
                    self._master_locks.pop(k, None)
            lock = self._master_locks.get(endpoint)
            if lock is None:
                lock = threading.Lock()
                self._master_locks[endpoint] = lock
            return lock

    def _require_ssh_binary(self) -> str:
        ssh_bin = shutil.which("ssh")
        if not ssh_bin:
            raise RuntimeError("未找到本机 OpenSSH (`ssh`) 命令，请确认系统已安装 OpenSSH")
        return ssh_bin

    def _is_local_port_in_use(self, port: int) -> bool:
        return _is_local_port_in_use(port)

    def _is_master_alive(self, control_path: Path) -> bool:
        if not control_path.exists():
            return False
        ssh_bin = shutil.which("ssh")
        if not ssh_bin:
            return False
        try:
            proc = self._run_cmd(
                [ssh_bin, "-S", str(control_path), "-O", "check", SSH_TARGET_HOST],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            return proc.returncode == 0
        except Exception:
            return False

    def kill_stale_sshd(self, session_state: Any, *, account: str = "") -> None:
        """Clean up orphaned sshd child sessions on the Colab VM (resolves HTTP 429)."""
        try:
            self._engine._execute_on_session(
                session_state,
                "import os; os.system('pkill -P $(pgrep -o -x sshd) 2>/dev/null || true')",
                label="ssh-force-cleanup",
                timeout=15.0,
                account=account,
            )
        except Exception as exc:
            logger.debug("Stale sshd cleanup error on %s: %s", session_state.endpoint, exc)

    def _ensure_master(
        self,
        session_state: Any,
        *,
        account: str = "",
        identity: str = "",
        force: bool = False,
        skip_local_ports: Optional[set[int]] = None,
    ) -> tuple[Path, Path]:
        ssh_bin = self._require_ssh_binary()
        priv_key, _pubkey = ensure_ssh_keypair(identity)
        ep = session_state.endpoint
        control_path = build_control_socket_path(ep)
        effective_account = (
            resolve_account_id(load_settings(), account, strict=False)
            or (account or "").strip()
        )

        # Serialize master creation per endpoint with a dedicated lock so concurrent
        # forwards never race or trigger 429, while kill_stale_sshd can safely acquire
        # engine_utils.get_endpoint_lock() without deadlocking.
        with self._get_master_lock(ep):
            if not force and self._is_master_alive(control_path):
                with self._lock:
                    self._masters[ep] = control_path
                return control_path, priv_key

            # Old ControlMaster is dead or being forcefully recycled: invalidate stale -R
            # records immediately so callers (e.g. DriveFS reattach) detect the reset.
            with self._lock:
                self._reverse_forwards.pop(ep, None)

            # Gracefully exit any existing live ControlMaster when force=True before unlinking
            # the control socket so no orphaned ssh process keeps local -L ports bound.
            if control_path.exists():
                if force:
                    try:
                        self._run_cmd(
                            [ssh_bin, "-S", str(control_path), "-O", "exit", SSH_TARGET_HOST],
                            capture_output=True,
                            text=True,
                            timeout=5,
                            check=False,
                        )
                    except Exception:
                        pass
                try:
                    control_path.unlink(missing_ok=True)
                except OSError:
                    pass

            if force:
                self.kill_stale_sshd(session_state, account=effective_account)

            proxy_cmd = build_proxy_command(
                session_state.name or ep,
                account=effective_account,
                identity=priv_key,
                mode="proxy",
            )
            cmd = [
                ssh_bin,
                "-f",
                "-N",
                "-M",
                "-S",
                str(control_path),
                "-o",
                "BatchMode=yes",
                "-o",
                "ControlPersist=10m",
                "-o",
                "ExitOnForwardFailure=yes",
                "-o",
                "ServerAliveInterval=30",
                "-o",
                "ServerAliveCountMax=3",
                "-o",
                "StrictHostKeyChecking=no",
                "-o",
                "UserKnownHostsFile=/dev/null",
                "-o",
                "LogLevel=ERROR",
                "-o",
                f"ProxyCommand={proxy_cmd}",
                "-i",
                str(priv_key),
                SSH_TARGET_HOST,
            ]
            if self._run_cmd is subprocess.run:
                run_kwargs: dict[str, Any] = {
                    "stdin": subprocess.DEVNULL,
                    "stdout": subprocess.DEVNULL,
                    "timeout": 30,
                    "check": False,
                }
                try:
                    from proxy_tunnel import build_child_proxy_env

                    run_kwargs["env"] = build_child_proxy_env()
                except Exception:
                    pass
                # Use a real temp file for stderr instead of PIPE so ssh -f returns immediately
                # after daemonizing rather than blocking until background ProxyCommand closes pipes.
                with tempfile.TemporaryFile(
                    mode="w+t", encoding="utf-8", errors="replace"
                ) as err_fh:
                    run_kwargs["stderr"] = err_fh
                    proc = self._run_cmd(cmd, **run_kwargs)
                    if proc.returncode != 0:
                        err_fh.seek(0)
                        err = (err_fh.read() or f"exit {proc.returncode}").strip()
                        raise RuntimeError(f"建立 Colab SSH ControlMaster 隧道失败：{err[:260]}")
            else:
                proc = self._run_cmd(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                if proc.returncode != 0:
                    err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
                    raise RuntimeError(f"建立 Colab SSH ControlMaster 隧道失败：{err[:260]}")

            with self._lock:
                self._masters[ep] = control_path
                self._reverse_forwards.pop(ep, None)
            # Re-apply tracked local -L forwards onto the brand-new ControlMaster (and prune any
            # that fail to rebind) so terminal/rsync/start_forward never strand dead -L records.
            self._reapply_tracked_local_forwards(
                ep, control_path, skip_local_ports=skip_local_ports
            )
            append_hub_log("info", "ssh", f"ControlMaster started for {session_state.name} ({control_path})")
            return control_path, priv_key

    def build_interactive_ssh_argv(
        self,
        session_state: Any,
        *,
        account: str = "",
        identity: str = "",
    ) -> list[str]:
        """Build an interactive `ssh -tt` argv reusing the endpoint's ControlMaster tunnel."""
        ssh_bin = self._require_ssh_binary()
        control_path, priv_key = self._ensure_master(
            session_state, account=account, identity=identity
        )
        return [
            ssh_bin,
            "-tt",
            "-S",
            str(control_path),
            "-i",
            str(priv_key),
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "LogLevel=ERROR",
            SSH_TARGET_HOST,
        ]

    def build_multiplexed_ssh_e_cmd(
        self,
        session_state: Any,
        *,
        account: str = "",
        identity: str = "",
    ) -> str:
        """Build an `rsync -e` transport command string reusing ControlMaster."""
        ssh_bin = self._require_ssh_binary()
        control_path, priv_key = self._ensure_master(
            session_state, account=account, identity=identity
        )
        parts = [
            shlex.quote(ssh_bin),
            "-S",
            shlex.quote(str(control_path)),
            "-i",
            shlex.quote(str(priv_key)),
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "LogLevel=ERROR",
        ]
        return " ".join(parts)

    def _detect_rsync_capabilities(self, rsync_bin: str) -> tuple[list[str], bool]:
        """Detect resume flags and whether GNU rsync >= 3.2.4 secluded-args (-s) is supported."""
        try:
            ver = self._run_cmd(
                [rsync_bin, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            out = (ver.stdout or "") + (ver.stderr or "")
            if "openrsync" not in out.lower():
                m = re.search(r"rsync\s+version\s+(\d+)\.(\d+)(?:\.(\d+))?", out)
                if m:
                    parsed = (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))
                    resume = (
                        ["--partial", "--append-verify"]
                        if parsed >= (3, 0, 0)
                        else ["--partial", "--inplace"]
                    )
                    return resume, parsed >= (3, 2, 4)
        except Exception:
            pass
        return ["--partial", "--inplace"], False

    def _detect_rsync_resume_flags(self, rsync_bin: str) -> list[str]:
        """Select resume flags compatible with both macOS stock openrsync and GNU rsync 3.x."""
        return self._detect_rsync_capabilities(rsync_bin)[0]

    def rsync_transfer(
        self,
        session_state: Any,
        *,
        direction: str,
        local_path: Path,
        remote_abs_path: str,
        is_dir: bool = False,
        account: str = "",
        timeout: float = 3600.0,
    ) -> dict[str, Any]:
        """High-speed resumable rsync transfer over the endpoint's ControlMaster SSH tunnel."""
        rsync_bin = shutil.which("rsync")
        if not rsync_bin:
            raise RuntimeError("本机未找到 rsync 命令")
        local_path = Path(local_path).expanduser().resolve()
        ssh_e = self.build_multiplexed_ssh_e_cmd(session_state, account=account)
        resume_flags, use_secluded_args = self._detect_rsync_capabilities(rsync_bin)

        clean_remote = "/" + (remote_abs_path or "content").lstrip("/")

        def _fmt_remote(rpath: str) -> str:
            if use_secluded_args:
                return f"{SSH_TARGET_HOST}:{rpath}"
            return f"{SSH_TARGET_HOST}:{shlex.quote(rpath)}"

        quoted_remote = _fmt_remote(clean_remote)

        excludes = [
            "--exclude=.git",
            "--exclude=__pycache__",
            "--exclude=node_modules",
            "--exclude=.venv",
        ]
        # Avoid -a (-rlptgoD) cross-OS UID/GID/symlink pitfalls between macOS and Linux:
        # dereference symlinks (-L) on single files; use -rtz for directory trees.
        transfer_flags = ["-rtz"] if is_dir else ["-rtLz"]
        if use_secluded_args:
            transfer_flags.append("-s")
        cmd = [rsync_bin, *transfer_flags, *resume_flags, "-e", ssh_e]
        if is_dir:
            cmd.extend(excludes)

        if direction == "upload":
            # Ensure remote parent (or target dir) exists over the multiplexed SSH master.
            target_mkdir = clean_remote if is_dir else (os.path.dirname(clean_remote) or "/content")
            ssh_bin = self._require_ssh_binary()
            control_path = build_control_socket_path(session_state.endpoint)
            self._run_cmd(
                [
                    ssh_bin,
                    "-S",
                    str(control_path),
                    "-o",
                    "StrictHostKeyChecking=no",
                    "-o",
                    "UserKnownHostsFile=/dev/null",
                    "-o",
                    "LogLevel=ERROR",
                    SSH_TARGET_HOST,
                    f"mkdir -p {shlex.quote(target_mkdir)}",
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            src = str(local_path).rstrip("/") + "/" if is_dir else str(local_path)
            dst = _fmt_remote(clean_remote.rstrip("/") + "/") if is_dir else quoted_remote
            cmd.extend(["--", src, dst])
        elif direction == "download":
            if is_dir:
                local_path.mkdir(parents=True, exist_ok=True)
                src = _fmt_remote(clean_remote.rstrip("/") + "/")
                dst = str(local_path).rstrip("/") + "/"
            else:
                local_path.parent.mkdir(parents=True, exist_ok=True)
                src = quoted_remote
                dst = str(local_path)
            cmd.extend(["--", src, dst])
        else:
            raise ValueError(f"Unsupported rsync direction: {direction}")

        run_kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "timeout": timeout,
            "check": False,
        }
        if self._run_cmd is subprocess.run:
            try:
                from proxy_tunnel import build_child_proxy_env

                run_kwargs["env"] = build_child_proxy_env()
            except Exception:
                pass
        t0 = time.monotonic()
        proc = self._run_cmd(cmd, **run_kwargs)
        elapsed = round(time.monotonic() - t0, 2)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            raise RuntimeError(f"rsync 隧道传输失败：{err[:260]}")
        return {
            "ok": True,
            "transport": "rsync",
            "elapsed_seconds": elapsed,
            "resume_flags": resume_flags,
        }

    def get_ssh_config(
        self,
        *,
        session: str = "",
        account: str = "",
        identity: str = "",
        write_ssh_config: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        """Return ready-to-use OpenSSH command & `~/.ssh/config` stanza with ControlMaster multiplexing."""
        effective_account = (
            resolve_account_id(load_settings(), account, strict=False)
            or (account or "").strip()
        )
        _validate_ssh_config_token(effective_account, "account")
        s, _ = self._engine.resolve_or_create_session(
            session=session, auto_create=False, account=effective_account
        )
        if force:
            self.kill_stale_sshd(s, account=effective_account)
        priv_key, pubkey = ensure_ssh_keypair(identity)
        control_path = build_control_socket_path(s.endpoint)
        priv_key_str = _validate_ssh_config_token(
            str(priv_key), "identity", forbid_quotes=True
        )
        control_path_str = _validate_ssh_config_token(
            str(control_path), "control_path", forbid_quotes=True
        )
        session_token = _validate_ssh_config_token(
            s.name or s.endpoint, "session_name"
        )
        alias = _safe_alias(session_token)
        proxy_cmd = build_proxy_command(
            session_token,
            account=effective_account,
            identity=priv_key,
            mode="interactive",
        )
        config_block = "\n".join(
            [
                f"Host {alias}",
                "    HostName colab-runtime",
                "    User root",
                f'    IdentityFile "{priv_key_str}"',
                "    IdentitiesOnly yes",
                "    ControlMaster auto",
                f'    ControlPath "{control_path_str}"',
                "    ControlPersist 10m",
                "    StrictHostKeyChecking no",
                "    UserKnownHostsFile /dev/null",
                "    ServerAliveInterval 30",
                f"    ProxyCommand {proxy_cmd}",
            ]
        )
        ssh_command = (
            f"ssh -o ControlMaster=auto -o ControlPath={shlex.quote(str(control_path))} "
            f"-o ControlPersist=10m -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null "
            f"-o ProxyCommand={shlex.quote(proxy_cmd)} -i {shlex.quote(str(priv_key))} "
            f"-t {SSH_TARGET_HOST} 'cd /content 2>/dev/null; exec ${{SHELL:-/bin/bash}} -l'"
        )
        written_path = ""
        if write_ssh_config:
            written = upsert_ssh_config_block(alias, config_block)
            written_path = str(written)
            append_hub_log("info", "ssh", f"Wrote Host {alias} stanza to {written_path}")

        return {
            "ok": True,
            "session": s.name,
            "endpoint": s.endpoint,
            "hardware": hardware_label(s.accelerator),
            "host_alias": alias,
            "key_path": str(priv_key),
            "key_type": pubkey.split(" ", 1)[0],
            "control_path": str(control_path),
            "master_alive": self._is_master_alive(control_path),
            "ssh_command": f"ssh {alias}" if write_ssh_config else ssh_command,
            "full_ssh_command": ssh_command,
            "ssh_config_block": config_block,
            "written_ssh_config_path": written_path,
        }

    def _reapply_tracked_local_forwards(
        self,
        endpoint: str,
        control_path: Path,
        *,
        skip_local_ports: Optional[set[int]] = None,
    ) -> list[int]:
        """Re-apply tracked -L forwards onto a newly created/recycled ControlMaster; prune any that fail."""
        ep = (endpoint or "").strip()
        if not ep:
            return []
        skip = skip_local_ports or set()
        with self._lock:
            tracked = [
                (lp, dict(item))
                for lp, item in sorted((self._forwards.get(ep) or {}).items())
                if lp not in skip
            ]
        if not tracked:
            return []
        ssh_bin = shutil.which("ssh")
        failed_ports: list[int] = []
        for lp, item in tracked:
            rport = int(item.get("remote_port") or 0)
            if not ssh_bin or rport <= 0:
                failed_ports.append(lp)
                continue
            fwd_spec = f"127.0.0.1:{lp}:127.0.0.1:{rport}"
            try:
                proc = self._run_cmd(
                    [ssh_bin, "-S", str(control_path), "-O", "forward", "-L", fwd_spec, SSH_TARGET_HOST],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                ok = proc.returncode == 0
            except Exception:
                ok = False
            if ok:
                with self._lock:
                    cur = (self._forwards.get(ep) or {}).get(lp)
                    if cur is not None:
                        cur["control_path"] = str(control_path)
            else:
                failed_ports.append(lp)
                logger.warning(
                    "Failed re-applying -L forward 127.0.0.1:%d -> %s:%d after ControlMaster recycle; pruning stale record",
                    lp,
                    ep,
                    rport,
                )
        if failed_ports:
            with self._lock:
                port_map = self._forwards.get(ep)
                if port_map is not None:
                    for lp in failed_ports:
                        port_map.pop(lp, None)
                    if not port_map:
                        self._forwards.pop(ep, None)
            self._save_forwards_state(upsert_endpoints={ep})
        return failed_ports

    def start_forward(
        self,
        *,
        remote_port: int,
        local_port: Optional[int] = None,
        session: str = "",
        account: str = "",
        label: str = "",
        identity: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        """Forward `127.0.0.1:<local_port>` -> remote Colab VM `127.0.0.1:<remote_port>` over ControlMaster."""
        rport = int(remote_port)
        lport = int(local_port) if local_port else rport
        if not (1 <= rport <= 65535 and 1 <= lport <= 65535):
            raise ValueError("端口号必须在 1~65535 之间")

        s, _ = self._engine.resolve_or_create_session(
            session=session, auto_create=False, account=account
        )
        ssh_bin = self._require_ssh_binary()

        with self._lock:
            existing = (self._forwards.get(s.endpoint) or {}).get(lport)
            prev_cp = self._masters.get(s.endpoint) or build_control_socket_path(s.endpoint)
        master_was_alive = self._is_master_alive(prev_cp)
        if not force and existing and existing.get("remote_port") == rport and master_was_alive:
            return {"ok": True, "already_active": True, "forward": dict(existing), "forwards": self.list_forwards()}

        if not (force and existing) and self._is_local_port_in_use(lport):
            raise RuntimeError(f"本机端口 127.0.0.1:{lport} 已被占用，请指定其它 local_port")

        control_path, _priv = self._ensure_master(
            s, account=account, identity=identity, force=force, skip_local_ports={lport}
        )
        if (force or not master_was_alive) and force and existing and self._is_local_port_in_use(lport):
            with self._lock:
                pm = self._forwards.get(s.endpoint)
                if pm is not None:
                    pm.pop(lport, None)
                    if not pm:
                        self._forwards.pop(s.endpoint, None)
            self._save_forwards_state(upsert_endpoints={s.endpoint})
            raise RuntimeError(f"本机端口 127.0.0.1:{lport} 已被占用，请指定其它 local_port")

        fwd_spec = f"127.0.0.1:{lport}:127.0.0.1:{rport}"
        proc = self._run_cmd(
            [ssh_bin, "-S", str(control_path), "-O", "forward", "-L", fwd_spec, SSH_TARGET_HOST],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            if (force or not master_was_alive) and existing:
                with self._lock:
                    pm = self._forwards.get(s.endpoint)
                    if pm is not None:
                        pm.pop(lport, None)
                        if not pm:
                            self._forwards.pop(s.endpoint, None)
                self._save_forwards_state(upsert_endpoints={s.endpoint})
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            raise RuntimeError(f"开启本地端口转发 {lport} -> {rport} 失败：{err[:240]}")

        canonical_account = (
            resolve_account_id(load_settings(), account, strict=False)
            or normalize_account_id(account)
        )
        preset_lbl = next((p["label"] for p in PORT_PRESETS if p["port"] == rport), "")
        entry = {
            "session": s.name,
            "endpoint": s.endpoint,
            "account_id": canonical_account,
            "hardware": hardware_label(s.accelerator),
            "local_port": lport,
            "remote_port": rport,
            "local_url": f"http://127.0.0.1:{lport}",
            "label": (label or "").strip() or preset_lbl or f"Port {rport}",
            "control_path": str(control_path),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        with self._lock:
            self._forwards.setdefault(s.endpoint, {})[lport] = entry
        self._save_forwards_state(upsert_endpoints={s.endpoint})
        append_hub_log("info", "ssh-fwd", f"Started forward 127.0.0.1:{lport} -> {s.name}:{rport}")
        return {"ok": True, "forward": dict(entry), "forwards": self.list_forwards()}

    def _save_forwards_state(
        self,
        *,
        upsert_endpoints: Optional[set[str]] = None,
        remove_endpoints: Optional[set[str]] = None,
    ) -> None:
        """Atomically read-modify-write active local port forwards (0o600) under a cross-process flock.

        Only updates `upsert_endpoints` (or currently tracked non-empty in-memory endpoints when both
        args are omitted) and removes `remove_endpoints`, preserving live entries from sibling processes.
        """
        remove_set = {e.strip() for e in (remove_endpoints or set()) if e and e.strip()}
        with self._lock:
            if upsert_endpoints is None and not remove_set:
                target_upserts = {ep for ep, pm in self._forwards.items() if pm}
            else:
                target_upserts = {e.strip() for e in (upsert_endpoints or set()) if e and e.strip()}
            now = time.time()
            local_updates: dict[str, list[dict[str, Any]]] = {}
            for ep in target_upserts:
                port_map = self._forwards.get(ep) or {}
                if port_map:
                    local_updates[ep] = [
                        {**dict(item), "saved_at": now}
                        for _lp, item in sorted(port_map.items())
                    ]
                else:
                    remove_set.add(ep)

        if not local_updates and not remove_set:
            return

        state_path = _ssh_forwards_state_path()
        try:
            with file_lock(_ssh_forwards_lock_path()):
                if not local_updates and not state_path.is_file():
                    return
                disk_forwards = self._load_disk_forwards()
                changed = bool(local_updates)
                for ep in remove_set:
                    if ep in disk_forwards:
                        disk_forwards.pop(ep, None)
                        changed = True
                for ep, items in local_updates.items():
                    disk_forwards[ep] = items
                if not changed and state_path.is_file():
                    return
                atomic_write_json(
                    state_path,
                    {"version": 1, "updated_at": time.time(), "forwards": disk_forwards},
                    mode=0o600,
                )
        except Exception as exc:
            logger.debug("Skipping ssh_forwards.json write: %s", exc)

    def _load_disk_forwards_checked(
        self, *, max_age_sec: float = MAX_SSH_FORWARDS_STATE_AGE_SEC
    ) -> tuple[dict[str, list[dict[str, Any]]], bool]:
        """Return `(forwards_by_endpoint, authoritative)` where `authoritative` is True when file exists and parsed."""
        path = _ssh_forwards_state_path()
        if not path.is_file():
            return {}, False
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}, False
        fwds = raw.get("forwards") if isinstance(raw, dict) else None
        if not isinstance(fwds, dict):
            return {}, False
        now = time.time()
        out: dict[str, list[dict[str, Any]]] = {}
        for ep, items in fwds.items():
            if not isinstance(ep, str) or not ep.strip() or not isinstance(items, list):
                continue
            kept: list[dict[str, Any]] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                saved_at = float(item.get("saved_at") or raw.get("updated_at") or 0.0)
                if saved_at > 0 and (now - saved_at) > float(max_age_sec):
                    continue
                if item.get("local_port") and item.get("remote_port"):
                    kept.append(dict(item))
            if kept:
                out[ep.strip()] = kept
        return out, True

    def _load_disk_forwards(
        self, *, max_age_sec: float = MAX_SSH_FORWARDS_STATE_AGE_SEC
    ) -> dict[str, list[dict[str, Any]]]:
        out, _auth = self._load_disk_forwards_checked(max_age_sec=max_age_sec)
        return out

    def is_reverse_forward_alive(self, endpoint: str, remote_port: int) -> bool:
        """Return True if a tracked -R reverse forward has a live ControlMaster."""
        ep = (endpoint or "").strip()
        with self._lock:
            entry = (self._reverse_forwards.get(ep) or {}).get(int(remote_port))
            cp = (
                Path(entry["control_path"])
                if (entry and entry.get("control_path"))
                else (self._masters.get(ep) or build_control_socket_path(ep))
            )
        return bool(entry and self._is_master_alive(cp))

    def restore_from_disk(
        self,
        *,
        reestablish: bool = True,
        sync: bool = False,
        live_endpoints: Optional[set[str]] = None,
    ) -> dict[str, Any]:
        """Restore persisted SSH local port forwards after reload/restart and prune forwards deleted by sibling."""
        disk, authoritative = self._load_disk_forwards_checked()
        pruned = 0
        if authoritative:
            disk_ports_by_ep = {
                ep: {int(it["local_port"]): int(it["remote_port"]) for it in items}
                for ep, items in disk.items()
            }
            with self._lock:
                for ep in list(self._forwards.keys()):
                    pm = self._forwards.get(ep) or {}
                    disk_pm = disk_ports_by_ep.get(ep) or {}
                    for lp in list(pm.keys()):
                        cur_rport = int((pm.get(lp) or {}).get("remote_port") or 0)
                        if lp not in disk_pm or disk_pm[lp] != cur_rport:
                            pm.pop(lp, None)
                            pruned += 1
                    if not pm:
                        self._forwards.pop(ep, None)
                        if ep not in self._reverse_forwards:
                            self._masters.pop(ep, None)

        if not disk:
            return {"adopted": 0, "reestablished": 0, "pending": 0, "pruned": pruned}

        adopted = 0
        to_reestablish: list[dict[str, Any]] = []

        for ep, items in disk.items():
            if live_endpoints is not None and ep not in live_endpoints:
                continue
            cp = build_control_socket_path(ep)
            master_alive = self._is_master_alive(cp)
            for item in items:
                lport = int(item["local_port"])
                rport = int(item["remote_port"])
                port_alive = self._is_local_port_in_use(lport) if master_alive else False
                with self._lock:
                    existing = (self._forwards.get(ep) or {}).get(lport)
                    if existing and int(existing.get("remote_port") or 0) == rport:
                        if master_alive and (port_alive or not reestablish):
                            continue
                        # ControlMaster or local -L listener died; clear stale in-memory record so reestablish can recover it.
                        self._forwards.get(ep, {}).pop(lport, None)
                        if not self._forwards.get(ep):
                            self._forwards.pop(ep, None)
                if master_alive and port_alive:
                    # Existing ControlMaster survived reload — adopt seamlessly with zero downtime!
                    entry = dict(item)
                    entry["control_path"] = str(cp)
                    with self._lock:
                        self._masters[ep] = cp
                        self._forwards.setdefault(ep, {})[lport] = entry
                    adopted += 1
                elif reestablish:
                    to_reestablish.append(dict(item))

        reestablished: list[int] = []
        if reestablish and to_reestablish:
            def _do_reestablish() -> None:
                for item in to_reestablish:
                    try:
                        self.start_forward(
                            remote_port=int(item["remote_port"]),
                            local_port=int(item["local_port"]),
                            session=str(item.get("endpoint") or item.get("session") or ""),
                            account=str(item.get("account_id") or ""),
                            label=str(item.get("label") or ""),
                        )
                        reestablished.append(int(item["local_port"]))
                    except Exception as exc:
                        logger.debug(
                            "Skipped restoring SSH forward %s:%s -> %s: %s",
                            item.get("endpoint"),
                            item.get("local_port"),
                            item.get("remote_port"),
                            exc,
                        )

            if sync:
                _do_reestablish()
            else:
                threading.Thread(
                    target=_do_reestablish,
                    name="colabhub-ssh-restore",
                    daemon=True,
                ).start()

        return {
            "adopted": adopted,
            "reestablished": len(reestablished),
            "pending": len(to_reestablish) if not sync else 0,
            "pruned": pruned,
        }

    def heal_forwards(
        self,
        *,
        active_endpoints: Optional[set[str]] = None,
        account_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Prune dead endpoints (when confirmed) and re-establish dropped local forwards for live VMs."""
        if active_endpoints is not None:
            self.prune_endpoints(active_endpoints, account_id=account_id)
        return self.restore_from_disk(reestablish=True, sync=True, live_endpoints=active_endpoints)

    def prune_endpoints(
        self, active_endpoints: set[str], account_id: Optional[str] = None
    ) -> int:
        """Remove persisted/in-memory forwards and tear down ControlMasters for endpoints confirmed no longer running."""
        scope = (
            resolve_account_id(load_settings(), account_id, strict=False)
            or normalize_account_id(account_id)
        ) if account_id else ""
        removed_eps: list[str] = []
        removed_cps: list[Path] = []
        state_path = _ssh_forwards_state_path()
        with file_lock(_ssh_forwards_lock_path()):
            disk = self._load_disk_forwards()
            with self._lock:
                all_eps = (
                    set(self._forwards.keys())
                    | set(self._reverse_forwards.keys())
                    | set(self._masters.keys())
                    | set(disk.keys())
                )
                for ep in all_eps:
                    if ep in active_endpoints:
                        continue
                    entries = list((self._forwards.get(ep) or {}).values()) or disk.get(ep) or []
                    if scope:
                        if not entries:
                            continue
                        accts = {normalize_account_id(it.get("account_id")) for it in entries}
                        if scope not in accts:
                            continue
                    self._forwards.pop(ep, None)
                    self._reverse_forwards.pop(ep, None)
                    cp = self._masters.pop(ep, None)
                    if cp is None:
                        entry_cp = next(
                            (it.get("control_path") for it in entries if it.get("control_path")),
                            None,
                        )
                        cp = Path(entry_cp) if entry_cp else build_control_socket_path(ep)
                    removed_eps.append(ep)
                    removed_cps.append(cp)
            if removed_eps:
                disk_changed = False
                for ep in removed_eps:
                    if ep in disk:
                        disk.pop(ep, None)
                        disk_changed = True
                if disk_changed or state_path.is_file():
                    try:
                        atomic_write_json(
                            state_path,
                            {"version": 1, "updated_at": time.time(), "forwards": disk},
                            mode=0o600,
                        )
                    except Exception as exc:
                        logger.debug("Skipping ssh_forwards.json prune write: %s", exc)
        # Release ControlMaster processes and local -L ports immediately outside locks.
        ssh_bin = shutil.which("ssh")
        for cp in removed_cps:
            if ssh_bin and cp.exists():
                try:
                    self._run_cmd(
                        [ssh_bin, "-S", str(cp), "-O", "exit", SSH_TARGET_HOST],
                        capture_output=True,
                        text=True,
                        timeout=5,
                        check=False,
                    )
                except Exception:
                    pass
            try:
                cp.unlink(missing_ok=True)
            except OSError:
                pass
        return len(removed_eps)

    def yield_to_primary(self) -> None:
        """Yield ownership back to primary MCP Server: clear in-memory state without killing ControlMasters or writing disk."""
        with self._lock:
            self._forwards.clear()
            self._reverse_forwards.clear()
            self._masters.clear()

    def shutdown(self, *, preserve_masters: bool = True) -> None:
        """Graceful MCP exit / hot-reload: preserve OpenSSH ControlMasters & ssh_forwards.json by default."""
        if not preserve_masters:
            self.stop_all()
            return
        # Only merge-persist non-empty in-memory forwards; NEVER overwrite ssh_forwards.json with {}
        # when preserving masters or when sibling process (MCP Server / Daemon) owns the entries.
        with self._lock:
            owned_eps = {ep for ep, pm in self._forwards.items() if pm}
        if owned_eps:
            self._save_forwards_state(upsert_endpoints=owned_eps)

    def stop_forward(
        self,
        *,
        local_port: Optional[int] = None,
        remote_port: Optional[int] = None,
        session: str = "",
    ) -> dict[str, Any]:
        """Cancel a specific local port forward without tearing down other multiplexed forwards."""
        ssh_bin = shutil.which("ssh")
        removed: list[dict[str, Any]] = []
        affected_eps: set[str] = set()
        with self._lock:
            targets: list[tuple[str, int, dict[str, Any]]] = []
            for ep, port_map in self._forwards.items():
                for lp, item in port_map.items():
                    if session and session not in (ep, item.get("session")):
                        continue
                    if local_port is not None and lp != int(local_port):
                        continue
                    if remote_port is not None and int(item.get("remote_port") or 0) != int(remote_port):
                        continue
                    targets.append((ep, lp, dict(item)))

            for ep, lp, item in targets:
                self._forwards.get(ep, {}).pop(lp, None)
                if not self._forwards.get(ep):
                    self._forwards.pop(ep, None)
                affected_eps.add(ep)
                removed.append(item)

        for ep, lp, item in targets:
            cp = Path(item.get("control_path") or build_control_socket_path(ep))
            if ssh_bin and cp.exists():
                fwd_spec = f"127.0.0.1:{lp}:127.0.0.1:{item['remote_port']}"
                try:
                    self._run_cmd(
                        [ssh_bin, "-S", str(cp), "-O", "cancel", "-L", fwd_spec, SSH_TARGET_HOST],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                except Exception:
                    pass
            append_hub_log("info", "ssh-fwd", f"Stopped forward 127.0.0.1:{lp} -> {item['session']}:{item['remote_port']}")

        if removed:
            self._save_forwards_state(upsert_endpoints=affected_eps)
        return {"ok": True, "removed": removed, "forwards": self.list_forwards()}

    def start_reverse_forward(
        self,
        *,
        remote_port: int,
        local_port: int,
        session_state: Any,
        account: str = "",
        identity: str = "",
        force: bool = False,
        prev_local_port: Optional[int] = None,
    ) -> dict[str, Any]:
        """Forward remote Colab VM `127.0.0.1:<remote_port>` -> Mac `127.0.0.1:<local_port>` via ControlMaster."""
        rport = int(remote_port)
        lport = int(local_port)
        if not (1 <= rport <= 65535 and 1 <= lport <= 65535):
            raise ValueError("端口号必须在 1~65535 之间")

        ssh_bin = self._require_ssh_binary()
        control_path, _priv = self._ensure_master(
            session_state, account=account, identity=identity, force=force
        )
        with self._lock:
            existing = (self._reverse_forwards.get(session_state.endpoint) or {}).get(rport)
        if existing:
            self.stop_reverse_forward(session_state.endpoint, remote_port=rport)
        if prev_local_port is not None and int(prev_local_port) > 0:
            self.stop_reverse_forward(
                session_state.endpoint,
                remote_port=rport,
                local_port=int(prev_local_port),
            )

        rev_spec = f"127.0.0.1:{rport}:127.0.0.1:{lport}"
        proc = self._run_cmd(
            [ssh_bin, "-S", str(control_path), "-O", "forward", "-R", rev_spec, SSH_TARGET_HOST],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0 and not force:
            # Surviving ControlPersist master may still hold the remote port bound;
            # recycle the ControlMaster cleanly and retry -R once.
            err_first = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            logger.info(
                "Reverse SSH forward -R %d<-%d failed on existing ControlMaster (%s); recycling master",
                rport,
                lport,
                err_first[:160],
            )
            if control_path.exists():
                try:
                    self._run_cmd(
                        [ssh_bin, "-S", str(control_path), "-O", "exit", SSH_TARGET_HOST],
                        capture_output=True,
                        text=True,
                        timeout=8,
                        check=False,
                    )
                except Exception:
                    pass
            control_path, _priv = self._ensure_master(
                session_state, account=account, identity=identity, force=True
            )
            proc = self._run_cmd(
                [ssh_bin, "-S", str(control_path), "-O", "forward", "-R", rev_spec, SSH_TARGET_HOST],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )

        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            raise RuntimeError(f"开启反向 SSH 转发 {rport} <- {lport} 失败：{err[:240]}")

        entry = {
            "endpoint": session_state.endpoint,
            "session": session_state.name,
            "remote_port": rport,
            "local_port": lport,
            "control_path": str(control_path),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        with self._lock:
            self._reverse_forwards.setdefault(session_state.endpoint, {})[rport] = entry
        append_hub_log(
            "info",
            "ssh-rfwd",
            f"Started reverse forward {session_state.name}:127.0.0.1:{rport} -> Mac:127.0.0.1:{lport}",
        )
        return {"ok": True, "reverse_forward": dict(entry)}

    def stop_reverse_forward(
        self,
        endpoint: str,
        *,
        remote_port: Optional[int] = None,
        local_port: Optional[int] = None,
    ) -> dict[str, Any]:
        """Cancel one or all reverse SSH forwards (-R) on an endpoint without closing ControlMaster."""
        ep = (endpoint or "").strip()
        ssh_bin = shutil.which("ssh")
        removed: list[dict[str, Any]] = []
        cancel_specs: list[tuple[Path, int, int]] = []
        seen_specs: set[tuple[int, int]] = set()
        with self._lock:
            port_map = self._reverse_forwards.get(ep) or {}
            targets = [
                (rp, dict(item))
                for rp, item in list(port_map.items())
                if remote_port is None or rp == int(remote_port)
            ]
            for rp, item in targets:
                cp = Path(item.get("control_path") or build_control_socket_path(ep))
                lp = int(item.get("local_port") or 0)
                if lp > 0:
                    cancel_specs.append((cp, rp, lp))
                    seen_specs.add((rp, lp))
                port_map.pop(rp, None)
                removed.append(item)
            if ep in self._reverse_forwards and not self._reverse_forwards[ep]:
                self._reverse_forwards.pop(ep, None)
            fallback_cp = self._masters.get(ep) or (build_control_socket_path(ep) if ep else None)

        # Also cancel a persisted stale -R forward (e.g. from a previous process across ControlPersist)
        if (
            ep
            and remote_port is not None
            and local_port is not None
            and int(local_port) > 0
            and (int(remote_port), int(local_port)) not in seen_specs
            and fallback_cp is not None
        ):
            cancel_specs.append((fallback_cp, int(remote_port), int(local_port)))

        if ssh_bin:
            for cp, rp, lp in cancel_specs:
                if cp.exists():
                    rev_spec = f"127.0.0.1:{rp}:127.0.0.1:{lp}"
                    try:
                        self._run_cmd(
                            [ssh_bin, "-S", str(cp), "-O", "cancel", "-R", rev_spec, SSH_TARGET_HOST],
                            capture_output=True,
                            text=True,
                            timeout=10,
                            check=False,
                        )
                    except Exception:
                        pass
        return {"ok": True, "removed": removed}

    def stop_endpoint(self, endpoint: str) -> dict[str, Any]:
        """Tear down ControlMaster and all forwards for a stopped/released Colab runtime."""
        ep = (endpoint or "").strip()
        ssh_bin = shutil.which("ssh")
        with self._lock:
            self._forwards.pop(ep, None)
            self._reverse_forwards.pop(ep, None)
            cp = self._masters.pop(ep, None) or (build_control_socket_path(ep) if ep else None)
        if ep:
            self._save_forwards_state(remove_endpoints={ep})
        if ssh_bin and cp and cp.exists():
            try:
                self._run_cmd(
                    [ssh_bin, "-S", str(cp), "-O", "exit", SSH_TARGET_HOST],
                    capture_output=True,
                    text=True,
                    timeout=8,
                    check=False,
                )
            except Exception:
                pass
            try:
                if cp.exists():
                    cp.unlink()
            except OSError:
                pass
        return {"ok": True, "forwards": self.list_forwards()}

    def stop_all(self) -> dict[str, Any]:
        with self._lock:
            eps = list(
                set(self._forwards.keys())
                | set(self._reverse_forwards.keys())
                | set(self._masters.keys())
            )
        for ep in eps:
            self.stop_endpoint(ep)
        return {"ok": True, "forwards": []}

    def list_forwards(self, *, session: str = "") -> list[dict[str, Any]]:
        """List active local port forwards, pruning any whose ControlMaster died (probing outside self._lock)."""
        with self._lock:
            snapshot: list[tuple[str, Path, list[tuple[int, dict[str, Any], dict[str, Any]]]]] = [
                (
                    ep,
                    self._masters.get(ep) or build_control_socket_path(ep),
                    [(lp, item, dict(item)) for lp, item in sorted(port_map.items())],
                )
                for ep, port_map in self._forwards.items()
            ]

        out: list[dict[str, Any]] = []
        dead_entries: list[tuple[str, Path, list[tuple[int, dict[str, Any]]]]] = []
        for ep, cp, fwd_list in snapshot:
            if not self._is_master_alive(cp):
                dead_entries.append((ep, cp, [(lp, orig) for lp, orig, _copy in fwd_list]))
                continue
            for _lp, _orig, item_copy in fwd_list:
                if session and session not in (ep, item_copy.get("session")):
                    continue
                out.append(item_copy)

        if dead_entries:
            with self._lock:
                for ep, cp, dead_ports in dead_entries:
                    port_map = self._forwards.get(ep)
                    if port_map is not None:
                        for lp, orig_ref in dead_ports:
                            if port_map.get(lp) is orig_ref:
                                port_map.pop(lp, None)
                        if not port_map:
                            self._forwards.pop(ep, None)
                            if self._masters.get(ep) == cp:
                                self._masters.pop(ep, None)
                    elif self._masters.get(ep) == cp:
                        self._masters.pop(ep, None)
        return out

    def get_status(self) -> dict[str, Any]:
        return {
            "forwards": self.list_forwards(),
            "presets": list(PORT_PRESETS),
        }
