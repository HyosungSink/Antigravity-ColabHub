"""Isolated adapter encapsulating official google-colab-cli OAuth, multi-account OS Keyring, and proxied sessions.

All private imports from `colab_cli` are concentrated in this single module so
upstream changes to `google-colab-cli` only ever need to be updated in one place.
All HTTP/OAuth requests automatically route through ColabHub's zero-dependency no-TUN proxy engine.
"""

from __future__ import annotations

from collections import OrderedDict
import contextlib
import json
import logging
import os
import shutil
import threading
import time
import uuid
from importlib import resources
from pathlib import Path
from typing import Any, Iterator, Optional
from urllib.parse import urljoin

import keyring
import requests
from requests.adapters import HTTPAdapter
from google.auth.transport.requests import AuthorizedSession, Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from colab_cli.auth import (
    KEYRING_SERVICE_NAME,
    KEYRING_USERNAME,
    LEGACY_TOKEN_PATH,
    PUBLIC_SCOPES,
    REMOTE_REDIRECT_URI,
    _get_token_from_keyring,
    _remove_legacy_token,
)
from colab_cli.client import (
    ACCEPT_JSON_HEADER,
    COLAB_CLIENT_AGENT_HEADER,
    Client,
    Prod,
    TUN_ENDPOINT,
    XSSI_PREFIX,
    shape_display_label,
)
from colab_cli.state import StateStore

from proxy_tunnel import get_requests_proxies, resolve_effective_proxy, sync_process_proxy_env
from public_api import DualEngineClient
from settings import (
    MAX_ACCOUNT_LABEL_LEN,
    account_sessions_path,
    atomic_write_json,
    collect_proxy_config,
    ensure_account_entry,
    file_lock,
    get_active_account_id,
    get_data_dir,
    load_settings,
    normalize_account_id,
    resolve_account_id,
    update_settings,
)

logger = logging.getLogger("colabhub.auth")

MULTI_KEYRING_SERVICE = "colabhub-accounts"
LEGACY_MONITOR_KEYRING_SERVICE = "colab-monitor-accounts"
TOKEN_MEM_CACHE_TTL_SEC = 60.0

_auth_lock = threading.Lock()
_account_locks_guard = threading.Lock()
_account_locks: dict[str, threading.Lock] = {}
_pending_flow: Optional[InstalledAppFlow] = None
_pending_label: str = ""
_email_cache: dict[str, str] = {}
_token_cache_lock = threading.Lock()
_token_mem_cache: dict[tuple[str, str], tuple[float, str]] = {}
_session_pool_lock = threading.Lock()
_session_pool: OrderedDict[str, tuple[str, AuthorizedSession, Optional[int]]] = OrderedDict()
_pool_invalidation_hooks: list[Any] = []

__all__ = [
    "Client",
    "MULTI_KEYRING_SERVICE",
    "Prod",
    "StateStore",
    "open_state_store",
    "shape_display_label",
    "load_oauth_client_config",
    "load_credentials_for_account",
    "load_credentials_silent",
    "get_user_email",
    "fetch_raw_ccu_info",
    "list_assignments_with_retry",
    "format_network_error",
    "invalidate_session_pool",
    "invalidate_token_cache",
    "has_account_token",
    "register_pool_invalidation_hook",
    "create_colab_client",
    "create_proxied_session",
    "begin_oauth_flow",
    "complete_oauth_flow",
    "switch_account",
    "rename_account",
    "sign_out",
]


def _get_account_lock(account_id: str) -> threading.Lock:
    key = normalize_account_id(account_id) or "default"
    with _account_locks_guard:
        lock = _account_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _account_locks[key] = lock
        return lock


def register_pool_invalidation_hook(hook: Any) -> None:
    if callable(hook) and hook not in _pool_invalidation_hooks:
        _pool_invalidation_hooks.append(hook)


def invalidate_token_cache(account_id: Optional[str] = None) -> None:
    """Clear in-memory Keychain token cache (globally or for a single account)."""
    with _token_cache_lock:
        if account_id is None:
            _token_mem_cache.clear()
        else:
            key = normalize_account_id(account_id)
            for k in [ck for ck in _token_mem_cache if ck[1] == key]:
                _token_mem_cache.pop(k, None)


def has_account_token(account_id: str) -> bool:
    """Fast local check whether an account has stored OAuth token JSON without refreshing over network."""
    return bool(_read_account_token(account_id))


