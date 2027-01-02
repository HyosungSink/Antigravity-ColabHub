"""Zero-restart MCP Stdio Hot-Swap Supervisor for Antigravity-ColabHub (P1-3).

Sits transparently between the MCP host (Antigravity) and the child `server.py` process:
- Forces UTF-8 stdio encoding on all platforms (including Windows without PYTHONUTF8).
- Caches the host's `initialize` request and `notifications/initialized` handshake.
- Watches `<data_dir>/reload.trigger` (written by `updater.py` / `colab_daemon(action="reload")`)
  and also honors `SIGHUP` (signal-safe via threading.Event).
- Performs a ~150ms seamless child hot-swap with strict FIFO ordering, locked child stdin writes,
  JSON-RPC error synthesis for any timed-out in-flight IDs, and bounded crash-recovery backoff.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Optional

_SERVER_DIR = Path(__file__).resolve().parent
if str(_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(_SERVER_DIR))

from settings import DEFAULT_DATA_DIR  # noqa: E402

INTERNAL_INIT_ID = "__colabhub_supervisor_init__"
MAX_CRASH_BURST = 5
CRASH_WINDOW_SEC = 60.0


class StdioHotSwapSupervisor:
    """Proxies MCP JSON-RPC stdio and hot-swaps the child server process seamlessly."""

    def __init__(
        self,
        child_argv: list[str],
        *,
        data_dir: Path,
        poll_interval_sec: float = 0.2,
    ) -> None:
        self._child_argv = list(child_argv)
        self._data_dir = Path(data_dir)
        self._trigger_path = self._data_dir / "reload.trigger"
        self._poll_interval = max(0.05, float(poll_interval_sec))

        self._lock = threading.RLock()
        self._stdout_lock = threading.Lock()
        self._stdin_write_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._sighup_event = threading.Event()
        self._reload_again_event = threading.Event()
        self._child: Optional[subprocess.Popen[str]] = None
        self._child_gen = 0

        self._cached_init_params: Optional[dict[str, Any]] = None
        self._cached_initialized_line: Optional[str] = None
        self._in_flight_ids: set[Any] = set()
        self._in_flight_drained = threading.Event()
        self._in_flight_drained.set()

        self._swapping = False
        self._crash_paused = False
        self._child_reader_exited = False
        self._child_recovery_gen = -1
        self._pending_lines: list[str] = []
        self._last_trigger_sig = self._read_trigger_sig()
        self._init_reply_event = threading.Event()
        self._init_reply_ok = False
        self._crash_timestamps: deque[float] = deque(maxlen=MAX_CRASH_BURST + 2)

    def _read_trigger_sig(self) -> str:
        try:
            if not self._trigger_path.is_file():
                return ""
            st = self._trigger_path.stat()
            return f"{st.st_mtime_ns}:{st.st_size}:{self._trigger_path.read_text(encoding='utf-8')[:120]}"
        except OSError:
            return ""

    def _write_host(self, line: str) -> None:
        if not line.endswith("\n"):
            line += "\n"
        with self._stdout_lock:
            try:
                sys.stdout.write(line)
                sys.stdout.flush()
            except (OSError, ValueError):
                self._stop_event.set()

    def _synthesize_reload_errors(self, ids: list[Any], message: str) -> None:
        for req_id in ids:
            payload = {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32001, "message": message},
            }
            self._write_host(json.dumps(payload, ensure_ascii=False))

    def _spawn_child(self) -> Optional[subprocess.Popen[str]]:
        if self._stop_event.is_set():
            return None
        env = dict(os.environ)
        env["COLABHUB_SUPERVISED"] = "1"
        env["COLABHUB_DATA_DIR"] = str(self._data_dir)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.Popen(
            self._child_argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
        aborted = False
        gen = 0
        with self._lock:
            if self._stop_event.is_set():
                self._child = None
                aborted = True
            else:
                self._child = proc
                self._child_gen += 1
                self._child_reader_exited = False
                self._crash_paused = False
                gen = self._child_gen
        if aborted:
            self._terminate_child(proc)
            return None
        threading.Thread(
            target=self._child_stdout_reader,
            args=(proc, gen),
            name=f"colabhub-sup-out-{gen}",
            daemon=True,
        ).start()
        return proc

    def _terminate_child(self, proc: Optional[subprocess.Popen[str]]) -> None:
        if proc is None:
            return
        with self._stdin_write_lock:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except (OSError, ValueError):
                pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.5)
                except Exception:
                    pass

    def _send_to_child(self, proc: subprocess.Popen[str], line: str) -> None:
        if not line.endswith("\n"):
            line += "\n"
        with self._stdin_write_lock:
            if proc.stdin is None or proc.stdin.closed:
                raise BrokenPipeError("Child stdin closed")
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
            except ValueError as exc:
                raise BrokenPipeError(f"Child stdin closed: {exc}") from exc
            except OSError as exc:
                raise BrokenPipeError(f"Child stdin unavailable: {exc}") from exc

    def _replay_handshake(self, proc: subprocess.Popen[str]) -> bool:
        if self._cached_init_params is None:
            return True
        with self._lock:
            if self._child is proc and self._child_reader_exited:
                return False
            self._init_reply_ok = False
            self._init_reply_event.clear()
        init_req = {
            "jsonrpc": "2.0",
            "id": INTERNAL_INIT_ID,
            "method": "initialize",
            "params": self._cached_init_params,
        }
        try:
            self._send_to_child(proc, json.dumps(init_req, ensure_ascii=False))
            if not self._init_reply_event.wait(timeout=8.0):
                sys.stderr.write("[colabhub-supervisor] Timed out waiting for child re-initialize\n")
                return False
            if not self._init_reply_ok:
                sys.stderr.write("[colabhub-supervisor] Child failed or exited during re-initialize\n")
                return False
            notif_line = (
                self._cached_initialized_line
                or json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
            )
            self._send_to_child(proc, notif_line)
            return True
        except Exception as exc:
            sys.stderr.write(f"[colabhub-supervisor] Handshake replay failed: {exc}\n")
            return False

    def hot_swap(self, reason: str = "trigger") -> None:
        """Seamlessly restart child server process without interrupting host stdio."""
        burst_tripped = False
        burst_old_proc: Optional[subprocess.Popen[str]] = None
        burst_dropped_ids: list[Any] = []
        burst_queued: list[str] = []
        with self._lock:
            if self._stop_event.is_set():
                return
            if self._swapping:
                if reason in ("reload_trigger", "sighup"):
                    self._reload_again_event.set()
                return
            if reason == "crash_recovery":
                now = time.monotonic()
                while self._crash_timestamps and (now - self._crash_timestamps[0]) > CRASH_WINDOW_SEC:
                    self._crash_timestamps.popleft()
                if len(self._crash_timestamps) >= MAX_CRASH_BURST:
                    sys.stderr.write(
                        f"[colabhub-supervisor] Too many crashes ({MAX_CRASH_BURST} within {int(CRASH_WINDOW_SEC)}s); pausing auto-restart\n"
                    )
                    self._crash_paused = True
                    burst_old_proc = self._child
                    self._child = None
                    self._child_gen += 1
                    burst_dropped_ids = list(self._in_flight_ids)
                    self._in_flight_ids.clear()
                    self._in_flight_drained.set()
                    burst_queued = list(self._pending_lines)
                    self._pending_lines.clear()
                    burst_tripped = True
                else:
                    self._crash_timestamps.append(now)
                    backoff = min(5.0, 0.25 * (2 ** (len(self._crash_timestamps) - 1)))
            else:
                self._crash_paused = False
                self._crash_timestamps.clear()
                backoff = 0.0
            if not burst_tripped:
                self._swapping = True
                old_proc = self._child

        if burst_tripped:
            self._terminate_child(burst_old_proc)
            err_ids: list[Any] = []
            for req_id in [*burst_dropped_ids, *self._extract_request_ids(burst_queued)]:
                if req_id not in err_ids:
                    err_ids.append(req_id)
            if err_ids:
                self._synthesize_reload_errors(
                    err_ids,
                    "ColabHub server crashed repeatedly; auto-restart paused. Please check logs and reload.",
                )
            return

        if backoff > 0 and self._stop_event.wait(backoff):
            with self._lock:
                self._swapping = False
            return

        new_proc: Optional[subprocess.Popen[str]] = None
        replayed = False
        dropped_ids: list[Any] = []
        queued: list[str] = []
        need_crash_recovery = False
        t0 = time.monotonic()

        try:
            with self._lock:
                reader_exited = self._child_reader_exited
            child_alive = (
                old_proc is not None
                and old_proc.poll() is None
                and not reader_exited
            )
            if child_alive:
                # Wait briefly for any in-flight RPC (e.g. install_update response) to finish sending.
                self._in_flight_drained.wait(timeout=3.0)

            with self._lock:
                dropped_ids = list(self._in_flight_ids)
                self._in_flight_ids.clear()
                self._in_flight_drained.set()
                # Detach old child and bump generation BEFORE terminating or synthesizing errors
                # so _child_stdout_reader cannot forward a late real response for any dropped_id.
                if self._child is old_proc:
                    self._child = None
                self._child_gen += 1
                self._child_reader_exited = False

            sys.stderr.write(f"[colabhub-supervisor] Hot-swapping server child ({reason})...\n")
            self._terminate_child(old_proc)

            if dropped_ids:
                self._synthesize_reload_errors(
                    dropped_ids,
                    "ColabHub server reloaded before in-flight request completed; please retry.",
                )

            if self._stop_event.is_set():
                return

            new_proc = self._spawn_child()
            if new_proc is None:
                return
            with self._lock:
                has_queued_init = self._pending_has_leading_initialize(self._pending_lines)
            if has_queued_init:
                # Real host initialize is already queued in FIFO order; skip synthetic replay to avoid double initialize.
                replayed = True
            else:
                replayed = self._replay_handshake(new_proc)

            if not replayed or new_proc.poll() is not None:
                self._terminate_child(new_proc)
                with self._lock:
                    if self._child is new_proc:
                        self._child = None
                    queued = list(self._pending_lines)
                    self._pending_lines.clear()
                pending_ids = self._extract_request_ids(queued)
                if pending_ids:
                    self._synthesize_reload_errors(
                        pending_ids,
                        "ColabHub server failed to restart cleanly during hot-swap.",
                    )
                return

            if replayed and not has_queued_init:
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                sys.stderr.write(f"[colabhub-supervisor] Hot-swap complete in {elapsed_ms} ms\n")
                self._write_host(json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}))
                self._write_host(json.dumps({"jsonrpc": "2.0", "method": "notifications/resources/list_changed"}))

            # Drain queued requests strictly in FIFO order BEFORE flipping _swapping=False
            # so concurrent host lines cannot overtake queued lines.
            while True:
                with self._lock:
                    if not self._pending_lines:
                        self._swapping = False
                        if (
                            self._child is new_proc
                            and not self._stop_event.is_set()
                            and self._child_recovery_gen != self._child_gen
                            and (self._child_reader_exited or new_proc.poll() is not None)
                        ):
                            self._child_recovery_gen = self._child_gen
                            need_crash_recovery = True
                        break
                    batch = list(self._pending_lines)
                    self._pending_lines.clear()
                for qline in batch:
                    self._dispatch_to_child_locked_ids(new_proc, qline)
        except Exception as exc:
            sys.stderr.write(f"[colabhub-supervisor] Hot-swap error: {exc}\n")
        finally:
            with self._lock:
                was_swapping = self._swapping
                self._swapping = False
                if (
                    was_swapping
                    and new_proc is not None
                    and self._child is new_proc
                    and not self._stop_event.is_set()
                    and self._child_recovery_gen != self._child_gen
                    and (self._child_reader_exited or new_proc.poll() is not None)
                ):
                    self._child_recovery_gen = self._child_gen
                    need_crash_recovery = True

        if self._reload_again_event.is_set() and not self._stop_event.is_set():
            self._reload_again_event.clear()
            threading.Thread(
                target=self.hot_swap, args=("reload_trigger_queued",), daemon=True
            ).start()
        elif need_crash_recovery and not self._stop_event.is_set():
            sys.stderr.write(
                "[colabhub-supervisor] New child exited during hot-swap drain; auto-restarting...\n"
            )
            threading.Thread(
                target=self.hot_swap, args=("crash_recovery",), daemon=True
            ).start()

    @staticmethod
    def _pending_has_leading_initialize(lines: list[str]) -> bool:
        """Return True if queued host lines contain an `initialize` RPC before any other request."""
        for raw in lines:
            try:
                m = json.loads(raw)
            except ValueError:
                return False
            if not isinstance(m, dict):
                return False
            method = m.get("method")
            if method == "initialize":
                return True
            if "id" in m and method is not None:
                return False
        return False

    @staticmethod
    def _extract_request_ids(lines: list[str]) -> list[Any]:
        ids: list[Any] = []
        for raw in lines:
            try:
                m = json.loads(raw)
                if isinstance(m, dict) and "id" in m and m.get("method") is not None:
                    ids.append(m["id"])
            except ValueError:
                pass
        return ids

    def _dispatch_to_child_locked_ids(self, proc: subprocess.Popen[str], stripped: str) -> None:
        try:
            msg = json.loads(stripped)
        except ValueError:
            msg = None
        req_id = (
            msg["id"]
            if isinstance(msg, dict) and "id" in msg and msg.get("method") is not None
            else None
        )
        if req_id is not None:
            with self._lock:
                self._in_flight_ids.add(req_id)
                self._in_flight_drained.clear()
        try:
            self._send_to_child(proc, stripped)
        except (OSError, ValueError):
            if req_id is not None:
                with self._lock:
                    self._in_flight_ids.discard(req_id)
                    if not self._in_flight_ids:
                        self._in_flight_drained.set()
                self._synthesize_reload_errors(
                    [req_id], "ColabHub server child pipe unavailable; please retry."
                )

    def _child_stdout_reader(self, proc: subprocess.Popen[str], gen: int) -> None:
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                if not line:
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    msg = json.loads(stripped)
                except ValueError:
                    with self._lock:
                        is_current = self._child is proc and self._child_gen == gen
                    if is_current:
                        try:
                            sys.stderr.write(
                                f"[colabhub-supervisor] Non-JSON child stdout diverted: {stripped[:300]}\n"
                            )
                            sys.stderr.flush()
                        except OSError:
                            pass
                    continue

                if isinstance(msg, dict) and msg.get("id") == INTERNAL_INIT_ID:
                    with self._lock:
                        if self._child is proc and self._child_gen == gen:
                            self._init_reply_ok = "error" not in msg
                            self._init_reply_event.set()
                    continue

                if isinstance(msg, dict) and "id" in msg and "method" not in msg:
                    with self._lock:
                        is_current = self._child is proc and self._child_gen == gen
                        if is_current:
                            self._in_flight_ids.discard(msg["id"])
                            if not self._in_flight_ids:
                                self._in_flight_drained.set()
                    if not is_current:
                        continue
                else:
                    with self._lock:
                        is_current = self._child is proc and self._child_gen == gen
                    if not is_current:
                        continue

                self._write_host(stripped + "\n")
        except Exception as exc:
            sys.stderr.write(f"[colabhub-supervisor] Child stdout reader error: {exc}\n")
        finally:
            try:
                if proc.stdout and not proc.stdout.closed:
                    proc.stdout.close()
            except OSError:
                pass
            should_recover = False
            with self._lock:
                is_current = self._child is proc and self._child_gen == gen
                swapping = self._swapping
                if is_current:
                    self._child_reader_exited = True
                    # Wake up any _replay_handshake waiting on the current child that crashed before answering.
                    if not self._init_reply_event.is_set():
                        self._init_reply_ok = False
                        self._init_reply_event.set()
                    if (
                        not swapping
                        and not self._stop_event.is_set()
                        and self._child_recovery_gen != gen
                    ):
                        self._child_recovery_gen = gen
                        should_recover = True
            if should_recover:
                sys.stderr.write("[colabhub-supervisor] Child exited unexpectedly; auto-restarting...\n")
                threading.Thread(
                    target=self.hot_swap, args=("crash_recovery",), daemon=True
                ).start()

    def _watch_reload_trigger(self) -> None:
        while not self._stop_event.is_set():
            if self._sighup_event.is_set():
                self._sighup_event.clear()
                self.hot_swap(reason="sighup")
            sig = self._read_trigger_sig()
            if sig and sig != self._last_trigger_sig:
                self._last_trigger_sig = sig
                self.hot_swap(reason="reload_trigger")
            self._stop_event.wait(self._poll_interval)

    def _forward_host_line(self, line: str) -> None:
        stripped = line.strip()
        if not stripped:
            return
        try:
            msg = json.loads(stripped)
        except ValueError:
            msg = None

        proc: Optional[subprocess.Popen[str]] = None
        proc_gen = 0
        crash_paused_drop = False
        with self._lock:
            if isinstance(msg, dict):
                method = msg.get("method")
                if method == "initialize":
                    self._cached_init_params = msg.get("params") or {}
                elif method == "notifications/initialized":
                    self._cached_initialized_line = stripped

            req_id = (
                msg["id"]
                if isinstance(msg, dict) and "id" in msg and msg.get("method") is not None
                else None
            )

            if self._crash_paused and not self._swapping and self._child is None:
                crash_paused_drop = True
            elif self._swapping or self._child is None:
                self._pending_lines.append(stripped)
                should_recover = (not self._swapping and self._child is None and not self._stop_event.is_set())
                if should_recover:
                    threading.Thread(
                        target=self.hot_swap, args=("crash_recovery",), daemon=True
                    ).start()
                return
            else:
                proc = self._child
                proc_gen = self._child_gen
                if req_id is not None:
                    self._in_flight_ids.add(req_id)
                    self._in_flight_drained.clear()

        if crash_paused_drop:
            if req_id is not None:
                self._synthesize_reload_errors(
                    [req_id],
                    "ColabHub server auto-restart is paused after repeated crashes; please check logs and reload.",
                )
            return
        assert proc is not None

        try:
            self._send_to_child(proc, stripped)
        except (OSError, ValueError):
            paused_now = False
            still_same_child = False
            with self._lock:
                still_same_child = self._child is proc and self._child_gen == proc_gen
                if still_same_child:
                    if req_id is not None:
                        self._in_flight_ids.discard(req_id)
                        if not self._in_flight_ids:
                            self._in_flight_drained.set()
                    paused_now = self._crash_paused
                    if not paused_now:
                        self._pending_lines.append(stripped)
            if not still_same_child:
                return
            if paused_now:
                if req_id is not None:
                    self._synthesize_reload_errors(
                        [req_id],
                        "ColabHub server auto-restart is paused after repeated crashes; please check logs and reload.",
                    )
            elif not self._stop_event.is_set():
                threading.Thread(
                    target=self.hot_swap, args=("crash_recovery",), daemon=True
                ).start()

    def _host_stdin_reader(self) -> None:
        try:
            for line in sys.stdin:
                if self._stop_event.is_set():
                    break
                self._forward_host_line(line)
        except Exception:
            pass
        finally:
            self._stop_event.set()

    def run(self) -> int:
        # Ensure UTF-8 stdio on Windows regardless of system ANSI locale.
        for stream in (sys.stdin, sys.stdout):
            reconf = getattr(stream, "reconfigure", None)
            if callable(reconf):
                try:
                    reconf(encoding="utf-8", errors="replace")
                except Exception:
                    pass

        if hasattr(signal, "SIGHUP"):
            signal.signal(signal.SIGHUP, lambda _s, _f: self._sighup_event.set())
        signal.signal(signal.SIGTERM, lambda _s, _f: self._stop_event.set())
        signal.signal(signal.SIGINT, lambda _s, _f: self._stop_event.set())

        self._spawn_child()
        threading.Thread(
            target=self._watch_reload_trigger, name="colabhub-sup-watch", daemon=True
        ).start()
        threading.Thread(
            target=self._host_stdin_reader, name="colabhub-sup-in", daemon=True
        ).start()

        try:
            while not self._stop_event.is_set():
                self._stop_event.wait(0.2)
        except KeyboardInterrupt:
            pass
        finally:
            self._stop_event.set()
            with self._lock:
                proc = self._child
                self._child = None
            self._terminate_child(proc)
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--data-dir", dest="data_dir", default=None)
    parser.add_argument("--target-script", dest="target_script", default=None)
    args, unknown = parser.parse_known_args()

    data_dir = Path(args.data_dir or os.environ.get("COLABHUB_DATA_DIR") or DEFAULT_DATA_DIR)
    target = Path(args.target_script) if args.target_script else (_SERVER_DIR / "server.py")
    child_argv = [sys.executable, str(target.resolve()), "--data-dir", str(data_dir), *unknown]

    sup = StdioHotSwapSupervisor(child_argv, data_dir=data_dir)
    return sup.run()


if __name__ == "__main__":
    raise SystemExit(main())
