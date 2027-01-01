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
import logging
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from engine_utils import get_endpoint_lock, hardware_label
from keepalive import append_hub_log
from settings import SERVER_DIR, get_data_dir, normalize_account_id
from ssh_bridge import ensure_ssh_keypair

logger = logging.getLogger("colabhub.ssh")

SSH_TARGET_HOST = "root@colab-runtime"
PORT_PRESETS: tuple[dict[str, Any], ...] = (
    {"label": "TensorBoard", "port": 6006, "desc": "训练可视化曲线"},
    {"label": "Gradio", "port": 7860, "desc": "Web Demo 界面"},
    {"label": "vLLM / OpenAI", "port": 8000, "desc": "大模型推理 API"},
    {"label": "ComfyUI", "port": 8188, "desc": "生图工作流界面"},
    {"label": "Jupyter", "port": 8888, "desc": "Notebook 服务"},
)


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
    # Fallback to per-user /tmp dir when home path is unusually long
    uid = os.getuid() if hasattr(os, "getuid") else 0
    fb_dir = Path("/tmp") / f"ch-ssh-{uid}"
    fb_dir.mkdir(parents=True, exist_ok=True)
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
    bridge_script = str((SERVER_DIR / "ssh_bridge.py").resolve())
    argv = [
        sys.executable,
        bridge_script,
        "--session",
        session_name,
        "--data-dir",
        str(get_data_dir().resolve()),
        "--mode",
        mode,
    ]
    if (account or "").strip():
        argv.extend(["--account", account.strip()])
    if identity is not None:
        argv.extend(["--identity", str(identity)])
    return shlex.join(argv)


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
        # endpoint -> control_path
        self._masters: dict[str, Path] = {}

    def _require_ssh_binary(self) -> str:
        ssh_bin = shutil.which("ssh")
        if not ssh_bin:
            raise RuntimeError("未找到本机 OpenSSH (`ssh`) 命令，请确认系统已安装 OpenSSH")
        return ssh_bin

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
    ) -> tuple[Path, Path]:
        ssh_bin = self._require_ssh_binary()
        priv_key, _pubkey = ensure_ssh_keypair(identity)
        control_path = build_control_socket_path(session_state.endpoint)

        # Serialize master creation per endpoint so concurrent forwards never race or trigger 429
        with get_endpoint_lock(session_state.endpoint):
            if not force and self._is_master_alive(control_path):
                with self._lock:
                    self._masters[session_state.endpoint] = control_path
                return control_path, priv_key

            # Remove stale dead socket file if present
            if control_path.exists():
                try:
                    control_path.unlink()
                except OSError:
                    pass

            if force:
                self.kill_stale_sshd(session_state, account=account)

            proxy_cmd = build_proxy_command(
                session_state.name or session_state.endpoint,
                account=account,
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
            run_kwargs: dict[str, Any] = {
                "capture_output": True,
                "text": True,
                "timeout": 30,
                "check": False,
            }
            if self._run_cmd is subprocess.run:
                try:
                    from proxy_tunnel import build_child_proxy_env

                    run_kwargs["env"] = build_child_proxy_env()
                except Exception:
                    pass
            proc = self._run_cmd(cmd, **run_kwargs)
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
                raise RuntimeError(f"建立 Colab SSH ControlMaster 隧道失败：{err[:260]}")

            with self._lock:
                self._masters[session_state.endpoint] = control_path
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

    def _detect_rsync_resume_flags(self, rsync_bin: str) -> list[str]:
        """Select resume flags compatible with both macOS stock openrsync and GNU rsync 3.x."""
        try:
            ver = self._run_cmd(
                [rsync_bin, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            out = (ver.stdout or "") + (ver.stderr or "")
            if "openrsync" not in out.lower() and re.search(r"rsync\s+version\s+3\.", out):
                return ["--partial", "--append-verify"]
        except Exception:
            pass
        return ["--partial", "--inplace"]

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
        ssh_e = self.build_multiplexed_ssh_e_cmd(session_state, account=account)
        resume_flags = self._detect_rsync_resume_flags(rsync_bin)

        clean_remote = "/" + (remote_abs_path or "content").lstrip("/")
        quoted_remote = f"{SSH_TARGET_HOST}:{shlex.quote(clean_remote)}"

        excludes = [
            "--exclude=.git",
            "--exclude=__pycache__",
            "--exclude=node_modules",
            "--exclude=.venv",
        ]
        cmd = [rsync_bin, "-az", *resume_flags, "-e", ssh_e]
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
            dst = (
                f"{SSH_TARGET_HOST}:{shlex.quote(clean_remote.rstrip('/') + '/')}"
                if is_dir
                else quoted_remote
            )
            cmd.extend([src, dst])
        elif direction == "download":
            if is_dir:
                local_path.mkdir(parents=True, exist_ok=True)
                src = f"{SSH_TARGET_HOST}:{shlex.quote(clean_remote.rstrip('/') + '/')}"
                dst = str(local_path).rstrip("/") + "/"
            else:
                local_path.parent.mkdir(parents=True, exist_ok=True)
                src = quoted_remote
                dst = str(local_path)
            cmd.extend([src, dst])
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
        s, _ = self._engine.resolve_or_create_session(
            session=session, auto_create=False, account=account
        )
        if force:
            self.kill_stale_sshd(s, account=account)
        priv_key, pubkey = ensure_ssh_keypair(identity)
        control_path = build_control_socket_path(s.endpoint)
        alias = _safe_alias(s.name or s.endpoint)
        proxy_cmd = build_proxy_command(
            s.name or s.endpoint,
            account=account,
            identity=priv_key,
            mode="interactive",
        )
        config_block = "\n".join(
            [
                f"Host {alias}",
                "    HostName colab-runtime",
                "    User root",
                f'    IdentityFile "{priv_key}"',
                "    IdentitiesOnly yes",
                "    ControlMaster auto",
                f'    ControlPath "{control_path}"',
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
            if existing and existing.get("remote_port") == rport:
                cp = self._masters.get(s.endpoint) or build_control_socket_path(s.endpoint)
                if self._is_master_alive(cp):
                    return {"ok": True, "already_active": True, "forward": dict(existing), "forwards": self.list_forwards()}

        if _is_local_port_in_use(lport):
            raise RuntimeError(f"本机端口 127.0.0.1:{lport} 已被占用，请指定其它 local_port")

        control_path, _priv = self._ensure_master(s, account=account, identity=identity, force=force)
        fwd_spec = f"127.0.0.1:{lport}:127.0.0.1:{rport}"
        proc = self._run_cmd(
            [ssh_bin, "-S", str(control_path), "-O", "forward", "-L", fwd_spec, SSH_TARGET_HOST],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            raise RuntimeError(f"开启本地端口转发 {lport} -> {rport} 失败：{err[:240]}")

        preset_lbl = next((p["label"] for p in PORT_PRESETS if p["port"] == rport), "")
        entry = {
            "session": s.name,
            "endpoint": s.endpoint,
            "account_id": normalize_account_id(account),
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
        append_hub_log("info", "ssh-fwd", f"Started forward 127.0.0.1:{lport} -> {s.name}:{rport}")
        return {"ok": True, "forward": dict(entry), "forwards": self.list_forwards()}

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
                self._forwards.get(ep, {}).pop(lp, None)
                if not self._forwards.get(ep):
                    self._forwards.pop(ep, None)
                removed.append(item)
                append_hub_log("info", "ssh-fwd", f"Stopped forward 127.0.0.1:{lp} -> {item['session']}:{item['remote_port']}")

        return {"ok": True, "removed": removed, "forwards": self.list_forwards()}

    def stop_endpoint(self, endpoint: str) -> dict[str, Any]:
        """Tear down ControlMaster and all forwards for a stopped/released Colab runtime."""
        ep = (endpoint or "").strip()
        ssh_bin = shutil.which("ssh")
        with self._lock:
            self._forwards.pop(ep, None)
            cp = self._masters.pop(ep, None) or (build_control_socket_path(ep) if ep else None)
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
            eps = list(set(self._forwards.keys()) | set(self._masters.keys()))
        for ep in eps:
            self.stop_endpoint(ep)
        return {"ok": True, "forwards": []}

    def list_forwards(self, *, session: str = "") -> list[dict[str, Any]]:
        """List active local port forwards, pruning any whose ControlMaster died."""
        out: list[dict[str, Any]] = []
        dead_eps: list[str] = []
        with self._lock:
            for ep, port_map in self._forwards.items():
                cp = self._masters.get(ep) or build_control_socket_path(ep)
                if not self._is_master_alive(cp):
                    dead_eps.append(ep)
                    continue
                for _lp, item in sorted(port_map.items()):
                    if session and session not in (ep, item.get("session")):
                        continue
                    out.append(dict(item))
            for ep in dead_eps:
                self._forwards.pop(ep, None)
                self._masters.pop(ep, None)
        return out

    def get_status(self) -> dict[str, Any]:
        return {
            "forwards": self.list_forwards(),
            "presets": list(PORT_PRESETS),
        }
