"""Zero-restart MCP Stdio Hot-Swap Supervisor for Antigravity-ColabHub (P1-3).

Sits transparently between the MCP host (Antigravity) and the child `server.py` process:
- Caches the host's `initialize` request and `notifications/initialized` handshake.
- Watches `<data_dir>/reload.trigger` (written by `updater.py` after SHA-256 verified hot
  updates or by `colab_daemon(action="reload")`) and also honors `SIGHUP`.
- Performs a ~150ms seamless child hot-swap:
    1. Pauses incoming client requests briefly while in-flight requests finish flushing.
    2. Terminates old `server.py` (detached daemon & OpenSSH ControlMaster stay alive!).
    3. Spawns fresh `server.py` running the updated code on disk.
    4. Replays cached `initialize` + `notifications/initialized` internally (swallowing
       the duplicate init reply so the host JSON-RPC stream stays strictly valid).
    5. Emits `notifications/tools/list_changed` & `notifications/resources/list_changed`
       and drains any queued requests — ZERO Antigravity restart required!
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
from pathlib import Path
from typing import Any, Optional

_SERVER_DIR = Path(__file__).resolve().parent
if str(_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(_SERVER_DIR))

from settings import DEFAULT_DATA_DIR  # noqa: E402

INTERNAL_INIT_ID = "__colabhub_supervisor_init__"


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
        self._stop_event = threading.Event()
        self._child: Optional[subprocess.Popen[str]] = None
        self._child_gen = 0

        self._cached_init_params: Optional[dict[str, Any]] = None
        self._cached_initialized_line: Optional[str] = None
        self._in_flight_ids: set[Any] = set()
        self._in_flight_drained = threading.Event()
        self._in_flight_drained.set()

        self._swapping = False
        self._pending_lines: list[str] = []
        self._last_trigger_sig = self._read_trigger_sig()
        self._init_reply_event = threading.Event()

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
            except OSError:
                self._stop_event.set()

    def _spawn_child(self) -> subprocess.Popen[str]:
        env = dict(os.environ)
        env["COLABHUB_SUPERVISED"] = "1"
        env["COLABHUB_DATA_DIR"] = str(self._data_dir)
        proc = subprocess.Popen(
            self._child_argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            text=True,
            bufsize=1,
            env=env,
        )
        with self._lock:
            self._child = proc
            self._child_gen += 1
            gen = self._child_gen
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
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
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
        assert proc.stdin is not None
        proc.stdin.write(line)
        proc.stdin.flush()

    def _replay_handshake(self, proc: subprocess.Popen[str]) -> bool:
        if self._cached_init_params is None:
            return True
        self._init_reply_event.clear()
        init_req = {
            "jsonrpc": "2.0",
            "id": INTERNAL_INIT_ID,
            "method": "initialize",
            "params": self._cached_init_params,
        }
        try:
            self._send_to_child(proc, json.dumps(init_req))
            if not self._init_reply_event.wait(timeout=8.0):
                sys.stderr.write("[colabhub-supervisor] Timed out waiting for child re-initialize\n")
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
        with self._lock:
            if self._swapping or self._stop_event.is_set():
                return
            self._swapping = True
            old_proc = self._child

        # Wait briefly for any in-flight RPC (e.g. install_update response) to finish sending
        self._in_flight_drained.wait(timeout=3.0)

        t0 = time.monotonic()
        sys.stderr.write(f"[colabhub-supervisor] Hot-swapping server child ({reason})...\n")
        self._terminate_child(old_proc)

        if self._stop_event.is_set():
            return

        new_proc = self._spawn_child()
        replayed = self._replay_handshake(new_proc)

        with self._lock:
            queued = list(self._pending_lines)
            self._pending_lines.clear()
            self._in_flight_ids.clear()
            self._in_flight_drained.set()
            self._swapping = False

        if replayed:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            sys.stderr.write(f"[colabhub-supervisor] Hot-swap complete in {elapsed_ms} ms\n")
            # Inform Antigravity that tool/resource definitions may have updated
            self._write_host(json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}))
            self._write_host(json.dumps({"jsonrpc": "2.0", "method": "notifications/resources/list_changed"}))

        for qline in queued:
            self._forward_host_line(qline)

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
                    self._write_host(line)
                    continue

                if isinstance(msg, dict) and msg.get("id") == INTERNAL_INIT_ID:
                    self._init_reply_event.set()
                    continue

                if isinstance(msg, dict) and "id" in msg and "method" not in msg:
                    with self._lock:
                        self._in_flight_ids.discard(msg["id"])
                        if not self._in_flight_ids:
                            self._in_flight_drained.set()

                self._write_host(stripped + "\n")
        except Exception:
            pass
        finally:
            # Unexpected child crash recovery (not an intentional hot-swap or shutdown)
            with self._lock:
                is_current = (self._child is proc and self._child_gen == gen)
                swapping = self._swapping
            if is_current and not swapping and not self._stop_event.is_set():
                sys.stderr.write("[colabhub-supervisor] Child exited unexpectedly; auto-restarting...\n")
                threading.Thread(
                    target=self.hot_swap, args=("crash_recovery",), daemon=True
                ).start()

    def _watch_reload_trigger(self) -> None:
        while not self._stop_event.is_set():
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

        with self._lock:
            if isinstance(msg, dict):
                method = msg.get("method")
                if method == "initialize":
                    self._cached_init_params = msg.get("params") or {}
                elif method == "notifications/initialized":
                    self._cached_initialized_line = stripped
                if "id" in msg and method is not None:
                    self._in_flight_ids.add(msg["id"])
                    self._in_flight_drained.clear()

            if self._swapping or self._child is None:
                self._pending_lines.append(stripped)
                return
            proc = self._child

        try:
            self._send_to_child(proc, stripped)
        except OSError:
            with self._lock:
                self._pending_lines.append(stripped)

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
        if hasattr(signal, "SIGHUP"):
            signal.signal(
                signal.SIGHUP,
                lambda _s, _f: threading.Thread(
                    target=self.hot_swap, args=("sighup",), daemon=True
                ).start(),
            )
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
