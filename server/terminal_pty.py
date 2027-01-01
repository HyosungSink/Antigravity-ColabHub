"""Interactive macOS PTY session manager for embedded xterm.js over ControlMaster SSH."""

from __future__ import annotations

import codecs
import errno
import fcntl
import logging
import os
import pty
import select
import signal
import struct
import subprocess
import termios
import threading
import time
import uuid
from typing import Any, Callable, Optional

from proxy_tunnel import build_child_proxy_env
from secrets_vault import scrub_secrets

logger = logging.getLogger("colabhub.terminal")

MAX_TERMINALS = 4
IDLE_TTL_SECONDS = 1800.0


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    r = max(5, min(200, int(rows)))
    c = max(20, min(400, int(cols)))
    packed = struct.pack("HHHH", r, c, 0, 0)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, packed)


class TerminalPtySession:
    """Single PTY-backed interactive SSH session reusing ControlMaster."""

    def __init__(
        self,
        *,
        term_id: str,
        session_name: str,
        endpoint: str,
        account: str,
        argv: list[str],
        cols: int = 100,
        rows: int = 28,
        env_override: Optional[dict[str, str]] = None,
    ) -> None:
        self.term_id = term_id
        self.session_name = session_name
        self.endpoint = endpoint
        self.account = account
        self.cols = max(20, min(400, int(cols)))
        self.rows = max(5, min(200, int(rows)))
        self.created_at = time.time()
        self.last_activity = time.monotonic()
        self._lock = threading.Lock()
        self._closed = False
        self._exit_code: Optional[int] = None
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

        master_fd, slave_fd = pty.openpty()
        try:
            _set_winsize(slave_fd, self.rows, self.cols)
            os.set_blocking(master_fd, False)
            child_env = env_override if env_override is not None else build_child_proxy_env()
            child_env = dict(child_env)
            child_env["TERM"] = "xterm-256color"
            child_env["COLORTERM"] = "truecolor"
            child_env.setdefault("LANG", "en_US.UTF-8")
            self._proc = subprocess.Popen(
                argv,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                env=child_env,
                start_new_session=True,
                close_fds=True,
            )
        except Exception:
            os.close(master_fd)
            os.close(slave_fd)
            raise
        finally:
            try:
                os.close(slave_fd)
            except OSError:
                pass
        self._master_fd: Optional[int] = master_fd

    def _check_exit(self) -> Optional[int]:
        if self._exit_code is not None:
            return self._exit_code
        rc = self._proc.poll()
        if rc is not None:
            self._exit_code = rc
        return self._exit_code

    @property
    def is_alive(self) -> bool:
        return not self._closed and self._check_exit() is None

    def write(self, data: str) -> int:
        if not data:
            return 0
        raw = data.encode("utf-8", errors="replace")
        with self._lock:
            if self._closed or self._master_fd is None:
                raise RuntimeError("终端会话已关闭")
            self.last_activity = time.monotonic()
            total = 0
            deadline = time.monotonic() + 2.0
            while total < len(raw):
                try:
                    n = os.write(self._master_fd, raw[total:])
                    if n <= 0:
                        break
                    total += n
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        break
                    select.select([], [self._master_fd], [], 0.05)
                except OSError as exc:
                    if exc.errno in (errno.EIO, errno.EBADF):
                        self._check_exit()
                        raise RuntimeError("远端终端连接已断开") from exc
                    raise
            return total

    def resize(self, cols: int, rows: int) -> None:
        with self._lock:
            if self._closed or self._master_fd is None:
                return
            self.cols = max(20, min(400, int(cols)))
            self.rows = max(5, min(200, int(rows)))
            self.last_activity = time.monotonic()
            try:
                _set_winsize(self._master_fd, self.rows, self.cols)
            except OSError:
                pass
            try:
                if self._proc.poll() is None:
                    os.killpg(self._proc.pid, signal.SIGWINCH)
            except OSError:
                pass

    def poll(self, *, wait_ms: int = 350, max_bytes: int = 65536) -> dict[str, Any]:
        """Adaptive long-poll reading PTY output as soon as bytes arrive."""
        wait_s = max(0.0, min(2.0, float(wait_ms) / 1000.0))
        with self._lock:
            fd = self._master_fd
            if self._closed or fd is None:
                return {
                    "ok": True,
                    "term_id": self.term_id,
                    "output": "",
                    "closed": True,
                    "exit_code": self._exit_code,
                }
            self.last_activity = time.monotonic()

        chunks: list[bytes] = []
        total = 0
        eof = False

        # Wait outside self._lock so concurrent write()/resize() never block during long-poll!
        try:
            rlist, _, _ = select.select([fd], [], [], wait_s)
        except (OSError, ValueError):
            rlist = []

        if rlist:
            # Coalesce rapid frame writes (e.g. nvtop/htop redraws) for up to 10ms.
            coalesce_end = time.monotonic() + 0.010
            while total < max_bytes:
                try:
                    data = os.read(fd, min(16384, max_bytes - total))
                    if not data:
                        eof = True
                        break
                    chunks.append(data)
                    total += len(data)
                except BlockingIOError:
                    rem = coalesce_end - time.monotonic()
                    if rem <= 0:
                        break
                    try:
                        more, _, _ = select.select([fd], [], [], rem)
                    except (OSError, ValueError):
                        break
                    if not more:
                        break
                except OSError as exc:
                    if exc.errno in (errno.EIO, errno.EBADF):
                        eof = True
                    break

        with self._lock:
            raw_out = b"".join(chunks)
            text = self._decoder.decode(raw_out, final=eof) if raw_out or eof else ""
            rc = self._check_exit()
            closed_now = self._closed or (eof and rc is not None)
            if eof and rc is None:
                # Child may have just exited; give it a tiny moment to settle.
                try:
                    rc = self._proc.wait(timeout=0.05)
                    self._exit_code = rc
                    closed_now = True
                except subprocess.TimeoutExpired:
                    pass
            if closed_now and not self._closed:
                self._close_locked()

        return {
            "ok": True,
            "term_id": self.term_id,
            "output": scrub_secrets(text, use_cache_only=True) if text else "",
            "closed": closed_now,
            "exit_code": self._exit_code,
        }

    def _close_locked(self) -> None:
        self._closed = True
        if self._master_fd is not None:
            try:
                os.close(self._master_fd)
            except OSError:
                pass
            self._master_fd = None
        if self._proc.poll() is None:
            try:
                os.killpg(self._proc.pid, signal.SIGTERM)
            except OSError:
                try:
                    self._proc.terminate()
                except OSError:
                    pass
            try:
                self._exit_code = self._proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self._proc.pid, signal.SIGKILL)
                except OSError:
                    try:
                        self._proc.kill()
                    except OSError:
                        pass
                try:
                    self._exit_code = self._proc.wait(timeout=1.0)
                except Exception:
                    pass
        else:
            self._exit_code = self._proc.returncode

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._close_locked()

    def summary(self) -> dict[str, Any]:
        return {
            "term_id": self.term_id,
            "session": self.session_name,
            "endpoint": self.endpoint,
            "account": self.account,
            "cols": self.cols,
            "rows": self.rows,
            "alive": self.is_alive,
            "exit_code": self._exit_code,
        }


