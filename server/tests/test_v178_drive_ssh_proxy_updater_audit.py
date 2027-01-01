"""Comprehensive regression tests for v1.7.8 audit fixes across DriveFS, SSH, PTY, file transfer, proxy, secrets, settings, updater & packaging."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests

SERVER_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SERVER_DIR.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import drive_mount  # noqa: E402
import file_transfer  # noqa: E402
import proxy_detect  # noqa: E402
import proxy_tunnel  # noqa: E402
import secrets_vault  # noqa: E402
import settings  # noqa: E402
import ssh_bridge  # noqa: E402
import ssh_tunnel  # noqa: E402
import terminal_pty  # noqa: E402
import updater  # noqa: E402


# ---------------------------------------------------------------------------
# 1. [P0-5] _execute_silent() only wraps inspect.signature(), NEVER retries on error
# ---------------------------------------------------------------------------
def test_p0_5_execute_silent_propagates_errors_without_retrying_with_history() -> None:
    calls: list[dict[str, Any]] = []

    class _FailClosedEngine:
        def _execute_on_session(
            self,
            s: Any,
            code: str,
            label: str = "",
            timeout: float = 30.0,
            account: str = "",
            no_history: bool = False,
        ) -> list[dict[str, Any]]:
            calls.append({"no_history": no_history, "label": label})
            raise RuntimeError("store_history=False refused by kernel")

    mgr = drive_mount.DriveMountManager(
        engine=_FailClosedEngine(),
        get_credentials_for_account_fn=lambda _a: (None, None, None),
        get_user_email_fn=lambda _c: "",
    )
    with pytest.raises(RuntimeError, match="store_history=False refused"):
        mgr._execute_silent(
            SimpleNamespace(endpoint="m-s-p05"),
            "print('secret')",
            label="drive-dfs-mount",
            timeout=15.0,
            account="u@example.com",
        )
    # MUST have called _execute_on_session ONLY ONCE with no_history=True (never retried with no_history=False!)
    assert calls == [{"no_history": True, "label": "drive-dfs-mount"}]


# ---------------------------------------------------------------------------
# 2. [P1-3] drive_mount.restore_from_disk() syncs changed metadata & prunes unmounted endpoints
# ---------------------------------------------------------------------------
def test_p1_3_drive_restore_from_disk_syncs_updates_and_prunes_unmounted(tmp_path: Path) -> None:
    settings.set_data_dir(tmp_path)

    class _FakeMetaSrv:
        def __init__(self, port: int, drive_account: str) -> None:
            self.port = port
            self._drive_account = drive_account
            self.closed = False

        def close(self) -> None:
            self.closed = True

    cancelled: list[tuple[str, int | None, int | None]] = []

    class _FakeSsh:
        def stop_reverse_forward(
            self, endpoint: str, *, remote_port: int | None = None, local_port: int | None = None
        ) -> dict[str, Any]:
            cancelled.append((endpoint, remote_port, local_port))
            return {"ok": True}

    mgr = drive_mount.DriveMountManager(
        engine=SimpleNamespace(),
        get_credentials_for_account_fn=lambda _a: (None, None, None),
        get_user_email_fn=lambda _c: "",
        ssh_tunnel_manager=_FakeSsh(),
    )

    srv_ep1 = _FakeMetaSrv(51001, "old@example.com")
    srv_ep2 = _FakeMetaSrv(51002, "old@example.com")
    mgr._mounted_by_endpoint["ep-1"] = ("/content/drive", "comp@example.com")
    mgr._mount_info_by_endpoint["ep-1"] = {
        "mount_path": "/content/drive",
        "account_id": "comp@example.com",
        "session": "gpu-1",
        "drive_account": "old@example.com",
        "mode": "dfs",
        "transport": "dfs_ssh",
        "read_only": False,
        "vm_port": 18101,
        "local_port": 51001,
        "shim_secret": "old-sec",
        "token_expires_at": None,
        "mounted_at": "2027-01-01T00:00:00+00:00",
    }
    mgr._local_meta_servers["ep-1"] = srv_ep1  # type: ignore[assignment]

    mgr._mounted_by_endpoint["ep-2"] = ("/content/drive", "comp@example.com")
    mgr._mount_info_by_endpoint["ep-2"] = {
        "mount_path": "/content/drive",
        "account_id": "comp@example.com",
        "session": "gpu-2",
        "drive_account": "old@example.com",
        "mode": "dfs",
        "transport": "dfs_ssh",
        "read_only": False,
        "vm_port": 18102,
        "local_port": 51002,
        "shim_secret": None,
        "token_expires_at": None,
        "mounted_at": "2027-01-01T00:00:00+00:00",
    }
    mgr._local_meta_servers["ep-2"] = srv_ep2  # type: ignore[assignment]

    # Sibling MCP remounted ep-1 with new drive_account/read_only/shim_secret/mounted_at and unmounted ep-2
    (tmp_path / "drive_mounts.json").write_text(
        json.dumps(
            {
                "version": 1,
                "updated_at": time.time(),
                "mounts": {
                    "ep-1": {
                        "endpoint": "ep-1",
                        "mount_path": "/mnt/new_drive",
                        "account_id": "comp@example.com",
                        "session": "gpu-1",
                        "drive_account": "new@example.com",
                        "mode": "dfs",
                        "transport": "dfs_push",
                        "read_only": True,
                        "vm_port": 18112,
                        "local_port": None,
                        "shim_secret": "new-sec",
                        "token_expires_at": time.time() + 3000,
                        "mounted_at": "2027-01-01T00:10:00+00:00",
                        "saved_at": time.time(),
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    res = mgr.restore_from_disk(reattach_tunnels=False)
    assert res["updated"] == 1
    assert res["pruned"] == 1
    assert srv_ep1.closed is True
    assert srv_ep2.closed is True
    assert "ep-1" not in mgr._local_meta_servers
    assert "ep-2" not in mgr._mount_info_by_endpoint
    assert "ep-2" not in mgr._mounted_by_endpoint

    info1 = mgr._mount_info_by_endpoint["ep-1"]
    assert info1["drive_account"] == "new@example.com"
    assert info1["read_only"] is True
    assert info1["shim_secret"] == "new-sec"
    assert info1["mount_path"] == "/mnt/new_drive"
    assert mgr.get_mounted_path("ep-1") == "/mnt/new_drive"

    # Sibling unmounts the last remaining mount (mounts: {}) -> restore_from_disk prunes ep-1 too
    (tmp_path / "drive_mounts.json").write_text(
        json.dumps({"version": 1, "updated_at": time.time(), "mounts": {}}),
        encoding="utf-8",
    )
    res2 = mgr.restore_from_disk(reattach_tunnels=False)
    assert res2["pruned"] == 1
    assert mgr.get_mount_info("ep-1") is None
    assert mgr.get_mounted_path("ep-1") is None

    # teardown_local_tunnels_only clears in-memory mount cache without deleting drive_mounts.json
    (tmp_path / "drive_mounts.json").write_text(
        json.dumps(
            {
                "version": 1,
                "updated_at": time.time(),
                "mounts": {
                    "ep-3": {
                        "endpoint": "ep-3",
                        "mount_path": "/content/drive",
                        "account_id": "comp@example.com",
                        "session": "gpu-3",
                        "drive_account": "new@example.com",
                        "mode": "dfs",
                        "transport": "dfs_push",
                        "read_only": True,
                        "mounted_at": "2027-01-01T00:20:00+00:00",
                        "saved_at": time.time(),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    mgr.restore_from_disk(reattach_tunnels=False)
    assert mgr.get_mount_info("ep-3") is not None
    mgr.teardown_local_tunnels_only()
    assert mgr.get_mount_info("ep-3") is None
    assert "ep-3" in json.loads((tmp_path / "drive_mounts.json").read_text(encoding="utf-8"))["mounts"]


# ---------------------------------------------------------------------------
# 3. [P1-4] SshTunnelManager.yield_to_primary() & restore_from_disk() prunes deleted forwards
# ---------------------------------------------------------------------------
def test_p1_4_ssh_yield_to_primary_and_restore_from_disk_prunes_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.set_data_dir(tmp_path)
    cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kw: Any) -> SimpleNamespace:
        cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(ssh_tunnel.shutil, "which", lambda n: f"/usr/bin/{n}")
    mgr = ssh_tunnel.SshTunnelManager(engine=SimpleNamespace(), run_cmd=_fake_run)

    cp1 = ssh_tunnel.build_control_socket_path("ep-1")
    cp1.parent.mkdir(parents=True, exist_ok=True)
    cp1.write_text("", encoding="utf-8")

    # Populate in-memory forwards + disk state
    mgr._masters["ep-1"] = cp1
    mgr._forwards["ep-1"] = {
        6006: {"endpoint": "ep-1", "session": "s1", "local_port": 6006, "remote_port": 6006, "control_path": str(cp1)},
        7860: {"endpoint": "ep-1", "session": "s1", "local_port": 7860, "remote_port": 7860, "control_path": str(cp1)},
    }
    mgr._forwards["ep-2"] = {
        8000: {"endpoint": "ep-2", "session": "s2", "local_port": 8000, "remote_port": 8000},
    }
    mgr._reverse_forwards["ep-1"] = {18100: {"endpoint": "ep-1", "remote_port": 18100, "local_port": 51000}}

    # Sibling deleted 7860 from ep-1 and deleted ep-2 completely in ssh_forwards.json
    (tmp_path / "ssh_forwards.json").write_text(
        json.dumps(
            {
                "version": 1,
                "updated_at": time.time(),
                "forwards": {
                    "ep-1": [
                        {
                            "endpoint": "ep-1",
                            "session": "s1",
                            "local_port": 6006,
                            "remote_port": 6006,
                            "saved_at": time.time(),
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(mgr, "_is_master_alive", lambda _cp: True)
    res = mgr.restore_from_disk(reestablish=False)
    assert res["pruned"] == 2
    assert list(mgr._forwards.keys()) == ["ep-1"]
    assert list(mgr._forwards["ep-1"].keys()) == [6006]

    # Now yield_to_primary() clears in-memory state WITHOUT exiting ControlMaster or modifying disk
    cmds.clear()
    mgr.yield_to_primary()
    assert mgr._forwards == {}
    assert mgr._reverse_forwards == {}
    assert mgr._masters == {}
    assert cmds == []
    assert cp1.exists()

    # Sibling clears ssh_forwards.json to {}; calling shutdown(preserve_masters=True) MUST NOT resurrect!
    (tmp_path / "ssh_forwards.json").write_text(
        json.dumps({"version": 1, "updated_at": time.time(), "forwards": {}}),
        encoding="utf-8",
    )
    mgr.shutdown(preserve_masters=True)
    assert json.loads((tmp_path / "ssh_forwards.json").read_text(encoding="utf-8"))["forwards"] == {}


# ---------------------------------------------------------------------------
# 4. [P1-5] secrets_vault.get_enabled_secrets() auto-reloads when settings.json changes cross-process
# ---------------------------------------------------------------------------
def test_p1_5_secrets_vault_auto_reloads_on_cross_process_settings_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.set_data_dir(tmp_path)
    secrets_vault.invalidate_secrets_cache()

    fake_kr: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(secrets_vault.keyring, "get_password", lambda svc, k: fake_kr.get((svc, k)))
    monkeypatch.setattr(secrets_vault.keyring, "set_password", lambda svc, k, v: fake_kr.__setitem__((svc, k), v))
    monkeypatch.setattr(secrets_vault.keyring, "delete_password", lambda svc, k: fake_kr.pop((svc, k), None))

    secrets_vault.set_secret("HF_TOKEN", "hf_initial_secret_111111")
    assert secrets_vault.get_enabled_secrets() == {"HF_TOKEN": "hf_initial_secret_111111"}

    # Simulate sibling MCP process rotating HF_TOKEN in Keychain + settings.json (WITHOUT invalidate_secrets_cache!)
    fake_kr[(secrets_vault.SECRETS_KEYRING_SERVICE, "HF_TOKEN")] = "hf_rotated_secret_222222"
    settings.atomic_write_json(
        settings.settings_path(),
        {
            "secrets_meta": {
                "HF_TOKEN": {
                    "masked": "hf_••••2222",
                    "enabled": True,
                    "note": "",
                    "updated_at": "2027-01-01T00:05:00+00:00",
                }
            }
        },
    )
    assert secrets_vault.get_enabled_secrets() == {"HF_TOKEN": "hf_rotated_secret_222222"}

    # Simulate sibling disabling HF_TOKEN in settings.json
    settings.atomic_write_json(
        settings.settings_path(),
        {
            "secrets_meta": {
                "HF_TOKEN": {
                    "masked": "hf_••••2222",
                    "enabled": False,
                    "note": "",
                    "updated_at": "2027-01-01T00:06:00+00:00",
                }
            }
        },
    )
    assert secrets_vault.get_enabled_secrets() == {}

    # Simulate sibling adding WANDB_API_KEY
    fake_kr[(secrets_vault.SECRETS_KEYRING_SERVICE, "WANDB_API_KEY")] = "wandb_added_secret_333333"
    settings.atomic_write_json(
        settings.settings_path(),
        {
            "secrets_meta": {
                "WANDB_API_KEY": {
                    "masked": "wan••••3333",
                    "enabled": True,
                    "note": "",
                    "updated_at": "2027-01-01T00:07:00+00:00",
                }
            }
        },
    )
    assert secrets_vault.get_enabled_secrets() == {"WANDB_API_KEY": "wandb_added_secret_333333"}
    secrets_vault.invalidate_secrets_cache()


# ---------------------------------------------------------------------------
# 5. [P1-23] refresh_expiring_shims() checks output_type == "error" before advancing token_expires_at
# ---------------------------------------------------------------------------
def test_p1_23_refresh_expiring_shims_rejects_remote_error_output(tmp_path: Path) -> None:
    settings.set_data_dir(tmp_path)
    next_outputs: dict[str, list[dict[str, Any]]] = {
        "val": [{"output_type": "error", "ename": "URLError", "evalue": "Connection refused"}]
    }

    class _FakeEng:
        def resolve_or_create_session(self, **_kw: Any):
            return SimpleNamespace(endpoint="m-s-push1", name="gpu-1"), False

        def _execute_on_session(self, s, code, label="", timeout=15.0, account="", no_history=False):
            return list(next_outputs["val"])

    now = time.time()
    initial_exp = now + 120.0
    mgr = drive_mount.DriveMountManager(
        engine=_FakeEng(),
        get_credentials_for_account_fn=lambda _a: (None, None, "u@example.com"),
        get_user_email_fn=lambda _c: "u@example.com",
        mint_token_fn=lambda acct, force_refresh=False: {
            "access_token": "ya29.fresh",
            "expires_at": now + 3600.0,
        },
    )
    mgr._mount_info_by_endpoint["m-s-push1"] = {
        "mount_path": "/content/drive",
        "account_id": "u@example.com",
        "session": "gpu-1",
        "drive_account": "u@example.com",
        "mode": "dfs",
        "transport": "dfs_push",
        "read_only": False,
        "vm_port": 18112,
        "shim_secret": "shim-sec-123",
        "token_expires_at": initial_exp,
    }

    # Remote execution returns error output -> MUST record error and NOT advance token_expires_at!
    r_err = mgr.refresh_expiring_shims(include_dfs_ssh=False, reload_from_disk=False)
    assert r_err["refreshed"] == 0
    assert len(r_err["errors"]) == 1
    assert "URLError" in r_err["errors"][0]
    assert mgr._mount_info_by_endpoint["m-s-push1"]["token_expires_at"] == pytest.approx(initial_exp)

    # Remote execution succeeds -> advances token_expires_at & increments refreshed
    next_outputs["val"] = []
    r_ok = mgr.refresh_expiring_shims(include_dfs_ssh=False, reload_from_disk=False)
    assert r_ok["refreshed"] == 1
    assert r_ok["errors"] == []
    assert mgr._mount_info_by_endpoint["m-s-push1"]["token_expires_at"] > now + 3500.0


# ---------------------------------------------------------------------------
# 6. [P1-24] _ensure_master(force=True) exits before unlink; recycle re-applies tracked -L forwards
# ---------------------------------------------------------------------------
def test_p1_24_ensure_master_force_exits_first_and_recycle_reapplies_local_forwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.set_data_dir(tmp_path)
    monkeypatch.setattr(ssh_tunnel.shutil, "which", lambda n: f"/usr/bin/{n}")
    monkeypatch.setattr(ssh_tunnel, "_is_local_port_in_use", lambda _p: False)

    priv = tmp_path / "id_ed25519"
    priv.write_text("k", encoding="utf-8")
    monkeypatch.setattr(ssh_tunnel, "ensure_ssh_keypair", lambda _id="": (priv, "ssh-ed25519 AAAA"))

    ep = "m-s-p124"
    cp = ssh_tunnel.build_control_socket_path(ep)
    cp.parent.mkdir(parents=True, exist_ok=True)
    cp.write_text("live-sock", encoding="utf-8")

    events: list[tuple[str, Any]] = []
    rev_attempts = {"n": 0}

    def _fake_run(cmd: list[str], **_kw: Any) -> SimpleNamespace:
        if "-O" in cmd:
            op = cmd[cmd.index("-O") + 1]
            if op == "exit":
                events.append(("exit", cp.exists()))
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if op == "check":
                return SimpleNamespace(returncode=0 if cp.exists() else 1, stdout="", stderr="")
            if op == "forward" and "-R" in cmd:
                rev_attempts["n"] += 1
                events.append(("forward_R", rev_attempts["n"]))
                if rev_attempts["n"] == 1:
                    return SimpleNamespace(returncode=255, stdout="", stderr="remote forward failed")
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if op == "forward" and "-L" in cmd:
                spec = cmd[cmd.index("-L") + 1]
                events.append(("forward_L", spec))
                if ":7860:" in spec:
                    return SimpleNamespace(returncode=255, stdout="", stderr="port 7860 bind failed")
                return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "-M" in cmd:
            events.append(("start_master", "BatchMode=yes" in cmd))
            cp.write_text("new-sock", encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    class _Eng:
        def resolve_or_create_session(self, **_kw: Any):
            return SimpleNamespace(endpoint=ep, name="gpu-1", accelerator="L4"), False

        def _execute_on_session(self, *a: Any, **kw: Any):
            return []

    mgr = ssh_tunnel.SshTunnelManager(engine=_Eng(), run_cmd=_fake_run)

    # Part A: _ensure_master(force=True) MUST send `-O exit` while socket still exists, before unlinking & starting new master
    mgr._ensure_master(SimpleNamespace(endpoint=ep, name="gpu-1"), force=True)
    assert ("exit", True) in events
    exit_idx = events.index(("exit", True))
    start_idx = next(i for i, e in enumerate(events) if e[0] == "start_master")
    assert exit_idx < start_idx
    assert events[start_idx] == ("start_master", True)  # also verifies BatchMode=yes!

    # Part B: Track two -L forwards (6006 will succeed on reapply, 7860 will fail on reapply)
    mgr._forwards[ep] = {
        6006: {"endpoint": ep, "session": "gpu-1", "local_port": 6006, "remote_port": 6006, "control_path": str(cp)},
        7860: {"endpoint": ep, "session": "gpu-1", "local_port": 7860, "remote_port": 7860, "control_path": str(cp)},
    }
    mgr._save_forwards_state(upsert_endpoints={ep})

    events.clear()
    mgr.start_reverse_forward(
        remote_port=18200,
        local_port=52000,
        session_state=SimpleNamespace(endpoint=ep, name="gpu-1"),
    )
    # Both tracked -L forwards were attempted on the recycled master
    assert ("forward_L", "127.0.0.1:6006:127.0.0.1:6006") in events
    assert ("forward_L", "127.0.0.1:7860:127.0.0.1:7860") in events
    # 6006 survived, 7860 was pruned from memory AND disk so list_forwards() never lies!
    live_ports = [f["local_port"] for f in mgr.list_forwards()]
    assert live_ports == [6006]
    disk_ports = [
        f["local_port"]
        for f in json.loads((tmp_path / "ssh_forwards.json").read_text(encoding="utf-8"))["forwards"][ep]
    ]
    assert disk_ports == [6006]

    # Part C: start_forward(..., force=True) forces recycle instead of returning already_active=True
    events.clear()
    res_force = mgr.start_forward(remote_port=6006, local_port=6006, session="gpu-1", force=True)
    assert res_force.get("already_active") is not True
    assert any(e[0] == "start_master" for e in events)
    assert ("forward_L", "127.0.0.1:6006:127.0.0.1:6006") in events


# ---------------------------------------------------------------------------
# 7. [P1-25] prune_endpoints() sends ssh -O exit and unlinks ControlPath socket
# ---------------------------------------------------------------------------
def test_p1_25_prune_endpoints_exits_control_master_and_unlinks_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.set_data_dir(tmp_path)
    monkeypatch.setattr(ssh_tunnel.shutil, "which", lambda n: f"/usr/bin/{n}")

    exited_sockets: list[str] = []

    def _fake_run(cmd: list[str], **_kw: Any) -> SimpleNamespace:
        if "-O" in cmd and "exit" in cmd and "-S" in cmd:
            exited_sockets.append(cmd[cmd.index("-S") + 1])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    mgr = ssh_tunnel.SshTunnelManager(engine=SimpleNamespace(), run_cmd=_fake_run)
    cp_live = ssh_tunnel.build_control_socket_path("ep-live")
    cp_dead = ssh_tunnel.build_control_socket_path("ep-dead")
    cp_live.parent.mkdir(parents=True, exist_ok=True)
    cp_live.write_text("live", encoding="utf-8")
    cp_dead.write_text("dead", encoding="utf-8")

    mgr._masters["ep-live"] = cp_live
    mgr._masters["ep-dead"] = cp_dead
    mgr._forwards["ep-live"] = {
        6006: {"endpoint": "ep-live", "account_id": "u@example.com", "local_port": 6006, "remote_port": 6006}
    }
    mgr._forwards["ep-dead"] = {
        7860: {"endpoint": "ep-dead", "account_id": "u@example.com", "local_port": 7860, "remote_port": 7860}
    }
    mgr._save_forwards_state(upsert_endpoints={"ep-live", "ep-dead"})

    pruned = mgr.prune_endpoints(active_endpoints={"ep-live"}, account_id="u@example.com")
    assert pruned == 1
    assert exited_sockets == [str(cp_dead)]
    assert not cp_dead.exists()
    assert cp_live.exists()
    disk = json.loads((tmp_path / "ssh_forwards.json").read_text(encoding="utf-8"))["forwards"]
    assert list(disk.keys()) == ["ep-live"]


# ---------------------------------------------------------------------------
# 8. [P1-26] updater rolls back and refuses hot reload when uv is missing or uv sync fails
# ---------------------------------------------------------------------------
def test_p1_26_updater_rolls_back_and_blocks_reload_on_uv_sync_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.set_data_dir(tmp_path / "data")
    plugin_root = tmp_path / "plugin"
    (plugin_root / "server").mkdir(parents=True)
    (plugin_root / "plugin.json").write_text(
        json.dumps(
            {
                "name": "colabhub",
                "version": "1.0.0",
                "repository": "https://github.com/HyosungSink/Antigravity-ColabHub",
            }
        ),
        encoding="utf-8",
    )
    (plugin_root / "server" / "pyproject.toml").write_text('name = "antigravity-colabhub"\nversion = "1.0.0"\n', encoding="utf-8")
    (plugin_root / "server" / "mod.py").write_text("VAL = 1\n", encoding="utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "colabhub/plugin.json",
            json.dumps(
                {
                    "name": "colabhub",
                    "version": "1.1.0",
                    "repository": "https://github.com/HyosungSink/Antigravity-ColabHub",
                }
            ),
        )
        zf.writestr("colabhub/server/pyproject.toml", 'name = "antigravity-colabhub"\nversion = "1.1.0"\n')
        zf.writestr("colabhub/server/mod.py", "VAL = 2\n")
        zf.writestr("colabhub/server/newly_added.py", "NEW = True\n")
    zip_bytes = buf.getvalue()
    sha = hashlib.sha256(zip_bytes).hexdigest()
    dl_url = "https://github.com/HyosungSink/Antigravity-ColabHub/releases/download/v1.1.0/antigravity-colabhub.zip"

    class _Resp:
        def __init__(self, json_data=None, content: bytes = b"", url: str = "") -> None:
            self.status_code = 200
            self.ok = True
            self._json = json_data
            self._content = content
            self.url = url
            self.headers = {"content-length": str(len(content))} if content else {}

        def json(self):
            return self._json

        def iter_content(self, chunk_size: int = 65536):
            yield self._content

    class _Sess:
        def get(self, url, **_kw):
            if "api.github.com" in url:
                return _Resp(
                    json_data={
                        "tag_name": "v1.1.0",
                        "html_url": "https://github.com/HyosungSink/Antigravity-ColabHub/releases/tag/v1.1.0",
                        "assets": [
                            {
                                "name": "antigravity-colabhub.zip",
                                "browser_download_url": dl_url,
                                "digest": f"sha256:{sha}",
                            }
                        ],
                    }
                )
            return _Resp(content=zip_bytes, url=dl_url)

    reload_triggered: list[str] = []
    import daemon as _daemon_mod

    monkeypatch.setenv("COLABHUB_SUPERVISED", "1")
    monkeypatch.setattr(_daemon_mod, "trigger_supervisor_hot_reload", lambda reason="": reload_triggered.append(reason))

    # Case A: uv binary missing -> MUST roll back files and NOT trigger reload
    monkeypatch.setattr(updater.shutil, "which", lambda _cmd: None)
    res_missing = updater.install_update(
        plugin_root=plugin_root, session_factory=_Sess, run_uv_sync=True, trigger_reload=True
    )
    assert res_missing["ok"] is False
    assert res_missing["updated"] is False
    assert (plugin_root / "server" / "mod.py").read_text(encoding="utf-8") == "VAL = 1\n"
    assert not (plugin_root / "server" / "newly_added.py").exists()
    assert reload_triggered == []

    # Case B: uv sync exits non-zero -> MUST roll back files and NOT trigger reload
    monkeypatch.setattr(updater.shutil, "which", lambda cmd: "/usr/local/bin/uv" if cmd == "uv" else None)
    monkeypatch.setattr(
        updater.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, "", "error: network unreachable"),
    )
    res_fail = updater.install_update(
        plugin_root=plugin_root, session_factory=_Sess, run_uv_sync=True, trigger_reload=True
    )
    assert res_fail["ok"] is False
    assert res_fail["updated"] is False
    assert "uv sync" in res_fail["error"]
    assert (plugin_root / "server" / "mod.py").read_text(encoding="utf-8") == "VAL = 1\n"
    assert 'version = "1.0.0"' in (plugin_root / "server" / "pyproject.toml").read_text(encoding="utf-8")
    assert not (plugin_root / "server" / "newly_added.py").exists()
    assert reload_triggered == []


# ---------------------------------------------------------------------------
# 9. [P1-27] Plain HTTP relay forces Connection: close (no auth leak) & scutil ignores __SCOPED__
# ---------------------------------------------------------------------------
def test_p1_27_plain_http_relay_forces_connection_close_and_scutil_depth_parser() -> None:
    # Part A: scutil --proxy with nested __SCOPED__ overriding HTTPEnable : 0
    scutil_sample = """
