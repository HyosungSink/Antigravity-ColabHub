"""Regression tests for v1.6.8 runtime, storage, lease, vault, notification, keepalive, SSH & daemon audit fixes."""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import auth_adapter
import detached_jobs
import drive_creds
import drive_mount
import keepalive
import notifications
import secrets_vault
import settings
import ssh_bridge
import ssh_tunnel
import watchdog
from colab_cli.client import Accelerator, ListedAssignment, RuntimeProxyInfo
from colab_cli.state import SessionState
from colab_engine import ColabEngine
from file_transfer import FileTransferMixin
from gpu_leases import GpuLeaseManager


class _MemKeyring:
    def __init__(self) -> None:
        self.data: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, key: str) -> str | None:
        return self.data.get((service, key))

    def set_password(self, service: str, key: str, value: str) -> None:
        self.data[(service, key)] = value

    def delete_password(self, service: str, key: str) -> None:
        self.data.pop((service, key), None)


# ---------------------------------------------------------------------------
# 1. [P0-1 part 2] file_transfer.delete_file safety guard
# ---------------------------------------------------------------------------
def test_p0_1_delete_file_blocks_root_system_dirs_and_drive_mountpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.set_data_dir(tmp_path)
    removed_paths: list[str] = []

    class _FakeContents:
        def __init__(self, _s: Any) -> None:
            pass

        def rm(self, path: str) -> None:
            removed_paths.append(path)

    class _DummyTransfer(FileTransferMixin):
        def _get_data_dir(self) -> Path:
            return tmp_path

        def resolve_or_create_session(self, **_kw: Any):
            return SimpleNamespace(name="gpu-1", endpoint="m-s-del1", url="https://rt", token="tok"), False

        def _refresh_session_token_if_needed(self, s: Any, **_kw: Any):
            return s

    monkeypatch.setattr("file_transfer.ContentsClient", _FakeContents)
    monkeypatch.setattr("file_transfer.sync_process_proxy_env", lambda: None)

    # Persist a custom tracked Drive mountpoint for endpoint m-s-del1
    (tmp_path / "drive_mounts.json").write_text(
        json.dumps(
            {
                "version": 1,
                "updated_at": time.time(),
                "mounts": {
                    "m-s-del1": {
                        "endpoint": "m-s-del1",
                        "mount_path": "/mnt/team/gdrive",
                        "account_id": "u@example.com",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    ft = _DummyTransfer()

    blocked_paths = [
        "",
        "/",
        "///",
        ".",
        "/content",
        "content",
        "/root",
        "/etc",
        "/usr",
        "/var",
        "/tmp",
        "/opt",
        "/bin",
        "/lib",
        "/home",
        "/proc",
        "/sys",
        "/dev",
        "/content/drive",
        "content/drive",
        "/content/drive/MyDrive",
        "/content/drive/My Drive",
        "/content/drive/MyDrive/..",
        # Tracked custom mountpoint and its ancestors / MyDrive
        "/mnt/team",
        "/mnt/team/gdrive",
        "/mnt/team/gdrive/MyDrive",
        "/mnt/team/gdrive/My Drive",
    ]
    for bad in blocked_paths:
        with pytest.raises(ValueError, match="安全拦截"):
            ft.delete_file(bad, session="gpu-1")

    assert removed_paths == []

    # Normal files inside /content or inside MyDrive are still allowed
    ok1 = ft.delete_file("/content/scratch.txt", session="gpu-1")
    ok2 = ft.delete_file("/content/drive/MyDrive/old_log.txt", session="gpu-1")
    ok3 = ft.delete_file("/mnt/team/gdrive/MyDrive/temp.bin", session="gpu-1")
    assert ok1["ok"] is True and ok2["ok"] is True and ok3["ok"] is True
    assert removed_paths == [
        "content/scratch.txt",
        "content/drive/MyDrive/old_log.txt",
        "mnt/team/gdrive/MyDrive/temp.bin",
    ]


# ---------------------------------------------------------------------------
# 2. [P0-2] drive_mount.normalize_mount_path + _build_dfs_mount_script safety
# ---------------------------------------------------------------------------
def test_p0_2_normalize_mount_path_and_dfs_script_teardown_safety(tmp_path: Path) -> None:
    # Valid dedicated subdirectories
    assert drive_mount.normalize_mount_path("") == "/content/drive"
    assert drive_mount.normalize_mount_path("/content/drive") == "/content/drive"
    assert drive_mount.normalize_mount_path("/mnt/gdrive/") == "/mnt/gdrive"
    assert drive_mount.normalize_mount_path("drive") == "/content/drive"

    # Root and protected system/workspace directories MUST be rejected
    for bad in (
        "/",
        "///",
        "/content",
        "/content/",
        "/content/.",
        "/root",
        "/etc",
        "/usr",
        "/var",
        "/tmp",
        "/home",
        "/opt",
        "/bin",
        "/lib",
        "/mnt",
        "/proc",
        "/sys",
        "/dev",
        "/single_top_level",
        "/content/../etc",
    ):
        with pytest.raises(ValueError):
            drive_mount.normalize_mount_path(bad)

    script = drive_mount._build_dfs_mount_script(
        mount_path="/content/drive",
        transport="dfs_ssh",
        read_only=True,
        force_remount=True,
        purge_state=False,
        timeout_sec=30,
        vm_port=18100,
    )
    compile(script, "dfs_mount_ssh.py", "exec")
    # Never run shutil.rmtree(_mp) unconditionally!
    assert "shutil.rmtree(_mp" not in script
    assert "cur.startswith(p + '/')" in script
    assert "os.listdir(_mp)" in script
    assert "os.rmdir(_mp)" in script

    # Execute the teardown / _in_mounts logic directly against a real temp directory + fake /proc/mounts
    fake_mounts = tmp_path / "proc_mounts"
    mount_dir = tmp_path / "mp_target"
    mount_dir.mkdir()
    secret_file = mount_dir / "keep_me.txt"
    secret_file.write_text("precious local data", encoding="utf-8")

    # Sub-test A: descendant mount detected by _in_mounts()
    fake_mounts.write_text(
        f"fuse {mount_dir}/nested_drive fuse.drivefs rw 0 0\n",
        encoding="utf-8",
    )
    # Extract _decode_mount_path & _in_mounts from the generated script and point /proc/mounts to fake_mounts
    in_mounts_src = script.split("def _decode_mount_path", 1)[1].split("def _has_mydrive", 1)[0]
    in_mounts_src = "import os\ndef _decode_mount_path" + in_mounts_src.replace("'/proc/mounts'", repr(str(fake_mounts)))
    ns: dict[str, Any] = {}
    exec(in_mounts_src, ns)
    assert ns["_in_mounts"](str(mount_dir)) is True
    assert ns["_in_mounts"](str(tmp_path / "other_unrelated")) is False

    # Sub-test B: non-empty local directory is REFUSED (stage='teardown') and file is NOT deleted!
    fake_drive_bin = tmp_path / "fake_drive_bin"
    fake_drive_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_mounts.write_text("tmpfs /run tmpfs rw 0 0\n", encoding="utf-8")

    test_script = drive_mount._build_dfs_mount_script(
        mount_path=str(mount_dir),
        transport="dfs_ssh",
        read_only=False,
        force_remount=True,
        purge_state=False,
        timeout_sec=5,
        vm_port=18100,
    )
    test_script = (
        test_script.replace("'/opt/google/drive'", repr(str(tmp_path)))
        .replace("os.path.join(_drive_dir, 'drive')", repr(str(fake_drive_bin)))
        .replace("'/proc/mounts'", repr(str(fake_mounts)))
        .replace("    _kill_drivefs_and_shim()\n", "    pass\n")
        .replace("time.sleep(0.8)", "pass")
        .replace("time.sleep(0.4)", "pass")
    )
    proc = subprocess.run([sys.executable, "-c", test_script], capture_output=True, text=True, check=True)
    result_lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("COLABHUB_DFS_RESULT ")]
    assert result_lines
    payload = json.loads(result_lines[-1][len("COLABHUB_DFS_RESULT ") :])
    assert payload["ok"] is False
    assert payload["stage"] == "teardown"
    assert "非空" in payload["error"]
    assert secret_file.is_file() and secret_file.read_text(encoding="utf-8") == "precious local data"


# ---------------------------------------------------------------------------
# 3. [P0-3] _run_dfs_zero_browser_mount preserves live meta on matching mount & forces remount on mismatch
# ---------------------------------------------------------------------------
def test_p0_3_dfs_mount_preserves_live_meta_and_forces_remount_on_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.set_data_dir(tmp_path)
    drive_creds.clear_drive_token_cache()
    mem = _MemKeyring()
    monkeypatch.setattr(drive_creds.keyring, "get_password", mem.get_password)
    monkeypatch.setattr(drive_creds.keyring, "set_password", mem.set_password)
    monkeypatch.setattr(drive_creds.keyring, "delete_password", mem.delete_password)
    settings.save_settings(
        {
            "active_account": "comp@example.com",
            "accounts": {"comp@example.com": {"id": "comp@example.com", "email": "comp@example.com"}},
        }
    )
    for em in ("drive-a@example.com", "drive-b@example.com"):
        drive_creds.save_drive_credentials_direct(
            email=em, user_id="1", refresh_token="1//tok", client_id="c", client_secret="s"
        )

    executed_cfgs: list[dict[str, Any]] = []

    class _FakeEngine:
        def resolve_or_create_session(self, **_kw: Any):
            return SimpleNamespace(endpoint="m-s-p03", name="gpu-1"), False

        def _execute_on_session(self, s, code, label="", **_kw: Any):
            m = re.search(r"b64decode\('([^']+)'\)", code)
            cfg = json.loads(base64.b64decode(m.group(1)).decode("utf-8")) if m else {}
            executed_cfgs.append(cfg)
            if not cfg.get("force"):
                return [
                    {
                        "output_type": "stream",
                        "text": f'COLABHUB_DFS_RESULT {json.dumps({"ok": True, "already_mounted": True, "mountpoint": cfg["mountpoint"], "port": cfg["port"], "transport": cfg["transport"], "readonly": cfg["readonly"]})}\n',
                    }
                ]
            return [
                {
                    "output_type": "stream",
                    "text": f'COLABHUB_DFS_RESULT {json.dumps({"ok": True, "already_mounted": False, "mountpoint": cfg["mountpoint"], "entries": 5, "port": cfg["port"], "transport": cfg["transport"], "readonly": cfg["readonly"]})}\n',
                }
            ]

    ssh_events: list[tuple[str, int]] = []

    class _FakeSsh:
        def __init__(self) -> None:
            self.alive = True

        def start_reverse_forward(self, *, remote_port: int, local_port: int, session_state: Any, account: str = ""):
            ssh_events.append(("start", local_port))
            return {"ok": True}

        def stop_reverse_forward(self, endpoint: str, *, remote_port: int | None = None, local_port: int | None = None):
            ssh_events.append(("stop", int(local_port or 0)))
            return {"ok": True}

        def is_reverse_forward_alive(self, endpoint: str, remote_port: int) -> bool:
            return self.alive

    fake_mint = lambda acct, force_refresh=False: {
        "drive_account": acct,
        "access_token": "ya29.tok",
        "expires_at": time.time() + 3600,
        "expires_in": 3600,
        "user_id": "42",
        "email": acct,
        "scopes": ["openid"],
    }
    ssh = _FakeSsh()
    mgr = drive_mount.DriveMountManager(
        engine=_FakeEngine(),
        get_credentials_for_account_fn=lambda _a: (SimpleNamespace(token="t"), None, "comp@example.com"),
        get_user_email_fn=lambda _c: "comp@example.com",
        ssh_tunnel_manager=ssh,
        mint_token_fn=fake_mint,
    )
    try:
        # 1. Initial mount (RO, drive-a)
        r1 = mgr.start_mount(session="gpu-1", mode="dfs", read_only=True, drive_account="drive-a@example.com")
        assert r1["status"] == "mounted"
        srv1 = mgr._local_meta_servers["m-s-p03"]
        assert srv1 is not None and srv1._thread.is_alive()
        ssh_events.clear()

        # 2. Idempotent call with SAME (mount_path, drive_account, read_only) & healthy transport:
        #    MUST NOT tear down live local metadata server and MUST return already_mounted=True!
        r2 = mgr.start_mount(
            session="gpu-1", mode="dfs", read_only=True, drive_account="drive-a@example.com", force_remount=False
        )
        assert r2["already_mounted"] is True
        assert mgr._local_meta_servers["m-s-p03"] is srv1
        assert srv1._thread.is_alive()
        assert ssh_events == []  # No teardown, no re-bind!
        assert executed_cfgs[-1]["force"] is False

        # 3. Call with DIFFERENT read_only=False (and force_remount=False):
        #    MUST force clean remount (force=True in VM script) instead of lying with already_mounted=True!
        r3 = mgr.start_mount(
            session="gpu-1", mode="dfs", read_only=False, drive_account="drive-a@example.com", force_remount=False
        )
        assert executed_cfgs[-1]["force"] is True
        assert r3["already_mounted"] is False
        assert r3["read_only"] is False
        srv3 = mgr._local_meta_servers["m-s-p03"]
        assert srv3 is not srv1

        # 4. Call with DIFFERENT drive_account (drive-b) & force_remount=False -> MUST force remount!
        r4 = mgr.start_mount(
            session="gpu-1", mode="dfs", read_only=False, drive_account="drive-b@example.com", force_remount=False
        )
        assert executed_cfgs[-1]["force"] is True
        assert r4["drive_account"] == "drive-b@example.com"

        # 5. Same params, but reverse tunnel died -> MUST force clean remount!
        ssh.alive = False
        r5 = mgr.start_mount(
            session="gpu-1", mode="dfs", read_only=False, drive_account="drive-b@example.com", force_remount=False
        )
        assert executed_cfgs[-1]["force"] is True
        assert r5["already_mounted"] is False
    finally:
        mgr.shutdown()


# ---------------------------------------------------------------------------
# 4. [P0-7 parts 2 & 3] GpuLeaseManager runtime_name/session match & DetachedJobManager lease check
# ---------------------------------------------------------------------------
def test_p0_7_gpu_lease_matches_runtime_name_and_session_and_guards_detached_job(tmp_path: Path) -> None:
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "a@example.com",
            "accounts": {"a@example.com": {"id": "a@example.com", "email": "a@example.com"}},
        }
    )
    lm = GpuLeaseManager()
    lm.acquire_lease(
        "m-s-lease1",
        owner="agent-A",
        session="a100-train",
        runtime_name="runtimes/r-998877",
        account_id="a@example.com",
        hardware="A100",
        ttl_minutes=60,
    )

    # All identifier forms MUST be blocked for a different caller!
    for ident in ("m-s-lease1", "runtimes/r-998877", "r-998877", "a100-train"):
        with pytest.raises(RuntimeError, match="租约锁拦截"):
            lm.check_mutation_allowed(ident, caller_owner="agent-B", account_id="a@example.com")

    # Account-scoped check for a different account should NOT false-block an unrelated account's session name
    lm.check_mutation_allowed("a100-train", caller_owner="agent-B", account_id="other@example.com")
    # Same owner or force=True allowed
    lm.check_mutation_allowed("runtimes/r-998877", caller_owner="agent-A", account_id="a@example.com")
    lm.check_mutation_allowed("r-998877", caller_owner="agent-B", force=True)

    # DetachedJobManager.start_job(auto_stop_on_complete=True) resolved via accelerator MUST enforce lease!
    executed = {"count": 0}

    class _FakeEng:
        def resolve_or_create_session(self, **_kw: Any):
            return SimpleNamespace(name="a100-train", endpoint="m-s-lease1", accelerator="A100"), False

        def _execute_on_session(self, s, code, **_kw: Any):
            executed["count"] += 1
            return [{"output_type": "stream", "text": '__COLABHUB_JOB_START__={"job_id": "job-1", "pid": 123, "log_path": "/tmp/x"}\n'}]

    djm = detached_jobs.DetachedJobManager(_FakeEng())
    with pytest.raises(RuntimeError, match="租约锁拦截"):
        djm.start_job(
            code="print('hi')",
            accelerator="A100",
            auto_stop_on_complete=True,
            owner="agent-B",
            account="a@example.com",
        )
    assert executed["count"] == 0

    # Allowed for lease owner (or force=True, or when auto_stop_on_complete=False)
    started = djm.start_job(
        code="print('hi')",
        accelerator="A100",
        auto_stop_on_complete=True,
        owner="agent-A",
        account="a@example.com",
    )
    assert started["ok"] is True
    assert executed["count"] == 1


# ---------------------------------------------------------------------------
# 5. [P0-12] SecretScrubbingFilter scrubs record.exc_info tracebacks
# ---------------------------------------------------------------------------
def test_p0_12_secret_scrubbing_filter_scrubs_exc_info_and_exc_text(tmp_path: Path) -> None:
    settings.set_data_dir(tmp_path)
    secret_val = "sk-super-secret-token-987654321"
    secrets_vault.register_ephemeral_scrub_token("OPENAI_API_KEY", secret_val)

    filt = secrets_vault.SecretScrubbingFilter()
    formatter = logging.Formatter("%(levelname)s %(message)s")

    # Case 1: record with exc_info and no exc_text yet (standard logger.exception path)
    try:
        raise RuntimeError(f"Upstream rejected key={secret_val}")
    except RuntimeError:
        rec = logging.LogRecord(
            name="test",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="Call failed for %s",
            args=(secret_val,),
            exc_info=sys.exc_info(),
        )
    assert rec.exc_info is not None and rec.exc_text is None
    assert filt.filter(rec) is True
    assert rec.exc_info is None
    assert rec.exc_text is not None
    rendered = formatter.format(rec)
    assert secret_val not in rendered
    assert "***[REDACTED:OPENAI_API_KEY]***" in rendered
    assert "RuntimeError:" in rendered

    # Case 2: record with pre-populated exc_text still gets scrubbed
    rec2 = logging.LogRecord(
        name="test", level=logging.ERROR, pathname=__file__, lineno=2, msg="err", args=(), exc_info=None
    )
    rec2.exc_text = f"Traceback...\nValueError: leaked {secret_val}"
    assert filt.filter(rec2) is True
    assert secret_val not in (rec2.exc_text or "")
    assert "***[REDACTED:OPENAI_API_KEY]***" in (rec2.exc_text or "")


# ---------------------------------------------------------------------------
# 6. [P0-13] Shared notifications.py helper + watchdog & detached_jobs wiring
# ---------------------------------------------------------------------------
def test_p0_13_macos_notifications_helper_guards_and_delegation(monkeypatch: pytest.MonkeyPatch) -> None:
    spawned: list[list[str]] = []

    class _FakeProc:
        def wait(self) -> int:
            return 0

    def _fake_popen(cmd: list[str], **_kw: Any):
        spawned.append(list(cmd))
        return _FakeProc()

    monkeypatch.setattr(notifications.subprocess, "Popen", _fake_popen)

    # Under pytest (PYTEST_CURRENT_TEST is set), notifications MUST silently no-op
    assert os.environ.get("PYTEST_CURRENT_TEST")
    notifications.send_macos_notification("T", "B")
    watchdog._send_macos_notification("WT", "WB")
    detached_jobs._send_job_notification("JT", "JB")
    assert spawned == []

    # When PYTEST_CURRENT_TEST is unset, COLABHUB_DISABLE_NOTIFICATIONS=1 still suppresses
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("COLABHUB_DISABLE_NOTIFICATIONS", "1")
    monkeypatch.setattr(notifications.sys, "platform", "darwin")
    notifications.send_macos_notification("T", "B")
    assert spawned == []

    # On non-darwin platform, still suppresses
    monkeypatch.delenv("COLABHUB_DISABLE_NOTIFICATIONS", raising=False)
    monkeypatch.setattr(notifications.sys, "platform", "linux")
    notifications.send_macos_notification("T", "B")
    assert spawned == []

    # On darwin without suppression env vars, watchdog uses "Basso" and detached_jobs uses "Glass"
    monkeypatch.setattr(notifications.sys, "platform", "darwin")
    watchdog._send_macos_notification("Watchdog", "Body1")
    detached_jobs._send_job_notification("JobDone", "Body2")
    assert len(spawned) == 2
    assert 'sound name "Basso"' in spawned[0][-1]
    assert 'sound name "Glass"' in spawned[1][-1]


# ---------------------------------------------------------------------------
# 7. [P1-7] Cross-process RMW state merging, shutdown preservation & lock-free drive prune/cancel
# ---------------------------------------------------------------------------
def test_p1_7_ssh_and_drive_rmw_merge_shutdown_and_lock_free_teardown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "u@example.com",
            "accounts": {"u@example.com": {"id": "u@example.com", "email": "u@example.com", "label": "Main"}},
        }
    )

    monkeypatch.setattr(ssh_tunnel.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(ssh_tunnel, "_is_local_port_in_use", lambda _p: False)

    def _fake_run(cmd: list[str], **_kw: Any) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    class _FakeEng:
        def __init__(self, ep: str, name: str) -> None:
            self.ep = ep
            self.name = name

        def resolve_or_create_session(self, **_kw: Any):
            return SimpleNamespace(endpoint=self.ep, name=self.name, accelerator="L4"), False

    ctrl1 = ssh_tunnel.build_control_socket_path("ep-1")
    ctrl2 = ssh_tunnel.build_control_socket_path("ep-2")
    for c in (ctrl1, ctrl2):
        c.parent.mkdir(parents=True, exist_ok=True)
        c.write_text("", encoding="utf-8")
    priv = tmp_path / "id_ed25519"
    priv.write_text("k", encoding="utf-8")

    # Process A starts forward on ep-1
    ssh_a = ssh_tunnel.SshTunnelManager(engine=_FakeEng("ep-1", "vm-1"), run_cmd=_fake_run)
    monkeypatch.setattr(ssh_a, "_ensure_master", lambda *a, **kw: (ctrl1, priv))
    monkeypatch.setattr(ssh_a, "_is_master_alive", lambda _cp: True)
    ssh_a.start_forward(remote_port=6006, local_port=6006, session="vm-1", account="Main")

    # Process B (e.g. Daemon) starts with empty _forwards and calls shutdown(preserve_masters=True):
    # MUST NOT overwrite ssh_forwards.json with {}!
    ssh_b = ssh_tunnel.SshTunnelManager(engine=_FakeEng("ep-2", "vm-2"), run_cmd=_fake_run)
    ssh_b.shutdown(preserve_masters=True)
    disk_after_b_shutdown = json.loads((tmp_path / "ssh_forwards.json").read_text(encoding="utf-8"))["forwards"]
    assert "ep-1" in disk_after_b_shutdown

    # Process B adds forward on ep-2 -> RMW merge MUST preserve ep-1!
    monkeypatch.setattr(ssh_b, "_ensure_master", lambda *a, **kw: (ctrl2, priv))
    monkeypatch.setattr(ssh_b, "_is_master_alive", lambda _cp: True)
    ssh_b.start_forward(remote_port=8188, local_port=8188, session="vm-2", account="u@example.com")
    disk_merged = json.loads((tmp_path / "ssh_forwards.json").read_text(encoding="utf-8"))["forwards"]
    assert set(disk_merged.keys()) == {"ep-1", "ep-2"}

    # DriveMountManager RMW merge & lock-free prune_endpoints() / cancel_for_account()
    dm_a = drive_mount.DriveMountManager(
        engine=_FakeEng("ep-1", "vm-1"),
        get_credentials_for_account_fn=lambda _a: (None, None, None),
        get_user_email_fn=lambda _c: "",
    )
    dm_b = drive_mount.DriveMountManager(
        engine=_FakeEng("ep-2", "vm-2"),
        get_credentials_for_account_fn=lambda _a: (None, None, None),
        get_user_email_fn=lambda _c: "",
    )
    dm_a._mount_info_by_endpoint["ep-1"] = {
        "mount_path": "/content/drive",
        "account_id": "u@example.com",
        "session": "vm-1",
        "drive_account": "u@example.com",
        "mode": "dfs",
        "transport": "dfs_ssh",
        "read_only": True,
        "vm_port": 18050,
        "local_port": 50001,
    }
    dm_a._mounted_by_endpoint["ep-1"] = ("/content/drive", "u@example.com")
    dm_a._save_mounts_state(upsert_endpoints={"ep-1"})

    dm_b._mount_info_by_endpoint["ep-2"] = {
        "mount_path": "/content/drive",
        "account_id": "u@example.com",
        "session": "vm-2",
        "drive_account": "u@example.com",
        "mode": "dfs",
        "transport": "dfs_ssh",
        "read_only": False,
        "vm_port": 18051,
        "local_port": 50002,
    }
    dm_b._mounted_by_endpoint["ep-2"] = ("/content/drive", "u@example.com")
    dm_b._save_mounts_state(upsert_endpoints={"ep-2"})

    mounts_disk = json.loads((tmp_path / "drive_mounts.json").read_text(encoding="utf-8"))["mounts"]
    assert set(mounts_disk.keys()) == {"ep-1", "ep-2"}

    # Verify prune_endpoints() and cancel_for_account() NEVER hold dm_a._lock while calling clear_endpoint/teardown!
    lock_held_during_close: list[bool] = []

    class _ProbeSrv:
        port = 50001

        def close(self) -> None:
            # Probe from another thread whether dm_a._lock is held (RLock is re-entrant on same thread!)
            acquired = {"ok": False}

            def _try() -> None:
                got = dm_a._lock.acquire(blocking=False)
                acquired["ok"] = got
                if got:
                    dm_a._lock.release()

            t = threading.Thread(target=_try)
            t.start()
            t.join(timeout=2.0)
            lock_held_during_close.append(not acquired["ok"])

    dm_a._local_meta_servers["ep-1"] = _ProbeSrv()  # type: ignore[assignment]
    dm_a.prune_endpoints(active_endpoints={"ep-2"}, account_id="u@example.com")
    assert lock_held_during_close == [False]

    dm_b._local_meta_servers["ep-2"] = _ProbeSrv()  # type: ignore[assignment]
    # Also test cancel_for_account releases dm_b._lock before close
    lock_held_cancel: list[bool] = []

    class _ProbeSrvB:
        port = 50002

        def close(self) -> None:
            acquired = {"ok": False}

            def _try() -> None:
                got = dm_b._lock.acquire(blocking=False)
                acquired["ok"] = got
                if got:
                    dm_b._lock.release()

            t = threading.Thread(target=_try)
            t.start()
            t.join(timeout=2.0)
            lock_held_cancel.append(not acquired["ok"])

    dm_b._local_meta_servers["ep-2"] = _ProbeSrvB()  # type: ignore[assignment]
    dm_b.cancel_for_account("u@example.com")
    assert lock_held_cancel == [False]


# ---------------------------------------------------------------------------
# 8. [P1-8] KeepAliveManager._loop still runs _post_sweep_hook when daemon_active=True
# ---------------------------------------------------------------------------
def test_p1_8_keepalive_loop_runs_post_sweep_hook_when_daemon_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.set_data_dir(tmp_path)
    mgr = keepalive.KeepAliveManager(interval_seconds=240)
    sweeps_called = {"n": 0}
    post_hook_called = {"n": 0}

    monkeypatch.setattr("daemon.is_daemon_alive_and_fresh", lambda *_a, **_kw: True)
    monkeypatch.setattr(mgr, "run_sweep", lambda **_kw: (sweeps_called.__setitem__("n", sweeps_called["n"] + 1) or {"ok": True}))

    def _post() -> None:
        post_hook_called["n"] += 1
        mgr._stop_event.set()  # Exit loop cleanly after verifying first tick

    mgr.set_post_sweep_hook(_post)

    # Bypass initial 20s startup delay cleanly
    wait_calls = {"n": 0}
    orig_wait = mgr._stop_event.wait

    def _fast_wait(timeout: float | None = None) -> bool:
        wait_calls["n"] += 1
        if wait_calls["n"] == 1:
            return False  # Skip 20s startup sleep
        return orig_wait(0.01)

    monkeypatch.setattr(mgr._stop_event, "wait", _fast_wait)
    mgr._loop()

    assert sweeps_called["n"] == 0  # Cloud keepalive sweep skipped because daemon is active
    assert post_hook_called["n"] == 1  # Local post-sweep maintenance STILL ran!


# ---------------------------------------------------------------------------
# 9. [P1-9] ssh_bridge sets stdout_fd non-blocking
# ---------------------------------------------------------------------------
def test_p1_9_ssh_bridge_sets_stdout_nonblocking(monkeypatch: pytest.MonkeyPatch) -> None:
    set_calls: list[tuple[int, bool]] = []
    r_in, w_in = os.pipe()
    r_out, w_out = os.pipe()
    os.close(w_in)  # Immediate EOF on stdin so loop exits promptly

    try:
        fake_stdin = SimpleNamespace(buffer=SimpleNamespace(fileno=lambda: r_in))
        fake_stdout = SimpleNamespace(buffer=SimpleNamespace(fileno=lambda: w_out))
        monkeypatch.setattr(ssh_bridge.sys, "stdin", fake_stdin)
        monkeypatch.setattr(ssh_bridge.sys, "stdout", fake_stdout)

        orig_set_blocking = os.set_blocking

        def _spy_set_blocking(fd: int, blocking: bool) -> None:
            set_calls.append((fd, blocking))
            orig_set_blocking(fd, blocking)

        monkeypatch.setattr(ssh_bridge.os, "set_blocking", _spy_set_blocking)

        # Pair a real local socketpair for selector registration
        import socket

        s1, s2 = socket.socketpair()
        try:
            fake_ws = SimpleNamespace(
                sock=s1,
                cont_frame=SimpleNamespace(),
                close=lambda: None,
            )
            rc = ssh_bridge._bridge_stdio_websocket(fake_ws)  # type: ignore[arg-type]
            assert rc == 0
        finally:
            s1.close()
            s2.close()
    finally:
        os.close(r_in)
        os.close(r_out)
        os.close(w_out)

    assert (r_in, False) in set_calls
    assert (w_out, False) in set_calls


# ---------------------------------------------------------------------------
# 10. [P1-10] keepalive missing state != idle, busy fast-path & http_ok telemetry cache
# ---------------------------------------------------------------------------
def test_p1_10_keepalive_unknown_state_busy_fastpath_and_http_telemetry_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "u@example.com",
            "accounts": {"u@example.com": {"id": "u@example.com", "email": "u@example.com", "label": "U"}},
        }
    )

    # 1. Missing/unknown execution_state MUST NOT send execute_request (_agy_keepalive = 1)!
    sent_unknown: list[dict[str, Any]] = []

    class _ReplyWS:
        def send_text(self, text: str) -> None:
            sent_unknown.append(json.loads(text))

        def recv_text(self, timeout: float = 5.0) -> str:
            mid = sent_unknown[-1]["header"]["msg_id"]
            return json.dumps({"msg_type": "kernel_info_reply", "parent_header": {"msg_id": mid}, "content": {"status": "ok"}})

        def close(self) -> None:
            pass

    res_unk = keepalive.touch_kernel_via_websocket(
        "https://rt.example", "tok", {"id": "k-unk"}, ws_opener=lambda *a, **kw: _ReplyWS()
    )
    assert res_unk["mode"] == "kernel_info"
    assert sent_unknown[0]["header"]["msg_type"] == "kernel_info_request"

    # 2. Busy kernel MUST NOT wait 6s for FIFO shell reply and MUST return ok=True!
    class _BusyNoReplyWS:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        def send_text(self, text: str) -> None:
            self.sent.append(json.loads(text))

        def recv_text(self, timeout: float = 5.0) -> str | None:
            raise TimeoutError("shell FIFO busy")

        def close(self) -> None:
            pass

    t0 = time.monotonic()
    res_busy = keepalive.touch_kernel_via_websocket(
        "https://rt.example",
        "tok",
        {"id": "k-busy", "execution_state": "busy"},
        timeout=6.0,
        ws_opener=lambda *a, **kw: _BusyNoReplyWS(),
    )
    elapsed = time.monotonic() - t0
    assert res_busy["ok"] is True
    assert res_busy["mode"] == "kernel_info"
    assert elapsed < 1.5

    # 3. KeepAliveManager.run_sweep() MUST cache HTTP telemetry even when WS ping fails (res["ok"] is False)
    fake_asg = SimpleNamespace(
        endpoint="m-s-telem1",
        runtime_proxy_info=SimpleNamespace(url="https://rt.example", token="tok"),
    )
    monkeypatch.setattr(keepalive, "load_credentials_for_account", lambda account="": (object(), None, account))
    monkeypatch.setattr(keepalive, "create_colab_client", lambda creds, account_id=None: (None, object()))
    monkeypatch.setattr(keepalive, "list_assignments_with_retry", lambda *a, **kw: [fake_asg])

    mgr = keepalive.KeepAliveManager(
        ping_fn=lambda *a, **kw: {
            "ok": False,
            "http_ok": True,
            "endpoint": "m-s-telem1",
            "kernel_status": "busy",
            "jupyter_status": {"last_activity": "2027-01-01T00:00:00Z"},
            "resources": {"memory": {"totalBytes": 16_000_000_000}},
            "last_activity": "2027-01-01T00:00:00Z",
            "ws": {"ok": False, "error": "transient_ws"},
            "error": "ws:transient_ws",
        }
    )
    sweep_res = mgr.run_sweep(reason="test")
    assert sweep_res["ok"] is False
    cached = mgr.get_cached_telemetry("m-s-telem1")
    assert cached is not None
    assert cached["kernel_status"] == "busy"
    assert cached["resources"]["memory"]["totalBytes"] == 16_000_000_000


