"""Antigravity-ColabHub MCP Server — unified official MCP App, direct execution engine, 4-min keep-alive, GPU sniper, no-TUN proxy & hot updater."""

from __future__ import annotations

import argparse
import asyncio
import base64
import logging
import os
import signal
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional

from mcp import types
from mcp.server.mcpserver import Context, MCPServer

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from alerts import evaluate_alerts, mark_endpoint_active  # noqa: E402
from auth_adapter import (  # noqa: E402
    begin_oauth_flow,
    complete_oauth_flow,
    create_colab_client,
    fetch_raw_ccu_info,
    format_network_error,
    get_user_email,
    invalidate_session_pool,
    list_assignments_with_retry,
    load_credentials_for_account,
    load_credentials_silent,
    open_state_store,
    rename_account,
    shape_display_label,
    sign_out,
    switch_account,
)
from colab_engine import (  # noqa: E402
    ColabEngine,
    build_colab_web_url,
    hardware_label,
)
from console_jobs import ConsoleJob, ConsoleJobManager  # noqa: E402
from cu_ledger import CuLedgerManager  # noqa: E402
from daemon import (  # noqa: E402
    acquire_mcp_server_lock,
    get_daemon_status,
    release_mcp_server_lock,
    start_detached_daemon,
    stop_detached_daemon,
    trigger_supervisor_hot_reload,
)
from detached_jobs import DetachedJobManager  # noqa: E402
from drive_creds import (  # noqa: E402
    begin_drive_oauth_flow,
    complete_drive_oauth_flow,
    get_drive_auth_summary,
    remove_drive_account,
    set_account_drive_defaults,
)
from drive_mount import DEFAULT_MOUNT_PATH, DriveMountManager  # noqa: E402
from formatters import (  # noqa: E402
    format_exec_summary,
    format_notebook_summary,
    format_summary,
)
from gpu_leases import GpuLeaseManager  # noqa: E402
from keepalive import KeepAliveManager  # noqa: E402
from pricing import (  # noqa: E402
    build_merged_catalog,
    load_pricing_catalog,
    observe_live_rate,
)
from proxy_detect import DEFAULT_VERIFY_URL, detect_local_proxies  # noqa: E402
from proxy_tunnel import (  # noqa: E402
    DEFAULT_PROXY_BYPASS,
    clear_proxy_circuit_breakers,
    inspect_proxy_state,
    invalidate_system_proxy_cache,
    is_valid_proxy_bypass,
    is_valid_proxy_url,
    mask_proxy_url,
    normalize_proxy_bypass,
    normalize_proxy_fallback_list,
    normalize_proxy_url,
    probe_proxy_connectivity,
    resolve_effective_proxy,
    sync_process_proxy_env,
)
from public_api import clear_specs_mem_cache  # noqa: E402
from quota_project import (  # noqa: E402
    QuotaProjectError,
    ensure_quota_project,
    get_cached_quota_project,
    get_quota_project_status,
    invalidate_quota_project,
)
from secrets_vault import (  # noqa: E402
    SecretScrubbingFilter,
    delete_secret,
    get_vault_status,
    scrub_secrets,
    set_secret,
    toggle_secret,
    warm_secrets_cache,
)
from renewal import (  # noqa: E402
    compute_expiring_info,
    compute_renewal_info,
    update_balance_tracking,
)
from runtime_manager import (  # noqa: E402
    fetch_jupyter_telemetry,
    parse_colab_resources_to_specs,
)
from settings import (  # noqa: E402
    ALLOWED_API_BACKENDS,
    ALLOWED_POLL_INTERVALS,
    ALLOWED_UI_LOCALES,
    MAX_CONSOLE_HISTORY_LIMIT,
    MAX_COST_LIMIT_CU,
    MAX_IDLE_ALERT_MINUTES,
    MAX_LOW_BALANCE_THRESHOLD,
    MAX_MONTHLY_GRANT_UNITS,
    MIN_CONSOLE_HISTORY_LIMIT,
    MIN_MONTHLY_GRANT_UNITS,
    PLUGIN_ROOT,
    append_console_history,
    collect_preferences,
    collect_proxy_config,
    get_account_settings,
    get_active_account_id,
    get_console_history,
    get_data_dir,
    get_mutable_account_bucket,
    list_registered_accounts,
    load_settings,
    lookup_runtime_name,
    normalize_hhmm,
    resolve_account_id,
    save_settings,
    set_data_dir,
    update_settings,
    validate_pricing_url,
)
from sniper import SniperQueueManager  # noqa: E402
from sniper_heatmap import get_heatmap_summary  # noqa: E402
from sniper_logs import (  # noqa: E402
    backfill_from_hub_log,
    export_sniper_logs,
    get_sniper_log_summary,
    query_sniper_logs,
)
from ssh_tunnel import SshTunnelManager  # noqa: E402
from terminal_pty import TerminalPtyManager  # noqa: E402
from updater import (  # noqa: E402
    check_and_notify_on_startup,
    check_for_updates,
    install_update,
)
from watchdog import (  # noqa: E402
    WatchdogManager,
    normalize_keep_dest_dir,
    normalize_keep_paths,
)
from web_sniper_bridge import WebSniperManager  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s [colabhub] %(levelname)s %(message)s",
)
_scrub_filter = SecretScrubbingFilter()
for _h in logging.getLogger().handlers:
    _h.addFilter(_scrub_filter)
logger = logging.getLogger("colabhub")

DEFAULT_HTML_PATH = PLUGIN_ROOT / "ui" / "dist" / "dashboard.html"
APP_URI = "ui://colabhub/dashboard.html"

mcp = MCPServer("colabhub")

engine = ColabEngine(
    get_credentials=load_credentials_silent,
    get_data_dir=get_data_dir,
    load_settings=load_settings,
    save_settings=save_settings,
    get_credentials_for_account=load_credentials_for_account,
)

drive_mount_manager = DriveMountManager(
    engine=engine,
    get_credentials_for_account_fn=load_credentials_for_account,
    get_user_email_fn=get_user_email,
    on_mounted=lambda ep, _mp: mark_endpoint_active(ep),
)

keepalive_manager = KeepAliveManager()
detached_job_manager = DetachedJobManager(engine=engine)
gpu_lease_manager = GpuLeaseManager()
engine._gpu_lease_manager = gpu_lease_manager  # type: ignore[attr-defined]
watchdog_manager = WatchdogManager(engine=engine, lease_manager=gpu_lease_manager)
ssh_tunnel_manager = SshTunnelManager(engine=engine)
engine.set_ssh_tunnel_manager(ssh_tunnel_manager)
drive_mount_manager.set_ssh_tunnel_manager(ssh_tunnel_manager)
terminal_pty_manager = TerminalPtyManager(engine=engine, ssh_mgr=ssh_tunnel_manager)
ledger_manager = CuLedgerManager()

OTHER_ACCOUNTS_CACHE_TTL_SEC = 45.0
_other_accounts_cache_lock = threading.Lock()
_other_accounts_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def _invalidate_accounts_cache(account_id: Optional[str] = None) -> None:
    with _other_accounts_cache_lock:
        if account_id:
            _other_accounts_cache.pop(account_id, None)
        else:
            _other_accounts_cache.clear()