<dictionary> {
  ExceptionsList : <array> {
    0 : *.local
    1 : 169.254/16
  }
  HTTPEnable : 1
  HTTPPort : 7897
  HTTPProxy : 127.0.0.1
  HTTPSEnable : 1
  HTTPSPort : 7897
  HTTPSProxy : 127.0.0.1
  __SCOPED__ : <dictionary> {
    en0 : <dictionary> {
      HTTPEnable : 1
      HTTPPort : 7897
      HTTPProxy : 127.0.0.1
    }
    utun4 : <dictionary> {
      HTTPEnable : 0
      HTTPSEnable : 0
      SOCKSEnable : 0
    }
  }
  SOCKSEnable : 1
  SOCKSPort : 7898
  SOCKSProxy : 127.0.0.1
}
"""
    cands = proxy_detect.parse_mac_scutil_proxy(scutil_sample)
    assert [c["url"] for c in cands] == ["http://127.0.0.1:7897", "socks5://127.0.0.1:7898"]

    # Part B: LoopbackProxyRelay plain HTTP relay against a keep-alive-insistent upstream proxy
    seen_requests: list[bytes] = []
    conn_count = {"n": 0}
    stop_ev = threading.Event()

    up_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    up_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    up_srv.bind(("127.0.0.1", 0))
    up_srv.listen(8)
    up_port = up_srv.getsockname()[1]

    def _upstream_proxy() -> None:
        up_srv.settimeout(0.3)
        while not stop_ev.is_set():
            try:
                c, _ = up_srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            conn_count["n"] += 1

            def _serve(conn: socket.socket) -> None:
                try:
                    conn.settimeout(3.0)
                    raw_hdr, _rest = proxy_tunnel._read_http_header_block(conn)
                    seen_requests.append(raw_hdr)
                    if b"/chunked" in raw_hdr:
                        conn.sendall(
                            b"HTTP/1.1 200 OK\r\n"
                            b"Transfer-Encoding: chunked\r\n"
                            b"Connection: keep-alive\r\n\r\n"
                            b"5\r\nhello\r\n0\r\n\r\n"
                        )
                    else:
                        # Upstream ignores Connection: close and sends Connection: keep-alive + keeps socket open!
                        conn.sendall(
                            b"HTTP/1.1 200 OK\r\n"
                            b"Content-Length: 4\r\n"
                            b"Connection: keep-alive\r\n\r\n"
                            b"pong"
                        )
                    # Wait briefly to verify relay does NOT forward a 2nd pooled request over this socket!
                    conn.settimeout(0.5)
                    try:
                        extra = conn.recv(4096)
                        if extra:
                            seen_requests.append(extra)
                    except (socket.timeout, OSError):
                        pass
                except Exception:
                    pass
                finally:
                    try:
                        conn.close()
                    except OSError:
                        pass

            threading.Thread(target=_serve, args=(c,), daemon=True).start()

    threading.Thread(target=_upstream_proxy, daemon=True).start()

    relay = proxy_tunnel.LoopbackProxyRelay(
        lambda: {},
        resolver=lambda _cfg: {
            "mode": "self",
            "proxy_url": f"http://127.0.0.1:{up_port}",
            "bypass": "",
        },
    )
    relay_url = relay.ensure_started()
    r_port = int(relay_url.rsplit(":", 1)[1])
    try:
        # 1. Raw socket check: verify response header is rewritten to Connection: close and socket hits EOF promptly
        tok = base64.b64encode(f"colabhub-relay:{relay._secret}".encode("ascii")).decode("ascii")
        cli = socket.create_connection(("127.0.0.1", r_port), timeout=3.0)
        cli.settimeout(3.0)
        cli.sendall(
            f"GET http://example.test/ping HTTP/1.1\r\n"
            f"Host: example.test\r\n"
            f"Proxy-Authorization: Basic {tok}\r\n"
            f"Connection: keep-alive\r\n\r\n".encode("latin-1")
        )
        raw_resp = b""
        while True:
            chunk = cli.recv(4096)
            if not chunk:
                break
            raw_resp += chunk
        cli.close()
        head_part, body_part = raw_resp.split(b"\r\n\r\n", 1)
        assert b"Connection: close" in head_part
        assert b"keep-alive" not in head_part.lower()
        assert body_part == b"pong"

        # 2. Pooled requests.Session making TWO consecutive plain HTTP GET requests, a POST with body, and a chunked request:
        #    urllib3 MUST NOT reuse the socket and upstream MUST NEVER see colabhub-relay secret!
        sess = requests.Session()
        sess.trust_env = False
        sess.proxies.update({"http": relay_url, "https": relay_url})
        r1 = sess.get("http://example.test/one", timeout=4.0)
        r2 = sess.get("http://example.test/two", timeout=4.0)
        r3 = sess.get("http://example.test/chunked", timeout=4.0)
        r4 = sess.post("http://example.test/post", data=b"abc123", timeout=4.0)
        sess.close()

        assert r1.text == "pong"
        assert r2.text == "pong"
        assert r3.text == "hello"
        assert r4.text == "pong"
        assert conn_count["n"] == 5
        for req_bytes in seen_requests:
            assert b"colabhub-relay" not in req_bytes
            assert relay._secret.encode("ascii") not in req_bytes
    finally:
        stop_ev.set()
        relay.stop()
        up_srv.close()


# ---------------------------------------------------------------------------
# 10. [P1-28] file_transfer.download_file() ZIP fallback skips archive itself
# ---------------------------------------------------------------------------
def test_p1_28_download_file_zip_fallback_excludes_self_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote_content_dir = tmp_path / "remote_content"
    remote_content_dir.mkdir()
    (remote_content_dir / "data.txt").write_text("hello-content", encoding="utf-8")
    (remote_content_dir / "sub").mkdir()
    (remote_content_dir / "sub" / "model.bin").write_bytes(b"\x01\x02\x03")

    created_archives: list[Path] = []

    class _FakeContents:
        def __init__(self, _s: Any) -> None:
            pass

        def _request(self, method: str, path: str, params: Any = None, **_kw: Any) -> dict[str, Any]:
            assert path == "content"
            return {"type": "directory", "size": 0}

        def download(self, remote_path: str, local_path: str) -> None:
            # Map remote "content/<name>" to remote_content_dir/<name>
            rel = remote_path.removeprefix("content/")
            Path(local_path).write_bytes((remote_content_dir / rel).read_bytes())

        def rm(self, remote_path: str) -> None:
            rel = remote_path.removeprefix("content/")
            (remote_content_dir / rel).unlink(missing_ok=True)

    class _DummyTransfer(file_transfer.FileTransferMixin):
        def resolve_or_create_session(self, **_kw: Any):
            return SimpleNamespace(name="gpu-1", endpoint="m-s-dl1", url="https://rt", token="tok"), False

        def _refresh_session_token_if_needed(self, s: Any, **_kw: Any):
            return s

        def run_code(self, code: str, **_kw: Any) -> dict[str, Any]:
            # Execute the exact generated zip_code redirected onto tmp_path/remote_content
            patched = code.replace("'/content'", repr(str(remote_content_dir))).replace(
                "'/content/", repr(str(remote_content_dir) + "/")[:-1]
            )
            ns: dict[str, Any] = {}
            exec(patched, ns)
            created_archives.append(Path(ns["archive"]))
            # Verify inside the archive itself before extraction
            with zipfile.ZipFile(ns["archive"], "r") as zf:
                names = zf.namelist()
                assert not any(n.startswith(".colab_download_") for n in names), f"Self-zipped archive: {names}"
                assert set(names) == {"data.txt", "sub/model.bin"}
            return {"ok": True, "errors": []}

    monkeypatch.setattr("file_transfer.ContentsClient", _FakeContents)
    monkeypatch.setattr("file_transfer.sync_process_proxy_env", lambda: None)

    out_dir = tmp_path / "local_dl"
    res = _DummyTransfer().download_file("/content", str(out_dir), session="gpu-1", use_rsync=False)
    assert res["ok"] is True
    assert (out_dir / "data.txt").read_text(encoding="utf-8") == "hello-content"
    assert (out_dir / "sub" / "model.bin").read_bytes() == b"\x01\x02\x03"
    assert not any(p.name.startswith(".colab_download_") for p in out_dir.rglob("*"))
    assert created_archives and not created_archives[0].exists()


# ---------------------------------------------------------------------------
# 11. [P2-16] Per-endpoint meta server serialization & unmount/heal honor tracked mount_path
# ---------------------------------------------------------------------------
def test_p2_16_drive_meta_server_serialization_and_tracked_mount_path_defaults(
    tmp_path: Path,
) -> None:
    settings.set_data_dir(tmp_path)
    executed_scripts: list[tuple[str, str]] = []

    class _FakeEng:
        def resolve_or_create_session(self, **_kw: Any):
            return SimpleNamespace(endpoint="m-s-p216", name="gpu-1"), False

        def _execute_on_session(self, s, code, label="", **_kw: Any):
            executed_scripts.append((label, code))
            if label == "drive-fuse-heal":
                return [{"output_type": "stream", "text": '__CM_DRIVE_HEAL__={"status": "healthy", "detail": "ok"}\n'}]
            return [{"output_type": "stream", "text": 'COLABHUB_DFS_UNMOUNT {"ok": true, "still_mounted": false}\n'}]

    mgr = drive_mount.DriveMountManager(
        engine=_FakeEng(),
        get_credentials_for_account_fn=lambda _a: (None, None, "u@example.com"),
        get_user_email_fn=lambda _c: "u@example.com",
    )

    # Part A: _set_local_meta_server closes previous server before assigning new one
    closed_flags: list[str] = []

    class _StubSrv:
        def __init__(self, tag: str, port: int) -> None:
            self.tag = tag
            self.port = port

        def close(self) -> None:
            closed_flags.append(self.tag)

    s1 = _StubSrv("s1", 50101)
    s2 = _StubSrv("s2", 50102)
    mgr._set_local_meta_server("m-s-p216", s1)  # type: ignore[arg-type]
    mgr._set_local_meta_server("m-s-p216", s2)  # type: ignore[arg-type]
    assert closed_flags == ["s1"]
    assert mgr._local_meta_servers["m-s-p216"] is s2

    # Part B: Track custom mount path /mnt/custom_gdrive -> heal_mount & unmount_drive default to it!
    mgr._mounted_by_endpoint["m-s-p216"] = ("/mnt/custom_gdrive", "u@example.com")
    mgr._mount_info_by_endpoint["m-s-p216"] = {
        "mount_path": "/mnt/custom_gdrive",
        "account_id": "u@example.com",
        "session": "gpu-1",
        "drive_account": "u@example.com",
        "mode": "dfs",
        "transport": "dfs_ssh",
        "read_only": True,
    }

    h_res = mgr.heal_mount(session="gpu-1")
    assert h_res["ok"] is True
    assert h_res["mount_path"] == "/mnt/custom_gdrive"
    assert "'/mnt/custom_gdrive'" in executed_scripts[-1][1]

    u_res = mgr.unmount_drive(session="gpu-1")
    assert u_res["ok"] is True
    assert u_res["mount_path"] == "/mnt/custom_gdrive"
    assert "/mnt/custom_gdrive" in executed_scripts[-1][1]
    assert "s2" in closed_flags


# ---------------------------------------------------------------------------
# 12. [P2-17] ssh_bridge EOF flush / bounded send timeout / encrypted key skip & ProxyCommand %% escape
# ---------------------------------------------------------------------------
def test_p2_17_ssh_bridge_eof_flush_send_timeout_encrypted_key_and_percent_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.set_data_dir(tmp_path)

    # Part A: build_proxy_command escapes % as %%
    cmd_str = ssh_tunnel.build_proxy_command(
        "train%20v1", account="user%test@example.com", identity=tmp_path / "k%1"
    )
    assert "train%%20v1" in cmd_str
    assert "user%%test@example.com" in cmd_str
    assert "k%%1" in cmd_str

    # Part B: _derive_pubkey_from_private passes -P "" and stdin=DEVNULL
    seen_keygen_calls: list[tuple[list[str], Any]] = []

    def _fake_subproc_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen_keygen_calls.append((list(cmd), kw.get("stdin")))
        if cmd[0] == "ssh-keygen" and "-y" in cmd:
            if "encrypted_home" in str(cmd[-1]):
                return subprocess.CompletedProcess(cmd, 255, "", "incorrect passphrase")
            return subprocess.CompletedProcess(cmd, 0, "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest user@local\n", "")
        if cmd[0] == "ssh-keygen" and "-t" in cmd:
            f_idx = cmd.index("-f") + 1
            p = Path(cmd[f_idx])
            p.write_text("PRIVATE", encoding="utf-8")
            Path(str(p) + ".pub").write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIauto colabhub@local\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[0] == "ssh-add":
            return subprocess.CompletedProcess(cmd, 1, "", "no identities")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ssh_bridge.subprocess, "run", _fake_subproc_run)
    derived = ssh_bridge._derive_pubkey_from_private(tmp_path / "plain_key")
    assert derived.startswith("ssh-ed25519 ")
    assert "-P" in seen_keygen_calls[-1][0]
    assert "" in seen_keygen_calls[-1][0]
    assert seen_keygen_calls[-1][1] is subprocess.DEVNULL

    # Part C: Encrypted ~/.ssh/id_ed25519 not in ssh-agent is skipped in favor of passwordless <data_dir>/ssh/id_ed25519
    fake_home = tmp_path / "encrypted_home"
    (fake_home / ".ssh").mkdir(parents=True)
    (fake_home / ".ssh" / "id_ed25519").write_text("ENCRYPTED", encoding="utf-8")
    (fake_home / ".ssh" / "id_ed25519.pub").write_text(
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIenc user@host\n", encoding="utf-8"
    )
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    chosen_priv, chosen_pub = ssh_bridge.ensure_ssh_keypair()
    assert chosen_priv == tmp_path / "ssh" / "id_ed25519"
    assert "colabhub@local" in chosen_pub

    # When the encrypted key IS loaded into ssh-agent, it IS accepted!
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/fake-agent.sock")
    monkeypatch.setattr(
        ssh_bridge.subprocess,
        "run",
        lambda cmd, **kw: (
            subprocess.CompletedProcess(
                cmd, 0, "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIenc agent-comment\n", ""
            )
            if cmd[0] == "ssh-add"
            else _fake_subproc_run(cmd, **kw)
        ),
    )
    agent_priv, _agent_pub = ssh_bridge.ensure_ssh_keypair()
    assert agent_priv == fake_home / ".ssh" / "id_ed25519"

    # Part D: _bridge_stdio_websocket sets bounded timeout (15.0s) before send_binary AND flushes stdout_buf on stdin EOF
    r_in, w_in = os.pipe()
    r_out, w_out = os.pipe()
    sent_payloads: list[tuple[bytes, Any]] = []
    s1, s2 = socket.socketpair()
    try:
        os.write(w_in, b"hello-ws")
        os.close(w_in)
        w_in = -1

        fake_stdin = SimpleNamespace(buffer=SimpleNamespace(fileno=lambda: r_in))
        fake_stdout = SimpleNamespace(buffer=SimpleNamespace(fileno=lambda: w_out))
        monkeypatch.setattr(ssh_bridge.sys, "stdin", fake_stdin)
        monkeypatch.setattr(ssh_bridge.sys, "stdout", fake_stdout)

        # Simulate a WS binary frame arriving before stdin EOF while the first stdout write raises BlockingIOError
        s2.sendall(b"x")  # mark s1 readable once
        frame_delivered = {"done": False}
        write_attempts = {"n": 0}
        orig_os_write = os.write

        def _flaky_write(fd: int, buf: Any) -> int:
            if fd == w_out and write_attempts["n"] == 0:
                write_attempts["n"] += 1
                raise BlockingIOError("pipe momentarily full")
            return orig_os_write(fd, buf)

        monkeypatch.setattr(ssh_bridge.os, "write", _flaky_write)

        class _FakeCont:
            def validate(self, _f: Any) -> None:
                pass

            def add(self, _f: Any) -> None:
                pass

            def is_fire(self, _f: Any) -> bool:
                return True

            def extract(self, f: Any):
                return (ssh_bridge.websocket.ABNF.OPCODE_BINARY, f)

        class _FakeWs:
            def __init__(self, sock: socket.socket) -> None:
                self.sock = sock
                self.cont_frame = _FakeCont()

            def recv_frame(self):
                if not frame_delivered["done"]:
                    frame_delivered["done"] = True
                    self.sock.recv(1)
                    return SimpleNamespace(
                        opcode=ssh_bridge.websocket.ABNF.OPCODE_BINARY,
                        data=b"buffered-tail-output",
                    )
                raise BlockingIOError()

            def send_binary(self, data: bytes) -> None:
                sent_payloads.append((data, self.sock.gettimeout()))

            def close(self) -> None:
                pass

        rc = ssh_bridge._bridge_stdio_websocket(_FakeWs(s1))  # type: ignore[arg-type]
        assert rc == 0
        assert sent_payloads == [(b"hello-ws", 15.0)]
        # Verify buffered stdout payload was flushed completely before breaking on stdin EOF!
        os.set_blocking(r_out, False)
        out_bytes = os.read(r_out, 4096)
        assert out_bytes == b"buffered-tail-output"
    finally:
        s1.close()
        s2.close()
        os.close(r_in)
        if w_in >= 0:
            os.close(w_in)
        os.close(r_out)
        os.close(w_out)


# ---------------------------------------------------------------------------
# 13. [P2-18] TerminalPtySession tracks _pty_eof (no kqueue busy-spin or double decoder finalize)
# ---------------------------------------------------------------------------
def test_p2_18_terminal_pty_eof_avoids_busyspin_and_double_decoder_finalize(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Child closes its inherited stdio FDs (triggering immediate PTY EOF) while staying alive briefly
    script = "import os, time; os.close(0); os.close(1); os.close(2); time.sleep(0.25)"
    sess = terminal_pty.TerminalPtySession(
        term_id="term-eof",
        session_name="gpu-1",
        endpoint="ep-eof",
        account="",
        argv=[sys.executable, "-c", script],
        cols=80,
        rows=24,
    )
    try:
        wait_fd_calls = {"n": 0}
        orig_wait_fd = terminal_pty._wait_fd

        def _spy_wait_fd(fd: int, ev: int, timeout: float) -> bool:
            wait_fd_calls["n"] += 1
            return orig_wait_fd(fd, ev, timeout)

        decode_finals: list[bool] = []
        orig_decode = sess._decoder.decode

        def _spy_decode(input_bytes: bytes, final: bool = False) -> str:
            if final:
                decode_finals.append(True)
            return orig_decode(input_bytes, final=final)

        monkeypatch.setattr(terminal_pty, "_wait_fd", _spy_wait_fd)
        monkeypatch.setattr(sess._decoder, "decode", _spy_decode)

        # Poll until EOF is reached (while child is still sleeping)
        res1 = sess.poll(wait_ms=200)
        assert sess._pty_eof is True
        assert decode_finals == [True]
        calls_at_eof = wait_fd_calls["n"]

        # Subsequent polls while child is still tearing down MUST NOT call _wait_fd or re-finalize decoder
        if not res1["closed"]:
            res2 = sess.poll(wait_ms=100)
            assert wait_fd_calls["n"] == calls_at_eof
            assert decode_finals == [True]
            # Wait for child to finish cleanly
            deadline = time.monotonic() + 2.0
            cur = res2
            while not cur["closed"] and time.monotonic() < deadline:
                cur = sess.poll(wait_ms=100)
            assert cur["closed"] is True
            assert cur["exit_code"] == 0
            assert wait_fd_calls["n"] == calls_at_eof
            assert decode_finals == [True]
    finally:
        sess.close()


# ---------------------------------------------------------------------------
# 14. [P2-19] settings.get_mutable_account_bucket no phantom account; secrets_vault scrubs old rotated value
# ---------------------------------------------------------------------------
def test_p2_19_no_phantom_account_and_secrets_vault_scrubs_rotated_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.set_data_dir(tmp_path)

    # Part A: Non-empty accounts dict -> explicit missing account_id MUST NOT create phantom entry
    s_nonempty: dict[str, Any] = {
        "active_account": "keep@example.com",
        "accounts": {"keep@example.com": {"id": "keep@example.com", "email": "keep@example.com"}},
    }
    bucket_missing = settings.get_mutable_account_bucket(s_nonempty, "deleted@example.com")
    bucket_missing["runtime_specs_cache"] = {"ep-1": {}}
    assert list(s_nonempty["accounts"].keys()) == ["keep@example.com"]

    settings.save_settings(s_nonempty)
    settings.record_runtime_name("m-s-stale", "runtimes/r-stale", account_id="deleted@example.com")
    assert list(settings.load_settings()["accounts"].keys()) == ["keep@example.com"]

    # Part B: Empty accounts dict (all accounts signed out) -> MUST NOT resurrect signed-out account
    s_empty: dict[str, Any] = {"active_account": None, "accounts": {}, "legacy_account_migrated": True}
    bucket_empty = settings.get_mutable_account_bucket(s_empty, "deleted@example.com")
    bucket_empty["active_session"] = "ghost"
    assert s_empty["accounts"] == {}

    settings.save_settings(s_empty)
    settings.record_runtime_name("m-s-stale", "runtimes/r-stale", account_id="deleted@example.com")
    assert settings.load_settings()["accounts"] == {}

    # Part C: secrets_vault.set_secret() remembers old Keychain value BEFORE overwriting so old value stays scrubbed
    secrets_vault.invalidate_secrets_cache()
    with secrets_vault._cache_lock:
        secrets_vault._seen_scrub_values.clear()
        secrets_vault._last_known_values.clear()

    fake_kr: dict[tuple[str, str], str] = {
        (secrets_vault.SECRETS_KEYRING_SERVICE, "ROTATE_TOKEN"): "old_rotated_secret_998877"
    }
    monkeypatch.setattr(secrets_vault.keyring, "get_password", lambda svc, k: fake_kr.get((svc, k)))
    monkeypatch.setattr(secrets_vault.keyring, "set_password", lambda svc, k, v: fake_kr.__setitem__((svc, k), v))

    secrets_vault.set_secret("ROTATE_TOKEN", "new_rotated_secret_112233")
    scrubbed = secrets_vault.scrub_secrets(
        "old=old_rotated_secret_998877 new=new_rotated_secret_112233"
    )
    assert "old_rotated_secret_998877" not in scrubbed
    assert "new_rotated_secret_112233" not in scrubbed
    assert scrubbed.count("***[REDACTED:ROTATE_TOKEN]***") == 2


# ---------------------------------------------------------------------------
# 15. [P2-20] updater URL normpath, symlink unlink, file<->dir flip & symlinks=True backup
# ---------------------------------------------------------------------------
def test_p2_20_updater_url_normpath_symlink_safety_and_file_dir_flip(tmp_path: Path) -> None:
    slug = ("HyosungSink", "Antigravity-ColabHub")
    assert updater.is_trusted_url(
        "https://github.com/HyosungSink/Antigravity-ColabHub/releases/download/v1.7.8/antigravity-colabhub.zip",
        slug,
    )
    # Path traversal via .. and percent-encoded %2e%2e MUST be rejected
    assert not updater.is_trusted_url(
        "https://github.com/HyosungSink/Antigravity-ColabHub/../../evil/repo/releases/download/v1/x.zip",
        slug,
    )
    assert not updater.is_trusted_url(
        "https://github.com/HyosungSink/Antigravity-ColabHub/%2e%2e/%2e%2e/evil/repo/x.zip",
        slug,
    )

    # Setup plugin_root with:
    # 1) symlink target file pointing outside plugin_root (must be unlinked, NOT followed!)
    # 2) broken symlink inside server/ (backup copytree(..., symlinks=True) must not crash!)
    # 3) file becoming a directory, and directory becoming a file
    settings.set_data_dir(tmp_path / "data")
    outside_secret = tmp_path / "outside_precious.txt"
    outside_secret.write_text("DO_NOT_OVERWRITE", encoding="utf-8")

    plugin_root = tmp_path / "plugin"
    (plugin_root / "server" / "dir_to_file").mkdir(parents=True)
    (plugin_root / "plugin.json").write_text(
        json.dumps(
            {
                "name": "colabhub",
                "version": "1.0.0",
                "repository": "https://github.com/HyosungSink/Antigravity-ColabHub",
            }
        ),
        encoding="utf-8",
    )
    os.symlink(outside_secret, plugin_root / "server" / "linked.py")
    os.symlink(tmp_path / "nonexistent_target", plugin_root / "server" / "broken_link")
    (plugin_root / "server" / "file_to_dir").write_text("old-file", encoding="utf-8")
    (plugin_root / "server" / "dir_to_file" / "old.txt").write_text("old-inside", encoding="utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "colabhub/plugin.json",
            json.dumps(
                {
                    "name": "colabhub",
                    "version": "1.1.0",
                    "repository": "https://github.com/HyosungSink/Antigravity-ColabHub",
                }
            ),
        )
        zf.writestr("colabhub/server/linked.py", "SAFE = True\n")
        zf.writestr("colabhub/server/file_to_dir/child.py", "CHILD = 1\n")
        zf.writestr("colabhub/server/dir_to_file", "NOW_A_FILE\n")
    zip_bytes = buf.getvalue()
    sha = hashlib.sha256(zip_bytes).hexdigest()
    dl_url = "https://github.com/HyosungSink/Antigravity-ColabHub/releases/download/v1.1.0/antigravity-colabhub.zip"

    class _Resp:
        def __init__(self, json_data=None, content: bytes = b"", url: str = "") -> None:
            self.status_code = 200
            self.ok = True
            self._json = json_data
            self._content = content
            self.url = url
            self.headers = {"content-length": str(len(content))} if content else {}

        def json(self):
            return self._json

        def iter_content(self, chunk_size: int = 65536):
            yield self._content

    class _Sess:
        def get(self, url, **_kw):
            if "api.github.com" in url:
                return _Resp(
                    json_data={
                        "tag_name": "v1.1.0",
                        "html_url": "https://github.com/HyosungSink/Antigravity-ColabHub/releases/tag/v1.1.0",
                        "assets": [
                            {
                                "name": "antigravity-colabhub.zip",
                                "browser_download_url": dl_url,
                                "digest": f"sha256:{sha}",
                            }
                        ],
                    }
                )
            return _Resp(content=zip_bytes, url=dl_url)

    res = updater.install_update(
        plugin_root=plugin_root, session_factory=_Sess, run_uv_sync=False, trigger_reload=False
    )
    assert res["ok"] is True
    # Outside symlink target was NOT overwritten!
    assert outside_secret.read_text(encoding="utf-8") == "DO_NOT_OVERWRITE"
    assert not (plugin_root / "server" / "linked.py").is_symlink()
    assert (plugin_root / "server" / "linked.py").read_text(encoding="utf-8") == "SAFE = True\n"
    assert (plugin_root / "server" / "file_to_dir" / "child.py").read_text(encoding="utf-8") == "CHILD = 1\n"
    assert (plugin_root / "server" / "dir_to_file").is_file()
    assert (plugin_root / "server" / "dir_to_file").read_text(encoding="utf-8") == "NOW_A_FILE\n"


# ---------------------------------------------------------------------------
# 16. [P2-21] package_release extended version checks, symlinked INCLUDE_DIRS rejection & REQUIRED_ARTIFACTS
# ---------------------------------------------------------------------------
def test_p2_21_package_release_extended_checks_and_symlink_dir_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = importlib.util.spec_from_file_location(
        "package_release_v178_test", REPO_ROOT / "scripts" / "package_release.py"
    )
    assert spec is not None and spec.loader is not None
    pkg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pkg)

    # Required runtime artifacts are enforced
    for req in (
        "server/daemon.py",
        "server/ssh_bridge.py",
        "assets/pricing_catalog.json",
        "skills/colabhub/SKILL.md",
        "rules/AGENTS.md",
    ):
        assert req in pkg.REQUIRED_ARTIFACTS

    # Current repo passes --check-only cleanly
    monkeypatch.delenv("GITHUB_REF", raising=False)
    monkeypatch.delenv("GITHUB_REF_TYPE", raising=False)
    monkeypatch.delenv("GITHUB_REF_NAME", raising=False)
    assert pkg.main(["--check-only"]) == 0

    def _build_full_fake_repo(
        root: Path,
        *,
        ver: str = "1.7.7",
        wsb_ver: str | None = None,
        settings_ver: str | None = None,
        readme_ver: str | None = None,
        docs_idx_ver: str | None = None,
        dash_ver: str | None = None,
        symlink_assets: bool = False,
    ) -> None:
        for d in (
            "extension",
            "ui/src/views",
            "ui/dist",
            "server",
            "docs/.vitepress",
            "skills/colabhub",
            "rules",
        ):
            (root / d).mkdir(parents=True, exist_ok=True)
        if symlink_assets:
            real_assets = tmp_path / f"ext_assets_{root.name}"
            real_assets.mkdir(parents=True, exist_ok=True)
            (real_assets / "pricing_catalog.json").write_text("{}", encoding="utf-8")
            os.symlink(real_assets, root / "assets")
        else:
            (root / "assets").mkdir(parents=True, exist_ok=True)
            (root / "assets" / "pricing_catalog.json").write_text("{}", encoding="utf-8")

        (root / "plugin.json").write_text(json.dumps({"version": ver}), encoding="utf-8")
        (root / "mcp_config.json").write_text("{}", encoding="utf-8")
        (root / "extension" / "manifest.json").write_text(json.dumps({"version": ver}), encoding="utf-8")
        (root / "extension" / "background.js").write_text(f'const EXT_VERSION = "{ver}";\n', encoding="utf-8")
        (root / "ui" / "package.json").write_text(json.dumps({"version": ver}), encoding="utf-8")
        (root / "ui" / "package-lock.json").write_text(
            json.dumps({"version": ver, "packages": {"": {"version": ver}}}), encoding="utf-8"
        )
        (root / "ui" / "src" / "app.ts").write_text(
            f'new App({{ name: "ColabHub", version: "{ver}" }});\n', encoding="utf-8"
        )
        (root / "ui" / "src" / "views" / "settings.ts").write_text(
            f'<span>v${{upd?.current_version || "{settings_ver or ver}"}}</span>\n', encoding="utf-8"
        )
        (root / "ui" / "dist" / "dashboard.html").write_text(
            f'<script>new App({{name:"ColabHub",version:"{dash_ver or ver}"}})</script>\n', encoding="utf-8"
        )
        (root / "server" / "pyproject.toml").write_text(
            f'name = "antigravity-colabhub"\nversion = "{ver}"\n', encoding="utf-8"
        )
        (root / "server" / "uv.lock").write_text(
            f'version = 1\n\n[[package]]\nname = "antigravity-colabhub"\nversion = "{ver}"\n', encoding="utf-8"
        )
        (root / "server" / "supervisor.py").write_text("# sup\n", encoding="utf-8")
        (root / "server" / "server.py").write_text("# srv\n", encoding="utf-8")
        (root / "server" / "daemon.py").write_text("# daemon\n", encoding="utf-8")
        (root / "server" / "ssh_bridge.py").write_text("# bridge\n", encoding="utf-8")
        (root / "server" / "web_sniper_bridge.py").write_text(
            f'{{"ok": True, "service": "colabhub-web-bridge", "version": "{wsb_ver or ver}"}}\n',
            encoding="utf-8",
        )
        (root / "docs" / "package.json").write_text(json.dumps({"version": ver}), encoding="utf-8")
        (root / "docs" / "package-lock.json").write_text(
            json.dumps({"version": ver, "packages": {"": {"version": ver}}}), encoding="utf-8"
        )
        (root / "docs" / ".vitepress" / "config.mts").write_text(
            f"export default {{ text: 'v{ver}' }};\n", encoding="utf-8"
        )
        (root / "docs" / "index.md").write_text(
            f'<span class="doc-version-tag">v{docs_idx_ver or ver}</span>\n', encoding="utf-8"
        )
        (root / "README.md").write_text(
            f"[![Version](https://img.shields.io/badge/version-v{readme_ver or ver}-E8710A?style=flat-square)](CHANGELOG.md)\n",
            encoding="utf-8",
        )
        (root / "skills" / "colabhub" / "SKILL.md").write_text("# skill\n", encoding="utf-8")
        (root / "rules" / "AGENTS.md").write_text("# rules\n", encoding="utf-8")

    # Happy path passes dry-run
    ok_repo = tmp_path / "ok_repo"
    _build_full_fake_repo(ok_repo)
    monkeypatch.setattr(pkg, "ROOT", ok_repo)
    assert pkg.main(["--dry-run"]) == 0

    # Each newly checked file catches version drift
    for label, kw, match_str in (
        ("wsb", {"wsb_ver": "1.7.6"}, "web_sniper_bridge.py"),
        ("settings_ts", {"settings_ver": "1.7.6"}, "settings.ts"),
        ("readme", {"readme_ver": "1.7.6"}, "README.md"),
        ("docs_idx", {"docs_idx_ver": "1.7.6"}, "docs/index.md"),
        ("dash_html", {"dash_ver": "1.7.6"}, "dashboard.html"),
    ):
        bad_repo = tmp_path / f"bad_{label}"
        _build_full_fake_repo(bad_repo, **kw)
        monkeypatch.setattr(pkg, "ROOT", bad_repo)
        with pytest.raises(RuntimeError, match=match_str):
            pkg._check_versions("1.7.7")

    # Symlinked top-level INCLUDE_DIRS MUST be rejected
    sym_repo = tmp_path / "sym_repo"
    _build_full_fake_repo(sym_repo, symlink_assets=True)
    monkeypatch.setattr(pkg, "ROOT", sym_repo)
    assert pkg.main(["--dry-run"]) == 1
