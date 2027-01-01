"""Tests for core pricing, 90-day FIFO expiry, region/VRAM telemetry parsing, alerts & MCP tool schemas."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from alerts import evaluate_alerts, reset_tracker
from engine_utils import parse_specs_outputs
from pricing import build_merged_catalog, load_bundled_pricing, observe_live_rate
from renewal import compute_expiring_info, update_balance_tracking
from runtime_manager import parse_colab_resources_to_specs
import server
from settings import collect_preferences, set_data_dir


def test_specs_probe_parses_region_and_gpu() -> None:
    payload = {
        "hostname": "colab-vm",
        "gpu_name": "NVIDIA L4",
        "gpu_vram_used_gb": 1.2,
        "gpu_vram_total_gb": 22.5,
        "gpu_util_pct": 14,
        "gpu_temp_c": 46,
        "cuda_version": "12.4",
        "torch_version": "2.6.0",
        "region": "us-central1",
        "zone": "us-central1-a",
    }
    parsed = parse_specs_outputs(
        [{"output_type": "stream", "name": "stdout", "text": f"__COLAB_SPECS_JSON__={json.dumps(payload)}\n"}]
    )
    assert parsed is not None
    assert parsed["gpu_name"] == "NVIDIA L4"
    assert parsed["gpu_temp_c"] == 46
    assert "us-central1-a" in (parsed["location_label"] or "")


def test_colab_resources_to_specs() -> None:
    specs = parse_colab_resources_to_specs(
        {
            "memory": {"totalBytes": 53 * 1024**3, "freeBytes": 40 * 1024**3},
            "gpus": [{"name": "NVIDIA A100-SXM4-40GB", "memoryTotalBytes": 40 * 1024**3, "memoryUsedBytes": 8 * 1024**3, "gpuUtilization": 0.42}],
        }
    )
    assert specs["ram_total_gb"] == 53.0
    assert specs["ram_used_gb"] == 13.0
    assert specs["gpu_vram_total_gb"] == 40.0
    assert specs["gpu_util_pct"] == 42


def test_pricing_live_override_and_single_shape_clamp(tmp_path: Path) -> None:
    set_data_dir(tmp_path)
    observe_live_rate([{"hardware": "L4", "shape": "Standard"}], 1.62)
    from settings import load_settings

    bundled = load_bundled_pricing()
    merged, obs_count = build_merged_catalog(
        bundled, "bundled", load_settings(), ["T4", "L4", "G4", "A100"], [], ["V5E1"]
    )
    assert obs_count == 1
    assert merged["L4"]["rate_standard"] == 1.62
    assert merged["L4"]["rate_standard_source"] == "live"
    assert merged["G4"]["supports_high_mem"] is False
    assert merged["H100"]["supports_high_mem"] is False

    # High-RAM reference rate must never invert below a higher live Standard rate (e.g. A100 live 9.59 vs old High-RAM ref 6.77)
    observe_live_rate([{"hardware": "A100", "shape": "Standard"}], 9.59)
    remote_like = {
        "models": {
            **bundled.get("models", {}),
            "A100": {
                **dict((bundled.get("models") or {}).get("A100") or {}),
                "supports_high_mem": True,
                "rate_standard": 5.30,
                "rate_high_mem": 6.77,
            },
        }
    }
    merged2, _ = build_merged_catalog(
        remote_like, "remote", load_settings(), ["T4", "L4", "G4", "A100"], [], ["V5E1"]
    )
    assert merged2["A100"]["rate_standard"] == 9.59
    assert merged2["A100"]["rate_standard_source"] == "live"
    assert merged2["A100"]["rate_high_mem"] >= 9.59
    assert merged2["A100"]["rate_high_mem_source"] == "remote"


def test_renewal_90day_fifo_and_idle_countdown(tmp_path: Path) -> None:
    set_data_dir(tmp_path)
    reset_tracker()
    update_balance_tracking(50.0, today=date(2026, 11, 1))
    settings, notice = update_balance_tracking(250.0, today=date(2026, 12, 1))
    assert notice is not None and "+200.00 CU" in notice
    exp = compute_expiring_info(settings, 180.0, today=date(2027, 1, 1))
    assert exp is not None
    assert exp["days_until_expiry"] >= 0

    assignments = [{"endpoint": "ep-1", "name": "l4-1", "hardware": "L4", "kernel_status": "idle"}]
    prefs_ka_on = collect_preferences({"keep_alive_enabled": True, "idle_alert_minutes": 10})
    alerts_on = evaluate_alerts(assignments, {"balance": 100.0}, prefs_ka_on, now_ts=1_700_000_000.0)
    assert assignments[0]["idle_countdown_minutes"] == 90
    assert alerts_on["idle_runtimes"] == []

    # Simulate 30 min idle with keep-alive OFF -> triggers alert and countdown=60
    prefs_ka_off = collect_preferences({"keep_alive_enabled": False, "idle_alert_minutes": 15})
    alerts_off = evaluate_alerts(assignments, {"balance": 100.0}, prefs_ka_off, now_ts=1_700_001_800.0)
    assert assignments[0]["idle_countdown_minutes"] == 60
    assert len(alerts_off["idle_runtimes"]) == 1


def test_mcp_app_manifest_and_64char_tool_limit() -> None:
    tools = server.mcp._tool_manager.list_tools()
    tool_names = {t.name for t in tools}

    expected_model_tools = {
        "open_colabhub",
        "colab_status",
        "colab_runtime",
        "colab_kernel",
        "run_colab_code",
        "run_colab_shell",
        "run_colab_notebook",
        "install_colab_packages",
        "colab_job",
        "colab_files",
        "colab_drive",
        "colab_sniper",
        "colab_watchdog",
        "colab_ssh",
        "colab_gpu_lease",
    }
    expected_app_tools = {
        "app_secrets",
        "app_auth",
        "app_settings",
        "app_web_bridge",
        "app_proxy",
        "app_console_job",
        "app_file_editor",
        "app_terminal",
        "app_upload_file",
    }
    agent_tools = {
        t.name
        for t in tools
        if (t.meta or {}).get("ui", {}).get("visibility") != ["app"]
    }
    app_tools = {
        t.name
        for t in tools
        if (t.meta or {}).get("ui", {}).get("visibility") == ["app"]
    }
    assert agent_tools == expected_model_tools
    assert app_tools == expected_app_tools
    assert len(agent_tools) == 15
    assert len(app_tools) == 9

    # Every tool must stay strictly under Antigravity's 64-char limit even with repo dir name
    for t in tools:
        assert len(f"colabhub_hub_{t.name}") <= 64
        assert len(f"Antigravity-ColabHub_hub_{t.name}") <= 64
        if t.name in expected_model_tools:
            assert len(t.description or "") <= 125

    # Redundant provisioning params trimmed from colab_files & install_colab_packages
    files_props = next(t for t in tools if t.name == "colab_files").parameters.get("properties", {})
    pkg_props = next(t for t in tools if t.name == "install_colab_packages").parameters.get("properties", {})
    for redundant in ("accelerator", "high_mem", "auto_create"):
        assert redundant not in files_props
        assert redundant not in pkg_props

    # Verify official MCP App entrypoints on open_colabhub
    open_tool = next(t for t in tools if t.name == "open_colabhub")
    assert open_tool.meta["ui"]["resourceUri"] == "ui://colabhub/dashboard.html"
    ep_types = {ep["type"] for ep in open_tool.meta["com.google.antigravity/ui"]["entrypoints"]}
    assert ep_types == {"aux_pane", "global"}
