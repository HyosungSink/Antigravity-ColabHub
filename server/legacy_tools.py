"""Optional backward-compatibility legacy MCP tool aliases (opt-in via COLABHUB_LEGACY_TOOLS=1).

By default, Antigravity-ColabHub v1.4.0 exposes 15 consolidated Agent tools (+ 9 App-Only tools)
to minimize LLM system-prompt token overhead. Set `COLABHUB_LEGACY_TOOLS=1` if external scripts
or older prompts still invoke pre-v1.4 tool names directly.
"""

from __future__ import annotations

from typing import Any, Literal, Optional

from mcp import types
from mcp.server.mcpserver import Context, MCPServer


def register_legacy_tools(mcp: MCPServer, srv: Any) -> list[str]:
    """Register pre-v1.4 tool aliases delegating to consolidated v1.4 handlers."""
    registered: list[str] = []
    meta = srv.MODEL_AND_APP_META

    @mcp.tool(name="get_colab_status", title="Get ColabHub Status (Legacy)", description="Legacy alias for colab_status(action='overview').", meta=meta)
    async def get_colab_status(
        refresh_pricing: bool = False,
        check_update: bool = False,
        account: str = "",
        all_accounts: bool = False,
    ) -> types.CallToolResult:
        return await srv.colab_status(
            action="overview",
            refresh_pricing=refresh_pricing,
            check_update=check_update,
            account=account,
            all_accounts=all_accounts,
        )

    @mcp.tool(name="colab_accounts_switch", title="Switch Colab Account (Legacy)", description="Legacy alias for colab_status(action='switch_account').", meta=meta)
    async def colab_accounts_switch(account: str = "") -> types.CallToolResult:
        return await srv.colab_status(action="switch_account", account=account)

    @mcp.tool(name="set_billing_day", title="Set Billing Day (Legacy)", description="Legacy alias for colab_status(action='set_billing').", meta=meta)
    async def set_billing_day(day_of_month: int, monthly_grant_units: int = 0, account: str = "") -> types.CallToolResult:
        return await srv.colab_status(
            action="set_billing",
            day_of_month=day_of_month,
            monthly_grant_units=monthly_grant_units,
            account=account,
        )

    @mcp.tool(name="colab_cu_ledger", title="Get CU Ledger (Legacy)", description="Legacy alias for colab_status(action='ledger').", meta=meta)
    async def colab_cu_ledger(days: int = 14, account: str = "") -> types.CallToolResult:
        return await srv.colab_status(action="ledger", days=days, account=account)

    @mcp.tool(name="create_colab_runtime", title="Create Runtime (Legacy)", description="Legacy alias for colab_runtime(action='create').", meta=meta)
    async def create_colab_runtime(
        accelerator: str = "CPU",
        name: str = "",
        high_mem: bool = False,
        init_kernel: bool = True,
        work_dir: str = "",
        packages: Optional[list[str]] = None,
        env: Optional[dict[str, str]] = None,
        startup_code: str = "",
        account: str = "",
        ctx: Optional[Context] = None,
    ) -> types.CallToolResult:
        return await srv.colab_runtime(
            action="create",
            accelerator=accelerator,
            name=name,
            high_mem=high_mem,
            init_kernel=init_kernel,
            work_dir=work_dir,
            packages=packages,
            env=env,
            startup_code=startup_code,
            account=account,
            ctx=ctx,
        )

    @mcp.tool(name="inspect_colab_runtime", title="Inspect Runtime (Legacy)", description="Legacy alias for colab_runtime(action='inspect').", meta=meta)
    async def inspect_colab_runtime(session: str = "", account: str = "") -> types.CallToolResult:
        return await srv.colab_runtime(action="inspect", session=session, account=account)

    @mcp.tool(name="stop_colab_runtime", title="Stop Runtime (Legacy)", description="Legacy alias for colab_runtime(action='stop').", meta=meta)
    async def stop_colab_runtime(
        endpoint_or_name: str,
        account: str = "",
        owner: str = "",
        force: bool = False,
    ) -> types.CallToolResult:
        return await srv.colab_runtime(
            action="stop",
            session=endpoint_or_name,
            account=account,
            owner=owner,
            force=force,
        )

    @mcp.tool(name="get_colab_web_url", title="Get Web URL (Legacy)", description="Legacy alias for colab_runtime(action='web_url').", meta=meta)
    async def get_colab_web_url(session: str = "", account: str = "") -> types.CallToolResult:
        return await srv.colab_runtime(action="web_url", session=session, account=account)

    @mcp.tool(name="colab_public_api", title="Public API (Legacy)", description="Legacy alias for colab_runtime(action='api_status'|'api_init'|'check_specs'|'set_backend'|'reset_quota_project').", meta=meta)
    async def colab_public_api(
        action: Literal["status", "init_quota_project", "check_specs", "set_backend", "reset_quota_project"] = "status",
        backend: Literal["auto", "public", "tunnel"] = "auto",
        project_id: str = "",
        account: str = "",
    ) -> types.CallToolResult:
        act_map = {
            "status": "api_status",
            "init_quota_project": "api_init",
            "check_specs": "check_specs",
            "set_backend": "set_backend",
            "reset_quota_project": "reset_quota_project",
        }
        return await srv.colab_runtime(
            action=act_map.get(action, "api_status"),
            backend=backend,
            project_id=project_id,
            account=account,
        )

    @mcp.tool(name="restart_colab_kernel", title="Restart Kernel (Legacy)", description="Legacy alias for colab_kernel(action='restart').", meta=meta)
    async def restart_colab_kernel(session: str = "", account: str = "", owner: str = "", force: bool = False) -> types.CallToolResult:
        return await srv.colab_kernel(action="restart", session=session, account=account, owner=owner, force=force)

    @mcp.tool(name="interrupt_colab_kernel", title="Interrupt Kernel (Legacy)", description="Legacy alias for colab_kernel(action='interrupt').", meta=meta)
    async def interrupt_colab_kernel(session: str = "", account: str = "", owner: str = "", force: bool = False) -> types.CallToolResult:
        return await srv.colab_kernel(action="interrupt", session=session, account=account, owner=owner, force=force)

    @mcp.tool(name="colab_runtime_keepalive", title="Keep-Alive (Legacy)", description="Legacy alias for colab_kernel(action='keepalive').", meta=meta)
    async def colab_runtime_keepalive(enabled: Optional[bool] = None, trigger: bool = True, account: str = "") -> types.CallToolResult:
        return await srv.colab_kernel(action="keepalive", enabled=enabled, trigger=trigger, account=account)

    @mcp.tool(name="colab_sniper_start", title="Start Sniper (Legacy)", description="Legacy alias for colab_sniper(mode='poll', action='start').", meta=meta)
    async def colab_sniper_start(
        accelerator: str,
        high_mem: bool = False,
        interval: int = 30,
        account: str = "",
        session_name: str = "",
        fallback_accelerators: str = "",
        min_vram_gb: float = 0.0,
        accounts: str = "",
        start_at: str = "",
        init_script: str = "",
    ) -> types.CallToolResult:
        return await srv.colab_sniper(
            mode="poll",
            action="start",
            accelerator=accelerator,
            high_mem=high_mem,
            interval=interval,
            account=account,
            session_name=session_name,
            fallback_accelerators=fallback_accelerators,
            min_vram_gb=min_vram_gb,
            accounts=accounts,
            start_at=start_at,
            init_script=init_script,
        )

    @mcp.tool(name="colab_sniper_status", title="Sniper Status (Legacy)", description="Legacy alias for colab_sniper(mode='poll', action='status').", meta=meta)
    async def colab_sniper_status() -> types.CallToolResult:
        return await srv.colab_sniper(mode="poll", action="status")

    @mcp.tool(name="colab_sniper_stop", title="Stop Sniper (Legacy)", description="Legacy alias for colab_sniper(mode='poll', action='stop').", meta=meta)
    async def colab_sniper_stop() -> types.CallToolResult:
        return await srv.colab_sniper(mode="poll", action="stop")

    @mcp.tool(name="colab_web_sniper", title="Web Sniper (Legacy)", description="Legacy alias for colab_sniper(mode='web', ...).", meta=meta)
    async def colab_web_sniper(
        action: Literal["status", "start", "stop", "adopt_now", "resume", "pair_extension"] = "status",
        accelerator: str = "A100",
        fallback_accelerators: str = "",
        high_mem: bool = False,
        min_vram_gb: float = 0.0,
        auto_reject_low_vram: bool = False,
        poll_interval: int = 8,
        extension_interval: int = 30,
        account: str = "",
        session_name: str = "",
        start_at: str = "",
        init_script: str = "",
        max_runtime_minutes: Optional[int] = None,
        idle_stop_minutes: Optional[int] = None,
        spending_cap_cu: Optional[float] = None,
        keep_paths: str = "",
        keep_dest_dir: str = "",
        keep_local_dir: str = "",
        auto_launch_chrome: bool = True,
    ) -> types.CallToolResult:
        return await srv.colab_sniper(
            mode="web",
            action=action,
            accelerator=accelerator,
            fallback_accelerators=fallback_accelerators,
            high_mem=high_mem,
            min_vram_gb=min_vram_gb,
            auto_reject_low_vram=auto_reject_low_vram,
            interval=extension_interval,
            poll_interval=poll_interval,
            account=account,
            session_name=session_name,
            start_at=start_at,
            init_script=init_script,
            max_runtime_minutes=max_runtime_minutes,
            idle_stop_minutes=idle_stop_minutes,
            spending_cap_cu=spending_cap_cu,
            keep_paths=keep_paths,
            keep_dest_dir=keep_dest_dir,
            keep_local_dir=keep_local_dir,
            auto_launch_chrome=auto_launch_chrome,
        )

    @mcp.tool(name="colab_job_start", title="Start Job (Legacy)", description="Legacy alias for colab_job(action='start').", meta=meta)
    async def colab_job_start(
        code: str = "",
        command: str = "",
        file_path: str = "",
        label: str = "",
        session: str = "",
        accelerator: str = "",
        high_mem: bool = False,
        auto_create: bool = True,
        auto_stop_on_complete: bool = False,
        account: str = "",
        owner: str = "",
        force: bool = False,
    ) -> types.CallToolResult:
        return await srv.colab_job(
            action="start",
            code=code,
            command=command,
            file_path=file_path,
            label=label,
            session=session,
            accelerator=accelerator,
            high_mem=high_mem,
            auto_create=auto_create,
            auto_stop_on_complete=auto_stop_on_complete,
            account=account,
            owner=owner,
            force=force,
        )

    @mcp.tool(name="colab_job_logs", title="Job Logs (Legacy)", description="Legacy alias for colab_job(action='logs').", meta=meta)
    async def colab_job_logs(job_id: str = "", tail_lines: int = 120, offset_bytes: int = 0, account: str = "") -> types.CallToolResult:
        return await srv.colab_job(action="logs", job_id=job_id, tail_lines=tail_lines, offset_bytes=offset_bytes, account=account)

    @mcp.tool(name="colab_job_stop", title="Stop Job (Legacy)", description="Legacy alias for colab_job(action='stop').", meta=meta)
    async def colab_job_stop(job_id: str, account: str = "", owner: str = "", force: bool = False) -> types.CallToolResult:
        return await srv.colab_job(action="stop", job_id=job_id, account=account, owner=owner, force=force)

    @mcp.tool(name="colab_ssh_config", title="SSH Config (Legacy)", description="Legacy alias for colab_ssh(action='config').", meta=meta)
    async def colab_ssh_config(session: str = "", account: str = "", identity: str = "", write_ssh_config: bool = False, force: bool = False) -> types.CallToolResult:
        return await srv.colab_ssh(action="config", session=session, account=account, identity=identity, write_ssh_config=write_ssh_config, force=force)

    @mcp.tool(name="colab_port_forward", title="Port Forward (Legacy)", description="Legacy alias for colab_ssh(action='forward_*').", meta=meta)
    async def colab_port_forward(
        action: Literal["list", "start", "stop", "stop_all"] = "list",
        remote_port: Optional[int] = None,
        local_port: Optional[int] = None,
        session: str = "",
        account: str = "",
        label: str = "",
        force: bool = False,
    ) -> types.CallToolResult:
        return await srv.colab_ssh(
            action=f"forward_{action}",
            remote_port=remote_port,
            local_port=local_port,
            session=session,
            account=account,
            label=label,
            force=force,
        )

    @mcp.tool(name="colab_list_files", title="List Files (Legacy)", description="Legacy alias for colab_files(action='list').", meta=meta)
    async def colab_list_files(path: str = "/content", session: str = "", account: str = "") -> types.CallToolResult:
        return await srv.colab_files(action="list", path=path, session=session, account=account)

    @mcp.tool(name="colab_upload_file", title="Upload File (Legacy)", description="Legacy alias for colab_files(action='upload').", meta=meta)
    async def colab_upload_file(
        local_path: str,
        remote_path: str = "",
        session: str = "",
        account: str = "",
        use_rsync: Optional[bool] = None,
        owner: str = "",
        force: bool = False,
    ) -> types.CallToolResult:
        return await srv.colab_files(
            action="upload",
            local_path=local_path,
            remote_path=remote_path,
            session=session,
            account=account,
            use_rsync=use_rsync,
            owner=owner,
            force=force,
        )

    @mcp.tool(name="colab_download_file", title="Download File (Legacy)", description="Legacy alias for colab_files(action='download').", meta=meta)
    async def colab_download_file(remote_path: str, local_path: str = "", session: str = "", account: str = "", use_rsync: Optional[bool] = None) -> types.CallToolResult:
        return await srv.colab_files(action="download", remote_path=remote_path, local_path=local_path, session=session, account=account, use_rsync=use_rsync)

    @mcp.tool(name="colab_delete_file", title="Delete File (Legacy)", description="Legacy alias for colab_files(action='delete').", meta=meta)
    async def colab_delete_file(remote_path: str, session: str = "", account: str = "", owner: str = "", force: bool = False) -> types.CallToolResult:
        return await srv.colab_files(action="delete", remote_path=remote_path, session=session, account=account, owner=owner, force=force)

    @mcp.tool(name="mount_colab_drive", title="Mount Drive (Legacy)", description="Legacy alias for colab_drive.", meta=meta)
    async def mount_colab_drive(
        action: Literal["start", "mount", "unmount", "confirm", "status", "cancel", "heal"] = "start",
        session: str = "",
        job_id: str = "",
        mount_path: str = "/content/drive",
        account: str = "",
        mode: Literal["auto", "dfs", "official"] = "auto",
        read_only: Optional[bool] = None,
        drive_account: str = "",
        purge_state: bool = False,
    ) -> types.CallToolResult:
        act = "mount" if action == "start" else action
        return await srv.colab_drive(
            action=act,
            session=session,
            job_id=job_id,
            mount_path=mount_path,
            account=account,
            mode=mode,
            read_only=read_only,
            drive_account=drive_account,
            purge_state=purge_state,
        )

    @mcp.tool(name="colab_daemon", title="Manage Daemon (Legacy)", description="Legacy alias for colab_watchdog daemon actions.", meta=meta)
    async def colab_daemon(
        action: Literal["status", "start", "stop", "reload"] = "status",
        interval_seconds: int = 240,
    ) -> types.CallToolResult:
        act_map = {
            "status": "daemon_status",
            "start": "daemon_start",
            "stop": "daemon_stop",
            "reload": "reload",
        }
        return await srv.colab_watchdog(action=act_map.get(action, "daemon_status"), interval_seconds=interval_seconds)

    registered.extend(
        [
            "get_colab_status",
            "colab_accounts_switch",
            "set_billing_day",
            "colab_cu_ledger",
            "create_colab_runtime",
            "inspect_colab_runtime",
            "stop_colab_runtime",
            "get_colab_web_url",
            "colab_public_api",
            "restart_colab_kernel",
            "interrupt_colab_kernel",
            "colab_runtime_keepalive",
            "colab_sniper_start",
            "colab_sniper_status",
            "colab_sniper_stop",
            "colab_web_sniper",
            "colab_job_start",
            "colab_job_logs",
            "colab_job_stop",
            "colab_ssh_config",
            "colab_port_forward",
            "colab_list_files",
            "colab_upload_file",
            "colab_download_file",
            "colab_delete_file",
            "mount_colab_drive",
            "colab_daemon",
        ]
    )
    return registered