# ---------------------------------------------------------------------------
# 11. [P1-11] ssh_tunnel.start_forward resolves canonical account_id
# ---------------------------------------------------------------------------
def test_p1_11_ssh_start_forward_stores_canonical_account_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "alice@example.com",
            "accounts": {
                "alice@example.com": {"id": "alice@example.com", "email": "alice@example.com", "label": "主号"}
            },
        }
    )
    ctrl = ssh_tunnel.build_control_socket_path("m-s-canon")
    ctrl.parent.mkdir(parents=True, exist_ok=True)
    ctrl.write_text("", encoding="utf-8")
    priv = tmp_path / "id_ed25519"
    priv.write_text("k", encoding="utf-8")

    class _Eng:
        def resolve_or_create_session(self, **_kw: Any):
            return SimpleNamespace(endpoint="m-s-canon", name="gpu-1", accelerator="T4"), False

    monkeypatch.setattr(ssh_tunnel.shutil, "which", lambda n: f"/usr/bin/{n}")
    monkeypatch.setattr(ssh_tunnel, "_is_local_port_in_use", lambda _p: False)
    mgr = ssh_tunnel.SshTunnelManager(
        engine=_Eng(),
        run_cmd=lambda cmd, **_kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    monkeypatch.setattr(mgr, "_ensure_master", lambda *a, **kw: (ctrl, priv))
    monkeypatch.setattr(mgr, "_is_master_alive", lambda _cp: True)

    res = mgr.start_forward(remote_port=6006, local_port=6006, session="gpu-1", account="主号")
    assert res["forward"]["account_id"] == "alice@example.com"
    disk = json.loads((tmp_path / "ssh_forwards.json").read_text(encoding="utf-8"))["forwards"]
    assert disk["m-s-canon"][0]["account_id"] == "alice@example.com"


# ---------------------------------------------------------------------------
# 12. [P1-12] drive_mount.heal_mount puts isdir inside 8s subprocess & resolves canonical account_id
# ---------------------------------------------------------------------------
def test_p1_12_heal_mount_probe_runs_isdir_in_child_and_canonicalizes_account(tmp_path: Path) -> None:
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "owner@example.com",
            "accounts": {
                "owner@example.com": {"id": "owner@example.com", "email": "owner@example.com", "label": "Work"}
            },
        }
    )
    captured_code: list[str] = []

    class _Eng:
        def resolve_or_create_session(self, **_kw: Any):
            return SimpleNamespace(endpoint="m-s-heal1", name="gpu-1"), False

        def _execute_on_session(self, s, code, **_kw: Any):
            captured_code.append(code)
            return [{"output_type": "stream", "text": '__CM_DRIVE_HEAL__={"status": "healthy", "detail": "entries=3"}\n'}]

    dm = drive_mount.DriveMountManager(
        engine=_Eng(),
        get_credentials_for_account_fn=lambda _a: (None, None, None),
        get_user_email_fn=lambda _c: "",
    )
    res = dm.heal_mount(session="gpu-1", account="Work")
    assert res["ok"] is True and res["healthy"] is True

    # Parent script must NOT call os.path.isdir(...) before subprocess.run(..., timeout=8)!
    probe_src = captured_code[-1]
    compile(probe_src, "heal_probe.py", "exec")
    before_sub = probe_src.split("subprocess.run", 1)[0]
    assert "os.path.isdir(os.path.join(_mp" not in before_sub
    assert "timeout=8" in probe_src

    # Stored account_id must be canonical "owner@example.com", NOT raw "work"
    assert dm._mounted_by_endpoint["m-s-heal1"] == ("/content/drive", "owner@example.com")

    # Calling heal_mount with empty account preserves existing canonical account_id
    dm.heal_mount(session="gpu-1", account="")
    assert dm._mounted_by_endpoint["m-s-heal1"] == ("/content/drive", "owner@example.com")


