"""Runtime lifecycle management: session sync, provisioning, live Jupyter telemetry, specs probing, restart & interrupt."""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from urllib.parse import urljoin, urlparse

from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials

from colab_cli.client import (
    Accelerator,
    Client,
    ListedAssignment,
    PostAssignmentResponse,
    Shape,
    shape_display_label,
)
from colab_cli.runtime import ColabRuntime
from colab_cli.state import SessionState, StateStore

from auth_adapter import (
    create_colab_client,
    create_proxied_session,
    open_state_store,
    register_pool_invalidation_hook,
)
from engine_utils import (
    SPECS_PROBE_CODE,
    TOKEN_REFRESH_MARGIN,
    apply_proxy_info,
    build_colab_web_url,
    build_env_prelude,
    execute_no_history,
    format_assignment_error,
    get_endpoint_lock,
    hardware_label,
    parse_specs_outputs,
    resolve_hardware,
)
from proxy_tunnel import get_requests_proxies, sync_process_proxy_env
from public_api import proxy_info_from_connection
from secrets_vault import merge_vault_env
from settings import (
    get_account_settings,
    get_mutable_account_bucket,
    lookup_endpoint_by_runtime_name,
    lookup_runtime_name,
    normalize_account_id,
    record_runtime_name,
    resolve_account_id,
    update_settings,
)

logger = logging.getLogger("colabhub.engine.runtime")

TELEMETRY_CACHE_TTL_SEC = 20.0
TELEMETRY_KERNEL_STALE_SEC = 45.0
_telemetry_exec_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="colabhub-telem")
_telemetry_bg_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="colabhub-telem-bg")
_telemetry_session_lock = threading.Lock()
_telemetry_sessions: OrderedDict[tuple[int, str, str, int], Any] = OrderedDict()
_telemetry_cache_lock = threading.Lock()
_telemetry_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_telemetry_bg_lock = threading.Lock()
_telemetry_bg_inflight: set[str] = set()


def invalidate_telemetry_sessions(_account_id: Optional[str] = None) -> None:
    """Drop pooled telemetry sessions without forcibly closing sockets mid-request (let GC close safely)."""
    with _telemetry_session_lock:
        _telemetry_sessions.clear()


def invalidate_telemetry_cache(proxy_url: Optional[str] = None) -> None:
    """Clear short-TTL live Jupyter telemetry cache."""
    with _telemetry_cache_lock:
        if proxy_url is None:
            _telemetry_cache.clear()
        else:
            _telemetry_cache.pop(proxy_url.rstrip("/"), None)


register_pool_invalidation_hook(invalidate_telemetry_sessions)


def get_cached_jupyter_telemetry_with_age(
    proxy_url: str,
) -> tuple[Optional[dict[str, Any]], float]:
    """Return (cached_telemetry_copy, age_seconds) or (None, inf), dropping stale kernel_status >45s."""
    base = (proxy_url or "").rstrip("/")
    if not base:
        return None, float("inf")
    now = time.monotonic()
    with _telemetry_cache_lock:
        entry = _telemetry_cache.get(base)
        if entry is None:
            return None, float("inf")
        ts, data = entry
        out = dict(data)
    k_ts = float(out.pop("_kernels_ts", 0.0) or 0.0)
    if ("kernel_status" in out or "kernels" in out) and (k_ts <= 0.0 or (now - k_ts) > TELEMETRY_KERNEL_STALE_SEC):
        out.pop("kernel_status", None)
        out.pop("kernels", None)
    return out, max(0.0, now - ts)


def _get_telemetry_session(base_url: str) -> Any:
    """Reuse a keep-alive requests.Session per (proxy host, thread) so concurrent workers never share a Session."""
    parsed = urlparse(base_url)
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else base_url
    proxies = get_requests_proxies()
    proxy_sig = f"{proxies.get('https', '')}|{proxies.get('http', '')}"
    tid = threading.get_ident()
    key = (id(create_proxied_session), origin, proxy_sig, tid)
    with _telemetry_session_lock:
        sess = _telemetry_sessions.get(key)
        if sess is not None:
            _telemetry_sessions.move_to_end(key)
            return sess
        sess = create_proxied_session()
        _telemetry_sessions[key] = sess
        while len(_telemetry_sessions) > 32:
            # Drop oldest entry without forcibly closing an active thread's session mid-request
            _telemetry_sessions.popitem(last=False)
        return sess


