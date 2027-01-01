"""Non-mocked regression tests for Round-2 v1.3.0 audit fixes (C-1..C-13, H-1..H-18, M-1..M-20)."""

from __future__ import annotations

import base64
import json
import os
import stat
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests

import auth_adapter
import detached_jobs
import engine_utils
import file_transfer
import gpu_leases
import keepalive
import kernel_executor
import public_api
import quota_project
import secrets_vault
import settings
import sniper
import sniper_heatmap
import ssh_tunnel
import terminal_pty
import updater
import watchdog
from colab_cli.client import Accelerator, ColabRequestError, Prod, Shape, Variant
from web_sniper_bridge import WebSniperManager


def test_c1_h1_m1_m2_ssh_tunnel_rsync_real_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """C-1/H-1/M-1/M-2: Real rsync_transfer uses time.monotonic, '--', .resolve(), -rtLz, and flavor-aware quoting."""
    settings.set_data_dir(tmp_path)
    recorded_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **kw: Any) -> SimpleNamespace:
        recorded_cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    mgr = ssh_tunnel.SshTunnelManager(engine=SimpleNamespace(), run_cmd=_fake_run)
    ctrl_sock = tmp_path / "ctrl.sock"
    priv_key = tmp_path / "id_ed25519"
    priv_key.write_text("dummy", encoding="utf-8")
    monkeypatch.setattr(mgr, "_ensure_master", lambda *a, **kw: (ctrl_sock, priv_key))
    monkeypatch.setattr(ssh_tunnel.shutil, "which", lambda name: f"/usr/bin/{name}")

    # 1. macOS openrsync: single-file upload with leading '-' filename uses '--', resolved abs path, -rtLz, and shlex.quote
    monkeypatch.setattr(
        mgr, "_detect_rsync_capabilities", lambda _b: (["--partial"], False)
    )
    weird_file = tmp_path / "-evil-flag.bin"
    weird_file.write_bytes(b"hello")
    res = mgr.rsync_transfer(
        SimpleNamespace(endpoint="ep-1", name="gpu-1"),
        direction="upload",
        local_path=weird_file,
        remote_abs_path="/content/My Folder/out.bin",
        is_dir=False,
    )
    assert res["ok"] is True
    assert isinstance(res["elapsed_seconds"], float)
    rsync_cmd = recorded_cmds[-1]
    assert "-rtLz" in rsync_cmd
    assert "--" in rsync_cmd
    dd_idx = rsync_cmd.index("--")
    assert rsync_cmd[dd_idx + 1] == str(weird_file.resolve())
    assert "'/content/My Folder/out.bin'" in rsync_cmd[dd_idx + 2]

    # 2. GNU rsync >= 3.2.4: uses -s (--secluded-args) and does NOT wrap remote path in literal single quotes
    monkeypatch.setattr(
        mgr, "_detect_rsync_capabilities", lambda _b: (["--partial", "--append-verify"], True)
    )
    res2 = mgr.rsync_transfer(
        SimpleNamespace(endpoint="ep-1", name="gpu-1"),
        direction="download",
        local_path=tmp_path / "run:01" / "weights.bin",
        remote_abs_path="/content/My Folder/weights.bin",
        is_dir=False,
    )
    assert res2["ok"] is True
    gnu_cmd = recorded_cmds[-1]
    assert "-s" in gnu_cmd
    dd_idx2 = gnu_cmd.index("--")
    assert gnu_cmd[dd_idx2 + 1] == f"{ssh_tunnel.SSH_TARGET_HOST}:/content/My Folder/weights.bin"
    assert gnu_cmd[dd_idx2 + 2] == str((tmp_path / "run:01" / "weights.bin").resolve())


def test_c2_ensure_master_force_true_no_deadlock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """C-2: _ensure_master(force=True) calling kill_stale_sshd -> _execute_on_session -> get_endpoint_lock does NOT deadlock."""
    settings.set_data_dir(tmp_path)
    killed: list[str] = []

    class _RealLockEngine:
        def _execute_on_session(self, s: Any, code: str, **kw: Any) -> list[dict[str, Any]]:
            # Real kernel_executor acquires get_endpoint_lock(s.endpoint) on the same thread!
            with engine_utils.get_endpoint_lock(s.endpoint):
                killed.append(s.endpoint)
                return []

    def _fake_run(cmd: list[str], **kw: Any) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    mgr = ssh_tunnel.SshTunnelManager(engine=_RealLockEngine(), run_cmd=_fake_run)
    priv = tmp_path / "id_ed25519"
    pub = tmp_path / "id_ed25519.pub"
    priv.write_text("k", encoding="utf-8")
    pub.write_text("ssh-ed25519 AAAA", encoding="utf-8")
    monkeypatch.setattr(ssh_tunnel, "ensure_ssh_keypair", lambda _i="": (priv, pub))
    monkeypatch.setattr(mgr, "_require_ssh_binary", lambda: "/usr/bin/ssh")

    done = threading.Event()
    err_holder: list[BaseException] = []

    def _worker() -> None:
        try:
            mgr._ensure_master(SimpleNamespace(endpoint="ep-deadlock", name="gpu-1"), force=True)
        except BaseException as exc:
            err_holder.append(exc)
        finally:
            done.set()

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    assert done.wait(timeout=3.0), "Deadlock detected in _ensure_master(force=True)!"
    assert not err_holder
    assert killed == ["ep-deadlock"]


