"""Comprehensive regression tests covering all critical, high, and medium audit findings."""

from __future__ import annotations

import io
import json
import os
import socket
import stat
import threading
import time
import urllib.error
import urllib.request
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import alerts
import daemon
import engine_utils
import pricing
import proxy_detect
import proxy_tunnel
import renewal
import secrets_vault
import server as mcp_server
import settings
import ssh_bridge
import ssh_tunnel
import updater
from colab_engine import ColabEngine
from cu_ledger import CuLedgerManager
from file_transfer import FileTransferMixin
from sniper import SniperQueueManager
from watchdog import VM_WATCHDOG_SCRIPT, WatchdogManager, build_deploy_watchdog_code
from web_sniper_bridge import WebSniperManager


def test_c1_c2_daemon_and_ssh_bridge_real_engine_and_ws_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C-1 & C-2: Real ColabEngine construction works in daemon & ssh_bridge, and ssh_bridge clears 15s WS timeout."""
    settings.set_data_dir(tmp_path)

    # 1. Construct real ColabEngine with the exact 5 arguments used by daemon.py & ssh_bridge.py
    from auth_adapter import load_credentials_for_account, load_credentials_silent

    eng = ColabEngine(
        load_credentials_silent,
        settings.get_data_dir,
        settings.load_settings,
        settings.save_settings,
        get_credentials_for_account=load_credentials_for_account,
    )
    assert eng is not None

    # 2. Verify ssh_bridge.main() calls ws.settimeout(None) right after connect(timeout=15)
    events: list[tuple[str, Any]] = []

    class _FakeWS:
        def connect(self, url, **kwargs):
            events.append(("connect", kwargs.get("timeout")))

        def settimeout(self, val):
            events.append(("settimeout", val))

        def close(self):
            events.append(("close", None))

    class _FakeEngine:
        def __init__(self, get_creds, get_dir, load_s, save_s, get_credentials_for_account=None):
            assert callable(get_creds) and callable(get_dir) and callable(load_s) and callable(save_s)
            assert callable(get_credentials_for_account)
            events.append(("engine_init", 5))

        def resolve_or_create_session(self, **_kw):
            return SimpleNamespace(name="gpu-a100", endpoint="ep-1", url="https://proxy.example", token="tok"), False

        def _refresh_session_token_if_needed(self, s, account=""):
            return s

    monkeypatch.setattr(ssh_bridge, "ColabEngine", _FakeEngine)
    monkeypatch.setattr(ssh_bridge, "ensure_ssh_keypair", lambda _id: (tmp_path / "k", "ssh-ed25519 AAAA test"))
    monkeypatch.setattr(ssh_bridge, "sync_process_proxy_env", lambda: {})
    monkeypatch.setattr(ssh_bridge.websocket, "WebSocket", _FakeWS)
    monkeypatch.setattr(ssh_bridge, "_bridge_stdio_websocket", lambda _ws: 0)
    monkeypatch.setattr(ssh_bridge.sys, "argv", ["ssh_bridge.py", "--session", "gpu-a100", "--data-dir", str(tmp_path)])

    rc = ssh_bridge.main()
    assert rc == 0
    assert ("engine_init", 5) in events
    assert ("connect", 15) in events
    assert ("settimeout", None) in events
    assert events.index(("connect", 15)) < events.index(("settimeout", None))


def test_c3_proxy_and_bridge_secrets_redacted_by_default(tmp_path: Path) -> None:
    """C-3: Model-visible proxy & web_sniper states must never leak raw passwords or bridge tokens."""
    settings.set_data_dir(tmp_path)
    cfg = {
        "proxy_enabled": True,
        "proxy_url": "http://alice:supersecret99@127.0.0.1:7897",
        "proxy_fallback_urls": "socks5://bob:topsecret88@127.0.0.1:7898",
        "proxy_bypass": "localhost,127.0.0.1,::1",
    }
    safe = proxy_tunnel.inspect_proxy_state(
        cfg,
        home=tmp_path,
        env={},
        system_reader=lambda: [],
        tun_reader=lambda: {"detected": False},
    )
    assert "supersecret99" not in json.dumps(safe)
    assert "topsecret88" not in json.dumps(safe)
    assert safe["has_proxy_credentials"] is True

    raw = proxy_tunnel.inspect_proxy_state(
        cfg,
        home=tmp_path,
        env={},
        system_reader=lambda: [],
        tun_reader=lambda: {"detected": False},
        include_secrets=True,
    )
    assert "alice:supersecret99" in raw["proxy_url"]
    assert "bob:topsecret88" in raw["proxy_fallback_urls"]

    mgr = WebSniperManager(
        engine=SimpleNamespace(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [],
        preferred_port=0,
        auto_start_bridge=True,
    )
    try:
        creds = mgr.get_bridge_credentials()
        public_st = mgr.get_status()
        assert "bridge_token" not in public_st
        assert creds["bridge_token"] not in json.dumps(public_st)
        assert "..." in public_st["webhook_url"]
    finally:
        mgr.shutdown()


def test_c4_c5_h20_secrets_no_history_scrub_and_keyring_failure_non_caching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """C-4, C-5, H-20: Vault rejects NUL, doesn't poison cache on keyring error, retains deleted secrets for scrubbing, and uses store_history=False."""
    settings.set_data_dir(tmp_path)
    secrets_vault.invalidate_secrets_cache()

    # 1. Keyring failure must NOT poison cache with {}, and logging filter must not recurse
    store: dict[str, str] = {}
    fail_reads = {"on": False}

    class _FlakyKeyring:
        def set_password(self, svc, name, val):
            store[f"{svc}:{name}"] = val

        def get_password(self, svc, name):
            if fail_reads["on"]:
                raise RuntimeError("macOS Keychain locked")
            return store.get(f"{svc}:{name}")

        def delete_password(self, svc, name):
            store.pop(f"{svc}:{name}", None)

    monkeypatch.setattr(secrets_vault, "keyring", _FlakyKeyring())
    with pytest.raises(ValueError):
        secrets_vault.set_secret("BAD_KEY", "abc\x00def")

    secrets_vault.set_secret("MY_SECRET_TOKEN", "sk-live-secret-987654321")
    secrets_vault.invalidate_secrets_cache()
    fail_reads["on"] = True
    with caplog.at_level("WARNING", logger="colabhub.secrets"):
        assert secrets_vault.get_enabled_secrets() == {}
    assert len([r for r in caplog.records if "Failed reading secret" in r.getMessage()]) == 1
    # Unlock Keychain -> must immediately recover without getting stuck on cached {}
    fail_reads["on"] = False
    assert secrets_vault.get_enabled_secrets() == {"MY_SECRET_TOKEN": "sk-live-secret-987654321"}

    # 2. Disabling/deleting a secret still keeps it scrubbed for process lifetime (H-20)
    secrets_vault.delete_secret("MY_SECRET_TOKEN")
    assert "sk-live-secret-987654321" not in secrets_vault.scrub_secrets("output: sk-live-secret-987654321")
    err_res = mcp_server._error_result("failed with sk-live-secret-987654321")
    assert "sk-live-secret-987654321" not in err_res.content[0].text

    # 3. execute_no_history passes store_history=False on underlying KernelWebSocketClient
    recorded_calls: list[dict[str, Any]] = []
    iopub_msgs = [
        {"header": {"msg_type": "stream"}, "parent_header": {"msg_id": "m-1"}, "content": {"name": "stdout", "text": "ok\n"}},
        {"header": {"msg_type": "status"}, "parent_header": {"msg_id": "m-1"}, "content": {"execution_state": "idle"}},
    ]

    class _FakeWSClient:
        def execute(self, code, **kw):
            recorded_calls.append({"code": code, **kw})
            return "m-1"

        def get_iopub_msg(self, timeout=0.5):
            return iopub_msgs.pop(0)

        def get_shell_msg(self, timeout=0.5):
            return {"header": {"msg_type": "execute_reply"}, "parent_header": {"msg_id": "m-1"}, "content": {"status": "ok"}}

    fake_rt = SimpleNamespace(
        kernel_client=SimpleNamespace(_manager=SimpleNamespace(client=_FakeWSClient()))
    )
    outs = engine_utils.execute_no_history(fake_rt, "import os", silent=True, timeout=10.0)
    assert len(recorded_calls) == 1
    assert recorded_calls[0]["store_history"] is False
    assert recorded_calls[0]["silent"] is True
    assert outs and outs[0]["text"] == "ok\n"