# ---------------------------------------------------------------------------
# 13. [P1-13] VM watchdog wait_pre_shutdown_grace reloads state.json even at rem==0 & enforces unwarned buffer
# ---------------------------------------------------------------------------
def test_p1_13_vm_watchdog_reloads_state_at_rem_zero_and_enforces_unwarned_buffer(tmp_path: Path) -> None:
    compile(watchdog.VM_WATCHDOG_SCRIPT, "vm_watchdog.py", "exec")

    # Load VM_WATCHDOG_SCRIPT functions into an isolated namespace pointing BASE_DIR at tmp_path
    ns: dict[str, Any] = {"__name__": "vm_wd_test"}
    exec(watchdog.VM_WATCHDOG_SCRIPT, ns)
    ns["BASE_DIR"] = tmp_path
    ns["STATE_PATH"] = tmp_path / "state.json"
    ns["LOG_PATH"] = tmp_path / "watchdog.log"
    ns["PID_PATH"] = tmp_path / "watchdog.pid"

    now = time.time()
    # Case A: warning.json already exists for this deadline, rem == 0,
    #         BUT state.json on disk has incremented cancel_seq -> MUST reload and return False!
    dl = now - 5.0
    (tmp_path / "warning.json").write_text(
        json.dumps({"reason": "max_runtime_deadline", "deadline_epoch": dl, "shutdown_at": now}),
        encoding="utf-8",
    )
    (tmp_path / "state.json").write_text(
        json.dumps({"enabled": True, "deadline_epoch": dl, "cancel_seq": 2}),
        encoding="utf-8",
    )
    res_cancelled = ns["wait_pre_shutdown_grace"](
        "max_runtime_deadline",
        {"enabled": True, "deadline_epoch": dl, "cancel_seq": 1},
        grace_sec=0,
    )
    assert res_cancelled is False

    # Case B: warning.json NOT yet posted for this deadline, rem == 0 ->
    #         MUST enforce a cancel buffer (> 0s) and post warning.json before returning!
    (tmp_path / "warning.json").unlink(missing_ok=True)
    (tmp_path / "state.json").write_text(
        json.dumps({"enabled": True, "deadline_epoch": dl, "cancel_seq": 1, "pre_shutdown_grace_sec": 30}),
        encoding="utf-8",
    )
    slept: list[float] = []
    warn_seen: dict[str, Any] = {}

    def _fake_sleep(sec: float) -> None:
        slept.append(sec)
        # During the enforced buffer, warning.json MUST exist on disk; user cancels via extended deadline!
        wp = tmp_path / "warning.json"
        if wp.is_file():
            warn_seen.update(json.loads(wp.read_text(encoding="utf-8")))
        (tmp_path / "state.json").write_text(
            json.dumps({"enabled": True, "deadline_epoch": time.time() + 7200, "cancel_seq": 1}),
            encoding="utf-8",
        )

    fake_time = types.SimpleNamespace(time=time.time, sleep=_fake_sleep)
    ns["time"] = fake_time
    res_buffered = ns["wait_pre_shutdown_grace"](
        "max_runtime_deadline",
        {"enabled": True, "deadline_epoch": dl, "cancel_seq": 1, "pre_shutdown_grace_sec": 30},
        grace_sec=0,
    )
    assert res_buffered is False
    assert len(slept) >= 1
    assert warn_seen.get("reason") == "max_runtime_deadline"
    assert float(warn_seen.get("shutdown_at", 0)) > now + 20.0