def _background_cost_breaker_hook(account_id: str, creds: Any, assignments: list[Any]) -> dict[str, Any]:
    """Enforce Spending Cap / Balance Floor / Deadlines / Quiet Hours during background sweeps."""
    try:
        usage_dict: dict[str, Any] = {}
        total_rate: Optional[float] = None
        try:
            sess, _client = create_colab_client(creds, account_id=account_id)
            raw_ccu = fetch_raw_ccu_info(
                sess, timeout=6.0, creds=creds, account_id=account_id, max_retries=1, total_budget=8.0
            )
            usage_dict = {
                "balance": raw_ccu.get("currentBalance"),
                "rate_hourly": raw_ccu.get("consumptionRateHourly"),
            }
            if isinstance(raw_ccu.get("consumptionRateHourly"), (int, float)):
                total_rate = float(raw_ccu.get("consumptionRateHourly"))
        except Exception as ccu_exc:
            logger.debug("Background CCU fetch failed for %s (continuing watchdog/ledger): %s", account_id, ccu_exc)

        # Weight per-VM hourly rates by hardware catalog instead of flat-splitting onto CPU VMs
        base_cat, _ = load_pricing_catalog(force_remote=False)
        models = base_cat.get("models") or {}
        weights: list[float] = []
        hw_labels: list[str] = []
        shapes: list[str] = []
        for a in assignments:
            hw = hardware_label(a.accelerator.value)
            sh = shape_display_label(a.machine_shape)
            hw_labels.append(hw)
            shapes.append(sh)
            m = models.get(hw) or {}
            r = m.get("rate_high_mem") if (sh == "High-RAM" and m.get("rate_high_mem") is not None) else m.get("rate_standard")
            weights.append(float(r) if isinstance(r, (int, float)) and float(r) > 0 else (0.07 if hw == "CPU" else 1.0))
        sum_w = sum(weights) or 1.0

        items = []
        for idx, a in enumerate(assignments):
            telem = keepalive_manager.get_cached_telemetry(a.endpoint) or {}
            specs = _merge_live_telemetry_into_specs(
                engine.get_cached_specs(a.endpoint, account_id=account_id), telem
            )
            rate_hr = round(total_rate * (weights[idx] / sum_w), 3) if total_rate is not None else weights[idx]
            items.append(
                {
                    "endpoint": a.endpoint,
                    "name": a.endpoint,
                    "hardware": hw_labels[idx],
                    "shape": shapes[idx],
                    "rate_hourly": rate_hr,
                    "kernel_status": telem.get("kernel_status"),
                    "specs": specs,
                }
            )
        acct_live_eps = {
            str(getattr(a, "endpoint", "") or "")
            for a in (assignments or [])
            if getattr(a, "endpoint", None)
        }
        try:
            detached_job_manager.check_running_jobs(
                active_endpoints=acct_live_eps,
                account=account_id,
            )
        except Exception as job_exc:
            logger.debug("Background detached job check skipped for %s: %s", account_id, job_exc)

        active_job_eps = {
            str(j.get("endpoint") or "")
            for j in detached_job_manager.list_jobs(account=account_id, limit=20)
            if j.get("status") == "running"
        }
        ledger_manager.record_heartbeat(
            items, usage_dict or None, account_id=account_id, active_job_endpoints=active_job_eps
        )
        res = watchdog_manager.evaluate_cost_breakers(
            items, usage_dict or None, account_id=account_id
        )
        for trig in res.get("triggered") or []:
            if trig.get("stopped"):
                ep = str(trig.get("endpoint") or "")
                terminal_pty_manager.close_for_endpoint(ep)
                ssh_tunnel_manager.stop_endpoint(ep)
                drive_mount_manager.clear_endpoint(ep)
                web_sniper_manager.clear_endpoint(ep)
                gpu_lease_manager.clear_endpoint(ep)
                ledger_manager.close_runtime(
                    ep, stop_reason="cost_breaker", balance_val=usage_dict.get("balance")
                )
                _invalidate_accounts_cache(account_id)
        urgent = bool(watchdog_manager.has_urgent_pending())
        return {"urgent": urgent, "urgent_pending": urgent}
    except Exception as exc:
        logger.debug("Background cost breaker sweep skipped for %s: %s", account_id, exc)
        return {"urgent": False, "urgent_pending": False}


def _post_keepalive_maintenance() -> None:
    try:
        drive_mount_manager.refresh_expiring_shims(include_dfs_ssh=True, reload_from_disk=True)
    except Exception as exc:
        logger.debug("Post-keepalive DriveFS maintenance warning: %s", exc)
    try:
        ssh_tunnel_manager.restore_from_disk(reestablish=True, sync=False)
    except Exception as exc:
        logger.debug("Post-keepalive SSH forward maintenance warning: %s", exc)


def _ensure_background_daemon_for_sniper() -> None:
    """Start standalone detached daemon when a headless sniper starts so closing Antigravity never interrupts sniping."""
    if os.environ.get("COLABHUB_DISABLE_AUTO_DAEMON") == "1":
        return
    try:
        st = get_daemon_status()
        if not st.get("running"):
            start_detached_daemon()
    except Exception as exc:
        logger.debug("Auto-starting standalone daemon for sniper skipped: %s", exc)


keepalive_manager.set_cost_breaker_hook(_background_cost_breaker_hook)
keepalive_manager.set_post_sweep_hook(_post_keepalive_maintenance)

sniper_manager = SniperQueueManager(
    engine=engine,
    on_acquired=lambda _acq: _invalidate_accounts_cache(),
    detached_jobs=detached_job_manager,
    watchdog_manager=watchdog_manager,
    drive_mount_manager=drive_mount_manager,
    use_process_lock=True,
    ensure_daemon_fn=_ensure_background_daemon_for_sniper,
)

web_sniper_manager = WebSniperManager(
    engine=engine,
    watchdog_manager=watchdog_manager,
    detached_jobs=detached_job_manager,
    drive_mount_manager=drive_mount_manager,
    on_acquired=lambda _acq: _invalidate_accounts_cache(),
    open_url_fn=None,
    auto_start_bridge=False,
)


def _handle_auto_stopped_endpoint(endpoint: str, account: str = "") -> None:
    ep = (endpoint or "").strip()
    if not ep:
        return
    terminal_pty_manager.close_for_endpoint(ep)
    watchdog_manager.clear_endpoint(ep)
    ssh_tunnel_manager.stop_endpoint(ep)
    drive_mount_manager.clear_endpoint(ep)
    web_sniper_manager.clear_endpoint(ep)
    gpu_lease_manager.clear_endpoint(ep)
    ledger_manager.close_runtime(ep, stop_reason="auto_stop")
    _invalidate_accounts_cache(account or None)


def _check_lease_for_session(
    session_or_ep: str = "",
    *,
    account: str = "",
    owner: str = "",
    force: bool = False,
    action_label: str = "操作实例",
) -> str:
    """Resolve target endpoint (even when session is empty) and enforce multi-agent GPU lease lock."""
    target = (session_or_ep or "").strip()
    ep = ""
    if target:
        ep = engine.resolve_endpoint_id(target, account=account) or target
    else:
        try:
            s, _ = engine.resolve_or_create_session(session="", auto_create=False, account=account)
            ep = str(getattr(s, "endpoint", "") or "")
        except Exception:
            ep = ""
    if ep:
        gpu_lease_manager.check_mutation_allowed(
            ep,
            caller_owner=owner,
            force=force,
            action_label=action_label,
        )
    return ep


engine._on_auto_stop = _handle_auto_stopped_endpoint  # type: ignore[attr-defined]


def _record_console_history(
    code: str,
    res: dict[str, Any],
    fallback_session: str = "",
    fallback_hw: str = "CPU",
    account: str = "",
) -> None:
    if res.get("endpoint"):
        mark_endpoint_active(str(res["endpoint"]), account_id=account or None)
    preview_bits = [
        str(res.get("stdout") or "").strip(),
        str(res.get("display") or "").strip(),
        str(res.get("stderr") or "").strip(),
    ]
    if res.get("errors"):
        first_err = res["errors"][0]
        preview_bits.append(f"{first_err.get('ename')}: {first_err.get('evalue')}")
    preview_text = scrub_secrets(" | ".join(b for b in preview_bits if b))[:300]
    append_console_history(
        {
            "id": uuid.uuid4().hex[:10],
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "code": code,
            "session": res.get("session") or fallback_session,
            "hardware": res.get("hardware") or fallback_hw or "CPU",
            "ok": bool(res.get("ok")),
            "elapsed_seconds": res.get("elapsed_seconds"),
            "output_preview": preview_text,
            "account": account,
        }
    )


def _on_console_job_finished(job: ConsoleJob) -> None:
    res = job.final_result or {
        "ok": job.status == "done",
        "session": job.session,
        "endpoint": job.endpoint,
        "hardware": job.hardware,
        "stdout": job.stdout,
        "stderr": job.stderr,
        "display": job.display,
        "errors": job.errors,
        "elapsed_seconds": round(
            max(0.0, (job.finished_at or job.started_at) - job.started_at), 2
        ),
    }
    _record_console_history(
        code=job.code,
        res=res,
        fallback_session=job.session,
        fallback_hw=job.hardware,
        account=job.account,
    )


job_manager = ConsoleJobManager(engine=engine, on_finished=_on_console_job_finished)

PANE_META = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "ColabHub", "hideFloatingComposer": True},
            {"type": "global", "title": "ColabHub"},
        ]
    },
}

MODEL_AND_APP_META = {"ui": {"visibility": ["model", "app"]}}
APP_ONLY_META = {"ui": {"visibility": ["app"]}}


async def _report_progress(
    ctx: Optional[Context],
    progress: float,
    total: Optional[float] = None,
    message: Optional[str] = None,
) -> None:
    if ctx is None:
        return
    try:
        await ctx.report_progress(progress=progress, total=total, message=message)
    except Exception:
        pass