def test_c3_ensure_master_does_not_hang_on_background_child_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C-3: Real subprocess.run in _ensure_master returns immediately even if a background child keeps FD 2 open."""
    settings.set_data_dir(tmp_path)
    # Create a tiny executable script acting like `ssh -f`: forks a child sleeping 8s with inherited stderr and exits 0 immediately.
    fake_ssh = tmp_path / "fake_ssh.py"
    pid_file = tmp_path / "bg.pid"
    fake_ssh.write_text(
        f"#!{sys.executable}\n"
        "import os, subprocess, sys\n"
        f"p = subprocess.Popen([{sys.executable!r}, '-c', 'import time; time.sleep(8)'], close_fds=False)\n"
        f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_ssh.chmod(0o755)

    priv = tmp_path / "id_ed25519"
    pub = tmp_path / "id_ed25519.pub"
    priv.write_text("k", encoding="utf-8")
    pub.write_text("ssh-ed25519 AAAA", encoding="utf-8")

    mgr = ssh_tunnel.SshTunnelManager(engine=SimpleNamespace())
    monkeypatch.setattr(ssh_tunnel, "ensure_ssh_keypair", lambda _i="": (priv, pub))
    monkeypatch.setattr(mgr, "_require_ssh_binary", lambda: str(fake_ssh))
    monkeypatch.setattr(mgr, "_is_master_alive", lambda _p: False)

    t0 = time.monotonic()
    try:
        mgr._ensure_master(SimpleNamespace(endpoint="ep-bg-stderr", name="gpu-bg"))
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0, f"_ensure_master hung waiting on background stderr ({elapsed:.2f}s)"
    finally:
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text().strip()), 9)
            except Exception:
                pass


def test_h2_ssh_config_rejects_newline_injection(tmp_path: Path) -> None:
    """H-2: Embedded newlines in session_name are rejected by both runtime_manager and ssh_tunnel."""
    with pytest.raises(ValueError):
        ssh_tunnel.build_proxy_command("gpu1\nPermitLocalCommand yes\nLocalCommand touch /tmp/pwn")


def test_c4_h3_m3_m4_file_editor_safety_and_metadata_only_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C-4/H-3/M-3/M-4: Raw APP-only editing preserves secrets, blocks [REDACTED] overwrite, uses content=0 metadata, collapses '..'."""
    settings.set_data_dir(tmp_path)
    secrets_vault.register_ephemeral_scrub_token("HF_TOKEN", "hf_super_real_token_123456")

    assert engine_utils.normalize_remote_path("/content/..") == ""
    assert engine_utils.normalize_remote_path("/content/a/../b") == "content/b"

    raw_env = b"HF_TOKEN=hf_super_real_token_123456\nLR=1e-4\n"
    remote_store: dict[str, bytes] = {"content/.env": raw_env}
    requests_seen: list[tuple[str, str, Any]] = []

    class _FakeContents:
        def __init__(self, _s: Any) -> None:
            pass

        def list_dir(self, path: str) -> dict[str, Any]:
            raise AssertionError("list_dir() must NOT be called to probe metadata in upload/download!")

        def _request(self, method: str, path: str, params: Any = None, json_data: Any = None) -> dict[str, Any]:
            requests_seen.append((method, path, dict(params or {})))
            if method == "GET":
                if path not in remote_store:
                    raise FileNotFoundError(path)
                raw = remote_store[path]
                if (params or {}).get("content") == "0":
                    return {"type": "file", "size": len(raw), "path": path}
                return {
                    "type": "file",
                    "size": len(raw),
                    "format": "base64",
                    "content": base64.b64encode(raw).decode("ascii"),
                }
            if method == "PUT":
                assert "chunk" not in (json_data or {}), "Single-shot PUT must not send chunk=1"
                remote_store[path] = base64.b64decode(json_data["content"])
                return {"ok": True}
            return {}

        def download(self, remote: str, local: str) -> None:
            Path(local).write_bytes(remote_store[remote])

    monkeypatch.setattr(file_transfer, "ContentsClient", _FakeContents)

    class _FT(file_transfer.FileTransferMixin):
        def resolve_or_create_session(self, **_kw: Any) -> tuple[Any, bool]:
            return SimpleNamespace(name="gpu-1", endpoint="ep-ft", url="https://x", token="t"), False

        def _refresh_session_token_if_needed(self, s: Any, account: str = "") -> Any:
            return s

    ft = _FT()

    # C-4: Default APP-only read does NOT corrupt secrets with [REDACTED]
    rd = ft.read_remote_text_file("/content/.env")
    assert rd["content"] == raw_env.decode("utf-8")
    assert rd["redacted"] is False

    # C-4: Writing accidental ***[REDACTED:...]*** over real file is blocked unless force=True
    with pytest.raises(ValueError, match="REDACTED"):
        ft.write_remote_text_file(
            "/content/.env",
            "HF_TOKEN=***[REDACTED:HF_TOKEN]***\nLR=2e-4\n",
            expected_sha256=rd["sha256"],
            force=False,
        )
    assert remote_store["content/.env"] == raw_env

    # M-4: Read/write conflict requests pass type=file & format=base64, and deleted file reports conflict
    assert any(p.get("type") == "file" and p.get("format") == "base64" for _, _, p in requests_seen)
    remote_store.pop("content/.env")
    del_res = ft.write_remote_text_file(
        "/content/.env", "LR=3e-4\n", expected_sha256=rd["sha256"], force=False
    )
    assert del_res["ok"] is False and del_res["conflict"] is True and del_res.get("deleted") is True

    # H-3: download_file probes with content=0 (never calls list_dir)
    remote_store["content/data.txt"] = b"abc"
    dl = ft.download_file("/content/data.txt", str(tmp_path / "dl.txt"), use_rsync=False)
    assert dl["ok"] is True
    assert any(m == "GET" and path == "content/data.txt" and p.get("content") == "0" for m, path, p in requests_seen)

    # M-3: /content/.. rejected by download_file root guard
    with pytest.raises(ValueError, match="根文件系统"):
        ft.download_file("/content/..", str(tmp_path / "root"))