# ---------------------------------------------------------------------------
# 14. [P2-7a] keepalive urgent_pending hook key & __main__ watchdog check
# ---------------------------------------------------------------------------
def test_p2_7a_keepalive_checks_urgent_pending_and_main_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "u@example.com",
            "accounts": {"u@example.com": {"id": "u@example.com", "email": "u@example.com"}},
        }
    )

    monkeypatch.setattr(keepalive, "load_credentials_for_account", lambda account="": (object(), None, account))
    monkeypatch.setattr(keepalive, "create_colab_client", lambda creds, account_id=None: (None, object()))
    monkeypatch.setattr(keepalive, "list_assignments_with_retry", lambda *a, **kw: [])

    mgr = keepalive.KeepAliveManager()
    mgr.set_cost_breaker_hook(lambda _aid, _c, _asgs: {"urgent_pending": True})
    res = mgr.run_sweep(reason="test")
    assert res["urgent_pending"] is True

    # _has_urgent_watchdog_pending checks sys.modules["__main__"] when "server" is absent
    fake_main = types.SimpleNamespace(
        watchdog_manager=types.SimpleNamespace(has_urgent_pending=lambda: True)
    )
    monkeypatch.delitem(sys.modules, "server", raising=False)
    monkeypatch.setitem(sys.modules, "__main__", fake_main)
    assert keepalive._has_urgent_watchdog_pending(settings_data={}) is True


