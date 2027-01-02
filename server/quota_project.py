"""Zero-gcloud automatic free GCP Quota Project bootstrap for Colab Public API (v1beta/runtimes).

Uses the user's existing official google-colab-cli OAuth token (which already carries
`cloud-platform` and `colaboratory` scopes) to:
1. Search active free quota projects (reusing `colabhub-api-*`, `agy-colab-api-*`,
   `colab-cli-public-api-*`, or `Default Gemini Project`).
2. Or automatically create a free quota project `colabhub-api-<rand>` via Cloud Resource
   Manager v3 (no billing / credit card required; Colab charges only personal CU).
3. Enable `serviceusage.googleapis.com` (if needed) and `colaboratory.googleapis.com`
   via Service Usage v1 and poll LRO completion.
4. Detect `TOS_NOT_ACCEPTED` and return a one-click GCP Terms of Service consent URL.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import re
import secrets
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import quote, urlencode

import requests
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import AuthorizedSession, Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials

from proxy_tunnel import get_requests_proxies
from secrets_vault import scrub_secrets
from settings import (
    collect_preferences,
    get_account_settings,
    load_settings,
    normalize_account_id,
    resolve_account_id,
    update_settings,
)

logger = logging.getLogger("colabhub.quota_project")

DEFAULT_CRM_DOMAIN = "https://cloudresourcemanager.googleapis.com"
DEFAULT_SERVICE_USAGE_DOMAIN = "https://serviceusage.googleapis.com"
COLAB_PUBLIC_API_SERVICE = "colaboratory.googleapis.com"
SERVICE_USAGE_API_SERVICE = "serviceusage.googleapis.com"
GCP_TOS_CONSOLE_URL = "https://console.cloud.google.com/"

_TOS_RE = re.compile(
    r"TOS_NOT_ACCEPTED|TERMS[_ ]OF[_ ]SERVICE|ACCEPT THE TERMS|MUST ACCEPT GOOGLE CLOUD",
    re.I,
)
_SU_DISABLED_RE = re.compile(
    r"SERVICE_DISABLED|HAS NOT BEEN USED IN PROJECT|IT IS DISABLED",
    re.I,
)
_SU_SVC_RE = re.compile(
    r"SERVICEUSAGE\.GOOGLEAPIS\.COM|SERVICE USAGE API",
    re.I,
)
_SCOPE_INSUFFICIENT_RE = re.compile(
    r"ACCESS_TOKEN_SCOPE_INSUFFICIENT|INSUFFICIENT AUTHENTICATION SCOPES",
    re.I,
)


@dataclass
class _Flight:
    event: threading.Event = field(default_factory=threading.Event)
    result: Optional[str] = None
    error: Optional[Exception] = None


_inflight_lock = threading.Lock()
_inflight_flights: dict[tuple[str, str, str], _Flight] = {}


class QuotaProjectError(RuntimeError):
    """Structured error raised while bootstrapping or validating a free GCP Quota Project."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status: Optional[int] = None,
        tos_url: str = "",
    ) -> None:
        super().__init__(scrub_secrets(message))
        self.code = code
        self.status = status
        self.tos_url = tos_url


def is_tos_not_accepted_error(raw: Any) -> bool:
    text = raw if isinstance(raw, str) else json.dumps(raw or "", ensure_ascii=False)
    return bool(_TOS_RE.search(text))


def _is_service_usage_disabled(raw: str) -> bool:
    return bool(_SU_DISABLED_RE.search(raw or "") and _SU_SVC_RE.search(raw or ""))


def build_gcp_tos_consent_url(email: str = "") -> str:
    clean = (email or "").strip()
    if not clean:
        return GCP_TOS_CONSOLE_URL
    qs = urlencode({"Email": clean, "continue": GCP_TOS_CONSOLE_URL})
    return f"https://accounts.google.com/AccountChooser?{qs}"


def _free_project_priority(project: dict[str, Any]) -> int:
    pid = str(project.get("projectId") or "").strip()
    state = str(project.get("state") or "").strip().upper()
    if not pid or (state and state != "ACTIVE"):
        return -1
    if pid.startswith("colabhub-api-"):
        return 1
    if pid.startswith("agy-colab-api-"):
        return 2
    if pid.startswith("colab-cli-public-api-"):
        return 3
    if (
        str(project.get("displayName") or "").strip() == "Default Gemini Project"
        and pid.startswith("gen-lang-client-")
    ):
        return 4
    return -1


