"""Tests for v1.4.0 features: Zero-Browser DriveFS (Read-Only + Cross-Account + Reverse SSH) & 15-Tool Slim MCP."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.server.mcpserver import MCPServer

import drive_creds
import drive_mount
import formatters
import legacy_tools
import server
import settings
import ssh_tunnel


class _MemKeyring:
    """In-memory macOS Keychain substitute for deterministic unit testing."""

    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.store.get((service, username))

    def set_password(self, service: str, username: str, value: str) -> None:
        self.store[(service, username)] = value

    def delete_password(self, service: str, username: str) -> None:
        self.store.pop((service, username), None)


def test_drive_creds_keychain_cross_account_and_token_mint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keychain storage, cross-account default binding, sanitized listing, and short-lived token minting."""
    settings.set_data_dir(tmp_path)
    drive_creds.clear_drive_token_cache()
    mem = _MemKeyring()
    monkeypatch.setattr(drive_creds.keyring, "get_password", mem.get_password)
    monkeypatch.setattr(drive_creds.keyring, "set_password", mem.set_password)
    monkeypatch.setattr(drive_creds.keyring, "delete_password", mem.delete_password)

    settings.save_settings(
        {
            "active_account": "gpu@example.com",
            "accounts": {
                "gpu@example.com": {
                    "id": "gpu@example.com",
                    "email": "gpu@example.com",
                    "label": "GPU Pro",
                }
            },
        }
    )

    drive_creds.save_drive_credentials_direct(
        email="storage20tb@example.com",
        user_id="10888999000111222",
        refresh_token="1//super-secret-refresh-token",
        client_id="cid-123.apps.googleusercontent.com",
        client_secret="csec-super-secret",
        label="20TB Drive",
    )

    # Listing NEVER leaks refresh_token or client_secret
    listed = drive_creds.list_drive_accounts()
    assert len(listed) == 1
    assert listed[0]["id"] == "storage20tb@example.com"
    assert listed[0]["has_credentials"] is True
    assert "refresh_token" not in listed[0]
    assert "client_secret" not in listed[0]

    # Bind compute account A -> storage account B + default read-only
    defaults = drive_creds.set_account_drive_defaults(
        account="gpu@example.com",
        default_drive_account="20TB Drive",
        default_drive_readonly=True,
    )
    assert defaults["default_drive_account"] == "storage20tb@example.com"
    assert defaults["default_drive_readonly"] is True

    resolved = drive_creds.resolve_effective_drive_target(compute_account="gpu@example.com")
    assert resolved["drive_account"] == "storage20tb@example.com"
    assert resolved["is_cross_account"] is True
    assert resolved["has_dfs_creds"] is True
    assert resolved["read_only"] is True

    # Minting refreshes via Credentials and NEVER returns refresh_token / client_secret
    def _fake_refresh(self, _req):
        self.token = "ya29.fresh-short-lived-access-token"
        self.expiry = None

    monkeypatch.setattr(drive_creds.Credentials, "refresh", _fake_refresh)
    minted = drive_creds.mint_drive_access_token("storage20tb@example.com")
    assert minted["access_token"] == "ya29.fresh-short-lived-access-token"
    assert minted["user_id"] == "10888999000111222"
    assert minted["email"] == "storage20tb@example.com"
    assert "refresh_token" not in minted
    assert "client_secret" not in minted

    # Removing account clears both Keychain and compute account's default_drive_account pointer
    drive_creds.remove_drive_account("storage20tb@example.com")
    assert drive_creds.list_drive_accounts() == []
    after_target = drive_creds.resolve_effective_drive_target(compute_account="gpu@example.com")
    assert after_target["has_dfs_creds"] is False