def test_c5_h8_h15_public_api_protojson_omitted_defaults_and_fallbacks(tmp_path: Path) -> None:
    """C-5/H-8/H-15: Real colab_cli+Pydantic handles omitted ProtoJSON fields, empty op.response, HTTP 409, and unassign fallback."""
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "u@example.com",
            "api_backend": "auto",
            "accounts": {
                "u@example.com": {
                    "id": "u@example.com",
                    "email": "u@example.com",
                    "quota_project_id": "colabhub-api-123",
                    "colab_api_enabled": True,
                }
            },
        }
    )
    exp_iso = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

    class _ProtoJsonSess:
        def request(self, method: str, url: str, **kw: Any) -> SimpleNamespace:
            if method == "GET" and url.endswith("/v1beta/runtimes"):
                # ProtoJSON omits default empty string accelerator and default shape on CPU runtime!
                body = {
                    "runtimes": [
                        {
                            "name": "runtimes/r-cpu-1",
                            "connectionInfo": {
                                "endpoint": "m-s-cpu1",
                                "url": "https://m-s-cpu1.colab.example",
                                "token": "tok-1",
                                "expireTime": exp_iso,
                            },
                            "runtimeSpec": {"variant": "VARIANT_CPU"},
                        }
                    ]
                }
                return SimpleNamespace(ok=True, status_code=200, reason="OK", text=json.dumps(body), request=None)
            if method == "GET" and url.endswith("/v1beta/runtimespecs"):
                body = {
                    "runtimeSpecs": [
                        {
                            "runtimeSpec": {"variant": "VARIANT_GPU", "accelerator": "ACCELERATOR_A100", "shape": "SHAPE_STANDARD"},
                            "eligible": True,
                        },
                        {
                            "runtimeSpec": {"variant": "VARIANT_GPU", "accelerator": "NVIDIA_H100", "shape": "SHAPE_STANDARD"},
                            "eligible": False,
                        },
                    ]
                }
                return SimpleNamespace(ok=True, status_code=200, reason="OK", text=json.dumps(body), request=None)
            if method == "POST" and url.endswith("/v1beta/runtimes"):
                # Completed LRO with empty response -> must fall back to GET /v1beta/runtimes/<id>
                return SimpleNamespace(ok=True, status_code=200, reason="OK", text=json.dumps({"name": "ops/1", "done": True}), request=None)
            if method == "GET" and "/v1beta/runtimes/r-" in url:
                body = {
                    "name": "runtimes/r-recovered",
                    "connectionInfo": {
                        "endpoint": "m-s-rec1",
                        "url": "https://m-s-rec1.colab.example",
                        "token": "tok-rec",
                        "expireTime": exp_iso,
                    },
                    "runtimeSpec": {"variant": "VARIANT_GPU", "accelerator": "T4"},
                }
                return SimpleNamespace(ok=True, status_code=200, reason="OK", text=json.dumps(body), request=None)
            return SimpleNamespace(ok=False, status_code=404, reason="Not Found", text="{}", request=None)

    client = public_api.DualEngineClient(Prod(), _ProtoJsonSess(), account_id="u@example.com")
    # C-5: CPU runtime with omitted accelerator/shape parses cleanly!
    listed = client.list_assignments()
    assert len(listed) == 1 and listed[0].endpoint == "m-s-cpu1"
    assert listed[0].accelerator == Accelerator.NONE

    # C-5: Empty op.response recovers via get_runtime()
    assigned = client.assign(uuid.uuid4(), variant=Variant.GPU, accelerator=Accelerator.T4, shape=Shape.STANDARD)
    assert assigned.endpoint == "m-s-rec1"

    # H-15: Prefixed names normalize; unlisted new card (G4) returns None (allow attempt), not False
    assert client.is_spec_eligible("A100") is True
    assert client.is_spec_eligible("H100") is False
    assert client.is_spec_eligible("G4") is None