def select_safe_free_quota_projects(projects: list[dict[str, Any]]) -> list[str]:
    buckets: dict[int, list[str]] = {1: [], 2: [], 3: [], 4: []}
    seen: set[str] = set()
    for p in projects:
        if not isinstance(p, dict):
            continue
        prio = _free_project_priority(p)
        if prio < 1:
            continue
        pid = str(p.get("projectId") or "").strip()
        if pid and pid not in seen:
            seen.add(pid)
            buckets[prio].append(pid)
    ordered: list[str] = []
    for k in (1, 2, 3, 4):
        ordered.extend(buckets[k])
    return ordered


def _parse_json_safe(raw: str) -> dict[str, Any]:
    s = (raw or "").lstrip()
    if s.startswith(")]}'"):
        s = s[4:].lstrip()
    if not s:
        return {}
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _make_gcp_session(creds: Credentials) -> AuthorizedSession:
    proxies = get_requests_proxies()
    refresh_sess = requests.Session()
    refresh_sess.trust_env = False
    if proxies:
        refresh_sess.proxies.update(proxies)
    sess = AuthorizedSession(
        creds, auth_request=GoogleAuthRequest(session=refresh_sess)
    )
    sess._auth_request_session = refresh_sess
    sess.trust_env = False
    if proxies:
        sess.proxies.update(proxies)
    return sess


def _gcp_request(
    session: Any,
    url: str,
    *,
    method: str = "GET",
    payload: Optional[dict[str, Any]] = None,
    timeout: float = 15.0,
    email: str = "",
) -> tuple[bool, int, str]:
    """Send an authenticated GCP CRM/ServiceUsage request (NEVER attaches x-goog-user-project or ?authuser=0)."""
    headers: dict[str, str] = {"Accept": "application/json"}
    kwargs: dict[str, Any] = {"headers": headers, "timeout": timeout}
    if payload is not None:
        headers["Content-Type"] = "application/json"
        kwargs["json"] = payload
    try:
        resp = session.request(method.upper(), url, **kwargs)
    except RefreshError as exc:
        raise QuotaProjectError(
            "AUTH_ERROR",
            f"OAuth 令牌刷新失败，请在面板重新授权 ({exc})",
            status=401,
        ) from exc
    except requests.RequestException as exc:
        raise QuotaProjectError(
            "TRANSPORT_ERROR",
            f"连接 Google Cloud API 网络异常：{exc}",
        ) from exc

    text = getattr(resp, "text", "") or ""
    status = int(getattr(resp, "status_code", 0) or 0)
    if status == 401:
        raise QuotaProjectError(
            "AUTH_ERROR",
            "OAuth 授权失效或缺少 cloud-platform 权限 (HTTP 401)，请在面板重新授权。",
            status=401,
        )
    if status == 403 and _SCOPE_INSUFFICIENT_RE.search(text):
        raise QuotaProjectError(
            "AUTH_ERROR",
            "当前 OAuth 授权缺少所需权限范围 (ACCESS_TOKEN_SCOPE_INSUFFICIENT)，请点击「重新授权」并勾选全部权限后重试。",
            status=403,
        )
    if status >= 400 and is_tos_not_accepted_error(text):
        tos_url = build_gcp_tos_consent_url(email)
        raise QuotaProjectError(
            "TOS_NOT_ACCEPTED",
            f"该 Google 账号尚未同意免费 GCP 服务条款（无需绑卡）。请先打开 {tos_url} 同意条款后点击「重试初始化」。",
            status=403,
            tos_url=tos_url,
        )
    return bool(getattr(resp, "ok", 200 <= status < 300)), status, text


