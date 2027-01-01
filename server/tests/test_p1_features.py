"""Comprehensive tests for P1 items 1-5 (excluding multi-account & HF features):
- P1-1: OS Keychain Secrets Vault, silent memory injection, and output/log secret scrubbing
- P1-2: Persistent CU Ledger with dual-rail accounting & active vs. idle breakdown
- P1-3: Detached standalone daemon auto-exit & real subprocess MCP Stdio Hot-Swap Supervisor
- P1-4: Single-account Proxy Failover Pool with circuit-breaking cooldown
- P1-5: Keep Plan local Mac pull-back, Drive FUSE in-place self-healing & CPU Watchdog fallback
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cu_ledger import CuLedgerManager
from drive_mount import DriveMountManager
from proxy_tunnel import (
    _pipe_sockets,
    clear_proxy_circuit_breakers,
    dial_via_proxy,
    get_unhealthy_proxies,
    order_proxy_candidates,
)
from secrets_vault import (
    delete_secret,
    get_enabled_secrets,
    get_vault_status,
    invalidate_secrets_cache,
    merge_vault_env,
    scrub_secrets,
    set_secret,
    toggle_secret,
)
from settings import set_data_dir, settings_path
from watchdog import VM_WATCHDOG_SCRIPT, WatchdogManager


# ==================== P1-1: Keychain Secrets Vault & Scrubbing ====================


def test_secrets_vault_keyring_isolation_and_scrubbing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_data_dir(tmp_path)
    invalidate_secrets_cache()

    fake_keyring: dict[tuple[str, str], str] = {}
    import keyring as kr_mod

    monkeypatch.setattr(kr_mod, "set_password", lambda svc, k, v: fake_keyring.__setitem__((svc, k), v))
    monkeypatch.setattr(kr_mod, "get_password", lambda svc, k: fake_keyring.get((svc, k)))
    monkeypatch.setattr(kr_mod, "delete_password", lambda svc, k: fake_keyring.pop((svc, k), None))

    # Reserved system env names must be blocked
    with pytest.raises(ValueError):
        set_secret("HTTPS_PROXY", "http://127.0.0.1:7897")

    res = set_secret("WANDB_API_KEY", "wandb_secret_token_987654321", note="Weights & Biases")
    assert res["ok"] is True
    assert "987654321" not in res["masked"]
    assert res["masked"].endswith("4321")

    # Plaintext value MUST NEVER appear in settings.json or get_vault_status()
    raw_settings = settings_path().read_text(encoding="utf-8")
    assert "wandb_secret_token_987654321" not in raw_settings
    vault_json = json.dumps(get_vault_status())
    assert "wandb_secret_token_987654321" not in vault_json

    # Silent memory injection & explicit override
    merged = merge_vault_env({"CUSTOM_FLAG": "1"})
    assert merged == {"WANDB_API_KEY": "wandb_secret_token_987654321", "CUSTOM_FLAG": "1"}
    overridden = merge_vault_env({"WANDB_API_KEY": "explicit_override"})
    assert overridden == {"WANDB_API_KEY": "explicit_override"}

    # Output scrubbing masks secret completely
    scrubbed = scrub_secrets("Auth failed with key=wandb_secret_token_987654321 in trace")
    assert "wandb_secret_token_987654321" not in scrubbed
    assert "***[REDACTED:WANDB_API_KEY]***" in scrubbed

    # Toggle off removes secret from injection & scrubbing
    toggle_secret("WANDB_API_KEY", False)
    assert get_enabled_secrets() == {}

    delete_secret("WANDB_API_KEY")
    assert get_vault_status()["count"] == 0
    invalidate_secrets_cache()


# ==================== P1-2: Persistent CU Ledger ====================


def test_cu_ledger_dual_rail_active_idle_and_trends(tmp_path: Path) -> None:
    set_data_dir(tmp_path)
    ledger = CuLedgerManager()
    t0 = 1_800_000_000.0

    # 1. Start runtime with 100 CU balance, active busy compute for 30 min
    a_busy = [{"endpoint": "m-s-led1", "name": "train-l4", "hardware": "L4", "shape": "Standard", "kernel_status": "busy", "rate_hourly": 2.0, "specs": {"gpu_util_pct": 85}}]
    ledger.record_heartbeat(a_busy, {"balance": 100.0, "rate_hourly": 2.0}, account_id="u@example.com", now_ts=t0)
    ledger.record_heartbeat(a_busy, {"balance": 99.0, "rate_hourly": 2.0}, account_id="u@example.com", now_ts=t0 + 1800)

    # 2. Idle for 30 min (0% GPU util, kernel idle)
    a_idle = [{"endpoint": "m-s-led1", "name": "train-l4", "hardware": "L4", "shape": "Standard", "kernel_status": "idle", "rate_hourly": 2.0, "specs": {"gpu_util_pct": 0}}]
    ledger.record_heartbeat(a_idle, {"balance": 97.6, "rate_hourly": 2.0}, account_id="u@example.com", now_ts=t0 + 3600)

    # 3. Close manually -> dual-rail sees actual drop 2.4 CU > estimated 2.0 CU -> reconciles to 2.4 CU, 50/50 active/idle split
    closed = ledger.close_runtime("m-s-led1", stop_reason="manual", balance_val=97.6, now_ts=t0 + 3600)
    assert closed is not None
    assert closed["spent_cu"] == pytest.approx(2.4, abs=0.01)
    assert closed["active_cu"] == pytest.approx(1.2, abs=0.02)
    assert closed["idle_cu"] == pytest.approx(1.2, abs=0.02)
    assert closed["stop_reason"] == "manual"

    summary = ledger.get_summary(days=14, account_id="u@example.com", now_ts=t0 + 3660)
    assert summary["today_cu"] == pytest.approx(2.4, abs=0.02)
    assert summary["days_7_cu"] == pytest.approx(2.4, abs=0.02)
    assert summary["days_30_cu"] == pytest.approx(2.4, abs=0.02)
    assert summary["idle_pct"] == pytest.approx(50.0, abs=1.0)
    assert len(summary["daily_trend"]) == 14
    assert summary["total_sessions"] == 1


# ==================== P1-3: Detached Daemon & Zero-Restart MCP Supervisor ====================


def test_detached_daemon_dry_run_auto_exits_when_idle(tmp_path: Path) -> None:
    server_dir = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [
            sys.executable,
            str(server_dir / "daemon.py"),
            "--data-dir",
            str(tmp_path),
            "--interval",
            "1",
            "--max-empty-sweeps",
            "1",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0
    st = json.loads((tmp_path / "daemon_status.json").read_text(encoding="utf-8"))
    assert st["running"] is False
    assert st["sweeps"] == 1
    assert st["exit_reason"] == "auto_exit_idle_1_sweeps"
    assert not (tmp_path / "daemon.pid").exists()


def test_stdio_supervisor_zero_restart_hot_swap(tmp_path: Path) -> None:
    server_dir = Path(__file__).resolve().parent.parent
    fake_worker = tmp_path / "fake_mcp_worker.py"
    fake_worker.write_text(
        """\