def fetch_jupyter_telemetry(
    proxy_url: str,
    proxy_token: str,
    timeout: float = 5.0,
    *,
    include_kernels: bool = True,
    use_cache: bool = False,
    cache_ttl: float = TELEMETRY_CACHE_TTL_SEC,
) -> dict[str, Any]:
    """Fetch live Jupyter /api/status, /api/colab/resources (and optionally /api/kernels) concurrently over thread-local pooled TLS."""
    if not proxy_url or not proxy_token:
        return {}
    base = proxy_url.rstrip("/")
    if use_cache:
        cached, age = get_cached_jupyter_telemetry_with_age(base)
        if cached is not None and age < max(0.0, float(cache_ttl)):
            if not include_kernels or ("kernels" in cached or "kernel_status" in cached):
                return cached

    headers = {
        "X-Colab-Runtime-Proxy-Token": proxy_token,
        "X-Colab-Client-Agent": "colab-cli",
    }
    connect_to = min(3.0, float(timeout))
    req_to = (connect_to, float(timeout))

    def _get_status() -> Optional[dict[str, Any]]:
        try:
            sess = _get_telemetry_session(base)
            st = sess.get(f"{base}/api/status", headers=headers, timeout=req_to)
            if st.ok:
                st_json = st.json()
                if isinstance(st_json, dict):
                    return st_json
        except Exception:
            pass
        return None

    def _get_kernels() -> Optional[tuple[list[Any], Optional[str]]]:
        try:
            sess = _get_telemetry_session(base)
            ks = sess.get(f"{base}/api/kernels", headers=headers, timeout=req_to)
            if ks.ok:
                k_json = ks.json()
                if isinstance(k_json, list):
                    states = [
                        str(k.get("execution_state") or "").strip().lower()
                        for k in k_json
                        if isinstance(k, dict) and k.get("execution_state")
                    ]
                    k_status: Optional[str] = None
                    if "busy" in states:
                        k_status = "busy"
                    elif "starting" in states:
                        k_status = "starting"
                    elif states:
                        k_status = states[0]
                    return k_json, k_status
        except Exception:
            pass
        return None

    def _get_resources() -> Optional[dict[str, Any]]:
        try:
            sess = _get_telemetry_session(base)
            rs = sess.get(f"{base}/api/colab/resources", headers=headers, timeout=req_to)
            if rs.ok:
                raw_text = rs.text.lstrip()
                if raw_text.startswith(")]}'"):
                    raw_text = raw_text[4:].lstrip()
                res_json = json.loads(raw_text)
                if isinstance(res_json, dict):
                    return res_json
        except Exception:
            pass
        return None

    fut_status = _telemetry_exec_pool.submit(_get_status)
    fut_resources = _telemetry_exec_pool.submit(_get_resources)
    fut_kernels = _telemetry_exec_pool.submit(_get_kernels) if include_kernels else None

    deadline = time.monotonic() + float(timeout) + 0.5
    out: dict[str, Any] = {}
    fetched_kernels = False
    try:
        st_json = fut_status.result(timeout=max(0.1, deadline - time.monotonic()))
        if st_json is not None:
            out["jupyter_status"] = st_json
    except Exception:
        pass
    try:
        res_json = fut_resources.result(timeout=max(0.1, deadline - time.monotonic()))
        if res_json is not None:
            out["resources"] = res_json
    except Exception:
        pass
    if fut_kernels is not None:
        try:
            k_res = fut_kernels.result(timeout=max(0.1, deadline - time.monotonic()))
            if k_res is not None:
                fetched_kernels = True
                out["kernels"] = k_res[0]
                if k_res[1]:
                    out["kernel_status"] = k_res[1]
                else:
                    out["kernel_status"] = None
                out["_kernels_ts"] = time.monotonic()
        except Exception:
            pass

    if out:
        now = time.monotonic()
        with _telemetry_cache_lock:
            prev_entry = _telemetry_cache.get(base)
            merged = dict(prev_entry[1]) if prev_entry else {}
            if not fetched_kernels:
                prev_k_ts = float(merged.get("_kernels_ts") or 0.0)
                if prev_k_ts <= 0.0 or (now - prev_k_ts) > TELEMETRY_KERNEL_STALE_SEC:
                    merged.pop("kernel_status", None)
                    merged.pop("kernels", None)
                    merged.pop("_kernels_ts", None)
            merged.update(out)
            if merged.get("kernel_status") is None:
                merged.pop("kernel_status", None)
            if len(_telemetry_cache) >= 64:
                oldest = min(_telemetry_cache.items(), key=lambda kv: kv[1][0])[0]
                _telemetry_cache.pop(oldest, None)
            _telemetry_cache[base] = (now, merged)
            ret = dict(merged)
            ret.pop("_kernels_ts", None)
            return ret
    return out


def refresh_jupyter_telemetry_async(
    proxy_url: str,
    proxy_token: str,
    timeout: float = 3.5,
    *,
    include_kernels: bool = False,
) -> None:
    """Single-flight background telemetry refresh on dedicated pool so child fetches never starve."""
    base = (proxy_url or "").rstrip("/")
    if not base or not proxy_token:
        return
    with _telemetry_bg_lock:
        if base in _telemetry_bg_inflight:
            return
        _telemetry_bg_inflight.add(base)

    def _job() -> None:
        try:
            fetch_jupyter_telemetry(
                base,
                proxy_token,
                timeout=timeout,
                include_kernels=include_kernels,
                use_cache=False,
            )
        except Exception:
            pass
        finally:
            with _telemetry_bg_lock:
                _telemetry_bg_inflight.discard(base)

    _telemetry_bg_pool.submit(_job)


def parse_colab_resources_to_specs(resources: dict[str, Any]) -> dict[str, Any]:
    """Convert /api/colab/resources payload into partial RuntimeSpecs fields."""
    if not isinstance(resources, dict):
        return {}
    specs: dict[str, Any] = {}
    mem = resources.get("memory") or {}
    if isinstance(mem, dict):
        total = mem.get("totalBytes")
        free = mem.get("freeBytes")
        if isinstance(total, (int, float)) and total > 0:
            specs["ram_total_gb"] = round(total / (1024 ** 3), 1)
            if isinstance(free, (int, float)):
                specs["ram_used_gb"] = round(max(0.0, (total - free) / (1024 ** 3)), 1)
    gpus = resources.get("gpus") or []
    if isinstance(gpus, list) and gpus:
        g0 = gpus[0]
        if isinstance(g0, dict):
            if g0.get("name"):
                specs["gpu_name"] = str(g0["name"])
            tot_v = g0.get("memoryTotalBytes")
            used_v = g0.get("memoryUsedBytes")
            if isinstance(tot_v, (int, float)) and tot_v > 0:
                specs["gpu_vram_total_gb"] = round(tot_v / (1024 ** 3), 2)
                if isinstance(used_v, (int, float)):
                    specs["gpu_vram_used_gb"] = round(used_v / (1024 ** 3), 2)
            util = g0.get("gpuUtilization")
            if isinstance(util, (int, float)):
                specs["gpu_util_pct"] = int(round(util * 100 if util <= 1.0 else util))
    disks = resources.get("disks") or []
    if isinstance(disks, list) and disks:
        d0 = disks[0]
        if isinstance(d0, dict):
            fs = d0.get("filesystem") or d0
            tot_d = fs.get("totalBytes")
            used_d = fs.get("usedBytes")
            if isinstance(tot_d, (int, float)) and tot_d > 0:
                specs["disk_total_gb"] = round(tot_d / (1024 ** 3), 1)
                if isinstance(used_d, (int, float)):
                    specs["disk_used_gb"] = round(used_d / (1024 ** 3), 1)
    return specs