def test_local_drive_metadata_server_enforces_flavor_and_serves_gce_routes() -> None:
    """Mac-side localhost GCE Metadata server enforces Metadata-Flavor: Google and serves DriveFS routes."""
    mint_calls = 0

    def _mint(_acct: str) -> dict[str, Any]:
        nonlocal mint_calls
        mint_calls += 1
        return {
            "access_token": "ya29.mac-only-token",
            "expires_in": 3200,
            "user_id": "9988776655",
            "email": "storage@example.com",
            "scopes": ["openid", "https://www.googleapis.com/auth/drive"],
        }

    srv = drive_mount._LocalDriveMetadataServer("storage@example.com", _mint)
    try:
        base = f"http://127.0.0.1:{srv.port}/computeMetadata/v1"

        # 1. Missing Metadata-Flavor header -> HTTP 403
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"{base}/instance/service-accounts/default/token", timeout=3)
        assert exc_info.value.code == 403

        # 2. Valid header serves token JSON, Gaia user-id, email, and scopes
        hdr = {"Metadata-Flavor": "Google"}
        with urllib.request.urlopen(
            urllib.request.Request(f"{base}/instance/service-accounts/default/token", headers=hdr),
            timeout=3,
        ) as resp:
            assert resp.headers.get("Metadata-Flavor") == "Google"
            tok = json.loads(resp.read().decode("utf-8"))
            assert tok["access_token"] == "ya29.mac-only-token"
            assert tok["token_type"] == "Bearer"

        with urllib.request.urlopen(
            urllib.request.Request(f"{base}/guest-attributes/auth/user-id", headers=hdr),
            timeout=3,
        ) as resp:
            assert resp.read().decode("utf-8") == "9988776655"

        with urllib.request.urlopen(
            urllib.request.Request(f"{base}/email", headers=hdr),
            timeout=3,
        ) as resp:
            assert resp.read().decode("utf-8") == "storage@example.com"

        assert mint_calls == 3
    finally:
        srv.close()