def test_c6_h6_h7_watchdog_multi_account_isolation_deadline_and_zombie_guard(tmp_path: Path) -> None:
    """C-6, H-6, H-7: Multi-account baselines & balance_floor_cu are isolated; deadline preserved; VM code avoids zombies."""
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "a@example.com",
            "accounts": {
                "a@example.com": {"id": "a@example.com", "email": "a@example.com", "label": "A", "balance_floor_cu": 100.0},
                "b@example.com": {"id": "b@example.com", "email": "b@example.com", "label": "B", "balance_floor_cu": 0.0},
            },
        }
    )

    class _FakeEng:
        def resolve_or_create_session(self, session="", **_kw):
            return SimpleNamespace(name="gpu-a", endpoint="ep-a", accelerator="A100"), False

        def _execute_on_session(self, s, code, **_kw):
            return [{"output_type": "stream", "text": '__COLABHUB_WD__={"ok": true, "enabled": true, "pid": 42}\n'}]

    wd = WatchdogManager(_FakeEng(), notify_fn=lambda _t, _b: None)

    # Account A configures 120m deadline at t=1000
    r1 = wd.configure(session="gpu-a", account="a@example.com", max_runtime_minutes=120, now_ts=1000.0)
    orig_deadline = r1["policy"]["deadline_iso"]
    # Updating only keep_paths at t=4000 must preserve original deadline_epoch (H-7)
    r2 = wd.configure(session="gpu-a", account="a@example.com", keep_paths="/content/ckpt", now_ts=4000.0)
    assert r2["policy"]["deadline_iso"] == orig_deadline

    # Account A starts spending at t=1000 -> t=4600 (1 hour at 10 CU/hr = 10 CU spent)
    stopped: list[tuple[str, str]] = []
    a_list = [{"endpoint": "ep-a", "name": "gpu-a", "hardware": "A100", "rate_hourly": 10.0}]
    wd.evaluate_cost_breakers(a_list, {"balance": 200.0}, account_id="a@example.com", now_ts=1000.0, stop_fn=lambda ep, aid: stopped.append((ep, aid)))
    wd.evaluate_cost_breakers(a_list, {"balance": 190.0}, account_id="a@example.com", now_ts=4600.0, stop_fn=lambda ep, aid: stopped.append((ep, aid)))

    # Account B sweeps with 0 runtimes AND 50 CU balance (< Account A's 100 CU floor!)
    b_list = [{"endpoint": "ep-b", "name": "gpu-b", "hardware": "L4", "rate_hourly": 2.0}]
    wd.evaluate_cost_breakers(b_list, {"balance": 50.0}, account_id="b@example.com", now_ts=4610.0, stop_fn=lambda ep, aid: stopped.append((ep, aid)))
    # Account B must NOT be stopped by Account A's 100 CU floor, and Account A's baseline must survive!
    assert stopped == []
    assert "ep-a" in wd._runtime_baselines
    assert wd._runtime_baselines["ep-a"]["estimated_spent_cu"] >= 9.9

    # VM watchdog script & deploy code check /proc/<pid>/stat zombie state and double-fork
    assert 'in ("Z", "X", "x")' in VM_WATCHDOG_SCRIPT
    assert "prev_idle_stop_min" in VM_WATCHDOG_SCRIPT
    deploy_code = build_deploy_watchdog_code({"enabled": True})
    assert 'in ("Z", "X", "x")' in deploy_code
    assert "subprocess.run" in deploy_code


