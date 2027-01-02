"""Antigravity-ColabHub MCP Server — unified official MCP App, direct execution engine, 4-min keep-alive, GPU sniper, no-TUN proxy & hot updater."""

from __future__ import annotations

import argparse
import asyncio
import base64
import copy
import json
import logging
import os
import signal
import sys
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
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
    has_account_token,
    invalidate_session_pool,
    invalidate_token_cache,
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
from cu_ledger import CuLedgerManager, map_watchdog_stop_reason  # noqa: E402
from daemon import (  # noqa: E402
    acquire_mcp_server_lock,
    get_daemon_status,
    is_daemon_alive_and_fresh,
    release_mcp_server_lock,
    start_detached_daemon,
    stop_detached_daemon,
    trigger_supervisor_hot_reload,
)
from detached_jobs import DetachedJobManager  # noqa: E402
from drive_cleanup import cleanup_blank_notebooks  # noqa: E402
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
    get_cached_jupyter_telemetry_with_age,
    invalidate_telemetry_cache,
    parse_colab_resources_to_specs,
    refresh_jupyter_telemetry_async,
)
from settings import (  # noqa: E402
    ALLOWED_API_BACKENDS,
    ALLOWED_POLL_INTERVALS,
    ALLOWED_UI_LOCALES,
    DEFAULT_KEEP_DEST_DIR,
    MAX_CONSOLE_HISTORY_LIMIT,
    MAX_COST_LIMIT_CU,
    MAX_IDLE_ALERT_MINUTES,
    MAX_LOW_BALANCE_THRESHOLD,
    MAX_MONTHLY_GRANT_UNITS,
    MIN_CONSOLE_HISTORY_LIMIT,
    MIN_MONTHLY_GRANT_UNITS,
    PLUGIN_ROOT,
    append_console_history,
    atomic_write_json,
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
SNAPSHOT_FRESH_TTL_SEC = 12.0
LOCAL_MUTATION_CLOUD_TTL_SEC = 120.0
DASHBOARD_DISK_CACHE_MAX_AGE_SEC = 7 * 24 * 3600
TELEMETRY_FRESH_TTL_SEC = 25.0
TELEMETRY_STALE_MAX_SEC = 300.0

_CLOUD_IO_RESULT_TIMEOUT_SEC = 20.0
_SINGLE_FLIGHT_WAIT_TIMEOUT_SEC = 25.0

_cloud_io_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="colabhub-cloud")
_snapshot_refresh_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="colabhub-snap")
_other_accounts_cache_lock = threading.Lock()
_other_accounts_cache: dict[str, tuple[float, dict[str, Any]]] = {}

_snapshot_cache_lock = threading.Lock()
_snapshot_cache_gen: int = 0
_snapshot_mem_cache: dict[tuple[str, str], tuple[float, float, dict[str, Any], dict[str, Any]]] = {}
_inflight_lock = threading.Lock()
_inflight_refreshes: dict[tuple[str, str], Future[dict[str, Any]]] = {}
_html_cache_lock = threading.Lock()
_html_cache_sig: Optional[tuple[str, int, int]] = None
_html_cache_content: str = ""


def _dashboard_cache_path() -> Path:
    return get_data_dir() / "dashboard_cache.json"


def _snapshot_cache_key(account_id: Optional[str]) -> tuple[str, str]:
    return (str(get_data_dir()), (account_id or "").strip().lower() or "__default__")