def _fetch_single_account_brief(
    acct: dict[str, Any], force_refresh: bool = False
) -> dict[str, Any]:
    aid = acct["id"]
    now = time.monotonic()
    if not force_refresh:
        with _other_accounts_cache_lock:
            cached = _other_accounts_cache.get(aid)
            if cached and (now - cached[0]) < OTHER_ACCOUNTS_CACHE_TTL_SEC:
                return {**acct, **cached[1]}

    creds, err, _ = load_credentials_for_account(account=aid)
    if creds is None:
        summary = {
            "authenticated": False,
            "balance": None,
            "rate_hourly": 0.0,
            "assignments_count": 0,
            "error": err or "未授权",
        }
    else:
        try:
            sess, _ = create_colab_client(creds, account_id=aid)
            raw = fetch_raw_ccu_info(
                sess,
                timeout=6.0,
                creds=creds,
                account_id=aid,
                max_retries=2,
                total_budget=10.0,
            )
            summary = {
                "authenticated": True,
                "balance": round(float(raw.get("currentBalance", 0.0)), 2),
                "rate_hourly": round(float(raw.get("consumptionRateHourly", 0.0)), 2),
                "assignments_count": int(raw.get("assignmentsCount", 0)),
                "error": None,
            }
        except Exception as exc:
            summary = {
                "authenticated": True,
                "balance": None,
                "rate_hourly": 0.0,
                "assignments_count": 0,
                "error": format_network_error(exc),
            }

    with _other_accounts_cache_lock:
        _other_accounts_cache[aid] = (now, summary)
    return {**acct, **summary}


def _collect_accounts_overview(
    settings: dict[str, Any],
    viewed_account_id: Optional[str],
    viewed_cloud: dict[str, Any],
    force_all: bool = False,
) -> dict[str, Any]:
    registered = list_registered_accounts(settings)
    active_id = get_active_account_id(settings) or viewed_account_id
    if not registered:
        return {
            "active_id": active_id,
            "count": 0,
            "total_balance": 0.0,
            "items": [],
            "other_active_count": 0,
            "other_rate_hourly": 0.0,
            "other_burning_accounts": [],
        }

    viewed_usage = viewed_cloud.get("usage") or {}
    others = [a for a in registered if a["id"] != viewed_account_id]

    other_results: dict[str, dict[str, Any]] = {}
    if len(others) == 1:
        item = _fetch_single_account_brief(others[0], force_refresh=force_all)
        other_results[item["id"]] = item
    elif len(others) > 1:
        pool = ThreadPoolExecutor(max_workers=min(4, len(others)))
        try:
            futs = [pool.submit(_fetch_single_account_brief, a, force_all) for a in others]
            deadline = time.monotonic() + 10.0
            for fut in futs:
                try:
                    rem = max(0.1, deadline - time.monotonic())
                    item = fut.result(timeout=rem)
                    other_results[item["id"]] = item
                except Exception:
                    pass
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    items: list[dict[str, Any]] = []
    other_active_count = 0
    other_rate_hourly = 0.0
    other_burning: list[dict[str, Any]] = []
    total_balance = 0.0

    for acct in registered:
        aid = acct["id"]
        if aid == viewed_account_id:
            bal = viewed_usage.get("balance")
            rate = float(viewed_usage.get("rate_hourly") or 0.0)
            cnt = int(
                viewed_usage.get("assignments_count")
                if viewed_usage.get("assignments_count") is not None
                else len(viewed_cloud.get("assignments") or [])
            )
            entry = {
                **acct,
                "active": aid == active_id,
                "authenticated": bool(viewed_cloud.get("authenticated")),
                "balance": bal,
                "rate_hourly": round(rate, 2),
                "assignments_count": cnt,
                "error": viewed_cloud.get("error"),
            }
            with _other_accounts_cache_lock:
                _other_accounts_cache[aid] = (
                    time.monotonic(),
                    {
                        "authenticated": entry["authenticated"],
                        "balance": entry["balance"],
                        "rate_hourly": entry["rate_hourly"],
                        "assignments_count": entry["assignments_count"],
                        "error": entry["error"],
                    },
                )
        else:
            entry = other_results.get(
                aid,
                {
                    **acct,
                    "active": aid == active_id,
                    "authenticated": True,
                    "balance": None,
                    "rate_hourly": 0.0,
                    "assignments_count": 0,
                    "error": None,
                },
            )
            entry["active"] = aid == active_id
            cnt = int(entry.get("assignments_count") or 0)
            rate = float(entry.get("rate_hourly") or 0.0)
            if cnt > 0 or rate > 0:
                other_active_count += max(cnt, 1 if rate > 0 else 0)
                other_rate_hourly += rate
                other_burning.append(
                    {
                        "id": aid,
                        "email": entry["email"],
                        "label": entry.get("label") or "",
                        "assignments_count": cnt,
                        "rate_hourly": round(rate, 2),
                    }
                )
        if isinstance(entry.get("balance"), (int, float)):
            total_balance += float(entry["balance"])
        items.append(entry)

    return {
        "active_id": active_id,
        "count": len(items),
        "total_balance": round(total_balance, 2),
        "items": items,
        "other_active_count": other_active_count,
        "other_rate_hourly": round(other_rate_hourly, 2),
        "other_burning_accounts": other_burning,
    }


def _merge_live_telemetry_into_specs(
    cached_specs: Optional[dict[str, Any]], telemetry: dict[str, Any]
) -> Optional[dict[str, Any]]:
    live_res = parse_colab_resources_to_specs(telemetry.get("resources") or {})
    if not cached_specs and not live_res:
        return None
    merged = dict(cached_specs or {})
    for k, v in live_res.items():
        if v is not None:
            merged[k] = v
    if not merged.get("probed_at"):
        merged["probed_at"] = datetime.now(timezone.utc).isoformat()
    return merged