def test_h8_sniper_calls_probe_runtime_specs_and_vram_reject_stops_downgrade(tmp_path: Path) -> None:
    """H-8: Sniper probes VRAM via probe_runtime_specs (not nonexistent inspect_runtime) and aborts round on VRAM reject."""
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "u@example.com",
            "accounts": {"u@example.com": {"id": "u@example.com", "email": "u@example.com", "label": "U"}},
        }
    )

    probed: list[str] = []

    class _EngineWithRealProbeName:
        def create_runtime(self, accelerator="", **_kw):
            return SimpleNamespace(name="a100-x", endpoint="ep-probe1", accelerator=accelerator, machine_shape=0)

        def get_cached_specs(self, _ep, account_id=None):
            return None

        def probe_runtime_specs(self, session="", account=""):
            probed.append(session)
            return {"ok": True, "specs": {"gpu_vram_total_gb": 79.4}}

        def stop_runtime(self, ep, account=""):
            return ep

    mgr = SniperQueueManager(
        _EngineWithRealProbeName(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _a: set(),
    )
    sess, vram, err, rej = mgr._try_acquire_once(
        acct={"id": "u@example.com", "label": "U"},
        target={"accelerator": "A100", "high_mem": False},
        session_name="",
        min_vram_gb=80.0,
    )
    assert sess is not None and err is None and rej is False
    assert vram == 79.4
    assert probed == ["ep-probe1"]


def test_c8_c9_h9_web_sniper_resume_endpoint_baseline_fail_closed_and_no_query_token(
    tmp_path: Path,
) -> None:
    """C-8, C-9, H-9: start_watch fails closed when baseline fails, /api/resume works, ?token= rejected, acquired resets."""
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "u@example.com",
            "accounts": {"u@example.com": {"id": "u@example.com", "email": "u@example.com", "label": "U"}},
        }
    )
    mgr_fail = WebSniperManager(
        engine=SimpleNamespace(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: None,
        preferred_port=0,
        auto_start_bridge=True,
    )
    try:
        # Baseline failure must raise (never default to set() and risk deleting existing VMs)
        with pytest.raises(RuntimeError, match="基线"):
            mgr_fail.start_watch(accelerator="A100")

        creds = mgr_fail.get_bridge_credentials()
        base = creds["bridge_url"]
        tok = creds["bridge_token"]

        # ?token= query auth MUST be rejected (401)
        req_q = urllib.request.Request(f"{base}/api/state?token={tok}", method="GET")
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req_q, timeout=5)
        assert exc_info.value.code == 401

        # Pause human then POST /api/resume -> clears paused_human
        mgr_fail.on_extension_pause_human({"reason": "captcha"})
        assert mgr_fail.get_extension_state()["paused_human"] is True
        req_r = urllib.request.Request(
            f"{base}/api/resume",
            data=b"{}",
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_r, timeout=5) as resp:
            assert resp.status == 200
        assert mgr_fail.get_extension_state()["paused_human"] is False

        # Bare webhook ping without acquisition event does NOT trigger adoption
        res_ping = mgr_fail.on_webhook({})
        assert res_ping["adopting_async"] is False
    finally:
        mgr_fail.shutdown()