def test_ssh_tunnel_reverse_forward_and_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SshTunnelManager supports multiplexed ControlMaster -R reverse forwarding and clean cancellation."""
    settings.set_data_dir(tmp_path)
    cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kw: Any) -> SimpleNamespace:
        cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    mgr = ssh_tunnel.SshTunnelManager(engine=SimpleNamespace(), run_cmd=_fake_run)
    ctrl_sock = tmp_path / "cm.sock"
    ctrl_sock.write_text("", encoding="utf-8")
    priv_key = tmp_path / "id_ed25519"
    priv_key.write_text("k", encoding="utf-8")
    monkeypatch.setattr(mgr, "_ensure_master", lambda *a, **kw: (ctrl_sock, priv_key))
    monkeypatch.setattr(ssh_tunnel.shutil, "which", lambda name: f"/usr/bin/{name}")

    sess = SimpleNamespace(endpoint="m-s-rev1", name="h100-1")
    res = mgr.start_reverse_forward(
        remote_port=18050, local_port=54321, session_state=sess, account="a@example.com"
    )
    assert res["ok"] is True
    assert any("-O" in c and "forward" in c and "-R" in c and "127.0.0.1:18050:127.0.0.1:54321" in c for c in cmds)

    stop_res = mgr.stop_reverse_forward("m-s-rev1", remote_port=18050)
    assert len(stop_res["removed"]) == 1
    assert any("-O" in c and "cancel" in c and "-R" in c and "127.0.0.1:18050:127.0.0.1:54321" in c for c in cmds)


def test_zero_browser_drivefs_modes_safety_guards_and_unmount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify dfs_ssh zero-token-on-VM mount, dfs_push fallback + keepalive refresh, RO/cross-account safety guard, and /proc/mounts guard."""
    settings.set_data_dir(tmp_path)
    drive_creds.clear_drive_token_cache()
    mem = _MemKeyring()
    monkeypatch.setattr(drive_creds.keyring, "get_password", mem.get_password)
    monkeypatch.setattr(drive_creds.keyring, "set_password", mem.set_password)
    monkeypatch.setattr(drive_creds.keyring, "delete_password", mem.delete_password)

    settings.save_settings(
        {
            "active_account": "compute@example.com",
            "accounts": {
                "compute@example.com": {"id": "compute@example.com", "email": "compute@example.com", "label": "Compute"}
            },
        }
    )

    executed_scripts: list[tuple[str, str, bool]] = []

    class _FakeEngine:
        def resolve_or_create_session(self, session="", auto_create=False, account=""):
            return SimpleNamespace(endpoint="m-s-ep1", name="gpu-1"), False

        def resolve_endpoint_id(self, session="", account=""):
            return "m-s-ep1"

        def _execute_on_session(self, s, code, label="", timeout=60.0, account="", no_history=False):
            executed_scripts.append((label, code, no_history))
            if label == "drive-unmount":
                return [{"output_type": "stream", "text": 'COLABHUB_DFS_UNMOUNT {"ok": true, "still_mounted": false, "mountpoint": "/content/drive"}\n'}]
            if label == "drive-dfs-token-refresh":
                return [{"output_type": "stream", "text": "ok\n"}]
            return [
                {
                    "output_type": "stream",
                    "text": 'COLABHUB_DFS_RESULT {"ok": true, "mountpoint": "/content/drive", "entries": 7, "port": 18112, "transport": "dfs", "readonly": true}\n',
                }
            ]

    rev_events: list[tuple[str, int]] = []

    class _FakeSshMgr:
        def __init__(self, should_fail: bool = False) -> None:
            self.should_fail = should_fail

        def start_reverse_forward(self, *, remote_port: int, local_port: int, session_state: Any, account: str = ""):
            if self.should_fail:
                raise RuntimeError("sshd unavailable")
            rev_events.append(("start", remote_port))
            return {"ok": True}

        def stop_reverse_forward(self, endpoint: str, *, remote_port: int | None = None):
            rev_events.append(("stop", int(remote_port or 0)))
            return {"ok": True}

    fake_creds = SimpleNamespace(token="colab-tok")
    fake_mint = lambda acct, force_refresh=False: {
        "drive_account": acct,
        "access_token": "ya29.short-lived-only",
        "expires_at": time.time() + (300 if not force_refresh else 3600),
        "expires_in": 300 if not force_refresh else 3600,
        "user_id": "1234567890",
        "email": acct,
        "scopes": ["openid", "https://www.googleapis.com/auth/drive"],
    }

    mgr = drive_mount.DriveMountManager(
        engine=_FakeEngine(),
        get_credentials_for_account_fn=lambda _a: (fake_creds, None, "compute@example.com"),
        get_user_email_fn=lambda _c: "compute@example.com",
        ssh_tunnel_manager=_FakeSshMgr(should_fail=False),
        mint_token_fn=fake_mint,
    )

    # 1. Safety guard: requesting read_only=True without DFS credentials MUST fail (never silently downgrade to RW official)
    with pytest.raises(RuntimeError, match="只读挂载"):
        mgr.start_mount(session="gpu-1", mode="auto", read_only=True)

    # 2. Authorize cross-account storage Drive in Keychain and mount via Mode 1 (Reverse SSH, zero tokens in VM script!)
    drive_creds.save_drive_credentials_direct(
        email="bigdrive@example.com",
        user_id="1234567890",
        refresh_token="1//NEVER-SEND-TO-VM",
        client_id="cid",
        client_secret="NEVER-SEND-SECRET",
    )
    res_ssh = mgr.start_mount(
        session="gpu-1",
        mode="auto",
        read_only=True,
        drive_account="bigdrive@example.com",
        purge_state=True,
    )
    assert res_ssh["status"] == "mounted"
    assert res_ssh["mode"] == "dfs"
    assert res_ssh["transport"] == "dfs_ssh"
    assert res_ssh["read_only"] is True
    assert res_ssh["drive_account"] == "bigdrive@example.com"
    assert rev_events and rev_events[0][0] == "start"

    # Inspect executed script: no_history=True, /proc/mounts guard present, ZERO tokens/secrets in payload!
    lbl, script_src, no_hist = executed_scripts[-1]
    assert lbl == "drive-dfs-mount"
    assert no_hist is True
    assert "/proc/mounts" in script_src
    assert "NEVER-SEND-TO-VM" not in script_src
    assert "NEVER-SEND-SECRET" not in script_src
    assert "ya29.short-lived-only" not in script_src

    # Unmount tears down Reverse SSH forward and local metadata server cleanly
    unm = mgr.unmount_drive(session="gpu-1")
    assert unm["ok"] is True
    assert mgr.get_mount_info("m-s-ep1") is None
    assert any(ev[0] == "stop" for ev in rev_events)

    # 3. Mode 2 fallback (dfs_push when SSH fails): memory-only shim via stdin, zero refresh_token, shim_secret hidden from get_mount_info, keep-alive refresh pushes fresh token!
    mgr.set_ssh_tunnel_manager(_FakeSshMgr(should_fail=True))
    res_push = mgr.start_mount(
        session="gpu-1",
        mode="dfs",
        read_only=False,
        drive_account="bigdrive@example.com",
    )
    assert res_push["status"] == "mounted"
    assert res_push["transport"] == "dfs_push"
    pub_info = mgr.get_mount_info("m-s-ep1")
    assert pub_info is not None
    assert "shim_secret" not in pub_info
    assert "NEVER-SEND-TO-VM" not in executed_scripts[-1][1]
    assert "NEVER-SEND-SECRET" not in executed_scripts[-1][1]
    assert "/tmp/dfs_creds.json" not in executed_scripts[-1][1]

    # Token expires in 300s (< 900s margin), so refresh_expiring_shims() refreshes it via silent kernel call!
    ref = mgr.refresh_expiring_shims()
    assert ref["refreshed"] == 1
    assert executed_scripts[-1][0] == "drive-dfs-token-refresh"
    assert executed_scripts[-1][2] is True  # no_history=True


