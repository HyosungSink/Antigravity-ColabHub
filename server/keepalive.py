"""4-minute independent cross-account silent WebSocket keep-alive daemon.

Continues running in the MCP Server background even after the MCP App panel closes:
- Staggers sweeps by 400ms across all connected Keychain accounts every 4 minutes.
- For each active runtime, queries /api/kernels (auto-starting python3 if none exist),
  touches /api/colab/resources & /api/sessions, then opens a pure-Python RFC 6455
  WebSocket routed through ColabHub's no-TUN proxy engine:
    * idle kernel -> silent execute_request (`_agy_keepalive = 1`, store_history=False)
                     genuinely refreshes Jupyter `last_activity` and resets ~90m timeout.
    * busy kernel -> `kernel_info_request` probe only (zero disruption to training).
"""

from __future__ import annotations

import contextlib
import inspect
import json
import logging
import os
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from alerts import mark_endpoint_active
from auth_adapter import (
    create_colab_client,
    create_proxied_session,
    list_assignments_with_retry,
    load_credentials_for_account,
)
from proxy_tunnel import open_rfc6455_websocket, resolve_effective_proxy
from settings import (
    collect_preferences,
    collect_proxy_config,
    get_data_dir,
    has_any_balance_floor,
    list_registered_accounts,
    load_settings,
    log_file_path,
    resolve_account_id,
    update_settings,
)

logger = logging.getLogger("colabhub.keepalive")

KEEPALIVE_INTERVAL_SECONDS = 240  # 4 minutes
MAX_RECENT_EVENTS = 25
MAX_LOG_FILE_BYTES = 5 * 1024 * 1024  # Rotate colabhub.log at 5 MiB
MAX_TELEMETRY_CACHE_SIZE = 64
_log_rotate_lock = threading.Lock()


def append_hub_log(level: str, tag: str, message: str) -> None:
    try:
        from secrets_vault import scrub_secrets

        safe_msg = scrub_secrets(str(message or ""))
    except Exception:
        safe_msg = str(message or "")
    ts = datetime.now(timezone.utc).isoformat()
    line = f"[{ts}] [{level.upper()}] [{tag}] {safe_msg}\n"
    try:
        lp = log_file_path()
        with _log_rotate_lock:
            try:
                if lp.is_file() and lp.stat().st_size >= MAX_LOG_FILE_BYTES:
                    rotated = lp.with_suffix(".log.1")
                    os.replace(lp, rotated)
            except OSError:
                pass
            with lp.open("a", encoding="utf-8") as fh:
                fh.write(line)
    except OSError:
        pass