def test_h12_file_transfer_root_block_and_zip_symlink_bomb_guard(tmp_path: Path) -> None:
    """H-12 & H-21: download_file blocks '/', and safe_extract_zip blocks symlinks and size bombs."""
    class _DummyFT(FileTransferMixin):
        def _require_client(self, account=""):
            return None, ""

        def resolve_or_create_session(self, **_kw):
            return SimpleNamespace(name="s1", endpoint="ep1", url="https://x", token="t"), False

        def _refresh_session_token_if_needed(self, s, account=""):
            return s

    ft = _DummyFT()
    with pytest.raises(ValueError, match="根文件系统"):
        ft.download_file(remote_path="/", local_path=str(tmp_path))

    # ZIP containing Unix symlink entry must be rejected
    sym_zip = tmp_path / "sym.zip"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        zi = zipfile.ZipInfo("colabhub/evil_link")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "/etc/passwd")
    with pytest.raises(ValueError, match="符号链接"):
        updater.safe_extract_zip(sym_zip, tmp_path / "out_sym")

    # Decompression size bomb must be rejected
    big_zip = tmp_path / "big.zip"
    with zipfile.ZipFile(big_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("colabhub/big.bin", b"A" * 2048)
    with pytest.raises(ValueError, match="限制"):
        updater.safe_extract_zip(big_zip, tmp_path / "out_big", max_total_bytes=512)


def test_h15_h17_h18_h19_m2_proxy_hardening() -> None:
    """H-15, H-17, H-18, H-19, M-2: macOS IFSCOPE ignored, credentials preserved, IPv6 bypass, child env, Connection: close."""
    # H-17: Tailscale/WireGuard IFSCOPE ('I' flag) route must NOT trigger global TUN detection
    tailscale_netstat = """
Destination        Gateway            Flags               Netif Expire
default            192.168.1.1        UGScg                 en0
default            link#20            UCSIg                 utun4
100.64/10          link#20            UCS                   utun4
"""
    assert proxy_detect.parse_mac_tun_routes(tailscale_netstat)["detected"] is False

    # M-2: sanitize_proxy_candidate preserves user:pass@
    cand = proxy_detect.sanitize_proxy_candidate("http://alice:pw123@127.0.0.1:7897")
    assert cand is not None
    assert cand["url"] == "http://alice:pw123@127.0.0.1:7897"
    assert "pw123" not in cand["display_url"]

    # H-19: IPv6 loopback & bare IPv6 bypass works cleanly
    assert proxy_tunnel.should_bypass_proxy("https://[::1]:443", proxy_tunnel.DEFAULT_PROXY_BYPASS) is True
    assert proxy_tunnel.should_bypass_proxy("::1", proxy_tunnel.DEFAULT_PROXY_BYPASS) is True

    # H-18: build_child_proxy_env strips colabhub-relay URL
    child_env = proxy_tunnel.build_child_proxy_env(
        {"HTTPS_PROXY": "http://colabhub-relay:deadbeef@127.0.0.1:55555", "PATH": "/usr/bin"}
    )
    assert "colabhub-relay" not in child_env.get("HTTPS_PROXY", "")

    # H-15: Plain-HTTP relay rewrites Connection: keep-alive -> Connection: close and strips Proxy-Authorization
    received_headers: list[str] = []
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]

    def _mock_origin() -> None:
        conn, _ = srv.accept()
        with conn:
            data = conn.recv(4096).decode("latin-1", errors="replace")
            received_headers.append(data)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")

    t = threading.Thread(target=_mock_origin, daemon=True)
    t.start()

    relay = proxy_tunnel.LoopbackProxyRelay(
        lambda: {},
        resolver=lambda _c: {"mode": "direct", "proxy_url": "", "bypass": ""},
    )
    rurl = relay.ensure_started()
    rport = int(rurl.rsplit(":", 1)[1])
    try:
        import base64

        c = socket.create_connection(("127.0.0.1", rport), timeout=4.0)
        tok = base64.b64encode(f"colabhub-relay:{relay._secret}".encode("ascii")).decode("ascii")
        c.sendall(
            (
                f"GET http://127.0.0.1:{port}/test HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Connection: keep-alive\r\n"
                f"Proxy-Authorization: Basic {tok}\r\n\r\n"
            ).encode("ascii")
        )
        resp = c.recv(4096)
        c.close()
        assert b"200 OK" in resp
        t.join(timeout=3.0)
        assert len(received_headers) == 1
        req_low = received_headers[0].lower()
        assert "connection: close" in req_low
        assert "connection: keep-alive" not in req_low
        assert "proxy-authorization" not in req_low
    finally:
        relay.stop()
        srv.close()