class RuntimeManagerMixin:
    """Mixin managing Google Colab VM assignments, tokens, specs probing, and kernel control."""

    _get_credentials: Callable[[], tuple[Optional[Credentials], Optional[str]]]
    _get_credentials_for_account: Optional[
        Callable[[str], tuple[Optional[Credentials], Optional[str], Optional[str]]]
    ]
    _load_settings: Callable[[], dict[str, Any]]
    _save_settings: Callable[[dict[str, Any]], None]

    def _resolve_account_scope(self, account: str = "") -> Optional[str]:
        settings = self._load_settings()
        cleaned = (account or "").strip()
        if cleaned:
            return resolve_account_id(settings, cleaned, strict=True)
        return resolve_account_id(settings, "", strict=False)

    def _state_store(self, account_id: Optional[str] = None) -> StateStore:
        return open_state_store(account_id)

    def _require_client(
        self, account: str = ""
    ) -> tuple[Client, AuthorizedSession]:
        getter = getattr(self, "_get_credentials_for_account", None)
        aid = None
        if getter is not None:
            creds, err, aid = getter(account)
        else:
            creds, err = self._get_credentials()
        if creds is None:
            raise RuntimeError(
                err or "尚未完成 Google Colab 授权，请先在 ColabHub 面板登录"
            )
        session, client = create_colab_client(creds, account_id=aid)
        return client, session

    def _set_active_session_name(
        self, name: str, account_id: Optional[str] = None
    ) -> None:
        try:
            def _mut(settings: dict[str, Any]) -> None:
                bucket = get_mutable_account_bucket(settings, account_id)
                bucket["active_session"] = name

            update_settings(_mut)
        except Exception as exc:
            logger.debug("Failed saving active_session setting: %s", exc)

    def _get_active_session_name(
        self, account_id: Optional[str] = None
    ) -> Optional[str]:
        try:
            bucket = get_account_settings(self._load_settings(), account_id)
            return bucket.get("active_session")
        except Exception:
            return None

    def get_cached_specs(
        self, endpoint: str, account_id: Optional[str] = None
    ) -> Optional[dict[str, Any]]:
        try:
            bucket = get_account_settings(self._load_settings(), account_id)
            cache = bucket.get("runtime_specs_cache") or {}
            val = cache.get(endpoint)
            return val if isinstance(val, dict) else None
        except Exception:
            return None

    def _save_cached_specs(
        self, endpoint: str, specs: dict[str, Any], account_id: Optional[str] = None
    ) -> None:
        try:
            def _mut(settings: dict[str, Any]) -> None:
                bucket = get_mutable_account_bucket(settings, account_id)
                cache = dict(bucket.get("runtime_specs_cache") or {})
                cache[endpoint] = specs
                bucket["runtime_specs_cache"] = cache

            update_settings(_mut)
        except Exception as exc:
            logger.debug("Failed saving runtime specs cache: %s", exc)

    def prune_specs_cache(
        self, active_endpoints: set[str], account_id: Optional[str] = None
    ) -> None:
        try:
            s0 = self._load_settings()
            accounts0 = s0.get("accounts")
            has_accounts = isinstance(accounts0, dict) and len(accounts0) > 0
            if has_accounts:
                raw_aid = (account_id or "").strip()
                if not raw_aid:
                    return
                resolved_aid = resolve_account_id(s0, raw_aid, strict=False)
                if not resolved_aid:
                    return
            else:
                resolved_aid = normalize_account_id(account_id) or None

            current_cache = (get_account_settings(s0, resolved_aid).get("runtime_specs_cache") or {})
            if not isinstance(current_cache, dict) or not any(ep not in active_endpoints for ep in current_cache):
                return

            def _mut(settings: dict[str, Any]) -> None:
                accounts = settings.get("accounts")
                if isinstance(accounts, dict) and accounts:
                    if not resolved_aid or not isinstance(accounts.get(resolved_aid), dict):
                        return
                    bucket = accounts[resolved_aid]
                else:
                    bucket = settings
                cache = bucket.get("runtime_specs_cache")
                if isinstance(cache, dict) and cache:
                    bucket["runtime_specs_cache"] = {ep: val for ep, val in cache.items() if ep in active_endpoints}

            update_settings(_mut)
        except Exception as exc:
            logger.debug("Failed pruning runtime specs cache: %s", exc)

    def sync_sessions(
        self, client: Optional[Client] = None, account: str = ""
    ) -> tuple[dict[str, SessionState], list[ListedAssignment]]:
        aid = self._resolve_account_scope(account)
        if client is None:
            client, _ = self._require_client(account=account)
        store = self._state_store(aid)
        assignments = client.list_assignments()
        by_endpoint = {a.endpoint: a for a in assignments}
        local_sessions = store.list()

        synced: dict[str, SessionState] = {}
        for name, s in local_sessions.items():
            if s.endpoint not in by_endpoint:
                try:
                    store.remove(name)
                except Exception:
                    pass
                continue
            a = by_endpoint[s.endpoint]
            apply_proxy_info(s, a.runtime_proxy_info)
            s.accelerator = a.accelerator.value
            s.variant = a.variant.name
            s.machine_shape = a.machine_shape.name
            try:
                store.add(s)
            except Exception as exc:
                logger.debug("Failed updating synced session %s: %s", name, exc)
            synced[name] = s

        return synced, assignments

    def _adopt_assignment(
        self,
        assignment: ListedAssignment,
        preferred_name: Optional[str] = None,
        account_id: Optional[str] = None,
    ) -> SessionState:
        hw = (
            re.sub(
                r"[^A-Za-z0-9_.-]+", "_", hardware_label(assignment.accelerator.value).lower()
            ).strip("._")
            or "runtime"
        )
        short_id = (
            re.sub(r"[^A-Za-z0-9_-]+", "", assignment.endpoint.split("-")[-1])[:5]
            or uuid.uuid4().hex[:5]
        )
        raw_pref = preferred_name or ""
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_pref):
            raise ValueError("实例名称不能包含换行符或控制字符")
        cleaned_pref = raw_pref.strip()
        if cleaned_pref:
            if "/" in cleaned_pref or "\\" in cleaned_pref or ".." in cleaned_pref or cleaned_pref in (".", ".."):
                raise ValueError("实例名称不能包含路径分隔符（'/'、'\\'）或 '..'")
            name = cleaned_pref
        else:
            name = f"{hw}-{short_id}"
        store = self._state_store(account_id)
        existing = store.get(name)
        if existing and existing.endpoint != assignment.endpoint:
            name = f"{name}-{uuid.uuid4().hex[:4]}"

        s = SessionState(
            name=name,
            token=assignment.runtime_proxy_info.token,
            url=assignment.runtime_proxy_info.url,
            endpoint=assignment.endpoint,
            token_expires_at=assignment.runtime_proxy_info.expires_at(),
            variant=assignment.variant.name,
            accelerator=assignment.accelerator.value,
            machine_shape=assignment.machine_shape.name,
        )
        store.add(s)
        rn = str(getattr(assignment, "runtime_name", "") or "").strip()
        if assignment.endpoint and rn:
            record_runtime_name(assignment.endpoint, rn, account_id=account_id)
        return s

    def adopt_web_assignment(
        self,
        assignment: ListedAssignment,
        *,
        preferred_name: str = "",
        inject_secrets: bool = True,
        probe_specs: bool = True,
        account: str = "",
    ) -> tuple[SessionState, Optional[dict[str, Any]]]:
        """Adopt a browser-allocated Colab assignment into ColabHub with optional secret injection & specs probe."""
        sync_process_proxy_env()
        aid = self._resolve_account_scope(account)
        s = self._adopt_assignment(
            assignment, preferred_name=preferred_name, account_id=aid
        )
        self._set_active_session_name(s.name, account_id=aid)

        specs: Optional[dict[str, Any]] = None
        env_prelude = build_env_prelude(merge_vault_env()) if inject_secrets else ""
        if env_prelude or probe_specs:
            store = self._state_store(aid)
            last_exc: Optional[Exception] = None
            # Freshly connected browser VMs can take 1-3s before the Jupyter proxy accepts kernel API calls.
            for attempt in range(3):
                try:
                    specs = self._bootstrap_new_runtime(
                        s=s,
                        store=store,
                        work_dir="/content",
                        env_prelude=env_prelude,
                        packages=None,
                        startup_code="",
                        probe_specs=probe_specs,
                        account_id=aid,
                    )
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    if attempt < 2:
                        time.sleep(2.0)
            if last_exc is not None:
                logger.warning(
                    "Adopted browser runtime %s, but initial probe/bootstrap reported warning: %s",
                    s.endpoint,
                    last_exc,
                )
        return s, specs

    def create_runtime(
        self,
        accelerator: str = "CPU",
        name: str = "",
        high_mem: bool = False,
        init_kernel: bool = True,
        work_dir: str = "",
        packages: Optional[list[str]] = None,
        env: Optional[dict[str, str]] = None,
        startup_code: str = "",
        probe_specs: bool = True,
        client: Optional[Client] = None,
        account: str = "",
        single_attempt: bool = False,
    ) -> SessionState:
        sync_process_proxy_env()
        aid = self._resolve_account_scope(account)
        if client is None:
            client, _ = self._require_client(account=account)

        variant, accel, shape = resolve_hardware(accelerator, high_mem=high_mem)
        raw_name = name or ""
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_name):
            raise ValueError("实例名称不能包含换行符或控制字符")
        cleaned_name = raw_name.strip()
        if cleaned_name:
            if "/" in cleaned_name or "\\" in cleaned_name or ".." in cleaned_name or cleaned_name in (".", ".."):
                raise ValueError("实例名称不能包含路径分隔符（'/'、'\\'）或 '..'")
        session_name = (
            cleaned_name
            or f"{('cpu' if accel == Accelerator.NONE else accel.value.lower())}-{uuid.uuid4().hex[:5]}"
        )

        env_prelude = build_env_prelude(merge_vault_env(env))
        clean_pkgs = [str(p).strip() for p in (packages or []) if str(p).strip()]
        clean_workdir = (work_dir or "").strip() or "/content"
        if not clean_workdir.startswith("/"):
            clean_workdir = f"/content/{clean_workdir.lstrip('./')}"
        clean_startup = (startup_code or "").strip()

        # Snapshot existing endpoints and Public API runtime_names so uncertain timeouts reconcile safely
        # without misclassifying an existing VM when switching between r-... and m-s-... identifiers.
        before_eps: Optional[set[str]] = None
        before_runtime_names: set[str] = set()
        try:
            before_list = client.list_assignments()
            before_eps = set()
            for a in before_list:
                ep_b = str(getattr(a, "endpoint", "") or "").strip()
                rn_b = str(getattr(a, "runtime_name", "") or "").strip().lstrip("/")
                if rn_b and not rn_b.startswith("runtimes/"):
                    rn_b = f"runtimes/{rn_b}"
                if ep_b:
                    before_eps.add(ep_b)
                    mapped_rn = lookup_runtime_name(ep_b, account_id=aid)
                    if mapped_rn:
                        before_runtime_names.add(mapped_rn)
                    if ep_b.startswith("runtimes/"):
                        before_runtime_names.add(ep_b)
                        rev_ep = lookup_endpoint_by_runtime_name(ep_b, account_id=aid)
                        if rev_ep:
                            before_eps.add(rev_ep)
                if rn_b:
                    before_runtime_names.add(rn_b)
                    before_eps.add(rn_b.removeprefix("runtimes/"))
                    rev_ep = lookup_endpoint_by_runtime_name(rn_b, account_id=aid)
                    if rev_ep:
                        before_eps.add(rev_ep)
        except Exception:
            before_eps = None

        def _was_present_before(a: Any) -> bool:
            ep_a = str(getattr(a, "endpoint", "") or "").strip()
            rn_a = str(getattr(a, "runtime_name", "") or "").strip().lstrip("/")
            if rn_a and not rn_a.startswith("runtimes/"):
                rn_a = f"runtimes/{rn_a}"
            if ep_a and before_eps is not None and ep_a in before_eps:
                return True
            if rn_a and rn_a in before_runtime_names:
                return True
            if ep_a:
                if ep_a.startswith("runtimes/") and ep_a in before_runtime_names:
                    return True
                if f"runtimes/{ep_a}" in before_runtime_names:
                    return True
                mapped_rn = lookup_runtime_name(ep_a, account_id=aid)
                if mapped_rn and mapped_rn in before_runtime_names:
                    return True
                rev_ep = lookup_endpoint_by_runtime_name(ep_a, account_id=aid)
                if rev_ep and before_eps is not None and rev_ep in before_eps:
                    return True
            if rn_a:
                rev_ep = lookup_endpoint_by_runtime_name(rn_a, account_id=aid)
                if rev_ep and before_eps is not None and rev_ep in before_eps:
                    return True
            return False

        adopted_from_reconcile: Optional[ListedAssignment] = None
        try:
            assign_kw: dict[str, Any] = {
                "variant": variant,
                "accelerator": accel,
                "shape": shape,
            }
            if single_attempt and hasattr(client, "_assign_tunnel_single_shot"):
                assign_kw["single_attempt"] = True
            res = client.assign(uuid.uuid4(), **assign_kw)
        except Exception as exc:
            msg_l = str(exc or "").lower()
            is_uncertain = (
                getattr(exc, "grpc_code", None) != 8
                and (
                    any(
                        k in msg_l
                        for k in ("timeout", "timed out", "connection", "eof", "reset", "ssl", "proxy", "502", "503", "504")
                    )
                    or isinstance(exc, (TimeoutError, ConnectionError, OSError))
                )
            )
            if before_eps is not None and is_uncertain:
                try:
                    after = client.list_assignments()
                    newly = [a for a in after if not _was_present_before(a)]
                    if newly:
                        req_hw = hardware_label(accel.value)
                        req_var_name = variant.name if hasattr(variant, "name") else str(variant)
                        hw_matched = [
                            a
                            for a in newly
                            if hardware_label(getattr(getattr(a, "accelerator", None), "value", "") or "") == req_hw
                            and (
                                getattr(getattr(a, "variant", None), "name", None) in (None, req_var_name)
                                or req_hw != "CPU"
                            )
                        ]
                        adopted_from_reconcile = hw_matched[0] if hw_matched else newly[0]
                        logger.warning(
                            "Reconciled timed-out assign() -> adopting cloud VM %s instead of leaking orphan",
                            adopted_from_reconcile.endpoint,
                        )
                except Exception:
                    pass
            if adopted_from_reconcile is None:
                err = RuntimeError(format_assignment_error(exc, accel))
                exc_resp = getattr(exc, "response", None)
                if exc_resp is not None:
                    setattr(err, "response", exc_resp)
                    sc = getattr(exc_resp, "status_code", None)
                    if sc is not None:
                        setattr(err, "status_code", sc)
                if getattr(exc, "grpc_code", None) is not None:
                    setattr(err, "grpc_code", getattr(exc, "grpc_code"))
                raise err from exc

        actual_variant = variant.value
        actual_accel = accel.value
        actual_shape = Shape.HIGH_RAM.name if shape == Shape.HIGH_RAM else Shape.STANDARD.name

        if adopted_from_reconcile is not None:
            token = adopted_from_reconcile.runtime_proxy_info.token
            url = adopted_from_reconcile.runtime_proxy_info.url
            endpoint = adopted_from_reconcile.endpoint
            expires_at = adopted_from_reconcile.runtime_proxy_info.expires_at()
            rn = getattr(adopted_from_reconcile, "runtime_name", "") or ""
            if getattr(adopted_from_reconcile, "variant", None) is not None:
                actual_variant = adopted_from_reconcile.variant.name
            if getattr(adopted_from_reconcile, "accelerator", None) is not None:
                actual_accel = adopted_from_reconcile.accelerator.value
            if getattr(adopted_from_reconcile, "machine_shape", None) is not None:
                actual_shape = adopted_from_reconcile.machine_shape.name
        elif isinstance(res, PostAssignmentResponse):
            token = res.runtime_proxy_info.token
            url = res.runtime_proxy_info.url
            endpoint = res.endpoint
            expires_at = res.runtime_proxy_info.expires_at()
            rn = getattr(res, "runtime_name", "") or ""
        else:
            token = res.runtime_proxy_info.token if hasattr(res, "runtime_proxy_info") else ""
            url = res.runtime_proxy_info.url if hasattr(res, "runtime_proxy_info") else ""
            endpoint = res.endpoint
            expires_at = res.runtime_proxy_info.expires_at() if hasattr(res, "runtime_proxy_info") else None
            rn = getattr(res, "runtime_name", "") or ""
        if endpoint and rn:
            record_runtime_name(endpoint, str(rn), account_id=aid)

        store = self._state_store(aid)
        existing_same_name = store.get(session_name)
        if existing_same_name is not None and existing_same_name.endpoint != endpoint:
            session_name = f"{session_name}-{uuid.uuid4().hex[:4]}"

        s = SessionState(
            name=session_name,
            token=token,
            url=url,
            endpoint=endpoint,
            token_expires_at=expires_at,
            variant=actual_variant,
            accelerator=actual_accel,
            machine_shape=actual_shape,
        )
        store.add(s)
        self._set_active_session_name(s.name, account_id=aid)

        needs_bootstrap = bool(
            init_kernel or clean_pkgs or env_prelude or clean_startup or clean_workdir != "/content"
        )
        if needs_bootstrap:
            try:
                self._bootstrap_new_runtime(
                    s=s,
                    store=store,
                    work_dir=clean_workdir,
                    env_prelude=env_prelude,
                    packages=clean_pkgs,
                    startup_code=clean_startup,
                    probe_specs=probe_specs,
                    account_id=aid,
                )
            except Exception as exc:
                logger.warning(
                    "Runtime %s created but bootstrap step reported warning: %s",
                    s.endpoint,
                    exc,
                )

        return s

    def _bootstrap_new_runtime(
        self,
        s: SessionState,
        store: StateStore,
        work_dir: str = "/content",
        env_prelude: str = "",
        packages: Optional[list[str]] = None,
        startup_code: str = "",
        probe_specs: bool = True,
        account_id: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        sync_process_proxy_env()

        def on_started(kid: str) -> None:
            s.kernel_id = kid
            store.add(s)

        def on_sess_started(sid: str) -> None:
            s.session_id = sid
            store.add(s)

        lock = get_endpoint_lock(s.endpoint)
        with lock:
            rt = ColabRuntime(
                s.url,
                s.token,
                session_name=s.name,
                kernel_id=s.kernel_id,
                session_id=s.session_id,
                on_kernel_started=on_started,
                on_session_started=on_sess_started,
            )
            s.running = "initializing"
            store.add(s)
            specs: Optional[dict[str, Any]] = None
            try:
                init_lines = [
                    "import os",
                    f"os.makedirs({work_dir!r}, exist_ok=True)",
                    f"os.chdir({work_dir!r})",
                ]
                execute_no_history(rt, "\n".join(init_lines), silent=True, timeout=60.0)
                if env_prelude:
                    # Inject secrets silently with store_history=False so nothing hits remote IPython history.sqlite.
                    execute_no_history(rt, env_prelude, silent=True, timeout=30.0)

                if packages:
                    s.running = f"installing({len(packages)} pkgs)"
                    store.add(s)
                    pkg_code = (
                        "import shutil, subprocess, sys\n"
                        f"_args = {packages!r}\n"
                        "cmd = ['uv', 'pip', 'install', '--system', *_args] if shutil.which('uv') "
                        "else [sys.executable, '-m', 'pip', 'install', '-q', *_args]\n"
                        "subprocess.run(cmd, check=True)\n"
                    )
                    pkg_outs = execute_no_history(rt, pkg_code, silent=False, timeout=300.0)
                    pkg_errs = [o for o in pkg_outs if o.get("output_type") == "error"]
                    if pkg_errs:
                        logger.warning("Bootstrap packages error on %s: %s", s.endpoint, pkg_errs[0].get("evalue"))

                if startup_code:
                    s.running = "startup_script"
                    store.add(s)
                    st_outs = rt.execute_code(startup_code, timeout=180.0)
                    st_errs = [o for o in st_outs if o.get("output_type") == "error"]
                    if st_errs:
                        logger.warning("Bootstrap startup_code error on %s: %s", s.endpoint, st_errs[0].get("evalue"))

                if probe_specs:
                    s.running = "probing_specs"
                    store.add(s)
                    raw_out = execute_no_history(rt, SPECS_PROBE_CODE, silent=False, timeout=30.0)
                    specs = parse_specs_outputs(raw_out)
                    if specs:
                        self._save_cached_specs(s.endpoint, specs, account_id=account_id)
            finally:
                s.running = None
                store.add(s)
                rt.stop(shutdown_kernel=False)
            return specs

    def probe_runtime_specs(
        self, session: str = "", account: str = ""
    ) -> dict[str, Any]:
        aid = self._resolve_account_scope(account)
        s, _ = self.resolve_or_create_session(
            session=session, auto_create=False, account=account
        )
        raw_out = self._execute_on_session(  # type: ignore[attr-defined]
            s, SPECS_PROBE_CODE, label="probe_specs", timeout=30.0, account=account
        )
        specs = parse_specs_outputs(raw_out)
        if not specs:
            raise RuntimeError("未能解析云端硬件探针输出，请稍后重试")
        self._save_cached_specs(s.endpoint, specs, account_id=aid)
        return {
            "ok": True,
            "session": s.name,
            "endpoint": s.endpoint,
            "hardware": hardware_label(s.accelerator),
            "shape": shape_display_label(s.machine_shape),
            "specs": specs,
        }

    def resolve_or_create_session(
        self,
        session: str = "",
        accelerator: str = "",
        high_mem: bool = False,
        auto_create: bool = True,
        account: str = "",
    ) -> tuple[SessionState, bool]:
        aid = self._resolve_account_scope(account)
        client, _ = self._require_client(account=account)
        synced, assignments = self.sync_sessions(client, account=account)
        by_endpoint = {a.endpoint: a for a in assignments}
        local_by_endpoint = {s.endpoint: s for s in synced.values()}

        target = (session or "").strip()
        req_hw = (accelerator or "").strip().upper()
        if req_hw == "NONE":
            req_hw = "CPU"

        if target:
            if target in synced:
                s = synced[target]
                self._set_active_session_name(s.name, account_id=aid)
                return s, False
            if target in local_by_endpoint:
                s = local_by_endpoint[target]
                self._set_active_session_name(s.name, account_id=aid)
                return s, False
            if target in by_endpoint:
                s = self._adopt_assignment(by_endpoint[target], account_id=aid)
                self._set_active_session_name(s.name, account_id=aid)
                return s, False
            # Resolve Public API runtime_name (`runtimes/r-...` or bare `r-...`) before creating a duplicate
            norm_target_rn = target.lstrip("/")
            if norm_target_rn and not norm_target_rn.startswith("runtimes/"):
                norm_target_rn = f"runtimes/{norm_target_rn}"
            mapped_ep = lookup_endpoint_by_runtime_name(target, account_id=aid)
            if mapped_ep:
                if mapped_ep in local_by_endpoint:
                    s = local_by_endpoint[mapped_ep]
                    self._set_active_session_name(s.name, account_id=aid)
                    return s, False
                if mapped_ep in by_endpoint:
                    s = self._adopt_assignment(by_endpoint[mapped_ep], account_id=aid)
                    self._set_active_session_name(s.name, account_id=aid)
                    return s, False
            for a in assignments:
                a_rn = str(getattr(a, "runtime_name", "") or "").strip().lstrip("/")
                if not a_rn:
                    continue
                if not a_rn.startswith("runtimes/"):
                    a_rn = f"runtimes/{a_rn}"
                if a_rn == norm_target_rn:
                    if a.endpoint in local_by_endpoint:
                        s = local_by_endpoint[a.endpoint]
                    else:
                        s = self._adopt_assignment(a, account_id=aid)
                    self._set_active_session_name(s.name, account_id=aid)
                    return s, False
            if auto_create:
                hw_to_create = req_hw or "CPU"
                s = self.create_runtime(
                    accelerator=hw_to_create,
                    name=target,
                    high_mem=high_mem,
                    init_kernel=False,
                    client=client,
                    account=account,
                )
                return s, True
            raise RuntimeError(
                f"未找到活跃的 Colab 服务器 '{target}'。"
                f"当前活跃实例：{[s.name for s in synced.values()] or [a.endpoint for a in assignments]}"
            )

        def _matches_hw(accel_val: str) -> bool:
            if not req_hw:
                return True
            return hardware_label(accel_val) == req_hw

        active_name = self._get_active_session_name(account_id=aid)
        if active_name and active_name in synced:
            cand = synced[active_name]
            if _matches_hw(cand.accelerator):
                return cand, False

        matching_local = [s for s in synced.values() if _matches_hw(s.accelerator)]
        if matching_local:
            chosen = matching_local[0]
            self._set_active_session_name(chosen.name, account_id=aid)
            return chosen, False

        matching_cloud = [a for a in assignments if _matches_hw(a.accelerator.value)]
        if matching_cloud:
            s = self._adopt_assignment(matching_cloud[0], account_id=aid)
            self._set_active_session_name(s.name, account_id=aid)
            return s, False

        if auto_create:
            hw_to_create = req_hw or "CPU"
            s = self.create_runtime(
                accelerator=hw_to_create,
                name="",
                high_mem=high_mem,
                init_kernel=False,
                client=client,
                account=account,
            )
            return s, True

        if req_hw:
            raise RuntimeError(
                f"当前没有运行中的 {req_hw} 服务器（且 auto_create=False）。"
            )
        raise RuntimeError(
            "当前没有运行中的 Colab 服务器（且 auto_create=False）。请先新建服务器或启用自动创建。"
        )

    def _refresh_session_token_if_needed(
        self, s: SessionState, account: str = ""
    ) -> SessionState:
        needs_refresh = (
            not s.token
            or not s.url
            or not s.token_expires_at
            or (s.token_expires_at - datetime.now(timezone.utc) <= TOKEN_REFRESH_MARGIN)
        )
        if not needs_refresh:
            return s
        aid = self._resolve_account_scope(account)
        store = self._state_store(aid)
        client, _ = self._require_client(account=account)
        # Fast-path token refresh via Public API GET /v1beta/runtimes/{id} when dual-key runtime_name is known.
        if hasattr(client, "should_use_public_api") and client.should_use_public_api() and hasattr(client, "get_runtime"):
            rn = lookup_runtime_name(s.endpoint, account_id=aid)
            if rn:
                try:
                    rt_info = client.get_runtime(rn)
                    apply_proxy_info(s, proxy_info_from_connection(rt_info.connection_info))
                    store.add(s)
                    return s
                except Exception as exc:
                    logger.debug("Public API get_runtime(%s) refresh fallback to list_assignments: %s", rn, exc)
        assignments = client.list_assignments()
        by_endpoint = {a.endpoint: a for a in assignments}
        if s.endpoint not in by_endpoint:
            store.remove(s.name)
            raise RuntimeError(
                f"Colab 服务器 {s.name} ({s.endpoint}) 已在云端释放或过期，请重新执行以自动新建。"
            )
        apply_proxy_info(s, by_endpoint[s.endpoint].runtime_proxy_info)
        store.add(s)
        return s

    def resolve_endpoint_id(self, endpoint_or_name: str, account: str = "") -> str:
        """Resolve a session name, Public API runtime_name, OR endpoint ID to the canonical Colab endpoint ID."""
        target = (endpoint_or_name or "").strip()
        if not target:
            return ""
        aid: Optional[str] = None
        try:
            aid = self._resolve_account_scope(account)
            local_sessions = self._state_store(aid).list()
            if target in local_sessions:
                return str(local_sessions[target].endpoint)
            for sess in local_sessions.values():
                if sess.endpoint == target:
                    return str(sess.endpoint)
        except Exception:
            pass
        if target.startswith("runtimes/") or target.startswith("r-"):
            mapped = lookup_endpoint_by_runtime_name(target, account_id=aid)
            if mapped:
                return mapped
        return target

    def stop_runtime(self, endpoint_or_name: str, account: str = "") -> str:
        sync_process_proxy_env()
        target = (endpoint_or_name or "").strip()
        if not target:
            raise ValueError("请提供要停止的实例 endpoint 或会话名称")

        aid = self._resolve_account_scope(account)
        client, _ = self._require_client(account=account)
        store: Optional[StateStore] = None
        local_sessions = {}
        try:
            store = self._state_store(aid)
            local_sessions = store.list()
        except Exception as exc:
            logger.debug("Ignoring local StateStore error during stop_runtime: %s", exc)

        endpoint = target
        matched_session: Optional[SessionState] = None
        if target in local_sessions:
            matched_session = local_sessions[target]
            endpoint = matched_session.endpoint
        else:
            if target.startswith("runtimes/") or target.startswith("r-"):
                rev_ep = lookup_endpoint_by_runtime_name(target, account_id=aid)
                if rev_ep:
                    endpoint = rev_ep
            for sess in local_sessions.values():
                if sess.endpoint == endpoint:
                    matched_session = sess
                    break

        if matched_session is not None and matched_session.kernel_id and matched_session.url and matched_session.token:
            try:
                del_url = urljoin(
                    matched_session.url.rstrip("/") + "/",
                    f"api/kernels/{matched_session.kernel_id}",
                )
                with create_proxied_session() as sess_http:
                    sess_http.delete(
                        del_url,
                        params={"authuser": "0", "colab-runtime-proxy-token": matched_session.token},
                        headers={
                            "X-Colab-Runtime-Proxy-Token": matched_session.token,
                            "X-Colab-Client-Agent": "colab-cli",
                        },
                        timeout=3.0,
                    )
            except Exception:
                pass

        client.unassign(endpoint)

        if matched_session is not None and matched_session.url:
            invalidate_telemetry_cache(matched_session.url)
        else:
            invalidate_telemetry_cache()

        if matched_session is not None and store is not None:
            try:
                store.remove(matched_session.name)
            except Exception:
                pass

        try:
            def _prune_spec(settings: dict[str, Any]) -> None:
                bucket = get_mutable_account_bucket(settings, aid)
                cache = bucket.get("runtime_specs_cache")
                if isinstance(cache, dict) and endpoint in cache:
                    del cache[endpoint]
                    bucket["runtime_specs_cache"] = cache
                rmap = bucket.get("runtime_names_map")
                if isinstance(rmap, dict) and endpoint in rmap:
                    del rmap[endpoint]
                    bucket["runtime_names_map"] = rmap

            update_settings(_prune_spec)
        except Exception:
            pass

        time.sleep(0.4)
        return (
            f"{matched_session.name} ({endpoint})"
            if matched_session is not None
            else endpoint
        )

    def restart_kernel(
        self, session: str = "", account: str = ""
    ) -> SessionState:
        sync_process_proxy_env()
        aid = self._resolve_account_scope(account)
        s, _ = self.resolve_or_create_session(
            session=session, auto_create=False, account=account
        )
        s = self._refresh_session_token_if_needed(s, account=account)
        store = self._state_store(aid)

        lock = get_endpoint_lock(s.endpoint)
        with lock:
            def on_started(kid: str) -> None:
                s.kernel_id = kid
                store.add(s)

            def on_sess_started(sid: str) -> None:
                s.session_id = sid
                store.add(s)

            rt = ColabRuntime(
                s.url,
                s.token,
                session_name=s.name,
                kernel_id=s.kernel_id,
                session_id=s.session_id,
                on_kernel_started=on_started,
                on_session_started=on_sess_started,
            )
            try:
                if s.kernel_id:
                    rt.restart(timeout=60.0)
                else:
                    rt.execute_code(
                        "import os; os.makedirs('/content', exist_ok=True); os.chdir('/content')",
                        timeout=60.0,
                    )
            finally:
                rt.stop(shutdown_kernel=False)
                invalidate_telemetry_cache(s.url)
        return s

    def interrupt_kernel(
        self, session: str = "", account: str = ""
    ) -> dict[str, Any]:
        s, _ = self.resolve_or_create_session(
            session=session, auto_create=False, account=account
        )
        if not s.kernel_id:
            raise RuntimeError(f"实例 {s.name} 当前尚未启动远程内核，无需中断")
        s = self._refresh_session_token_if_needed(s, account=account)
        interrupt_url = urljoin(
            s.url.rstrip("/") + "/", f"api/kernels/{s.kernel_id}/interrupt"
        )
        with create_proxied_session() as sess:
            resp = sess.post(
                interrupt_url,
                params={"authuser": "0", "colab-runtime-proxy-token": s.token},
                headers={
                    "X-Colab-Runtime-Proxy-Token": s.token,
                    "X-Colab-Client-Agent": "colab-cli",
                },
                timeout=15,
            )
            if not resp.ok:
                raise RuntimeError(
                    f"内核中断请求失败 (HTTP {resp.status_code}): {resp.text[:200]}"
                )
        return {
            "ok": True,
            "session": s.name,
            "endpoint": s.endpoint,
            "kernel_id": s.kernel_id,
            "hardware": hardware_label(s.accelerator),
        }

    def get_web_url(self, session: str = "", account: str = "") -> dict[str, Any]:
        s, _ = self.resolve_or_create_session(
            session=session, auto_create=False, account=account
        )
        url = build_colab_web_url(s.endpoint)
        return {
            "ok": True,
            "session": s.name,
            "endpoint": s.endpoint,
            "hardware": hardware_label(s.accelerator),
            "web_url": url,
        }
