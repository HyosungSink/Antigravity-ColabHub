"""Comprehensive tests for v1.3.0 features (Items 1, 2, 4, 7, 8, 11, 12)."""

from __future__ import annotations

import base64
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import gpu_leases
import public_api
import quota_project
import secrets_vault
import settings
import sniper_heatmap
import terminal_pty
import watchdog
from colab_cli.client import Accelerator, Prod, Shape, Variant
from file_transfer import FileTransferMixin
from web_sniper_bridge import WebSniperManager


def test_item1_quota_project_bootstrap_and_tos_detection(tmp_path: Path) -> None:
    """Item 1: Zero-gcloud free GCP quota project auto-create, ServiceUsage enable, and TOS_NOT_ACCEPTED."""
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "dev@example.com",
            "accounts": {"dev@example.com": {"id": "dev@example.com", "email": "dev@example.com", "label": "Dev"}},
        }
    )

    # 1. Selection priority picks colabhub-api-* > agy-colab-api-* > Default Gemini Project
    ordered = quota_project.select_safe_free_quota_projects(
        [
            {"projectId": "gen-lang-client-999", "displayName": "Default Gemini Project", "state": "ACTIVE"},
            {"projectId": "other-paid-project", "displayName": "Prod Billing", "state": "ACTIVE"},
            {"projectId": "colabhub-api-abcd1234", "displayName": "ColabHub Free", "state": "ACTIVE"},
            {"projectId": "colab-cli-public-api-1", "state": "ACTIVE"},
            {"projectId": "colabhub-api-deleted", "state": "DELETE_REQUESTED"},
        ]
    )
    assert ordered == [
        "colabhub-api-abcd1234",
        "colab-cli-public-api-1",
        "gen-lang-client-999",
    ]

    # 2. TOS_NOT_ACCEPTED raises structured QuotaProjectError with AccountChooser URL
    class _TosSess:
        def request(self, method, url, **_kw):
            return SimpleNamespace(
                ok=False,
                status_code=403,
                text='{"error":{"message":"User must accept Google Cloud Terms of Service (TOS_NOT_ACCEPTED)"}}',
            )

    with pytest.raises(quota_project.QuotaProjectError) as exc_info:
        quota_project.ensure_quota_project(
            SimpleNamespace(),
            "dev@example.com",
            session_factory=lambda _c: _TosSess(),
            sleep_fn=lambda _s: None,
        )
    assert exc_info.value.code == "TOS_NOT_ACCEPTED"
    assert "AccountChooser" in exc_info.value.tos_url
    assert "dev%40example.com" in exc_info.value.tos_url

    # 3. Full auto-create + enable flow when no free project exists yet
    calls: list[tuple[str, str]] = []
    created_pid_holder = {"pid": ""}

    class _CreateSess:
        def request(self, method, url, **kw):
            calls.append((method, url))
            if "projects:search" in url:
                return SimpleNamespace(ok=True, status_code=200, text=json.dumps({"projects": []}))
            if url.endswith("/v3/projects") and method == "POST":
                pid = kw["json"]["projectId"]
                created_pid_holder["pid"] = pid
                return SimpleNamespace(
                    ok=True, status_code=200, text=json.dumps({"name": "operations/cp.1", "done": False})
                )
            if "operations/cp.1" in url:
                return SimpleNamespace(
                    ok=True,
                    status_code=200,
                    text=json.dumps({"name": "operations/cp.1", "done": True, "response": {"projectId": created_pid_holder["pid"]}}),
                )
            if url.endswith("/services/colaboratory.googleapis.com") and method == "GET":
                return SimpleNamespace(ok=True, status_code=200, text=json.dumps({"state": "DISABLED"}))
            if ":enable" in url and method == "POST":
                return SimpleNamespace(ok=True, status_code=200, text=json.dumps({"name": "operations/en.1", "done": True}))
            return SimpleNamespace(ok=False, status_code=404, text="{}")

    pid = quota_project.ensure_quota_project(
        SimpleNamespace(),
        "dev@example.com",
        session_factory=lambda _c: _CreateSess(),
        poll_interval_sec=0.0,
        propagation_delay_sec=0.0,
        sleep_fn=lambda _s: None,
    )
    assert pid.startswith("colabhub-api-")
    cached_pid, cached_enabled = quota_project.get_cached_quota_project("dev@example.com")
    assert cached_pid == pid and cached_enabled is True