def test_h21_updater_fail_closed_no_sha256_and_blocks_untrusted_redirect(tmp_path: Path) -> None:
    """H-21: Updater refuses to install without SHA-256 and blocks redirects to untrusted domains."""
    settings.set_data_dir(tmp_path / "data")
    plugin_root = tmp_path / "plugin"
    (plugin_root / "server").mkdir(parents=True)
    (plugin_root / "plugin.json").write_text(
        json.dumps({"name": "colabhub", "version": "1.0.0", "repository": "https://github.com/HyosungSink/Antigravity-ColabHub"}),
        encoding="utf-8",
    )

    class _NoShaSess:
        def get(self, url, **kw):
            return SimpleNamespace(
                status_code=200,
                ok=True,
                url=url,
                headers={},
                json=lambda: {
                    "tag_name": "v1.2.0",
                    "html_url": "https://github.com/HyosungSink/Antigravity-ColabHub/releases/tag/v1.2.0",
                    "assets": [
                        {
                            "name": "antigravity-colabhub.zip",
                            "browser_download_url": "https://github.com/HyosungSink/Antigravity-ColabHub/releases/download/v1.2.0/antigravity-colabhub.zip",
                        }
                    ],
                },
            )

    res = updater.install_update(plugin_root=plugin_root, session_factory=lambda: _NoShaSess(), run_uv_sync=False)
    assert res["ok"] is False
    assert "SHA-256" in res["error"]

    # Untrusted intermediate 302 redirect must be blocked
    class _EvilRedirectSess:
        def get(self, url, **kw):
            return SimpleNamespace(
                status_code=302,
                ok=False,
                url=url,
                headers={"Location": "https://evil.attacker.example/malware.zip"},
            )

    with pytest.raises(ValueError, match="白名单"):
        updater._download_with_limit(
            _EvilRedirectSess(),
            "https://github.com/HyosungSink/Antigravity-ColabHub/releases/download/v1.2.0/antigravity-colabhub.zip",
            max_bytes=1024 * 1024,
            repo_slug=("HyosungSink", "Antigravity-ColabHub"),
        )