def test_compact_summary_and_opt_in_legacy_tools() -> None:
    """Default format_summary stays compact; verbose=True expands; legacy_tools registers aliases on demand."""
    snap = {
        "cloud": {
            "authenticated": True,
            "email": "u@example.com",
            "account_label": "Main",
            "usage": {"balance": 1997.0, "rate_hourly": 0.0, "assignments_count": 0, "estimated_hours_remaining": None},
            "renewal": {
                "next_renewal_date": "2027-02-01",
                "days_until_renewal": 31,
                "monthly_grant_units": 500,
                "next_expiring": {"units": 200.0, "expires_at": "2027-03-01", "days_until_expiry": 59, "source": "recorded"},
            },
            "eligible_gpus": ["H100", "G4", "A100", "L4", "T4"],
            "eligible_tpus": ["V6E1", "V5E1"],
            "assignments": [],
        },
        "keepalive": {"enabled": True, "runs": 5, "last_ok_at": "2027-01-01T00:00:00Z"},
        "public_api": {"ready": True},
        "drive_auth": {"ready": True},
        "proxy": {"effective_mode": "direct"},
        "accounts": {
            "items": [
                {"id": "u@example.com", "email": "u@example.com", "label": "Main", "active": True, "balance": 1997.0, "rate_hourly": 0.0, "assignments_count": 0},
                {"id": "b@example.com", "email": "b@example.com", "label": "Backup", "active": False, "balance": 100.0, "rate_hourly": 0.0, "assignments_count": 0},
            ],
            "other_active_count": 0,
        },
    }
    compact = formatters.format_summary(snap, verbose=False)
    verbose = formatters.format_summary(snap, verbose=True)
    assert len(compact) < 350
    assert len(verbose) > len(compact)
    assert "Next Grant:" not in compact
    assert "Next Grant:" in verbose
    assert "DriveDFS=ready" in compact

    # Opt-in legacy tool aliases register cleanly on a fresh MCPServer instance
    scratch_mcp = MCPServer("colabhub-legacy-test")
    registered = legacy_tools.register_legacy_tools(scratch_mcp, server)
    names = {t.name for t in scratch_mcp._tool_manager.list_tools()}
    assert {"get_colab_status", "mount_colab_drive", "colab_sniper_start", "colab_web_sniper", "colab_daemon"}.issubset(names)
    assert len(registered) == 27


