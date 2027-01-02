"""Consolidated 15 Agent-visible MCP tools for Antigravity-ColabHub (v1.4.0).

Design principles:
- Hot paths (`open_colabhub`, `run_colab_code`, `run_colab_shell`, `run_colab_notebook`,
  `install_colab_packages`, `colab_gpu_lease`) stay standalone with crisp parameters.
- Cohesive lifecycle / CRUD operations merge cleanly via typed `Literal[...]` `action` enums
  (reducing Agent tools from 34 -> 15, cutting system-prompt JSON Schema tokens by >50%).
- Redundant VM-provisioning params (`accelerator`, `high_mem`, `auto_create`) are removed from
  `colab_files` and `install_colab_packages`.
- Tool descriptions stay concise (<= 120 chars); detailed recipes live in `skills/colabhub/SKILL.md`.
- Default text responses stay compact (~300-600 chars) while full dashboard snapshots flow
  through MCP App `structuredContent`.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import threading
from typing import Any, Literal, Optional

from mcp import types
from mcp.server.mcpserver import Context, MCPServer


def register_agent_tools(mcp: MCPServer, srv: Any) -> dict[str, Any]:
    """Register the 15 consolidated Agent MCP tools on `mcp` and attach them to `srv`."""
    PANE_META = srv.PANE_META
    MODEL_AND_APP_META = srv.MODEL_AND_APP_META

    # 1. open_colabhub
    @mcp.tool(
        name="open_colabhub",
        title="ColabHub Dashboard",
        description="Open the interactive ColabHub dashboard (CU balance, runtimes, sniper, console, Drive, proxy).",
        meta=PANE_META,
    )
    async def open_colabhub() -> types.CallToolResult:
        snapshot = await asyncio.to_thread(
            srv._collect_snapshot, None, False, False, "", False, instant_swr=True
        )
        return srv._tool_result(snapshot)

    # 2. colab_status (4 -> 1: get_colab_status, colab_accounts_switch, colab_cu_ledger, set_billing_day)
    @mcp.tool(
        name="colab_status",
        title="Colab Status, Accounts & CU Ledger",
        description="Query status/CU/runtimes (overview), switch account, view/export usage ledger history, or set billing day.",
        meta=MODEL_AND_APP_META,
    )
    async def colab_status(
        action: Literal[
            "overview",
            "switch_account",
            "ledger",
            "ledger_history",
            "ledger_export",
            "set_billing",
        ] = "overview",
        account: str = "",
        all_accounts: bool = False,
        refresh_pricing: bool = False,
        check_update: bool = False,
        days: int = 14,
        day_of_month: int = 0,
        monthly_grant_units: int = 0,
        hardware: str = "",
        stop_reason: str = "",
        date_from: str = "",
        date_to: str = "",
        search: str = "",
        limit: int = 50,
        offset: int = 0,
        export_format: Literal["csv", "json"] = "csv",
        verbose: bool = False,
    ) -> types.CallToolResult:
        act = (action or "overview").strip().lower()
        try:
            if act == "overview":
                snapshot = await asyncio.to_thread(
                    srv._collect_snapshot,
                    None,
                    refresh_pricing,
                    check_update,
                    account,
                    all_accounts,
                )
                return srv._tool_result(snapshot, verbose=verbose)

            if act == "switch_account":
                notice = None
                if (account or "").strip():
                    info = await asyncio.to_thread(srv.switch_account, account)
                    srv._invalidate_accounts_cache()
                    disp = f"{info['label']} ({info['email']})" if info.get("label") else info["email"]
                    notice = f"已切换至账号 {disp}"
                snapshot = await asyncio.to_thread(srv._collect_snapshot, notice, False, False, "", True)
                return srv._tool_result(snapshot, verbose=verbose)

            if act == "ledger":
                resolved_ledger_acct = (
                    (srv.resolve_account_id(srv.load_settings(), account, strict=False) or account.strip())
                    if (account or "").strip()
                    else ""
                )
                summary = await asyncio.to_thread(
                    srv.ledger_manager.get_summary, days=days, account_id=resolved_ledger_acct
                )
                text = (
                    f"CU Ledger — 今日: {summary['today_cu']:.2f} CU | 7天: {summary['days_7_cu']:.2f} CU | "
                    f"30天: {summary['days_30_cu']:.2f} CU (活跃 {summary['active_30_cu']:.2f} / "
                    f"闲置 {summary['idle_30_cu']:.2f}, 闲置占比 {summary['idle_pct']}%) | "
                    f"已归档 {summary.get('archive_total', summary['total_sessions'])} 条"
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=text)],
                    structuredContent={"ok": True, "ledger": summary},
                )

            if act == "ledger_history":
                resolved_ledger_acct = (
                    (srv.resolve_account_id(srv.load_settings(), account, strict=False) or account.strip())
                    if (account or "").strip()
                    else ""
                )
                hist = await asyncio.to_thread(
                    srv.ledger_manager.query_history,
                    hardware=hardware,
                    account=resolved_ledger_acct,
                    stop_reason=stop_reason,
                    date_from=date_from,
                    date_to=date_to,
                    search=search,
                    limit=limit,
                    offset=offset,
                    include_active=True,
                )
                tot = hist["totals"]
                mins = int(round((tot.get("duration_seconds") or 0) / 60))
                text = (
                    f"Machine Usage History — 匹配 {hist['total_matched']}/{hist['total_archived']} 条 | "
                    f"总时长 {mins}m | 消耗 {tot['spent_cu']:.2f} CU (活跃 {tot['active_cu']:.2f} / 闲置 {tot['idle_cu']:.2f}) | "
                    f"归档文件: {hist['file_path']}"
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=text)],
                    structuredContent=hist,
                )

            if act == "ledger_export":
                resolved_ledger_acct = (
                    (srv.resolve_account_id(srv.load_settings(), account, strict=False) or account.strip())
                    if (account or "").strip()
                    else ""
                )
                exp = await asyncio.to_thread(
                    srv.ledger_manager.export_history,
                    fmt=export_format,
                    hardware=hardware,
                    account=resolved_ledger_acct,
                    stop_reason=stop_reason,
                    date_from=date_from,
                    date_to=date_to,
                    search=search,
                    include_active=True,
                )
                text = (
                    f"已导出 {exp['count']} 条机器使用记录 ({exp['format'].upper()}, {exp['size_bytes']} B) -> {exp['path']}"
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=text)],
                    structuredContent=exp,
                )

            if act == "set_billing":
                if day_of_month < 0 or day_of_month > 31:
                    return srv._error_result("day_of_month 需在 0~31 之间（0 表示清除并自动检测）")
                if monthly_grant_units < 0 or monthly_grant_units > srv.MAX_MONTHLY_GRANT_UNITS:
                    return srv._error_result(
                        f"monthly_grant_units 需在 0~{srv.MAX_MONTHLY_GRANT_UNITS} 之间"
                    )

                def _mutate(s: dict[str, Any]) -> None:
                    aid = srv.resolve_account_id(s, account, strict=bool(account.strip()))
                    bucket = srv.get_mutable_account_bucket(s, aid)
                    if day_of_month == 0:
                        bucket["billing_day"] = None
                        bucket["billing_day_source"] = None
                    else:
                        bucket["billing_day"] = int(day_of_month)
                        bucket["billing_day_source"] = "manual"
                    if monthly_grant_units >= srv.MIN_MONTHLY_GRANT_UNITS:
                        bucket["monthly_grant_units"] = int(monthly_grant_units)

                await asyncio.to_thread(srv.update_settings, _mutate)
                notice = (
                    "已清除手动发放日，将在下次到账时自动记录"
                    if day_of_month == 0
                    else f"已设置每月 {day_of_month} 日发放周期"
                )
                snap = await asyncio.to_thread(srv._collect_snapshot, notice, False, False, account)
                return srv._tool_result(snap, verbose=verbose)

            return srv._error_result(f"不支持的状态操作：{action}")
        except Exception as exc:
            return srv._error_result(str(exc))

    # 3. colab_runtime (5 -> 1: create, inspect, stop, web_url, public_api)
    @mcp.tool(
        name="colab_runtime",
        title="Manage Colab Runtimes & Public API",
        description="Create, inspect, stop, get web URL for Colab VMs, or manage Public API v1beta quota project/specs.",
        meta=MODEL_AND_APP_META,
    )
    async def colab_runtime(
        action: Literal[
            "create",
            "inspect",
            "stop",
            "web_url",
            "api_status",
            "api_init",
            "check_specs",
            "set_backend",
            "reset_quota_project",
        ] = "create",
        session: str = "",
        accelerator: str = "CPU",
        name: str = "",
        high_mem: bool = False,
        init_kernel: bool = True,
        work_dir: str = "",
        packages: Optional[list[str]] = None,
        env: Optional[dict[str, str]] = None,
        startup_code: str = "",
        backend: Literal["auto", "public", "tunnel"] = "auto",
        project_id: str = "",
        account: str = "",
        owner: str = "",
        force: bool = False,
        ctx: Optional[Context] = None,
    ) -> types.CallToolResult:
        act = (action or "create").strip().lower()
        try:
            if act == "create":
                await srv._report_progress(ctx, 0.1, 1.0, f"Provisioning Colab {accelerator}...")
                sess = await asyncio.to_thread(
                    srv.engine.create_runtime,
                    accelerator=accelerator,
                    name=name,
                    high_mem=high_mem,
                    init_kernel=init_kernel,
                    work_dir=work_dir,
                    packages=packages,
                    env=env,
                    startup_code=startup_code,
                    probe_specs=True,
                    account=account,
                )
                srv.mark_endpoint_active(sess.endpoint)
                resolved_aid = srv.resolve_account_id(srv.load_settings(), account, strict=False) or ""
                hw_lbl = srv.hardware_label(sess.accelerator)
                sh_lbl = "High-RAM" if (high_mem or str(getattr(sess, "machine_shape", "")).upper().endswith("HIGHMEM")) else "Standard"
                srv.ledger_manager.record_session_start(
                    sess.endpoint,
                    session=sess.name,
                    account_id=resolved_aid,
                    hardware=hw_lbl,
                    shape=sh_lbl,
                    rate_hourly=srv._lookup_catalog_rate_for_hardware(
                        hw_lbl, high_mem=(sh_lbl == "High-RAM"), account_id=resolved_aid
                    ),
                    source="colabhub",
                    specs=srv.engine.get_cached_specs(sess.endpoint, account_id=resolved_aid),
                )
                srv._invalidate_accounts_cache()
                notice = f"已创建 {hw_lbl} 实例 {sess.name} ({sess.endpoint})"
                snap = await asyncio.to_thread(srv._collect_snapshot, notice, False, False, account)
                return srv._tool_result(snap)

            if act == "inspect":
                res = await asyncio.to_thread(
                    srv.engine.probe_runtime_specs, session=session, account=account
                )
                srv.mark_endpoint_active(res["endpoint"])
                resolved_aid = srv.resolve_account_id(srv.load_settings(), account, strict=False) or ""
                srv.ledger_manager.enrich_active_runtime(
                    res["endpoint"],
                    res.get("specs"),
                    session=str(res.get("session") or ""),
                    account_id=resolved_aid,
                )
                snap = await asyncio.to_thread(
                    srv._collect_snapshot,
                    f"已刷新 {res['session']} 的实时硬件与机房参数",
                    False,
                    False,
                    account,
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=srv.format_summary(snap, verbose=True))],
                    structuredContent={"ok": True, "probe": res, "snapshot": snap},
                )

            if act == "stop":
                target = (session or "").strip()
                if not target:
                    return srv._error_result("请指定要停止的实例名称或 endpoint（session）")
                canonical_ep = await asyncio.to_thread(
                    srv.engine.resolve_endpoint_id, target, account=account
                )
                srv.gpu_lease_manager.check_mutation_allowed(
                    canonical_ep or target,
                    caller_owner=owner,
                    force=force,
                    action_label="停止实例",
                )
                label = await asyncio.to_thread(
                    srv.engine.stop_runtime, canonical_ep or target, account=account
                )
                for target_id in {canonical_ep, target}:
                    if not target_id:
                        continue
                    srv.terminal_pty_manager.close_for_endpoint(target_id)
                    srv.watchdog_manager.clear_endpoint(target_id)
                    srv.ssh_tunnel_manager.stop_endpoint(target_id)
                    srv.drive_mount_manager.clear_endpoint(target_id)
                    srv.web_sniper_manager.clear_endpoint(target_id)
                    srv.gpu_lease_manager.clear_endpoint(target_id)
                    srv.keepalive_manager.clear_telemetry(target_id)
                srv.invalidate_telemetry_cache()
                resolved_stop_aid = srv.resolve_account_id(srv.load_settings(), account, strict=False) or ""
                srv.ledger_manager.close_runtime(
                    canonical_ep or target,
                    account_id=resolved_stop_aid,
                    stop_reason="manual",
                )
                srv._invalidate_accounts_cache()
                snap = await asyncio.to_thread(
                    srv._collect_snapshot, f"已停止并释放实例 {label}", False, False, account
                )
                return srv._tool_result(snap)

            if act == "web_url":
                res = await asyncio.to_thread(
                    srv.engine.get_web_url, session=session, account=account
                )
                return types.CallToolResult(
                    content=[
                        types.TextContent(
                            type="text", text=f"Colab Web URL ({res['session']}): {res['web_url']}"
                        )
                    ],
                    structuredContent=res,
                )

            # Public API v1beta actions
            creds, cerr, aid = await asyncio.to_thread(srv.load_credentials_for_account, account)
            if act == "api_status":
                st = srv.get_quota_project_status(aid or account)
                txt = (
                    f"Colab Public API: backend={st['api_backend']} | ready={st['ready']} | "
                    f"quota_project={st['quota_project_id'] or '(未初始化)'} | specs={st['eligible_specs_count']}"
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=txt)],
                    structuredContent={"ok": True, "public_api": st},
                )

            if act == "set_backend":
                b = (backend or "auto").strip().lower()
                if b not in srv.ALLOWED_API_BACKENDS:
                    return srv._error_result(f"不支持的 API 后端模式：{backend}")
                await asyncio.to_thread(srv.update_settings, lambda s: s.__setitem__("api_backend", b))
                srv.invalidate_session_pool(aid)
                notice = f"已切换底层 API 引擎模式为：{b}"
                snap = await asyncio.to_thread(srv._collect_snapshot, notice, False, False, account)
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={"ok": True, "public_api": snap["public_api"], "snapshot": snap},
                )

            if act == "reset_quota_project":
                resolved_reset_aid = aid or srv.resolve_account_id(
                    srv.load_settings(), account, strict=False
                )
                if account.strip() and not resolved_reset_aid:
                    return srv._error_result(cerr or f"未找到指定账号：{account}")
                await asyncio.to_thread(
                    srv.invalidate_quota_project, resolved_reset_aid or "", clear_project=True
                )
                srv.clear_specs_mem_cache(resolved_reset_aid or None)
                notice = "已重置当前账号的 GCP 配额项目缓存"
                snap = await asyncio.to_thread(srv._collect_snapshot, notice, False, False, account)
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={"ok": True, "public_api": snap["public_api"], "snapshot": snap},
                )

            if creds is None:
                return srv._error_result(cerr or "请先在 ColabHub 面板完成 Google OAuth 登录")

            if act == "api_init":
                try:
                    pid = await asyncio.to_thread(
                        srv.ensure_quota_project,
                        creds,
                        aid,
                        preferred_project_id=(project_id or "").strip(),
                        force_refresh=True,
                    )
                except srv.QuotaProjectError as qerr:
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text=str(qerr))],
                        structuredContent={
                            "ok": False,
                            "code": qerr.code,
                            "tos_url": qerr.tos_url,
                            "error": str(qerr),
                            "public_api": srv.get_quota_project_status(aid),
                        },
                        isError=True,
                    )
                specs_count = 0
                try:
                    _, pub_client = srv.create_colab_client(creds, account_id=aid, api_backend="public")
                    specs = await asyncio.to_thread(pub_client.list_runtime_specs, force_refresh=True)
                    specs_count = len(specs)
                except Exception:
                    pass
                notice = f"已就绪免费 GCP 配额项目 {pid}（已启用 Public API v1beta，识别 {specs_count} 项可用规格）"
                snap = await asyncio.to_thread(srv._collect_snapshot, notice, False, False, account)
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={
                        "ok": True,
                        "quota_project_id": pid,
                        "public_api": snap["public_api"],
                        "snapshot": snap,
                    },
                )

            if act == "check_specs":
                cached_pid, cached_enabled = srv.get_cached_quota_project(aid)
                if not cached_pid or not cached_enabled:
                    return types.CallToolResult(
                        content=[
                            types.TextContent(
                                type="text",
                                text="当前账号尚未初始化免费 GCP 配额项目，请先执行 colab_runtime(action='api_init')。",
                            )
                        ],
                        structuredContent={
                            "ok": False,
                            "code": "QUOTA_PROJECT_NOT_INITIALIZED",
                            "error": "当前账号尚未初始化免费 GCP 配额项目，请先执行自动初始化。",
                            "public_api": srv.get_quota_project_status(aid),
                        },
                        isError=True,
                    )
                try:
                    _, pub_client = srv.create_colab_client(creds, account_id=aid, api_backend="public")
                    specs = await asyncio.to_thread(pub_client.list_runtime_specs, force_refresh=True)
                except srv.QuotaProjectError as qerr:
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text=str(qerr))],
                        structuredContent={
                            "ok": False,
                            "code": qerr.code,
                            "tos_url": qerr.tos_url,
                            "error": str(qerr),
                            "public_api": srv.get_quota_project_status(aid),
                        },
                        isError=True,
                    )
                elig = [f"{sp['accelerator']}({sp['shape']})" for sp in specs if sp.get("eligible")]
                notice = f"Public API 规格预检完成：可用 {len(elig)} 项（{', '.join(elig[:10]) or '无'}）"
                snap = await asyncio.to_thread(srv._collect_snapshot, notice, False, False, account)
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={"ok": True, "specs": specs, "public_api": snap["public_api"], "snapshot": snap},
                )

            return srv._error_result(f"不支持的实例操作：{action}")
        except Exception as exc:
            return srv._error_result(f"实例操作失败：{exc}")

    # 4. colab_kernel (3 -> 1: restart, interrupt, keepalive)
    @mcp.tool(
        name="colab_kernel",
        title="Colab Kernel & Keep-Alive Control",
        description="Restart or interrupt a Colab kernel (respects GPU leases), or toggle/trigger 4-min silent keep-alive.",
        meta=MODEL_AND_APP_META,
    )
    async def colab_kernel(
        action: Literal["restart", "interrupt", "keepalive"] = "restart",
        session: str = "",
        enabled: Optional[bool] = None,
        trigger: bool = True,
        account: str = "",
        owner: str = "",
        force: bool = False,
    ) -> types.CallToolResult:
        act = (action or "restart").strip().lower()
        try:
            if act == "restart":
                await asyncio.to_thread(
                    srv._check_lease_for_session,
                    session,
                    account=account,
                    owner=owner,
                    force=force,
                    action_label="重启内核",
                )
                s = await asyncio.to_thread(srv.engine.restart_kernel, session=session, account=account)
                srv.mark_endpoint_active(s.endpoint)
                srv.invalidate_telemetry_cache(getattr(s, "url", None))
                srv.keepalive_manager.clear_telemetry(s.endpoint)
                snap = await asyncio.to_thread(
                    srv._collect_snapshot, f"已重启内核：{s.name}", False, False, account
                )
                return srv._tool_result(snap)

            if act == "interrupt":
                await asyncio.to_thread(
                    srv._check_lease_for_session,
                    session,
                    account=account,
                    owner=owner,
                    force=force,
                    action_label="中断内核执行",
                )
                res = await asyncio.to_thread(
                    srv.engine.interrupt_kernel, session=session, account=account
                )
                return types.CallToolResult(
                    content=[
                        types.TextContent(
                            type="text",
                            text=f"Sent interrupt signal to kernel on {res['session']} ({res['endpoint']})",
                        )
                    ],
                    structuredContent=res,
                )

            if act == "keepalive":
                notice_parts: list[str] = []
                if enabled is not None:
                    await asyncio.to_thread(srv.keepalive_manager.set_enabled, bool(enabled))
                    notice_parts.append("已开启 4 分钟跨账号后台保活" if enabled else "已关闭后台自动保活")
                sweep_res = None
                if trigger:
                    sweep_res = await asyncio.to_thread(
                        srv.keepalive_manager.run_sweep, reason="manual", account=account
                    )
                    cnt = sweep_res.get("active_runtimes", 0)
                    notice_parts.append(f"已触发保活心跳（覆盖 {cnt} 台活跃实例）")
                notice = "；".join(notice_parts) if notice_parts else "已查询后台保活状态"
                snap = await asyncio.to_thread(
                    srv._collect_snapshot,
                    notice,
                    False,
                    False,
                    account,
                    False,
                    prefer_cached_cloud=not trigger,
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=f"{notice}\n{srv.format_summary(snap)}")],
                    structuredContent={
                        "ok": True,
                        "sweep": sweep_res,
                        "keepalive": snap["keepalive"],
                        "snapshot": snap,
                    },
                )

            return srv._error_result(f"不支持的内核操作：{action}")
        except Exception as exc:
            return srv._error_result(f"内核操作失败：{exc}")

    # 5. run_colab_code (Hot path standalone)
    @mcp.tool(
        name="run_colab_code",
        title="Run Python Code on Colab",
        description="Run inline Python/IPython code or a local .py file on a Colab VM (<=180s). Auto-creates if needed.",
        meta=MODEL_AND_APP_META,
    )
    async def run_colab_code(
        code: str = "",
        file_path: str = "",
        session: str = "",
        accelerator: str = "",
        high_mem: bool = False,
        auto_create: bool = True,
        auto_stop: bool = False,
        timeout: int = 180,
        save_images_dir: str = "",
        env: Optional[dict[str, str]] = None,
        account: str = "",
        owner: str = "",
        force: bool = False,
    ) -> types.CallToolResult:
        try:
            res = await asyncio.to_thread(
                srv.engine.run_code,
                code=code,
                file_path=file_path,
                session=session,
                accelerator=accelerator,
                high_mem=high_mem,
                auto_create=auto_create,
                auto_stop=auto_stop,
                timeout=float(timeout),
                save_images_dir=save_images_dir,
                env=env,
                include_image_preview=False,
                account=account,
                owner=owner,
                force=force,
            )
            srv._record_console_history(code or f"# file: {file_path}", res, account=account)
            if res.get("auto_created") or res.get("auto_stopped"):
                srv._invalidate_accounts_cache()
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=srv.format_exec_summary(res))],
                structuredContent=res,
                isError=not res.get("ok", True),
            )
        except Exception as exc:
            return srv._error_result(f"执行云端代码失败：{exc}")

    # 6. run_colab_shell (Hot path standalone)
    @mcp.tool(
        name="run_colab_shell",
        title="Run Shell Command on Colab",
        description="Run a Bash command on a Colab VM and return exit code, stdout, and stderr.",
        meta=MODEL_AND_APP_META,
    )
    async def run_colab_shell(
        command: str,
        session: str = "",
        accelerator: str = "",
        high_mem: bool = False,
        auto_create: bool = True,
        auto_stop: bool = False,
        timeout: int = 180,
        cwd: str = "",
        account: str = "",
        owner: str = "",
        force: bool = False,
    ) -> types.CallToolResult:
        try:
            res = await asyncio.to_thread(
                srv.engine.run_shell,
                command=command,
                session=session,
                accelerator=accelerator,
                high_mem=high_mem,
                auto_create=auto_create,
                auto_stop=auto_stop,
                timeout=float(timeout),
                cwd=cwd,
                account=account,
                owner=owner,
                force=force,
            )
            if res.get("endpoint"):
                srv.mark_endpoint_active(res["endpoint"], account_id=account or None)
            if res.get("auto_created") or res.get("auto_stopped"):
                srv._invalidate_accounts_cache()
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=srv.format_exec_summary(res))],
                structuredContent=res,
                isError=not res.get("ok", True),
            )
        except Exception as exc:
            return srv._error_result(f"执行云端 Shell 命令失败：{exc}")

    # 7. run_colab_notebook (Standalone)
    @mcp.tool(
        name="run_colab_notebook",
        title="Run Notebook on Colab",
        description="Run a local .ipynb notebook cell-by-cell on Colab and write outputs/plots back.",
        meta=MODEL_AND_APP_META,
    )
    async def run_colab_notebook(
        notebook_path: str,
        session: str = "",
        accelerator: str = "",
        high_mem: bool = False,
        auto_create: bool = True,
        auto_stop: bool = False,
        in_place: bool = True,
        output_path: str = "",
        cell_indices: Optional[list[int]] = None,
        stop_on_error: bool = True,
        timeout: int = 300,
        save_images_dir: str = "",
        account: str = "",
        owner: str = "",
        force: bool = False,
    ) -> types.CallToolResult:
        try:
            res = await asyncio.to_thread(
                srv.engine.run_notebook,
                notebook_path=notebook_path,
                session=session,
                accelerator=accelerator,
                high_mem=high_mem,
                auto_create=auto_create,
                auto_stop=auto_stop,
                in_place=in_place,
                output_path=output_path,
                cell_indices=cell_indices,
                stop_on_error=stop_on_error,
                timeout=float(timeout),
                save_images_dir=save_images_dir,
                account=account,
                owner=owner,
                force=force,
            )
            if res.get("endpoint"):
                srv.mark_endpoint_active(res["endpoint"], account_id=account or None)
            if res.get("auto_created") or res.get("auto_stopped"):
                srv._invalidate_accounts_cache()
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=srv.format_notebook_summary(res))],
                structuredContent=res,
                isError=not res.get("ok", True),
            )
        except Exception as exc:
            return srv._error_result(f"运行 Notebook 失败：{exc}")

    # 8. install_colab_packages (Standalone, trimmed redundant provisioning args)
    @mcp.tool(
        name="install_colab_packages",
        title="Install Python Packages on Colab",
        description="Install Python packages (list or requirements.txt) onto an active Colab VM via uv/pip.",
        meta=MODEL_AND_APP_META,
    )
    async def install_colab_packages(
        packages: Optional[list[str]] = None,
        requirements_file: str = "",
        session: str = "",
        timeout: int = 300,
        account: str = "",
        owner: str = "",
        force: bool = False,
    ) -> types.CallToolResult:
        try:
            await asyncio.to_thread(
                srv._check_lease_for_session,
                session,
                account=account,
                owner=owner,
                force=force,
                action_label="安装依赖包",
            )
            install_kwargs: dict[str, Any] = {
                "packages": packages,
                "requirements_file": requirements_file,
                "session": session,
                "auto_create": False,
                "timeout": float(timeout),
                "account": account,
            }
            try:
                sig_params = inspect.signature(srv.engine.install_packages).parameters
                has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values())
                if has_varkw or "owner" in sig_params:
                    install_kwargs["owner"] = owner
                if has_varkw or "force" in sig_params:
                    install_kwargs["force"] = force
            except (TypeError, ValueError):
                pass
            res = await asyncio.to_thread(
                srv.engine.install_packages,
                **install_kwargs,
            )
            if res.get("endpoint"):
                srv.mark_endpoint_active(res["endpoint"], account_id=account or None)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=srv.format_exec_summary(res))],
                structuredContent=res,
                isError=not res.get("ok", True),
            )
        except Exception as exc:
            return srv._error_result(f"安装依赖失败：{exc}")

    # 9. colab_job (3 -> 1: start, logs, stop)
    @mcp.tool(
        name="colab_job",
        title="Detached Background Colab Jobs",
        description="Start, inspect logs/0-Token progress/ETA/Loss, or stop detached background training jobs (>2 min).",
        meta=MODEL_AND_APP_META,
    )
    async def colab_job(
        action: Literal["start", "logs", "stop"] = "logs",
        job_id: str = "",
        code: str = "",
        command: str = "",
        file_path: str = "",
        label: str = "",
        session: str = "",
        accelerator: str = "",
        high_mem: bool = False,
        auto_create: bool = True,
        auto_stop_on_complete: bool = False,
        tail_lines: int = 120,
        offset_bytes: int = 0,
        account: str = "",
        owner: str = "",
        force: bool = False,
    ) -> types.CallToolResult:
        act = (action or "logs").strip().lower()
        try:
            if act == "start":
                if (session or "").strip() or not (accelerator or "").strip():
                    await asyncio.to_thread(
                        srv._check_lease_for_session,
                        session,
                        account=account,
                        owner=owner,
                        force=force,
                        action_label="任务完成后自动停机" if auto_stop_on_complete else "启动后台任务",
                    )
                start_kwargs: dict[str, Any] = {
                    "code": code,
                    "command": command,
                    "file_path": file_path,
                    "label": label,
                    "session": session,
                    "accelerator": accelerator,
                    "high_mem": high_mem,
                    "auto_create": auto_create,
                    "auto_stop_on_complete": auto_stop_on_complete,
                    "account": account,
                }
                try:
                    sig_params = inspect.signature(srv.detached_job_manager.start_job).parameters
                    has_varkw = any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
                    )
                    if has_varkw or "owner" in sig_params:
                        start_kwargs["owner"] = owner
                    if has_varkw or "force" in sig_params:
                        start_kwargs["force"] = force
                except (TypeError, ValueError):
                    pass
                res = await asyncio.to_thread(
                    srv.detached_job_manager.start_job,
                    **start_kwargs,
                )
                srv.mark_endpoint_active(str(res.get("endpoint") or ""), account_id=account or None)
                if res.get("auto_created"):
                    srv._invalidate_accounts_cache()
                notice = f"已启动云端后台任务 {res['job_id']}（{res['session']} / {res['hardware']}，PID {res.get('pid')}）"
                snap = await asyncio.to_thread(srv._collect_snapshot, notice, False, False, account)
                return types.CallToolResult(
                    content=[
                        types.TextContent(
                            type="text",
                            text=f"{notice}\n日志：{res['log_path']} | 查看：colab_job(action='logs', job_id='{res['job_id']}')",
                        )
                    ],
                    structuredContent={"ok": True, "job": res, "snapshot": snap},
                )

            if act == "logs":
                if not (job_id or "").strip():
                    jobs = srv.detached_job_manager.list_jobs(account=account, limit=20)
                    lines = [f"Detached Colab Jobs ({len(jobs)}):"]
                    for j in jobs:
                        tel = j.get("telemetry") or {}
                        pct = f" {tel['progress_pct']}%" if tel.get("progress_pct") is not None else ""
                        eta = f" ETA {tel['eta_human']}" if tel.get("eta_human") else ""
                        lines.append(
                            f"- {j['job_id']} [{j['status']}] ({j['session']}/{j['hardware']}){pct}{eta} — {j['label']}"
                        )
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text="\n".join(lines))],
                        structuredContent={"ok": True, "jobs": jobs},
                    )
                res = await asyncio.to_thread(
                    srv.detached_job_manager.get_job_logs,
                    job_id=job_id,
                    tail_lines=tail_lines,
                    offset_bytes=offset_bytes,
                    account=account,
                )
                tel = res.get("telemetry") or {}
                bits = [f"Job {res['job_id']} [{res['status']}] ({res['session']}/{res['hardware']})"]
                if tel.get("progress_pct") is not None:
                    p_str = f"Progress: {tel['progress_pct']}%"
                    if tel.get("current") is not None and tel.get("total") is not None:
                        p_str += f" ({tel['current']}/{tel['total']})"
                    if tel.get("eta_human"):
                        p_str += f" · ETA {tel['eta_human']}"
                    bits.append(p_str)
                if tel.get("latest_metrics"):
                    m_str = ", ".join(f"{k}={v}" for k, v in tel["latest_metrics"].items())
                    bits.append(f"Metrics: {m_str}")
                if tel.get("error_lines"):
                    bits.append(
                        f"Errors ({len(tel['error_lines'])}): L{tel['error_lines'][0]['line']} {tel['error_lines'][0]['text']}"
                    )
                log_preview = (res.get("log_text") or "").strip()
                summary = "\n".join(bits) + (
                    f"\n\n--- Log Tail ---\n{log_preview[-6000:]}" if log_preview else "\n(暂无输出)"
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=summary)],
                    structuredContent=res,
                )

            if act == "stop":
                if not (job_id or "").strip():
                    return srv._error_result("请指定要停止的任务 job_id")
                if hasattr(srv.detached_job_manager, "get_job_meta"):
                    job_meta = srv.detached_job_manager.get_job_meta(job_id)
                elif hasattr(srv.detached_job_manager, "_find_job"):
                    job_meta = srv.detached_job_manager._find_job(job_id)
                else:
                    job_meta = next(
                        (
                            j
                            for j in srv.detached_job_manager.list_jobs(account="", limit=200)
                            if j.get("job_id") == job_id
                        ),
                        None,
                    )
                if job_meta and job_meta.get("endpoint"):
                    srv.gpu_lease_manager.check_mutation_allowed(
                        str(job_meta["endpoint"]),
                        caller_owner=owner,
                        force=force,
                        action_label="停止后台任务",
                    )
                stop_fn = srv.detached_job_manager.stop_job
                stop_kwargs: dict[str, Any] = {"job_id": job_id, "account": account}
                try:
                    sig = inspect.signature(stop_fn)
                    if "owner" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    ):
                        stop_kwargs["owner"] = owner
                    if "force" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    ):
                        stop_kwargs["force"] = force
                except (TypeError, ValueError):
                    pass
                res = await asyncio.to_thread(stop_fn, **stop_kwargs)
                notice = f"已终止后台任务 {res['job_id']}（{res['session']}）"
                snap = await asyncio.to_thread(srv._collect_snapshot, notice, False, False, account)
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={"ok": True, "job": res, "snapshot": snap},
                )

            return srv._error_result(f"不支持的后台任务操作：{action}")
        except Exception as exc:
            return srv._error_result(f"后台任务操作失败：{exc}")

    # 10. colab_files (4 -> 1: list, upload, download, delete; trimmed redundant provisioning args)
    @mcp.tool(
        name="colab_files",
        title="Colab Remote Files & rsync Transfer",
        description="List, upload, download (auto ControlMaster rsync for large files/dirs), or delete files on an active VM.",
        meta=MODEL_AND_APP_META,
    )
    async def colab_files(
        action: Literal["list", "upload", "download", "delete"] = "list",
        path: str = "",
        local_path: str = "",
        remote_path: str = "",
        session: str = "",
        use_rsync: Optional[bool] = None,
        account: str = "",
        owner: str = "",
        force: bool = False,
    ) -> types.CallToolResult:
        act = (action or "list").strip().lower()
        try:
            if act == "list":
                target_path = (path or remote_path or "").strip() or "/content"
                res = await asyncio.to_thread(
                    srv.engine.list_files, path=target_path, session=session, account=account
                )
                lines = [f"Remote files in {res['path']} ({res['session']}):"]
                for e in res.get("entries") or []:
                    lines.append(f"- [{e.get('type')}] {e.get('name')} ({e.get('size') or 0} B)")
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="\n".join(lines))],
                    structuredContent=res,
                )

            if act == "upload":
                if not (local_path or "").strip():
                    return srv._error_result("上传文件需要指定 local_path")
                await asyncio.to_thread(
                    srv._check_lease_for_session,
                    session,
                    account=account,
                    owner=owner,
                    force=force,
                    action_label="上传文件到实例",
                )
                res = await asyncio.to_thread(
                    srv.engine.upload_file,
                    local_path=local_path,
                    remote_path=remote_path,
                    session=session,
                    auto_create=False,
                    account=account,
                    use_rsync=use_rsync,
                )
                tr = res.get("transport", "contents_api")
                return types.CallToolResult(
                    content=[
                        types.TextContent(
                            type="text",
                            text=f"Uploaded {res['local_path']} -> {res['remote_path']} ({res['session']} via {tr})",
                        )
                    ],
                    structuredContent=res,
                )

            if act == "download":
                target_remote = (remote_path or path or "").strip()
                if not target_remote:
                    return srv._error_result("下载文件需要指定 remote_path")
                res = await asyncio.to_thread(
                    srv.engine.download_file,
                    remote_path=target_remote,
                    local_path=local_path,
                    session=session,
                    account=account,
                    use_rsync=use_rsync,
                )
                tr = res.get("transport", "contents_api")
                return types.CallToolResult(
                    content=[
                        types.TextContent(
                            type="text",
                            text=f"Downloaded {res['remote_path']} -> {res['local_path']} ({res['session']} via {tr})",
                        )
                    ],
                    structuredContent=res,
                )

            if act == "delete":
                target_remote = (remote_path or path or "").strip()
                if not target_remote:
                    return srv._error_result("删除文件需要指定 remote_path")
                await asyncio.to_thread(
                    srv._check_lease_for_session,
                    session,
                    account=account,
                    owner=owner,
                    force=force,
                    action_label="删除远程文件",
                )
                res = await asyncio.to_thread(
                    srv.engine.delete_file,
                    remote_path=target_remote,
                    session=session,
                    account=account,
                )
                return types.CallToolResult(
                    content=[
                        types.TextContent(
                            type="text", text=f"Deleted {res['remote_path']} ({res['session']})"
                        )
                    ],
                    structuredContent=res,
                )

            return srv._error_result(f"不支持的文件操作：{action}")
        except Exception as exc:
            return srv._error_result(f"文件操作失败：{exc}")

    # 11. colab_drive (Zero-Browser DriveFS + Read-Only + Cross-Account + Official + Unmount + Heal + Blank Cleanup)
    @mcp.tool(
        name="colab_drive",
        title="Mount, Unmount, Heal Drive & Clean Blank Notebooks",
        description="Mount Google Drive (zero-browser DriveFS/official), unmount, status, heal, or safely scan/trash empty Untitled*.ipynb.",
        meta=MODEL_AND_APP_META,
    )
    async def colab_drive(
        action: Literal[
            "mount",
            "unmount",
            "status",
            "heal",
            "confirm",
            "cancel",
            "cleanup_blank_notebooks",
        ] = "mount",
        session: str = "",
        mount_path: str = srv.DEFAULT_MOUNT_PATH,
        mode: Literal["auto", "dfs", "official"] = "auto",
        read_only: Optional[bool] = None,
        drive_account: str = "",
        purge_state: bool = False,
        force_remount: bool = False,
        job_id: str = "",
        account: str = "",
        dry_run: bool = True,
        file_ids: Optional[list[str]] = None,
    ) -> types.CallToolResult:
        act = (action or "mount").strip().lower()
        try:
            if act == "cleanup_blank_notebooks":
                res = await asyncio.to_thread(
                    srv.cleanup_blank_notebooks,
                    account=account,
                    drive_account=drive_account,
                    dry_run=bool(dry_run),
                    file_ids=file_ids,
                )
                lines = [str(res.get("message") or "")]
                blanks = res.get("blank_files") or []
                skipped = res.get("skipped_files") or []
                failed = res.get("failed_files") or []
                if blanks:
                    verb = "待移入回收站" if res.get("dry_run") else "已移入回收站"
                    display_items = (
                        blanks
                        if res.get("dry_run")
                        else [f for f in blanks if f.get("trashed")]
                    )
                    if display_items:
                        shown = display_items[:20]
                        names = ", ".join(
                            f"{f['name']} ({f.get('cell_count', 0)} cell)"
                            for f in shown
                        )
                        more = (
                            f" 等共 {len(display_items)} 个"
                            if len(display_items) > len(shown)
                            else ""
                        )
                        lines.append(f"{verb}：{names}{more}")
                if skipped:
                    shown_sk = skipped[:10]
                    sk_str = ", ".join(
                        f"{f['name']} ({f.get('reason_label') or f.get('reason')})"
                        for f in shown_sk
                    )
                    more_sk = f" 等共 {len(skipped)} 个" if len(skipped) > len(shown_sk) else ""
                    lines.append(f"已保护跳过：{sk_str}{more_sk}")
                if failed:
                    fl_str = ", ".join(f"{f['name']}: {f['error']}" for f in failed[:5])
                    lines.append(f"失败：{fl_str}")
                if res.get("dry_run") and blanks:
                    lines.append(
                        "如需执行，请确认后调用 colab_drive(action='cleanup_blank_notebooks', dry_run=False)（仅移入 Google Drive 回收站，绝不永久删除）。"
                    )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="\n".join(lines))],
                    structuredContent={"ok": bool(res.get("ok")), "cleanup": res},
                    isError=not bool(res.get("ok")),
                )

            if act == "heal":
                res = await asyncio.to_thread(
                    srv.drive_mount_manager.heal_mount,
                    session=session,
                    mount_path=mount_path,
                    account=account,
                    purge_state=purge_state,
                    mode=mode,
                    read_only=read_only,
                    drive_account=drive_account,
                )
                notice = str(res.get("message") or "Google Drive FUSE 检查完成")
                snap = await asyncio.to_thread(srv._collect_snapshot, notice, False, False, account)
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={"ok": bool(res.get("ok")), "drive_job": res, "snapshot": snap},
                    isError=not bool(res.get("ok")),
                )

            if act == "unmount":
                res = await asyncio.to_thread(
                    srv.drive_mount_manager.unmount_drive,
                    session=session,
                    mount_path=mount_path,
                    account=account,
                )
                notice = str(res.get("message") or "已卸载 Google Drive")
                snap = await asyncio.to_thread(srv._collect_snapshot, notice, False, False, account)
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={"ok": bool(res.get("ok")), "drive_job": res, "snapshot": snap},
                    isError=not bool(res.get("ok")),
                )

            if act in ("mount", "start"):
                job = await asyncio.to_thread(
                    srv.drive_mount_manager.start_mount,
                    session=session,
                    mount_path=mount_path,
                    account=account,
                    force_remount=force_remount,
                    mode=mode,
                    read_only=read_only,
                    drive_account=drive_account,
                    purge_state=purge_state,
                )
                status = job.get("status")
                if status == "error":
                    return srv._error_result(str(job.get("error") or "挂载 Google Drive 失败"))
                payload: dict[str, Any] = {"ok": True, "drive_job": job}
                if status == "mounted":
                    payload["snapshot"] = await asyncio.to_thread(
                        srv._collect_snapshot, job.get("message"), False, False, account
                    )
                    text = str(job.get("message") or f"Google Drive 已挂载到 {job.get('mount_path')}/MyDrive")
                elif status == "awaiting_auth" and job.get("auth_url"):
                    acct_hint = job.get("account_email") or "当前账号"
                    text = (
                        f"等待浏览器授权挂载 Google Drive（job_id: {job['job_id']}，目标路径: {job['mount_path']}/MyDrive）。\n"
                        f"请在浏览器打开以下 Google 官方链接，选择 {acct_hint} 并点击「Allow / 允许」：\n"
                        f"{job['auth_url']}\n"
                        f"确认后调用 colab_drive(action='confirm', job_id='{job['job_id']}') 完成挂载。"
                    )
                else:
                    text = str(job.get("message") or f"Drive 挂载状态：{status}")
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=text)],
                    structuredContent=payload,
                )

            if act == "confirm":
                job = await asyncio.to_thread(srv.drive_mount_manager.confirm_auth, job_id)
                if job.get("status") == "error":
                    return srv._error_result(str(job.get("error") or "Google Drive 挂载失败"))
                notice = job.get("message") if job.get("status") == "mounted" else None
                snap = await asyncio.to_thread(srv._collect_snapshot, notice, False, False, account)
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=str(job.get("message") or ""))],
                    structuredContent={"ok": True, "drive_job": job, "snapshot": snap},
                )

            if act == "status":
                if job_id:
                    job = srv.drive_mount_manager.get_job(job_id)
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text=str((job or {}).get("message") or "无对应挂载任务"))],
                        structuredContent={"ok": True, "drive_job": job},
                    )
                st = await asyncio.to_thread(
                    srv.drive_mount_manager.get_mount_status,
                    session=session,
                    mount_path=mount_path,
                    account=account,
                )
                mi = st.get("mount_info") or {}
                da = st.get("drive_auth") or {}
                if st.get("mounted"):
                    ro_str = "RO" if mi.get("read_only") else "RW"
                    txt = (
                        f"Drive mounted at {mi.get('mount_path')} [{mi.get('mode')}/{mi.get('transport')} {ro_str}"
                        + (f", drive={mi.get('drive_account')}" if mi.get("drive_account") else "")
                        + "]"
                    )
                else:
                    txt = (
                        f"Drive not mounted | Zero-browser DriveFS={'ready' if da.get('ready') else 'not configured'} "
                        f"(authorized accounts: {len(da.get('accounts') or [])})"
                    )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=txt)],
                    structuredContent=st,
                )

            if act == "cancel":
                resolved_ep = (
                    await asyncio.to_thread(srv.engine.resolve_endpoint_id, session, account=account)
                    if (not job_id and session)
                    else session
                )
                job = srv.drive_mount_manager.cancel_mount(job_id=job_id, endpoint=resolved_ep)
                snap = await asyncio.to_thread(
                    srv._collect_snapshot, "已取消 Google Drive 挂载", False, False, account
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="已取消 Google Drive 挂载")],
                    structuredContent={"ok": True, "drive_job": job, "snapshot": snap},
                )

            return srv._error_result(f"不支持的 Drive 操作：{action}")
        except Exception as exc:
            return srv._error_result(f"Google Drive 操作失败：{exc}")

    # 12. colab_sniper (4 -> 1: colab_sniper_start/status/stop + colab_web_sniper + full chip log archive)
    @mcp.tool(
        name="colab_sniper",
        title="GPU/TPU Sniper (Web & Background Poll)",
        description="Snipe GPUs/TPUs via Colab Web or headless Public API polling, and inspect/export full per-chip queue logs.",
        meta=MODEL_AND_APP_META,
    )
    async def colab_sniper(
        mode: Literal["web", "poll", "all"] = "web",
        action: Literal[
            "status",
            "start",
            "stop",
            "adopt_now",
            "resume",
            "pair_extension",
            "logs",
            "export_logs",
        ] = "status",
        accelerator: str = "A100",
        fallback_accelerators: str = "",
        high_mem: bool = False,
        min_vram_gb: float = 0.0,
        auto_reject_low_vram: bool = False,
        interval: int = 30,
        poll_interval: int = 8,
        account: str = "",
        accounts: str = "",
        session_name: str = "",
        start_at: str = "",
        off_peak_mode: Literal["off", "adaptive", "offpeak_only"] = "off",
        init_script: str = "",
        init_auto_stop: bool = False,
        max_runtime_minutes: Optional[int] = None,
        idle_stop_minutes: Optional[int] = None,
        spending_cap_cu: Optional[float] = None,
        keep_paths: str = "",
        keep_dest_dir: str = "",
        keep_local_dir: str = "",
        auto_mount_drive: bool = False,
        drive_mount_path: str = "/content/drive",
        drive_read_only: Optional[bool] = None,
        drive_account: str = "",
        drive_mode: str = "auto",
        auto_launch_chrome: bool = True,
        log_hardware: str = "",
        log_level: str = "",
        log_search: str = "",
        log_limit: int = 200,
        log_offset: int = 0,
    ) -> types.CallToolResult:
        m = (mode or "web").strip().lower()
        act = (action or "status").strip().lower()
        try:
            if act == "logs":
                res = await asyncio.to_thread(
                    srv.query_sniper_logs,
                    hardware=log_hardware,
                    mode=m,
                    level=log_level,
                    search=log_search,
                    limit=log_limit,
                    offset=log_offset,
                )
                hw_disp = res["hardware"]
                by_hw_str = ", ".join(f"{k}:{v}" for k, v in (res.get("by_hardware") or {}).items()) or "none"
                preview_lines = [
                    f"[{e.get('date', '')} {e.get('time', '')}] [{e.get('hardware', '')}] "
                    f"[{'WEB' if e.get('mode') == 'web' else 'API'}] {e.get('message', '')}"
                    for e in (res.get("entries") or [])[:25]
                ]
                txt = (
                    f"Sniper Log Archive ({hw_disp} | mode={res['mode']}): "
                    f"showing {res['count']} of {res['total_matched']} matched "
                    f"(total archived: {res['total_archived']} | chips: {by_hw_str})\n"
                    f"File: {res['file_path']}"
                    + ("\n\n" + "\n".join(preview_lines) if preview_lines else "\n(no matching entries)")
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=txt)],
                    structuredContent=res,
                )

            if act == "export_logs":
                res = await asyncio.to_thread(
                    srv.export_sniper_logs,
                    hardware=log_hardware,
                    mode=m,
                    level=log_level,
                    search=log_search,
                )
                txt = f"Exported {res['count']} sniper log entries ({res['hardware']}) -> {res['export_path']}"
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=txt)],
                    structuredContent=res,
                )

            if m == "poll":
                if act == "status":
                    st = srv.sniper_manager.get_status()
                    summary = (
                        f"Sniper Status: {st['status_text']} | running={st['running']} | attempts={st['attempts']}"
                        + (f" | last_error={st['last_error']}" if st.get("last_error") else "")
                    )
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text=summary)],
                        structuredContent={"ok": True, "sniper": st},
                    )
                if act == "start":
                    res = await asyncio.to_thread(
                        srv.sniper_manager.start,
                        accelerator=accelerator,
                        high_mem=high_mem,
                        interval=interval,
                        account=account,
                        session_name=session_name,
                        fallback_accelerators=fallback_accelerators,
                        min_vram_gb=min_vram_gb,
                        accounts=accounts,
                        start_at=start_at,
                        off_peak_mode=off_peak_mode,
                        init_script=init_script,
                        init_auto_stop=init_auto_stop,
                        max_runtime_minutes=max_runtime_minutes,
                        idle_stop_minutes=idle_stop_minutes,
                        spending_cap_cu=spending_cap_cu,
                        keep_paths=keep_paths,
                        keep_dest_dir=keep_dest_dir,
                        keep_local_dir=keep_local_dir,
                        auto_mount_drive=auto_mount_drive,
                        drive_mount_path=drive_mount_path,
                        drive_read_only=drive_read_only,
                        drive_account=drive_account,
                        drive_mode=drive_mode,
                    )
                    snap = await asyncio.to_thread(
                        srv._collect_snapshot,
                        res["status_text"],
                        False,
                        False,
                        account,
                        False,
                        prefer_cached_cloud=True,
                    )
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text=f"Sniper started: {res['status_text']}")],
                        structuredContent={"ok": True, "sniper": res, "snapshot": snap},
                    )
                if act == "stop":
                    res = await asyncio.to_thread(srv.sniper_manager.stop)
                    snap = await asyncio.to_thread(
                        srv._collect_snapshot, "已停止后台排队抢卡", prefer_cached_cloud=True
                    )
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text="Sniper queue stopped.")],
                        structuredContent={"ok": True, "sniper": res, "snapshot": snap},
                    )
                return srv._error_result(f"后台抢卡模式不支持 action='{action}'（可用 start/status/stop）")

            if m == "all":
                if act == "status":
                    poll_st = srv.sniper_manager.get_status()
                    web_st = srv.web_sniper_manager.get_status(include_secrets=False)
                    summary = (
                        f"API Sniper: {poll_st.get('status_text', '')} | running={poll_st.get('running')} | attempts={poll_st.get('attempts')}\n"
                        f"Web Sniper: {web_st.get('status_text', '')} | watching={web_st.get('watching')} | "
                        f"bridge={web_st.get('bridge_url', '')} | ext={web_st.get('extension_state', '')} | webhook_hits={web_st.get('webhook_hits', 0)}"
                    )
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text=summary)],
                        structuredContent={"ok": True, "sniper": poll_st, "web_sniper": web_st},
                    )
                if act == "stop":
                    poll_res = await asyncio.to_thread(srv.sniper_manager.stop)
                    web_res = await asyncio.to_thread(srv.web_sniper_manager.stop_watch)
                    snap = await asyncio.to_thread(
                        srv._collect_snapshot,
                        "已停止全部抢卡队列（后台轮询 + 网页接管）",
                        False,
                        False,
                        account,
                        False,
                        prefer_cached_cloud=True,
                    )
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text="All snipers stopped (poll + web).")],
                        structuredContent={
                            "ok": True,
                            "sniper": poll_res,
                            "web_sniper": web_res,
                            "snapshot": snap,
                        },
                    )
                return srv._error_result(
                    f"mode='all' 仅支持 status、stop、logs 和 export_logs，不支持 action='{action}'"
                )

            if m != "web":
                return srv._error_result(f"不支持的抢卡模式：mode='{mode}'（可用 web/poll/all）")

            # mode == "web"
            await asyncio.to_thread(srv.web_sniper_manager.ensure_bridge_running)
            if act == "status":
                st = srv.web_sniper_manager.get_status(include_secrets=False)
                txt = (
                    f"Web Sniper: {st['status_text']} | watching={st['watching']} | "
                    f"bridge={st['bridge_url']} | ext={st['extension_state']} | webhook_hits={st['webhook_hits']}"
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=txt)],
                    structuredContent={"ok": True, "web_sniper": st},
                )
            if act == "pair_extension":
                pair_res = await asyncio.to_thread(
                    srv.web_sniper_manager.launch_chrome_auto_pair,
                    autostart=srv.web_sniper_manager.is_watching(),
                    background=False,
                )
                notice = (
                    "已在 Chrome 打开一键自动配对页（已加载扩展将自动同步 Token 并关闭该页；未加载则按页面指引花 10 秒首次加载后刷新）"
                    if pair_res.get("launched")
                    else f"请在 Chrome 手动访问 {pair_res.get('pair_page')} 完成扩展配对"
                )
                snap = await asyncio.to_thread(
                    srv._collect_snapshot,
                    notice,
                    False,
                    False,
                    account,
                    False,
                    prefer_cached_cloud=True,
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={
                        "ok": True,
                        "pair": pair_res,
                        "web_sniper": snap["web_sniper"],
                        "snapshot": snap,
                    },
                )
            if act == "start":
                res = await asyncio.to_thread(
                    srv.web_sniper_manager.start_watch,
                    accelerator=accelerator,
                    fallback_accelerators=fallback_accelerators,
                    high_mem=high_mem,
                    min_vram_gb=min_vram_gb,
                    auto_reject_low_vram=auto_reject_low_vram,
                    poll_interval=poll_interval,
                    extension_interval=interval,
                    account=account,
                    session_name=session_name,
                    start_at=start_at,
                    off_peak_mode=off_peak_mode,
                    init_script=init_script,
                    init_auto_stop=init_auto_stop,
                    max_runtime_minutes=max_runtime_minutes,
                    idle_stop_minutes=idle_stop_minutes,
                    spending_cap_cu=spending_cap_cu,
                    keep_paths=keep_paths,
                    keep_dest_dir=keep_dest_dir,
                    keep_local_dir=keep_local_dir,
                    auto_mount_drive=auto_mount_drive,
                    drive_mount_path=drive_mount_path,
                    drive_read_only=drive_read_only,
                    drive_account=drive_account,
                    drive_mode=drive_mode,
                    auto_launch_chrome=auto_launch_chrome,
                )
                snap = await asyncio.to_thread(
                    srv._collect_snapshot,
                    res["status_text"],
                    False,
                    False,
                    account,
                    False,
                    prefer_cached_cloud=True,
                )
                txt = (
                    f"Web Adopt started: {res['status_text']}\n"
                    f"Webhook (masked): {res['webhook_url']} | Extension: {res['extension_dir']}"
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=txt)],
                    structuredContent={"ok": True, "web_sniper": res, "snapshot": snap},
                )
            if act == "stop":
                res = await asyncio.to_thread(srv.web_sniper_manager.stop_watch)
                snap = await asyncio.to_thread(
                    srv._collect_snapshot,
                    "已停止网页抢卡接管监听",
                    False,
                    False,
                    account,
                    False,
                    prefer_cached_cloud=True,
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="Web Adopt watch stopped.")],
                    structuredContent={"ok": True, "web_sniper": res, "snapshot": snap},
                )
            if act == "adopt_now":
                res = await asyncio.to_thread(
                    srv.web_sniper_manager.adopt_now,
                    account=account,
                    session_name=session_name,
                    min_vram_gb=min_vram_gb,
                    auto_reject_low_vram=auto_reject_low_vram,
                    init_script=init_script,
                    init_auto_stop=init_auto_stop,
                    max_runtime_minutes=max_runtime_minutes,
                    idle_stop_minutes=idle_stop_minutes,
                    spending_cap_cu=spending_cap_cu,
                    keep_paths=keep_paths,
                    keep_dest_dir=keep_dest_dir,
                    keep_local_dir=keep_local_dir,
                    auto_mount_drive=auto_mount_drive,
                    drive_mount_path=drive_mount_path,
                    drive_read_only=drive_read_only,
                    drive_account=drive_account,
                    drive_mode=drive_mode,
                )
                notice = (
                    f"已接管网页实例：{res['adopted']['hardware']} ({res['adopted']['session']})"
                    if res.get("adopted")
                    else "实测显存低于阈值，已按策略释放降级实例"
                )
                snap = await asyncio.to_thread(srv._collect_snapshot, notice, False, False, account)
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={"ok": bool(res.get("ok")), "web_sniper": res, "snapshot": snap},
                    isError=not bool(res.get("ok")),
                )
            if act == "resume":
                res = await asyncio.to_thread(srv.web_sniper_manager.resume_after_human)
                snap = await asyncio.to_thread(
                    srv._collect_snapshot, "已确认完成浏览器验证，恢复网页抢卡监听", False, False, account
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="Resumed Web Sniper after human verification.")],
                    structuredContent={"ok": True, "web_sniper": res, "snapshot": snap},
                )
            return srv._error_result(f"不支持的抢卡操作：{action}")
        except Exception as exc:
            return srv._error_result(f"抢卡操作失败：{exc}")

    # 13. colab_watchdog (2 -> 1: colab_watchdog + colab_daemon)
    @mcp.tool(
        name="colab_watchdog",
        title="Auto-Stop Watchdog, Cost Breakers & Daemon",
        description="Configure/extend/cancel/disable cloud VM auto-stop watchdog, CU breakers, or control background daemon/reload.",
        meta=MODEL_AND_APP_META,
    )
    async def colab_watchdog(
        action: Literal[
            "status",
            "configure",
            "extend",
            "cancel_shutdown",
            "disable",
            "daemon_status",
            "daemon_start",
            "daemon_stop",
            "reload",
        ] = "status",
        session: str = "",
        account: str = "",
        max_runtime_minutes: Optional[int] = None,
        idle_stop_minutes: Optional[int] = None,
        extend_hours: float = 2.0,
        snooze_minutes: int = 30,
        spending_cap_cu: Optional[float] = None,
        balance_floor_cu: Optional[float] = None,
        keep_paths: Optional[str] = None,
        keep_dest_dir: Optional[str] = None,
        keep_local_dir: Optional[str] = None,
        interval_seconds: int = 240,
        owner: str = "",
        force: bool = False,
    ) -> types.CallToolResult:
        act = (action or "status").strip().lower()
        try:
            if act == "status":
                st = srv.watchdog_manager.get_status(account_id=account)
                txt = (
                    f"Watchdog: {len(st['policies'])} policy(s) | "
                    f"balance_floor={st['balance_floor_cu']} CU | default_cap={st['default_spending_cap_cu']} CU"
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=txt)],
                    structuredContent={"ok": True, "watchdog": st},
                )
            if act == "configure":
                has_runtime_cfg = any(
                    v is not None
                    for v in (
                        max_runtime_minutes,
                        idle_stop_minutes,
                        spending_cap_cu,
                        keep_paths,
                        keep_dest_dir,
                        keep_local_dir,
                    )
                )
                if has_runtime_cfg or (session or "").strip():
                    await asyncio.to_thread(
                        srv._check_lease_for_session,
                        session,
                        account=account,
                        owner=owner,
                        force=force,
                        action_label="修改看门狗策略",
                    )
                res = await asyncio.to_thread(
                    srv.watchdog_manager.configure,
                    session=session,
                    account=account,
                    max_runtime_minutes=max_runtime_minutes,
                    idle_stop_minutes=idle_stop_minutes,
                    spending_cap_cu=spending_cap_cu,
                    balance_floor_cu=balance_floor_cu,
                    keep_paths=keep_paths,
                    keep_dest_dir=keep_dest_dir,
                    keep_local_dir=keep_local_dir,
                )
                notice = f"看门狗配置已应用（{res.get('session') or '全局成本熔断'}）"
                snap = await asyncio.to_thread(
                    srv._collect_snapshot, notice, False, False, account, False, prefer_cached_cloud=True
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={"ok": True, "result": res, "snapshot": snap},
                )
            if act == "extend":
                await asyncio.to_thread(
                    srv._check_lease_for_session,
                    session,
                    account=account,
                    owner=owner,
                    force=force,
                    action_label="延长看门狗定时关机",
                )
                res = await asyncio.to_thread(
                    srv.watchdog_manager.extend,
                    session=session,
                    account=account,
                    extend_hours=extend_hours,
                )
                rem = (res.get("policy") or {}).get("remaining_minutes")
                notice = f"[{res['session']}] 定时关机已延长 +{extend_hours:g}h（当前剩余 {rem} 分钟）"
                snap = await asyncio.to_thread(
                    srv._collect_snapshot, notice, False, False, account, False, prefer_cached_cloud=True
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={"ok": True, "result": res, "snapshot": snap},
                )
            if act == "cancel_shutdown":
                await asyncio.to_thread(
                    srv._check_lease_for_session,
                    session,
                    account=account,
                    owner=owner,
                    force=force,
                    action_label="取消看门狗关机",
                )
                res = await asyncio.to_thread(
                    srv.watchdog_manager.cancel_pending_shutdown,
                    session=session,
                    account=account,
                    snooze_minutes=snooze_minutes,
                )
                warn_suffix = (
                    f"（注意：{res['warning']}）"
                    if res.get("vm_synced") is False and res.get("warning")
                    else ""
                )
                notice = f"[{res['session']}] 已取消本次关机并缓冲顺延 +{res['snooze_minutes']} 分钟{warn_suffix}"
                snap = await asyncio.to_thread(
                    srv._collect_snapshot, notice, False, False, account, False, prefer_cached_cloud=True
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={"ok": True, "result": res, "snapshot": snap},
                )
            if act == "disable":
                await asyncio.to_thread(
                    srv._check_lease_for_session,
                    session,
                    account=account,
                    owner=owner,
                    force=force,
                    action_label="关闭看门狗",
                )
                res = await asyncio.to_thread(
                    srv.watchdog_manager.disable, session=session, account=account
                )
                warn_suffix = (
                    f"（注意：{res['warning']}）"
                    if res.get("vm_synced") is False and res.get("warning")
                    else ""
                )
                notice = f"[{res['session']}] 已关闭云端自动停机看门狗{warn_suffix}"
                snap = await asyncio.to_thread(
                    srv._collect_snapshot, notice, False, False, account, False, prefer_cached_cloud=True
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={"ok": True, "result": res, "snapshot": snap},
                )
            if act == "daemon_status":
                st = srv.get_daemon_status()
                txt = (
                    f"Detached Daemon: {'running (PID ' + str(st['pid']) + ')' if st['running'] else 'stopped'} | "
                    f"sweeps={st['sweeps']} | supervised_mcp={st['supervised_mcp']}"
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=txt)],
                    structuredContent={"ok": True, "daemon": st},
                )
            if act == "daemon_start":
                res = await asyncio.to_thread(
                    srv.start_detached_daemon,
                    interval_sec=max(30, min(600, int(interval_seconds or 240))),
                )
                notice = (
                    f"独立后台守护进程已启动（PID {res.get('pid')}，关闭 Antigravity 后仍继续保活与熔断，0 实例时自动退出）"
                    if res.get("running")
                    else "启动独立后台守护进程失败"
                )
                snap = await asyncio.to_thread(srv._collect_snapshot, notice, prefer_cached_cloud=True)
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={"ok": bool(res.get("running")), "daemon": res, "snapshot": snap},
                    isError=not bool(res.get("running")),
                )
            if act == "daemon_stop":
                res = await asyncio.to_thread(srv.stop_detached_daemon)
                notice = "已停止独立后台守护进程"
                snap = await asyncio.to_thread(srv._collect_snapshot, notice, prefer_cached_cloud=True)
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={"ok": True, "daemon": res, "snapshot": snap},
                )
            if act == "reload":
                if os.environ.get("COLABHUB_SUPERVISED") == "1":
                    threading.Timer(
                        0.35,
                        srv.trigger_supervisor_hot_reload,
                        kwargs={"reason": "manual_reload"},
                    ).start()
                    res = {
                        "ok": True,
                        "supervised": True,
                        "message": "已向热重载 Supervisor 发送切换信号，将在响应返回后无感切换子进程。",
                    }
                else:
                    res = srv.trigger_supervisor_hot_reload(reason="manual_reload")
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=res["message"])],
                    structuredContent=res,
                )
            return srv._error_result(f"不支持的看门狗/守护进程操作：{action}")
        except Exception as exc:
            return srv._error_result(f"看门狗/守护进程操作失败：{exc}")

    # 14. colab_ssh (2 -> 1: colab_ssh_config + colab_port_forward)
    @mcp.tool(
        name="colab_ssh",
        title="Colab ControlMaster SSH & Port Forwarding",
        description="Generate ControlMaster SSH config or list/start/stop multiplexed local port forwards (TensorBoard/Gradio/vLLM/etc.).",
        meta=MODEL_AND_APP_META,
    )
    async def colab_ssh(
        action: Literal[
            "config",
            "forward_list",
            "forward_start",
            "forward_stop",
            "forward_stop_all",
        ] = "config",
        session: str = "",
        remote_port: Optional[int] = None,
        local_port: Optional[int] = None,
        label: str = "",
        identity: str = "",
        write_ssh_config: bool = False,
        account: str = "",
        force: bool = False,
    ) -> types.CallToolResult:
        act = (action or "config").strip().lower()
        try:
            if act == "config":
                res = await asyncio.to_thread(
                    srv.ssh_tunnel_manager.get_ssh_config,
                    session=session,
                    account=account,
                    identity=identity,
                    write_ssh_config=write_ssh_config,
                    force=force,
                )
                msg = (
                    f"SSH Ready for {res['session']} ({res['hardware']})\n"
                    f"Command: {res['ssh_command']}\n"
                    + (
                        f"Written to: {res['written_ssh_config_path']}\n"
                        if res.get("written_ssh_config_path")
                        else ""
                    )
                    + f"\n~/.ssh/config block:\n{res['ssh_config_block']}"
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=msg)],
                    structuredContent=res,
                )
            if act == "forward_list":
                fwds = await asyncio.to_thread(srv.ssh_tunnel_manager.list_forwards, session=session)
                txt = (
                    "Active port forwards:\n"
                    + "\n".join(
                        f"- {f['label']}: {f['local_url']} -> {f['session']}:{f['remote_port']}"
                        for f in fwds
                    )
                    if fwds
                    else "当前无活跃端口转发"
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=txt)],
                    structuredContent={
                        "ok": True,
                        "forwards": fwds,
                        "ssh": srv.ssh_tunnel_manager.get_status(),
                    },
                )
            if act == "forward_start":
                if remote_port is None:
                    return srv._error_result("请指定远端端口 remote_port（如 6006 / 7860 / 8000 / 8188）")
                res = await asyncio.to_thread(
                    srv.ssh_tunnel_manager.start_forward,
                    remote_port=int(remote_port),
                    local_port=int(local_port) if local_port else None,
                    session=session,
                    account=account,
                    label=label,
                    force=force,
                )
                fwd = res["forward"]
                notice = f"已开启端口转发：{fwd['label']} ({fwd['local_url']} → {fwd['session']}:{fwd['remote_port']})"
                snap = await asyncio.to_thread(
                    srv._collect_snapshot,
                    notice,
                    False,
                    False,
                    account,
                    False,
                    prefer_cached_cloud=True,
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={"ok": True, **res, "snapshot": snap},
                )
            if act == "forward_stop":
                res = await asyncio.to_thread(
                    srv.ssh_tunnel_manager.stop_forward,
                    local_port=int(local_port) if local_port else None,
                    remote_port=int(remote_port) if remote_port else None,
                    session=session,
                )
                notice = f"已关闭 {len(res.get('removed') or [])} 条端口转发"
                snap = await asyncio.to_thread(
                    srv._collect_snapshot,
                    notice,
                    False,
                    False,
                    account,
                    False,
                    prefer_cached_cloud=True,
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={"ok": True, **res, "snapshot": snap},
                )
            if act == "forward_stop_all":
                res = await asyncio.to_thread(srv.ssh_tunnel_manager.stop_all)
                notice = "已关闭所有本地端口转发与 ControlMaster 隧道"
                snap = await asyncio.to_thread(
                    srv._collect_snapshot,
                    notice,
                    False,
                    False,
                    account,
                    False,
                    prefer_cached_cloud=True,
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={"ok": True, **res, "snapshot": snap},
                )
            return srv._error_result(f"不支持的 SSH 操作：{action}")
        except Exception as exc:
            return srv._error_result(f"SSH 操作失败：{exc}")

    # 15. colab_gpu_lease (Standalone multi-agent card sharding)
    @mcp.tool(
        name="colab_gpu_lease",
        title="Multi-Agent GPU Pool Leases",
        description="Coordinate shared GPU pool leases and 1-4 card sharding across parallel subagents.",
        meta=MODEL_AND_APP_META,
    )
    async def colab_gpu_lease(
        action: Literal["list", "acquire", "renew", "release", "claim_shard"] = "list",
        endpoint_or_name: str = "",
        owner: str = "",
        shard_index: int = 1,
        shard_total: int = 1,
        preferred_hardware: str = "",
        note: str = "",
        ttl_minutes: int = 120,
        force: bool = False,
        account: str = "",
    ) -> types.CallToolResult:
        act = (action or "list").strip().lower()
        try:
            acct_query = (account or "").strip()
            resolved_aid = (
                srv.resolve_account_id(srv.load_settings(), acct_query, strict=bool(acct_query))
                or ""
            )
            if act == "list":
                leases = srv.gpu_lease_manager.list_leases(
                    account_id=resolved_aid,
                    filter_by_account=bool(acct_query),
                )
                lines = [f"Active GPU Leases ({len(leases)}):"]
                for ep, l in leases.items():
                    lines.append(
                        f"- {l.get('session') or ep} ({l.get('hardware')}) -> owner={l.get('owner')} "
                        f"[{l.get('shard_index', 1)}/{l.get('shard_total', 1)}] rem={l.get('remaining_minutes')}m"
                    )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="\n".join(lines))],
                    structuredContent={"ok": True, "leases": leases},
                )
            if act == "acquire":
                ep = await asyncio.to_thread(
                    srv.engine.resolve_endpoint_id, endpoint_or_name, account=account
                )
                res = srv.gpu_lease_manager.acquire_lease(
                    ep or endpoint_or_name,
                    owner=owner,
                    session=endpoint_or_name,
                    account_id=resolved_aid,
                    runtime_name=srv.lookup_runtime_name(
                        ep or endpoint_or_name, account_id=resolved_aid or None
                    )
                    or "",
                    note=note,
                    ttl_minutes=ttl_minutes,
                    shard_index=shard_index,
                    shard_total=shard_total,
                    force=force,
                )
                lease = res["lease"]
                notice = f"已为 {lease['owner']} 锁定 GPU 租约：{lease['session']}（分片 {lease['shard_index']}/{lease['shard_total']}，TTL {lease['ttl_minutes']}m）"
                snap = await asyncio.to_thread(
                    srv._collect_snapshot, notice, False, False, account, False, prefer_cached_cloud=True
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={"ok": True, **res, "snapshot": snap},
                )
            if act == "renew":
                ep = await asyncio.to_thread(
                    srv.engine.resolve_endpoint_id, endpoint_or_name, account=account
                )
                res = srv.gpu_lease_manager.renew_lease(
                    ep or endpoint_or_name, owner=owner, ttl_minutes=ttl_minutes, note=note or None
                )
                notice = f"已续期 GPU 租约：{res['lease']['session']}（owner={owner}，+{ttl_minutes}m）"
                snap = await asyncio.to_thread(
                    srv._collect_snapshot, notice, False, False, account, False, prefer_cached_cloud=True
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={"ok": True, **res, "snapshot": snap},
                )
            if act == "release":
                ep = await asyncio.to_thread(
                    srv.engine.resolve_endpoint_id, endpoint_or_name, account=account
                )
                res = srv.gpu_lease_manager.release_lease(
                    ep or endpoint_or_name, owner=owner, force=force
                )
                notice = f"已释放 GPU 租约：{endpoint_or_name}"
                snap = await asyncio.to_thread(
                    srv._collect_snapshot, notice, False, False, account, False, prefer_cached_cloud=True
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={"ok": True, **res, "snapshot": snap},
                )
            if act == "claim_shard":
                cloud, _, viewed_aid = await asyncio.to_thread(
                    srv._collect_colab_cloud, False, account
                )
                want_cpu = (preferred_hardware or "").strip().upper() == "CPU"
                avail = [
                    {
                        "endpoint": a["endpoint"],
                        "name": a.get("name") or a["endpoint"],
                        "hardware": a.get("hardware") or "GPU",
                        "runtime_name": a.get("runtime_name") or "",
                        "account_id": viewed_aid or resolved_aid or "",
                    }
                    for a in (cloud.get("assignments") or [])
                    if want_cpu
                    or str(a.get("hardware") or "CPU").strip().upper() not in ("CPU", "NONE", "")
                ]
                res = srv.gpu_lease_manager.claim_shard(
                    owner=owner,
                    available_runtimes=avail,
                    shard_total=max(1, min(4, int(shard_total or 2))),
                    preferred_hardware=preferred_hardware,
                    account_id=viewed_aid or resolved_aid or "",
                    note=note,
                    ttl_minutes=ttl_minutes,
                )
                lease = res["lease"]
                notice = f"已为 {owner} 分配共享卡池分片 {lease['shard_index']}/{lease['shard_total']}：{lease['session']} ({lease['hardware']})"
                snap = await asyncio.to_thread(srv._collect_snapshot, notice, False, False, account)
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=notice)],
                    structuredContent={"ok": True, **res, "snapshot": snap},
                )
            return srv._error_result(f"不支持的 GPU 租约操作：{action}")
        except Exception as exc:
            return srv._error_result(f"GPU 租约操作失败：{exc}")

    exported = {
        "open_colabhub": open_colabhub,
        "colab_status": colab_status,
        "colab_runtime": colab_runtime,
        "colab_kernel": colab_kernel,
        "run_colab_code": run_colab_code,
        "run_colab_shell": run_colab_shell,
        "run_colab_notebook": run_colab_notebook,
        "install_colab_packages": install_colab_packages,
        "colab_job": colab_job,
        "colab_files": colab_files,
        "colab_drive": colab_drive,
        "colab_sniper": colab_sniper,
        "colab_watchdog": colab_watchdog,
        "colab_ssh": colab_ssh,
        "colab_gpu_lease": colab_gpu_lease,
    }
    for k, fn in exported.items():
        setattr(srv, k, fn)
    return exported