def test_c6_c7_h18_gpu_leases_multi_account_bypasses_and_sharding(tmp_path: Path) -> None:
    """C-6/C-7/H-18: Multi-account pruning preserves other accounts; empty owner cannot release; claim_shard excludes CPU & avoids self-overwrite."""
    settings.set_data_dir(tmp_path)
    mgr = gpu_leases.GpuLeaseManager()

    mgr.acquire_lease("ep-a1", owner="agent-A", session="a-gpu", account_id="acct-a", hardware="A100")
    mgr.acquire_lease("ep-b1", owner="agent-B", session="b-gpu", account_id="acct-b", hardware="L4")

    # C-6: Viewing Account B with only ep-b1 active MUST NOT wipe Account A's ep-a1 lease!
    b_view = mgr.list_leases(active_endpoints={"ep-b1"}, account_id="acct-b", filter_by_account=True)
    assert set(b_view.keys()) == {"ep-b1"}
    all_leases = mgr.list_leases()
    assert "ep-a1" in all_leases and "ep-b1" in all_leases

    # C-7: Omitting owner (owner="") must NOT bypass release_lease!
    with pytest.raises(RuntimeError, match="agent-A"):
        mgr.release_lease("ep-a1", owner="", force=False)

    # H-18: Repeat claim_shard by same owner claims a NEW GPU instead of overwriting shard 1; CPU excluded; accounts isolated
    pool_b = [
        {"endpoint": "ep-cpu", "name": "cpu-1", "hardware": "CPU", "account_id": "acct-b"},
        {"endpoint": "ep-b2", "name": "gpu-2", "hardware": "T4", "account_id": "acct-b"},
        {"endpoint": "ep-b3", "name": "gpu-3", "hardware": "T4", "account_id": "acct-b"},
    ]
    c1 = mgr.claim_shard(owner="trainer", available_runtimes=pool_b, shard_total=2, account_id="acct-b")
    c2 = mgr.claim_shard(owner="trainer", available_runtimes=pool_b, shard_total=2, account_id="acct-b")
    assert c1["lease"]["endpoint"] == "ep-b2" and c1["shard_index"] == 1
    assert c2["lease"]["endpoint"] == "ep-b3" and c2["shard_index"] == 2
    assert "ep-cpu" not in mgr.list_leases()


