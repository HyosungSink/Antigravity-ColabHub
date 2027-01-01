"""Human-readable text summaries for ColabHub MCP tool results."""

from __future__ import annotations

from typing import Any


def format_summary(snapshot: dict[str, Any]) -> str:
    cloud = snapshot["cloud"]
    lines: list[str] = ["Antigravity-ColabHub Status:"]
    if cloud["authenticated"]:
        email = cloud.get("email") or "已登录"
        acct_label = (cloud.get("account_label") or "").strip()
        acct_display = f"{acct_label} ({email})" if acct_label else email
        lines.append(f"- Google Account: {acct_display}")
        usage = cloud.get("usage")
        if usage:
            est = (
                f" (~{usage['estimated_hours_remaining']}h remaining)"
                if usage.get("estimated_hours_remaining") is not None
                else ""
            )
            lines.append(
                f"- Compute Units: {usage['balance']:.2f} CU | Rate: {usage['rate_hourly']:.2f}/hr{est} | Active: {usage['assignments_count']}"
            )
        renewal = cloud.get("renewal") or {}
        if renewal.get("next_renewal_date"):
            lines.append(
                f"- Next Monthly Grant: {renewal['next_renewal_date']} "
                f"(in {renewal['days_until_renewal']} days; +{renewal.get('monthly_grant_units', 200)} CU)"
            )
        exp = renewal.get("next_expiring")
        if exp:
            lines.append(
                f"- Soonest Expiring Units: {exp['units']:.2f} CU on {exp['expires_at']} "
                f"(in {exp['days_until_expiry']} days; {exp.get('source', 'estimated')})"
            )
        if cloud.get("eligible_gpus") or cloud.get("eligible_tpus"):
            lines.append(
                f"- Eligible Accelerators: GPUs={cloud.get('eligible_gpus')}, TPUs={cloud.get('eligible_tpus')}"
            )
        assignments = cloud.get("assignments") or []
        if assignments:
            for a in assignments:
                label = f"{a['name']} " if a.get("name") else ""
                kstat = a.get("kernel_status", "ready")
                spec_bits: list[str] = []
                sp = a.get("specs") or {}
                if sp.get("location_label") or sp.get("zone") or sp.get("region"):
                    spec_bits.append(f"Region={sp.get('location_label') or sp.get('zone') or sp.get('region')}")
                if sp.get("gpu_name") and sp.get("gpu_vram_total_gb") is not None:
                    gpu_extra = []
                    if sp.get("gpu_util_pct") is not None:
                        gpu_extra.append(f"{sp['gpu_util_pct']}%")
                    if sp.get("gpu_temp_c") is not None:
                        gpu_extra.append(f"{sp['gpu_temp_c']}°C")
                    extra_s = f", {' '.join(gpu_extra)}" if gpu_extra else ""
                    spec_bits.append(
                        f"GPU={sp['gpu_name']} ({sp.get('gpu_vram_used_gb', 0)}/{sp['gpu_vram_total_gb']} GB{extra_s})"
                    )
                if sp.get("ram_total_gb") is not None:
                    spec_bits.append(f"RAM={sp.get('ram_used_gb', 0)}/{sp['ram_total_gb']} GB")
                if a.get("idle_countdown_minutes") is not None:
                    spec_bits.append(f"IdleCountdown={a['idle_countdown_minutes']}m/90m")
                spec_str = f" | {'; '.join(spec_bits)}" if spec_bits else ""
                lines.append(
                    f"  - Runtime {label}({a['hardware']} / {a['shape']} | kernel={kstat}{spec_str}): {a['endpoint']}"
                )
        else:
            lines.append("- Cloud Runtimes: None active")
        if cloud.get("error"):
            lines.append(f"- Cloud Warning: {cloud['error']}")
    else:
        lines.append("- Google Account: Not signed in yet (open ColabHub panel to sign in via official OAuth).")

    ka = snapshot.get("keepalive") or {}
    if ka:
        lines.append(
            f"- 4-Min Background Keep-Alive: {'ON' if ka.get('enabled') else 'OFF'} "
            f"(runs={ka.get('runs', 0)}, last_ok={ka.get('last_ok_at') or 'n/a'})"
        )

    sn = snapshot.get("sniper") or {}
    if sn.get("running") or sn.get("acquired_runtime"):
        lines.append(f"- GPU Sniper Queue: {sn.get('status_text')} (attempts={sn.get('attempts', 0)})")

    px = snapshot.get("proxy") or {}
    if px:
        lines.append(
            f"- Proxy Routing: {px.get('effective_mode')} ({px.get('effective_display_url') or 'direct'})"
        )

    accounts_info = snapshot.get("accounts") or {}
    items = accounts_info.get("items") or []
    if len(items) > 1:
        lines.append(f"- Connected Accounts ({len(items)}):")
        for acc in items:
            tag = " [ACTIVE]" if acc.get("active") else ""
            lbl = f"{acc['label']} ({acc['email']})" if acc.get("label") else str(acc.get("email") or acc.get("id"))
            bal = f"{acc['balance']:.2f} CU" if isinstance(acc.get("balance"), (int, float)) else "-- CU"
            lines.append(
                f"  - {lbl}{tag}: {bal} | Rate: {acc.get('rate_hourly', 0.0):.2f}/hr | Active: {acc.get('assignments_count', 0)}"
            )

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