import json, os, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "fake", "version": "1"}}}) + "\\n")
        sys.stdout.flush()
    elif method == "tools/call":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"pid": os.getpid(), "supervised": os.environ.get("COLABHUB_SUPERVISED")}}) + "\\n")
        sys.stdout.flush()
""",
        encoding="utf-8",
    )

    sup = subprocess.Popen(
        [
            sys.executable,
            str(server_dir / "supervisor.py"),
            "--data-dir",
            str(tmp_path),
            "--target-script",
            str(fake_worker),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    try:
        assert sup.stdin and sup.stdout
        sup.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}}}) + "\n")
        sup.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        sup.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_pid"}}) + "\n")
        sup.stdin.flush()

        r1 = json.loads(sup.stdout.readline())
        r2 = json.loads(sup.stdout.readline())
        assert r1["id"] == 1
        pid1 = r2["result"]["pid"]
        assert r2["result"]["supervised"] == "1"

        # Trigger zero-restart hot swap via sentinel file!
        (tmp_path / "reload.trigger").write_text(json.dumps({"nonce": time.time_ns()}), encoding="utf-8")

        # Wait for supervisor's tools/list_changed & resources/list_changed notifications
        notifs = []
        deadline = time.monotonic() + 8.0
        while len(notifs) < 2 and time.monotonic() < deadline:
            ln = sup.stdout.readline()
            if ln:
                obj = json.loads(ln)
                if "method" in obj:
                    notifs.append(obj["method"])
        assert "notifications/tools/list_changed" in notifs
        assert "notifications/resources/list_changed" in notifs

        # Call tool again over the EXACT SAME stdio pipe -> must hit the NEW child PID!
        sup.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_pid"}}) + "\n")
        sup.stdin.flush()
        r3 = json.loads(sup.stdout.readline())
        assert r3["id"] == 3
        pid2 = r3["result"]["pid"]
        assert pid2 != pid1
    finally:
        sup.terminate()
        sup.wait(timeout=5)


# ==================== P1-4: Proxy Failover Pool with Circuit Breaker ====================


def test_proxy_failover_pool_circuit_breaker() -> None:
    clear_proxy_circuit_breakers()

    # Reserve guaranteed-dead port
    dead_s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    dead_s.bind(("127.0.0.1", 0))
    dead_port = dead_s.getsockname()[1]
    dead_s.close()

    # Origin TCP server
    origin_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    origin_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    origin_srv.bind(("127.0.0.1", 0))
    origin_srv.listen(4)
    origin_port = origin_srv.getsockname()[1]

    # Live HTTP CONNECT fallback proxy
    proxy_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    proxy_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    proxy_srv.bind(("127.0.0.1", 0))
    proxy_srv.listen(4)
    proxy_port = proxy_srv.getsockname()[1]
    stop_evt = threading.Event()

    def _origin_loop() -> None:
        origin_srv.settimeout(0.4)
        while not stop_evt.is_set():
            try:
                c, _ = origin_srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with c:
                c.settimeout(3.0)
                try:
                    c.recv(16)
                except OSError:
                    pass
                c.sendall(b"failover-ok")

    def _proxy_loop() -> None:
        proxy_srv.settimeout(0.4)
        while not stop_evt.is_set():
            try:
                c, _ = proxy_srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break

            def _h(conn: socket.socket) -> None:
                try:
                    raw = conn.recv(4096)
                    if b"CONNECT " in raw:
                        up = socket.create_connection(("127.0.0.1", origin_port), timeout=4.0)
                        conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                        _pipe_sockets(conn, up)
                except Exception:
                    conn.close()

            threading.Thread(target=_h, args=(c,), daemon=True).start()

    threading.Thread(target=_origin_loop, daemon=True).start()
    threading.Thread(target=_proxy_loop, daemon=True).start()

    dead_url = f"http://127.0.0.1:{dead_port}"
    live_url = f"http://127.0.0.1:{proxy_port}"
    try:
        sock = dial_via_proxy(
            "127.0.0.1",
            origin_port,
            proxy_url=dead_url,
            fallback_proxies=[live_url],
            timeout=3.0,
            fallback_direct_on_error=False,
        )
        sock.sendall(b"ping")
        assert sock.recv(32) == b"failover-ok"
        sock.close()

        # Dead proxy is now tripped in cooldown; live_url is prioritized ahead of it!
        unhealthy = get_unhealthy_proxies()
        assert any(str(dead_port) in u["display_url"] for u in unhealthy)
        assert order_proxy_candidates(dead_url, [live_url])[0] == live_url
    finally:
        stop_evt.set()
        clear_proxy_circuit_breakers()
        proxy_srv.close()
        origin_srv.close()


# ==================== P1-5: Keep Plan Local Pull, Drive FUSE Heal & CPU Watchdog ====================


def test_keep_plan_local_pull_drive_fuse_heal_and_cpu_watchdog(tmp_path: Path) -> None:
    set_data_dir(tmp_path)

    # 1. Verify CPU-only VM Watchdog script syntax & fallback helpers
    compile(VM_WATCHDOG_SCRIPT, "vm_watchdog.py", "exec")
    assert "cpu_utilization_pct" in VM_WATCHDOG_SCRIPT
    assert "has_busy_jupyter_kernel" in VM_WATCHDOG_SCRIPT

    # 2. Keep Plan local Mac pull-back (works even when Google Drive is NOT mounted)
    downloaded: list[tuple[str, str]] = []
    stopped: list[str] = []

    class FakeEngineKeep:
        def resolve_or_create_session(self, **_kw):
            return SimpleNamespace(name="gpu-l4", endpoint="m-s-kp1", accelerator="L4"), False

        def _execute_on_session(self, s, code, label="", **_kw):
            if "keep-plan-sync" in label:
                # Simulate Drive not mounted (0 synced on Drive)
                return [{"output_type": "stream", "text": '__COLABHUB_SYNC__={"synced": [], "errors": []}\n'}]
            return [{"output_type": "stream", "text": '__COLABHUB_WD__={"ok": true, "enabled": true, "pid": 111}\n'}]

        def download_file(self, remote_path="", local_path="", **_kw):
            downloaded.append((remote_path, local_path))
            return {"ok": True, "remote_path": remote_path, "local_path": local_path}

        def stop_runtime(self, ep, account=""):
            stopped.append(ep)
            return ep

    wd = WatchdogManager(FakeEngineKeep(), notify_fn=lambda _t, _b: None)
    local_dir = tmp_path / "local_keep"
    t0 = 1_800_000_000.0
    wd.configure(
        session="gpu-l4",
        spending_cap_cu=5.0,
        keep_paths="/content/checkpoints",
        keep_local_dir=str(local_dir),
        now_ts=t0,
    )
    asg = [{"endpoint": "m-s-kp1", "name": "gpu-l4", "hardware": "L4", "rate_hourly": 2.0}]
    wd.evaluate_cost_breakers(asg, {"balance": 50.0}, now_ts=t0)
    ev = wd.evaluate_cost_breakers(asg, {"balance": 40.0}, now_ts=t0 + 600)
    assert len(ev["triggered"]) == 1
    assert "local:/content/checkpoints" in ev["triggered"][0]["synced_paths"]
    assert len(downloaded) == 1 and downloaded[0][0] == "/content/checkpoints"
    assert stopped == ["m-s-kp1"]

    # 3. Drive FUSE self-healing (healthy -> no remount; hung -> triggers force_remount=True)
    probe_mode = {"status": "healthy"}
    remount_calls: list[dict[str, Any]] = []

    class FakeEngineDrive:
        def resolve_or_create_session(self, **_kw):
            return SimpleNamespace(name="gpu-l4", endpoint="m-s-drv1", accelerator="L4"), False

        def _execute_on_session(self, s, code, label="", **_kw):
            return [
                {
                    "output_type": "stream",
                    "text": f'__CM_DRIVE_HEAL__={{"status": "{probe_mode["status"]}", "detail": "test"}}\n',
                }
            ]

    dm = DriveMountManager(
        engine=FakeEngineDrive(),
        get_credentials_for_account_fn=lambda _a: (None, None, None),
        get_user_email_fn=lambda _c: "u@example.com",
    )
    h1 = dm.heal_mount(session="gpu-l4")
    assert h1["ok"] is True and h1["healthy"] is True and h1["healed"] is False

    probe_mode["status"] = "hung"
    dm.start_mount = lambda **kw: (remount_calls.append(kw) or {"status": "mounted", "message": "remounted ok"})  # type: ignore[method-assign]
    h2 = dm.heal_mount(session="gpu-l4")
    assert h2["ok"] is True and h2["healed"] is True and h2["previous_state"] == "hung"
    assert len(remount_calls) == 1 and remount_calls[0]["force_remount"] is True