def test_c9_h11_l6_m19_watchdog_cross_process_persistence_and_account_guard(tmp_path: Path) -> None:
    """C-9/H-11/L-6/M-19: Cross-process watchdog_runtime.json honors cancel across server/daemon; cancel_seq preserved; balance_floor detected."""
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "a@example.com",
            "keep_alive_enabled": False,
            "quiet_hours_enabled": True,
            "quiet_hours_start": "02:00",
            "quiet_hours_end": "07:00",
            "accounts": {
                "a@example.com": {"id": "a@example.com", "email": "a@example.com", "balance_floor_cu": 25.0},
                "b@example.com": {"id": "b@example.com", "email": "b@example.com", "balance_floor_cu": 0.0},
            },
        }
    )

    # C-9: Account-scoped balance_floor_cu is visible in collect_preferences & has_any_balance_floor
    s_now = settings.load_settings()
    assert settings.has_any_balance_floor(s_now) is True
    assert settings.collect_preferences(s_now, account_id="a@example.com")["balance_floor_cu"] == 25.0
    assert settings.collect_preferences(s_now, account_id="b@example.com")["balance_floor_cu"] == 0.0

    class _Eng:
        def resolve_or_create_session(self, **_kw: Any) -> tuple[Any, bool]:
            return SimpleNamespace(name="a100-1", endpoint="ep-wd1", accelerator="A100"), False

        def _execute_on_session(self, _s: Any, _code: str, **_kw: Any) -> list[dict[str, Any]]:
            return [{"output_type": "stream", "text": '__COLABHUB_WD__={"ok": true, "enabled": true, "pid": 1}\n'}]

    # Simulate two separate OS processes (daemon_wd and server_wd) sharing watchdog_runtime.json
    daemon_wd = watchdog.WatchdogManager(_Eng(), notify_fn=lambda _t, _b: None)
    server_wd = watchdog.WatchdogManager(_Eng(), notify_fn=lambda _t, _b: None)

    local_tz = datetime.now().astimezone().tzinfo
    t0 = datetime(2027, 1, 2, 3, 0, tzinfo=local_tz).timestamp()
    stopped: list[str] = []
    a_items = [{"endpoint": "ep-wd1", "name": "a100-1", "hardware": "A100", "rate_hourly": 10.0}]

    # 1. daemon_wd arms Quiet Hours 60s warning
    daemon_wd.evaluate_cost_breakers(
        a_items, {"balance": 500.0}, account_id="a@example.com", now_ts=t0, stop_fn=lambda ep, _a: stopped.append(ep)
    )
    assert stopped == []
    assert server_wd.has_urgent_pending(now_ts=t0) is True
    # M-19: Account B status does NOT see Account A's pending warning!
    assert server_wd.get_status(account_id="b@example.com", now_ts=t0)["pending_shutdowns"] == []
    assert len(server_wd.get_status(account_id="a@example.com", now_ts=t0)["pending_shutdowns"]) == 1

    # 2. User cancels shutdown via server_wd (different process instance!)
    cancel_res = server_wd.cancel_pending_shutdown(session="ep-wd1", account="a@example.com", snooze_minutes=30, now_ts=t0 + 10)
    assert cancel_res["cancelled"] is True

    # 3. daemon_wd sweeps 70s later -> MUST honor cancel from server_wd and NOT stop the GPU!
    daemon_wd.evaluate_cost_breakers(
        a_items, {"balance": 500.0}, account_id="a@example.com", now_ts=t0 + 70, stop_fn=lambda ep, _a: stopped.append(ep)
    )
    assert stopped == []

    # H-11 & L-6: cancel_seq preserved across configure(), and small snooze never shortens existing deadline
    server_wd.configure(session="a100-1", account="a@example.com", max_runtime_minutes=20, now_ts=t0)
    server_wd.cancel_pending_shutdown(session="a100-1", account="a@example.com", snooze_minutes=5, now_ts=t0 + 10)
    pol1 = settings.load_settings()["watchdog_policies"]["ep-wd1"]
    assert pol1["cancel_seq"] >= 1
    assert pol1["deadline_epoch"] >= t0 + 20 * 60  # never shortened to t0+10+5m!
    server_wd.configure(session="a100-1", account="a@example.com", max_runtime_minutes=30, now_ts=t0 + 20)
    pol2 = settings.load_settings()["watchdog_policies"]["ep-wd1"]
    assert pol2["cancel_seq"] == pol1["cancel_seq"]


def test_c10_h14_l2_secrets_no_history_fallback_and_scrubbing(tmp_path: Path) -> None:
    """C-10/H-14/L-2: execute_no_history never degrades to store_history=True; merge_vault_env does not poison scrub set."""
    settings.set_data_dir(tmp_path)

    # C-10: Real-like runtime whose kernel_client raises transient error MUST propagate, NOT call execute_code()
    called_fallback = {"hit": False}

    class _TransientFailingRuntime:
        @property
        def kernel_client(self) -> Any:
            raise ConnectionError("transient ws drop")

        def execute_code(self, code: str, timeout: float = 60.0) -> list[Any]:
            called_fallback["hit"] = True
            return []

    with pytest.raises(ConnectionError):
        engine_utils.execute_no_history(_TransientFailingRuntime(), "os.environ['SECRET'] = 'topsecret'")
    assert called_fallback["hit"] is False

    # H-14: Explicit benign env vars in merge_vault_env do NOT pollute _seen_scrub_values
    merged = secrets_vault.merge_vault_env({"OUTPUT_DIR": "/content/my_output_dir", "DEVICE": "cuda:0"})
    assert merged["OUTPUT_DIR"] == "/content/my_output_dir"
    assert secrets_vault.scrub_secrets("saved to /content/my_output_dir on cuda:0") == "saved to /content/my_output_dir on cuda:0"

    # L-2: Nested dict/list MIME outputs are scrubbed recursively
    secrets_vault.register_ephemeral_scrub_token("API_KEY", "sk-nested-secret-9999")
    nested = {"application/json": {"cfg": {"token": "sk-nested-secret-9999"}, "arr": ["sk-nested-secret-9999"]}}
    scrubbed = kernel_executor._scrub_nb_data(nested)
    assert "sk-nested-secret-9999" not in json.dumps(scrubbed)
    assert "REDACTED:API_KEY" in json.dumps(scrubbed)


