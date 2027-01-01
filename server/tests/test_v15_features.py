"""Tests for v1.5.0 features: P0-1 cross-reload/offline continuity & daemon handoff, P0-2 unattended API sniper closure."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import daemon
import detached_jobs
import drive_creds
import drive_mount
import settings
import sniper
import ssh_tunnel
import web_sniper_bridge


class _MemKeyring:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.store.get((service, username))

    def set_password(self, service: str, username: str, value: str) -> None:
        self.store[(service, username)] = value

    def delete_password(self, service: str, username: str) -> None:
        self.store.pop((service, username), None)


def test_drive_mount_persists_survives_shutdown_and_reattaches_dfs_ssh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DriveFS mounts persist to drive_mounts.json (0o600, no OAuth tokens), survive shutdown(), and re-attach dfs_ssh on restore."""
    settings.set_data_dir(tmp_path)
    drive_creds.clear_drive_token_cache()
    mem = _MemKeyring()
    monkeypatch.setattr(drive_creds.keyring, "get_password", mem.get_password)
    monkeypatch.setattr(drive_creds.keyring, "set_password", mem.set_password)
    monkeypatch.setattr(drive_creds.keyring, "delete_password", mem.delete_password)

    settings.save_settings(
        {
            "active_account": "gpu@example.com",
            "accounts": {"gpu@example.com": {"id": "gpu@example.com", "email": "gpu@example.com"}},
        }
    )
    drive_creds.save_drive_credentials_direct(
        email="store@example.com",
        user_id="100200300",
        refresh_token="1//NEVER-ON-DISK",
        client_id="cid",
        client_secret="csec",
    )

    class _FakeEngine:
        def resolve_or_create_session(self, session="", auto_create=False, account=""):
            return SimpleNamespace(endpoint="m-s-drv1", name="h100-1"), False

        def _execute_on_session(self, s, code, label="", timeout=60.0, account="", no_history=False):
            return [
                {
                    "output_type": "stream",
                    "text": 'COLABHUB_DFS_RESULT {"ok": true, "mountpoint": "/content/drive", "entries": 4, "port": 18222, "transport": "dfs_ssh", "readonly": true}\n',
                }
            ]

    rev_calls: list[tuple[str, int]] = []

    class _FakeSsh:
        def __init__(self) -> None:
            self.alive: set[tuple[str, int]] = set()

        def start_reverse_forward(self, *, remote_port: int, local_port: int, session_state: Any, account: str = ""):
            rev_calls.append(("start", remote_port))
            self.alive.add((session_state.endpoint, remote_port))
            return {"ok": True}

        def stop_reverse_forward(self, endpoint: str, *, remote_port: int | None = None):
            rev_calls.append(("stop", int(remote_port or 0)))
            self.alive.discard((endpoint, int(remote_port or 0)))
            return {"ok": True}

        def is_reverse_forward_alive(self, endpoint: str, remote_port: int) -> bool:
            return (endpoint, int(remote_port)) in self.alive

    fake_mint = lambda acct, force_refresh=False: {
        "drive_account": acct,
        "access_token": "ya29.NEVER-IN-JSON",
        "expires_at": time.time() + 3600,
        "expires_in": 3600,
        "user_id": "100200300",
        "email": acct,
        "scopes": ["openid"],
    }

    ssh1 = _FakeSsh()
    mgr1 = drive_mount.DriveMountManager(
        engine=_FakeEngine(),
        get_credentials_for_account_fn=lambda _a: (SimpleNamespace(token="t"), None, "gpu@example.com"),
        get_user_email_fn=lambda _c: "gpu@example.com",
        ssh_tunnel_manager=ssh1,
        mint_token_fn=fake_mint,
    )
    res = mgr1.start_mount(
        session="h100-1", mode="dfs", read_only=True, drive_account="store@example.com"
    )
    assert res["status"] == "mounted"
    assert res["transport"] == "dfs_ssh"

    # Disk file exists, contains metadata, and NEVER contains OAuth tokens
    state_file = tmp_path / "drive_mounts.json"
    assert state_file.is_file()
    raw_txt = state_file.read_text(encoding="utf-8")
    assert "NEVER-ON-DISK" not in raw_txt
    assert "NEVER-IN-JSON" not in raw_txt
    assert "store@example.com" in raw_txt

    # Graceful shutdown closes local socket WITHOUT wiping drive_mounts.json
    mgr1.shutdown()
    assert state_file.is_file()
    assert json.loads(state_file.read_text(encoding="utf-8"))["mounts"]["m-s-drv1"]["read_only"] is True

    # Fresh manager after hot reload restores RO cross-account metadata and re-attaches Reverse SSH tunnel
    ssh2 = _FakeSsh()
    mgr2 = drive_mount.DriveMountManager(
        engine=_FakeEngine(),
        get_credentials_for_account_fn=lambda _a: (SimpleNamespace(token="t"), None, "gpu@example.com"),
        get_user_email_fn=lambda _c: "gpu@example.com",
        ssh_tunnel_manager=ssh2,
        mint_token_fn=fake_mint,
    )
    restored = mgr2.restore_from_disk(reattach_tunnels=True, sync=True)
    assert restored["restored"] == 1
    assert restored["reattached"] == ["m-s-drv1"]
    info = mgr2.get_mount_info("m-s-drv1")
    assert info is not None
    assert info["read_only"] is True
    assert info["drive_account"] == "store@example.com"
    assert info["transport"] == "dfs_ssh"
    mgr2.shutdown()


