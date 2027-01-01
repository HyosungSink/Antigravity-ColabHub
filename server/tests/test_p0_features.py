"""Comprehensive unit & integration tests for all 4 P0 capabilities:
- P0-1: Cloud VM auto-stop watchdog (+2h extend, Keep Plan sync) & local CU hard circuit breakers
- P0-2: Detached cloud long jobs + 0-LLM-Token tqdm/Epoch/Auto-ETA/Loss/Error parser
- P0-3: Upgraded GPU Sniper (Min VRAM guard, fallback queue, anti-duplicate guard, scheduled start, init script)
- P0-4: Multi-account ControlMaster SSH & multiplexed local port forwarding
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from detached_jobs import DetachedJobManager, parse_training_telemetry
from settings import set_data_dir, update_settings
from sniper import (
    SniperQueueManager,
    parse_scheduled_start,
    parse_target_chain,
    vram_meets_minimum,
)
from ssh_bridge import build_colab_ssh_ws_url, ensure_ssh_keypair
from ssh_tunnel import (
    SshTunnelManager,
    build_control_socket_path,
    upsert_ssh_config_block,
)
from watchdog import WatchdogManager, normalize_keep_paths


# ==================== P0-1: Watchdog & Cost Circuit Breaker ====================


def test_watchdog_configure_extend_disable_and_cost_breakers(tmp_path: Path) -> None:
    set_data_dir(tmp_path)
    deployed_payloads: list[str] = []
    stopped_endpoints: list[str] = []
    notifications: list[tuple[str, str]] = []

    class FakeEngine:
        def resolve_or_create_session(self, session="", auto_create=False, account="", **_kw):
            return SimpleNamespace(name="train-a100", endpoint="m-s-wd01", accelerator="A100"), False

        def _execute_on_session(self, s, code, label="", timeout=30.0, account=""):
            deployed_payloads.append(code)
            if "keep-plan-sync" in label:
                return [{"output_type": "stream", "text": '__COLABHUB_SYNC__={"synced": ["/content/checkpoints"], "errors": []}\n'}]
            return [{"output_type": "stream", "text": '__COLABHUB_WD__={"ok": true, "enabled": true, "pid": 4321}\n'}]

        def stop_runtime(self, ep, account=""):
            stopped_endpoints.append(ep)
            return ep

    wd = WatchdogManager(FakeEngine(), notify_fn=lambda t, b: notifications.append((t, b)))

    # Path traversal must be rejected
    with pytest.raises(ValueError):
        normalize_keep_paths("/content/../../etc/passwd")

    t0 = 1_800_000_000.0
    cfg = wd.configure(
        session="train-a100",
        max_runtime_minutes=120,
        idle_stop_minutes=30,
        spending_cap_cu=15.0,
        balance_floor_cu=25.0,
        keep_paths="/content/checkpoints, outputs",
        now_ts=t0,
    )
    assert cfg["ok"] is True
    assert cfg["policy"]["remaining_minutes"] == 120
    assert cfg["policy"]["idle_stop_minutes"] == 30
    assert cfg["policy"]["spending_cap_cu"] == 15.0
    assert cfg["policy"]["keep_paths"] == ["/content/checkpoints", "/content/outputs"]
    assert cfg["policy"]["vm_pid"] == 4321
    assert len(deployed_payloads) == 1

    # One-click +2h extension
    ext = wd.extend(session="train-a100", extend_hours=2.0, now_ts=t0 + 600)
    assert ext["ok"] is True
    assert ext["policy"]["remaining_minutes"] == 230  # 110m left + 120m added

    # Spending cap circuit breaker: simulate 20 CU drop (exceeds 15 CU cap)
    assignments = [{"endpoint": "m-s-wd01", "name": "train-a100", "hardware": "A100", "rate_hourly": 6.9}]
    res1 = wd.evaluate_cost_breakers(assignments, {"balance": 100.0}, now_ts=t0)
    assert res1["triggered"] == []
    res2 = wd.evaluate_cost_breakers(assignments, {"balance": 80.0}, now_ts=t0 + 3600)
    assert len(res2["triggered"]) == 1
    assert res2["triggered"][0]["stopped"] is True
    assert res2["triggered"][0]["synced_paths"] == ["/content/checkpoints"]
    assert stopped_endpoints == ["m-s-wd01"]
    assert len(notifications) == 1

    # Balance floor circuit breaker: stops GPU (<= 25 CU) but leaves free CPU untouched
    stopped_endpoints.clear()
    assignments_floor = [
        {"endpoint": "m-s-cpu", "name": "cpu-box", "hardware": "CPU", "rate_hourly": 0.0},
        {"endpoint": "m-s-l4", "name": "l4-box", "hardware": "L4", "rate_hourly": 1.65},
    ]
    res3 = wd.evaluate_cost_breakers(assignments_floor, {"balance": 20.0}, now_ts=t0 + 7200)
    assert len(res3["triggered"]) == 1
    assert res3["triggered"][0]["endpoint"] == "m-s-l4"
    assert stopped_endpoints == ["m-s-l4"]

    # Disable removes policy cleanly
    wd.configure(session="train-a100", max_runtime_minutes=60, now_ts=t0)
    dis = wd.disable(session="train-a100", now_ts=t0 + 10)
    assert dis["ok"] is True
    assert "m-s-wd01" not in dis["policies"]


# ==================== P0-2: Detached Jobs & 0-Token Telemetry ====================


def test_zero_token_training_telemetry_parser() -> None:
    sample_log = """\