# ---------------------------------------------------------------------------
# 15. [P2-7b] Persist local_port in drive_mounts.json, cancel stale -R & recycle ControlMaster on failure
# ---------------------------------------------------------------------------
def test_p2_7b_drive_local_port_persists_and_ssh_recycles_master_on_reverse_bind_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.set_data_dir(tmp_path)
    cmds: list[list[str]] = []
    ensure_forces: list[bool] = []
    forward_attempts = {"n": 0}

    ctrl_sock = ssh_tunnel.build_control_socket_path("m-s-rev-rec")
    ctrl_sock.parent.mkdir(parents=True, exist_ok=True)
    ctrl_sock.write_text("", encoding="utf-8")
    priv_key = tmp_path / "id_ed25519"
    priv_key.write_text("k", encoding="utf-8")

    def _fake_run(cmd: list[str], **_kw: Any) -> SimpleNamespace:
        cmds.append(list(cmd))
        if "-O" in cmd and "forward" in cmd and "-R" in cmd:
            forward_attempts["n"] += 1
            if forward_attempts["n"] == 1:
                return SimpleNamespace(returncode=255, stdout="", stderr="Error: remote port forwarding failed")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    class _Eng:
        def resolve_or_create_session(self, **_kw: Any):
            return SimpleNamespace(endpoint="m-s-rev-rec", name="gpu-1"), False

    monkeypatch.setattr(ssh_tunnel.shutil, "which", lambda n: f"/usr/bin/{n}")
    ssh_mgr = ssh_tunnel.SshTunnelManager(engine=_Eng(), run_cmd=_fake_run)

    def _fake_ensure(sess: Any, *, force: bool = False, **_kw: Any):
        ensure_forces.append(force)
        return ctrl_sock, priv_key

    monkeypatch.setattr(ssh_mgr, "_ensure_master", _fake_ensure)

    # Seed drive_mounts.json with persisted old local_port=51234
    (tmp_path / "drive_mounts.json").write_text(
        json.dumps(
            {
                "version": 1,
                "updated_at": time.time(),
                "mounts": {
                    "m-s-rev-rec": {
                        "endpoint": "m-s-rev-rec",
                        "mount_path": "/content/drive",
                        "account_id": "u@example.com",
                        "session": "gpu-1",
                        "drive_account": "u@example.com",
                        "mode": "dfs",
                        "transport": "dfs_ssh",
                        "read_only": True,
                        "vm_port": 18099,
                        "local_port": 51234,
                        "saved_at": time.time(),
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    dm = drive_mount.DriveMountManager(
        engine=_Eng(),
        get_credentials_for_account_fn=lambda _a: (None, None, "u@example.com"),
        get_user_email_fn=lambda _c: "u@example.com",
        ssh_tunnel_manager=ssh_mgr,
        mint_token_fn=lambda acct, force_refresh=False: {
            "access_token": "tok",
            "expires_at": time.time() + 3600,
            "expires_in": 3600,
            "user_id": "1",
            "email": acct,
            "scopes": ["openid"],
        },
    )
    try:
        restored = dm.restore_from_disk(reattach_tunnels=True, sync=True)
        assert restored["reattached"] == ["m-s-rev-rec"]
        # 1. Cancelled stale -R forward with persisted old local_port=51234
        assert any(
            "-O" in c and "cancel" in c and "-R" in c and "127.0.0.1:18099:127.0.0.1:51234" in c
            for c in cmds
        )
        # 2. Recycled ControlMaster with force=True on first -R bind conflict and retried once
        assert ensure_forces == [False, True]
        assert forward_attempts["n"] == 2
        # 3. Persisted new local_port back into drive_mounts.json
        saved = json.loads((tmp_path / "drive_mounts.json").read_text(encoding="utf-8"))["mounts"]["m-s-rev-rec"]
        assert isinstance(saved["local_port"], int) and saved["local_port"] != 51234
    finally:
        dm.shutdown()


# ---------------------------------------------------------------------------
# 16. [P2-7c] list_assignments_with_retry restores _active_list_timeout on original target_client
# ---------------------------------------------------------------------------
def test_p2_7c_list_assignments_with_retry_cleans_timeout_on_original_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _OriginalClient:
        def __init__(self) -> None:
            self.session = SimpleNamespace(request=lambda *a, **kw: None)

        def _list_assignments_public_v1beta(self) -> list[Any]:
            return []

        def list_assignments(self) -> list[Any]:
            raise ConnectionError("remote end closed connection")

    class _ReplacementClient:
        def __init__(self, *a: Any, **kw: Any) -> None:
            self.session = SimpleNamespace(request=lambda *a, **kw: None)

        def _list_assignments_public_v1beta(self) -> list[Any]:
            return []

        def list_assignments(self) -> list[Any]:
            return ["ok-assignment"]

    orig = _OriginalClient()
    assert not hasattr(orig, "_active_list_timeout")

    monkeypatch.setattr(auth_adapter, "_get_or_create_session", lambda *a, **kw: SimpleNamespace(request=lambda *a, **kw: None))
    monkeypatch.setattr(auth_adapter, "DualEngineClient", _ReplacementClient)
    monkeypatch.setattr(auth_adapter.time, "sleep", lambda _s: None)

    res = auth_adapter.list_assignments_with_retry(
        orig, creds=SimpleNamespace(token="t"), account_id="u@example.com", max_retries=1, total_budget=10.0
    )
    assert res == ["ok-assignment"]
    # Original client MUST NOT have leaked _active_list_timeout after rotating cur_client!
    assert not hasattr(orig, "_active_list_timeout")


# ---------------------------------------------------------------------------
# 17. [P2-7d] resolve_or_create_session matches Public API runtime_name instead of creating duplicate
# ---------------------------------------------------------------------------
def test_p2_7d_resolve_or_create_session_matches_runtime_name(tmp_path: Path) -> None:
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "u@example.com",
            "accounts": {
                "u@example.com": {
                    "id": "u@example.com",
                    "email": "u@example.com",
                    "runtime_names_map": {"m-s-existing1": "runtimes/r-mapped1"},
                }
            },
        }
    )

    asg1 = ListedAssignment(
        endpoint="m-s-existing1",
        accelerator=Accelerator.L4,
        variant=1,
        machineShape=0,
        runtimeProxyInfo=RuntimeProxyInfo(token="t1", tokenExpiresInSeconds=3600, url="https://rt1"),
    )
    asg2 = ListedAssignment(
        endpoint="m-s-existing2",
        accelerator=Accelerator.A100,
        variant=1,
        machineShape=0,
        runtimeProxyInfo=RuntimeProxyInfo(token="t2", tokenExpiresInSeconds=3600, url="https://rt2"),
    )
    object.__setattr__(asg2, "runtime_name", "runtimes/r-attr2")

    class _FakeClient:
        def list_assignments(self) -> list[Any]:
            return [asg1, asg2]

    created_calls = {"n": 0}
    eng = ColabEngine(
        get_credentials=lambda: (SimpleNamespace(token="c"), None),
        get_data_dir=settings.get_data_dir,
        load_settings=settings.load_settings,
        save_settings=settings.save_settings,
        get_credentials_for_account=lambda _a: (SimpleNamespace(token="c"), None, "u@example.com"),
    )
    eng._require_client = lambda account="": (_FakeClient(), "u@example.com")  # type: ignore[method-assign]
    eng.create_runtime = lambda **kw: (created_calls.__setitem__("n", created_calls["n"] + 1) or SessionState(name="dup", endpoint="m-s-dup", accelerator="CPU"))  # type: ignore[method-assign]

    # Match via persisted runtime_names_map (full and bare forms)
    s1a, c1a = eng.resolve_or_create_session(session="runtimes/r-mapped1", auto_create=True, account="u@example.com")
    s1b, c1b = eng.resolve_or_create_session(session="r-mapped1", auto_create=True, account="u@example.com")
    assert s1a.endpoint == "m-s-existing1" and c1a is False
    assert s1b.endpoint == "m-s-existing1" and c1b is False

    # Match via assignment.runtime_name attribute (full and bare forms)
    s2a, c2a = eng.resolve_or_create_session(session="runtimes/r-attr2", auto_create=True, account="u@example.com")
    s2b, c2b = eng.resolve_or_create_session(session="r-attr2", auto_create=True, account="u@example.com")
    assert s2a.endpoint == "m-s-existing2" and c2a is False
    assert s2b.endpoint == "m-s-existing2" and c2b is False

    assert created_calls["n"] == 0


# ---------------------------------------------------------------------------
# 18. [P2-7e] drive_mount remote script closes log FDs with context managers
# ---------------------------------------------------------------------------
def test_p2_7e_dfs_mount_script_closes_log_file_descriptors() -> None:
    script = drive_mount._build_dfs_mount_script(
        mount_path="/content/drive",
        transport="dfs_push",
        read_only=False,
        force_remount=True,
        purge_state=False,
        timeout_sec=30,
        vm_port=18112,
        push_init_payload={"access_token": "tok", "expires_at": time.time() + 3600, "shim_secret": "s"},
    )
    compile(script, "dfs_mount_push.py", "exec")
    assert "with open('/tmp/colabhub_dfs_shim.log', 'w') as _slog:" in script
    assert "with open('/tmp/colabhub_dfs_drive.log', 'w') as _dlog:" in script
    assert "stdout=open(" not in script
    assert "_dlog = open(" not in script


# ---------------------------------------------------------------------------
# 19. [P2-9c] watchdog synthetic wd_view dicts include keep_local_dir
# ---------------------------------------------------------------------------
def test_p2_9c_watchdog_synthetic_wd_view_includes_keep_local_dir(tmp_path: Path) -> None:
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "u@example.com",
            "accounts": {"u@example.com": {"id": "u@example.com", "email": "u@example.com"}},
            "default_spending_cap_cu": 25.0,
            "default_keep_local_dir": "/tmp/my_local_keep",
        }
    )

    wd = watchdog.WatchdogManager(SimpleNamespace(), notify_fn=lambda _t, _b: None)

    # Synthetic view 1: no per-endpoint policy, spending cap active
    asgs1 = [{"endpoint": "m-s-syn1", "name": "gpu-1", "hardware": "L4", "rate_hourly": 2.0}]
    wd.evaluate_cost_breakers(asgs1, {"balance": 100.0}, account_id="u@example.com", now_ts=1_800_000_000.0)
    assert asgs1[0]["watchdog"]["keep_local_dir"] == "/tmp/my_local_keep"

    # Synthetic view 2: no spending cap / no balance floor / no per-endpoint policy, only quiet_hours warning active
    settings.save_settings(
        {
            "active_account": "u@example.com",
            "accounts": {"u@example.com": {"id": "u@example.com", "email": "u@example.com"}},
            "default_spending_cap_cu": 0.0,
            "default_keep_local_dir": "/tmp/quiet_keep_dir",
            "quiet_hours_enabled": True,
            "quiet_hours_start": "00:00",
            "quiet_hours_end": "23:59",
        }
    )
    asgs2 = [{"endpoint": "m-s-syn2", "name": "gpu-2", "hardware": "L4", "rate_hourly": 2.0}]
    wd.evaluate_cost_breakers(asgs2, {"balance": 100.0}, account_id="u@example.com", now_ts=1_800_000_000.0)
    assert asgs2[0]["watchdog"]["keep_local_dir"] == "/tmp/quiet_keep_dir"