def _poll_gcp_lro(
    session: Any,
    domain: str,
    api_ver: str,
    op: dict[str, Any],
    *,
    email: str = "",
    poll_interval_sec: float = 1.5,
    timeout_sec: float = 45.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, int, str, dict[str, Any]]:
    deadline = time.monotonic() + max(2.0, timeout_sec)
    cur = dict(op or {})
    while not cur.get("done"):
        name = str(cur.get("name") or "").strip().lstrip("/")
        if not name:
            return True, 200, "", cur
        if time.monotonic() >= deadline:
            return False, 0, f"GCP LRO 超时 ({name})", cur
        if poll_interval_sec > 0:
            sleep_fn(poll_interval_sec)
        url = f"{domain}/{name}" if name.startswith(f"{api_ver}/") else f"{domain}/{api_ver}/{name}"
        ok, status, text = _gcp_request(session, url, method="GET", email=email)
        if not ok:
            return False, status, scrub_secrets(text[:180] or f"HTTP {status}"), cur
        parsed = _parse_json_safe(text)
        if not parsed:
            return False, status, "empty/malformed JSON", {}
        cur = parsed
    if cur.get("error"):
        err = cur["error"]
        if is_tos_not_accepted_error(err):
            tos_url = build_gcp_tos_consent_url(email)
            raise QuotaProjectError(
                "TOS_NOT_ACCEPTED",
                f"该 Google 账号尚未同意免费 GCP 服务条款（无需绑卡）。请先打开 {tos_url} 同意条款后重试。",
                status=403,
                tos_url=tos_url,
            )
        msg = err.get("message") if isinstance(err, dict) else str(err)
        code = int(err.get("code") or 500) if isinstance(err, dict) else 500
        return False, code, scrub_secrets(str(msg or "GCP LRO failed")[:180]), cur
    return True, 200, "", cur


def _enable_gcp_service(
    session: Any,
    su_domain: str,
    project_id: str,
    service_name: str,
    *,
    email: str = "",
    poll_interval_sec: float = 1.5,
    propagation_delay_sec: float = 1.5,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str, bool]:
    url = f"{su_domain}/v1/projects/{quote(project_id, safe='')}/services/{quote(service_name, safe='')}:enable"
    ok, status, text = _gcp_request(session, url, method="POST", payload={}, timeout=20.0, email=email)
    if not ok:
        return (
            False,
            scrub_secrets(text[:180] or f"HTTP {status}"),
            status == 403 and _is_service_usage_disabled(text),
        )
    op = _parse_json_safe(text)
    lro_ok, _st, reason, _final = _poll_gcp_lro(
        session,
        su_domain,
        "v1",
        op,
        email=email,
        poll_interval_sec=poll_interval_sec,
        sleep_fn=sleep_fn,
    )
    if not lro_ok:
        return False, reason, False
    if propagation_delay_sec > 0:
        sleep_fn(propagation_delay_sec)
    return True, "", False