def test_item1_public_api_v1beta_dual_engine_assign_wait_specs_and_delete(tmp_path: Path) -> None:
    """Item 1: DualEngineClient POST /v1beta/runtimes -> :wait LRO -> runtimespecs -> dual-key DELETE."""
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "u@example.com",
            "api_backend": "auto",
            "accounts": {
                "u@example.com": {
                    "id": "u@example.com",
                    "email": "u@example.com",
                    "quota_project_id": "colabhub-api-test1",
                    "colab_api_enabled": True,
                }
            },
        }
    )

    seen_reqs: list[dict[str, Any]] = []
    wait_calls = {"n": 0}
    exp_iso = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

    class _FakePubSession:
        def request(self, method, url, headers=None, params=None, json=None, **_kw):
            seen_reqs.append({"method": method, "url": url, "headers": dict(headers or {}), "params": params, "json": json})
            assert headers and headers.get("x-goog-user-project") == "colabhub-api-test1"
            assert not (params and "authuser" in params)

            if method == "GET" and url.endswith("/v1beta/runtimespecs"):
                body = {
                    "runtimeSpecs": [
                        {"runtimeSpec": {"variant": "VARIANT_GPU", "accelerator": "A100", "shape": "SHAPE_STANDARD"}, "eligible": True},
                        {"runtimeSpec": {"variant": "VARIANT_GPU", "accelerator": "H100", "shape": "SHAPE_STANDARD"}, "eligible": False},
                    ]
                }
                return SimpleNamespace(ok=True, status_code=200, reason="OK", text=json_dumps(body), request=None)

            if method == "POST" and url.endswith("/v1beta/runtimes"):
                return SimpleNamespace(
                    ok=True,
                    status_code=200,
                    reason="OK",
                    text=json_dumps({"name": "operations/create-op-1", "done": False}),
                    request=None,
                )

            if method == "GET" and "operations/create-op-1:wait" in url:
                wait_calls["n"] += 1
                if wait_calls["n"] == 1:
                    return SimpleNamespace(
                        ok=True,
                        status_code=200,
                        reason="OK",
                        text=json_dumps({"name": "operations/create-op-1", "done": False}),
                        request=None,
                    )
                return SimpleNamespace(
                    ok=True,
                    status_code=200,
                    reason="OK",
                    text=json_dumps(
                        {
                            "name": "operations/create-op-1",
                            "done": True,
                            "response": {
                                "name": "runtimes/r-abc123",
                                "connectionInfo": {
                                    "endpoint": "m-s-ep999",
                                    "url": "https://m-s-ep999.colab.example",
                                    "token": "tok-pub-1",
                                    "expireTime": exp_iso,
                                },
                                "runtimeSpec": {
                                    "variant": "VARIANT_GPU",
                                    "accelerator": "A100",
                                    "shape": "SHAPE_STANDARD",
                                },
                            },
                        }
                    ),
                    request=None,
                )

            if method == "DELETE" and "/v1beta/runtimes/r-abc123" in url:
                return SimpleNamespace(ok=True, status_code=200, reason="OK", text="{}", request=None)

            return SimpleNamespace(ok=False, status_code=404, reason="Not Found", text="{}", request=None)

    json_dumps = json.dumps
    client = public_api.DualEngineClient(Prod(), _FakePubSession(), account_id="u@example.com")
    assert client.should_use_public_api() is True
    assert client.is_spec_eligible("A100") is True
    assert client.is_spec_eligible("H100") is False

    res = client.assign(uuid.uuid4(), variant=Variant.GPU, accelerator=Accelerator.A100, shape=Shape.STANDARD)
    assert res.endpoint == "m-s-ep999"
    assert getattr(res, "runtime_name", "") == "runtimes/r-abc123"
    assert wait_calls["n"] == 2
    # Dual-key persistence allows deleting by endpoint via Public API runtime_name
    assert settings.lookup_runtime_name("m-s-ep999", account_id="u@example.com") == "runtimes/r-abc123"
    client.unassign("m-s-ep999")
    assert any(r["method"] == "DELETE" and "/v1beta/runtimes/r-abc123" in r["url"] for r in seen_reqs)


