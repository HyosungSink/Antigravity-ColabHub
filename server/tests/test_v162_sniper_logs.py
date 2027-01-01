"""Tests for v1.6.2 full persistent per-chip sniper queue log archive."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def isolated_data_dir(tmp_path: Path) -> Path:
    import settings

    data_dir = tmp_path / "colabhub_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    prev = settings.get_data_dir()
    settings.set_data_dir(data_dir)
    try:
        yield data_dir
    finally:
        settings.set_data_dir(prev)


def test_full_archive_preserves_all_chips_without_truncation(isolated_data_dir: Path) -> None:
    import sniper_logs

    chips = ["H100", "G4", "A100", "L4", "T4", "V6E1", "V5E1", "CPU"]
    total_written = 0
    for chip in chips:
        for i in range(1, 21):
            sniper_logs.append_sniper_log(
                f"第 {i} 轮未获分配：[{chip}/user@example.com · 12.0s] 当前暂无 {chip} 库存",
                level="warn" if i % 7 == 0 else "info",
                mode="web" if i % 4 == 0 else "poll",
                hardware=chip,
                attempt=i,
                account="user@example.com",
            )
            total_written += 1

    # 8 chips * 20 entries = 160 (> old 60-entry cap)
    assert total_written == 160
    summary = sniper_logs.get_sniper_log_summary()
    assert summary["total_entries"] == 160
    for chip in chips:
        assert summary["by_hardware"][chip] == 20
        p = sniper_logs.chip_log_path(chip)
        assert p.is_file()
        assert stat.S_IMODE(p.stat().st_mode) == 0o600

    # Paginate newest-first through all 160 entries across all chips
    page1 = sniper_logs.query_sniper_logs(hardware="ALL", limit=50, offset=0)
    assert page1["total_matched"] == 160
    assert page1["count"] == 50
    assert page1["has_more"] is True
    assert page1["next_offset"] == 50

    page4 = sniper_logs.query_sniper_logs(hardware="ALL", limit=50, offset=150)
    assert page4["count"] == 10
    assert page4["has_more"] is False

    # Filter by specific chip, mode, level, and search keyword
    h100_web = sniper_logs.query_sniper_logs(hardware="h100", mode="web", limit=100)
    assert h100_web["hardware"] == "H100"
    assert h100_web["total_matched"] == 5  # rounds 4, 8, 12, 16, 20
    assert all(e["hardware"] == "H100" and e["mode"] == "web" for e in h100_web["entries"])
    assert h100_web["entries"][0]["attempt"] == 20
    assert h100_web["entries"][-1]["attempt"] == 4

    warn_only = sniper_logs.query_sniper_logs(hardware="A100", level="warn", search="第 14 轮")
    assert warn_only["total_matched"] == 1
    assert warn_only["entries"][0]["attempt"] == 14


def test_multi_chip_fallback_and_path_traversal_safety(isolated_data_dir: Path) -> None:
    import sniper_logs

    sniper_logs.append_sniper_log(
        "启动排队抢卡：目标 H100 → A100 → L4",
        level="info",
        mode="poll",
        hardwares=["H100", "A100", "L4"],
        account="acct@example.com",
    )

    summary = sniper_logs.get_sniper_log_summary()
    # Written once to all.jsonl, and copied to each target chip's archive
    assert summary["total_entries"] == 1
    assert summary["by_hardware"]["H100"] == 1
    assert summary["by_hardware"]["A100"] == 1
    assert summary["by_hardware"]["L4"] == 1

    # Alias & path traversal sanitization
    assert sniper_logs.normalize_chip_key("tpu_v6e1") == "V6E1"
    assert sniper_logs.normalize_chip_key("NVIDIA A100") == "A100"
    evil_path = sniper_logs.chip_log_path("../../etc/passwd")
    assert evil_path.parent == sniper_logs.sniper_logs_dir()


def test_export_sniper_logs_chronological_and_permissions(isolated_data_dir: Path) -> None:
    import sniper_logs

    sniper_logs.append_sniper_log("第 1 轮开始：申请 H100", hardware="H100", attempt=1, mode="poll")
    sniper_logs.append_sniper_log("第 2 轮成功抢到 H100", hardware="H100", attempt=2, level="success", mode="poll")
    sniper_logs.append_sniper_log("第 1 轮开始：申请 T4", hardware="T4", attempt=1, mode="web")

    exp = sniper_logs.export_sniper_logs(hardware="H100")
    assert exp["ok"] is True
    assert exp["count"] == 2
    out_p = Path(exp["export_path"])
    assert out_p.is_file()
    assert stat.S_IMODE(out_p.stat().st_mode) == 0o600
    lines = out_p.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert "第 1 轮开始" in lines[0]
    assert "第 2 轮成功抢到" in lines[1]
    assert "[H100]" in lines[0] and "[API]" in lines[0]


def test_backfill_from_hub_log_is_idempotent(isolated_data_dir: Path) -> None:
    import settings
    import sniper_logs

    lp = settings.log_file_path()
    lp.parent.mkdir(parents=True, exist_ok=True)
    lp.write_text(
        "\n".join(
            [
                "[2027-01-01T07:10:00+00:00] [INFO] [keepalive] 4-min sweep ok",
                "[2027-01-01T07:11:00+00:00] [INFO] [sniper] 启动排队抢卡：目标 H100 · 间隔 30s",
                "[2027-01-01T07:11:32+00:00] [INFO] [sniper] 第 1 轮未获分配：[H100/u@e.com · 32.0s] 当前暂无 H100 库存",
                "[2027-01-01T07:12:00+00:00] [WARN] [web_sniper] 已轮换本地 Web 桥接鉴权 Token",
                "[2027-01-01T07:13:00+00:00] [INFO] [web_sniper] 已启动网页抢卡自动接管：目标 G4",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    r1 = sniper_logs.backfill_from_hub_log()
    assert r1["ran"] is True
    assert r1["imported"] == 4  # keepalive line ignored

    # Second run is a no-op
    r2 = sniper_logs.backfill_from_hub_log()
    assert r2["ran"] is False
    assert r2["imported"] == 0

    h100 = sniper_logs.query_sniper_logs(hardware="H100")
    assert h100["total_matched"] == 2
    g4 = sniper_logs.query_sniper_logs(hardware="G4")
    assert g4["total_matched"] == 1
    assert g4["entries"][0]["mode"] == "web"


def test_sniper_and_web_sniper_archive_beyond_60_and_survive_chip_switch(isolated_data_dir: Path) -> None:
    import sniper
    import sniper_logs
    import web_sniper_bridge

    mgr = sniper.SniperQueueManager(engine=MagicMock())
    mgr._targets_queue = [{"accelerator": "H100", "high_mem": False}]
    mgr._account_label = "user@example.com"
    for i in range(1, 86):
        mgr._attempts = i
        mgr._push_log(f"第 {i} 轮尝试 H100 未获分配", "info", hardware="H100", attempt=i)

    # Live buffer stays capped at 60, while full archive keeps all 85 H100 entries
    st = mgr.get_status()
    assert len(st["logs"]) == sniper.MAX_SNIPER_LOGS
    assert st["log_archive"]["by_hardware"]["H100"] == 85

    # Switch to L4 — H100 logs remain intact on disk
    mgr._targets_queue = [{"accelerator": "L4", "high_mem": False}]
    for i in range(1, 6):
        mgr._attempts = i
        mgr._push_log(f"第 {i} 轮尝试 L4 未获分配", "info", hardware="L4", attempt=i)

    assert sniper_logs.query_sniper_logs(hardware="H100")["total_matched"] == 85
    assert sniper_logs.query_sniper_logs(hardware="L4")["total_matched"] == 5

    # WebSniperManager explicit extension miss is archived under mode="web"
    wmgr = web_sniper_bridge.WebSniperManager(
        engine=MagicMock(), notify_fn=lambda _t, _b: None, auto_start_bridge=False
    )
    wmgr.on_extension_heartbeat(
        {
            "state": "miss",
            "outcome": "miss",
            "current_target": "G4",
            "attempt": 3,
            "message": "No G4 capacity",
        }
    )
    g4_web = sniper_logs.query_sniper_logs(hardware="G4", mode="web")
    assert g4_web["total_matched"] == 1
    assert g4_web["entries"][0]["attempt"] == 3
    assert "G4" in g4_web["entries"][0]["message"]


def test_mcp_colab_sniper_logs_and_export_actions(isolated_data_dir: Path) -> None:
    import server as srv
    import sniper_logs

    sniper_logs.append_sniper_log("第 1 轮开始：申请 V6E1", hardware="V6E1", attempt=1, mode="poll")
    sniper_logs.append_sniper_log("第 2 轮成功抢到 V6E1", hardware="V6E1", attempt=2, level="success", mode="poll")

    tool_fn = srv.mcp._tool_manager._tools["colab_sniper"].fn
    res_logs = asyncio.run(
        tool_fn(mode="all", action="logs", log_hardware="V6E1", log_limit=50, log_offset=0)
    )
    assert res_logs.is_error is False
    sc = res_logs.structured_content
    assert sc["ok"] is True
    assert sc["hardware"] == "V6E1"
    assert sc["total_matched"] == 2
    assert len(sc["entries"]) == 2

    res_exp = asyncio.run(tool_fn(mode="all", action="export_logs", log_hardware="V6E1"))
    assert res_exp.is_error is False
    assert res_exp.structured_content["ok"] is True
    assert Path(res_exp.structured_content["export_path"]).is_file()


def test_web_sniper_delayed_previous_miss_and_per_round_logging(isolated_data_dir: Path) -> None:
    import sniper_heatmap
    import sniper_logs
    import web_sniper_bridge

    wmgr = web_sniper_bridge.WebSniperManager(
        engine=MagicMock(), notify_fn=lambda _t, _b: None, auto_start_bridge=False
    )

    # Round 1 initiates H100 attempt (async 15-30s allocation pending)
    wmgr.on_extension_heartbeat(
        {
            "state": "sniping",
            "reply_status": "attempting",
            "attempt": 1,
            "current_target": "H100",
            "message": "已向 Colab Web 发起 H100 连接请求，等待分配结果",
        }
    )
    # Periodic idle keepalive heartbeat should NOT duplicate logs or record a miss
    wmgr.on_extension_heartbeat(
        {
            "state": "sniping",
            "heartbeat_only": True,
            "attempt": 1,
            "current_target": "H100",
            "message": "已向 Colab Web 发起 H100 连接请求，等待分配结果",
        }
    )
    assert sniper_logs.query_sniper_logs(hardware="H100", mode="web")["total_matched"] == 1
    assert sniper_heatmap.get_heatmap_summary()["total_attempts"] == 0

    # Round 2 discovers stale error dialog from Round 1 -> reports previous_miss + Round 2 attempt
    wmgr.on_extension_heartbeat(
        {
            "state": "sniping",
            "reply_status": "attempting",
            "attempt": 2,
            "current_target": "H100",
            "message": "已向 Colab Web 发起 H100 连接请求，等待分配结果",
            "previous_miss": {
                "attempt": 1,
                "target": "H100",
                "reason": "无法连接到 GPU 后端",
                "is_quota": False,
            },
        }
    )
    # Duplicate delivery of the exact same Round 2 heartbeat must NOT double-count or double-log
    wmgr.on_extension_heartbeat(
        {
            "state": "sniping",
            "reply_status": "attempting",
            "attempt": 2,
            "current_target": "H100",
            "message": "已向 Colab Web 发起 H100 连接请求，等待分配结果",
            "previous_miss": {
                "attempt": 1,
                "target": "H100",
                "reason": "无法连接到 GPU 后端",
                "is_quota": False,
            },
        }
    )

    hm = sniper_heatmap.get_heatmap_summary()
    assert hm["total_attempts"] == 1
    assert hm["total_hits"] == 0

    h100_logs = sniper_logs.query_sniper_logs(hardware="H100", mode="web")
    assert h100_logs["total_matched"] == 3  # Round 1 start, Round 1 miss, Round 2 start
    msgs = [e["message"] for e in h100_logs["entries"]]
    assert any("第 1 轮未获分配：H100（无法连接到 GPU 后端）" in m for m in msgs)
    assert any("第 2 轮（H100）：已向 Colab Web 发起 H100 连接请求" in m for m in msgs)