def _collect_colab_cloud(
    force_pricing_refresh: bool = False,
    account: str = "",
) -> tuple[dict[str, Any], Optional[str], Optional[str]]:
    settings = load_settings()
    base_catalog, pricing_meta = load_pricing_catalog(
        force_remote=force_pricing_refresh
    )

    creds, auth_error, resolved_aid = load_credentials_for_account(account=account)
    settings = load_settings()
    acct_settings = get_account_settings(settings, resolved_aid)
    renewal = compute_renewal_info(acct_settings)
    acct_label = str(acct_settings.get("label") or "").strip() if resolved_aid else ""

    if creds is None:
        merged_catalog, obs_count = build_merged_catalog(
            base_catalog, pricing_meta["source"], settings, [], [], []
        )
        pricing_meta["observed_count"] = obs_count
        return (
            {
                "authenticated": False,
                "direct_mode": True,
                "account_id": resolved_aid,
                "account_label": acct_label,
                "email": acct_settings.get("email") if resolved_aid else None,
                "error": auth_error,
                "usage": None,
                "eligible_gpus": [],
                "ineligible_gpus": [],
                "eligible_tpus": [],
                "renewal": renewal,
                "hardware_catalog": merged_catalog,
                "pricing_meta": pricing_meta,
                "assignments": [],
            },
            None,
            resolved_aid,
        )

    email = get_user_email(creds) or (
        str(acct_settings.get("email")) if acct_settings.get("email") else resolved_aid
    )
    session, client = create_colab_client(creds, account_id=resolved_aid)

    usage_data: Optional[dict[str, Any]] = None
    eligible_gpus: list[str] = []
    ineligible_gpus: list[str] = []
    eligible_tpus: list[str] = []
    assignments_data: list[dict[str, Any]] = []
    errors: list[str] = []
    auto_notice: Optional[str] = None

    try:
        raw_ccu = fetch_raw_ccu_info(
            session,
            timeout=8.0,
            creds=creds,
            account_id=resolved_aid,
            max_retries=3,
            total_budget=15.0,
        )
        raw_bal = raw_ccu.get("currentBalance")
        has_bal = isinstance(raw_bal, (int, float))
        balance = round(float(raw_bal), 2) if has_bal else None
        rate = round(float(raw_ccu.get("consumptionRateHourly", 0.0)), 2)
        assignments_count = int(raw_ccu.get("assignmentsCount", 0))
        est_hours = round(balance / rate, 1) if (balance is not None and rate > 0) else None
        usage_data = {
            "balance": balance,
            "rate_hourly": rate,
            "assignments_count": assignments_count,
            "estimated_hours_remaining": est_hours,
        }
        eligible_gpus = list(raw_ccu.get("eligibleGpus") or [])
        ineligible_gpus = list(raw_ccu.get("ineligibleGpus") or [])
        eligible_tpus = list(raw_ccu.get("eligibleTpus") or [])
        if has_bal and balance is not None:
            updated_settings, auto_notice = update_balance_tracking(
                balance, account_id=resolved_aid
            )
            if updated_settings:
                settings = updated_settings
                acct_settings = get_account_settings(settings, resolved_aid)
        renewal = compute_renewal_info(acct_settings)
        renewal["next_expiring"] = compute_expiring_info(acct_settings, balance)
    except Exception as exc:
        logger.warning("Failed fetching Colab CCU info: %s", exc)
        errors.append(f"用量查询失败：{format_network_error(exc)}")

    local_by_endpoint = {}
    try:
        store = open_state_store(resolved_aid)
        local_sessions = store.list()
        local_by_endpoint = {s.endpoint: s for s in local_sessions.values()}
    except Exception:
        pass

    assignments_failed = False
    try:
        assignments = list_assignments_with_retry(
            client,
            creds=creds,
            account_id=resolved_aid,
            max_retries=2,
            total_budget=15.0,
        )
        active_eps = {a.endpoint for a in assignments}
        engine.prune_specs_cache(active_eps, account_id=resolved_aid)
        drive_mount_manager.prune_endpoints(active_eps, account_id=resolved_aid)
        ssh_tunnel_manager.prune_endpoints(active_eps, account_id=resolved_aid)

        # Fetch lightweight live Jupyter status & resources in parallel for active runtimes
        telemetry_map: dict[str, dict[str, Any]] = {}
        if assignments:
            pool = ThreadPoolExecutor(max_workers=min(4, len(assignments)))
            try:
                futs = {
                    a.endpoint: pool.submit(
                        fetch_jupyter_telemetry,
                        a.runtime_proxy_info.url,
                        a.runtime_proxy_info.token,
                        4.0,
                    )
                    for a in assignments
                }
                deadline = time.monotonic() + 4.5
                for ep, fut in futs.items():
                    try:
                        rem = max(0.1, deadline - time.monotonic())
                        telemetry_map[ep] = fut.result(timeout=rem) or {}
                    except Exception:
                        telemetry_map[ep] = keepalive_manager.get_cached_telemetry(ep) or {}
            finally:
                pool.shutdown(wait=False, cancel_futures=True)

        for a in assignments:
            hw_label = hardware_label(a.accelerator.value)
            local = local_by_endpoint.get(a.endpoint)
            if local and local.running:
                kernel_status = "busy"
            elif local and local.kernel_id:
                kernel_status = "idle"
            else:
                kernel_status = "ready"

            last_exec_str = None
            if local and local.last_execution:
                src, _, ts = local.last_execution
                last_exec_str = f"{src} @ {ts}"

            telem = telemetry_map.get(a.endpoint) or {}
            jstatus = telem.get("jupyter_status") or {}
            cached_specs = engine.get_cached_specs(a.endpoint, account_id=resolved_aid)
            merged_specs = _merge_live_telemetry_into_specs(cached_specs, telem)

            assignments_data.append(
                {
                    "endpoint": a.endpoint,
                    "runtime_name": getattr(a, "runtime_name", None)
                    or lookup_runtime_name(a.endpoint, account_id=resolved_aid),
                    "name": local.name if local else None,
                    "hardware": hw_label,
                    "variant": a.variant.name,
                    "shape": shape_display_label(a.machine_shape),
                    "proxy_url": a.runtime_proxy_info.url,
                    "web_url": build_colab_web_url(a.endpoint),
                    "token_expires_in_seconds": int(
                        a.runtime_proxy_info.token_expires_in_seconds
                    ),
                    "kernel_id": local.kernel_id if local else None,
                    "kernel_status": kernel_status,
                    "running_task": local.running if local else None,
                    "last_execution": last_exec_str,
                    "jupyter_started": jstatus.get("started"),
                    "jupyter_last_activity": jstatus.get("last_activity") or telem.get("last_activity"),
                    "specs": merged_specs,
                    "drive_mounted": drive_mount_manager.get_mounted_path(a.endpoint),
                    "drive_info": drive_mount_manager.get_mount_info(a.endpoint),
                    "drive_mount_job": drive_mount_manager.get_job_for_endpoint(a.endpoint),
                }
            )
    except Exception as exc:
        assignments_failed = True
        logger.warning("Failed listing Colab assignments: %s", exc)
        errors.append(f"实例列表查询失败：{format_network_error(exc)}")

    if usage_data is not None and not assignments_failed:
        observed_settings = observe_live_rate(
            assignments_data,
            usage_data.get("rate_hourly"),
            account_id=resolved_aid,
            ccu_assignments_count=usage_data.get("assignments_count"),
        )
        if observed_settings is not None:
            settings = observed_settings

    merged_catalog, obs_count = build_merged_catalog(
        base_catalog,
        pricing_meta["source"],
        settings,
        eligible_gpus,
        ineligible_gpus,
        eligible_tpus,
        account_id=resolved_aid,
    )
    pricing_meta["observed_count"] = obs_count
    pricing_meta["models_synced_at"] = datetime.now(timezone.utc).isoformat()

    for item in assignments_data:
        hw = item["hardware"]
        cat = merged_catalog.get(hw)
        item["estimated_specs"] = cat
        if cat:
            use_hm = (
                item["shape"] == "High-RAM"
                and cat.get("supports_high_mem")
                and cat.get("rate_high_mem") is not None
            )
            item["rate_hourly"] = (
                cat["rate_high_mem"] if use_hm else cat.get("rate_standard")
            )
            item["rate_source"] = (
                cat["rate_high_mem_source"]
                if use_hm
                else cat.get("rate_standard_source")
            )

    return (
        {
            "authenticated": True,
            "direct_mode": True,
            "account_id": resolved_aid,
            "account_label": acct_label,
            "email": email,
            "error": "; ".join(errors) if errors else None,
            "usage": usage_data,
            "eligible_gpus": eligible_gpus,
            "ineligible_gpus": ineligible_gpus,
            "eligible_tpus": eligible_tpus,
            "renewal": renewal,
            "hardware_catalog": merged_catalog,
            "pricing_meta": pricing_meta,
            "assignments": assignments_data,
            "assignments_failed": assignments_failed,
        },
        auto_notice,
        resolved_aid,
    )


def _collect_snapshot(
    notice: Optional[str] = None,
    force_pricing_refresh: bool = False,
    force_update_check: bool = False,
    account: str = "",
    force_all_accounts: bool = False,
) -> dict[str, Any]:
    cloud, auto_notice, viewed_aid = _collect_colab_cloud(
        force_pricing_refresh=force_pricing_refresh,
        account=account,
    )
    settings = load_settings()
    update_info = check_for_updates(manual=force_update_check)
    prefs = collect_preferences(settings, account_id=viewed_aid or "")
    active_jobs_list = detached_job_manager.list_jobs(account=viewed_aid or "", limit=15)
    active_job_eps = {
        str(j.get("endpoint") or "")
        for j in active_jobs_list
        if j.get("status") == "running"
    }

    # Only update alerts/ledger/watchdog when authenticated and list_assignments succeeded
    # (prevents transient network errors from closing active VMs in ledger or wiping cost baselines)
    wd_notice = None
    if cloud.get("authenticated") and not cloud.get("assignments_failed"):
        alerts = evaluate_alerts(
            cloud.get("assignments") or [],
            cloud.get("usage"),
            prefs,
            account_id=viewed_aid,
        )
        ledger_manager.record_heartbeat(
            cloud.get("assignments") or [],
            cloud.get("usage"),
            account_id=viewed_aid or "",
            active_job_endpoints=active_job_eps,
        )
        wd_eval = watchdog_manager.evaluate_cost_breakers(
            cloud.get("assignments") or [],
            cloud.get("usage"),
            account_id=viewed_aid or "",
        )
        if wd_eval.get("triggered"):
            stopped_eps = [t["endpoint"] for t in wd_eval["triggered"] if t.get("stopped")]
            cur_bal = (cloud.get("usage") or {}).get("balance") if isinstance(cloud.get("usage"), dict) else None
            for ep in stopped_eps:
                terminal_pty_manager.close_for_endpoint(ep)
                ssh_tunnel_manager.stop_endpoint(ep)
                drive_mount_manager.clear_endpoint(ep)
                web_sniper_manager.clear_endpoint(ep)
                gpu_lease_manager.clear_endpoint(ep)
                ledger_manager.close_runtime(ep, stop_reason="cost_breaker", balance_val=cur_bal)
            if stopped_eps:
                cloud["assignments"] = [
                    a for a in (cloud.get("assignments") or []) if a.get("endpoint") not in stopped_eps
                ]
                wd_notice = f"看门狗/成本熔断已自动停机：{', '.join(stopped_eps)}"

        active_eps_set = {str(a.get("endpoint") or "") for a in (cloud.get("assignments") or [])}
        live_leases = gpu_lease_manager.list_leases(
            active_endpoints=active_eps_set,
            account_id=viewed_aid or "",
            filter_by_account=bool(viewed_aid),
        )
        for a in cloud.get("assignments") or []:
            ep = str(a.get("endpoint") or "")
            a["lease"] = live_leases.get(ep)
    else:
        live_leases = gpu_lease_manager.list_leases(
            account_id=viewed_aid or "",
            filter_by_account=bool(viewed_aid),
        )
        alerts = {
            "low_balance": {
                "active": False,
                "balance": (cloud.get("usage") or {}).get("balance") if isinstance(cloud.get("usage"), dict) else None,
                "threshold": round(float(prefs.get("low_balance_threshold") or 0.0), 2),
            },
            "idle_runtimes": [],
            "idle_threshold_minutes": int(prefs.get("idle_alert_minutes") or 0),
            "keep_alive_enabled": bool(prefs.get("keep_alive_enabled", True)),
        }

    accounts_overview = _collect_accounts_overview(
        settings,
        viewed_account_id=viewed_aid,
        viewed_cloud=cloud,
        force_all=force_all_accounts,
    )
    # Never expose raw proxy passwords or raw bridge tokens to model-visible snapshots
    proxy_state = inspect_proxy_state(collect_proxy_config(settings), include_secrets=False)
    return {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "cloud": cloud,
        "accounts": accounts_overview,
        "preferences": prefs,
        "alerts": alerts,
        "keepalive": keepalive_manager.get_status(),
        "watchdog": watchdog_manager.get_status(account_id=viewed_aid or ""),
        "ledger": ledger_manager.get_summary(days=14, account_id=viewed_aid or ""),
        "secrets": get_vault_status(),
        "daemon": get_daemon_status(),
        "detached_jobs": active_jobs_list,
        "ssh": ssh_tunnel_manager.get_status(),
        "terminals": terminal_pty_manager.list_terminals(),
        "public_api": get_quota_project_status(viewed_aid),
        "drive_auth": get_drive_auth_summary(viewed_aid or "", settings=settings),
        "gpu_leases": live_leases,
        "heatmap": get_heatmap_summary(),
        "sniper_log_archive": get_sniper_log_summary(),
        "sniper": sniper_manager.get_status(),
        "web_sniper": web_sniper_manager.get_status(include_secrets=False),
        "proxy": proxy_state,
        "console_history": get_console_history(settings),
        "update": update_info,
        "notice": notice or wd_notice or auto_notice,
    }


