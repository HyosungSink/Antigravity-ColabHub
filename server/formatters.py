"""Human-readable text summaries for ColabHub MCP tool results.

Defaults to compact 300-600 char text summaries for the LLM context window while full
structured snapshots remain inside MCP App `structuredContent` for dashboard rendering.
Pass `verbose=True` to expand renewal batches, eligible accelerators, and multi-account details.
"""

from __future__ import annotations

from typing import Any


def format_summary(snapshot: dict[str, Any], *, verbose: bool = False) -> str:
    cloud = snapshot["cloud"]
    lines: list[str] = ["ColabHub:"]
    if cloud["authenticated"]:
        email = cloud.get("email") or "已登录"
        acct_label = (cloud.get("account_label") or "").strip()
        acct_display = f"{acct_label} ({email})" if acct_label else email
        usage = cloud.get("usage")
        if usage:
            bal_val = usage.get("balance")
            bal_str = (
                f"{bal_val:.2f} CU"
                if isinstance(bal_val, (int, float)) and not isinstance(bal_val, bool)
                else "-- CU"
            )
            rate_val = usage.get("rate_hourly")
            rate_str = (
                f"{rate_val:.2f}/hr"
                if isinstance(rate_val, (int, float)) and not isinstance(rate_val, bool)
                else "0.00/hr"
            )
            est = (
                f" (~{usage['estimated_hours_remaining']}h)"
                if usage.get("estimated_hours_remaining") is not None
                else ""
            )
            lines.append(
                f"- {acct_display} | {bal_str} | {rate_str}{est} | Active: {usage.get('assignments_count', 0)}"
            )
        else:
            lines.append(f"- {acct_display}")

        assignments = cloud.get("assignments") or []
        if assignments:
            for a in assignments:
                label = f"{a['name']} " if a.get("name") else ""
                kstat = a.get("kernel_status", "ready")
                spec_bits: list[str] = []
                sp = a.get("specs") or {}
                if sp.get("gpu_name") and sp.get("gpu_vram_total_gb") is not None:
                    gpu_extra = []
                    if sp.get("gpu_util_pct") is not None:
                        gpu_extra.append(f"{sp['gpu_util_pct']}%")
                    if verbose and sp.get("gpu_temp_c") is not None:
                        gpu_extra.append(f"{sp['gpu_temp_c']}°C")
                    extra_s = f", {' '.join(gpu_extra)}" if gpu_extra else ""
                    spec_bits.append(
                        f"GPU {sp['gpu_name']} {sp.get('gpu_vram_used_gb', 0)}/{sp['gpu_vram_total_gb']}GB{extra_s}"
                    )
                if verbose and sp.get("ram_total_gb") is not None:
                    spec_bits.append(f"RAM {sp.get('ram_used_gb', 0)}/{sp['ram_total_gb']}GB")
                if verbose and (sp.get("location_label") or sp.get("zone") or sp.get("region")):
                    spec_bits.append(f"Region={sp.get('location_label') or sp.get('zone') or sp.get('region')}")
                if a.get("idle_countdown_minutes") is not None:
                    spec_bits.append(f"Idle={a['idle_countdown_minutes']}m/90m")
                dinfo = a.get("drive_info") or {}
                if dinfo.get("mounted") or a.get("drive_mounted"):
                    ro_s = " RO" if dinfo.get("read_only") else ""
                    spec_bits.append(f"Drive={dinfo.get('mount_path') or a.get('drive_mounted')}{ro_s}")
                spec_str = f" | {'; '.join(spec_bits)}" if spec_bits else ""
                lines.append(
                    f"  - {label}({a['hardware']}/{a['shape']} {kstat}{spec_str}): {a['endpoint']}"
                )
        else:
            lines.append("- Runtimes: none")

        if verbose:
            renewal = cloud.get("renewal") or {}
            if renewal.get("next_renewal_date"):
                lines.append(
                    f"- Next Grant: {renewal['next_renewal_date']} "
                    f"(in {renewal['days_until_renewal']}d; +{renewal.get('monthly_grant_units', 200)} CU)"
                )
            exp = renewal.get("next_expiring")
            if exp:
                lines.append(
                    f"- Expiring: {exp['units']:.2f} CU on {exp['expires_at']} "
                    f"(in {exp['days_until_expiry']}d; {exp.get('source', 'estimated')})"
                )
            if cloud.get("eligible_gpus") or cloud.get("eligible_tpus"):
                lines.append(
                    f"- Eligible: GPUs={cloud.get('eligible_gpus')}, TPUs={cloud.get('eligible_tpus')}"
                )

        if cloud.get("error"):
            lines.append(f"- Warning: {cloud['error']}")
    else:
        lines.append("- Not signed in (open ColabHub dashboard to sign in).")

    ka = snapshot.get("keepalive") or {}
    px = snapshot.get("proxy") or {}
    pub = snapshot.get("public_api") or {}
    drv = snapshot.get("drive_auth") or {}
    status_bits = [
        f"KeepAlive={'ON' if ka.get('enabled') else 'OFF'}",
        f"API={'v1beta' if pub.get('ready') else 'tunnel'}",
        f"DriveDFS={'ready' if drv.get('ready') else 'off'}",
        f"Proxy={px.get('effective_mode') or 'direct'}",
    ]
    lines.append("- " + " | ".join(status_bits))

    sn = snapshot.get("sniper") or {}
    if sn.get("running") or sn.get("acquired_runtime"):
        lines.append(f"- Sniper: {sn.get('status_text')} (attempts={sn.get('attempts', 0)})")
    wsn = snapshot.get("web_sniper") or {}
    if wsn.get("watching") or wsn.get("adopted_runtime"):
        lines.append(f"- WebSniper: {wsn.get('status_text')}")

    alerts = snapshot.get("alerts") or {}
    if (alerts.get("low_balance") or {}).get("active"):
        lines.append(f"- Alert: Low balance ({alerts['low_balance'].get('balance')} CU)")
    wd = snapshot.get("watchdog") or {}
    if wd.get("pending_shutdowns"):
        lines.append(f"- Alert: {len(wd['pending_shutdowns'])} pending 60s pre-shutdown warning(s)")

    accounts_info = snapshot.get("accounts") or {}
    items = accounts_info.get("items") or []
    if len(items) > 1:
        if verbose:
            lines.append(f"- Connected Accounts ({len(items)}):")
            for acc in items:
                tag = " [ACTIVE]" if acc.get("active") else ""
                lbl = f"{acc['label']} ({acc['email']})" if acc.get("label") else str(acc.get("email") or acc.get("id"))
                bal = (
                    f"{acc['balance']:.2f} CU"
                    if isinstance(acc.get("balance"), (int, float)) and not isinstance(acc.get("balance"), bool)
                    else "-- CU"
                )
                acc_rate = acc.get("rate_hourly")
                rate_s = (
                    f"{acc_rate:.2f}/hr"
                    if isinstance(acc_rate, (int, float)) and not isinstance(acc_rate, bool)
                    else "0.00/hr"
                )
                lines.append(
                    f"  - {lbl}{tag}: {bal} | {rate_s} | Active: {acc.get('assignments_count', 0)}"
                )
        else:
            other_cnt = int(accounts_info.get("other_active_count") or 0)
            other_note = f", {other_cnt} active on other accounts" if other_cnt > 0 else ""
            lines.append(f"- Accounts: {len(items)} connected{other_note}")

    if snapshot.get("notice"):
        lines.append(f"- Notice: {snapshot['notice']}")
    return "\n".join(lines)


