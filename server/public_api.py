"""Colab Public API (v1beta/runtimes) + Legacy Tunnel API dual-engine client.

Implements official Colab Public API semantics aligned with google-colab-cli PR #260:
- `POST /v1beta/runtimes?runtimeId=r-{uuid}&requestId={uuid}` + async `GET /v1/{op}:wait?timeout=30s`
  long-polling (eliminates legacy `/tun/m/assign` 30-second 503 false failures).
- `GET /v1beta/runtimes`, `GET /v1beta/runtimes/{id}` (token refresh), and
  `DELETE /v1beta/runtimes/{id}?allowMissing=true`.
- `GET /v1beta/runtimespecs` spec eligibility pre-check & caching.
- `x-goog-user-project` injection with automatic 403 quota-project self-healing.
- Dual-key (`endpoint` + `runtime_name`) persistence so Public API and Tunnel API interoperate.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Optional, Union
from urllib.parse import urljoin

import requests
from google.oauth2.credentials import Credentials
from pydantic import ValidationError

from colab_cli.client import (
    ACCEPT_JSON_HEADER,
    Accelerator,
    Assignment,
    AssignmentVariant,
    COLAB_CLIENT_AGENT_HEADER,
    Client,
    ColabEnvironment,
    ColabRequestError,
    ConnectionInfo,
    ListRuntimesResponse,
    ListedAssignment,
    Operation,
    PostAssignmentResponse,
    Prod,
    PublicShape,
    PublicVariant,
    Runtime,
    RuntimeProxyInfo,
    RuntimeSpecKey,
    Shape,
    TooManyAssignmentsError,
    Variant,
)
from colab_cli.utils import get_status_code

from quota_project import (
    QuotaProjectError,
    ensure_quota_project,
    get_cached_quota_project,
    invalidate_quota_project,
)
from settings import (
    collect_preferences,
    get_mutable_account_bucket,
    load_settings,
    lookup_endpoint_by_runtime_name,
    lookup_runtime_name,
    normalize_account_id,
    prune_runtime_name_map,
    record_runtime_name,
    resolve_account_id,
    update_settings,
)

logger = logging.getLogger("colabhub.public_api")

_GRPC_TO_HTTP_STATUS: dict[int, int] = {
    3: 400,  # INVALID_ARGUMENT
    4: 504,  # DEADLINE_EXCEEDED
    5: 404,  # NOT_FOUND
    6: 409,  # ALREADY_EXISTS
    7: 403,  # PERMISSION_DENIED
    8: 503,  # RESOURCE_EXHAUSTED (capacity/stockout; distinct from HTTP 429 rate-limit)
    9: 412,  # FAILED_PRECONDITION (too many active runtimes)
    16: 401,  # UNAUTHENTICATED
}

_SPECS_CACHE_TTL_SEC = 600.0
_specs_mem_cache_lock = threading.Lock()
_specs_mem_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}


_TOO_MANY_RUNTIMES_RE = re.compile(
    r"too\s+many\s+(?:active\s+|concurrent\s+)?(?:sessions?|runtimes?|assignments?|backends?)|"
    r"too_many_(?:active_)?(?:runtimes?|assignments?|sessions?)|"
    r"max(?:imum)?\s+(?:concurrent\s+)?(?:active\s+)?(?:sessions?|runtimes?|assignments?)|"
    r"concurrent\s+(?:sessions?|runtimes?|assignments?)\s+limit|"
    r"(?:sessions?|runtimes?|assignments?)\s+limit\s+(?:reached|exceeded)|"
    r"terminate\s+(?:other|an\s+existing)\s+sessions?",
    flags=re.I,
)

_RATE_LIMIT_DETAIL_RE = re.compile(
    r"rate[_ ]limit(?:ed|_exceeded)?|too[_ ]many[_ ]requests",
    flags=re.I,
)

_ACCOUNT_POLICY_403_TOKENS = (
    "TOO_MANY_ACTIVE_RUNTIMES",
    "QUOTA_EXCEEDED_USAGE_TIME",
    "DENYLIST",
)


def _is_explicit_too_many_message(text: str) -> bool:
    return bool(text and _TOO_MANY_RUNTIMES_RE.search(text))


def _extract_google_error_detail(fallback_msg: str, body: Any = None) -> str:
    """Extract concise human-readable Google API error message + ErrorInfo reason from op.error or JSON HTTP body."""
    parsed: Any = body
    if isinstance(body, str) and body.strip():
        cleaned = body.lstrip(")]}'\n ").strip()
        try:
            parsed = json.loads(cleaned)
        except Exception:
            parsed = None

    err_obj: Optional[dict[str, Any]] = None
    if isinstance(parsed, dict):
        if isinstance(parsed.get("error"), dict):
            err_obj = parsed["error"]
        elif any(k in parsed for k in ("message", "status", "details", "code")):
            err_obj = parsed

    msg = ""
    status_str = ""
    reasons: list[str] = []
    if err_obj is not None:
        raw_m = str(err_obj.get("message") or "").strip()
        if raw_m:
            msg = raw_m
        raw_s = str(err_obj.get("status") or "").strip()
        if raw_s:
            status_str = raw_s
        details = err_obj.get("details")
        if isinstance(details, list):
            for item in details:
                if not isinstance(item, dict):
                    continue
                r = str(item.get("reason") or "").strip()
                if r and r not in reasons:
                    reasons.append(r)
                detail_msg = str(item.get("detail") or item.get("description") or "").strip()
                if detail_msg and detail_msg not in msg and len(reasons) < 3:
                    reasons.append(detail_msg[:80])

    if not msg:
        msg = str(fallback_msg or "").strip()
    msg = re.sub(r"\s+", " ", msg).strip()
    parts: list[str] = []
    if status_str and status_str.upper() not in msg.upper():
        parts.append(status_str)
    if msg:
        parts.append(msg)
    if reasons:
        reason_str = ", ".join(reasons[:3])
        if reason_str.lower() not in msg.lower():
            parts.append(f"[{reason_str}]")
    out = " ".join(parts).strip()
    return out[:220]


def _make_precondition_exception(
    detail: str,
    *,
    raw_exc: Optional[ColabRequestError] = None,
    response_body: Optional[str] = None,
) -> Exception:
    """Return TooManyAssignmentsError only for explicit concurrency-limit messages; keep raw FAILED_PRECONDITION otherwise."""
    clean_detail = (detail or "").strip() or "FAILED_PRECONDITION"
    if _is_explicit_too_many_message(clean_detail):
        err: Exception = TooManyAssignmentsError(clean_detail)
        setattr(err, "grpc_code", 9)
        setattr(err, "raw_error_detail", clean_detail)
        return err
    if raw_exc is not None:
        setattr(raw_exc, "grpc_code", 9)
        setattr(raw_exc, "raw_error_detail", clean_detail)
        return raw_exc
    fake_resp = requests.Response()
    fake_resp.status_code = 412
    fake_resp.reason = clean_detail[:120]
    fake_resp.headers["X-ColabHub-Grpc-Code"] = "9"
    err = ColabRequestError(
        f"FAILED_PRECONDITION: {clean_detail}",
        request=None,
        response=fake_resp,
        response_body=response_body,
    )
    setattr(err, "grpc_code", 9)
    setattr(err, "raw_error_detail", clean_detail)
    return err


def clear_specs_mem_cache(account_id: Optional[str] = None) -> None:
    """Clear in-memory /v1beta/runtimespecs cache for a specific account or all accounts."""
    with _specs_mem_cache_lock:
        if account_id is None:
            _specs_mem_cache.clear()
            return
        raw = (account_id or "").strip()
        s = load_settings()
        canonical = resolve_account_id(s, raw, strict=False) if raw else None
        for key in {k for k in (canonical, normalize_account_id(raw)) if k}:
            _specs_mem_cache.pop(key, None)


def _normalize_runtime_dict(raw: Any) -> dict[str, Any]:
    """Fill omitted ProtoJSON default fields so Runtime.model_validate() handles CPU/Standard runtimes cleanly."""
    if not isinstance(raw, dict):
        return {}
    out = dict(raw)
    spec_raw = out.get("runtimeSpec")
    if spec_raw is None and isinstance(out.get("runtime_spec"), dict):
        spec_raw = out.get("runtime_spec")
    spec = dict(spec_raw) if isinstance(spec_raw, dict) else {}
    raw_var = spec.get("variant")
    if not raw_var or str(raw_var).strip() == "":
        spec["variant"] = "VARIANT_CPU"
    if spec.get("accelerator") is None:
        spec["accelerator"] = ""
    raw_shape = spec.get("shape")
    if not raw_shape or str(raw_shape).strip() == "":
        spec["shape"] = "SHAPE_STANDARD"
    out["runtimeSpec"] = spec

    conn_raw = out.get("connectionInfo")
    if conn_raw is None and isinstance(out.get("connection_info"), dict):
        conn_raw = out.get("connection_info")
    if isinstance(conn_raw, dict):
        conn = dict(conn_raw)
        if conn.get("expireTime") is None and conn.get("expire_time") is None:
            conn["expireTime"] = ""
        out["connectionInfo"] = conn
    return out


def _normalize_list_runtimes_dict(raw: Any) -> dict[str, Any]:
    """Normalize raw GET /v1beta/runtimes payload before ListRuntimesResponse.model_validate()."""
    if not isinstance(raw, dict):
        return {"runtimes": []}
    out = dict(raw)
    rts = out.get("runtimes")
    if isinstance(rts, list):
        out["runtimes"] = [_normalize_runtime_dict(r) for r in rts if isinstance(r, dict)]
    return out


def proxy_info_from_connection(conn: ConnectionInfo) -> RuntimeProxyInfo:
    expires_in = 3600
    try:
        dt = datetime.fromisoformat(conn.expire_time.replace("Z", "+00:00"))
        expires_in = max(0, int((dt - datetime.now(timezone.utc)).total_seconds()))
    except Exception:
        pass
    return RuntimeProxyInfo(
        token=conn.token,
        tokenExpiresInSeconds=expires_in,
        url=conn.url,
    )


def map_public_runtime_spec(
    spec: RuntimeSpecKey,
) -> tuple[AssignmentVariant, Accelerator, Shape]:
    shape = Shape.HIGH_RAM if spec.shape == PublicShape.SHAPE_HIGHMEM else Shape.STANDARD
    if spec.variant == PublicVariant.VARIANT_GPU:
        variant = AssignmentVariant.GPU
    elif spec.variant == PublicVariant.VARIANT_TPU:
        variant = AssignmentVariant.TPU
    else:
        variant = AssignmentVariant.DEFAULT
    raw_acc = (spec.accelerator or "").strip().upper()
    raw_acc = raw_acc.removeprefix("ACCELERATOR_").removeprefix("NVIDIA_")
    if raw_acc in ("", "NONE", "CPU"):
        accelerator = Accelerator.NONE
    else:
        try:
            accelerator = Accelerator(raw_acc)
        except ValueError:
            accelerator = Accelerator.NONE
    return variant, accelerator, shape


def normalize_runtime_name(raw: Optional[str]) -> str:
    clean = (raw or "").strip().lstrip("/")
    if not clean:
        return ""
    return clean if clean.startswith("runtimes/") else f"runtimes/{clean}"


def _quota_project_403_reason(body: str) -> Optional[str]:
    u = (body or "").upper()
    if any(k in u for k in _ACCOUNT_POLICY_403_TOKENS):
        return None
    if "PROJECT_DELETED" in u or "PROJECT HAS BEEN DELETED" in u:
        return "PROJECT_DELETED"
    if any(k in u for k in ("USER_PROJECT_DENIED", "CONSUMER_INVALID", "X-GOOG-USER-PROJECT")):
        return "USER_PROJECT_DENIED"
    if any(k in u for k in ("SERVICE_DISABLED", "HAS NOT BEEN USED IN PROJECT", "ENABLE IT BY VISITING")):
        return "SERVICE_DISABLED"
    return None


def _parse_runtimespecs_payload(data: dict[str, Any]) -> list[dict[str, Any]]:
    raw_list = data.get("runtimeSpecs") or data.get("specs") or []
    if not isinstance(raw_list, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        src = entry.get("key") or entry.get("runtimeSpec") or entry.get("runtime_spec") or entry
        if not isinstance(src, dict):
            continue
        variant = str(src.get("variant") or "").strip().upper()
        acc = str(src.get("accelerator") or "").strip().upper()
        acc = acc.removeprefix("ACCELERATOR_").removeprefix("NVIDIA_")
        shape = str(src.get("shape") or "SHAPE_STANDARD").strip().upper()
        eligible = bool(entry.get("eligible", True))
        if not variant and not acc:
            continue
        hw = "CPU" if (acc in ("", "NONE", "CPU") or variant == "VARIANT_CPU") else acc
        high_mem = shape == "SHAPE_HIGHMEM"
        key = (variant or hw, hw, shape)
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "variant": variant or ("VARIANT_CPU" if hw == "CPU" else "VARIANT_GPU"),
                "accelerator": hw,
                "shape": shape,
                "high_mem": high_mem,
                "eligible": eligible,
            }
        )
    return out


class DualEngineClient(Client):
    """Drop-in colab_cli.client.Client supporting both Official Public API v1beta and Tunnel API."""

    def __init__(
        self,
        env: ColabEnvironment,
        session: Any,
        *,
        creds: Optional[Credentials] = None,
        account_id: Optional[str] = None,
        api_backend: Optional[str] = None,
        quota_project_fn: Optional[Callable[..., str]] = None,
        logger_obj: Optional[logging.Logger] = None,
    ) -> None:
        self._creds = creds
        self._account_id = account_id
        self._api_backend_override = (api_backend or "").strip().lower() or None
        self._quota_project_fn = quota_project_fn or ensure_quota_project
        self._runtime_names_local: dict[str, str] = {}
        super().__init__(env, session, logger=logger_obj or logger, use_public_api=False)

    @property
    def api_backend_mode(self) -> str:
        if self._api_backend_override in ("auto", "public", "tunnel"):
            return self._api_backend_override
        return collect_preferences(load_settings()).get("api_backend", "auto")

    def should_use_public_api(self) -> bool:
        mode = self.api_backend_mode
        if mode == "tunnel":
            return False
        if mode == "public":
            return True
        # mode == "auto": prefer Public API automatically once a free quota project is initialized.
        pid, enabled = get_cached_quota_project(self._account_id)
        return bool(pid and enabled)

    @property
    def active_engine_name(self) -> str:
        return "public_api_v1beta" if self.should_use_public_api() else "tunnel_legacy"

    def _resolve_quota_project(
        self, *, force_refresh: bool = False, exclude_project_id: str = ""
    ) -> str:
        if not force_refresh and not exclude_project_id:
            pid, enabled = get_cached_quota_project(self._account_id)
            if pid and enabled:
                return pid
        if self._creds is None:
            raise QuotaProjectError(
                "AUTH_ERROR",
                "当前客户端未绑定 OAuth 凭据，无法自动初始化免费 GCP 配额项目。",
            )
        return self._quota_project_fn(
            self._creds,
            self._account_id,
            force_refresh=force_refresh,
            exclude_project_id=exclude_project_id,
        )

    def _issue_public_request(
        self,
        path: str,
        *,
        method: str = "GET",
        params: Optional[dict[str, str]] = None,
        json_body: Optional[dict[str, Any]] = None,
        timeout: float = 45.0,
    ) -> dict[str, Any]:
        """Issue a request to colaboratory.googleapis.com with x-goog-user-project and 403 self-healing."""
        clean_path = path if path.startswith("/") else f"/{path}"
        url = urljoin(self.colab_public_api.rstrip("/") + "/", clean_path.lstrip("/"))
        qp_id = self._resolve_quota_project()

        for attempt in range(2):
            headers = {
                ACCEPT_JSON_HEADER["key"]: ACCEPT_JSON_HEADER["value"],
                COLAB_CLIENT_AGENT_HEADER["key"]: COLAB_CLIENT_AGENT_HEADER["value"],
                "x-goog-user-project": qp_id,
            }
            kwargs: dict[str, Any] = {
                "headers": headers,
                "params": params,
                "timeout": timeout,
            }
            if json_body is not None:
                headers["Content-Type"] = "application/json"
                kwargs["json"] = json_body
            elif method.upper() == "POST":
                kwargs["data"] = b"{}"

            resp = self.session.request(method.upper(), url, **kwargs)
            body_text = self._strip_xssi_prefix(getattr(resp, "text", "") or "")
            if resp.ok:
                if not body_text.strip():
                    return {}
                return json.loads(body_text)

            if resp.status_code == 403 and attempt == 0:
                reason = _quota_project_403_reason(body_text)
                if reason:
                    clear_proj = reason != "SERVICE_DISABLED"
                    inv = invalidate_quota_project(
                        self._account_id,
                        clear_project=clear_proj,
                        expected_project_id=qp_id,
                    )
                    qp_id = self._resolve_quota_project(
                        force_refresh=inv,
                        exclude_project_id=qp_id if clear_proj else "",
                    )
                    continue

            raise ColabRequestError(
                f"Colab Public API {method.upper()} {clean_path} failed ({resp.status_code}): {resp.reason}",
                request=resp.request,
                response=resp,
                response_body=body_text,
            )

        raise RuntimeError("Colab Public API request exhausted retries")

    def _call_with_public_retries(
        self, fn: Callable[[], dict[str, Any]], *, max_retries: int = 3
    ) -> dict[str, Any]:
        backoff = max(0.5, float(os.getenv("COLAB_CLI_RETRY_BACKOFF", "3")))
        for attempt in range(max_retries + 1):
            try:
                return fn()
            except (ColabRequestError, requests.exceptions.ReadTimeout) as exc:
                status = get_status_code(exc) if isinstance(exc, ColabRequestError) else None
                if status == 412:
                    detail = _extract_google_error_detail(
                        str(exc), getattr(exc, "response_body", None)
                    )
                    pre_exc = _make_precondition_exception(detail, raw_exc=exc)
                    if pre_exc is exc:
                        raise
                    raise pre_exc from exc
                retryable = isinstance(exc, requests.exceptions.ReadTimeout) or status in (
                    502,
                    503,
                    504,
                )
                if not retryable or attempt >= max_retries:
                    raise
                delay = min(15.0, backoff * (2 ** attempt))
                logger.warning("Public API transient error (%s); retrying in %.1fs", status or "timeout", delay)
                time.sleep(delay)
        raise RuntimeError("Public API retries exhausted")

    def _canonical_account_id(self) -> Optional[str]:
        s = load_settings()
        raw = (self._account_id or "").strip()
        resolved = resolve_account_id(s, raw, strict=False)
        if resolved:
            return resolved
        return normalize_account_id(raw) or None

    def get_runtime(self, runtime_name: str) -> Runtime:
        rn = normalize_runtime_name(runtime_name)
        if not rn:
            raise ValueError("runtime_name 不能为空")
        data = self._issue_public_request(f"/v1beta/{rn}", method="GET", timeout=15.0)
        rt = Runtime.model_validate(_normalize_runtime_dict(data))
        ep = rt.connection_info.endpoint or rt.name.removeprefix("runtimes/")
        if ep and rt.name:
            self._remember_runtime_name(ep, rt.name)
        return rt

    def list_runtime_specs(self, *, force_refresh: bool = False) -> list[dict[str, Any]]:
        """Query GET /v1beta/runtimespecs for account-level spec eligibility pre-checks."""
        canonical_aid = self._canonical_account_id()
        cache_key = canonical_aid or "default"
        now = time.monotonic()
        if not force_refresh:
            with _specs_mem_cache_lock:
                cached = _specs_mem_cache.get(cache_key)
                if cached and (now - cached[0]) < _SPECS_CACHE_TTL_SEC:
                    return list(cached[1])
        data = self._issue_public_request("/v1beta/runtimespecs", method="GET", timeout=15.0)
        specs = _parse_runtimespecs_payload(data)
        with _specs_mem_cache_lock:
            _specs_mem_cache[cache_key] = (now, specs)
        try:
            def _save_catalog(s: dict[str, Any]) -> None:
                accounts = s.get("accounts")
                if isinstance(accounts, dict) and accounts:
                    target = resolve_account_id(s, canonical_aid or "", strict=False)
                    if not target or not isinstance(accounts.get(target), dict):
                        return
                    bucket = accounts[target]
                else:
                    bucket = get_mutable_account_bucket(s, canonical_aid)
                bucket["runtime_specs_catalog"] = specs

            update_settings(_save_catalog)
        except Exception:
            pass
        return specs

    def is_spec_eligible(self, accelerator: str, *, high_mem: bool = False) -> Optional[bool]:
        """Return True/False if `/v1beta/runtimespecs` explicitly reports eligibility, or None if unknown."""
        if not self.should_use_public_api():
            return None
        try:
            specs = self.list_runtime_specs(force_refresh=False)
        except Exception as exc:
            logger.debug("Skipping runtimespecs pre-check due to error: %s", exc)
            return None
        if not specs:
            return None
        hw = (accelerator or "CPU").strip().upper()
        hw = hw.removeprefix("ACCELERATOR_").removeprefix("NVIDIA_")
        if hw in ("", "NONE"):
            hw = "CPU"
        want_shape = "SHAPE_HIGHMEM" if high_mem else "SHAPE_STANDARD"
        matching_hw = [sp for sp in specs if sp.get("accelerator") == hw]
        if not matching_hw:
            return None
        exact = [sp for sp in matching_hw if sp.get("shape") == want_shape]
        if exact:
            return any(bool(sp.get("eligible", True)) for sp in exact)
        return any(bool(sp.get("eligible", True)) for sp in matching_hw)

    def _remember_runtime_name(self, endpoint: str, runtime_name: str) -> None:
        ep = (endpoint or "").strip()
        rn = normalize_runtime_name(runtime_name)
        if not ep or not rn:
            return
        self._runtime_names_local[ep] = rn
        record_runtime_name(ep, rn, account_id=self._canonical_account_id())

    def resolve_runtime_name(self, endpoint: str) -> Optional[str]:
        ep = (endpoint or "").strip()
        if not ep:
            return None
        if ep.startswith("runtimes/"):
            return ep
        if ep in self._runtime_names_local:
            return self._runtime_names_local[ep]
        return lookup_runtime_name(ep, account_id=self._canonical_account_id())

    def _resolve_endpoint_from_runtime_name(self, runtime_name: str) -> Optional[str]:
        rn = normalize_runtime_name(runtime_name)
        if not rn:
            return None
        for ep, mapped_rn in self._runtime_names_local.items():
            if normalize_runtime_name(mapped_rn) == rn and not ep.startswith("runtimes/"):
                return ep
        found = lookup_endpoint_by_runtime_name(rn, account_id=self._canonical_account_id())
        if found and not found.startswith("runtimes/"):
            return found
        return None

    def _list_assignments_public_v1beta(
        self, *, timeout: float = 15.0
    ) -> list[ListedAssignment]:
        data = self._issue_public_request("/v1beta/runtimes", method="GET", timeout=timeout)
        resp = ListRuntimesResponse.model_validate(_normalize_list_runtimes_dict(data))
        runtimes = resp.runtimes or []
        assignments: list[ListedAssignment] = []
        active_eps: set[str] = set()
        for r in runtimes:
            mapped_variant, mapped_acc, mapped_shape = map_public_runtime_spec(r.runtime_spec)
            ep = r.connection_info.endpoint or r.name.removeprefix("runtimes/")
            active_eps.add(ep)
            if r.name:
                self._remember_runtime_name(ep, r.name)
            la = ListedAssignment(
                accelerator=mapped_acc,
                endpoint=ep,
                variant=mapped_variant,
                machineShape=mapped_shape,
                runtimeProxyInfo=proxy_info_from_connection(r.connection_info),
            )
            # Attach runtime_name dynamically for callers inspecting dual-key metadata.
            object.__setattr__(la, "runtime_name", r.name)
            assignments.append(la)
        prune_runtime_name_map(active_eps, account_id=self._canonical_account_id())
        return assignments

    def list_assignments(self) -> list[ListedAssignment]:
        if not self.should_use_public_api():
            return self._list_assignments_tunnel()
        req_to = float(getattr(self, "_active_list_timeout", 0.0) or 15.0)
        try:
            return self._list_assignments_public_v1beta(timeout=req_to)
        except (QuotaProjectError, ColabRequestError, ValidationError, ValueError) as exc:
            if self.api_backend_mode == "auto":
                logger.warning("Public API list_assignments failed in auto mode, falling back to tunnel: %s", exc)
                return self._list_assignments_tunnel()
            raise

    def _assign_tunnel_single_shot(
        self,
        notebook_hash: uuid.UUID,
        variant: Optional[Variant] = None,
        accelerator: Optional[Accelerator] = None,
        shape: Optional[Shape] = None,
    ) -> Union[PostAssignmentResponse, Assignment]:
        """Single-attempt Tunnel assign (no 3x internal retry + 70s silent sleep; sniper handles retries)."""
        assignment = self._get_assignment(notebook_hash, variant, accelerator, shape)
        if isinstance(assignment, Assignment):
            return assignment
        try:
            return self._post_assignment(
                notebook_hash, assignment.token, variant, accelerator, shape
            )
        except ColabRequestError as exc:
            if get_status_code(exc) == 412:
                detail = _extract_google_error_detail(
                    str(exc), getattr(exc, "response_body", None)
                )
                pre_exc = _make_precondition_exception(detail, raw_exc=exc)
                if pre_exc is exc:
                    raise
                raise pre_exc from exc
            raise

    def _assign_public_v1beta(
        self,
        notebook_hash: uuid.UUID,
        variant: Optional[Variant] = None,
        accelerator: Optional[Accelerator] = None,
        shape: Optional[Shape] = None,
        *,
        single_attempt: bool = False,
    ) -> Union[PostAssignmentResponse, Assignment]:
        runtime_id = f"r-{notebook_hash}"
        request_id = str(uuid.uuid4())
        if variant == Variant.GPU:
            pub_variant = PublicVariant.VARIANT_GPU.value
        elif variant == Variant.TPU:
            pub_variant = PublicVariant.VARIANT_TPU.value
        else:
            pub_variant = PublicVariant.VARIANT_CPU.value
        pub_acc = accelerator.value if accelerator else Accelerator.NONE.value
        pub_shape = (
            PublicShape.SHAPE_HIGHMEM.value
            if shape == Shape.HIGH_RAM
            else PublicShape.SHAPE_STANDARD.value
        )

        post_dispatched = False
        post_completed = False
        try:
            post_dispatched = True
            try:
                op_dict = self._call_with_public_retries(
                    lambda: self._issue_public_request(
                        "/v1beta/runtimes",
                        method="POST",
                        params={"runtimeId": runtime_id, "requestId": request_id},
                        json_body={
                            "runtimeSpec": {
                                "variant": pub_variant,
                                "accelerator": pub_acc,
                                "shape": pub_shape,
                            }
                        },
                        timeout=45.0,
                    ),
                    max_retries=0 if single_attempt else 3,
                )
            except ColabRequestError as exc:
                if get_status_code(exc) == 409:
                    post_completed = True
                    rt = self.get_runtime(f"runtimes/{runtime_id}")
                    ep = rt.connection_info.endpoint or rt.name.removeprefix("runtimes/")
                    self._remember_runtime_name(ep, rt.name)
                    assign_obj = Assignment(
                        endpoint=ep,
                        runtimeProxyInfo=proxy_info_from_connection(rt.connection_info),
                    )
                    object.__setattr__(assign_obj, "runtime_name", rt.name)
                    return assign_obj
                raise
            post_completed = True
            op = Operation.model_validate(op_dict)

            default_polls = "3" if single_attempt else "10"
            max_polls = max(1, int(os.getenv("COLAB_CLI_PUBLIC_WAIT_POLLS", default_polls)))
            polls = 0
            while not op.done:
                op_name = (op.name or "").strip().lstrip("/")
                if not op_name:
                    raise ColabRequestError(
                        f"Colab Public API 返回未完成操作但缺少 operation.name (runtime_id={runtime_id})",
                        request=None,
                        response=None,
                        response_body=op.model_dump_json(),
                    )
                if polls >= max_polls:
                    raise TimeoutError(f"等待 Colab Public API 创建操作超时 ({op.name})")
                polls += 1
                wait_path = f"/{op_name}:wait" if op_name.startswith(("v1/", "v1beta/")) else f"/v1/{op_name}:wait"
                op_dict = self._call_with_public_retries(
                    lambda wp=wait_path: self._issue_public_request(
                        wp, method="GET", params={"timeout": "30s"}, timeout=45.0
                    ),
                    max_retries=1 if single_attempt else 3,
                )
                op = Operation.model_validate(op_dict)

            if op.error is not None:
                code = int(op.error.code or 500)
                msg = op.error.message or "Colab Public API 创建实例失败"
                raw_err_obj = op_dict.get("error") if isinstance(op_dict, dict) else None
                detail = _extract_google_error_detail(msg, raw_err_obj or op.model_dump())
                if code == 9:
                    raise _make_precondition_exception(
                        detail, response_body=op.model_dump_json()
                    )
                if code == 6:
                    rt = self.get_runtime(f"runtimes/{runtime_id}")
                    ep = rt.connection_info.endpoint or rt.name.removeprefix("runtimes/")
                    self._remember_runtime_name(ep, rt.name)
                    assign_obj = Assignment(
                        endpoint=ep,
                        runtimeProxyInfo=proxy_info_from_connection(rt.connection_info),
                    )
                    object.__setattr__(assign_obj, "runtime_name", rt.name)
                    return assign_obj
                is_rate_limit_429 = code == 8 and bool(
                    _RATE_LIMIT_DETAIL_RE.search(detail)
                    or _RATE_LIMIT_DETAIL_RE.search(op.model_dump_json())
                )
                fake_resp = requests.Response()
                if is_rate_limit_429:
                    fake_resp.status_code = 429
                else:
                    fake_resp.status_code = _GRPC_TO_HTTP_STATUS.get(code, 500)
                    fake_resp.headers["X-ColabHub-Grpc-Code"] = str(code)
                fake_resp.reason = detail[:120]
                err = ColabRequestError(
                    detail or msg,
                    request=None,
                    response=fake_resp,
                    response_body=op.model_dump_json(),
                )
                if not is_rate_limit_429:
                    setattr(err, "grpc_code", code)
                setattr(err, "raw_error_detail", detail)
                raise err

            if isinstance(op.response, dict) and (
                op.response.get("connectionInfo") or op.response.get("connection_info")
            ):
                rt = Runtime.model_validate(_normalize_runtime_dict(op.response))
            else:
                rt = self.get_runtime(f"runtimes/{runtime_id}")
            mapped_variant, mapped_acc, _ = map_public_runtime_spec(rt.runtime_spec)
            ep = rt.connection_info.endpoint or rt.name.removeprefix("runtimes/")
            if rt.name:
                self._remember_runtime_name(ep, rt.name)
            res = PostAssignmentResponse(
                accelerator=mapped_acc,
                endpoint=ep,
                runtimeProxyInfo=proxy_info_from_connection(rt.connection_info),
                variant=mapped_variant,
            )
            object.__setattr__(res, "runtime_name", rt.name)
            return res
        except Exception as exc:
            is_pre_post_reject = (
                not post_completed
                and (
                    isinstance(exc, QuotaProjectError)
                    or (
                        isinstance(exc, ColabRequestError)
                        and get_status_code(exc) in (400, 403, 404)
                    )
                )
            )
            if post_dispatched and not is_pre_post_reject:
                try:
                    setattr(exc, "_colabhub_no_tunnel_fallback", True)
                except Exception:
                    pass
            raise

    def assign(
        self,
        notebook_hash: uuid.UUID,
        variant: Optional[Variant] = None,
        accelerator: Optional[Accelerator] = None,
        shape: Optional[Shape] = None,
        *,
        single_attempt: bool = False,
    ) -> Union[PostAssignmentResponse, Assignment]:
        if not self.should_use_public_api():
            if single_attempt:
                return self._assign_tunnel_single_shot(
                    notebook_hash, variant=variant, accelerator=accelerator, shape=shape
                )
            return super().assign(
                notebook_hash, variant=variant, accelerator=accelerator, shape=shape
            )
        try:
            return self._assign_public_v1beta(
                notebook_hash,
                variant=variant,
                accelerator=accelerator,
                shape=shape,
                single_attempt=single_attempt,
            )
        except (QuotaProjectError, ColabRequestError, ValidationError, ValueError) as exc:
            # Never fall back to legacy /tun/m/assign after POST /v1beta/runtimes was dispatched
            # (re-raise so anti-duplicate reconciliation runs instead of allocating a duplicate paid GPU).
            if getattr(exc, "_colabhub_no_tunnel_fallback", False):
                raise
            # Never fall back to legacy /tun/m/assign on genuine capacity/quota/rate-limit/account-policy answers from Public API
            grpc_code = getattr(exc, "grpc_code", None)
            st_code = get_status_code(exc) if isinstance(exc, ColabRequestError) else None
            body_up = str(getattr(exc, "response_body", "") or "").upper()
            msg_up = str(exc or "").upper()
            reason_up = str(getattr(getattr(exc, "response", None), "reason", "") or "").upper()
            combined_403_up = f"{body_up} {msg_up} {reason_up}"
            is_account_policy_403 = (
                isinstance(exc, ColabRequestError)
                and st_code == 403
                and any(tok in combined_403_up for tok in _ACCOUNT_POLICY_403_TOKENS)
            )
            is_capacity_or_limit = (
                grpc_code in (8, 9)
                or st_code == 429
                or is_account_policy_403
                or "RESOURCE_EXHAUSTED" in body_up
                or (isinstance(exc, ColabRequestError) and st_code == 503 and grpc_code == 8)
            )
            if self.api_backend_mode == "auto" and not is_capacity_or_limit:
                logger.warning("Public API assign failed in auto mode, falling back to tunnel: %s", exc)
                if single_attempt:
                    return self._assign_tunnel_single_shot(
                        notebook_hash, variant=variant, accelerator=accelerator, shape=shape
                    )
                return super().assign(
                    notebook_hash, variant=variant, accelerator=accelerator, shape=shape
                )
            raise

    def unassign(self, endpoint: str, runtime_name: str = "") -> Any:
        ep_clean = (endpoint or "").strip()
        last_public_exc: Optional[Exception] = None
        if self.should_use_public_api():
            rn = normalize_runtime_name(runtime_name) or self.resolve_runtime_name(ep_clean)
            listed_ok = False
            if not rn:
                try:
                    self._list_assignments_public_v1beta()
                    listed_ok = True
                    rn = self.resolve_runtime_name(ep_clean)
                except Exception as exc:
                    if self.api_backend_mode != "auto":
                        raise
                    last_public_exc = exc
                    logger.warning(
                        "Public API list_assignments during unassign failed in auto mode (%s), falling back to tunnel",
                        exc,
                    )
                    rn = None
            if not rn:
                if self.api_backend_mode == "public":
                    if listed_ok:
                        return {}
                    if last_public_exc is not None:
                        raise last_public_exc
                    raise RuntimeError(
                        f"未能确认实例 '{ep_clean}' 的 Public API runtime_name，无法安全释放"
                    )
            else:
                try:
                    return self._issue_public_request(
                        f"/v1beta/{rn}",
                        method="DELETE",
                        params={"allowMissing": "true"},
                        timeout=15.0,
                    )
                except (QuotaProjectError, ColabRequestError, ValidationError, ValueError) as exc:
                    if isinstance(exc, ColabRequestError) and get_status_code(exc) == 404:
                        return {}
                    if self.api_backend_mode != "auto":
                        raise
                    last_public_exc = exc
                    logger.warning(
                        "Public API DELETE %s failed in auto mode (%s), falling back to tunnel",
                        rn,
                        exc,
                    )

        tunnel_ep = ep_clean
        if tunnel_ep.startswith("runtimes/"):
            resolved_ep = self._resolve_endpoint_from_runtime_name(tunnel_ep)
            if not resolved_ep:
                if last_public_exc is not None:
                    raise last_public_exc
                raise ValueError(
                    f"无法将 Public API runtime_name '{tunnel_ep}' 映射为 Tunnel endpoint ID"
                )
            tunnel_ep = resolved_ep
        return super().unassign(tunnel_ep)