def _tool_result(
    snapshot: dict[str, Any], text: Optional[str] = None, *, verbose: bool = False
) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text or format_summary(snapshot, verbose=verbose))],
        structuredContent=snapshot,
    )


def _error_result(message: str) -> types.CallToolResult:
    safe_msg = scrub_secrets(str(message or ""))
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=safe_msg)],
        structuredContent={"ok": False, "error": safe_msg},
        isError=True,
    )


@mcp.resource(
    APP_URI,
    name="ColabHub Dashboard",
    description="Native macOS-grade Google Colab workbench MCP App UI for Antigravity.",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False}},
)
def colabhub_dashboard_html() -> str:
    override = os.environ.get("COLABHUB_APP_HTML")
    path = Path(override) if override else DEFAULT_HTML_PATH
    if not path.is_file():
        return (
            "<!doctype html><html><body style='font-family:system-ui;padding:20px'>"
            "<h3>ColabHub UI not built</h3><p>Run <code>cd ui && npm install && npm run build</code>.</p>"
            "</body></html>"
        )
    return path.read_text(encoding="utf-8")


# ==================== Consolidated Agent MCP Tools (15 Tools) ====================
from agent_tools import register_agent_tools  # noqa: E402
from legacy_tools import register_legacy_tools  # noqa: E402

register_agent_tools(mcp, sys.modules[__name__])
if os.environ.get("COLABHUB_LEGACY_TOOLS", "").strip().lower() in ("1", "true", "yes"):
    register_legacy_tools(mcp, sys.modules[__name__])


# ==================== App-Only Dashboard Control Tools ====================


@mcp.tool(
    name="app_secrets",
    title="Dashboard OS Keychain Secrets Vault",
    description="App-only tool (hidden from LLMs) for managing encrypted OS Keychain environment secrets silently injected into Colab VMs with automatic output scrubbing.",
    meta=APP_ONLY_META,
)
async def app_secrets(
    action: Literal["list", "set", "toggle", "delete"],
    name: str = "",
    value: str = "",
    enabled: bool = True,
    note: str = "",
) -> types.CallToolResult:
    act = (action or "list").strip().lower()
    try:
        if act == "list":
            vault = get_vault_status()
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"Vault has {vault['count']} secret(s)")],
                structuredContent={"ok": True, "secrets": vault},
            )
        if act == "set":
            res = await asyncio.to_thread(set_secret, name, value, enabled=enabled, note=note)
            notice = f"密钥 {res['name']} 已安全存入系统钥匙串（对 AI 隐藏）"
            snap = await asyncio.to_thread(_collect_snapshot, notice)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=notice)],
                structuredContent={"ok": True, "secret": res, "secrets": snap["secrets"], "snapshot": snap},
            )
        if act == "toggle":
            res = await asyncio.to_thread(toggle_secret, name, enabled)
            notice = f"密钥 {res['name']} 已{'启用静默注入' if res['enabled'] else '暂停注入'}"
            snap = await asyncio.to_thread(_collect_snapshot, notice)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=notice)],
                structuredContent={"ok": True, "secret": res, "secrets": snap["secrets"], "snapshot": snap},
            )
        if act == "delete":
            res = await asyncio.to_thread(delete_secret, name)
            notice = f"已从系统钥匙串移除密钥 {res['name']}"
            snap = await asyncio.to_thread(_collect_snapshot, notice)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=notice)],
                structuredContent={"ok": True, "secret": res, "secrets": snap["secrets"], "snapshot": snap},
            )
        return _error_result(f"不支持的密钥操作：{action}")
    except Exception as exc:
        return _error_result(f"密钥保险库操作失败：{exc}")


@mcp.tool(
    name="app_auth",
    title="Dashboard OAuth, Multi-Account & DriveFS Auth Manager",
    description="App-only tool for official OAuth login, Keychain account switching/sign-out, and one-time zero-browser Google DriveFS authorization and shared-drive binding.",
    meta=APP_ONLY_META,
)
async def app_auth(
    action: Literal[
        "begin",
        "complete",
        "switch",
        "rename",
        "sign_out",
        "drive_begin",
        "drive_complete",
        "drive_remove",
        "drive_defaults",
    ],
    code: str = "",
    account: str = "",
    label: str = "",
    flavor: Literal["sdk", "custom"] = "sdk",
    client_id: str = "",
    client_secret: str = "",
    default_drive_account: Optional[str] = None,
    default_drive_readonly: Optional[bool] = None,
) -> types.CallToolResult:
    act = (action or "").strip().lower()
    if act == "begin":
        try:
            url = await asyncio.to_thread(begin_oauth_flow, label)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=url)],
                structuredContent={"ok": True, "auth_url": url},
            )
        except Exception as exc:
            return _error_result(f"生成 Google 授权链接失败：{exc}")
    if act == "complete":
        try:
            info = await asyncio.to_thread(complete_oauth_flow, code, label)
            _invalidate_accounts_cache()
            disp = f"{info['label']} ({info['email']})" if info.get("label") else info["email"]
            snap = await asyncio.to_thread(
                _collect_snapshot, f"已连接账号 {disp}（凭据已存入系统 Keychain）", False, False, "", True
            )
            return _tool_result(snap)
        except Exception as exc:
            return _error_result(str(exc))
    if act == "switch":
        try:
            info = await asyncio.to_thread(switch_account, account)
            _invalidate_accounts_cache()
            disp = f"{info['label']} ({info['email']})" if info.get("label") else info["email"]
            snap = await asyncio.to_thread(_collect_snapshot, f"已切换至账号 {disp}", False, False, "", True)
            return _tool_result(snap)
        except Exception as exc:
            return _error_result(str(exc))
    if act == "rename":
        try:
            info = await asyncio.to_thread(rename_account, account, label)
            disp = info["label"] or info["email"]
            snap = await asyncio.to_thread(_collect_snapshot, f"已更新账号备注为「{disp}」")
            return _tool_result(snap)
        except Exception as exc:
            return _error_result(str(exc))
    if act == "sign_out":
        try:
            removed_id, next_active = await asyncio.to_thread(sign_out, account)
            if removed_id:
                drive_mount_manager.cancel_for_account(removed_id)
            _invalidate_accounts_cache()
            notice = (
                f"已移除账号 {removed_id}，当前已切换至 {next_active}"
                if (removed_id and next_active)
                else f"已退出账号 {removed_id or ''} 的 Google Colab 授权"
            )
            snap = await asyncio.to_thread(_collect_snapshot, notice, False, False, "", True)
            return _tool_result(snap)
        except Exception as exc:
            return _error_result(str(exc))
    if act == "drive_begin":
        try:
            res = await asyncio.to_thread(
                begin_drive_oauth_flow,
                account_hint=account,
                label=label,
                flavor=flavor,
                client_id=client_id,
                client_secret=client_secret,
            )
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=res["auth_url"])],
                structuredContent={"ok": True, **res},
            )
        except Exception as exc:
            return _error_result(f"生成零浏览器 Drive 授权链接失败：{exc}")
    if act == "drive_complete":
        try:
            info = await asyncio.to_thread(complete_drive_oauth_flow, code, label=label)
            disp = f"{info['label']} ({info['email']})" if info.get("label") else info["email"]
            snap = await asyncio.to_thread(
                _collect_snapshot, f"已完成零浏览器 Drive 授权：{disp}（Refresh Token 仅存 macOS Keychain）"
            )
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"Authorized DriveFS for {disp}")],
                structuredContent={"ok": True, "drive_account": info, "snapshot": snap},
            )
        except Exception as exc:
            return _error_result(f"完成零浏览器 Drive 授权失败：{exc}")
    if act == "drive_remove":
        try:
            res = await asyncio.to_thread(remove_drive_account, account)
            snap = await asyncio.to_thread(
                _collect_snapshot, f"已移除零浏览器 Drive 账号授权：{res['removed']}"
            )
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"Removed DriveFS auth {res['removed']}")],
                structuredContent={"ok": True, **res, "snapshot": snap},
            )
        except Exception as exc:
            return _error_result(f"移除 Drive 授权失败：{exc}")
    if act == "drive_defaults":
        try:
            res = await asyncio.to_thread(
                set_account_drive_defaults,
                account=account,
                default_drive_account=default_drive_account,
                default_drive_readonly=default_drive_readonly,
            )
            drv_note = res["default_drive_account"] or "同算力账号"
            ro_note = "只读 (RO)" if res["default_drive_readonly"] else "读写 (RW)"
            snap = await asyncio.to_thread(
                _collect_snapshot, f"已更新默认 Drive 挂载配置：{drv_note} · {ro_note}"
            )
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"Drive defaults updated: {drv_note}, {ro_note}")],
                structuredContent={"ok": True, "drive_defaults": res, "snapshot": snap},
            )
        except Exception as exc:
            return _error_result(f"更新默认 Drive 配置失败：{exc}")
    return _error_result(f"不支持的授权操作：{action}")