def test_ssh_forwards_persist_adopt_zero_downtime_and_heal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SSH port forwards persist across reload, adopt live ControlMaster with zero downtime, and auto-heal when dropped."""
    settings.set_data_dir(tmp_path)
    cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kw: Any) -> SimpleNamespace:
        cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    class _FakeEngine:
        def resolve_or_create_session(self, session="", auto_create=False, account=""):
            return SimpleNamespace(endpoint="m-s-ssh1", name="a100-1", accelerator="A100"), False

    ctrl_sock = ssh_tunnel.build_control_socket_path("m-s-ssh1")
    ctrl_sock.parent.mkdir(parents=True, exist_ok=True)
    ctrl_sock.write_text("", encoding="utf-8")
    try:
        priv_key = tmp_path / "id_ed25519"
        priv_key.write_text("k", encoding="utf-8")

        monkeypatch.setattr(ssh_tunnel.shutil, "which", lambda name: f"/usr/bin/{name}")
        port_in_use = {"flag": False}
        monkeypatch.setattr(ssh_tunnel, "_is_local_port_in_use", lambda _p: port_in_use["flag"])

        mgr1 = ssh_tunnel.SshTunnelManager(engine=_FakeEngine(), run_cmd=_fake_run)
        monkeypatch.setattr(mgr1, "_ensure_master", lambda *a, **kw: (ctrl_sock, priv_key))
        monkeypatch.setattr(mgr1, "_is_master_alive", lambda _cp: True)

        res = mgr1.start_forward(remote_port=6006, local_port=6006, session="a100-1", account="u@example.com")
        assert res["ok"] is True
        fwd_file = tmp_path / "ssh_forwards.json"
        assert fwd_file.is_file()

        # Graceful shutdown preserves masters & ssh_forwards.json
        mgr1.shutdown(preserve_masters=True)
        assert fwd_file.is_file()

        # Case 1: Reload where ControlMaster + local port stayed alive -> zero-downtime adopt without re-running ssh -O forward
        cmds.clear()
        port_in_use["flag"] = True
        mgr2 = ssh_tunnel.SshTunnelManager(engine=_FakeEngine(), run_cmd=_fake_run)
        monkeypatch.setattr(mgr2, "_is_master_alive", lambda _cp: True)
        adopted = mgr2.restore_from_disk(reestablish=True, sync=True)
        assert adopted["adopted"] == 1
        assert adopted["reestablished"] == 0
        assert len(mgr2.list_forwards()) == 1
        assert not any("forward" in c for c in cmds)

        # Case 2: ControlMaster died -> heal_forwards() re-establishes forward automatically
        port_in_use["flag"] = False
        mgr3 = ssh_tunnel.SshTunnelManager(engine=_FakeEngine(), run_cmd=_fake_run)
        master_alive = {"v": False}
        monkeypatch.setattr(mgr3, "_is_master_alive", lambda _cp: master_alive["v"])

        def _re_master(*a: Any, **kw: Any):
            master_alive["v"] = True
            return (ctrl_sock, priv_key)

        monkeypatch.setattr(mgr3, "_ensure_master", _re_master)
        healed = mgr3.heal_forwards(active_endpoints={"m-s-ssh1"})
        assert healed["reestablished"] == 1
        assert len(mgr3.list_forwards()) == 1

        # Pruning dead endpoint removes it from disk
        pruned = mgr3.prune_endpoints(set(), account_id="u@example.com")
        assert pruned == 1
        assert json.loads(fwd_file.read_text(encoding="utf-8"))["forwards"] == {}
    finally:
        ctrl_sock.unlink(missing_ok=True)


def test_detached_jobs_proactive_completion_and_failure_alerts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """check_running_jobs() notifies once when detached jobs succeed or fail (with error highlight) and detects vm_gone."""
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {"active_account": "u@example.com", "accounts": {"u@example.com": {"id": "u@example.com"}}}
    )

    alerts: list[tuple[str, str]] = []
    mgr = detached_jobs.DetachedJobManager(engine=SimpleNamespace())

    mgr._upsert_job(
        {
            "job_id": "job-ok1",
            "label": "train_lora",
            "kind": "python",
            "session": "h100-1",
            "endpoint": "m-s-ep1",
            "account_id": "u@example.com",
            "hardware": "H100",
            "status": "running",
            "auto_stop_on_complete": True,
            "started_at": "2027-01-01T00:00:00+00:00",
        }
    )
    mgr._upsert_job(
        {
            "job_id": "job-fail1",
            "label": "eval_oom",
            "kind": "python",
            "session": "a100-1",
            "endpoint": "m-s-ep2",
            "account_id": "u@example.com",
            "hardware": "A100",
            "status": "running",
            "auto_stop_on_complete": False,
            "started_at": "2027-01-01T00:00:00+00:00",
        }
    )
    mgr._upsert_job(
        {
            "job_id": "job-gone1",
            "label": "dead_vm_job",
            "kind": "bash",
            "session": "l4-1",
            "endpoint": "m-s-dead",
            "account_id": "u@example.com",
            "hardware": "L4",
            "status": "running",
            "auto_stop_on_complete": False,
            "started_at": "2027-01-01T00:00:00+00:00",
        }
    )

    def _fake_poll(job_id: str, **kw: Any) -> dict[str, Any]:
        rec = mgr._find_job(job_id)
        assert rec is not None
        if job_id == "job-ok1":
            rec["status"] = "succeeded"
            rec["exit_code"] = 0
            mgr._upsert_job(rec)
            return {**rec, "ok": True, "telemetry": {"error_lines": []}}
        rec["status"] = "failed"
        rec["exit_code"] = 1
        mgr._upsert_job(rec)
        return {
            **rec,
            "ok": True,
            "telemetry": {"error_lines": [{"line": 42, "text": "RuntimeError: CUDA out of memory"}]},
        }

    monkeypatch.setattr(mgr, "get_job_logs", _fake_poll)

    res = mgr.check_running_jobs(
        active_endpoints={"m-s-ep1", "m-s-ep2"},
        account="u@example.com",
        notify_fn=lambda title, body: alerts.append((title, body)),
    )
    assert res["checked"] == 2
    assert len(res["transitioned"]) == 3
    assert any("已完成" in t and "train_lora" in b for t, b in alerts)
    assert any("执行失败" in t and "CUDA out of memory" in b for t, b in alerts)
    assert any("已离线" in t and "dead_vm_job" in b for t, b in alerts)

    # Second sweep must NOT duplicate notifications
    alerts.clear()
    res2 = mgr.check_running_jobs(
        active_endpoints={"m-s-ep1", "m-s-ep2"},
        account="u@example.com",
        notify_fn=lambda title, body: alerts.append((title, body)),
    )
    assert res2["checked"] == 0
    assert alerts == []


def test_daemon_locks_offline_inspection_and_sniper_yield_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MCP lock + sniper worker lock prevent double-sniping and allow clean daemon->MCP yield without wiping sniper_state.json."""
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "u@example.com",
            "accounts": {"u@example.com": {"id": "u@example.com", "email": "u@example.com"}},
        }
    )

    # 1. MCP Server lock detection via flock
    assert daemon.is_mcp_server_alive() is False
    mcp_fh = daemon.acquire_mcp_server_lock()
    assert mcp_fh is not None
    # Same-process probe won't fail flock on macOS; verify lock file exists & release works cleanly
    assert daemon.mcp_server_lock_path().is_file()
    daemon.release_mcp_server_lock(mcp_fh)

    # 2. Offline work state detects queued sniper and keeps daemon sleep <= 15s
    (tmp_path / "sniper_state.json").write_text(
        json.dumps({"running": True, "updated_at": time.time(), "params": {"accelerator": "H100"}}),
        encoding="utf-8",
    )
    off = daemon._inspect_offline_work_state()
    assert off["sniper_running"] is True
    assert off["has_offline_work"] is True
    assert daemon._compute_daemon_sleep_seconds(None, 240) <= 15.0

    # 3. Daemon Sniper yields cleanly when yield_when_fn returns True, keeping running=True on disk for MCP Server!
    yield_flag = {"v": False}
    attempted = threading.Event()

    class _AlwaysOutEngine:
        def create_runtime(self, **kw: Any):
            attempted.set()
            raise RuntimeError("RESOURCE_EXHAUSTED")

    monkeypatch.setattr(sniper, "load_credentials_for_account", lambda _a: (None, None, _a))
    mgr = sniper.SniperQueueManager(
        engine=_AlwaysOutEngine(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _a: set(),
        yield_when_fn=lambda: yield_flag["v"],
    )
    mgr.start(accelerator="H100", interval=15)
    assert attempted.wait(timeout=4.0)
    # Trigger yield (simulating Antigravity reopening)
    yield_flag["v"] = True
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline and mgr.get_status()["running"]:
        time.sleep(0.05)
    assert mgr.get_status()["running"] is False

    # Critical invariant: sniper_state.json STILL has running=True so MCP Server resumes seamlessly!
    disk = json.loads((tmp_path / "sniper_state.json").read_text(encoding="utf-8"))
    assert disk["running"] is True
    assert disk["attempts"] >= 1


def test_web_sniper_shutdown_preserves_watching_state_on_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WebSniperManager.shutdown() stops bridge/thread WITHOUT setting watching=False in web_sniper_state.json."""
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {"active_account": "u@example.com", "accounts": {"u@example.com": {"id": "u@example.com"}}}
    )
    ws = web_sniper_bridge.WebSniperManager(
        engine=SimpleNamespace(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [],
        open_url_fn=lambda _u, _bg: True,
        preferred_port=0,
        auto_start_bridge=False,
    )
    try:
        ws.start_watch(accelerator="H100", auto_launch_chrome=False)
        assert ws.get_status()["watching"] is True

        # Graceful shutdown (e.g. Supervisor hot reload) MUST preserve watching=True on disk
        ws.shutdown()
        disk = json.loads((tmp_path / "web_sniper_state.json").read_text(encoding="utf-8"))
        assert disk["watching"] is True
    finally:
        ws.shutdown()


def test_p0_2_api_sniper_turnkey_post_acquire_pipeline_and_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Background API Sniper executes Drive (RO cross-account) -> Watchdog (with RO conflict warning) -> Detached Job (auto_stop) in order and persists all presets."""
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "gpu@example.com",
            "accounts": {"gpu@example.com": {"id": "gpu@example.com", "email": "gpu@example.com"}},
        }
    )

    call_order: list[str] = []
    recorded_calls: dict[str, Any] = {}

    class _WinEngine:
        def create_runtime(self, **kw: Any):
            return SimpleNamespace(
                endpoint="m-s-h100-win",
                name="h100-train",
                accelerator="H100",
                machine_shape=SimpleNamespace(name="HIGHMEM"),
                specs={"gpu_vram_total_gb": 80.0},
            )

    class _FakeDriveMgr:
        def start_mount(self, **kw: Any) -> dict[str, Any]:
            call_order.append("drive")
            recorded_calls["drive"] = kw
            return {
                "status": "mounted",
                "mount_path": kw.get("mount_path") or "/content/drive",
                "read_only": bool(kw.get("read_only")),
                "drive_account": kw.get("drive_account") or "",
            }

    class _FakeWatchdog:
        def configure(self, **kw: Any) -> dict[str, Any]:
            call_order.append("watchdog")
            recorded_calls["watchdog"] = kw
            return {"ok": True}

    class _FakeDetachedJobs:
        def start_job(self, **kw: Any) -> dict[str, Any]:
            call_order.append("job")
            recorded_calls["job"] = kw
            return {"ok": True, "job_id": "job-train-99"}

    done_ev = threading.Event()
    acquired_box: list[dict[str, Any]] = []
    monkeypatch.setattr(sniper, "load_credentials_for_account", lambda _a: (None, None, _a))

    mgr = sniper.SniperQueueManager(
        engine=_WinEngine(),
        detached_jobs=_FakeDetachedJobs(),
        watchdog_manager=_FakeWatchdog(),
        drive_mount_manager=_FakeDriveMgr(),
        on_acquired=lambda acq: (acquired_box.append(acq), done_ev.set()),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _a: set(),
    )

    mgr.start(
        accelerator="H100",
        interval=15,
        max_runtime_minutes=240,
        idle_stop_minutes=30,
        spending_cap_cu=60.0,
        keep_paths="/content/checkpoints",
        auto_mount_drive=True,
        drive_read_only=True,
        drive_account="storage20tb@example.com",
        init_script="python train.py --epochs 3",
        init_auto_stop=True,
    )
    assert done_ev.wait(timeout=5.0)
    assert call_order == ["drive", "watchdog", "job"]

    assert recorded_calls["drive"]["read_only"] is True
    assert recorded_calls["drive"]["drive_account"] == "storage20tb@example.com"
    assert recorded_calls["watchdog"]["max_runtime_minutes"] == 240
    assert recorded_calls["watchdog"]["idle_stop_minutes"] == 30
    assert recorded_calls["watchdog"]["spending_cap_cu"] == 60.0
    assert recorded_calls["watchdog"]["keep_paths"] == "/content/checkpoints"
    assert recorded_calls["job"]["command"] == "python train.py --epochs 3"
    assert recorded_calls["job"]["auto_stop_on_complete"] is True

    acq = acquired_box[0]
    assert acq["drive_mounted"] == "/content/drive"
    assert acq["drive_read_only"] is True
    assert acq["watchdog_applied"] is True
    assert acq["init_job_id"] == "job-train-99"
    assert acq["init_auto_stop"] is True

    # Verify RO-vs-Keep-Plan conflict warning was logged clearly
    st = mgr.get_status()
    assert any("只读 (RO)" in log["message"] and "keep_local_dir" in log["message"] for log in st["logs"])

    # Verify v2 persistence contains watchdog_preset, drive_preset, and init_auto_stop
    disk = json.loads((tmp_path / "sniper_state.json").read_text(encoding="utf-8"))
    assert disk["watchdog_preset"]["spending_cap_cu"] == 60.0
    assert disk["drive_preset"]["read_only"] is True
    assert disk["init_auto_stop"] is True


