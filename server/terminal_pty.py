"""Interactive macOS PTY session manager for embedded xterm.js over ControlMaster SSH."""

from __future__ import annotations

import codecs
import errno
import fcntl
import logging
import os
import pty
import selectors
import signal
import struct
import subprocess
import termios
import threading
import time
import uuid
from typing import Any, Callable, Optional

from proxy_tunnel import build_child_proxy_env
from secrets_vault import get_scrub_candidates, warm_secrets_cache

logger = logging.getLogger("colabhub.terminal")

MAX_TERMINALS = 4
IDLE_TTL_SECONDS = 1800.0
REPLAY_BUFFER_CHARS = 8192
REAPER_INTERVAL_SECONDS = 30.0
_CARRY_MIN_PREFIX = 4
_CARRY_FLUSH_IDLE_SECONDS = 0.35


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    r = max(5, min(200, int(rows)))
    c = max(20, min(400, int(cols)))
    packed = struct.pack("HHHH", r, c, 0, 0)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, packed)


def _wait_fd(fd: int, event: int, timeout: float) -> bool:
    """Wait on a single file descriptor using kqueue-backed DefaultSelector (no 1024 FD cap)."""
    sel = selectors.DefaultSelector()
    try:
        sel.register(fd, event)
        return bool(sel.select(timeout=max(0.0, timeout)))
    except (OSError, ValueError):
        return False
    finally:
        try:
            sel.close()
        except Exception:
            pass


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
        self._read_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._fd_refs: int = 0
        self._close_requested: bool = False
        self._closed: bool = False
        self._pty_eof: bool = False
        self._exit_code: Optional[int] = None
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._history_buf: str = ""
        self._secret_carry: str = ""
        self._secret_carry_ts: float = 0.0
        self._scrub_tail: str = ""

        master_fd, slave_fd = pty.openpty()
        try:
            _set_winsize(slave_fd, self.rows, self.cols)
            os.set_blocking(master_fd, False)
            child_env = env_override if env_override is not None else build_child_proxy_env()
            child_env = dict(child_env)
            child_env["TERM"] = "xterm-256color"
            child_env["COLORTERM"] = "truecolor"
            child_env.setdefault("LANG", "en_US.UTF-8")

            def _child_setup() -> None:
                os.setsid()
                try:
                    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
                except OSError:
                    pass

            self._proc = subprocess.Popen(
                argv,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                env=child_env,
                preexec_fn=_child_setup,
                close_fds=True,
            )
        except Exception:
            try:
                os.close(master_fd)
            except OSError:
                pass
            raise
        finally:
            try:
                os.close(slave_fd)
            except OSError:
                pass
        self._master_fd: Optional[int] = master_fd

    def _acquire_fd_locked(self) -> Optional[int]:
        if self._closed or self._close_requested or self._master_fd is None:
            return None
        self._fd_refs += 1
        return self._master_fd

    def _release_fd(self) -> None:
        fd_to_close: Optional[int] = None
        with self._lock:
            self._fd_refs = max(0, self._fd_refs - 1)
            if self._close_requested and self._fd_refs == 0 and self._master_fd is not None:
                fd_to_close = self._master_fd
                self._master_fd = None
        if fd_to_close is not None:
            try:
                os.close(fd_to_close)
            except OSError:
                pass

    def _check_exit(self) -> Optional[int]:
        if self._exit_code is not None:
            return self._exit_code
        rc = self._proc.poll()
        if rc is not None:
            self._exit_code = rc
        return self._exit_code

    @property
    def is_alive(self) -> bool:
        with self._lock:
            return not self._closed and not self._close_requested and self._check_exit() is None

    def get_replay_output(self) -> str:
        with self._lock:
            return self._history_buf

    def _scrub_stream_chunk(self, text: str, *, flush: bool) -> str:
        """Scrub PTY stream output while preventing secret leaks split across adjacent read chunks.

        Must be called exclusively while holding `self._read_lock`.
        """
        raw = self._secret_carry + text
        self._secret_carry = ""
        if not raw:
            return ""

        candidates = get_scrub_candidates(use_cache_only=True)
        if not candidates:
            self._scrub_tail = (self._scrub_tail + raw)[-64:]
            return raw

        ordered = sorted(candidates.items(), key=lambda kv: len(kv[0]), reverse=True)
        max_lit_len = min(256, len(ordered[0][0]))

        # Catch secrets whose short prefix (< _CARRY_MIN_PREFIX) was emitted in the prior chunk.
        if self._scrub_tail:
            prev_len = len(self._scrub_tail)
            joined = self._scrub_tail + raw
            best_end = -1
            best_name = ""
            for lit, name in ordered:
                start_search = max(0, prev_len - len(lit) + 1)
                idx = joined.find(lit, start_search)
                if idx != -1 and idx < prev_len:
                    end_idx = idx + len(lit)
                    if end_idx > prev_len and end_idx > best_end:
                        best_end = end_idx
                        best_name = name
            if best_end > prev_len:
                raw = f"***[REDACTED:{best_name}]***" + raw[best_end - prev_len :]
                self._scrub_tail = ""

        scrubbed = raw
        for lit, name in ordered:
            if lit in scrubbed:
                scrubbed = scrubbed.replace(lit, f"***[REDACTED:{name}]***")

        # Hold back only when tail matches an actual >= 4-char prefix of a known secret (zero lag on normal typing).
        hold_len = 0
        if not flush and len(scrubbed) >= _CARRY_MIN_PREFIX:
            for lit, _name in ordered:
                max_k = min(len(lit) - 1, len(scrubbed))
                if max_k < _CARRY_MIN_PREFIX or max_k <= hold_len:
                    continue
                for k in range(max_k, max(_CARRY_MIN_PREFIX - 1, hold_len), -1):
                    if scrubbed.endswith(lit[:k]):
                        hold_len = k
                        break

        if hold_len > 0:
            self._secret_carry = scrubbed[-hold_len:]
            self._secret_carry_ts = time.monotonic()
            emit = scrubbed[:-hold_len]
            self._scrub_tail = ""
        else:
            emit = scrubbed
            self._scrub_tail = (self._scrub_tail + emit)[-max_lit_len:]
        return emit

    def write(self, data: str) -> int:
        if not data:
            return 0
        raw = data.encode("utf-8", errors="replace")
        with self._write_lock:
            with self._lock:
                fd = self._acquire_fd_locked()
                if fd is None:
                    raise RuntimeError("终端会话已关闭")
                self.last_activity = time.monotonic()
            try:
                total = 0
                deadline = time.monotonic() + 2.0
                while total < len(raw):
                    try:
                        n = os.write(fd, raw[total:])
                        if n <= 0:
                            break
                        total += n
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            break
                        _wait_fd(fd, selectors.EVENT_WRITE, 0.05)
                    except OSError as exc:
                        if exc.errno in (errno.EIO, errno.EBADF):
                            with self._lock:
                                self._check_exit()
                            raise RuntimeError("远端终端连接已断开") from exc
                        raise
                return total
            finally:
                self._release_fd()

    def resize(self, cols: int, rows: int) -> None:
        with self._lock:
            fd = self._acquire_fd_locked()
            if fd is None:
                return
            self.cols = max(20, min(400, int(cols)))
            self.rows = max(5, min(200, int(rows)))
            self.last_activity = time.monotonic()
            target_rows = self.rows
            target_cols = self.cols
        try:
            try:
                _set_winsize(fd, target_rows, target_cols)
            except OSError:
                pass
            try:
                if self._proc.poll() is None:
                    os.killpg(self._proc.pid, signal.SIGWINCH)
            except OSError:
                pass
        finally:
            self._release_fd()

    def poll(self, *, wait_ms: int = 350, max_bytes: int = 65536) -> dict[str, Any]:
        """Adaptive long-poll reading PTY output sequentially with refcounted FD safety."""
        wait_s = max(0.0, min(2.0, float(wait_ms) / 1000.0))

        with self._read_lock:
            with self._lock:
                fd = self._acquire_fd_locked()
                if fd is None:
                    flushed = self._scrub_stream_chunk("", flush=True)
                    if flushed:
                        self._history_buf = (self._history_buf + flushed)[-REPLAY_BUFFER_CHARS:]
                    return {
                        "ok": True,
                        "term_id": self.term_id,
                        "output": flushed,
                        "closed": True,
                        "exit_code": self._exit_code,
                    }
                self.last_activity = time.monotonic()

            chunks: list[bytes] = []
            total = 0
            just_hit_eof = False
            should_close = False

            try:
                effective_wait = wait_s
                if self._secret_carry:
                    carry_rem = max(
                        0.0,
                        _CARRY_FLUSH_IDLE_SECONDS - (time.monotonic() - self._secret_carry_ts),
                    )
                    effective_wait = min(effective_wait, carry_rem)

                if not self._pty_eof:
                    if _wait_fd(fd, selectors.EVENT_READ, effective_wait):
                        # Coalesce rapid frame writes (e.g. nvtop/htop redraws) for up to 10ms.
                        coalesce_end = time.monotonic() + 0.010
                        while total < max_bytes:
                            try:
                                data = os.read(fd, min(16384, max_bytes - total))
                                if not data:
                                    just_hit_eof = True
                                    break
                                chunks.append(data)
                                total += len(data)
                            except BlockingIOError:
                                rem = coalesce_end - time.monotonic()
                                if rem <= 0:
                                    break
                                if not _wait_fd(fd, selectors.EVENT_READ, rem):
                                    break
                            except OSError as exc:
                                if exc.errno in (errno.EIO, errno.EBADF):
                                    just_hit_eof = True
                                break

                    raw_out = b"".join(chunks)
                    if just_hit_eof:
                        self._pty_eof = True
                        text = self._decoder.decode(raw_out, final=True)
                    elif raw_out:
                        text = self._decoder.decode(raw_out, final=False)
                    else:
                        text = ""
                else:
                    # Master FD already hit EOF/EIO in a previous poll: never busy-spin on
                    # kqueue's immediately-readable EOF FD and never re-finalize self._decoder.
                    text = ""

                eof = self._pty_eof
                with self._lock:
                    rc = self._check_exit()
                    closed_now = self._closed or self._close_requested or (eof and rc is not None)

                if eof and rc is None:
                    # Child is still tearing down after closing PTY; wait cleanly with a bounded timeout.
                    child_wait = (
                        max(0.05, min(effective_wait, 0.25))
                        if (not just_hit_eof and wait_s > 0.0)
                        else 0.05
                    )
                    try:
                        rc = self._proc.wait(timeout=child_wait)
                        with self._lock:
                            self._exit_code = rc
                        closed_now = True
                    except subprocess.TimeoutExpired:
                        pass

                carry_expired = bool(
                    self._secret_carry
                    and not text
                    and (time.monotonic() - self._secret_carry_ts) >= _CARRY_FLUSH_IDLE_SECONDS
                )
                scrubbed_out = self._scrub_stream_chunk(
                    text, flush=(eof or closed_now or carry_expired)
                )

                with self._lock:
                    if scrubbed_out:
                        combined_hist = self._history_buf + scrubbed_out
                        if len(combined_hist) > REPLAY_BUFFER_CHARS:
                            combined_hist = combined_hist[-REPLAY_BUFFER_CHARS:]
                        self._history_buf = combined_hist
                    if closed_now and not self._close_requested:
                        should_close = True
                    exit_code = self._exit_code
            finally:
                self._release_fd()

            if should_close:
                self.close()
                with self._lock:
                    exit_code = self._exit_code

            return {
                "ok": True,
                "term_id": self.term_id,
                "output": scrubbed_out,
                "closed": closed_now,
                "exit_code": exit_code,
            }

    def close(self) -> None:
        fd_to_close: Optional[int] = None
        with self._lock:
            if self._close_requested:
                return
            self._closed = True
            self._close_requested = True
            if self._fd_refs == 0 and self._master_fd is not None:
                fd_to_close = self._master_fd
                self._master_fd = None

        # Terminate child process first so any active poll() wakes immediately via EOF/EIO.
        exit_rc: Optional[int] = None
        if self._proc.poll() is None:
            try:
                os.killpg(self._proc.pid, signal.SIGTERM)
            except OSError:
                try:
                    self._proc.terminate()
                except OSError:
                    pass
            try:
                exit_rc = self._proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self._proc.pid, signal.SIGKILL)
                except OSError:
                    try:
                        self._proc.kill()
                    except OSError:
                        pass
                try:
                    exit_rc = self._proc.wait(timeout=1.0)
                except Exception:
                    pass
        else:
            exit_rc = self._proc.returncode

        if exit_rc is not None:
            with self._lock:
                self._exit_code = exit_rc

        if fd_to_close is not None:
            try:
                os.close(fd_to_close)
            except OSError:
                pass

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
        self._endpoint_open_locks: dict[str, threading.Lock] = {}
        self._reaper_stop = threading.Event()
        self._reaper_thread = threading.Thread(
            target=self._reaper_loop,
            name="colabhub-pty-reaper",
            daemon=True,
        )
        self._reaper_thread.start()

    def _reaper_loop(self) -> None:
        while not self._reaper_stop.wait(REAPER_INTERVAL_SECONDS):
            try:
                self._prune_stale()
            except Exception:
                pass

    def _get_endpoint_open_lock(self, endpoint: str) -> threading.Lock:
        with self._lock:
            if len(self._endpoint_open_locks) > 128:
                stale = [
                    k
                    for k, lk in self._endpoint_open_locks.items()
                    if k != endpoint and not lk.locked()
                ]
                for k in stale[: len(stale) // 2 + 1]:
                    self._endpoint_open_locks.pop(k, None)
            lock = self._endpoint_open_locks.get(endpoint)
            if lock is None:
                lock = threading.Lock()
                self._endpoint_open_locks[endpoint] = lock
            return lock

    def _prune_stale(self) -> None:
        now = time.monotonic()
        to_close: list[TerminalPtySession] = []
        with self._lock:
            for tid, sess in list(self._sessions.items()):
                if not sess.is_alive or (now - sess.last_activity) > IDLE_TTL_SECONDS:
                    popped = self._sessions.pop(tid, None)
                    if popped is not None:
                        to_close.append(popped)
        for sess in to_close:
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
        warm_secrets_cache()
        s, _ = self._engine.resolve_or_create_session(
            session=session, auto_create=False, account=account
        )
        with self._get_endpoint_open_lock(s.endpoint):
            with self._lock:
                # Reuse existing alive terminal on same endpoint if caller re-opens without closing
                for existing in self._sessions.values():
                    if existing.endpoint == s.endpoint and existing.is_alive:
                        existing.resize(cols, rows)
                        return {
                            "ok": True,
                            "reused": True,
                            "replay_output": existing.get_replay_output(),
                            **existing.summary(),
                        }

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

            evicted: Optional[TerminalPtySession] = None
            duplicate_reused: Optional[TerminalPtySession] = None
            with self._lock:
                for existing in self._sessions.values():
                    if existing.endpoint == s.endpoint and existing.is_alive:
                        duplicate_reused = existing
                        break
                if duplicate_reused is None:
                    while len(self._sessions) >= MAX_TERMINALS:
                        oldest_id = min(
                            self._sessions.keys(), key=lambda k: self._sessions[k].last_activity
                        )
                        evicted = self._sessions.pop(oldest_id, None)
                        if evicted is not None:
                            break
                    self._sessions[tid] = pty_sess

            if duplicate_reused is not None:
                pty_sess.close()
                duplicate_reused.resize(cols, rows)
                return {
                    "ok": True,
                    "reused": True,
                    "replay_output": duplicate_reused.get_replay_output(),
                    **duplicate_reused.summary(),
                }
            if evicted is not None:
                evicted.close()
            return {"ok": True, "reused": False, **pty_sess.summary()}

    def _get(self, term_id: str) -> TerminalPtySession:
        with self._lock:
            sess = self._sessions.get((term_id or "").strip())
            if sess is None:
                raise ValueError(f"未找到终端会话：{term_id}")
            return sess

    def write_terminal(
        self, term_id: str, data: str, *, read_echo: bool = False
    ) -> dict[str, Any]:
        sess = self._get(term_id)
        written = sess.write(data)
        if read_echo:
            echo = sess.poll(wait_ms=15)
            closed = bool(echo.get("closed", False))
            if closed:
                with self._lock:
                    self._sessions.pop(term_id, None)
            return {
                "ok": True,
                "term_id": term_id,
                "written": written,
                "output": echo.get("output", ""),
                "closed": closed,
                "exit_code": echo.get("exit_code"),
            }
        closed = not sess.is_alive
        if closed:
            with self._lock:
                self._sessions.pop(term_id, None)
        return {
            "ok": True,
            "term_id": term_id,
            "written": written,
            "output": "",
            "closed": closed,
            "exit_code": sess._exit_code,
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
        to_close: list[TerminalPtySession] = []
        with self._lock:
            matched = [tid for tid, s in self._sessions.items() if s.endpoint == ep]
            for tid in matched:
                s = self._sessions.pop(tid, None)
                if s is not None:
                    to_close.append(s)
        for s in to_close:
            s.close()

    def list_terminals(self) -> list[dict[str, Any]]:
        self._prune_stale()
        with self._lock:
            return [s.summary() for s in self._sessions.values()]

    def shutdown_all(self) -> None:
        self._reaper_stop.set()
        if self._reaper_thread.is_alive():
            self._reaper_thread.join(timeout=1.0)
        with self._lock:
            items = list(self._sessions.values())
            self._sessions.clear()
        for sess in items:
            sess.close()