def _read_account_token_with_source(
    account_id: str, *, bypass_cache: bool = False
) -> tuple[Optional[str], bool]:
    key = normalize_account_id(account_id)
    if not key:
        return None, False
    cache_key = (str(get_data_dir()), key)
    now = time.monotonic()
    if not bypass_cache:
        with _token_cache_lock:
            cached = _token_mem_cache.get(cache_key)
            if cached is not None and (now - cached[0]) < TOKEN_MEM_CACHE_TTL_SEC:
                return cached[1], True
    try:
        tok = keyring.get_password(MULTI_KEYRING_SERVICE, key)
        if tok:
            with _token_cache_lock:
                _token_mem_cache[cache_key] = (now, tok)
            return tok, False
        # Smooth migration fallback if user previously authenticated in colab-monitor
        legacy = keyring.get_password(LEGACY_MONITOR_KEYRING_SERVICE, key)
        if legacy:
            try:
                keyring.set_password(MULTI_KEYRING_SERVICE, key, legacy)
            except Exception:
                pass
            with _token_cache_lock:
                _token_mem_cache[cache_key] = (now, legacy)
            return legacy, False
        return None, False
    except Exception as exc:
        logger.warning("Failed reading token for account %s: %s", key, exc)
        return None, False


def _read_account_token(account_id: str) -> Optional[str]:
    tok, _ = _read_account_token_with_source(account_id)
    return tok


def _write_account_token(account_id: str, token_json: str) -> None:
    key = normalize_account_id(account_id)
    if not key:
        raise ValueError("account_id 不能为空")
    keyring.set_password(MULTI_KEYRING_SERVICE, key, token_json)
    with _token_cache_lock:
        _token_mem_cache[(str(get_data_dir()), key)] = (time.monotonic(), token_json)


def _delete_account_token(account_id: str) -> None:
    key = normalize_account_id(account_id)
    if not key:
        return
    invalidate_token_cache(key)
    try:
        keyring.delete_password(MULTI_KEYRING_SERVICE, key)
    except keyring.errors.KeyringError:
        pass
    except Exception as exc:
        logger.debug("Ignoring keyring delete error for %s: %s", key, exc)


def create_proxied_session() -> requests.Session:
    """Create a requests.Session strictly controlled by ColabHub's dynamic no-TUN proxy relay."""
    sess = requests.Session()
    sess.trust_env = False
    adapter = HTTPAdapter(pool_connections=8, pool_maxsize=8)
    sess.mount("https://", adapter)
    sess.mount("http://", adapter)
    proxies = get_requests_proxies()
    if proxies:
        sess.proxies.update(proxies)
    return sess


def _refresh_request() -> Request:
    return Request(session=create_proxied_session())


def _safe_close_session(sess: Any) -> None:
    if sess is None:
        return
    auth_req_sess = getattr(sess, "_auth_request_session", None)
    if auth_req_sess is not None and auth_req_sess is not sess:
        try:
            auth_req_sess.close()
        except Exception:
            pass
    try:
        sess.close()
    except Exception:
        pass