def format_exec_summary(res: dict[str, Any]) -> str:
    status = "OK" if res.get("ok") else "ERROR"
    meta_flags = []
    if res.get("auto_created"):
        meta_flags.append("auto-created")
    if res.get("auto_stopped"):
        meta_flags.append("auto-stopped")
    flag_str = f" [{', '.join(meta_flags)}]" if meta_flags else ""

    lines = [
        f"ColabHub Direct Execution ({status}) | Session: {res.get('session')} "
        f"({res.get('hardware')} / {res.get('shape')}) | {res.get('elapsed_seconds')}s{flag_str}"
    ]
    if "exit_code" in res:
        lines.append(f"Exit Code: {res['exit_code']}")
    if res.get("stdout"):
        lines.append(f"\n--- stdout ---\n{res['stdout']}")
    if res.get("display"):
        lines.append(f"\n--- display ---\n{res['display']}")
    if res.get("stderr"):
        lines.append(f"\n--- stderr ---\n{res['stderr']}")
    if res.get("images"):
        lines.append("\n--- saved images ---")
        for img in res["images"]:
            lines.append(f"- {img}")
    if res.get("errors"):
        lines.append("\n--- error ---")
        for err in res["errors"]:
            tb = err.get("traceback")
            lines.append(tb if tb else f"{err.get('ename')}: {err.get('evalue')}")
    return "\n".join(lines)


def format_notebook_summary(res: dict[str, Any]) -> str:
    status = "OK" if res.get("ok") else "ERROR"
    lines = [
        f"ColabHub Notebook Execution ({status}) | {res.get('executed_cells')}/{res.get('total_code_cells')} code cells "
        f"| Session: {res.get('session')} ({res.get('hardware')}) | {res.get('elapsed_seconds')}s",
        f"Saved notebook with outputs: {res.get('saved_path')}",
    ]
    for c in res.get("cells") or []:
        c_status = "OK" if c["ok"] else "ERROR"
        title = f" ({c['title']})" if c.get("title") else ""
        lines.append(f"\n[Cell {c['cell_index']}{title}] {c_status}")
        if c.get("stdout"):
            lines.append(c["stdout"].rstrip())
        if c.get("display"):
            lines.append(c["display"].rstrip())
        if c.get("stderr"):
            lines.append(f"[stderr] {c['stderr'].rstrip()}")
        if c.get("images"):
            lines.append(f"[images] {', '.join(c['images'])}")
        if c.get("errors"):
            for err in c["errors"]:
                lines.append(err.get("traceback") or f"{err.get('ename')}: {err.get('evalue')}")
    return "\n".join(lines)