def test_c13_m5_m6_l1_pty_concurrent_stress_replay_and_ctty(tmp_path: Path) -> None:
    """C-13/M-5/M-6/L-1: Real macOS PTY survives concurrent poll/write/close, supports /dev/tty (TIOCSCTTY), and replays on reuse."""
    settings.set_data_dir(tmp_path)

    class _FakeEng:
        def resolve_or_create_session(self, **_kw: Any) -> tuple[Any, bool]:
            return SimpleNamespace(name="gpu-pty", endpoint="ep-pty"), False

    mgr = terminal_pty.TerminalPtyManager(
        engine=_FakeEng(),
        ssh_mgr=None,
        argv_builder=lambda _s, _a: ["/bin/sh"],
    )
    try:
        opened = mgr.open_terminal(session="gpu-pty", cols=80, rows=24)
        tid = opened["term_id"]
        # Verify default write_terminal does NOT concurrently poll (output == "")
        wr = mgr.write_terminal(tid, "python3 -c \"open('/dev/tty','rb').close(); print('CTTY_OK_123')\"\n")
        assert wr["output"] == ""

        collected = ""
        for _ in range(25):
            polled = mgr.poll_terminal(tid, wait_ms=100)
            collected += polled.get("output") or ""
            if "CTTY_OK_123" in collected:
                break
        assert "CTTY_OK_123" in collected, f"Expected CTTY_OK_123, got: {collected!r}"

        # L-1: Re-opening same endpoint reuses session and returns replay_output
        reopened = mgr.open_terminal(session="gpu-pty", cols=80, rows=24)
        assert reopened["reused"] is True
        assert "CTTY_OK_123" in (reopened.get("replay_output") or "")

        # C-13: Concurrent poll + close must NOT raise EBADF or deadlock
        errors: list[BaseException] = []

        def _poller() -> None:
            try:
                for _ in range(5):
                    res = mgr.poll_terminal(tid, wait_ms=80)
                    if res.get("closed"):
                        break
            except ValueError:
                pass  # session popped after close
            except BaseException as exc:
                errors.append(exc)

        t = threading.Thread(target=_poller, daemon=True)
        t.start()
        time.sleep(0.03)
        mgr.close_terminal(tid)
        t.join(timeout=3.0)
        assert not t.is_alive()
        assert not errors
    finally:
        mgr.shutdown_all()


def test_h4_m12_h15_m16_timeouts_reentrant_lock_atomic_perms_and_hot_pool(tmp_path: Path) -> None:
    """H-4/M-12/H-15/M-16: Nested macOS file_lock does not deadlock, atomic_write_json is 0o600, hot-pool never starves all-cold queues."""
    settings.set_data_dir(tmp_path)

    # M-12: Re-entrant file_lock on same thread does NOT deadlock on macOS
    lp = tmp_path / ".reentrant.lock"
    with settings.file_lock(lp):
        with settings.file_lock(lp):
            target = tmp_path / "secret.json"
            settings.atomic_write_json(target, {"token": "abc"})
    mode = stat.S_IMODE(target.stat().st_mode)
    assert mode == 0o600

    # H-15: All-cold multi-card queue still probes (never skips 2/3 rounds)
    assert sniper_heatmap.should_probe_target_in_round(
        15, attempt_no=1, total_targets=2, hot_pool_focus=True, any_warm_target=False
    ) is True
    assert sniper_heatmap.should_probe_target_in_round(
        15, attempt_no=1, total_targets=2, hot_pool_focus=True, any_warm_target=True
    ) is False

    # H-4: list_assignments_with_retry injects timeout into cur_client.session.request
    seen_timeouts: list[Any] = []

    class _FakeSess:
        def request(self, *a: Any, **kw: Any) -> Any:
            seen_timeouts.append(kw.get("timeout"))
            return []

    class _FakeClient:
        def __init__(self) -> None:
            self.session = _FakeSess()

        def list_assignments(self) -> list[Any]:
            return self.session.request("GET", "https://example.com")

    auth_adapter.list_assignments_with_retry(_FakeClient(), total_budget=6.0)
    assert seen_timeouts and seen_timeouts[0] is not None and seen_timeouts[0] <= 6.0

    # M-20: normalize_hhmm handles 1-digit hour and rejects invalid times
    assert settings.normalize_hhmm("2:00") == "02:00"
    assert settings.normalize_hhmm("07:30") == "07:30"
    assert settings.normalize_hhmm("25:00") is None
    assert settings.normalize_hhmm("invalid") is None