def _strip_ephemeral_fields_for_disk(cloud: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(cloud)
    for a in out.get("assignments") or []:
        if isinstance(a, dict):
            a.pop("proxy_url", None)
            a.pop("drive_mount_job", None)
    return out


def _save_snapshot_cache(
    viewed_aid: Optional[str],
    cloud: dict[str, Any],
    accounts: dict[str, Any],
    *,
    expected_gen: Optional[int] = None,
) -> None:
    if not cloud.get("authenticated") or cloud.get("assignments_failed"):
        return
    now_mono = time.monotonic()
    now_wall = time.time()
    c_copy = copy.deepcopy(cloud)
    a_copy = copy.deepcopy(accounts)
    key = _snapshot_cache_key(viewed_aid)
    active_aid = get_active_account_id(load_settings())
    with _snapshot_cache_lock:
        if expected_gen is not None and _snapshot_cache_gen != expected_gen:
            return
        _snapshot_mem_cache[key] = (now_mono, now_wall, c_copy, a_copy)
        # Also store under __default__ when this is the active account
        if not viewed_aid or (active_aid and viewed_aid == active_aid):
            _snapshot_mem_cache[_snapshot_cache_key(None)] = (now_mono, now_wall, c_copy, a_copy)

    # Persist lightweight scrubbed cache to disk for instant open across restarts
    try:
        if expected_gen is not None:
            with _snapshot_cache_lock:
                if _snapshot_cache_gen != expected_gen:
                    return
        path = _dashboard_cache_path()
        raw_disk: dict[str, Any] = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw_disk = loaded
            except Exception:
                raw_disk = {}
        entries = raw_disk.get("entries")
        if not isinstance(entries, dict):
            entries = {}
        acct_key = (viewed_aid or "").strip().lower() or "__default__"
        disk_entry = {
            "saved_at": now_wall,
            "cloud": _strip_ephemeral_fields_for_disk(c_copy),
            "accounts": a_copy,
        }
        entries[acct_key] = disk_entry
        if len(entries) > 12:
            oldest_k = min(entries.items(), key=lambda kv: float((kv[1] or {}).get("saved_at") or 0.0))[0]
            entries.pop(oldest_k, None)
        if expected_gen is not None:
            with _snapshot_cache_lock:
                if _snapshot_cache_gen != expected_gen:
                    return
        atomic_write_json(path, {"schema_version": 1, "entries": entries})
    except Exception as exc:
        logger.debug("Skipped persisting dashboard cache: %s", exc)


def _load_snapshot_cache(
    account_id: Optional[str],
    *,
    allow_disk: bool = True,
) -> Optional[tuple[dict[str, Any], dict[str, Any], float, bool]]:
    """Return (cloud_copy, accounts_copy, age_seconds, from_memory) or None."""
    key = _snapshot_cache_key(account_id)
    now_mono = time.monotonic()
    with _snapshot_cache_lock:
        entry = _snapshot_mem_cache.get(key)
        if entry is not None:
            mono_ts, _wall_ts, c_dict, a_dict = entry
            return copy.deepcopy(c_dict), copy.deepcopy(a_dict), max(0.0, now_mono - mono_ts), True

    if not allow_disk:
        return None
    try:
        path = _dashboard_cache_path()
        if not path.is_file():
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
        entries = raw.get("entries") if isinstance(raw, dict) else None
        if not isinstance(entries, dict):
            return None
        acct_key = (account_id or "").strip().lower() or "__default__"
        disk_entry = entries.get(acct_key)
        if not isinstance(disk_entry, dict):
            return None
        saved_at = float(disk_entry.get("saved_at") or 0.0)
        age = max(0.0, time.time() - saved_at)
        if saved_at <= 0.0 or age > DASHBOARD_DISK_CACHE_MAX_AGE_SEC:
            return None
        c_dict = disk_entry.get("cloud")
        a_dict = disk_entry.get("accounts")
        if not isinstance(c_dict, dict) or not isinstance(a_dict, dict):
            return None
        if not c_dict.get("authenticated"):
            return None
        return copy.deepcopy(c_dict), copy.deepcopy(a_dict), age, False
    except Exception:
        return None


def _invalidate_snapshot_cache(
    account_id: Optional[str] = None,
    *,
    clear_disk: bool = False,
) -> None:
    global _snapshot_cache_gen
    cur_dir = str(get_data_dir())
    norm_aid = (account_id or "").strip().lower()
    with _snapshot_cache_lock:
        _snapshot_cache_gen += 1
        if not norm_aid:
            for k in [ck for ck in _snapshot_mem_cache if ck[0] == cur_dir]:
                _snapshot_mem_cache.pop(k, None)
        else:
            _snapshot_mem_cache.pop((cur_dir, norm_aid), None)
            _snapshot_mem_cache.pop((cur_dir, "__default__"), None)
    with _inflight_lock:
        if not norm_aid:
            for k in [ck for ck in _inflight_refreshes if ck[0] == cur_dir]:
                _inflight_refreshes.pop(k, None)
        else:
            _inflight_refreshes.pop((cur_dir, norm_aid), None)
            _inflight_refreshes.pop((cur_dir, "__default__"), None)
    if clear_disk:
        try:
            path = _dashboard_cache_path()
            if path.is_file():
                if not norm_aid:
                    path.unlink(missing_ok=True)
                else:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    entries = raw.get("entries") if isinstance(raw, dict) else None
                    if isinstance(entries, dict):
                        entries.pop(norm_aid, None)
                        entries.pop("__default__", None)
                        atomic_write_json(path, {"schema_version": 1, "entries": entries})
        except Exception:
            pass


def _invalidate_accounts_cache(account_id: Optional[str] = None) -> None:
    with _other_accounts_cache_lock:
        if account_id:
            _other_accounts_cache.pop(account_id, None)
        else:
            _other_accounts_cache.clear()
    _invalidate_snapshot_cache(account_id)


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

        # Weight per-VM hourly rates by merged (live-calibrated) hardware catalog
        base_cat, pricing_meta = load_pricing_catalog(force_remote=False)
        models, _ = build_merged_catalog(
            base_cat,
            pricing_meta["source"],
            load_settings(),
            [],
            [],
            [],
            account_id=account_id,
        )
        weights: list[float] = []
        hw_labels: list[str] = []
        shapes: list[str] = []
        for a in assignments:
            hw = hardware_label(a.accelerator.value)
            sh = shape_display_label(a.machine_shape)
            hw_labels.append(hw)
            shapes.append(sh)
            m = models.get(hw) or {}
            use_hm = (
                sh == "High-RAM"
                and m.get("supports_high_mem")
                and m.get("rate_high_mem") is not None
            )
            r = m.get("rate_high_mem") if use_hm else m.get("rate_standard")
            weights.append(float(r) if isinstance(r, (int, float)) and float(r) > 0 else (0.07 if hw == "CPU" else 1.0))
        sum_w = sum(weights) or 1.0

        items = []
        for idx, a in enumerate(assignments):
            telem = keepalive_manager.get_cached_telemetry(a.endpoint) or {}
            jstatus = telem.get("jupyter_status") or {}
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
                    "jupyter_started": jstatus.get("started"),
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
        _mark_live_usage_poll()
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
                keepalive_manager.clear_telemetry(ep)
                invalidate_telemetry_cache()
                ledger_manager.close_runtime(
                    ep,
                    account_id=account_id,
                    stop_reason=map_watchdog_stop_reason(str(trig.get("reason") or "")),
                    balance_val=usage_dict.get("balance"),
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


_usage_watcher_stop = threading.Event()
_usage_watcher_wake = threading.Event()
_usage_watcher_thread: Optional[threading.Thread] = None
_usage_poll_lock = threading.Lock()
_last_live_usage_poll_mono: float = 0.0


def _mark_live_usage_poll() -> None:
    global _last_live_usage_poll_mono
    with _usage_poll_lock:
        _last_live_usage_poll_mono = time.monotonic()


def _lookup_catalog_rate_for_hardware(
    hw: str, *, high_mem: bool = False, account_id: str = ""
) -> float:
    try:
        base_cat, pricing_meta = load_pricing_catalog(force_remote=False)
        merged_cat, _ = build_merged_catalog(
            base_cat,
            pricing_meta["source"],
            load_settings(),
            [],
            [],
            [],
            account_id=account_id or None,
        )
        m = merged_cat.get(str(hw or "").upper()) or {}
        use_hm = (
            high_mem
            and m.get("supports_high_mem")
            and m.get("rate_high_mem") is not None
        )
        r = m.get("rate_high_mem") if use_hm else m.get("rate_standard")
        return float(r) if isinstance(r, (int, float)) and float(r) > 0 else 0.0
    except Exception:
        return 0.0


def _on_sniper_acquired(acq: dict[str, Any], *, source: str) -> None:
    try:
        ep = str(acq.get("endpoint") or "").strip()
        if ep:
            aid = str(acq.get("account_id") or acq.get("account") or "").strip()
            hw = str(acq.get("hardware") or "GPU").strip().upper()
            is_hm = bool(acq.get("high_mem"))
            sh = "High-RAM" if is_hm else "Standard"
            ledger_manager.record_session_start(
                ep,
                session=str(acq.get("session") or ep),
                account_id=aid,
                hardware=hw,
                shape=sh,
                rate_hourly=_lookup_catalog_rate_for_hardware(hw, high_mem=is_hm, account_id=aid),
                source=source,
                specs=acq.get("specs") if isinstance(acq.get("specs"), dict) else None,
            )
    except Exception as exc:
        logger.debug("Recording sniper session start skipped: %s", exc)
    _invalidate_accounts_cache()
    _usage_watcher_wake.set()


def _handle_web_usage_event(payload: dict[str, Any]) -> dict[str, Any]:
    settings_cur = load_settings()
    raw_payload_acct = str(payload.get("account_id") or "").strip()
    resolved_aid = ""
    if raw_payload_acct:
        matched = resolve_account_id(settings_cur, raw_payload_acct, strict=False)
        if matched:
            resolved_aid = matched
        elif not (isinstance(settings_cur.get("accounts"), dict) and settings_cur.get("accounts")):
            if "@" in raw_payload_acct and not any(ch.isspace() for ch in raw_payload_acct):
                resolved_aid = raw_payload_acct.lower()
    if not resolved_aid:
        resolved_aid = get_active_account_id(settings_cur) or ""
    res = ledger_manager.handle_web_usage_event(
        payload,
        account_id=resolved_aid,
        rate_lookup_fn=lambda hw: _lookup_catalog_rate_for_hardware(hw, account_id=resolved_aid),
    )
    if res.get("trigger_sync"):
        _usage_watcher_wake.set()
    return res


def _run_lightweight_usage_poll_once(force: bool = False) -> None:
    """Fast low-overhead poll catching short non-extension web sessions & sampling GPU load peaks across accounts."""
    if is_daemon_alive_and_fresh():
        return
    with _usage_poll_lock:
        since_last = time.monotonic() - _last_live_usage_poll_mono
    if not force and since_last < 25.0:
        return
    settings_cur = load_settings()
    active_aid = get_active_account_id(settings_cur)

    # Check active account first, then all registered accounts and any account with active ledger entries
    target_aids: list[str] = []
    seen_aids: set[str] = set()

    def _add_aid(cand: Optional[str]) -> None:
        c = (cand or "").strip().lower()
        if c and c not in seen_aids and has_account_token(c):
            seen_aids.add(c)
            target_aids.append(c)

    _add_aid(active_aid)
    for acct in list_registered_accounts(settings_cur):
        _add_aid(acct.get("id"))
    for ledger_aid in ledger_manager.get_active_account_ids():
        _add_aid(ledger_aid)

    if not target_aids:
        return

    base_cat, pricing_meta = load_pricing_catalog(force_remote=False)
    polled_any = False

    for target_aid in target_aids:
        creds, _err, resolved_aid = load_credentials_for_account(target_aid)
        if creds is None:
            continue
        eff_aid = resolved_aid or target_aid
        _, client_assign = create_colab_client(creds, account_id=eff_aid, pool_slot="usage")
        try:
            assignments = list_assignments_with_retry(
                client_assign,
                creds=creds,
                account_id=eff_aid,
                max_retries=1,
                total_budget=8.0,
                pool_slot="usage",
            )
            polled_any = True
        except Exception as exc:
            logger.debug("Lightweight usage poll skipped for %s: %s", eff_aid, exc)
            continue

        # Check whether ledger currently tracks any active VM for this account
        cur_summary = ledger_manager.get_summary(days=7, account_id=eff_aid)
        had_active = int(cur_summary.get("active_sessions") or 0) > 0
        if not assignments and not had_active:
            continue

        usage_dict: Optional[dict[str, Any]] = None
        try:
            sess_ccu, _ = create_colab_client(creds, account_id=eff_aid, pool_slot="ccu")
            raw_ccu = fetch_raw_ccu_info(
                sess_ccu,
                timeout=6.0,
                creds=creds,
                account_id=eff_aid,
                max_retries=1,
                total_budget=8.0,
                pool_slot="ccu",
            )
            usage_dict = {
                "balance": raw_ccu.get("currentBalance"),
                "rate_hourly": raw_ccu.get("consumptionRateHourly"),
            }
        except Exception:
            pass

        merged_cat, _ = build_merged_catalog(
            base_cat,
            pricing_meta["source"],
            settings_cur,
            [],
            [],
            [],
            account_id=eff_aid,
        )
        local_by_ep = {}
        try:
            local_by_ep = {s.endpoint: s for s in open_state_store(eff_aid).list().values()}
        except Exception:
            pass

        items: list[dict[str, Any]] = []
        for a in assignments:
            hw = hardware_label(a.accelerator.value)
            sh = shape_display_label(a.machine_shape)
            m = merged_cat.get(hw) or {}
            use_hm = (
                sh == "High-RAM"
                and m.get("supports_high_mem")
                and m.get("rate_high_mem") is not None
            )
            r = m.get("rate_high_mem") if use_hm else m.get("rate_standard")
            rate_hr = float(r) if isinstance(r, (int, float)) and float(r) > 0 else 0.0
            telem = fetch_jupyter_telemetry(
                a.runtime_proxy_info.url,
                a.runtime_proxy_info.token,
                timeout=2.5,
                include_kernels=True,
                use_cache=False,
            )
            cached_tel, _ = get_cached_jupyter_telemetry_with_age(a.runtime_proxy_info.url)
            ka_tel = keepalive_manager.get_cached_telemetry(a.endpoint) or {}
            raw_kstat = (
                telem.get("kernel_status")
                or (cached_tel or {}).get("kernel_status")
                or ka_tel.get("kernel_status")
            )
            telem_kstat = str(raw_kstat or "").strip().lower()
            jstatus = telem.get("jupyter_status") or {}
            specs = _merge_live_telemetry_into_specs(
                engine.get_cached_specs(a.endpoint, account_id=eff_aid), telem
            )
            local = local_by_ep.get(a.endpoint)
            if (local and local.running) or telem_kstat == "busy":
                eff_kstat: Optional[str] = "busy"
            elif telem_kstat in ("starting", "idle", "ready"):
                eff_kstat = telem_kstat
            elif local and local.kernel_id:
                eff_kstat = "idle"
            else:
                eff_kstat = raw_kstat
            items.append(
                {
                    "endpoint": a.endpoint,
                    "name": local.name if local else a.endpoint,
                    "hardware": hw,
                    "shape": sh,
                    "rate_hourly": rate_hr,
                    "kernel_status": eff_kstat,
                    "jupyter_started": jstatus.get("started"),
                    "specs": specs,
                }
            )

        active_job_eps = {
            str(j.get("endpoint") or "")
            for j in detached_job_manager.list_jobs(account=eff_aid, limit=20)
            if j.get("status") == "running"
        }
        ledger_manager.record_heartbeat(
            items, usage_dict, account_id=eff_aid, active_job_endpoints=active_job_eps
        )

    if polled_any:
        _mark_live_usage_poll()


def _start_usage_watcher() -> None:
    global _usage_watcher_thread
    if os.environ.get("COLABHUB_DISABLE_USAGE_WATCHER") == "1":
        return
    if _usage_watcher_thread is not None and _usage_watcher_thread.is_alive():
        return
    _usage_watcher_stop.clear()
    _usage_watcher_wake.clear()

    def _loop() -> None:
        err_streak = 0
        # Initial grace delay so MCP startup & first open_colabhub are untouched
        _usage_watcher_wake.wait(timeout=20.0)
        while not _usage_watcher_stop.is_set():
            forced = _usage_watcher_wake.is_set()
            _usage_watcher_wake.clear()
            try:
                _run_lightweight_usage_poll_once(force=forced)
                err_streak = 0
            except Exception as exc:
                err_streak = min(4, err_streak + 1)
                logger.debug("Usage watcher poll skipped (streak=%d): %s", err_streak, exc)

            # Adaptive cadence: 30s when a VM is active (dense VRAM/util peaks), 45s when idle
            try:
                cur_aid = get_active_account_id(load_settings()) or ""
                has_active = int(ledger_manager.get_summary(days=7, account_id=cur_aid).get("active_sessions") or 0) > 0
            except Exception:
                has_active = False
            base_wait = 30.0 if has_active else 45.0
            wait_sec = base_wait if err_streak == 0 else min(240.0, 60.0 * (2 ** (err_streak - 1)))
            _usage_watcher_wake.wait(timeout=wait_sec)

    _usage_watcher_thread = threading.Thread(
        target=_loop, daemon=True, name="colabhub-usage-watcher"
    )
    _usage_watcher_thread.start()


def _stop_usage_watcher() -> None:
    _usage_watcher_stop.set()
    _usage_watcher_wake.set()


keepalive_manager.set_cost_breaker_hook(_background_cost_breaker_hook)
keepalive_manager.set_post_sweep_hook(_post_keepalive_maintenance)

sniper_manager = SniperQueueManager(
    engine=engine,
    on_acquired=lambda acq: _on_sniper_acquired(acq, source="api_sniper"),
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
    on_acquired=lambda acq: _on_sniper_acquired(acq, source="web_sniper"),
    open_url_fn=None,
    auto_start_bridge=False,
)
web_sniper_manager.set_usage_event_hook(_handle_web_usage_event)


def _handle_auto_created_session(
    sess: Any, account: str = "", source: str = "colabhub"
) -> None:
    try:
        ep = str(getattr(sess, "endpoint", "") or "").strip()
        if not ep:
            return
        resolved_aid = resolve_account_id(load_settings(), account, strict=False) or ""
        hw_lbl = hardware_label(getattr(sess, "accelerator", "") or "")
        raw_shape = str(getattr(sess, "machine_shape", "") or "").upper()
        is_hm = raw_shape.endswith("HIGHMEM") or raw_shape == "HIGH_RAM"
        sh_lbl = "High-RAM" if is_hm else "Standard"
        ledger_manager.record_session_start(
            ep,
            session=str(getattr(sess, "name", "") or ep),
            account_id=resolved_aid,
            hardware=hw_lbl,
            shape=sh_lbl,
            rate_hourly=_lookup_catalog_rate_for_hardware(
                hw_lbl, high_mem=is_hm, account_id=resolved_aid
            ),
            source=source,
            specs=engine.get_cached_specs(ep, account_id=resolved_aid),
        )
    except Exception as exc:
        logger.debug("Recording auto-created session start skipped: %s", exc)


def _handle_auto_stopped_endpoint(endpoint: str, account: str = "") -> None:
    ep = (endpoint or "").strip()
    if not ep:
        return
    resolved_aid = resolve_account_id(load_settings(), account, strict=False) or ""
    terminal_pty_manager.close_for_endpoint(ep)
    watchdog_manager.clear_endpoint(ep)
    ssh_tunnel_manager.stop_endpoint(ep)
    drive_mount_manager.clear_endpoint(ep)
    web_sniper_manager.clear_endpoint(ep)
    gpu_lease_manager.clear_endpoint(ep)
    keepalive_manager.clear_telemetry(ep)
    invalidate_telemetry_cache()
    ledger_manager.close_runtime(ep, account_id=resolved_aid, stop_reason="auto_stop")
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
        resolved_aid = resolve_account_id(load_settings(), account, strict=False) or account
        gpu_lease_manager.check_mutation_allowed(
            ep,
            caller_owner=owner,
            force=force,
            action_label=action_label,
            account_id=resolved_aid,
        )
    return ep


engine._on_auto_create = _handle_auto_created_session  # type: ignore[attr-defined]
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
            raw_bal = raw.get("currentBalance")
            bal_val = (
                round(float(raw_bal), 2)
                if isinstance(raw_bal, (int, float)) and not isinstance(raw_bal, bool)
                else None
            )
            raw_rate = raw.get("consumptionRateHourly")
            rate_val = (
                round(float(raw_rate), 2)
                if isinstance(raw_rate, (int, float)) and not isinstance(raw_rate, bool)
                else 0.0
            )
            raw_cnt = raw.get("assignmentsCount")
            cnt_val = (
                int(raw_cnt)
                if isinstance(raw_cnt, (int, float)) and not isinstance(raw_cnt, bool)
                else 0
            )
            summary = {
                "authenticated": True,
                "balance": bal_val,
                "rate_hourly": rate_val,
                "assignments_count": cnt_val,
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

    cached_email = str(acct_settings.get("email") or "").strip()
    if cached_email and "@" in cached_email:
        email = cached_email
    elif resolved_aid and "@" in str(resolved_aid):
        email = str(resolved_aid)
    else:
        email = get_user_email(creds) or cached_email or resolved_aid

    with _snapshot_cache_lock:
        cloud_start_gen = _snapshot_cache_gen

    usage_data: Optional[dict[str, Any]] = None
    eligible_gpus: list[str] = []
    ineligible_gpus: list[str] = []
    eligible_tpus: list[str] = []
    assignments_data: list[dict[str, Any]] = []
    errors: list[str] = []
    auto_notice: Optional[str] = None

    # Create thread-local pooled sessions INSIDE each worker thread so AuthorizedSessions are never shared across threads
    def _run_ccu() -> dict[str, Any]:
        session_ccu, _ = create_colab_client(
            creds, account_id=resolved_aid, pool_slot="ccu"
        )
        return fetch_raw_ccu_info(
            session_ccu,
            8.0,
            creds=creds,
            account_id=resolved_aid,
            max_retries=3,
            total_budget=15.0,
            pool_slot="ccu",
        )

    def _run_assign() -> list[Any]:
        _, client_assign = create_colab_client(
            creds, account_id=resolved_aid, pool_slot="assignments"
        )
        return list_assignments_with_retry(
            client_assign,
            creds=creds,
            account_id=resolved_aid,
            max_retries=2,
            total_budget=15.0,
            pool_slot="assignments",
        )

    # Fetch CCU usage and active runtimes CONCURRENTLY over independent thread-local keep-alive sessions
    fut_ccu = _cloud_io_pool.submit(_run_ccu)
    fut_assign = _cloud_io_pool.submit(_run_assign)

    try:
        raw_ccu = fut_ccu.result(timeout=_CLOUD_IO_RESULT_TIMEOUT_SEC)
        raw_bal = raw_ccu.get("currentBalance")
        has_bal = isinstance(raw_bal, (int, float)) and not isinstance(raw_bal, bool)
        balance = round(float(raw_bal), 2) if has_bal else None
        raw_rate = raw_ccu.get("consumptionRateHourly")
        rate = (
            round(float(raw_rate), 2)
            if isinstance(raw_rate, (int, float)) and not isinstance(raw_rate, bool)
            else 0.0
        )
        raw_cnt = raw_ccu.get("assignmentsCount")
        assignments_count = (
            int(raw_cnt)
            if isinstance(raw_cnt, (int, float)) and not isinstance(raw_cnt, bool)
            else 0
        )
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
    except TimeoutError as exc:
        fut_ccu.cancel()
        logger.warning("Timed out fetching Colab CCU info: %s", exc)
        errors.append(f"用量查询失败：{format_network_error(exc)}")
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
        assignments = fut_assign.result(timeout=_CLOUD_IO_RESULT_TIMEOUT_SEC)
        active_eps = {a.endpoint for a in assignments}
        with _snapshot_cache_lock:
            cloud_still_fresh = _snapshot_cache_gen == cloud_start_gen
        if cloud_still_fresh:
            engine.prune_specs_cache(active_eps, account_id=resolved_aid)
            drive_mount_manager.prune_endpoints(active_eps, account_id=resolved_aid)
            ssh_tunnel_manager.prune_endpoints(active_eps, account_id=resolved_aid)

        # Serve fresh/warm telemetry immediately (0ms) and refresh stale entries asynchronously;
        # when cached_specs already exist for a VM, avoid blocking 2.5s on cold Jupyter proxy handshakes.
        telemetry_map: dict[str, dict[str, Any]] = {}
        cold_assignments = []
        for a in assignments:
            cached_tel, tel_age = get_cached_jupyter_telemetry_with_age(a.runtime_proxy_info.url)
            ka_tel = keepalive_manager.get_cached_telemetry(a.endpoint)
            if cached_tel is not None and tel_age < TELEMETRY_FRESH_TTL_SEC:
                telemetry_map[a.endpoint] = cached_tel
            elif cached_tel is not None and tel_age < TELEMETRY_STALE_MAX_SEC:
                telemetry_map[a.endpoint] = cached_tel
                refresh_jupyter_telemetry_async(
                    a.runtime_proxy_info.url,
                    a.runtime_proxy_info.token,
                    timeout=3.0,
                    include_kernels=True,
                )
            elif ka_tel:
                telemetry_map[a.endpoint] = ka_tel
                refresh_jupyter_telemetry_async(
                    a.runtime_proxy_info.url,
                    a.runtime_proxy_info.token,
                    timeout=3.0,
                    include_kernels=True,
                )
            elif engine.get_cached_specs(a.endpoint, account_id=resolved_aid):
                telemetry_map[a.endpoint] = {}
                refresh_jupyter_telemetry_async(
                    a.runtime_proxy_info.url,
                    a.runtime_proxy_info.token,
                    timeout=3.0,
                    include_kernels=True,
                )
            else:
                cold_assignments.append(a)

        if cold_assignments:
            futs = {
                a.endpoint: _cloud_io_pool.submit(
                    fetch_jupyter_telemetry,
                    a.runtime_proxy_info.url,
                    a.runtime_proxy_info.token,
                    2.5,
                    include_kernels=True,
                    use_cache=True,
                )
                for a in cold_assignments
            }
            deadline = time.monotonic() + 2.8
            for ep, fut in futs.items():
                try:
                    rem = max(0.1, deadline - time.monotonic())
                    telemetry_map[ep] = fut.result(timeout=rem) or {}
                except Exception:
                    telemetry_map[ep] = keepalive_manager.get_cached_telemetry(ep) or {}

        for a in assignments:
            hw_label = hardware_label(a.accelerator.value)
            local = local_by_endpoint.get(a.endpoint)
            telem = telemetry_map.get(a.endpoint) or {}
            telem_kstat = str(telem.get("kernel_status") or "").strip().lower()
            if not telem_kstat:
                ka_tel = keepalive_manager.get_cached_telemetry(a.endpoint) or {}
                telem_kstat = str(ka_tel.get("kernel_status") or "").strip().lower()
            if (local and local.running) or telem_kstat == "busy":
                kernel_status = "busy"
            elif telem_kstat in ("starting", "idle", "ready"):
                kernel_status = telem_kstat
            elif local and local.kernel_id:
                kernel_status = "idle"
            else:
                kernel_status = "ready"

            last_exec_str = None
            if local and local.last_execution:
                src, _, ts = local.last_execution
                last_exec_str = f"{src} @ {ts}"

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
    except TimeoutError as exc:
        fut_assign.cancel()
        assignments_failed = True
        logger.warning("Timed out listing Colab assignments: %s", exc)
        errors.append(f"实例列表查询失败：{format_network_error(exc)}")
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


def _compose_snapshot_from_cached_cloud(
    cloud: dict[str, Any],
    accounts_overview: dict[str, Any],
    *,
    viewed_aid: Optional[str],
    notice: Optional[str] = None,
    syncing: bool = False,
    from_cache: bool = True,
    cache_age_seconds: Optional[float] = None,
) -> dict[str, Any]:
    """Assemble a complete dashboard snapshot in ~5ms by overlaying 100% live local state onto cached cloud data."""
    settings = load_settings()
    acct_settings = get_account_settings(settings, viewed_aid)
    prefs = collect_preferences(settings, account_id=viewed_aid or "")
    update_info = check_for_updates(manual=False, non_blocking=True)

    # Refresh renewal & pricing catalog locally (pure CPU, ~0.2ms) so billing/observed-rate edits show instantly
    cloud_out = copy.deepcopy(cloud)
    cloud_out["account_label"] = str(acct_settings.get("label") or "").strip() if viewed_aid else ""
    usage_obj = cloud_out.get("usage") if isinstance(cloud_out.get("usage"), dict) else None
    bal_val = usage_obj.get("balance") if isinstance(usage_obj, dict) else None
    renewal = compute_renewal_info(acct_settings)
    if isinstance(bal_val, (int, float)):
        renewal["next_expiring"] = compute_expiring_info(acct_settings, float(bal_val))
    cloud_out["renewal"] = renewal

    base_catalog, pricing_meta = load_pricing_catalog(force_remote=False)
    merged_catalog, obs_count = build_merged_catalog(
        base_catalog,
        pricing_meta["source"],
        settings,
        list(cloud_out.get("eligible_gpus") or []),
        list(cloud_out.get("ineligible_gpus") or []),
        list(cloud_out.get("eligible_tpus") or []),
        account_id=viewed_aid,
    )
    pricing_meta["observed_count"] = obs_count
    pricing_meta["models_synced_at"] = (cloud_out.get("pricing_meta") or {}).get("models_synced_at") or datetime.now(timezone.utc).isoformat()
    cloud_out["hardware_catalog"] = merged_catalog
    cloud_out["pricing_meta"] = pricing_meta

    local_by_endpoint = {}
    try:
        store = open_state_store(viewed_aid)
        local_by_endpoint = {s.endpoint: s for s in store.list().values()}
    except Exception:
        pass

    assignments = cloud_out.get("assignments") or []
    # Never pass stale cached active_endpoints into list_leases(), or cached SWR snapshots
    # will silently prune newly acquired live GPU leases from gpu_leases.json!
    live_leases = gpu_lease_manager.list_leases(
        active_endpoints=None,
        account_id=viewed_aid or "",
        filter_by_account=bool(viewed_aid),
    )
    wd_status = watchdog_manager.get_status(account_id=viewed_aid or "")
    wd_policies = wd_status.get("policies") if isinstance(wd_status.get("policies"), dict) else {}
    wd_pending_by_ep = {
        str(w.get("endpoint") or ""): w
        for w in (wd_status.get("pending_shutdowns") or [])
        if isinstance(w, dict) and w.get("endpoint")
    }
    wd_default_cap = float(wd_status.get("default_spending_cap_cu") or 0.0)
    wd_balance_floor = float(wd_status.get("balance_floor_cu") or 0.0)
    wd_default_keep_paths = normalize_keep_paths(wd_status.get("default_keep_paths") or "")
    wd_default_keep_dest = str(wd_status.get("default_keep_dest_dir") or DEFAULT_KEEP_DEST_DIR)
    wd_default_keep_local = str(wd_status.get("default_keep_local_dir") or "").strip()

    for a in assignments:
        if not isinstance(a, dict):
            continue
        ep = str(a.get("endpoint") or "")
        local = local_by_endpoint.get(ep)
        telem = keepalive_manager.get_cached_telemetry(ep) or {}
        cached_tel_live, _ = get_cached_jupyter_telemetry_with_age(str(a.get("proxy_url") or ""))
        live_kstat = str(
            (cached_tel_live or {}).get("kernel_status") or telem.get("kernel_status") or ""
        ).strip().lower()
        if local:
            a["name"] = local.name
            a["kernel_id"] = local.kernel_id
            a["running_task"] = local.running
        if (local and local.running) or live_kstat == "busy":
            a["kernel_status"] = "busy"
        elif live_kstat in ("starting", "idle", "ready"):
            a["kernel_status"] = live_kstat
        elif local:
            a["kernel_status"] = "idle" if local.kernel_id else "ready"
        cached_specs = engine.get_cached_specs(ep, account_id=viewed_aid) or a.get("specs")
        a["specs"] = _merge_live_telemetry_into_specs(cached_specs, telem)
        a["drive_mounted"] = drive_mount_manager.get_mounted_path(ep)
        a["drive_info"] = drive_mount_manager.get_mount_info(ep)
        a["drive_mount_job"] = drive_mount_manager.get_job_for_endpoint(ep)
        a["lease"] = live_leases.get(ep)
        prev_wd = a.get("watchdog") if isinstance(a.get("watchdog"), dict) else {}
        pol_view = wd_policies.get(ep)
        pend = wd_pending_by_ep.get(ep)
        eff_cap = float((pol_view or {}).get("spending_cap_cu") or 0.0) or wd_default_cap
        if pol_view is not None:
            wd_view: Optional[dict[str, Any]] = dict(pol_view)
            if eff_cap > 0 and not wd_view.get("spending_cap_cu"):
                wd_view["spending_cap_cu"] = eff_cap
            if eff_cap > 0 or wd_balance_floor > 0:
                wd_view["enabled"] = True
            if "session_spent_cu" in prev_wd:
                wd_view["session_spent_cu"] = prev_wd["session_spent_cu"]
        elif eff_cap > 0 or wd_balance_floor > 0 or pend is not None:
            wd_view = {
                "enabled": True,
                "endpoint": ep,
                "session": str(a.get("name") or ep),
                "max_runtime_minutes": 0,
                "remaining_minutes": 0 if pend is not None else None,
                "deadline_iso": "",
                "idle_stop_minutes": 0,
                "spending_cap_cu": eff_cap,
                "keep_paths": wd_default_keep_paths,
                "keep_dest_dir": wd_default_keep_dest,
                "keep_local_dir": wd_default_keep_local,
            }
            if "session_spent_cu" in prev_wd:
                wd_view["session_spent_cu"] = prev_wd["session_spent_cu"]
        else:
            wd_view = None
        if wd_view is not None:
            if pend is not None:
                wd_view["warning_countdown_sec"] = pend.get("remaining_sec")
                wd_view["warning_reason"] = pend.get("reason")
                if pend.get("lease_owner"):
                    wd_view["lease_owner"] = pend["lease_owner"]
            else:
                wd_view.pop("warning_countdown_sec", None)
                wd_view.pop("warning_reason", None)
                wd_view.pop("lease_owner", None)
        a["watchdog"] = wd_view
        hw = a.get("hardware")
        cat = merged_catalog.get(hw) if hw else None
        if cat:
            a["estimated_specs"] = cat
            use_hm = (
                a.get("shape") == "High-RAM"
                and cat.get("supports_high_mem")
                and cat.get("rate_high_mem") is not None
            )
            a["rate_hourly"] = cat["rate_high_mem"] if use_hm else cat.get("rate_standard")
            a["rate_source"] = cat["rate_high_mem_source"] if use_hm else cat.get("rate_standard_source")

    alerts = evaluate_alerts(assignments, usage_obj, prefs, account_id=viewed_aid)
    active_jobs_list = detached_job_manager.list_jobs(account=viewed_aid or "", limit=15)

    # Refresh accounts.items & active_id from live settings so sign-out/add/rename never show stale accounts
    accts_out = copy.deepcopy(accounts_overview) if isinstance(accounts_overview, dict) else {}
    live_registered = list_registered_accounts(settings)
    live_active_id = get_active_account_id(settings) or viewed_aid
    cached_items_by_id = {
        str(item.get("id")): item
        for item in (accts_out.get("items") or [])
        if isinstance(item, dict) and item.get("id")
    }
    refreshed_items: list[dict[str, Any]] = []
    refreshed_total_bal = 0.0
    for reg in live_registered:
        rid = reg["id"]
        prev_item = cached_items_by_id.get(rid)
        if prev_item is not None:
            merged_item = {
                **prev_item,
                "id": rid,
                "email": reg.get("email") or prev_item.get("email") or rid,
                "label": reg.get("label") or "",
                "active": rid == live_active_id,
            }
        else:
            merged_item = {
                **reg,
                "active": rid == live_active_id,
                "authenticated": has_account_token(rid),
                "balance": None,
                "rate_hourly": 0.0,
                "assignments_count": 0,
                "error": None,
            }
        if isinstance(merged_item.get("balance"), (int, float)):
            refreshed_total_bal += float(merged_item["balance"])
        refreshed_items.append(merged_item)
    valid_reg_ids = {r["id"] for r in live_registered}
    refreshed_burning = [
        b
        for b in (accts_out.get("other_burning_accounts") or [])
        if isinstance(b, dict) and b.get("id") in valid_reg_ids and b.get("id") != viewed_aid
    ]
    accts_out["active_id"] = live_active_id
    accts_out["count"] = len(refreshed_items)
    accts_out["items"] = refreshed_items
    accts_out["total_balance"] = round(refreshed_total_bal, 2)
    accts_out["other_burning_accounts"] = refreshed_burning
    accts_out["other_active_count"] = sum(
        max(int(b.get("assignments_count") or 0), 1 if float(b.get("rate_hourly") or 0.0) > 0 else 0)
        for b in refreshed_burning
    )
    accts_out["other_rate_hourly"] = round(
        sum(float(b.get("rate_hourly") or 0.0) for b in refreshed_burning), 2
    )

    proxy_state = inspect_proxy_state(collect_proxy_config(settings), include_secrets=False)
    snap: dict[str, Any] = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "cloud": cloud_out,
        "accounts": accts_out,
        "preferences": prefs,
        "alerts": alerts,
        "keepalive": keepalive_manager.get_status(),
        "watchdog": wd_status,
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
        "notice": notice,
        "syncing": syncing,
        "from_cache": from_cache,
    }
    if cache_age_seconds is not None:
        snap["cache_age_seconds"] = round(float(cache_age_seconds), 1)
    return snap


def _collect_snapshot_live(
    notice: Optional[str] = None,
    force_pricing_refresh: bool = False,
    force_update_check: bool = False,
    account: str = "",
    force_all_accounts: bool = False,
) -> dict[str, Any]:
    with _snapshot_cache_lock:
        start_gen = _snapshot_cache_gen

    cloud, auto_notice, viewed_aid = _collect_colab_cloud(
        force_pricing_refresh=force_pricing_refresh,
        account=account,
    )
    with _snapshot_cache_lock:
        stale_in_flight = _snapshot_cache_gen != start_gen

    settings = load_settings()
    update_info = check_for_updates(
        manual=force_update_check, non_blocking=not force_update_check
    )
    prefs = collect_preferences(settings, account_id=viewed_aid or "")
    active_jobs_list = detached_job_manager.list_jobs(account=viewed_aid or "", limit=15)
    active_job_eps = {
        str(j.get("endpoint") or "")
        for j in active_jobs_list
        if j.get("status") == "running"
    }

    # Only update alerts/ledger/watchdog/cache when authenticated, list_assignments succeeded,
    # AND no mutation invalidated the snapshot generation while this refresh was in flight!
    wd_notice = None
    if cloud.get("authenticated") and not cloud.get("assignments_failed") and not stale_in_flight:
        alerts = evaluate_alerts(
            cloud.get("assignments") or [],
            cloud.get("usage"),
            prefs,
            account_id=viewed_aid,
        )
        _mark_live_usage_poll()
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
            stopped_trigs = [t for t in wd_eval["triggered"] if t.get("stopped")]
            stopped_eps = [str(t.get("endpoint") or "") for t in stopped_trigs]
            cur_bal = (cloud.get("usage") or {}).get("balance") if isinstance(cloud.get("usage"), dict) else None
            for trig in stopped_trigs:
                ep = str(trig.get("endpoint") or "")
                terminal_pty_manager.close_for_endpoint(ep)
                ssh_tunnel_manager.stop_endpoint(ep)
                drive_mount_manager.clear_endpoint(ep)
                web_sniper_manager.clear_endpoint(ep)
                gpu_lease_manager.clear_endpoint(ep)
                keepalive_manager.clear_telemetry(ep)
                invalidate_telemetry_cache()
                ledger_manager.close_runtime(
                    ep,
                    account_id=viewed_aid or "",
                    stop_reason=map_watchdog_stop_reason(str(trig.get("reason") or "")),
                    balance_val=cur_bal,
                )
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
            active_endpoints=None,
            account_id=viewed_aid or "",
            filter_by_account=bool(viewed_aid),
        )
        for a in cloud.get("assignments") or []:
            ep = str(a.get("endpoint") or "")
            a["lease"] = live_leases.get(ep)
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
    if not stale_in_flight:
        _save_snapshot_cache(viewed_aid, cloud, accounts_overview, expected_gen=start_gen)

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
        "syncing": False,
        "from_cache": False,
    }