def test_sniper_and_web_sniper_disk_persistence_and_auto_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Active CLI & Web sniper queues persist to disk and auto-resume cleanly across reloads without duplicating stopped/stale queues."""
    import threading
    import sniper
    from web_sniper_bridge import WebSniperManager

    settings.set_data_dir(tmp_path)
    monkeypatch.setattr(sniper, "load_credentials_for_account", lambda _a: (None, None, _a))
    settings.save_settings(
        {
            "active_account": "u@example.com",
            "accounts": {
                "u@example.com": {"id": "u@example.com", "email": "u@example.com", "label": "User"}
            },
        }
    )

    # 1. Background API Sniper persists active run + attempts + logs and auto-resumes on fresh instance
    first_round_done = threading.Event()

    class _AlwaysStockoutEngine:
        def create_runtime(self, **_kw):
            first_round_done.set()
            raise RuntimeError("No H100 backends available (RESOURCE_EXHAUSTED)")

    mgr1 = sniper.SniperQueueManager(
        _AlwaysStockoutEngine(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _a: set(),
    )
    mgr1.start(accelerator="H100", interval=30, account="u@example.com")
    assert first_round_done.wait(timeout=3.0)
    # Wait until round 1 failure is persisted
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if any("第 1 轮未获分配" in row["message"] for row in mgr1.get_status()["logs"]):
            break
        time.sleep(0.05)

    # Simulate abrupt process exit (do NOT call stop(); just cancel thread event)
    mgr1._stop_event.set()
    state_file = tmp_path / "sniper_state.json"
    assert state_file.is_file()
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["running"] is True
    assert saved["attempts"] >= 1
    assert saved.get("next_attempt_at")

    # Simulate 35s elapsed so Round 2 is due immediately upon resume (carry-over wait is tested separately in v1.7.7)
    saved["next_attempt_at"] = "2020-01-01T00:00:00+00:00"
    saved["last_attempt_started_at"] = "2020-01-01T00:00:00+00:00"
    state_file.write_text(json.dumps(saved), encoding="utf-8")

    # Fresh SniperQueueManager after hot reload auto-resumes from attempt #2 and preserves logs!
    second_round_done = threading.Event()

    class _ResumedEngine:
        def create_runtime(self, **_kw):
            second_round_done.set()
            raise RuntimeError("No H100 backends available (RESOURCE_EXHAUSTED)")

    mgr2 = sniper.SniperQueueManager(
        _ResumedEngine(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _a: set(),
    )
    res_restore = mgr2.restore_from_disk()
    assert res_restore["resumed"] is True
    assert second_round_done.wait(timeout=3.0)
    st2 = mgr2.get_status()
    assert st2["attempts"] >= 2
    assert any("已自动恢复排队抢卡" in row["message"] for row in st2["logs"])
    assert any("第 1 轮未获分配" in row["message"] for row in st2["logs"])

    # Calling stop() persists running=False so a subsequent restart does NOT resurrect it
    mgr2.stop()
    mgr3 = sniper.SniperQueueManager(
        _ResumedEngine(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _a: set(),
    )
    res_idle = mgr3.restore_from_disk()
    assert res_idle["restored"] is True
    assert res_idle["resumed"] is False
    assert mgr3.get_status()["running"] is False
    assert len(mgr3.get_status()["logs"]) >= 2

    # Stale state (>12h old) refuses auto-resume to prevent surprise billing
    saved["updated_at"] = time.time() - (13 * 3600)
    saved["running"] = True
    state_file.write_text(json.dumps(saved), encoding="utf-8")
    mgr4 = sniper.SniperQueueManager(
        _ResumedEngine(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _a: set(),
    )
    res_stale = mgr4.restore_from_disk()
    assert res_stale["resumed"] is False
    assert res_stale["reason"] == "stale"
    assert mgr4.get_status()["running"] is False

    # 2. Web Sniper persists watching + baseline_endpoints and resumes silently WITHOUT opening Chrome
    chrome_opens: list[str] = []
    existing_gpu = SimpleNamespace(endpoint="m-s-existing", accelerator=SimpleNamespace(value="L4"))
    wm1 = WebSniperManager(
        engine=SimpleNamespace(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [existing_gpu],
        open_url_fn=lambda url, _bg=False: chrome_opens.append(url) or True,
        preferred_port=0,
        auto_start_bridge=False,
    )
    wm2 = None
    wm3 = None
    try:
        wm1.start_watch(accelerator="H100", account="u@example.com", auto_launch_chrome=False)
        wm1._stop_event.set()  # simulate abrupt process reload without stop_watch()

        wm2 = WebSniperManager(
            engine=SimpleNamespace(),
            notify_fn=lambda _t, _b: None,
            list_assignments_fn=lambda _a: [existing_gpu],
            open_url_fn=lambda url, _bg=False: chrome_opens.append(url) or True,
            preferred_port=0,
            auto_start_bridge=False,
        )
        wres = wm2.restore_from_disk()
        assert wres["resumed"] is True
        assert wm2.is_watching() is True
        assert "m-s-existing" in wm2._baseline_endpoints
        assert chrome_opens == []  # Never pops open Chrome on background reload!
        wm2.stop_watch()
        wm3 = WebSniperManager(
            engine=SimpleNamespace(),
            notify_fn=lambda _t, _b: None,
            list_assignments_fn=lambda _a: [existing_gpu],
            open_url_fn=lambda _u, _bg=False: False,
            preferred_port=0,
            auto_start_bridge=False,
        )
        assert wm3.restore_from_disk()["resumed"] is False
    finally:
        wm1.shutdown()
        if wm2 is not None:
            wm2.shutdown()
        if wm3 is not None:
            wm3.shutdown()