def test_p0_2_api_sniper_restores_presets_and_v1_backwards_compat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Restoring a v1 sniper_state.json (without new preset fields) succeeds cleanly without crashing."""
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {"active_account": "u@example.com", "accounts": {"u@example.com": {"id": "u@example.com"}}}
    )
    # Simulate v1.4.1 on-disk state (like a live H100 queue before upgrading to v1.5.0)
    (tmp_path / "sniper_state.json").write_text(
        json.dumps(
            {
                "version": 1,
                "running": True,
                "updated_at": time.time(),
                "params": {"accelerator": "H100", "interval": 30},
                "attempts": 5,
                "status_text": "第 5 轮未获分配",
                "logs": [{"time": "16:00:00", "level": "info", "message": "legacy log"}],
            }
        ),
        encoding="utf-8",
    )

    attempt_ev = threading.Event()

    class _FailEngine:
        def create_runtime(self, **kw: Any):
            attempt_ev.set()
            raise RuntimeError("RESOURCE_EXHAUSTED")

    monkeypatch.setattr(sniper, "load_credentials_for_account", lambda _a: (None, None, _a))
    mgr = sniper.SniperQueueManager(
        engine=_FailEngine(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _a: set(),
    )
    res = mgr.restore_from_disk()
    assert res["restored"] is True
    assert res["resumed"] is True
    assert res["attempts"] == 5
    assert attempt_ev.wait(timeout=4.0)
    mgr.stop()