def _start_single_flight_refresh(account: str = "") -> Future[dict[str, Any]]:
    settings = load_settings()
    resolved_aid = resolve_account_id(settings, account, strict=False)
    target_account = resolved_aid or account
    sf_key = _snapshot_cache_key(resolved_aid)
    with _inflight_lock:
        existing = _inflight_refreshes.get(sf_key)
        if existing is not None and not existing.done():
            return existing
        fut: Future[dict[str, Any]] = Future()
        _inflight_refreshes[sf_key] = fut

    def _runner() -> None:
        try:
            snap = _collect_snapshot_live(
                notice=None,
                force_pricing_refresh=False,
                force_update_check=False,
                account=target_account,
                force_all_accounts=False,
            )
            fut.set_result(snap)
        except Exception as exc:
            fut.set_exception(exc)
        finally:
            with _inflight_lock:
                if _inflight_refreshes.get(sf_key) is fut:
                    _inflight_refreshes.pop(sf_key, None)

    # Dedicated snapshot pool prevents parent runners from ever deadlocking on child _cloud_io_pool tasks
    _snapshot_refresh_pool.submit(_runner)
    return fut


def _collect_snapshot(
    notice: Optional[str] = None,
    force_pricing_refresh: bool = False,
    force_update_check: bool = False,
    account: str = "",
    force_all_accounts: bool = False,
    *,
    prefer_cached_cloud: bool = False,
    instant_swr: bool = False,
) -> dict[str, Any]:
    # Fast path 1: Local-only mutations (settings, secrets, watchdog policy, leases, etc.)
    if (
        prefer_cached_cloud
        and not force_pricing_refresh
        and not force_update_check
        and not force_all_accounts
    ):
        settings = load_settings()
        resolved_aid = resolve_account_id(settings, account, strict=False)
        if resolved_aid and has_account_token(resolved_aid):
            cached = _load_snapshot_cache(resolved_aid, allow_disk=True)
            if cached is not None:
                c_dict, a_dict, age_sec, from_mem = cached
                if from_mem and age_sec < LOCAL_MUTATION_CLOUD_TTL_SEC:
                    return _compose_snapshot_from_cached_cloud(
                        c_dict,
                        a_dict,
                        viewed_aid=resolved_aid,
                        notice=notice,
                        syncing=False,
                        from_cache=True,
                        cache_age_seconds=age_sec,
                    )

    # Fast path 2: Instant-open stale-while-revalidate for open_colabhub()
    if (
        instant_swr
        and not force_pricing_refresh
        and not force_update_check
        and not force_all_accounts
    ):
        settings = load_settings()
        resolved_aid = resolve_account_id(settings, account, strict=False)
        if resolved_aid and has_account_token(resolved_aid):
            cached = _load_snapshot_cache(resolved_aid, allow_disk=True)
            if cached is not None:
                c_dict, a_dict, age_sec, from_mem = cached
                if from_mem and age_sec < SNAPSHOT_FRESH_TTL_SEC:
                    return _compose_snapshot_from_cached_cloud(
                        c_dict,
                        a_dict,
                        viewed_aid=resolved_aid,
                        notice=notice,
                        syncing=False,
                        from_cache=True,
                        cache_age_seconds=age_sec,
                    )
                # Return instant cached snapshot (<10ms) and kick off single-flight background refresh
                _start_single_flight_refresh(account=resolved_aid or account)
                return _compose_snapshot_from_cached_cloud(
                    c_dict,
                    a_dict,
                    viewed_aid=resolved_aid,
                    notice=notice,
                    syncing=True,
                    from_cache=True,
                    cache_age_seconds=age_sec,
                )

    # Single-flight coalescing for standard live refreshes (joins background refresh started by open_colabhub!)
    can_coalesce = (
        not force_pricing_refresh
        and not force_update_check
        and not force_all_accounts
        and not notice
    )
    if can_coalesce:
        settings = load_settings()
        resolved_aid = resolve_account_id(settings, account, strict=False)
        target_account = resolved_aid or account
        sf_key = _snapshot_cache_key(resolved_aid)
        existing_fut: Optional[Future[dict[str, Any]]] = None
        owned_fut: Optional[Future[dict[str, Any]]] = None
        with _inflight_lock:
            existing = _inflight_refreshes.get(sf_key)
            if existing is not None and not existing.done():
                existing_fut = existing
            else:
                owned_fut = Future()
                _inflight_refreshes[sf_key] = owned_fut
        if existing_fut is not None:
            try:
                return copy.deepcopy(existing_fut.result(timeout=_SINGLE_FLIGHT_WAIT_TIMEOUT_SEC))
            except TimeoutError as exc:
                with _inflight_lock:
                    if _inflight_refreshes.get(sf_key) is existing_fut:
                        _inflight_refreshes.pop(sf_key, None)
                raise TimeoutError("刷新云端快照超时，请检查网络或代理后重试") from exc
        assert owned_fut is not None
        try:
            snap = _collect_snapshot_live(
                notice=None,
                force_pricing_refresh=False,
                force_update_check=False,
                account=target_account,
                force_all_accounts=False,
            )
            owned_fut.set_result(snap)
            return snap
        except Exception as exc:
            owned_fut.set_exception(exc)
            raise
        finally:
            with _inflight_lock:
                if _inflight_refreshes.get(sf_key) is owned_fut:
                    _inflight_refreshes.pop(sf_key, None)

    return _collect_snapshot_live(
        notice=notice,
        force_pricing_refresh=force_pricing_refresh,
        force_update_check=force_update_check,
        account=account,
        force_all_accounts=force_all_accounts,
    )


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
    global _html_cache_sig, _html_cache_content
    override = os.environ.get("COLABHUB_APP_HTML")
    path = Path(override) if override else DEFAULT_HTML_PATH
    try:
        st = path.stat()
    except OSError:
        return (
            "<!doctype html><html><body style='font-family:system-ui;padding:20px'>"
            "<h3>ColabHub UI not built</h3><p>Run <code>cd ui && npm install && npm run build</code>.</p>"
            "</body></html>"
        )
    sig = (str(path), st.st_mtime_ns, st.st_size)
    with _html_cache_lock:
        if _html_cache_sig == sig and _html_cache_content:
            return _html_cache_content
    html = path.read_text(encoding="utf-8")
    with _html_cache_lock:
        _html_cache_sig = sig
        _html_cache_content = html
    return html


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
            snap = await asyncio.to_thread(_collect_snapshot, notice, prefer_cached_cloud=True)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=notice)],
                structuredContent={"ok": True, "secret": res, "secrets": snap["secrets"], "snapshot": snap},
            )
        if act == "toggle":
            res = await asyncio.to_thread(toggle_secret, name, enabled)
            notice = f"密钥 {res['name']} 已{'启用静默注入' if res['enabled'] else '暂停注入'}"
            snap = await asyncio.to_thread(_collect_snapshot, notice, prefer_cached_cloud=True)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=notice)],
                structuredContent={"ok": True, "secret": res, "secrets": snap["secrets"], "snapshot": snap},
            )
        if act == "delete":
            res = await asyncio.to_thread(delete_secret, name)
            notice = f"已从系统钥匙串移除密钥 {res['name']}"
            snap = await asyncio.to_thread(_collect_snapshot, notice, prefer_cached_cloud=True)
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
            _invalidate_snapshot_cache(None, clear_disk=True)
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
            snap = await asyncio.to_thread(
                _collect_snapshot, f"已更新账号备注为「{disp}」", prefer_cached_cloud=True
            )
            return _tool_result(snap)
        except Exception as exc:
            return _error_result(str(exc))
    if act == "sign_out":
        try:
            removed_id, next_active = await asyncio.to_thread(sign_out, account)
            if removed_id:
                drive_mount_manager.cancel_for_account(removed_id)
                watchdog_manager.clear_for_account(removed_id)
            _invalidate_accounts_cache()
            _invalidate_snapshot_cache(None, clear_disk=True)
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
                _collect_snapshot,
                f"已更新默认 Drive 挂载配置：{drv_note} · {ro_note}",
                prefer_cached_cloud=True,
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
        snap = await asyncio.to_thread(_collect_snapshot, prefer_cached_cloud=True)
        return _tool_result(snap)
    if act == "reset_observed":
        def _clear_obs(s: dict[str, Any]) -> None:
            s.pop("observed_rates", None)
            bucket = get_mutable_account_bucket(s, None)
            bucket.pop("observed_rates", None)

        await asyncio.to_thread(update_settings, _clear_obs)
        snap = await asyncio.to_thread(_collect_snapshot, "已重置实测费率缓存", prefer_cached_cloud=True)
        return _tool_result(snap)
    if act == "clear_history":
        await asyncio.to_thread(update_settings, lambda s: s.__setitem__("console_history", []))
        snap = await asyncio.to_thread(_collect_snapshot, "已清空控制台执行历史", prefer_cached_cloud=True)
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
        if (
            quiet_hours_enabled is not None
            or quiet_hours_start is not None
            or quiet_hours_end is not None
        ):
            def _bg_sync_quiet_hours() -> None:
                try:
                    watchdog_manager.sync_quiet_hours_to_active_vms()
                except Exception as q_exc:
                    logger.debug("Background quiet-hours VM sync warning: %s", q_exc)

            threading.Thread(
                target=_bg_sync_quiet_hours, daemon=True, name="colabhub-quiet-sync"
            ).start()
        snap = await asyncio.to_thread(_collect_snapshot, "设置已保存", prefer_cached_cloud=True)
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
                _collect_snapshot,
                "已轮换本地 Web 桥接 Token，请同步更新 Chrome 扩展或 Webhook URL",
                prefer_cached_cloud=True,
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
            _stop_usage_watcher()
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
        sniper_manager.restore_from_disk()
    except Exception as exc:
        logger.warning("CLI Sniper state restore warning: %s", exc)
    try:
        web_sniper_manager.restore_from_disk()
    except Exception as exc:
        logger.warning("Web Sniper state restore warning: %s", exc)
    keepalive_manager.start()
    _start_usage_watcher()

    # Defer non-critical Keychain/log/SSH/Drive background restores so MCP stdio binds immediately
    def _deferred_startup() -> None:
        try:
            warm_secrets_cache()
        except Exception:
            pass
        try:
            ledger_manager.ensure_archive_ready()
        except Exception as exc:
            logger.warning("Usage ledger archive migration warning: %s", exc)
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
            check_and_notify_on_startup()
        except Exception:
            pass

    threading.Thread(target=_deferred_startup, daemon=True, name="colabhub-startup").start()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