def test_item2_rsync_large_transfer_and_file_editor_conflict_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item 2: Large file auto-uses ControlMaster rsync; inline editor detects SHA-256 conflicts."""
    settings.set_data_dir(tmp_path)
    settings.save_settings({"rsync_threshold_mb": 1})

    rsync_calls: list[dict[str, Any]] = []

    class _FakeSshMgr:
        def rsync_transfer(self, s, **kw):
            rsync_calls.append({"endpoint": s.endpoint, **kw})
            return {"ok": True, "transport": "rsync", "elapsed_seconds": 0.42}

    remote_store: dict[str, bytes] = {"content/train.yaml": b"lr: 1e-4\nepochs: 3\n"}

    class _FakeContents:
        def __init__(self, _s):
            pass

        def list_dir(self, path):
            if path in remote_store:
                return {"type": "file", "size": len(remote_store[path]), "path": path}
            raise FileNotFoundError(path)

        def _request(self, method, path, params=None, json_data=None):
            if method == "GET":
                if path not in remote_store:
                    raise FileNotFoundError(path)
                raw = remote_store[path]
                return {
                    "type": "file",
                    "size": len(raw),
                    "format": "base64",
                    "content": base64.b64encode(raw).decode("ascii"),
                    "last_modified": "2027-01-01T00:00:00Z",
                }
            if method == "PUT":
                if json_data and json_data.get("type") == "file":
                    remote_store[path] = base64.b64decode(json_data["content"])
                return {"ok": True}
            return {}

    import file_transfer

    monkeypatch.setattr(file_transfer, "ContentsClient", _FakeContents)
    monkeypatch.setattr(file_transfer.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    class _FT(FileTransferMixin):
        def resolve_or_create_session(self, **_kw):
            return SimpleNamespace(name="gpu-1", endpoint="ep-1", url="https://x", token="t"), False

        def _refresh_session_token_if_needed(self, s, account=""):
            return s

    ft = _FT()
    ft.set_ssh_tunnel_manager(_FakeSshMgr())

    # 1. File > 1 MB threshold triggers rsync upload automatically
    big_file = tmp_path / "weights.bin"
    big_file.write_bytes(b"X" * (1024 * 1024 + 128))
    up_res = ft.upload_file(str(big_file), "/content/weights.bin")
    assert up_res["ok"] is True
    assert up_res["transport"] == "rsync"
    assert len(rsync_calls) == 1 and rsync_calls[0]["direction"] == "upload"

    # 2. Remote text file read + optimistic SHA-256 conflict detection + force save
    rd = ft.read_remote_text_file("/content/train.yaml")
    assert rd["ok"] is True and "lr: 1e-4" in rd["content"]
    orig_sha = rd["sha256"]

    # Simulate concurrent remote modification on the VM
    remote_store["content/train.yaml"] = b"lr: 5e-5\nepochs: 5\n"
    conflict_res = ft.write_remote_text_file(
        "/content/train.yaml", "lr: 2e-4\n", expected_sha256=orig_sha, force=False
    )
    assert conflict_res["ok"] is False and conflict_res["conflict"] is True
    assert remote_store["content/train.yaml"] == b"lr: 5e-5\nepochs: 5\n"

    # Force overwrite succeeds and updates SHA-256
    force_res = ft.write_remote_text_file(
        "/content/train.yaml", "lr: 2e-4\n", expected_sha256=orig_sha, force=True
    )
    assert force_res["ok"] is True and force_res["conflict"] is False
    assert remote_store["content/train.yaml"] == b"lr: 2e-4\n"

    # Binary file rejected cleanly
    remote_store["content/model.pt"] = b"\x00\x01\x02binary"
    with pytest.raises(ValueError, match="二进制"):
        ft.read_remote_text_file("/content/model.pt")


def test_item4_embedded_pty_terminal_real_macos_pty(tmp_path: Path) -> None:
    """Item 4: TerminalPtyManager spawns a real macOS PTY, echoes output, resizes, scrubs secrets, and closes cleanly."""
    settings.set_data_dir(tmp_path)
    secrets_vault.register_ephemeral_scrub_token("TEST_TOK", "super-secret-pty-token-999")

    class _FakeEng:
        def resolve_or_create_session(self, **_kw):
            return SimpleNamespace(name="gpu-term", endpoint="ep-term"), False

    mgr = terminal_pty.TerminalPtyManager(
        engine=_FakeEng(),
        ssh_mgr=None,
        argv_builder=lambda _s, _a: ["/bin/sh"],
    )
    try:
        opened = mgr.open_terminal(session="gpu-term", cols=90, rows=24)
        assert opened["ok"] is True
        tid = opened["term_id"]

        mgr.resize_terminal(tid, 120, 32)
        wr = mgr.write_terminal(tid, "echo HELLO_PTY super-secret-pty-token-999\n")

        collected = wr.get("output") or ""
        for _ in range(10):
            if "HELLO_PTY" in collected and "REDACTED:TEST_TOK" in collected:
                break
            polled = mgr.poll_terminal(tid, wait_ms=150)
            collected += polled.get("output") or ""
        assert "HELLO_PTY" in collected
        assert "super-secret-pty-token-999" not in collected
        assert "REDACTED:TEST_TOK" in collected

        closed = mgr.close_terminal(tid)
        assert closed["closed"] is True
        assert mgr.list_terminals() == []
    finally:
        mgr.shutdown_all()


def test_item7_watchdog_60s_warning_cancel_quiet_hours_and_sniper_heatmap(tmp_path: Path) -> None:
    """Item 7: 60s pre-shutdown warning & cancel buffer, Quiet Hours sweep, 7-day heatmap, and hot-pool throttling."""
    settings.set_data_dir(tmp_path)

    # 1. Quiet hours overnight wrap check (02:00 -> 07:00)
    local_tz = datetime.now().astimezone().tzinfo
    dt_0300 = datetime(2027, 1, 2, 3, 0, tzinfo=local_tz)
    dt_1000 = datetime(2027, 1, 2, 10, 0, tzinfo=local_tz)
    assert watchdog.is_in_quiet_hours(dt_0300, "02:00", "07:00") is True
    assert watchdog.is_in_quiet_hours(dt_1000, "02:00", "07:00") is False

    # 2. 60s warning buffer on deadline & one-click cancel extends deadline + snoozes Quiet Hours
    class _FakeEng:
        def resolve_or_create_session(self, **_kw):
            return SimpleNamespace(name="a100-1", endpoint="ep-w1", accelerator="A100"), False

        def _execute_on_session(self, _s, _code, **_kw):
            return [{"output_type": "stream", "text": '__COLABHUB_WD__={"ok": true, "enabled": true, "pid": 77}\n'}]

    notifs: list[tuple[str, str]] = []
    wd = watchdog.WatchdogManager(_FakeEng(), notify_fn=lambda title, body: notifs.append((title, body)))
    t0 = dt_0300.timestamp()
    wd.configure(session="a100-1", max_runtime_minutes=10, now_ts=t0)

    # At t0 + 9m30s (30s left <= 60s): triggers red pre-shutdown warning WITHOUT killing yet
    stopped: list[str] = []
    a_list = [{"endpoint": "ep-w1", "name": "a100-1", "hardware": "A100", "rate_hourly": 10.0}]
    wd.evaluate_cost_breakers(a_list, {"balance": 500.0}, now_ts=t0 + 570, stop_fn=lambda ep, _a: stopped.append(ep))
    assert stopped == []
    st = wd.get_status(now_ts=t0 + 570)
    assert len(st["pending_shutdowns"]) == 1
    assert st["pending_shutdowns"][0]["remaining_sec"] == 30
    assert any("60 秒" in title for title, _ in notifs)

    # User cancels shutdown -> clears warning & extends deadline +30m
    cancel_res = wd.cancel_pending_shutdown(session="a100-1", snooze_minutes=30, now_ts=t0 + 575)
    assert cancel_res["cancelled"] is True
    assert cancel_res["pending_shutdowns"] == []

    # Quiet hours sweep arms 60s warning first, then stops once 60s buffer elapses
    settings.update_settings(
        lambda s: s.update({"quiet_hours_enabled": True, "quiet_hours_start": "02:00", "quiet_hours_end": "07:00"})
    )
    a2 = [{"endpoint": "ep-q2", "name": "l4-2", "hardware": "L4", "rate_hourly": 2.0}]
    wd.evaluate_cost_breakers(a2, {"balance": 500.0}, now_ts=t0, stop_fn=lambda ep, _a: stopped.append(ep))
    assert stopped == []
    assert len(wd.get_status(now_ts=t0)["pending_shutdowns"]) == 1
    wd.evaluate_cost_breakers(a2, {"balance": 500.0}, now_ts=t0 + 65, stop_fn=lambda ep, _a: stopped.append(ep))
    assert stopped == ["ep-q2"]

    # 3. 7-day stock heatmap + dynamic hot-pool cold-card throttling
    for _ in range(3):
        sniper_heatmap.record_sniper_outcome("A100", hit=False, now_dt=dt_0300)
    sniper_heatmap.record_sniper_outcome("A100", hit=True, now_dt=dt_0300)
    hm = sniper_heatmap.get_heatmap_summary(now_dt=dt_0300)
    assert hm["total_attempts"] == 4 and hm["total_hits"] == 1
    assert hm["overall_hit_rate"] == 0.25
    assert hm["best_windows"][0]["hardware"] == "A100"
    assert hm["best_windows"][0]["hour"] == 3

    # Cold card with 12 consecutive misses in a multi-card queue only probes every 3rd round
    assert sniper_heatmap.should_probe_target_in_round(12, attempt_no=1, total_targets=2, hot_pool_focus=True) is False
    assert sniper_heatmap.should_probe_target_in_round(12, attempt_no=2, total_targets=2, hot_pool_focus=True) is False
    assert sniper_heatmap.should_probe_target_in_round(12, attempt_no=3, total_targets=2, hot_pool_focus=True) is True
    assert sniper_heatmap.should_probe_target_in_round(12, attempt_no=1, total_targets=1, hot_pool_focus=True) is True


def test_item8_extension_hardening_and_backend_false_disconnect_state(tmp_path: Path) -> None:
    """Item 8: Bridge exposes backend active GPUs for false-disconnect guard; extension includes dropdown fallback."""
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "u@example.com",
            "accounts": {"u@example.com": {"id": "u@example.com", "email": "u@example.com", "label": "U"}},
        }
    )

    fake_gpu = SimpleNamespace(endpoint="ep-live-a100", accelerator=Accelerator.A100)
    mgr = WebSniperManager(
        engine=SimpleNamespace(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [fake_gpu],
        preferred_port=0,
        auto_start_bridge=False,
    )
    ext_state = mgr.get_extension_state()
    assert ext_state["backend_active_count"] == 1
    assert ext_state["backend_active_hardwares"] == ["A100"]
    # C-11 fix: when not watching, pre-existing GPUs must NOT trigger backend_has_new_gpu
    assert ext_state["backend_has_new_gpu"] is False

    # While actively watching for A100 and a new A100 appears (not in baseline), backend_has_new_gpu is True
    mgr._watching = True
    mgr._baseline_endpoints = set()
    mgr._targets_queue = [{"accelerator": "A100", "high_mem": False}]
    mgr._backend_cache_mono = 0.0
    ext_state_watching = mgr.get_extension_state()
    assert ext_state_watching["backend_has_new_gpu"] is True
    assert ext_state_watching["backend_new_hardwares"] == ["A100"]

    root = Path(__file__).resolve().parents[2]
    content_js = (root / "extension" / "content.js").read_text(encoding="utf-8")
    bg_js = (root / "extension" / "background.js").read_text(encoding="utf-8")
    assert "findConnectDropdownButton" in content_js
    assert "tryExpandCollapsedHeader" in content_js
    assert "COLABHUB_PROBE_STATE" in content_js
    assert "backend_has_new_gpu" in bg_js


def test_item11_multi_agent_gpu_leases_and_sharding_protection(tmp_path: Path) -> None:
    """Item 11: Multi-Agent GPU leases block cross-agent stop/restart and coordinate 1-4 card sharding."""
    settings.set_data_dir(tmp_path)
    mgr = gpu_leases.GpuLeaseManager()

    # 1. Agent A acquires lease on ep-a100
    res_a = mgr.acquire_lease("ep-a100", owner="subagent-A", session="a100-1", hardware="A100", ttl_minutes=60)
    assert res_a["ok"] is True

    # Agent B cannot steal lease or stop/restart without force=True
    with pytest.raises(RuntimeError, match="subagent-A"):
        mgr.acquire_lease("ep-a100", owner="subagent-B", session="a100-1")
    with pytest.raises(RuntimeError, match="subagent-A"):
        mgr.check_mutation_allowed("ep-a100", caller_owner="subagent-B", force=False)
    with pytest.raises(RuntimeError, match="subagent-A"):
        mgr.check_mutation_allowed("ep-a100", caller_owner="", force=False)

    # Matching owner or force=True is allowed
    mgr.check_mutation_allowed("ep-a100", caller_owner="subagent-A", force=False)
    mgr.check_mutation_allowed("ep-a100", caller_owner="subagent-B", force=True)

    # 2. 1-4 card sharding claims distinct GPUs & shard indices across parallel subagents
    pool = [
        {"endpoint": "ep-a100", "name": "a100-1", "hardware": "A100"},
        {"endpoint": "ep-g2", "name": "l4-1", "hardware": "L4"},
        {"endpoint": "ep-g3", "name": "l4-2", "hardware": "L4"},
    ]
    s1 = mgr.claim_shard(owner="worker-1", available_runtimes=pool, shard_total=4, preferred_hardware="L4")
    s2 = mgr.claim_shard(owner="worker-2", available_runtimes=pool, shard_total=4, preferred_hardware="L4")
    assert s1["shard_index"] == 1 and s1["lease"]["endpoint"] == "ep-g2"
    assert s2["shard_index"] == 2 and s2["lease"]["endpoint"] == "ep-g3"

    # Renew & release
    mgr.renew_lease("ep-g2", owner="worker-1", ttl_minutes=90)
    with pytest.raises(RuntimeError, match="worker-1"):
        mgr.release_lease("ep-g2", owner="worker-2")
    rel = mgr.release_lease("ep-g2", owner="worker-1")
    assert rel["released"] is True
