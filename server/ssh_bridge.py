"""Multi-account, no-TUN-proxied OpenSSH ProxyCommand bridge for Google Colab `/colab/ssh` (P0-4).

Invoked by OpenSSH (`ProxyCommand=...`) to bridge `/colab/ssh` binary WebSocket frames
to stdin/stdout while:
- Authenticating via ColabHub's multi-account OS Keychain (`colabhub-accounts`).
- Auto-refreshing runtime proxy tokens.
- Routing WebSocket traffic through ColabHub's zero-dependency no-TUN proxy engine.
- Enforcing Google Colab's Ed25519 / ECDSA key requirement (auto-generating an Ed25519
  keypair if `~/.ssh/id_ed25519` and `~/.ssh/id_ecdsa` are absent).
"""

from __future__ import annotations

import argparse
import json
import os
import selectors
import ssl
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import websocket
from colab_cli.client import COLAB_CLIENT_AGENT_HEADER

_SERVER_DIR = Path(__file__).resolve().parent
if str(_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(_SERVER_DIR))

from auth_adapter import (  # noqa: E402
    load_credentials_for_account,
    load_credentials_silent,
)
from colab_engine import ColabEngine  # noqa: E402
from proxy_tunnel import sync_process_proxy_env  # noqa: E402
from settings import get_data_dir, load_settings, save_settings, set_data_dir  # noqa: E402

SSH_WS_PATH = "/colab/ssh"
PUBKEY_HEADER = "X-Colab-Ssh-Pubkey"
SUPPORTED_KEY_PREFIXES = (
    "ssh-ed25519 ",
    "ecdsa-sha2-nistp256 ",
    "ecdsa-sha2-nistp384 ",
    "ecdsa-sha2-nistp521 ",
)
_DATA_OPCODES = (websocket.ABNF.OPCODE_BINARY, websocket.ABNF.OPCODE_TEXT)