@mcp.tool(
    name="app_settings",
    title="Dashboard Preferences & One-Click Hot Updater",
    description="App-only tool for saving preferences, resetting caches, checking updates, and installing SHA-256 verified hot updates.",
    meta=APP_ONLY_META,
)
async def app_settings(
    action: Literal[
        "save",
        "reset_observed",
        "clear_history",
        "check_update",
        "install_update",
        "dismiss_update",
    ],
    poll_interval_seconds: Optional[int] = None,
    default_accelerator: Optional[str] = None,
    auto_check_updates: Optional[bool] = None,
    keep_alive_enabled: Optional[bool] = None,
    billing_day: Optional[int] = None,
    monthly_grant_units: Optional[int] = None,
    pricing_url: Optional[str] = None,
    idle_alert_minutes: Optional[int] = None,
    low_balance_threshold: Optional[float] = None,
    balance_floor_cu: Optional[float] = None,
    default_spending_cap_cu: Optional[float] = None,
    default_keep_paths: Optional[str] = None,
    default_keep_dest_dir: Optional[str] = None,
    default_keep_local_dir: Optional[str] = None,
    console_history_limit: Optional[int] = None,
    api_backend: Optional[str] = None,
    ui_locale: Optional[str] = None,
    quiet_hours_enabled: Optional[bool] = None,
    quiet_hours_start: Optional[str] = None,
    quiet_hours_end: Optional[str] = None,
    hot_pool_focus: Optional[bool] = None,
    rsync_threshold_mb: Optional[int] = None,
    dismiss_version: str = "",
) -> types.CallToolResult:
    act = (action or "").strip().lower()
    if act == "check_update":
        snap = await asyncio.to_thread(_collect_snapshot, "已完成版本检测", False, True)
        return _tool_result(snap)
    if act == "install_update":
        # Defer supervisor reload until AFTER _collect_snapshot completes and response flushes
        res = await asyncio.to_thread(install_update, trigger_reload=False)
        if not res.get("ok"):
            return _error_result(str(res.get("error") or "热更新失败"))
        notice = str(res.get("message") or (f"当前已是最新版本 v{res.get('version')}" if res.get("already_current") else "热更新完成"))
        snap = await asyncio.to_thread(_collect_snapshot, notice)
        if res.get("updated") and os.environ.get("COLABHUB_SUPERVISED") == "1":
            threading.Timer(
                0.35,
                trigger_supervisor_hot_reload,
                kwargs={"reason": f"hot_update_v{res.get('version')}"},
            ).start()
            res["hot_reloading"] = True
            res["needs_restart"] = False
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=notice)],
            structuredContent={"ok": True, "install": res, "snapshot": snap},
        )
    if act == "dismiss_update":
        ver = (dismiss_version or "").strip().lstrip("vV")
        await asyncio.to_thread(
            update_settings, lambda s: s.__setitem__("dismissed_update_version", ver)
        )
        snap = await asyncio.to_thread(_collect_snapshot)
        return _tool_result(snap)
    if act == "reset_observed":
        def _clear_obs(s: dict[str, Any]) -> None:
            s.pop("observed_rates", None)
            bucket = get_mutable_account_bucket(s, None)
            bucket.pop("observed_rates", None)

        await asyncio.to_thread(update_settings, _clear_obs)
        snap = await asyncio.to_thread(_collect_snapshot, "已重置实测费率缓存")
        return _tool_result(snap)
    if act == "clear_history":
        await asyncio.to_thread(update_settings, lambda s: s.__setitem__("console_history", []))
        snap = await asyncio.to_thread(_collect_snapshot, "已清空控制台执行历史")
        return _tool_result(snap)
    if act == "save":
        if pricing_url is not None:
            norm_url, err = validate_pricing_url(pricing_url)
            if err:
                return _error_result(err)
        else:
            norm_url = None

        def _mut(s: dict[str, Any]) -> None:
            if poll_interval_seconds is not None and int(poll_interval_seconds) in ALLOWED_POLL_INTERVALS:
                s["poll_interval_seconds"] = int(poll_interval_seconds)
            if default_accelerator is not None and default_accelerator.strip():
                s["default_accelerator"] = default_accelerator.strip().upper()
            if auto_check_updates is not None:
                s["auto_check_updates"] = bool(auto_check_updates)
            if keep_alive_enabled is not None:
                s["keep_alive_enabled"] = bool(keep_alive_enabled)
            if pricing_url is not None:
                s["pricing_url"] = norm_url or ""
            if idle_alert_minutes is not None:
                s["idle_alert_minutes"] = max(0, min(MAX_IDLE_ALERT_MINUTES, int(idle_alert_minutes)))
            if low_balance_threshold is not None:
                s["low_balance_threshold"] = round(
                    max(0.0, min(MAX_LOW_BALANCE_THRESHOLD, float(low_balance_threshold))), 2
                )
            if balance_floor_cu is not None:
                floor_v = round(
                    max(0.0, min(MAX_COST_LIMIT_CU, float(balance_floor_cu))), 2
                )
                bucket = get_mutable_account_bucket(s, None)
                bucket["balance_floor_cu"] = floor_v
                if not s.get("accounts"):
                    s["balance_floor_cu"] = floor_v
            if default_spending_cap_cu is not None:
                s["default_spending_cap_cu"] = round(
                    max(0.0, min(MAX_COST_LIMIT_CU, float(default_spending_cap_cu))), 2
                )
            if default_keep_paths is not None:
                s["default_keep_paths"] = ", ".join(normalize_keep_paths(default_keep_paths))
            if default_keep_dest_dir is not None:
                s["default_keep_dest_dir"] = normalize_keep_dest_dir(default_keep_dest_dir)
            if default_keep_local_dir is not None:
                s["default_keep_local_dir"] = str(default_keep_local_dir).strip()
            if console_history_limit is not None:
                lim = max(MIN_CONSOLE_HISTORY_LIMIT, min(MAX_CONSOLE_HISTORY_LIMIT, int(console_history_limit)))
                s["console_history_limit"] = lim
                if isinstance(s.get("console_history"), list):
                    s["console_history"] = s["console_history"][:lim]
            if api_backend is not None and api_backend.strip().lower() in ALLOWED_API_BACKENDS:
                s["api_backend"] = api_backend.strip().lower()
            if ui_locale is not None:
                clean_loc = ui_locale.strip().lower()
                if clean_loc == "" or clean_loc in ALLOWED_UI_LOCALES:
                    s["ui_locale"] = clean_loc
            if quiet_hours_enabled is not None:
                s["quiet_hours_enabled"] = bool(quiet_hours_enabled)
            if quiet_hours_start is not None and quiet_hours_start.strip():
                norm_qs = normalize_hhmm(quiet_hours_start)
                if norm_qs is None:
                    raise ValueError(f"静默开始时间格式无效（应为 HH:MM，如 02:00）：{quiet_hours_start}")
                s["quiet_hours_start"] = norm_qs
            if quiet_hours_end is not None and quiet_hours_end.strip():
                norm_qe = normalize_hhmm(quiet_hours_end)
                if norm_qe is None:
                    raise ValueError(f"静默结束时间格式无效（应为 HH:MM，如 07:00）：{quiet_hours_end}")
                s["quiet_hours_end"] = norm_qe
            if hot_pool_focus is not None:
                s["hot_pool_focus"] = bool(hot_pool_focus)
            if rsync_threshold_mb is not None:
                s["rsync_threshold_mb"] = max(1, min(1024, int(rsync_threshold_mb)))
            if billing_day is not None or monthly_grant_units is not None:
                bucket = get_mutable_account_bucket(s, None)
                if billing_day is not None:
                    d = int(billing_day)
                    if d == 0:
                        bucket["billing_day"] = None
                        bucket["billing_day_source"] = None
                    elif 1 <= d <= 31:
                        bucket["billing_day"] = d
                        bucket["billing_day_source"] = "manual"
                if monthly_grant_units is not None and MIN_MONTHLY_GRANT_UNITS <= int(monthly_grant_units) <= MAX_MONTHLY_GRANT_UNITS:
                    bucket["monthly_grant_units"] = int(monthly_grant_units)

        try:
            await asyncio.to_thread(update_settings, _mut)
        except ValueError as exc:
            return _error_result(str(exc))
        snap = await asyncio.to_thread(_collect_snapshot, "设置已保存")
        return _tool_result(snap)
    return _error_result(f"不支持的设置操作：{action}")