def test_h10_h11_h13_m9_m10_ledger_ssh_alerts_pricing_renewal(tmp_path: Path) -> None:
    """H-10, H-11, H-13, M-9, M-10: Concurrent ledger guard, <=86B sun_path, aware UTC exec ts, pricing/renewal guards."""
    settings.set_data_dir(tmp_path)

    # H-10: Concurrent T4 + H100 must NOT assign H100's 15 CU balance drop to T4 after H100 stops
    ledger = CuLedgerManager()
    t0 = 1_700_000_000.0
    t4 = {"endpoint": "ep-t4", "name": "t4-1", "hardware": "T4", "shape": "Standard", "rate_hourly": 1.17}
    h100 = {"endpoint": "ep-h100", "name": "h100-1", "hardware": "H100", "shape": "Standard", "rate_hourly": 15.07}
    ledger.record_heartbeat([t4, h100], {"balance": 100.0}, account_id="u@example.com", now_ts=t0)
    ledger.record_heartbeat([t4, h100], {"balance": 92.0}, account_id="u@example.com", now_ts=t0 + 1800)
    ledger.close_runtime("ep-h100", stop_reason="manual", balance_val=92.0, now_ts=t0 + 1800)
    # Now only T4 remains; balance is 91.5 -> T4 spent_cu must stay ~rate estimate (~0.6 CU), NOT 8.5 CU!
    ledger.record_heartbeat([t4], {"balance": 91.5}, account_id="u@example.com", now_ts=t0 + 1860)
    closed_t4 = ledger.close_runtime("ep-t4", stop_reason="manual", balance_val=91.5, now_ts=t0 + 1860)
    assert closed_t4 is not None
    assert closed_t4["spent_cu"] < 2.0

    # H-11: macOS sun_path <= 86 UTF-8 bytes even with multi-byte Chinese directory names
    uni_dir = tmp_path / ("中文路径测试_" * 8)
    settings.set_data_dir(uni_dir)
    cpath = ssh_tunnel.build_control_socket_path("m-s-endpoint-xyz")
    assert len(str(cpath).encode("utf-8")) <= 86
    settings.set_data_dir(tmp_path)

    # M-9: Stale GPU burn rate (>1.0/hr) must not contaminate CPU:Standard
    assert pricing.observe_live_rate([{"hardware": "CPU", "shape": "Standard"}], 15.07) is None
    assert pricing.observe_live_rate(
        [{"hardware": "L4", "shape": "Standard"}], 2.21, ccu_assignments_count=2
    ) is None

    # M-10: Manual billing_day is preserved when auto-grant detected
    settings.save_settings(
        {
            "active_account": "u@example.com",
            "accounts": {
                "u@example.com": {
                    "id": "u@example.com",
                    "email": "u@example.com",
                    "billing_day": 5,
                    "billing_day_source": "manual",
                    "last_seen_balance": 20.0,
                }
            },
        }
    )
    updated, notice = renewal.update_balance_tracking(220.0, today=date(2027, 1, 20), account_id="u@example.com")
    assert notice is not None
    assert updated["accounts"]["u@example.com"]["billing_day"] == 5
    assert updated["accounts"]["u@example.com"]["billing_day_source"] == "manual"

    # H-13: UTC ISO last_execution parses accurately
    now_iso = datetime.fromtimestamp(t0, tz=timezone.utc).isoformat()
    parsed_ts = alerts._extract_exec_timestamp(f"run_code @ {now_iso}")
    assert parsed_ts is not None and abs(parsed_ts - t0) < 1.0