Starting training run...
Epoch 1/5 - Step 100/1000 | loss: 2.4500 | val_loss: 2.6100 | lr: 1e-4
{'loss': 1.8200, 'eval_loss': 1.9500, 'learning_rate': 8e-5, 'epoch': 2}
45%|████▌     | 450/1000 [03:12<03:54, 2.34it/s]
Step 450/1000 | train_loss=1.1234 | val_loss=1.3005
Traceback (most recent call last):
  File "train.py", line 88, in <module>
torch.cuda.OutOfMemoryError: CUDA out of memory. Tried to allocate 2.00 GiB
"""
    tel = parse_training_telemetry(sample_log, started_epoch=1000.0, now_epoch=1200.0)
    assert tel["progress_pct"] == 45.0
    assert tel["current"] == 450
    assert tel["total"] == 1000
    assert tel["rate"] == "2.34it/s"
    assert tel["eta_seconds"] == 234  # 3*60 + 54
    assert tel["eta_human"] == "3m54s"
    assert tel["latest_metrics"]["loss"] == pytest.approx(1.1234)
    assert tel["latest_metrics"]["val_loss"] == pytest.approx(1.3005)
    assert tel["latest_metrics"]["lr"] == pytest.approx(8e-5)
    assert len(tel["loss_series"]) == 3
    assert any("OutOfMemoryError" in e["text"] for e in tel["error_lines"])
    assert any("Traceback" in e["text"] for e in tel["error_lines"])

    # Auto-ETA extrapolation when tqdm native ETA is absent
    tel2 = parse_training_telemetry(
        "Epoch 2/10\nCOLABHUB_PROGRESS: 25%\n", started_epoch=1000.0, now_epoch=1100.0
    )
    assert tel2["progress_pct"] == 25.0
    assert tel2["eta_seconds"] == 300  # 100s for 25% -> 300s remaining for 75%


def test_detached_job_lifecycle_start_poll_stop(tmp_path: Path) -> None:
    set_data_dir(tmp_path)
    vm_state: dict[str, Any] = {"alive": True, "exit_code": None}

    class FakeEngine:
        def resolve_or_create_session(self, **_kw):
            return SimpleNamespace(name="gpu-l4", endpoint="m-s-job1", accelerator="L4"), False

        def _execute_on_session(self, s, code, label="", timeout=30.0, account=""):
            if label.startswith("start-"):
                jid = label[len("start-") :]
                return [
                    {
                        "output_type": "stream",
                        "text": f'__COLABHUB_JOB_START__={{"job_id": "{jid}", "pid": 9876, "log_path": "/tmp/colabhub_jobs/{jid}/output.log"}}\n',
                    }
                ]
            if label.startswith("poll-"):
                log_raw = "Step 50/100 | loss=0.42 | val_loss=0.51\n50%|#####| 50/100 [01:00<01:00, 0.83it/s]\n"
                payload = {
                    "exists": True,
                    "pid": 9876,
                    "alive": vm_state["alive"],
                    "exit_code": vm_state["exit_code"],
                    "finished_at": "",
                    "total_size": len(log_raw.encode()),
                    "line_offset": 0,
                    "log_b64": base64.b64encode(log_raw.encode()).decode("ascii"),
                }
                return [{"output_type": "stream", "text": f"__COLABHUB_JOB_POLL__={json.dumps(payload)}\n"}]
            if label.startswith("stop-"):
                vm_state["alive"] = False
                vm_state["exit_code"] = -15
                return [{"output_type": "stream", "text": '__COLABHUB_JOB_STOP__={"killed": true}\n'}]
            return []

    mgr = DetachedJobManager(FakeEngine())
    started = mgr.start_job(code="print('train')", label="lora-sft", session="gpu-l4")
    assert started["ok"] is True
    jid = started["job_id"]
    assert started["pid"] == 9876

    polled = mgr.get_job_logs(jid)
    assert polled["ok"] is True
    assert polled["status"] == "running"
    assert polled["telemetry"]["progress_pct"] == 50.0
    assert polled["telemetry"]["latest_metrics"]["loss"] == 0.42

    stopped = mgr.stop_job(jid)
    assert stopped["ok"] is True
    assert stopped["status"] == "stopped"
    assert len(mgr.list_jobs()) == 1


# ==================== P0-3: Advanced GPU Sniper ====================


def test_sniper_vram_guard_fallback_queue_and_anti_duplicate(tmp_path: Path) -> None:
    set_data_dir(tmp_path)

    def _seed(s: dict[str, Any]) -> None:
        s["active_account"] = "a@example.com"
        s["accounts"] = {"a@example.com": {"id": "a@example.com", "email": "a@example.com", "label": "主号"}}

    update_settings(_seed)

    # Pure helper checks (T4 supports High-RAM; L4 is single-shape)
    chain = parse_target_chain("H100", fallback_accelerators="A100,T4:highmem,H100")
    assert [(c["accelerator"], c["high_mem"]) for c in chain] == [
        ("H100", False),
        ("A100", False),
        ("T4", True),
    ]
    assert vram_meets_minimum(79.3, 80.0) is True
    assert vram_meets_minimum(40.0, 80.0) is False
    dt_sched = parse_scheduled_start("23:59")
    assert dt_sched is not None and dt_sched.tzinfo == timezone.utc

    # 1. Min VRAM Guard + Priority Fallback + Init Script test
    released: list[str] = []
    init_calls: list[dict[str, Any]] = []
    calls = {"n": 0}

    class FakeDetached:
        def start_job(self, **kw):
            init_calls.append(kw)
            return {"job_id": "job-init01"}

    class FakeEngineVram:
        def create_runtime(self, accelerator="", **_kw):
            calls["n"] += 1
            if calls["n"] == 1:
                # First try H100 -> capacity unavailable
                raise RuntimeError("No H100 capacity")
            if calls["n"] == 2:
                # Fallback A100 -> downgraded 40GB! Must be rejected when min_vram_gb=80
                return SimpleNamespace(name="a100-40g", endpoint="ep-40g", accelerator="A100", machine_shape=0)
            # Next round A100 -> real 80GB (79.5 GB)!
            return SimpleNamespace(name="a100-80g", endpoint="ep-80g", accelerator="A100", machine_shape=0)

        def get_cached_specs(self, ep, account_id=None):
            return {"gpu_vram_total_gb": 40.0 if ep == "ep-40g" else 79.5}

        def stop_runtime(self, ep, account=""):
            released.append(ep)
            return ep

    sniper = SniperQueueManager(
        FakeEngineVram(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _aid: set(),
        detached_jobs=FakeDetached(),
    )
    # Use monkeypatched small interval via _try_acquire_once / fast worker
    # Direct unit test of _try_acquire_once on 40G rejection vs 80G acceptance:
    acct = {"id": "a@example.com", "label": "主号"}
    # Attempt 1: H100 fails
    s1, _, err1, rej1 = sniper._try_acquire_once(
        acct=acct, target={"accelerator": "H100", "high_mem": False}, session_name="", min_vram_gb=80.0
    )
    assert s1 is None and err1 is not None and rej1 is False
    # Attempt 2: A100 40GB rejected & auto-released!
    s2, vram2, err2, rej2 = sniper._try_acquire_once(
        acct=acct, target={"accelerator": "A100", "high_mem": False}, session_name="", min_vram_gb=80.0
    )
    assert s2 is None and vram2 == 40.0 and rej2 is True
    assert released == ["ep-40g"]
    assert sniper.get_status()["vram_rejections"] == 1
    # Attempt 3: A100 79.5GB accepted!
    s3, vram3, err3, rej3 = sniper._try_acquire_once(
        acct=acct, target={"accelerator": "A100", "high_mem": False}, session_name="", min_vram_gb=80.0
    )
    assert s3 is not None and s3.endpoint == "ep-80g" and vram3 == 79.5 and err3 is None and rej3 is False
    init_meta = sniper._run_post_acquire_init("nvidia-smi", s3, "a@example.com")
    assert init_meta["init_job_id"] == "job-init01"
    assert len(init_calls) == 1

    # 2. Anti-Duplicate Allocation Guard on uncertain timeout
    ep_snapshots = [set(), {"ep-secret-created"}]

    class FakeEngineTimeout:
        def create_runtime(self, **_kw):
            raise TimeoutError("Read timed out while waiting for assignment")

        def resolve_or_create_session(self, session="", **_kw):
            return SimpleNamespace(name="adopted-l4", endpoint=session, accelerator="L4", machine_shape=0), False

        def get_cached_specs(self, ep, account_id=None):
            return {"gpu_vram_total_gb": 24.0}

    sniper_dup = SniperQueueManager(
        FakeEngineTimeout(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _aid: ep_snapshots.pop(0),
    )
    adopted, vram_d, err_d, _ = sniper_dup._try_acquire_once(
        acct=acct, target={"accelerator": "L4", "high_mem": False}, session_name="", min_vram_gb=20.0
    )
    assert adopted is not None and adopted.endpoint == "ep-secret-created"
    assert vram_d == 24.0 and err_d is None
    assert sniper_dup.get_status()["anti_dup_recoveries"] == 1


# ==================== P0-4: ControlMaster SSH & Local Port Forwarding ====================


def test_ssh_key_provisioning_control_path_and_multiplexed_forwards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    set_data_dir(tmp_path)

    # 1. Control socket path always fits macOS 104-byte sun_path limit even with huge data_dir
    long_dir = tmp_path / ("very_long_directory_segment_" * 4)
    set_data_dir(long_dir)
    cpath = build_control_socket_path("m-s-abcdef123456")
    assert len(str(cpath)) <= 96
    set_data_dir(tmp_path)

    # 2. Auto Ed25519 key provisioning + RSA rejection
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    priv, pub = ensure_ssh_keypair()
    assert priv.is_file()
    assert pub.startswith("ssh-ed25519 ")
    rsa_pub = tmp_path / "id_rsa.pub"
    rsa_pub.write_text("ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQCfake user@host\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Ed25519"):
        ensure_ssh_keypair(str(rsa_pub))

    # 3. WS URL format check
    ws_u = build_colab_ssh_ws_url("https://8080-gpu.prod.colab.googleusercontent.com", "tok123")
    assert ws_u.startswith("wss://8080-gpu.prod.colab.googleusercontent.com/colab/ssh?colab-runtime-proxy-token=tok123")

    # 4. Safe ~/.ssh/config upsert (insert + idempotent update)
    cfg_file = tmp_path / ".ssh" / "config"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text("Host existing-server\n    HostName 10.0.0.1\n", encoding="utf-8")
    upsert_ssh_config_block("colabhub-a100", "Host colabhub-a100\n    User root", config_path=cfg_file)
    upsert_ssh_config_block("colabhub-a100", "Host colabhub-a100\n    User root\n    Port 22", config_path=cfg_file)
    txt = cfg_file.read_text(encoding="utf-8")
    assert "Host existing-server" in txt
    assert txt.count("# >>> colabhub:colabhub-a100 >>>") == 1
    assert "Port 22" in txt

    # 5. ControlMaster multiplexing: 2 forwards share ONE master start
    cmds_run: list[list[str]] = []
    created_socks: list[Path] = []
    master_alive = {"ok": False}

    def fake_run(cmd, **_kw):
        cmds_run.append(list(cmd))
        if "-M" in cmd:
            master_alive["ok"] = True
            # Create dummy socket file so control_path.exists() is True
            s_idx = cmd.index("-S") + 1
            sock_p = Path(cmd[s_idx])
            sock_p.write_text("sock", encoding="utf-8")
            created_socks.append(sock_p)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if "-O" in cmd:
            op = cmd[cmd.index("-O") + 1]
            if op == "check":
                return subprocess.CompletedProcess(cmd, 0 if master_alive["ok"] else 1, "", "")
            if op == "exit":
                master_alive["ok"] = False
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    class FakeEngineSsh:
        def resolve_or_create_session(self, session="", **_kw):
            return SimpleNamespace(name="gpu-a100", endpoint="m-s-ssh1", accelerator="A100"), False

    ssh_mgr = SshTunnelManager(FakeEngineSsh(), run_cmd=fake_run)
    try:
        # Use high ephemeral ports unlikely to be busy
        f1 = ssh_mgr.start_forward(remote_port=6006, local_port=46006, session="gpu-a100", label="TensorBoard")
        assert f1["ok"] is True
        assert f1["forward"]["local_url"] == "http://127.0.0.1:46006"

        f2 = ssh_mgr.start_forward(remote_port=8000, local_port=48000, session="gpu-a100", label="vLLM")
        assert f2["ok"] is True
        # Master (-M) was started ONLY ONCE across both port forwards!
        master_starts = [c for c in cmds_run if "-M" in c]
        assert len(master_starts) == 1
        assert len(ssh_mgr.list_forwards()) == 2

        ssh_mgr.stop_forward(local_port=46006)
        assert len(ssh_mgr.list_forwards()) == 1

        cfg_res = ssh_mgr.get_ssh_config(session="gpu-a100", write_ssh_config=True)
        assert cfg_res["ok"] is True
        assert cfg_res["ssh_command"] == "ssh colabhub-gpu-a100"
        assert "ControlMaster auto" in cfg_res["ssh_config_block"]

        ssh_mgr.stop_endpoint("m-s-ssh1")
        assert ssh_mgr.list_forwards() == []
    finally:
        for sock_p in created_socks:
            sock_p.unlink(missing_ok=True)