@mcp.tool(
    name="app_web_bridge",
    title="Dashboard Local Web Bridge Credentials",
    description="App-only tool (hidden from LLMs) for retrieving or rotating the full local loopback Web Bridge token and Webhook URL in the dashboard UI.",
    meta=APP_ONLY_META,
)
async def app_web_bridge(
    action: Literal["credentials", "rotate_token"] = "credentials",
) -> types.CallToolResult:
    act = (action or "credentials").strip().lower()
    try:
        await asyncio.to_thread(web_sniper_manager.ensure_bridge_running)
        if act == "rotate_token":
            await asyncio.to_thread(web_sniper_manager.rotate_token, include_secrets=False)
            creds = web_sniper_manager.get_bridge_credentials()
            snap = await asyncio.to_thread(
                _collect_snapshot, "已轮换本地 Web 桥接 Token，请同步更新 Chrome 扩展或 Webhook URL"
            )
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="Rotated local bridge credentials.")],
                structuredContent={"ok": True, "credentials": creds, "snapshot": snap},
            )
        creds = web_sniper_manager.get_bridge_credentials()
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="Loaded local bridge credentials.")],
            structuredContent={"ok": True, "credentials": creds},
        )
    except Exception as exc:
        return _error_result(f"获取本地桥接凭据失败：{exc}")


@mcp.tool(
    name="app_proxy",
    title="Dashboard No-TUN Proxy Manager",
    description="App-only tool for inspecting proxy routing (including agy-powertools smart backoff), fetching raw credentials for editing, saving standalone HTTP/HTTPS/SOCKS5 proxy live without restart, auto-detecting local proxy ports, and testing connectivity.",
    meta=APP_ONLY_META,
)
async def app_proxy(
    action: Literal["status", "get_raw", "save", "detect", "test"],
    proxy_enabled: Optional[bool] = None,
    proxy_url: Optional[str] = None,
    proxy_fallback_urls: Optional[str] = None,
    proxy_bypass: Optional[str] = None,
    proxy_auto_discover: Optional[bool] = None,
) -> types.CallToolResult:
    act = (action or "status").strip().lower()
    if act == "get_raw":
        st = await asyncio.to_thread(
            inspect_proxy_state, collect_proxy_config(load_settings()), include_secrets=True
        )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=st["mode_label"])],
            structuredContent={"ok": True, "proxy": st},
        )
    if act == "status":
        invalidate_system_proxy_cache()
        st = await asyncio.to_thread(
            inspect_proxy_state, collect_proxy_config(load_settings()), include_secrets=False
        )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=st["mode_label"])],
            structuredContent={"ok": True, "proxy": st},
        )
    if act == "detect":
        invalidate_system_proxy_cache()
        res = await asyncio.to_thread(detect_local_proxies, verify_url=DEFAULT_VERIFY_URL)
        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text",
                    text=f"Detected {len(res['candidates'])} local proxy candidate(s)",
                )
            ],
            structuredContent=res,
        )
    if act == "test":
        raw_url = (proxy_url or "").strip()
        if raw_url and not is_valid_proxy_url(raw_url):
            return _error_result("代理地址格式无效，请使用 http://、https://、socks5:// 或 socks5h:// 开头")
        if raw_url:
            target_url = normalize_proxy_url(raw_url)
            tested_route = f"自定义代理 ({mask_proxy_url(target_url or '')})"
        else:
            invalidate_system_proxy_cache()
            eff = await asyncio.to_thread(
                resolve_effective_proxy, collect_proxy_config(load_settings())
            )
            target_url = eff["proxy_url"] or None
            tested_route = (
                f"{eff['mode']} ({eff['display_url']})"
                if target_url
                else "直连"
            )
        res = await asyncio.to_thread(
            probe_proxy_connectivity, target_url, verify_url=DEFAULT_VERIFY_URL
        )
        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text",
                    text=f"Connectivity test via {tested_route}: {'OK' if res['ok'] else 'FAILED'} ({res.get('latency_ms', 0)} ms)",
                )
            ],
            structuredContent={
                **res,
                "tested_route": tested_route,
                "target": "colaboratory.googleapis.com:443",
            },
            isError=not res["ok"],
        )
    if act == "save":
        raw_url = (proxy_url if proxy_url is not None else "").strip()
        if raw_url and not is_valid_proxy_url(raw_url):
            return _error_result("代理地址格式无效，请使用 http://、https://、socks5:// 或 socks5h:// 开头")
        norm_url = normalize_proxy_url(raw_url) or ""
        raw_bypass = proxy_bypass if proxy_bypass is not None else DEFAULT_PROXY_BYPASS
        if not is_valid_proxy_bypass(raw_bypass):
            return _error_result("绕过规则包含非法字符或长度超限")
        norm_bypass = normalize_proxy_bypass(raw_bypass) or DEFAULT_PROXY_BYPASS
        enabled_val = bool(proxy_enabled) if proxy_enabled is not None else bool(norm_url)
        if enabled_val and not norm_url:
            return _error_result("开启独立代理前请填写有效的代理地址")

        def _mut(s: dict[str, Any]) -> None:
            s["proxy_enabled"] = enabled_val
            s["proxy_url"] = norm_url
            s["proxy_bypass"] = norm_bypass
            if proxy_fallback_urls is not None:
                s["proxy_fallback_urls"] = ", ".join(normalize_proxy_fallback_list(proxy_fallback_urls))
            if proxy_auto_discover is not None:
                s["proxy_auto_discover"] = bool(proxy_auto_discover)

        await asyncio.to_thread(update_settings, _mut)
        invalidate_system_proxy_cache()
        clear_proxy_circuit_breakers()
        invalidate_session_pool(None)
        _invalidate_accounts_cache()
        eff = await asyncio.to_thread(sync_process_proxy_env)
        st = await asyncio.to_thread(
            inspect_proxy_state, collect_proxy_config(load_settings()), include_secrets=False
        )
        notice = (
            f"独立代理已保存（当前生效：{st['mode_label']}）"
            if eff["backed_off"]
            else f"代理配置已生效：{st['mode_label']}"
        )
        snap = await asyncio.to_thread(_collect_snapshot, notice)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=notice)],
            structuredContent={"ok": True, "proxy": st, "snapshot": snap},
        )
    return _error_result(f"不支持的代理操作：{action}")