def open_state_store(account_id: Optional[str] = None) -> StateStore:
    """Open an isolated per-account StateStore, ensuring parent dirs exist first."""
    path = account_sessions_path(account_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    return StateStore(str(path))


def _copy_legacy_sessions_if_present(account_id: str) -> None:
    src = Path.home() / ".config" / "colab-cli" / "sessions.json"
    dst = account_sessions_path(account_id)
    if not src.exists() or dst.exists():
        return
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    except OSError as exc:
        logger.debug("Skipped copying legacy sessions.json: %s", exc)


def load_oauth_client_config() -> dict[str, Any]:
    override_path = os.path.expanduser("~/.colab-cli-oauth-config.json")
    if os.path.exists(override_path):
        with open(override_path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    config_res = resources.files("colab_cli").joinpath("oauth_config.json")
    if config_res.is_file():
        return json.loads(config_res.read_text(encoding="utf-8"))
    raise FileNotFoundError("Could not find Colab OAuth client configuration.")


def get_user_email(creds: Credentials) -> Optional[str]:
    token = creds.token or ""
    prefix = token[:24]
    if prefix:
        with _auth_lock:
            cached = _email_cache.get(prefix)
            if cached:
                return cached
    try:
        with create_proxied_session() as sess:
            resp = sess.get(
                "https://www.googleapis.com/oauth2/v2/userinfo",
                headers={"Authorization": f"Bearer {token}"},
                timeout=5,
            )
            if resp.ok:
                email = resp.json().get("email")
                if email:
                    cleaned = str(email).strip()
                    if prefix:
                        with _auth_lock:
                            if len(_email_cache) > 64:
                                _email_cache.clear()
                            _email_cache[prefix] = cleaned
                    return cleaned
    except requests.RequestException as exc:
        logger.debug("Userinfo fetch failed: %s", exc)
    return None


def _try_migrate_legacy_account() -> tuple[Optional[Credentials], Optional[str], Optional[str]]:
    """One-time seamless import of an existing google-colab-cli token into multi-account Keyring."""
    creds: Optional[Credentials] = None
    try:
        token_json = _get_token_from_keyring()
        if token_json:
            creds = Credentials.from_authorized_user_info(
                json.loads(token_json), PUBLIC_SCOPES
            )
    except Exception as exc:
        logger.debug("Legacy keyring read skipped: %s", exc)

    if creds is None and os.path.exists(LEGACY_TOKEN_PATH):
        try:
            creds = Credentials.from_authorized_user_file(
                LEGACY_TOKEN_PATH, PUBLIC_SCOPES
            )
        except Exception as exc:
            logger.debug("Legacy token file read skipped: %s", exc)

    if creds is None:
        return None, None, None

    if not creds.valid:
        if creds.expired and creds.refresh_token:
            req = _refresh_request()
            try:
                creds.refresh(req)
            except Exception as exc:
                logger.warning("Legacy token refresh failed: %s", exc)
                return None, f"授权已过期，请重新登录 ({exc})", None
            finally:
                _safe_close_session(getattr(req, "session", None))
        else:
            return None, "授权无效，请重新登录 Google Colab", None

    email = get_user_email(creds) or "default"
    aid = normalize_account_id(email)
    try:
        _write_account_token(aid, creds.to_json())
    except Exception as exc:
        logger.warning("Failed migrating legacy token to multi-account keyring: %s", exc)
        return creds, None, aid

    def _register(settings: dict[str, Any]) -> None:
        ensure_account_entry(settings, aid, email=email)
        settings["active_account"] = aid
        settings["legacy_account_migrated"] = True

    try:
        update_settings(_register)
    except OSError as exc:
        logger.warning("Failed persisting migrated account metadata: %s", exc)

    _copy_legacy_sessions_if_present(aid)
    return creds, None, aid


def load_credentials_for_account(
    account: str = "",
) -> tuple[Optional[Credentials], Optional[str], Optional[str]]:
    """Load and auto-refresh credentials for `account` (or the active account)."""
    settings = load_settings()
    accounts = settings.get("accounts")
    has_accounts = isinstance(accounts, dict) and len(accounts) > 0

    if (account or "").strip():
        try:
            aid = resolve_account_id(settings, account, strict=True)
        except ValueError as exc:
            return None, str(exc), None
    else:
        if not has_accounts:
            if not settings.get("legacy_account_migrated"):
                return _try_migrate_legacy_account()
            return None, None, None
        aid = get_active_account_id(settings)

    if not aid:
        return None, None, None

    lock = _get_account_lock(aid)
    with lock:
        token_json, from_mem = _read_account_token_with_source(aid)
        if not token_json:
            return None, f"账号 {aid} 的本地授权凭据已丢失，请重新授权", aid

        def _parse_and_refresh(raw_tok: str) -> tuple[Optional[Credentials], Optional[str], bool]:
            try:
                c = Credentials.from_authorized_user_info(
                    json.loads(raw_tok), PUBLIC_SCOPES
                )
            except Exception as exc:
                logger.warning("Corrupt token JSON for %s: %s", aid, exc)
                return None, f"账号 {aid} 的授权凭据损坏，请重新授权", True

            if not c.valid:
                if c.expired and c.refresh_token:
                    try:
                        req = _refresh_request()
                        try:
                            c.refresh(req)
                        finally:
                            _safe_close_session(getattr(req, "session", None))
                        _write_account_token(aid, c.to_json())
                        invalidate_session_pool(aid)
                    except Exception as exc:
                        logger.warning("Token refresh failed for %s: %s", aid, exc)
                        return None, f"账号 {aid} 授权已过期，请重新登录 ({exc})", True
                else:
                    return None, f"账号 {aid} 授权无效，请重新登录 Google Colab", True
            return c, None, False

        creds, err, retryable = _parse_and_refresh(token_json)
        if creds is None and retryable and from_mem:
            invalidate_token_cache(aid)
            fresh_tok, _ = _read_account_token_with_source(aid, bypass_cache=True)
            if not fresh_tok:
                return None, f"账号 {aid} 的本地授权凭据已丢失，请重新授权", aid
            if fresh_tok != token_json:
                creds, err, _ = _parse_and_refresh(fresh_tok)

        if creds is None:
            return None, err, aid

        return creds, None, aid


def load_credentials_silent(
    account: str = "",
) -> tuple[Optional[Credentials], Optional[str]]:
    creds, err, _ = load_credentials_for_account(account=account)
    return creds, err


def _creds_fingerprint(creds: Any) -> str:
    ref = str(getattr(creds, "refresh_token", None) or "")
    tok = str(getattr(creds, "token", None) or "")
    return f"{ref[:24]}|{tok[:24]}|{id(creds) if not (ref or tok) else ''}"


def _pool_key(
    creds: Any, account_id: Optional[str] = None, pool_slot: str = "default"
) -> str:
    aid = normalize_account_id(account_id)
    tid = threading.get_ident()
    slot = (pool_slot or "default").strip() or "default"
    if aid:
        return f"acct:{aid}:{slot}:{tid}"
    return f"cred:{_creds_fingerprint(creds)[:32]}:{slot}:{tid}"


def _live_thread_ids() -> set[int]:
    return {t.ident for t in threading.enumerate() if t.ident is not None}


def invalidate_session_pool(account_id: Optional[str] = None) -> None:
    """Drop cached Keep-Alive AuthorizedSession(s) without forcibly closing sessions owned by live threads."""
    to_close: list[Any] = []
    live_tids = _live_thread_ids()
    with _session_pool_lock:
        if account_id is None:
            for k in list(_session_pool.keys()):
                _, sess, tid = _session_pool.pop(k)
                if tid is None or tid not in live_tids:
                    to_close.append(sess)
        else:
            aid = normalize_account_id(account_id)
            prefix = f"acct:{aid}:"
            for k in list(_session_pool.keys()):
                if (
                    k == aid
                    or k == f"acct:{aid}"
                    or k.startswith(prefix)
                    or k.startswith("cred:")
                ):
                    _, sess, tid = _session_pool.pop(k)
                    if tid is None or tid not in live_tids:
                        to_close.append(sess)
    for sess in to_close:
        _safe_close_session(sess)
    for hook in list(_pool_invalidation_hooks):
        try:
            hook(account_id)
        except Exception:
            pass


def _get_or_create_session(
    creds: Credentials,
    account_id: Optional[str] = None,
    *,
    force_new: bool = False,
    pool_slot: str = "default",
) -> AuthorizedSession:
    key = _pool_key(creds, account_id, pool_slot=pool_slot)
    cur_tid = threading.get_ident()
    fp = _creds_fingerprint(creds)
    proxies = get_requests_proxies()
    eff = resolve_effective_proxy(collect_proxy_config(load_settings()))
    proxy_sig = f"{proxies.get('https', '')}|{eff['mode']}|{eff['proxy_url']}|{eff['bypass']}"
    full_fp = f"{fp}|{proxy_sig}"
    to_close: list[Any] = []
    with _session_pool_lock:
        if not force_new:
            cached = _session_pool.get(key)
            if cached is not None and cached[0] == full_fp:
                _session_pool.move_to_end(key)
                return cached[1]
        if key in _session_pool:
            # Pop old entry for this live thread; let GC close it when no in-flight request holds a ref.
            _session_pool.pop(key, None)
        if len(_session_pool) >= 48:
            live_tids = _live_thread_ids()
            for k in list(_session_pool.keys()):
                _, csess, ctid = _session_pool[k]
                if ctid is None or ctid not in live_tids:
                    _session_pool.pop(k, None)
                    to_close.append(csess)
            while len(_session_pool) >= 48:
                _, (_, ev_sess, ev_tid) = _session_pool.popitem(last=False)
                if ev_tid is None or ev_tid not in live_tids:
                    to_close.append(ev_sess)

        refresh_sess = requests.Session()
        refresh_sess.trust_env = False
        if proxies:
            refresh_sess.proxies.update(proxies)
        session = AuthorizedSession(
            creds, auth_request=Request(session=refresh_sess)
        )
        session._auth_request_session = refresh_sess
        session._pool_slot = (pool_slot or "default").strip() or "default"
        session.trust_env = False
        adapter = HTTPAdapter(pool_connections=8, pool_maxsize=8)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        if proxies:
            session.proxies.update(proxies)
        _session_pool[key] = (full_fp, session, cur_tid)
        _session_pool.move_to_end(key)
    for sess in to_close:
        _safe_close_session(sess)
    return session


def _is_transient_transport_error(exc: Exception) -> tuple[bool, bool]:
    if isinstance(
        exc,
        (
            requests.exceptions.ReadTimeout,
            requests.exceptions.ConnectTimeout,
            requests.exceptions.Timeout,
        ),
    ):
        return True, True
    if isinstance(
        exc,
        (
            requests.exceptions.SSLError,
            requests.exceptions.ProxyError,
            requests.exceptions.ConnectionError,
        ),
    ):
        return True, False
    msg = str(exc or "").lower()
    if any(
        needle in msg
        for needle in (
            "unexpected_eof_while_reading",
            "ssleoferror",
            "remote end closed connection",
            "connection aborted",
            "connection reset",
        )
    ):
        return True, False
    return False, False


def format_network_error(exc: Exception) -> str:
    """Turn verbose urllib3/requests TLS & proxy tracebacks into concise Chinese diagnostics."""
    raw = str(exc or "")
    low = raw.lower()
    if isinstance(exc, requests.exceptions.SSLError) or "ssleoferror" in low or "unexpected_eof_while_reading" in low:
        tag = "SSLEOFError" if ("eof" in low) else "SSLError"
        return f"TLS/代理握手中断，请在设置页检测免 TUN 代理或切换节点 ({tag})"
    if isinstance(exc, requests.exceptions.ProxyError) or "proxyerror" in low:
        return "代理连接失败，请检查本地代理软件是否运行或在设置页点击「自动检测」 (ProxyError)"
    if isinstance(
        exc,
        (
            TimeoutError,
            requests.exceptions.ReadTimeout,
            requests.exceptions.ConnectTimeout,
            requests.exceptions.Timeout,
        ),
    ) or "timed out" in low:
        return "连接 Google Colab 超时，请检查代理延迟或稍后刷新 (Timeout)"
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "网络连接中断，请检查代理或网络状态 (ConnectionError)"
    return raw or type(exc).__name__


def fetch_raw_ccu_info(
    session: AuthorizedSession,
    timeout: float = 8.0,
    *,
    creds: Optional[Credentials] = None,
    account_id: Optional[str] = None,
    max_retries: int = 3,
    total_budget: float = 15.0,
    pool_slot: Optional[str] = None,
) -> dict[str, Any]:
    """Fetch Colab CCU balance/burn rate with Keep-Alive reuse and bounded retry on TLS/proxy drops."""
    env = Prod()
    url = urljoin(env.domain, f"{TUN_ENDPOINT}/ccu-info")
    headers = {
        ACCEPT_JSON_HEADER["key"]: ACCEPT_JSON_HEADER["value"],
        COLAB_CLIENT_AGENT_HEADER["key"]: COLAB_CLIENT_AGENT_HEADER["value"],
    }
    cur_session = session
    eff_slot = (pool_slot or getattr(session, "_pool_slot", None) or "ccu").strip() or "ccu"
    deadline = time.monotonic() + max(2.0, float(total_budget))
    retries_allowed = max(0, int(max_retries))
    backoffs = (0.35, 0.75, 1.35)
    timeout_retries_used = 0
    attempt = 0

    while True:
        remaining = deadline - time.monotonic()
        if attempt > 0 and remaining <= 0.5:
            break
        read_to = min(float(timeout), max(2.0, remaining))
        connect_to = min(4.0, read_to)
        try:
            resp = cur_session.get(
                url,
                params={"authuser": "0"},
                headers=headers,
                timeout=(connect_to, read_to),
            )
            if not resp.ok:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.reason}")
            text = resp.text
            if text.startswith(XSSI_PREFIX):
                text = text[len(XSSI_PREFIX) :]
            return json.loads(text)
        except Exception as exc:
            is_retryable, is_timeout = _is_transient_transport_error(exc)
            if not is_retryable or attempt >= retries_allowed:
                raise
            if is_timeout:
                if timeout_retries_used >= 1:
                    raise
                timeout_retries_used += 1

            delay = backoffs[min(attempt, len(backoffs) - 1)]
            if time.monotonic() + delay + 1.5 >= deadline:
                raise

            logger.debug(
                "Transient error fetching ccu-info (attempt %d/%d), rotating session: %s",
                attempt + 1,
                retries_allowed + 1,
                exc,
            )
            attempt += 1
            time.sleep(delay)
            if creds is not None:
                cur_session = _get_or_create_session(
                    creds, account_id=account_id, force_new=True, pool_slot=eff_slot
                )
            elif account_id:
                invalidate_session_pool(account_id)

    raise RuntimeError("连接 Google Colab 超时 (Timeout)")


@contextlib.contextmanager
def _scoped_session_timeout(session: Any, timeout: float) -> Iterator[None]:
    """Temporarily ensure session.request enforces a bounded timeout for read-only retries."""
    orig_request = getattr(session, "request", None)
    if not callable(orig_request):
        yield
        return

    sess_dict = getattr(session, "__dict__", None)
    had_attr = isinstance(sess_dict, dict) and "request" in sess_dict
    orig_instance_request = sess_dict.get("request") if had_attr else None

    def _wrapped_request(method: Any, url: Any, *args: Any, **kwargs: Any) -> Any:
        cur_to = kwargs.get("timeout")
        if cur_to is None:
            kwargs["timeout"] = timeout
        elif isinstance(cur_to, (int, float)) and not isinstance(cur_to, bool):
            if float(cur_to) > timeout:
                kwargs["timeout"] = timeout
        elif isinstance(cur_to, tuple) and len(cur_to) == 2:
            c_to, r_to = cur_to
            new_c = (
                min(float(c_to), timeout)
                if isinstance(c_to, (int, float)) and not isinstance(c_to, bool)
                else timeout
            )
            new_r = (
                min(float(r_to), timeout)
                if isinstance(r_to, (int, float)) and not isinstance(r_to, bool)
                else timeout
            )
            kwargs["timeout"] = (new_c, new_r)
        return orig_request(method, url, *args, **kwargs)

    try:
        setattr(session, "request", _wrapped_request)
    except Exception:
        yield
        return
    try:
        yield
    finally:
        try:
            if had_attr:
                setattr(session, "request", orig_instance_request)
            else:
                delattr(session, "request")
        except Exception:
            pass


def list_assignments_with_retry(
    client: Client,
    *,
    creds: Optional[Credentials] = None,
    account_id: Optional[str] = None,
    max_retries: int = 2,
    total_budget: float = 15.0,
    pool_slot: Optional[str] = None,
) -> list[Any]:
    """Read-only list_assignments() wrapper with session rotation on transient TLS/proxy drops."""
    cur_client = client
    eff_slot = (
        pool_slot
        or getattr(getattr(client, "session", None), "_pool_slot", None)
        or "assignments"
    ).strip() or "assignments"
    deadline = time.monotonic() + max(2.0, float(total_budget))
    retries_allowed = max(0, int(max_retries))
    backoffs = (0.35, 0.85)
    timeout_retries_used = 0
    attempt = 0

    _missing = object()
    while True:
        target_client = cur_client
        rem_budget = max(2.0, deadline - time.monotonic())
        req_timeout = min(10.0, rem_budget)
        sess_obj = getattr(target_client, "session", None)
        has_pub_timeout = hasattr(target_client, "_list_assignments_public_v1beta")
        prev_list_to = getattr(target_client, "_active_list_timeout", _missing)
        try:
            if has_pub_timeout:
                try:
                    setattr(target_client, "_active_list_timeout", req_timeout)
                except Exception:
                    pass
            with _scoped_session_timeout(sess_obj, req_timeout):
                return target_client.list_assignments()
        except Exception as exc:
            is_retryable, is_timeout = _is_transient_transport_error(exc)
            if not is_retryable or attempt >= retries_allowed:
                raise
            if is_timeout:
                if timeout_retries_used >= 1:
                    raise
                timeout_retries_used += 1
            delay = backoffs[min(attempt, len(backoffs) - 1)]
            if time.monotonic() + delay + 1.5 >= deadline:
                raise
            attempt += 1
            time.sleep(delay)
            if creds is not None:
                fresh_sess = _get_or_create_session(
                    creds, account_id=account_id, force_new=True, pool_slot=eff_slot
                )
                cur_client = DualEngineClient(
                    Prod(),
                    fresh_sess,
                    creds=creds,
                    account_id=account_id,
                    api_backend=getattr(target_client, "_api_backend_override", None),
                    quota_project_fn=getattr(target_client, "_quota_project_fn", None),
                )
            elif account_id:
                invalidate_session_pool(account_id)
        finally:
            if has_pub_timeout:
                try:
                    if prev_list_to is _missing:
                        if hasattr(target_client, "_active_list_timeout"):
                            delattr(target_client, "_active_list_timeout")
                    else:
                        setattr(target_client, "_active_list_timeout", prev_list_to)
                except Exception:
                    pass


def create_colab_client(
    creds: Credentials,
    account_id: Optional[str] = None,
    *,
    api_backend: Optional[str] = None,
    pool_slot: str = "default",
) -> tuple[AuthorizedSession, DualEngineClient]:
    sync_process_proxy_env()
    session = _get_or_create_session(creds, account_id=account_id, pool_slot=pool_slot)
    return session, DualEngineClient(
        Prod(),
        session,
        creds=creds,
        account_id=account_id,
        api_backend=api_backend,
    )


def begin_oauth_flow(label: str = "") -> str:
    global _pending_flow, _pending_label
    sync_process_proxy_env()
    client_config = load_oauth_client_config()
    flow = InstalledAppFlow.from_client_config(client_config, PUBLIC_SCOPES)
    flow.redirect_uri = REMOTE_REDIRECT_URI
    proxies = get_requests_proxies()
    flow.oauth2session.trust_env = False
    if proxies:
        flow.oauth2session.proxies.update(proxies)
    auth_url, _ = flow.authorization_url(
        prompt="select_account consent", token_usage="remote"
    )
    with _auth_lock:
        _pending_flow = flow
        _pending_label = (label or "").strip()[:MAX_ACCOUNT_LABEL_LEN]
    return auth_url


def complete_oauth_flow(code: str, label: str = "") -> dict[str, Any]:
    global _pending_flow, _pending_label
    cleaned = (code or "").strip()
    if not cleaned:
        raise ValueError("请先粘贴 Google 页面显示的授权码")

    with _auth_lock:
        flow = _pending_flow
        pending_lbl = _pending_label

    if flow is None:
        raise RuntimeError("请先点击「1. 打开 Google 授权页」获取授权链接")

    proxies = get_requests_proxies()
    flow.oauth2session.trust_env = False
    if proxies:
        flow.oauth2session.proxies.update(proxies)

    try:
        flow.fetch_token(code=cleaned)
    except Warning as exc:
        if "scope has changed" in str(exc).lower():
            raise ValueError(
                "未勾选全部所需权限：请重新点击「打开 Google 授权页」，在权限确认页勾选「全选」后再粘贴授权码"
            ) from exc
        raise
    except Exception as exc:
        if "scope has changed" in str(exc).lower():
            raise ValueError(
                "未勾选全部所需权限：请重新点击「打开 Google 授权页」，在权限确认页勾选「全选」后再粘贴授权码"
            ) from exc
        raise

    creds = flow.credentials
    email = get_user_email(creds) or f"account-{uuid.uuid4().hex[:6]}"
    aid = normalize_account_id(email)
    _write_account_token(aid, creds.to_json())
    invalidate_session_pool(aid)
    _remove_legacy_token()

    explicit_label = (label or "").strip()[:MAX_ACCOUNT_LABEL_LEN] or pending_lbl

    def _register(settings: dict[str, Any]) -> dict[str, Any]:
        was_empty = not bool(settings.get("accounts"))
        existing_entry = (settings.get("accounts") or {}).get(aid)
        use_label: Optional[str] = None
        if explicit_label:
            use_label = explicit_label
        elif not isinstance(existing_entry, dict):
            use_label = ""
        entry = ensure_account_entry(settings, aid, email=email, label=use_label)
        settings["active_account"] = aid
        settings["legacy_account_migrated"] = True
        return {"id": aid, "email": entry["email"], "label": entry.get("label", ""), "was_empty": was_empty}

    _, info = update_settings(_register)
    if info.get("was_empty"):
        _copy_legacy_sessions_if_present(aid)

    with _auth_lock:
        _pending_flow = None
        _pending_label = ""

    return {"id": info["id"], "email": info["email"], "label": info["label"]}


def switch_account(selector: str) -> dict[str, Any]:
    cleaned = (selector or "").strip()
    if not cleaned:
        raise ValueError("请指定要切换的目标账号（邮箱或别名）")

    def _mutate(settings: dict[str, Any]) -> dict[str, Any]:
        target_id = resolve_account_id(settings, cleaned, strict=True)
        assert target_id is not None
        settings["active_account"] = target_id
        entry = settings["accounts"][target_id]
        return {
            "id": target_id,
            "email": str(entry.get("email") or target_id),
            "label": str(entry.get("label") or ""),
        }

    _, info = update_settings(_mutate)
    return info


def rename_account(selector: str = "", label: str = "") -> dict[str, Any]:
    cleaned_label = (label or "").strip()[:MAX_ACCOUNT_LABEL_LEN]

    def _mutate(settings: dict[str, Any]) -> dict[str, Any]:
        target_id = resolve_account_id(settings, selector, strict=True)
        if not target_id:
            raise ValueError("当前尚未登录任何 Google Colab 账号")
        entry = settings["accounts"][target_id]
        entry["label"] = cleaned_label
        return {
            "id": target_id,
            "email": str(entry.get("email") or target_id),
            "label": cleaned_label,
        }

    _, info = update_settings(_mutate)
    return info


def sign_out(account: str = "") -> tuple[Optional[str], Optional[str]]:
    """Sign out the specified account (or active account if omitted)."""
    global _pending_flow, _pending_label

    def _mutate(settings: dict[str, Any]) -> tuple[Optional[str], Optional[str], str, list[str]]:
        accounts = settings.get("accounts")
        if not isinstance(accounts, dict) or not accounts:
            settings["active_account"] = None
            settings["legacy_account_migrated"] = True
            return None, None, "", []
        target_id = resolve_account_id(settings, account, strict=bool((account or "").strip()))
        if not target_id:
            return None, get_active_account_id(settings), "", []
        removed_entry = accounts.pop(target_id, None)
        removed_email = normalize_account_id(
            (removed_entry.get("email") if isinstance(removed_entry, dict) else "") or target_id
        )
        stale_wd_eps: list[str] = []
        wd_pols = settings.get("watchdog_policies")
        if isinstance(wd_pols, dict):
            stale_wd_eps = [
                ep
                for ep, pol in wd_pols.items()
                if isinstance(pol, dict) and normalize_account_id(pol.get("account_id")) == target_id
            ]
            for ep in stale_wd_eps:
                wd_pols.pop(ep, None)
        settings["legacy_account_migrated"] = True
        if normalize_account_id(settings.get("active_account")) == target_id:
            next_id = next(iter(accounts.keys()), None)
            settings["active_account"] = next_id
        else:
            next_id = get_active_account_id(settings)
        return target_id, next_id, removed_email, stale_wd_eps

    _, (removed_id, next_active, removed_email, stale_wd_eps) = update_settings(_mutate)
    if removed_id:
        with _get_account_lock(removed_id):
            _delete_account_token(removed_id)
            invalidate_session_pool(removed_id)
        try:
            from public_api import clear_specs_mem_cache

            clear_specs_mem_cache(removed_id)
        except Exception:
            pass
        try:
            sess_path = account_sessions_path(removed_id)
            if sess_path.exists():
                sess_path.unlink()
        except OSError as exc:
            logger.debug("Failed removing sessions file for %s: %s", removed_id, exc)
        with _auth_lock:
            drop_vals = {x for x in (removed_id, removed_email) if x}
            for ck in [
                k
                for k, v in _email_cache.items()
                if k == removed_id or normalize_account_id(v) in drop_vals
            ]:
                _email_cache.pop(ck, None)
        try:
            from gpu_leases import GpuLeaseManager

            lease_mgr = GpuLeaseManager()
            for ep, entry in lease_mgr.list_leases().items():
                if isinstance(entry, dict) and normalize_account_id(entry.get("account_id")) == removed_id:
                    lease_mgr.clear_endpoint(ep)
        except Exception as exc:
            logger.debug("Skipped cleaning gpu_leases for %s: %s", removed_id, exc)
        try:
            rt_path = get_data_dir() / "watchdog_runtime.json"
            rt_lock = get_data_dir() / ".watchdog_runtime.lock"
            if rt_path.is_file():
                with file_lock(rt_lock):
                    raw_rt = json.loads(rt_path.read_text(encoding="utf-8"))
                    if isinstance(raw_rt, dict):
                        removed_eps = set(stale_wd_eps)
                        changed_rt = False
                        for bucket_key in ("pending_warnings", "runtime_baselines"):
                            bucket = raw_rt.get(bucket_key)
                            if isinstance(bucket, dict):
                                for ep, val in list(bucket.items()):
                                    if isinstance(val, dict) and normalize_account_id(val.get("account_id")) == removed_id:
                                        bucket.pop(ep, None)
                                        removed_eps.add(ep)
                                        changed_rt = True
                        tripped = raw_rt.get("tripped_endpoints")
                        if isinstance(tripped, dict):
                            for ep, val in list(tripped.items()):
                                t_scope = normalize_account_id(
                                    val.get("scope") if isinstance(val, dict) else str(val or "")
                                )
                                if t_scope == removed_id or ep in removed_eps:
                                    tripped.pop(ep, None)
                                    removed_eps.add(ep)
                                    changed_rt = True
                        snooze = raw_rt.get("snooze_quiet_until")
                        if isinstance(snooze, dict):
                            for ep in removed_eps:
                                if ep in snooze:
                                    snooze.pop(ep, None)
                                    changed_rt = True
                        if changed_rt:
                            atomic_write_json(rt_path, raw_rt)
        except Exception as exc:
            logger.debug("Skipped cleaning watchdog_runtime.json for %s: %s", removed_id, exc)
    else:
        invalidate_token_cache(None)
        invalidate_session_pool(None)
        try:
            from public_api import clear_specs_mem_cache

            clear_specs_mem_cache(None)
        except Exception:
            pass
        try:
            rt_path = get_data_dir() / "watchdog_runtime.json"
            rt_lock = get_data_dir() / ".watchdog_runtime.lock"
            if rt_path.is_file():
                with file_lock(rt_lock):
                    rt_path.unlink(missing_ok=True)
        except Exception:
            pass
        with _auth_lock:
            _email_cache.clear()
        for svc, uname in (
            (KEYRING_SERVICE_NAME, KEYRING_USERNAME),
            (LEGACY_MONITOR_KEYRING_SERVICE, KEYRING_USERNAME),
        ):
            try:
                keyring.delete_password(svc, uname)
            except Exception:
                pass
    _remove_legacy_token()
    with _auth_lock:
        _pending_flow = None
        _pending_label = ""
    return removed_id, next_active