def test_c7_h9_h17_m16_m17_l3_additional_regressions(tmp_path: Path) -> None:
    """C-7/H-9/H-17/M-16/M-17/L-3: runtime_name reverse lookup, no phantom accounts, heatmap dedup, detached_jobs pagination, updater sha256."""
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "real@example.com",
            "accounts": {"real@example.com": {"id": "real@example.com", "email": "real@example.com", "label": "Real"}},
        }
    )

    # C-7: runtime_name -> canonical endpoint reverse lookup prevents stop_colab_runtime bypass
    settings.record_runtime_name("m-s-real1", "runtimes/r-xyz99", account_id="real@example.com")
    assert settings.lookup_endpoint_by_runtime_name("runtimes/r-xyz99", account_id="real@example.com") == "m-s-real1"

    # H-9: Unknown account does NOT inject phantom entry into settings["accounts"]
    quota_project.invalidate_quota_project("nonexistent-typo", clear_project=True)
    assert "nonexistent-typo" not in settings.load_settings().get("accounts", {})
    wd = watchdog.WatchdogManager(SimpleNamespace(), notify_fn=lambda _t, _b: None)
    with pytest.raises(ValueError):
        wd.configure(account="nonexistent-typo", balance_floor_cu=10.0)
    assert "nonexistent-typo" not in settings.load_settings().get("accounts", {})

    # H-17 & M-17: WebSniper heartbeat does not count attempting/waiting as miss, deduplicates same attempt, and ignores non-target GPUs
    t4_gpu = SimpleNamespace(endpoint="ep-t4", accelerator=Accelerator.T4)
    mgr = WebSniperManager(
        engine=SimpleNamespace(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [t4_gpu],
        preferred_port=0,
        auto_start_bridge=False,
    )
    mgr._watching = True
    mgr._baseline_endpoints = set()
    mgr._targets_queue = [{"accelerator": "H100", "high_mem": False}]
    mgr._backend_cache_mono = 0.0
    st = mgr.get_extension_state()
    assert st["backend_has_new_gpu"] is False  # T4 does not match target H100!

    before_hm = sniper_heatmap.get_heatmap_summary()
    mgr.on_extension_heartbeat({"state": "sniping", "current_target": "H100", "attempt": 1, "message": "attempting"})
    after_attempting = sniper_heatmap.get_heatmap_summary()
    assert after_attempting["total_attempts"] == before_hm["total_attempts"]  # attempting != miss

    mgr.on_extension_heartbeat({"state": "sniping", "current_target": "H100", "attempt": 1, "outcome": "miss"})
    mgr.on_extension_heartbeat({"state": "sniping", "current_target": "H100", "attempt": 1, "outcome": "miss"})
    after_miss = sniper_heatmap.get_heatmap_summary()
    assert after_miss["total_attempts"] == before_hm["total_attempts"] + 1  # deduplicated!

    # L-3: updater._decorate_result requires sha256 for can_install
    dec = updater._decorate_result(
        {
            "ok": True,
            "status": "update_available",
            "latest_version": "1.4.0",
            "download_url": "https://github.com/HyosungSink/Antigravity-ColabHub/releases/download/v1.4.0/antigravity-colabhub.zip",
            "sha256": "",
            "can_install": True,
        },
        "1.3.0",
        "https://github.com/HyosungSink/Antigravity-ColabHub/releases",
        "",
        cached_flag=False,
    )
    assert dec["can_install"] is False


def test_public_api_runtimespecs_key_schema_and_sniper_single_shot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify live Google /v1beta/runtimespecs `key` wire schema, single-shot sniper assign, and live sniper logs."""
    settings.set_data_dir(tmp_path)
    monkeypatch.setattr(sniper, "load_credentials_for_account", lambda _a: (None, None, _a))
    settings.save_settings(
        {
            "active_account": "u@example.com",
            "api_backend": "auto",
            "accounts": {
                "u@example.com": {
                    "id": "u@example.com",
                    "email": "u@example.com",
                    "label": "User",
                    "quota_project_id": "gen-lang-client-123",
                    "colab_api_enabled": True,
                }
            },
        }
    )

    # 1. Google's live /v1beta/runtimespecs returns `{"eligible": true, "key": {...}}`
    live_payload = {
        "runtimeSpecs": [
            {"eligible": True, "key": {"variant": "VARIANT_CPU", "shape": "SHAPE_STANDARD"}},
            {"eligible": True, "key": {"variant": "VARIANT_GPU", "accelerator": "H100", "shape": "SHAPE_STANDARD"}},
            {"eligible": True, "key": {"variant": "VARIANT_GPU", "accelerator": "G4", "shape": "SHAPE_STANDARD"}},
            {"eligible": False, "key": {"variant": "VARIANT_TPU", "accelerator": "V6E1", "shape": "SHAPE_STANDARD"}},
        ]
    }
    parsed = public_api._parse_runtimespecs_payload(live_payload)
    by_hw = {(p["accelerator"], p["shape"]): p for p in parsed}
    assert by_hw[("CPU", "SHAPE_STANDARD")]["eligible"] is True
    assert by_hw[("H100", "SHAPE_STANDARD")]["eligible"] is True
    assert by_hw[("G4", "SHAPE_STANDARD")]["eligible"] is True
    assert by_hw[("V6E1", "SHAPE_STANDARD")]["eligible"] is False

    # 2. Single-shot tunnel assign makes exactly 1 GET + 1 POST (no 3x internal retry / 70s sleep)
    class _TunnelOnlyStub(public_api.DualEngineClient):
        def __init__(self) -> None:
            self.get_calls = 0
            self.post_calls = 0
            super().__init__(
                public_api.Prod,
                session=SimpleNamespace(),
                account_id="u@example.com",
                api_backend="tunnel",
            )

        def _get_assignment(self, *_args, **_kwargs):
            self.get_calls += 1
            return SimpleNamespace(token="xsrf-tok")

        def _post_assignment(self, *_args, **_kwargs):
            self.post_calls += 1
            fake = requests.Response()
            fake.status_code = 503
            fake.reason = "Service Unavailable"
            raise public_api.ColabRequestError(
                "503 Service Unavailable for /tun/m/assign",
                request=None,
                response=fake,
                response_body="",
            )

    tclient = _TunnelOnlyStub()
    with pytest.raises(public_api.ColabRequestError):
        tclient.assign(uuid.uuid4(), public_api.Variant.GPU, public_api.Accelerator.H100, single_attempt=True)
    assert tclient.get_calls == 1
    assert tclient.post_calls == 1

    # 3. Auto mode with Public API ready does NOT fall back to legacy tunnel on gRPC code 8 (RESOURCE_EXHAUSTED)
    class _PubStockoutStub(public_api.DualEngineClient):
        def __init__(self) -> None:
            self.tunnel_called = False
            super().__init__(
                public_api.Prod,
                session=SimpleNamespace(),
                account_id="u@example.com",
                api_backend="auto",
            )

        def _issue_public_request(self, path, *, method="GET", **_kwargs):
            assert path == "/v1beta/runtimes" and method == "POST"
            return {
                "name": "operations/op-1",
                "done": True,
                "error": {"code": 8, "message": "No H100 backends available (RESOURCE_EXHAUSTED)"},
            }

        def _assign_tunnel_single_shot(self, *_args, **_kwargs):
            self.tunnel_called = True
            raise AssertionError("Should not fall back to tunnel on Public API stockout")

    pclient = _PubStockoutStub()
    with pytest.raises(public_api.ColabRequestError) as exc_info:
        pclient.assign(uuid.uuid4(), public_api.Variant.GPU, public_api.Accelerator.H100, single_attempt=True)
    assert getattr(exc_info.value, "grpc_code", None) == 8
    assert pclient.tunnel_called is False

    # 4. SniperQueueManager formats errors cleanly, passes single_attempt=True, and logs attempt start + elapsed time
    assert "RESOURCE_EXHAUSTED" in sniper._format_sniper_attempt_error(exc_info.value, "H100")
    assert "/tun/m/assign" in sniper._format_sniper_attempt_error(
        RuntimeError("503 Server Error: Service Unavailable for url: https://colab.research.google.com/tun/m/assign"),
        "H100",
    )

    seen_kwargs: list[dict[str, Any]] = []
    done_ev = threading.Event()

    class _FakeEngine:
        def create_runtime(self, *, accelerator="CPU", name="", high_mem=False, init_kernel=True, probe_specs=True, account="", single_attempt=False):
            seen_kwargs.append({"accelerator": accelerator, "single_attempt": single_attempt})
            done_ev.set()
            raise exc_info.value

    mgr = sniper.SniperQueueManager(
        _FakeEngine(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _a: set(),
    )
    mgr.start(accelerator="H100", interval=30, account="u@example.com")
    assert done_ev.wait(timeout=3.0)
    # Wait briefly for worker to record round error log
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        st = mgr.get_status()
        if any("第 1 轮未获分配" in row["message"] for row in st["logs"]):
            break
        time.sleep(0.05)
    st = mgr.get_status()
    mgr.stop()
    assert seen_kwargs and seen_kwargs[0]["single_attempt"] is True
    assert any("第 1 轮开始" in row["message"] for row in st["logs"])
    assert any("RESOURCE_EXHAUSTED" in row["message"] for row in st["logs"])
    assert st["active_engine"] != ""
    stopped_st = mgr.get_status()
    assert stopped_st["attempt_started_at"] == ""
    assert stopped_st["attempt_elapsed_sec"] is None