@mcp.tool(
    name="app_console_job",
    title="Manage Streaming Console Code Job",
    description="App-only tool for streaming dashboard console jobs: start, poll, or interrupt.",
    meta=APP_ONLY_META,
)
async def app_console_job(
    action: Literal["start", "poll", "interrupt"],
    job_id: str = "",
    code: str = "",
    session: str = "",
    accelerator: str = "",
    high_mem: bool = False,
    auto_create: bool = True,
) -> types.CallToolResult:
    act = (action or "").strip().lower()
    if act == "start":
        try:
            active_aid = get_active_account_id(load_settings()) or ""
            view = await asyncio.to_thread(
                job_manager.start_job,
                code=code,
                session=session,
                accelerator=accelerator,
                high_mem=high_mem,
                auto_create=auto_create,
                account=active_aid,
            )
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"Started job {view['job_id']}")],
                structuredContent=view,
            )
        except Exception as exc:
            return _error_result(f"启动执行失败：{exc}")
    if act == "poll":
        try:
            view = await asyncio.to_thread(job_manager.get_job_view, job_id)
            if view.get("finished"):
                view["snapshot"] = await asyncio.to_thread(_collect_snapshot)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"Job {job_id}: {view['status']}")],
                structuredContent=view,
            )
        except Exception as exc:
            return _error_result(f"查询执行进度失败：{exc}")
    if act == "interrupt":
        try:
            res = await asyncio.to_thread(job_manager.interrupt_job, job_id)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"Interrupted job {job_id}")],
                structuredContent=res,
            )
        except Exception as exc:
            return _error_result(f"中断执行失败：{exc}")
    return _error_result(f"不支持的控制台作业操作：{action}")


@mcp.tool(
    name="app_file_editor",
    title="Dashboard Remote Text File Viewer & Editor",
    description="App-only tool for reading and saving small remote text files (.py/.yaml/.json/.log) with SHA-256 conflict detection.",
    meta=APP_ONLY_META,
)
async def app_file_editor(
    action: Literal["read", "write"] = "read",
    remote_path: str = "",
    content: str = "",
    expected_sha256: str = "",
    force: bool = False,
    session: str = "",
    account: str = "",
) -> types.CallToolResult:
    act = (action or "read").strip().lower()
    try:
        if act == "read":
            res = await asyncio.to_thread(
                engine.read_remote_text_file,
                remote_path,
                session=session,
                account=account,
            )
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"Loaded {res['remote_path']} ({res['size_bytes']} B)")],
                structuredContent=res,
            )
        if act == "write":
            res = await asyncio.to_thread(
                engine.write_remote_text_file,
                remote_path,
                content,
                expected_sha256=expected_sha256,
                force=force,
                session=session,
                account=account,
            )
            msg = (
                res.get("error")
                if res.get("conflict")
                else f"Saved {res['remote_path']} ({res['size_bytes']} B)"
            )
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=str(msg))],
                structuredContent=res,
                isError=not bool(res.get("ok")),
            )
        return _error_result(f"不支持的文件编辑操作：{action}")
    except Exception as exc:
        return _error_result(f"远端文件编辑失败：{exc}")


@mcp.tool(
    name="app_terminal",
    title="Dashboard Embedded Interactive SSH Terminal (PTY)",
    description="App-only tool powering the embedded xterm.js interactive terminal over ControlMaster SSH (supports nvtop, htop, tmux, vim).",
    meta=APP_ONLY_META,
)
async def app_terminal(
    action: Literal["open", "write", "poll", "resize", "close", "list"] = "list",
    term_id: str = "",
    session: str = "",
    account: str = "",
    data: str = "",
    cols: int = 100,
    rows: int = 28,
    wait_ms: int = 350,
) -> types.CallToolResult:
    act = (action or "list").strip().lower()
    try:
        if act == "list":
            items = terminal_pty_manager.list_terminals()
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"{len(items)} active terminal(s)")],
                structuredContent={"ok": True, "terminals": items},
            )
        if act == "open":
            res = await asyncio.to_thread(
                terminal_pty_manager.open_terminal,
                session=session,
                account=account,
                cols=cols,
                rows=rows,
            )
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"Opened SSH PTY {res['term_id']} on {res['session']}")],
                structuredContent=res,
            )
        if act == "write":
            res = await asyncio.to_thread(terminal_pty_manager.write_terminal, term_id, data)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="ok")],
                structuredContent=res,
            )
        if act == "poll":
            res = await asyncio.to_thread(terminal_pty_manager.poll_terminal, term_id, wait_ms=wait_ms)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="ok")],
                structuredContent=res,
            )
        if act == "resize":
            res = await asyncio.to_thread(terminal_pty_manager.resize_terminal, term_id, cols, rows)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="ok")],
                structuredContent=res,
            )
        if act == "close":
            res = await asyncio.to_thread(terminal_pty_manager.close_terminal, term_id)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"Closed terminal {term_id}")],
                structuredContent=res,
            )
        return _error_result(f"不支持的终端操作：{action}")
    except Exception as exc:
        return _error_result(f"交互终端操作失败：{exc}")


@mcp.tool(
    name="app_upload_file",
    title="Dashboard Upload File to Colab VM",
    description="App-only tool for uploading a file chosen in the dashboard file browser directly to the active Colab VM directory.",
    meta=APP_ONLY_META,
)
async def app_upload_file(
    filename: str,
    content_base64: str,
    remote_dir: str = "/content",
    session: str = "",
) -> types.CallToolResult:
    try:
        raw_bytes = base64.b64decode(content_base64 or "", validate=True)
        res = await asyncio.to_thread(
            engine.upload_bytes,
            filename=filename,
            content_bytes=raw_bytes,
            remote_dir=remote_dir,
            session=session,
        )
        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text",
                    text=f"Uploaded '{res['filename']}' ({res['size_bytes']} bytes) -> {res['remote_path']}",
                )
            ],
            structuredContent=res,
        )
    except Exception as exc:
        return _error_result(f"上传文件失败：{exc}")


def main() -> None:
    import atexit

    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--data-dir", dest="data_dir", default=None)
    args, _ = parser.parse_known_args()
    data_dir = args.data_dir or os.environ.get("COLABHUB_DATA_DIR")
    if data_dir:
        set_data_dir(data_dir)
    # Reload bridge credentials AFTER set_data_dir() so custom --data-dir is honored
    web_sniper_manager.reload_credentials_from_settings()
    sync_process_proxy_env()
    try:
        warm_secrets_cache()
    except Exception:
        pass

    mcp_lock_fh = acquire_mcp_server_lock()
    _shutdown_done = False

    def _graceful_shutdown(*_args: Any) -> None:
        nonlocal _shutdown_done, mcp_lock_fh
        if _shutdown_done:
            return
        _shutdown_done = True
        try:
            terminal_pty_manager.shutdown_all()
        except Exception:
            pass
        try:
            sniper_manager.shutdown()
        except Exception:
            pass
        try:
            drive_mount_manager.shutdown()
        except Exception:
            pass
        try:
            ssh_tunnel_manager.shutdown(preserve_masters=True)
        except Exception:
            pass
        try:
            keepalive_manager.stop()
        except Exception:
            pass
        try:
            web_sniper_manager.shutdown()
        except Exception:
            pass
        try:
            release_mcp_server_lock(mcp_lock_fh)
            mcp_lock_fh = None
        except Exception:
            pass

    atexit.register(_graceful_shutdown)

    def _on_sigterm(_signum: int, _frame: Any) -> None:
        # Never acquire threading locks directly inside a POSIX signal handler;
        # raise SystemExit so atexit runs _graceful_shutdown() safely once.
        raise SystemExit(0)

    try:
        signal.signal(signal.SIGTERM, _on_sigterm)
    except Exception:
        pass

    try:
        web_sniper_manager.ensure_bridge_running()
    except Exception as exc:
        logger.warning("Local Web Sniper bridge startup warning: %s", exc)
    try:
        ssh_tunnel_manager.restore_from_disk(reestablish=True, sync=False)
    except Exception as exc:
        logger.warning("SSH port forwards restore warning: %s", exc)
    try:
        drive_mount_manager.restore_from_disk(reattach_tunnels=True, sync=False)
    except Exception as exc:
        logger.warning("Drive mount state restore warning: %s", exc)
    try:
        backfill_from_hub_log()
    except Exception as exc:
        logger.warning("Sniper log archive backfill warning: %s", exc)
    try:
        sniper_manager.restore_from_disk()
    except Exception as exc:
        logger.warning("CLI Sniper state restore warning: %s", exc)
    try:
        web_sniper_manager.restore_from_disk()
    except Exception as exc:
        logger.warning("Web Sniper state restore warning: %s", exc)
    keepalive_manager.start()
    check_and_notify_on_startup()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