class TerminalPtyManager:
    """Manages interactive SSH PTY sessions for the embedded xterm.js dashboard tab."""

    def __init__(
        self,
        engine: Any,
        ssh_mgr: Any,
        *,
        argv_builder: Optional[Callable[[Any, str], list[str]]] = None,
    ) -> None:
        self._engine = engine
        self._ssh_mgr = ssh_mgr
        self._argv_builder = argv_builder
        self._lock = threading.RLock()
        self._sessions: dict[str, TerminalPtySession] = {}

    def _prune_stale(self) -> None:
        now = time.monotonic()
        stale_ids: list[str] = []
        with self._lock:
            for tid, sess in list(self._sessions.items()):
                if not sess.is_alive or (now - sess.last_activity) > IDLE_TTL_SECONDS:
                    stale_ids.append(tid)
            for tid in stale_ids:
                sess = self._sessions.pop(tid, None)
                if sess is not None:
                    sess.close()

    def open_terminal(
        self,
        *,
        session: str = "",
        account: str = "",
        cols: int = 100,
        rows: int = 28,
    ) -> dict[str, Any]:
        self._prune_stale()
        s, _ = self._engine.resolve_or_create_session(
            session=session, auto_create=False, account=account
        )
        with self._lock:
            # Reuse existing alive terminal on same endpoint if caller re-opens without closing
            for existing in self._sessions.values():
                if existing.endpoint == s.endpoint and existing.is_alive:
                    existing.resize(cols, rows)
                    return {"ok": True, "reused": True, **existing.summary()}
            if len(self._sessions) >= MAX_TERMINALS:
                oldest_id = min(
                    self._sessions.keys(), key=lambda k: self._sessions[k].last_activity
                )
                old = self._sessions.pop(oldest_id, None)
                if old is not None:
                    old.close()

        if self._argv_builder is not None:
            argv = self._argv_builder(s, account)
        else:
            argv = self._ssh_mgr.build_interactive_ssh_argv(s, account=account)

        tid = f"term-{uuid.uuid4().hex[:8]}"
        pty_sess = TerminalPtySession(
            term_id=tid,
            session_name=s.name,
            endpoint=s.endpoint,
            account=account,
            argv=argv,
            cols=cols,
            rows=rows,
        )
        with self._lock:
            self._sessions[tid] = pty_sess
        return {"ok": True, "reused": False, **pty_sess.summary()}

    def _get(self, term_id: str) -> TerminalPtySession:
        with self._lock:
            sess = self._sessions.get((term_id or "").strip())
            if sess is None:
                raise ValueError(f"未找到终端会话：{term_id}")
            return sess

    def write_terminal(self, term_id: str, data: str) -> dict[str, Any]:
        sess = self._get(term_id)
        written = sess.write(data)
        # Immediately read any fast local echo within 15ms so typing feels crisp.
        echo = sess.poll(wait_ms=15)
        return {
            "ok": True,
            "term_id": term_id,
            "written": written,
            "output": echo.get("output", ""),
            "closed": echo.get("closed", False),
            "exit_code": echo.get("exit_code"),
        }

    def poll_terminal(self, term_id: str, wait_ms: int = 350) -> dict[str, Any]:
        sess = self._get(term_id)
        res = sess.poll(wait_ms=wait_ms)
        if res.get("closed"):
            with self._lock:
                self._sessions.pop(term_id, None)
        return res

    def resize_terminal(self, term_id: str, cols: int, rows: int) -> dict[str, Any]:
        sess = self._get(term_id)
        sess.resize(cols, rows)
        return {"ok": True, "term_id": term_id, "cols": sess.cols, "rows": sess.rows}

    def close_terminal(self, term_id: str) -> dict[str, Any]:
        with self._lock:
            sess = self._sessions.pop((term_id or "").strip(), None)
        if sess is not None:
            sess.close()
            return {"ok": True, "term_id": term_id, "closed": True}
        return {"ok": True, "term_id": term_id, "closed": False}

    def close_for_endpoint(self, endpoint: str) -> None:
        ep = (endpoint or "").strip()
        if not ep:
            return
        with self._lock:
            matched = [tid for tid, s in self._sessions.items() if s.endpoint == ep]
            for tid in matched:
                s = self._sessions.pop(tid, None)
                if s is not None:
                    s.close()

    def list_terminals(self) -> list[dict[str, Any]]:
        self._prune_stale()
        with self._lock:
            return [s.summary() for s in self._sessions.values()]

    def shutdown_all(self) -> None:
        with self._lock:
            items = list(self._sessions.values())
            self._sessions.clear()
        for sess in items:
            sess.close()