def touch_kernel_via_websocket(
    base_url: str,
    proxy_token: str,
    kernel: dict[str, Any],
    *,
    timeout: float = 6.0,
    ws_opener: Callable[..., Any] = open_rfc6455_websocket,
) -> dict[str, Any]:
    """Send silent heartbeat to an idle kernel or kernel_info probe to a busy kernel."""
    kid = str(kernel.get("id") or "").strip()
    if not kid:
        return {"ok": False, "mode": "unsupported", "error": "missing_kernel_id"}

    exec_state = str(kernel.get("execution_state") or "").strip().lower()
    is_idle = exec_state == "idle"
    mode = "execute_silent" if is_idle else "kernel_info"
    session_id = str(uuid.uuid4())
    ws_base = base_url.rstrip("/")
    if ws_base.startswith("https://"):
        ws_base = "wss://" + ws_base[8:]
    elif ws_base.startswith("http://"):
        ws_base = "ws://" + ws_base[7:]
    ws_url = f"{ws_base}/api/kernels/{kid}/channels?session_id={session_id}"

    cfg = collect_proxy_config(load_settings())
    eff = resolve_effective_proxy(cfg)
    proxy_url = eff["proxy_url"] or None
    bypass_csv = eff["bypass"]

    ws = None
    try:
        ws_kwargs: dict[str, Any] = {
            "proxy_url": proxy_url,
            "bypass_csv": bypass_csv,
            "headers": {
                "X-Colab-Runtime-Proxy-Token": proxy_token,
                "X-Colab-Client-Agent": "colab-cli",
            },
            "timeout": timeout,
            "fallback_direct_on_error": (eff["mode"] in ("system", "auto_local")),
        }
        fb_proxies = eff.get("fallback_proxies") or []
        if fb_proxies:
            try:
                params = inspect.signature(ws_opener).parameters
                if "fallback_proxies" in params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                ):
                    ws_kwargs["fallback_proxies"] = fb_proxies
            except (TypeError, ValueError):
                pass
        ws = ws_opener(ws_url, **ws_kwargs)
        msg_id = str(uuid.uuid4())
        now_iso = datetime.now(timezone.utc).isoformat()
        if is_idle:
            payload = {
                "header": {
                    "msg_id": msg_id,
                    "session": session_id,
                    "username": "colabhub-keepalive",
                    "date": now_iso,
                    "msg_type": "execute_request",
                    "version": "5.3",
                },
                "parent_header": {},
                "metadata": {},
                "content": {
                    "code": "_agy_keepalive = 1",
                    "silent": True,
                    "store_history": False,
                    "user_expressions": {},
                    "allow_stdin": False,
                    "stop_on_error": False,
                },
                "channel": "shell",
            }
        else:
            payload = {
                "header": {
                    "msg_id": msg_id,
                    "session": session_id,
                    "username": "colabhub-keepalive",
                    "date": now_iso,
                    "msg_type": "kernel_info_request",
                    "version": "5.3",
                },
                "parent_header": {},
                "metadata": {},
                "content": {},
                "channel": "shell",
            }

        ws.send_text(json.dumps(payload))
        if exec_state == "busy":
            # Busy kernels queue FIFO shell replies behind running training cells;
            # never block 6s or mark keepalive unhealthy when WS connected and kernel is busy.
            busy_deadline = time.monotonic() + min(0.5, max(0.05, float(timeout)))
            while time.monotonic() < busy_deadline:
                rem = min(0.25, max(0.05, busy_deadline - time.monotonic()))
                try:
                    raw = ws.recv_text(timeout=rem)
                except Exception:
                    return {"ok": True, "mode": mode, "status": "busy_connected"}
                if raw is None:
                    return {"ok": True, "mode": mode, "status": "busy_connected"}
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                parent_id = (msg.get("parent_header") or {}).get("msg_id")
                mtype = msg.get("msg_type") or (msg.get("header") or {}).get("msg_type")
                if parent_id == msg_id and mtype in ("execute_reply", "kernel_info_reply"):
                    status = (msg.get("content") or {}).get("status") or "ok"
                    return {"ok": True, "mode": mode, "status": status}
            return {"ok": True, "mode": mode, "status": "busy_connected"}

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            rem = max(0.2, deadline - time.monotonic())
            raw = ws.recv_text(timeout=rem)
            if raw is None:
                return {"ok": False, "mode": mode, "error": "ws_closed"}
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            parent_id = (msg.get("parent_header") or {}).get("msg_id")
            mtype = msg.get("msg_type") or (msg.get("header") or {}).get("msg_type")
            if parent_id == msg_id and mtype in ("execute_reply", "kernel_info_reply"):
                status = (msg.get("content") or {}).get("status") or "ok"
                return {"ok": True, "mode": mode, "status": status}
        return {"ok": False, "mode": mode, "error": "ws_timeout"}
    except Exception as exc:
        return {"ok": False, "mode": mode, "error": str(exc)}
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass


def ping_runtime_keepalive(
    proxy_url: str,
    proxy_token: str,
    endpoint: str = "",
    *,
    account_id: Optional[str] = None,
    session_factory: Callable[[], Any] = create_proxied_session,
    ws_opener: Callable[..., Any] = open_rfc6455_websocket,
) -> dict[str, Any]:
    """Perform HTTP + Jupyter Kernel WebSocket heartbeat on a single Colab runtime."""
    if not proxy_url or not proxy_token:
        return {"ok": False, "endpoint": endpoint, "error": "missing_proxy_info"}

    base = proxy_url.rstrip("/")
    headers = {
        "X-Colab-Runtime-Proxy-Token": proxy_token,
        "X-Colab-Client-Agent": "colab-cli",
        "Content-Type": "application/json",
    }
    sess = session_factory()
    kernels: list[dict[str, Any]] = []
    ws_result: Optional[dict[str, Any]] = None
    jupyter_status: Optional[dict[str, Any]] = None
    resources: Optional[dict[str, Any]] = None
    k_http_ok = False
    st_http_ok = False
    http_err = ""

    try:
        k_res = sess.get(f"{base}/api/kernels", headers=headers, timeout=7.0)
        if k_res.ok:
            k_http_ok = True
            parsed = k_res.json()
            if isinstance(parsed, list):
                kernels = parsed
            if not kernels:
                created = sess.post(
                    f"{base}/api/kernels",
                    headers=headers,
                    json={"name": "python3"},
                    timeout=8.0,
                )
                if created.ok:
                    k_obj = created.json()
                    if isinstance(k_obj, dict) and k_obj.get("id"):
                        kernels = [k_obj]
        else:
            http_err = f"kernels HTTP {getattr(k_res, 'status_code', '?')}"

        try:
            r_res = sess.get(f"{base}/api/colab/resources", headers=headers, timeout=7.0)
            if r_res.ok:
                txt = r_res.text.lstrip()
                if txt.startswith(")]}'"):
                    txt = txt[4:].lstrip()
                resources = json.loads(txt)
        except Exception:
            pass
        try:
            sess.get(f"{base}/api/sessions", headers=headers, timeout=6.0)
        except Exception:
            pass

        if kernels:
            target_k = next(
                (k for k in kernels if str(k.get("execution_state") or "").lower() == "idle"),
                kernels[0],
            )
            ws_result = touch_kernel_via_websocket(
                base, proxy_token, target_k, ws_opener=ws_opener
            )

        st_res = sess.get(f"{base}/api/status", headers=headers, timeout=7.0)
        if st_res.ok:
            st_http_ok = True
            st_json = st_res.json()
            if isinstance(st_json, dict):
                jupyter_status = st_json
        elif not http_err:
            http_err = f"status HTTP {getattr(st_res, 'status_code', '?')}"

        kernel_status: Optional[str] = None
        if kernels:
            states = [
                str(k.get("execution_state") or "").strip().lower()
                for k in kernels
                if isinstance(k, dict) and k.get("execution_state")
            ]
            if "busy" in states:
                kernel_status = "busy"
            elif "starting" in states:
                kernel_status = "starting"
            elif states:
                kernel_status = states[0]

        http_ok = k_http_ok or st_http_ok
        ws_ok = (
            (ws_result is None)
            or bool(ws_result.get("ok"))
            or (
                kernel_status == "busy"
                and http_ok
                and str(ws_result.get("error") or "") == "ws_timeout"
            )
        )
        overall_ok = http_ok and ws_ok

        if overall_ok and endpoint:
            mark_endpoint_active(endpoint, account_id=account_id)

        last_act = (jupyter_status or {}).get("last_activity")
        ws_tag = (
            f"{ws_result['mode']}:{'ok' if ws_result.get('ok') else ws_result.get('error')}"
            if ws_result
            else "none"
        )
        append_hub_log(
            "info" if overall_ok else "warn",
            "keepalive",
            f"endpoint={endpoint or base} ok={overall_ok} kernels={len(kernels)} ws={ws_tag} last_activity={last_act or 'n/a'}",
        )
        err_msg = ""
        if not http_ok:
            err_msg = http_err or "http_keepalive_failed"
        elif not ws_ok:
            err_msg = f"ws:{ws_result.get('error') or 'failed'}" if ws_result else "ws_failed"

        res_dict: dict[str, Any] = {
            "ok": overall_ok,
            "http_ok": http_ok,
            "endpoint": endpoint,
            "kernels": len(kernels),
            "kernel_status": kernel_status,
            "ws": ws_result,
            "jupyter_status": jupyter_status,
            "resources": resources,
            "last_activity": last_act,
        }
        if err_msg:
            res_dict["error"] = err_msg
        return res_dict
    except Exception as exc:
        append_hub_log("warn", "keepalive", f"endpoint={endpoint or base} failed: {exc}")
        return {"ok": False, "endpoint": endpoint, "error": str(exc)}
    finally:
        close_fn = getattr(sess, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass


def _has_urgent_watchdog_pending(
    *,
    settings_data: Optional[dict[str, Any]] = None,
    hook_urgent: bool = False,
) -> bool:
    """Detect armed 60s pre-shutdown warnings or imminent deadlines across in-process and shared state."""
    if hook_urgent:
        return True
    now = time.time()
    try:
        s = settings_data if isinstance(settings_data, dict) else load_settings()
    except Exception:
        s = {}
    accts_map = s.get("accounts") if isinstance(s, dict) else None
    reg_aids: Optional[set[str]] = (
        {str(k).strip().lower() for k in accts_map.keys() if str(k).strip()}
        if isinstance(accts_map, dict) and len(accts_map) > 0
        else None
    )

    def _warning_is_active(w: Any) -> bool:
        if not isinstance(w, dict):
            return False
        sh_at = float(w.get("shutdown_at") or 0.0)
        if sh_at > 0.0 and (now - sh_at) > 180.0:
            return False
        w_acct = str(w.get("account_id") or "").strip().lower()
        if reg_aids is not None and w_acct and w_acct not in reg_aids:
            return False
        return True

    try:
        rt_path = get_data_dir() / "watchdog_runtime.json"
        if rt_path.is_file():
            raw = json.loads(rt_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for key in ("pending_warnings", "pending_shutdowns"):
                    pw = raw.get(key)
                    if isinstance(pw, dict):
                        if any(_warning_is_active(v) for v in pw.values()):
                            return True
                    elif isinstance(pw, list):
                        if any(_warning_is_active(v) for v in pw):
                            return True
    except Exception:
        pass
    try:
        for mod_name in ("server", "__main__"):
            srv_mod = sys.modules.get(mod_name)
            wd_mgr = getattr(srv_mod, "watchdog_manager", None) if srv_mod is not None else None
            if wd_mgr is None:
                continue
            if hasattr(wd_mgr, "has_urgent_pending") and wd_mgr.has_urgent_pending():
                return True
            if hasattr(wd_mgr, "next_urgent_sleep_seconds"):
                nxt = wd_mgr.next_urgent_sleep_seconds()
                if isinstance(nxt, (int, float)) and 0 < float(nxt) <= 60.0:
                    return True
            with getattr(wd_mgr, "_lock", contextlib.nullcontext()):
                in_mem = getattr(wd_mgr, "_pending_warnings", None)
                if isinstance(in_mem, dict) and any(_warning_is_active(v) for v in in_mem.values()):
                    return True
    except Exception:
        pass
    try:
        pols = s.get("watchdog_policies") if isinstance(s, dict) else None
        if isinstance(pols, dict):
            for pol in pols.values():
                if not isinstance(pol, dict) or not pol.get("enabled"):
                    continue
                pol_acct = str(pol.get("account_id") or "").strip().lower()
                if reg_aids is not None and pol_acct and pol_acct not in reg_aids:
                    continue
                dl = float(pol.get("deadline_epoch") or 0.0)
                if dl > 0 and (dl - now) <= 120.0:
                    return True
    except Exception:
        pass
    return False


class KeepAliveManager:
    """Background 4-minute cross-account keep-alive scheduler."""

    def __init__(
        self,
        *,
        interval_seconds: int = KEEPALIVE_INTERVAL_SECONDS,
        ping_fn: Callable[..., dict[str, Any]] = ping_runtime_keepalive,
    ) -> None:
        self._interval = max(30, int(interval_seconds))
        self._ping_fn = ping_fn
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._sweeping = False
        self._runs = 0
        self._last_run_at = ""
        self._last_ok_at = ""
        self._last_error = ""
        self._active_runtimes = 0
        self._recent_events: list[dict[str, Any]] = []
        self._telemetry_cache: dict[str, dict[str, Any]] = {}
        self._cost_breaker_hook: Optional[Callable[[str, Any, list[Any]], Any]] = None
        self._post_sweep_hook: Optional[Callable[[], Any]] = None

    def set_cost_breaker_hook(
        self, hook: Optional[Callable[[str, Any, list[Any]], Any]]
    ) -> None:
        """Register callback invoked per account during sweeps to enforce Spending Cap / Balance Floor."""
        with self._lock:
            self._cost_breaker_hook = hook

    def set_post_sweep_hook(self, hook: Optional[Callable[[], Any]]) -> None:
        """Register callback invoked once after each sweep (e.g. refreshing short-lived DriveFS push shims)."""
        with self._lock:
            self._post_sweep_hook = hook

    def is_enabled(self) -> bool:
        return bool(collect_preferences(load_settings()).get("keep_alive_enabled", True))

    def set_enabled(self, enabled: bool) -> dict[str, Any]:
        val = bool(enabled)

        def _mut(s: dict[str, Any]) -> None:
            s["keep_alive_enabled"] = val

        update_settings(_mut)
        append_hub_log("info", "keepalive", f"keep_alive_enabled set to {val}")
        return self.get_status()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._loop, name="colabhub-keepalive", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _has_running_detached_jobs(self) -> bool:
        try:
            p = get_data_dir() / "detached_jobs.json"
            if not p.is_file():
                return False
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                return any(isinstance(it, dict) and it.get("status") == "running" for it in raw)
        except Exception:
            pass
        return False

    def _run_post_hook_on_cadence(self, last_post_hook_mono: float) -> float:
        now_m = time.monotonic()
        if last_post_hook_mono <= 0.0 or (now_m - last_post_hook_mono) >= float(self._interval):
            post_hook = self._post_sweep_hook
            if post_hook is not None:
                try:
                    post_hook()
                except Exception as p_exc:
                    logger.debug("Post-sweep hook error: %s", p_exc)
            return now_m
        return last_post_hook_mono

    def _loop_tick(self, last_post_hook_mono: float) -> tuple[float, float]:
        keep_on = self.is_enabled()
        has_cost_guard = False
        s_now: dict[str, Any] = {}
        try:
            s_now = load_settings()
            prefs_now = collect_preferences(s_now)
            pols_now = s_now.get("watchdog_policies") or {}
            has_cost_guard = bool(
                has_any_balance_floor(s_now)
                or bool(prefs_now.get("quiet_hours_enabled", False))
                or float(prefs_now.get("default_spending_cap_cu") or 0.0) > 0
                or (
                    isinstance(pols_now, dict)
                    and any(isinstance(v, dict) and v.get("enabled") for v in pols_now.values())
                )
            )
        except Exception:
            has_cost_guard = False

        has_running_jobs = self._has_running_detached_jobs()
        daemon_active = False
        try:
            from daemon import is_daemon_alive_and_fresh

            daemon_active = is_daemon_alive_and_fresh()
        except Exception:
            daemon_active = False

        sweep_urgent = False
        if keep_on or has_cost_guard or has_running_jobs:
            # If standalone detached daemon is already alive & fresh, skip duplicate timer sweeps
            if not daemon_active:
                try:
                    sweep_reason = "timer" if keep_on else ("watchdog" if has_cost_guard else "jobs")
                    res = self.run_sweep(
                        reason=sweep_reason,
                        skip_keepalive=not keep_on,
                    )
                    last_post_hook_mono = time.monotonic()
                    sweep_urgent = bool(res.get("urgent_pending"))
                except Exception as exc:
                    logger.debug("Keep-alive/watchdog/jobs timer sweep error: %s", exc)
            else:
                # Standalone daemon owns cloud sweeps, but MCP Server must still run
                # _post_sweep_hook() on normal cadence for dfs_push token refresh & SSH tunnels.
                last_post_hook_mono = self._run_post_hook_on_cadence(last_post_hook_mono)
        else:
            # Even when keep-alive and cost guards are both OFF, keep DriveFS dfs_push
            # token refresh & SSH forward healing running on normal cadence!
            last_post_hook_mono = self._run_post_hook_on_cadence(last_post_hook_mono)

        urgent = _has_urgent_watchdog_pending(
            settings_data=s_now, hook_urgent=sweep_urgent
        )
        sleep_sec = min(15.0, float(self._interval)) if urgent else float(self._interval)
        return last_post_hook_mono, sleep_sec

    def _loop(self) -> None:
        # Initial brief delay so server finishes startup handshake first
        if self._stop_event.wait(20.0):
            return
        last_post_hook_mono = 0.0
        while not self._stop_event.is_set():
            last_post_hook_mono, sleep_sec = self._loop_tick(last_post_hook_mono)
            if self._stop_event.wait(sleep_sec):
                break

    def get_cached_telemetry(self, endpoint: str) -> Optional[dict[str, Any]]:
        with self._lock:
            item = self._telemetry_cache.get(endpoint)
            return dict(item) if item else None

    def clear_telemetry(self, endpoint: Optional[str] = None) -> None:
        with self._lock:
            if endpoint is None:
                self._telemetry_cache.clear()
            else:
                self._telemetry_cache.pop(endpoint, None)

    def _record_event(self, message: str, level: str = "info") -> None:
        ev = {
            "time": datetime.now(timezone.utc).isoformat(),
            "level": level,
            "message": message,
        }
        with self._lock:
            self._recent_events.insert(0, ev)
            del self._recent_events[MAX_RECENT_EVENTS:]

    def run_sweep(
        self, *, reason: str = "manual", account: str = "", skip_keepalive: bool = False
    ) -> dict[str, Any]:
        with self._lock:
            if self._sweeping:
                return {"ok": True, "skipped": True, "reason": "already_running", **self.get_status()}
            self._sweeping = True

        now_iso = datetime.now(timezone.utc).isoformat()
        total_runtimes = 0
        touched: list[dict[str, Any]] = []
        errors: list[str] = []
        urgent_pending = False
        is_scoped = bool((account or "").strip())

        try:
            settings = load_settings()
            accounts = list_registered_accounts(settings)
            if is_scoped:
                resolved_aid = resolve_account_id(settings, account.strip(), strict=True)
                accounts = [a for a in accounts if a["id"] == resolved_aid]

            for idx, acc in enumerate(accounts):
                if idx > 0:
                    time.sleep(0.4)  # Staggered cross-account polling
                aid = acc["id"]
                creds, err, _ = load_credentials_for_account(account=aid)
                if creds is None:
                    if err:
                        errors.append(f"{acc['label'] or acc['email']}: {err}")
                    continue
                try:
                    _sess, client = create_colab_client(creds, account_id=aid)
                    assignments = list_assignments_with_retry(
                        client, creds=creds, account_id=aid, max_retries=1, total_budget=10.0
                    )
                    total_runtimes += len(assignments)
                    if not skip_keepalive:
                        for a in assignments:
                            res = self._ping_fn(
                                a.runtime_proxy_info.url,
                                a.runtime_proxy_info.token,
                                a.endpoint,
                                account_id=aid,
                            )
                            touched.append({"account": aid, **res})
                            has_http_telem = bool(
                                res.get("ok")
                                or res.get("http_ok")
                                or res.get("jupyter_status") is not None
                                or res.get("resources") is not None
                                or res.get("kernel_status") is not None
                            )
                            if has_http_telem:
                                with self._lock:
                                    self._telemetry_cache[a.endpoint] = {
                                        "jupyter_status": res.get("jupyter_status"),
                                        "kernel_status": res.get("kernel_status"),
                                        "resources": res.get("resources"),
                                        "last_activity": res.get("last_activity"),
                                        "ws": res.get("ws"),
                                        "updated_at": datetime.now(timezone.utc).isoformat(),
                                    }
                                    if len(self._telemetry_cache) > MAX_TELEMETRY_CACHE_SIZE:
                                        oldest_key = next(iter(self._telemetry_cache))
                                        self._telemetry_cache.pop(oldest_key, None)
                            if not res.get("ok"):
                                errors.append(f"{a.endpoint}: {res.get('error')}")
                    hook = self._cost_breaker_hook
                    if hook is not None:
                        try:
                            hook_res = hook(aid, creds, assignments)
                            if hook_res is True or (
                                isinstance(hook_res, dict)
                                and (
                                    hook_res.get("urgent_pending")
                                    or hook_res.get("urgent")
                                    or hook_res.get("pending_shutdowns")
                                )
                            ):
                                urgent_pending = True
                        except Exception as h_exc:
                            logger.debug("Watchdog cost breaker hook error for %s: %s", aid, h_exc)
                except Exception as exc:
                    errors.append(f"{acc['label'] or acc['email']}: {exc}")

            with self._lock:
                self._runs += 1
                self._last_run_at = now_iso
                if not is_scoped:
                    self._active_runtimes = total_runtimes
                self._last_error = "; ".join(errors[:3]) if errors else ""
                if not errors:
                    self._last_ok_at = datetime.now(timezone.utc).isoformat()

            if total_runtimes > 0:
                self._record_event(
                    f"[{reason}] 已保活 {total_runtimes} 台活跃实例"
                    + (f"（{len(errors)} 项告警）" if errors else ""),
                    "warn" if errors else "info",
                )
            elif reason == "manual":
                self._record_event("手动保活巡检完成：当前无活跃实例", "info")

            post_hook = self._post_sweep_hook
            if post_hook is not None:
                try:
                    post_hook()
                except Exception as p_exc:
                    logger.debug("Post-sweep hook error: %s", p_exc)

            return {
                "ok": len(errors) == 0,
                "reason": reason,
                "touched": touched,
                "errors": errors,
                "urgent_pending": urgent_pending,
                **self.get_status(),
            }
        finally:
            with self._lock:
                self._sweeping = False

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.is_enabled(),
                "interval_seconds": self._interval,
                "running_sweep": self._sweeping,
                "runs": self._runs,
                "last_run_at": self._last_run_at,
                "last_ok_at": self._last_ok_at,
                "last_error": self._last_error,
                "active_runtimes": self._active_runtimes,
                "recent_events": list(self._recent_events[:10]),
            }