def _ensure_colab_service_enabled(
    session: Any,
    su_domain: str,
    project_id: str,
    *,
    email: str = "",
    poll_interval_sec: float = 1.5,
    propagation_delay_sec: float = 1.5,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    url = f"{su_domain}/v1/projects/{quote(project_id, safe='')}/services/{COLAB_PUBLIC_API_SERVICE}"
    tried_su = False
    for _pass in range(2):
        ok, status, text = _gcp_request(session, url, method="GET", email=email)
        if status == 403 and _is_service_usage_disabled(text) and not tried_su:
            tried_su = True
            su_ok, su_reason, _ = _enable_gcp_service(
                session,
                su_domain,
                project_id,
                SERVICE_USAGE_API_SERVICE,
                email=email,
                poll_interval_sec=poll_interval_sec,
                propagation_delay_sec=propagation_delay_sec,
                sleep_fn=sleep_fn,
            )
            if su_ok:
                continue
            return False, su_reason
        if not ok:
            return False, scrub_secrets(f"HTTP {status}: {text[:160]}")
        state = str(_parse_json_safe(text).get("state") or "").strip().upper()
        if state == "ENABLED":
            return True, ""
        en_ok, en_reason, su_disabled = _enable_gcp_service(
            session,
            su_domain,
            project_id,
            COLAB_PUBLIC_API_SERVICE,
            email=email,
            poll_interval_sec=poll_interval_sec,
            propagation_delay_sec=propagation_delay_sec,
            sleep_fn=sleep_fn,
        )
        if en_ok:
            return True, ""
        if su_disabled and not tried_su:
            tried_su = True
            su_ok, su_reason, _ = _enable_gcp_service(
                session,
                su_domain,
                project_id,
                SERVICE_USAGE_API_SERVICE,
                email=email,
                poll_interval_sec=poll_interval_sec,
                propagation_delay_sec=propagation_delay_sec,
                sleep_fn=sleep_fn,
            )
            if su_ok:
                continue
            return False, su_reason
        return False, en_reason
    return False, f"启用 {COLAB_PUBLIC_API_SERVICE} 失败 ({project_id})"


def _search_free_projects(
    session: Any, crm_domain: str, *, email: str = ""
) -> list[str]:
    all_projects: list[dict[str, Any]] = []
    page_token = ""
    for _ in range(3):
        qs = "query=state%3AACTIVE"
        if page_token:
            qs += f"&pageToken={quote(page_token, safe='')}"
        url = f"{crm_domain}/v3/projects:search?{qs}"
        ok, status, text = _gcp_request(session, url, method="GET", email=email)
        if not ok:
            raise QuotaProjectError(
                "BOOTSTRAP_FAILED",
                f"查询 GCP 项目失败 (HTTP {status}): {text[:150]}",
                status=status,
            )
        data = _parse_json_safe(text)
        projects = data.get("projects")
        if isinstance(projects, list):
            all_projects.extend(p for p in projects if isinstance(p, dict))
        page_token = str(data.get("nextPageToken") or "").strip()
        if not page_token:
            break
    return select_safe_free_quota_projects(all_projects)


def _create_free_project(
    session: Any,
    crm_domain: str,
    *,
    email: str = "",
    poll_interval_sec: float = 1.5,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> str:
    url = f"{crm_domain}/v3/projects"
    for _ in range(3):
        pid = f"colabhub-api-{secrets.token_hex(4)}"
        ok, status, text = _gcp_request(
            session,
            url,
            method="POST",
            payload={
                "projectId": pid,
                "displayName": "ColabHub Free Quota Project",
            },
            timeout=20.0,
            email=email,
        )
        if status == 409:
            continue
        if not ok:
            raise QuotaProjectError(
                "BOOTSTRAP_FAILED",
                f"自动创建免费配额项目 {pid} 失败 (HTTP {status}): {text[:160]}",
                status=status,
            )
        op = _parse_json_safe(text)
        lro_ok, lro_st, lro_reason, final_op = _poll_gcp_lro(
            session,
            crm_domain,
            "v3",
            op,
            email=email,
            poll_interval_sec=poll_interval_sec,
            sleep_fn=sleep_fn,
        )
        if not lro_ok:
            raise QuotaProjectError(
                "BOOTSTRAP_FAILED",
                f"创建配额项目 {pid} 未完成：{lro_reason}",
                status=lro_st or None,
            )
        resp = final_op.get("response") if isinstance(final_op.get("response"), dict) else {}
        created_id = str(resp.get("projectId") or pid).strip() or pid
        return created_id
    raise QuotaProjectError("BOOTSTRAP_FAILED", "自动生成的免费项目 ID 冲突，请重试")


def _resolve_canonical_account(
    s: dict[str, Any], account_id: Optional[str]
) -> tuple[Optional[str], bool]:
    """Resolve account selector to canonical account ID without creating phantom accounts."""
    raw = (account_id or "").strip()
    accounts = s.get("accounts")
    if isinstance(accounts, dict) and accounts:
        resolved = resolve_account_id(s, raw, strict=False)
        if resolved and isinstance(accounts.get(resolved), dict):
            return resolved, True
        return None, False
    return (normalize_account_id(raw) or None), True


def _persist_quota_project(
    account_id: Optional[str],
    project_id: Optional[str],
    enabled: bool,
) -> None:
    def _mut(s: dict[str, Any]) -> None:
        accounts = s.get("accounts")
        if isinstance(accounts, dict) and accounts:
            resolved = resolve_account_id(s, (account_id or "").strip(), strict=False)
            if not resolved or not isinstance(accounts.get(resolved), dict):
                logger.debug(
                    "Skipping quota project persist for unknown account %r",
                    account_id,
                )
                return
            bucket = accounts[resolved]
        else:
            bucket = s
        if project_id is None:
            bucket.pop("quota_project_id", None)
        else:
            bucket["quota_project_id"] = project_id
        bucket["colab_api_enabled"] = bool(enabled)

    update_settings(_mut)


def invalidate_quota_project(
    account_id: Optional[str],
    *,
    clear_project: bool = False,
    expected_project_id: str = "",
) -> bool:
    exp_pid = (expected_project_id or "").strip()

    def _mut(s: dict[str, Any]) -> bool:
        resolved, valid = _resolve_canonical_account(s, account_id)
        if not valid:
            return False
        accounts = s.get("accounts")
        if isinstance(accounts, dict) and accounts:
            if not resolved or not isinstance(accounts.get(resolved), dict):
                return False
            bucket = accounts[resolved]
        else:
            bucket = s
        cur_pid = str(bucket.get("quota_project_id") or "").strip()
        if exp_pid and cur_pid and cur_pid != exp_pid and bucket.get("colab_api_enabled"):
            return False
        if clear_project or not cur_pid:
            bucket.pop("quota_project_id", None)
        else:
            bucket["quota_project_id"] = cur_pid
        bucket["colab_api_enabled"] = False
        return True

    _, mutated = update_settings(_mut)
    return bool(mutated)


def get_cached_quota_project(account_id: Optional[str] = None) -> tuple[str, bool]:
    s = load_settings()
    resolved, valid = _resolve_canonical_account(s, account_id)
    if not valid:
        return "", False
    bucket = get_account_settings(s, resolved)
    pid = str(bucket.get("quota_project_id") or "").strip()
    enabled = bool(bucket.get("colab_api_enabled", False))
    return pid, enabled


def get_quota_project_status(account_id: Optional[str] = None) -> dict[str, Any]:
    s = load_settings()
    prefs = collect_preferences(s)
    resolved, valid = _resolve_canonical_account(s, account_id)
    bucket = get_account_settings(s, resolved) if valid else {}
    aid = resolved or ""
    pid = str(bucket.get("quota_project_id") or "").strip()
    enabled = bool(bucket.get("colab_api_enabled", False))
    email = str(bucket.get("email") or aid or "").strip()
    catalog = bucket.get("runtime_specs_catalog")
    eligible_specs = catalog if isinstance(catalog, list) else []
    return {
        "account_id": aid,
        "quota_project_id": pid,
        "colab_api_enabled": enabled,
        "ready": bool(pid and enabled),
        "api_backend": prefs.get("api_backend", "auto"),
        "tos_url": build_gcp_tos_consent_url(email),
        "eligible_specs_count": len(eligible_specs),
        "eligible_specs": eligible_specs,
    }


def ensure_quota_project(
    creds: Credentials,
    account_id: Optional[str] = None,
    *,
    email: str = "",
    preferred_project_id: str = "",
    force_refresh: bool = False,
    exclude_project_id: str = "",
    crm_domain: str = DEFAULT_CRM_DOMAIN,
    service_usage_domain: str = DEFAULT_SERVICE_USAGE_DOMAIN,
    session_factory: Optional[Callable[[Credentials], Any]] = None,
    poll_interval_sec: float = 1.5,
    propagation_delay_sec: float = 1.5,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> str:
    """Ensure the account has an active free GCP Quota Project with colaboratory.googleapis.com enabled."""
    s = load_settings()
    resolved, valid = _resolve_canonical_account(s, account_id)
    accounts = s.get("accounts")
    has_accounts = isinstance(accounts, dict) and len(accounts) > 0
    if has_accounts and not valid:
        raise QuotaProjectError(
            "AUTH_ERROR",
            f"未找到已登录账号 '{account_id}'，无法初始化配额项目。",
        )
    aid = resolved or "default"
    bucket = get_account_settings(s, resolved) if valid else {}
    resolved_email = (email or str(bucket.get("email") or aid)).strip()
    pref_pid = (preferred_project_id or "").strip()
    excl_pid = (exclude_project_id or "").strip()
    cached_pid = str(bucket.get("quota_project_id") or "").strip()
    if (
        not force_refresh
        and not pref_pid
        and cached_pid
        and cached_pid != excl_pid
        and bool(bucket.get("colab_api_enabled", False))
    ):
        return cached_pid

    # Per-(account, preferred, excluded) single-flight deduplication with isolated flight state.
    flight_key = (aid, pref_pid, excl_pid)
    with _inflight_lock:
        flight = _inflight_flights.get(flight_key)
        if flight is None:
            flight = _Flight()
            _inflight_flights[flight_key] = flight
            is_leader = True
        else:
            is_leader = False

    if not is_leader:
        done = flight.event.wait(timeout=150.0)
        if not done:
            raise QuotaProjectError("BOOTSTRAP_FAILED", "等待配额项目并发初始化超时，请重试")
        res_pid = flight.result
        res_err = flight.error
        if res_err is not None:
            raise res_err
        if res_pid:
            return res_pid
        pid_after, en_after = get_cached_quota_project(aid)
        if pid_after and en_after and pid_after != excl_pid:
            return pid_after
        raise QuotaProjectError("BOOTSTRAP_FAILED", "配额项目并发初始化未返回结果，请重试")

    crm = crm_domain.rstrip("/")
    su = service_usage_domain.rstrip("/")
    created_session: Any = None
    try:
        created_session = (
            session_factory(creds) if session_factory else _make_gcp_session(creds)
        )
        tried: set[str] = set()
        if excl_pid:
            tried.add(excl_pid)
        last_err = ""

        def _try_enable(pid: str) -> Optional[str]:
            nonlocal last_err
            clean_pid = (pid or "").strip()
            if not clean_pid or clean_pid in tried:
                return None
            tried.add(clean_pid)
            ok, reason = _ensure_colab_service_enabled(
                created_session,
                su,
                clean_pid,
                email=resolved_email,
                poll_interval_sec=poll_interval_sec,
                propagation_delay_sec=propagation_delay_sec,
                sleep_fn=sleep_fn,
            )
            if ok:
                _persist_quota_project(resolved, clean_pid, True)
                logger.info("Initialized free GCP Quota Project %s for %s", clean_pid, aid)
                return clean_pid
            last_err = reason
            return None

        if pref_pid:
            hit = _try_enable(pref_pid)
            if hit:
                flight.result = hit
                return hit
            raise QuotaProjectError(
                "BOOTSTRAP_FAILED",
                f"指定的配额项目 {pref_pid} 启用 {COLAB_PUBLIC_API_SERVICE} 失败：{last_err or '项目不存在或无权访问'}",
            )

        if cached_pid:
            hit = _try_enable(cached_pid)
            if hit:
                flight.result = hit
                return hit

        candidates: list[str] = []
        try:
            candidates = _search_free_projects(created_session, crm, email=resolved_email)
        except QuotaProjectError as exc:
            if exc.code in ("AUTH_ERROR", "TOS_NOT_ACCEPTED", "TRANSPORT_ERROR"):
                raise
            last_err = str(exc)

        for cand in candidates:
            hit = _try_enable(cand)
            if hit:
                flight.result = hit
                return hit

        created_pid = _create_free_project(
            created_session,
            crm,
            email=resolved_email,
            poll_interval_sec=poll_interval_sec,
            sleep_fn=sleep_fn,
        )
        hit_new = _try_enable(created_pid)
        if hit_new:
            flight.result = hit_new
            return hit_new

        raise QuotaProjectError(
            "BOOTSTRAP_FAILED",
            f"已创建配额项目 {created_pid}，但启用 {COLAB_PUBLIC_API_SERVICE} 失败：{last_err}",
        )
    except Exception as exc:
        if isinstance(exc, QuotaProjectError):
            flight.error = QuotaProjectError(
                exc.code,
                str(exc),
                status=exc.status,
                tos_url=exc.tos_url,
            )
        else:
            flight.error = QuotaProjectError("BOOTSTRAP_FAILED", str(exc))
        raise
    finally:
        if created_session is not None:
            try:
                if hasattr(created_session, "close"):
                    created_session.close()
            except Exception:
                pass
            try:
                auth_req = getattr(created_session, "_auth_request", None)
                auth_sess = getattr(auth_req, "session", None)
                if auth_sess is not None and hasattr(auth_sess, "close"):
                    auth_sess.close()
            except Exception:
                pass
            try:
                auth_req_sess = getattr(created_session, "_auth_request_session", None)
                if auth_req_sess is not None and hasattr(auth_req_sess, "close"):
                    auth_req_sess.close()
            except Exception:
                pass
        with _inflight_lock:
            if _inflight_flights.get(flight_key) is flight:
                _inflight_flights.pop(flight_key, None)
            flight.event.set()