def _derive_pubkey_from_private(priv_path: Path) -> str:
    proc = subprocess.run(
        ["ssh-keygen", "-y", "-P", "", "-f", str(priv_path)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    pub = proc.stdout.strip()
    if not pub:
        raise RuntimeError(f"无法从私钥推导公钥：{priv_path}")
    return pub


def _pubkey_fingerprint_pair(pubkey: str) -> Optional[tuple[str, str]]:
    parts = (pubkey or "").strip().split()
    if len(parts) >= 2:
        return (parts[0], parts[1])
    return None


def _is_key_usable_noninteractive(priv_path: Path, pub_text: str) -> bool:
    """Return True if priv_path is unencrypted OR loaded into the active ssh-agent."""
    try:
        proc = subprocess.run(
            ["ssh-keygen", "-y", "-P", "", "-f", str(priv_path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if proc.returncode == 0:
            return True
    except Exception:
        pass

    target_pair = _pubkey_fingerprint_pair(pub_text)
    if target_pair is None or not os.environ.get("SSH_AUTH_SOCK"):
        return False
    try:
        agent_proc = subprocess.run(
            ["ssh-add", "-L"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if agent_proc.returncode == 0:
            for line in (agent_proc.stdout or "").splitlines():
                if _pubkey_fingerprint_pair(line) == target_pair:
                    return True
    except Exception:
        pass
    return False


def _validate_supported_pubkey(pubkey: str, source: str) -> str:
    cleaned = (pubkey or "").strip()
    if not any(cleaned.startswith(pref) for pref in SUPPORTED_KEY_PREFIXES):
        raise ValueError(
            f"Colab SSH 仅支持 Ed25519 或 ECDSA 公钥（不支持 RSA），当前密钥不兼容：{source}"
        )
    return cleaned


def ensure_ssh_keypair(identity: str = "") -> tuple[Path, str]:
    """Resolve an Ed25519/ECDSA keypair (or auto-create a dedicated ColabHub Ed25519 key)."""
    if (identity or "").strip():
        raw = Path(os.path.expanduser(identity.strip())).resolve()
        if raw.suffix == ".pub":
            pub_path = raw
            priv_path = raw.with_suffix("")
        else:
            priv_path = raw
            pub_path = Path(str(raw) + ".pub")
        if not priv_path.is_file() and not pub_path.is_file():
            raise FileNotFoundError(f"指定的 SSH 密钥不存在：{identity}")
        pub_text = (
            pub_path.read_text(encoding="utf-8").strip()
            if pub_path.is_file()
            else _derive_pubkey_from_private(priv_path)
        )
        return priv_path, _validate_supported_pubkey(pub_text, str(raw))

    ssh_dir = Path.home() / ".ssh"
    for name in ("id_ed25519", "id_ecdsa"):
        priv = ssh_dir / name
        pub = ssh_dir / f"{name}.pub"
        if priv.is_file():
            try:
                pub_text = (
                    pub.read_text(encoding="utf-8").strip()
                    if pub.is_file()
                    else _derive_pubkey_from_private(priv)
                )
                validated = _validate_supported_pubkey(pub_text, str(priv))
                if not _is_key_usable_noninteractive(priv, validated):
                    continue
                return priv, validated
            except Exception:
                continue

    # Auto-create dedicated Ed25519 keypair under ColabHub data dir (zero manual setup)
    key_dir = get_data_dir() / "ssh"
    key_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(key_dir, 0o700)
    except OSError:
        pass
    priv = key_dir / "id_ed25519"
    pub = key_dir / "id_ed25519.pub"
    if not priv.is_file():
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-C", "colabhub@local", "-f", str(priv)],
            stdin=subprocess.DEVNULL,
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
        try:
            os.chmod(priv, 0o600)
            os.chmod(pub, 0o644)
        except OSError:
            pass
    pub_text = (
        pub.read_text(encoding="utf-8").strip()
        if pub.is_file()
        else _derive_pubkey_from_private(priv)
    )
    return priv, _validate_supported_pubkey(pub_text, str(priv))


def build_colab_ssh_ws_url(runtime_url: str, runtime_token: str, mode: str = "proxy") -> str:
    parsed = urlparse(runtime_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    m = mode if mode in ("proxy", "interactive", "cmd") else "proxy"
    return (
        f"{scheme}://{parsed.netloc}{SSH_WS_PATH}"
        f"?colab-runtime-proxy-token={runtime_token}"
        f"&colab-client-agent={COLAB_CLIENT_AGENT_HEADER['value']}"
        f"&colab-client-agent=ssh-mode-{m}"
    )


def explain_ssh_handshake_error(status: Optional[int], body: bytes) -> str:
    snippet = (body or b"").decode("utf-8", errors="replace").strip()[:200]
    if status == 400 and "unsupported key type" in snippet.lower():
        return "Colab 拒绝了公钥类型（仅接受 Ed25519 / ECDSA，不接受 RSA）"
    if status == 401:
        return "Runtime 代理令牌已过期或无效 (HTTP 401)，请刷新实例状态后重试"
    if status == 403:
        return "Colab 拒绝了 SSH 握手 (HTTP 403)，请检查账号权限或实例状态"
    if status == 404:
        return "该实例未开启 /colab/ssh 端点 (HTTP 404)，请新建一个实例再连接"
    if status == 429:
        try:
            data = json.loads(snippet)
            if isinstance(data, dict) and data.get("limit"):
                return (
                    f"SSH 并发会话已达上限 ({data['limit']}/{data['limit']}, HTTP 429)。"
                    "请复用 ControlMaster 或传 force=True 清理僵尸 sshd 会话。"
                )
        except Exception:
            pass
        return "已有活跃 SSH 会话占用配额 (HTTP 429)，请复用 ControlMaster 或传 force=True 清理残留会话"
    if status == 502:
        return "云端 VM 内部 sshd 未响应 (HTTP 502)，请检查实例健康状态"
    return f"SSH WebSocket 握手失败 (HTTP {status or 'network'}): {snippet}"


def _detach_stderr() -> None:
    """Redirect FD 2 to /dev/null after handshake so ssh -f never hangs waiting for stderr EOF."""
    try:
        sys.stderr.flush()
    except Exception:
        pass
    try:
        devnull_fd = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull_fd, 2)
        finally:
            os.close(devnull_fd)
    except OSError:
        pass


def _ws_has_buffered_data(ws: websocket.WebSocket, ws_sock: object) -> bool:
    if isinstance(ws_sock, ssl.SSLSocket):
        try:
            if ws_sock.pending() > 0:
                return True
        except Exception:
            pass
    fb = getattr(ws, "frame_buffer", None)
    if fb is not None and getattr(fb, "recv_buffer", None):
        return True
    return False


def _flush_stdout_buf(stdout_fd: int, stdout_buf: bytearray) -> bool:
    """Flush pending bytes to stdout_fd non-blockingly. Returns False if stdout is broken."""
    while stdout_buf:
        try:
            n = os.write(stdout_fd, memoryview(stdout_buf)[:32768])
            if n <= 0:
                return False
            del stdout_buf[:n]
        except BlockingIOError:
            return True
        except OSError:
            return False
    return True


def _bridge_stdio_websocket(ws: websocket.WebSocket) -> int:
    """Single-threaded selector loop bridging stdin/stdout to a WSS WebSocket without SSL thread races."""
    stdin_fd = sys.stdin.buffer.fileno()
    stdout_fd = sys.stdout.buffer.fileno()
    ws_sock = getattr(ws, "sock", None)
    if ws_sock is None:
        return 0

    try:
        os.set_blocking(stdin_fd, False)
    except OSError:
        pass
    try:
        os.set_blocking(stdout_fd, False)
    except OSError:
        pass

    max_buf = 262144
    stdout_buf = bytearray()
    stdin_eof = False
    ws_closed = False
    ws_blocked = False
    ws_want_write = False

    sel = selectors.DefaultSelector()
    try:
        while True:
            if not _flush_stdout_buf(stdout_fd, stdout_buf):
                break
            if ws_closed and not stdout_buf:
                break

            ws_has_pending = (
                not ws_closed
                and not ws_blocked
                and len(stdout_buf) < max_buf
                and _ws_has_buffered_data(ws, ws_sock)
            )

            # Update selector registrations dynamically based on buffer & EOF state
            desired: list[tuple[object, int]] = []
            if not stdin_eof and not ws_closed:
                desired.append((stdin_fd, selectors.EVENT_READ))
            if stdout_buf:
                desired.append((stdout_fd, selectors.EVENT_WRITE))
            if not ws_closed:
                ws_events = 0
                if len(stdout_buf) < max_buf:
                    ws_events |= selectors.EVENT_READ
                if ws_want_write:
                    ws_events |= selectors.EVENT_WRITE
                if ws_events:
                    desired.append((ws_sock, ws_events))

            desired_map = {obj: ev for obj, ev in desired}
            for key in list(sel.get_map().values()):
                ev = desired_map.get(key.fileobj)
                if ev is None:
                    sel.unregister(key.fileobj)
                elif key.events != ev:
                    sel.modify(key.fileobj, ev)
            for obj, ev in desired:
                try:
                    sel.get_key(obj)
                except KeyError:
                    sel.register(obj, ev)

            if not desired and not ws_has_pending:
                break

            try:
                ready = sel.select(timeout=0.0 if ws_has_pending else 5.0)
            except (OSError, ValueError):
                break

            stdin_ready = False
            stdout_ready = False
            ws_ready = ws_has_pending
            for key, _mask in ready:
                if key.fileobj == stdin_fd:
                    stdin_ready = True
                elif key.fileobj == stdout_fd:
                    stdout_ready = True
                elif key.fileobj is ws_sock:
                    ws_ready = True
                    ws_blocked = False
                    ws_want_write = False

            if stdout_ready and not _flush_stdout_buf(stdout_fd, stdout_buf):
                break

            if stdin_ready and not stdin_eof and not ws_closed:
                try:
                    data = os.read(stdin_fd, 16384)
                except BlockingIOError:
                    data = None
                except OSError:
                    data = b""

                if data == b"":
                    stdin_eof = True
                    # Flush any remaining buffered remote output to stdout before closing/exiting.
                    if stdout_buf:
                        flush_deadline = time.monotonic() + 2.0
                        while stdout_buf and time.monotonic() < flush_deadline:
                            if not _flush_stdout_buf(stdout_fd, stdout_buf):
                                break
                            if stdout_buf:
                                rem = flush_deadline - time.monotonic()
                                if rem <= 0:
                                    break
                                try:
                                    sel_out = selectors.DefaultSelector()
                                    try:
                                        sel_out.register(stdout_fd, selectors.EVENT_WRITE)
                                        if not sel_out.select(timeout=min(0.2, rem)):
                                            break
                                    finally:
                                        sel_out.close()
                                except (OSError, ValueError):
                                    break
                    try:
                        ws_sock.settimeout(5.0)
                        ws.close()
                    except Exception:
                        pass
                    break
                if data:
                    try:
                        ws_sock.settimeout(15.0)
                        ws.send_binary(data)
                    except Exception:
                        ws_closed = True
                        break

            if ws_ready and not ws_closed and len(stdout_buf) < max_buf:
                while not ws_closed and len(stdout_buf) < max_buf:
                    try:
                        ws_sock.settimeout(0.0)
                        frame = ws.recv_frame()
                    except (
                        BlockingIOError,
                        ssl.SSLWantReadError,
                        websocket.WebSocketTimeoutException,
                    ):
                        ws_blocked = True
                        break
                    except ssl.SSLWantWriteError:
                        ws_blocked = True
                        ws_want_write = True
                        break
                    except (websocket.WebSocketConnectionClosedException, OSError, ssl.SSLError):
                        ws_closed = True
                        break

                    if frame.opcode in (
                        websocket.ABNF.OPCODE_TEXT,
                        websocket.ABNF.OPCODE_BINARY,
                        websocket.ABNF.OPCODE_CONT,
                    ):
                        ws.cont_frame.validate(frame)
                        ws.cont_frame.add(frame)
                        if ws.cont_frame.is_fire(frame):
                            opcode, data_frame = ws.cont_frame.extract(frame)
                            if opcode in _DATA_OPCODES:
                                payload = data_frame.data
                                if isinstance(payload, str):
                                    payload = payload.encode("utf-8")
                                stdout_buf.extend(payload)
                                if not _flush_stdout_buf(stdout_fd, stdout_buf):
                                    ws_closed = True
                                    stdout_buf.clear()
                                    break
                    elif frame.opcode == websocket.ABNF.OPCODE_CLOSE:
                        try:
                            ws_sock.settimeout(5.0)
                            ws.send_close()
                        except Exception:
                            pass
                        ws_closed = True
                        break
                    elif frame.opcode == websocket.ABNF.OPCODE_PING:
                        if len(frame.data) < 126:
                            try:
                                ws_sock.settimeout(10.0)
                                ws.pong(frame.data)
                            except Exception:
                                ws_closed = True
                                break
                    elif frame.opcode == websocket.ABNF.OPCODE_PONG:
                        continue
    except Exception:
        pass
    finally:
        try:
            sel.close()
        except Exception:
            pass
        try:
            ws_sock.settimeout(2.0)
        except Exception:
            pass
        try:
            ws.close()
        except Exception:
            pass
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="ColabHub OpenSSH ProxyCommand WebSocket bridge")
    parser.add_argument("--session", required=True, help="Colab session name or endpoint")
    parser.add_argument("--account", default="", help="ColabHub account email/label")
    parser.add_argument("--identity", default="", help="Optional Ed25519/ECDSA key path")
    parser.add_argument("--data-dir", default="", help="ColabHub persistent data dir")
    parser.add_argument("--mode", default="proxy", choices=("proxy", "interactive", "cmd"))
    args = parser.parse_args()

    if args.data_dir:
        set_data_dir(args.data_dir)
    sync_process_proxy_env()

    try:
        _priv, pubkey = ensure_ssh_keypair(args.identity)
        engine = ColabEngine(
            load_credentials_silent,
            get_data_dir,
            load_settings,
            save_settings,
            get_credentials_for_account=load_credentials_for_account,
        )
        s, _ = engine.resolve_or_create_session(
            session=args.session, auto_create=False, account=args.account
        )
        s = engine._refresh_session_token_if_needed(s, account=args.account)
        ws_url = build_colab_ssh_ws_url(s.url, s.token, mode=args.mode)

        ws = websocket.WebSocket()
        agent = COLAB_CLIENT_AGENT_HEADER
        headers = [f"{PUBKEY_HEADER}: {pubkey}", f"{agent['key']}: {agent['value']}"]
        ws.connect(ws_url, header=headers, suppress_origin=True, timeout=15)
        # Clear handshake timeout so idle SSH / ControlMaster port forwards never drop after 15s
        ws.settimeout(None)
        # Detach stderr before entering the bridge so daemonized ssh -f never holds parent's pipe
        _detach_stderr()
        return _bridge_stdio_websocket(ws)
    except websocket.WebSocketBadStatusException as exc:
        status = getattr(exc, "status_code", None)
        body = getattr(exc, "resp_body", b"") or b""
        if isinstance(body, str):
            body = body.encode("utf-8", errors="replace")
        sys.stderr.write(f"[colabhub-ssh] {explain_ssh_handshake_error(status, body)}\n")
        return 1
    except Exception as exc:
        sys.stderr.write(f"[colabhub-ssh] {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
