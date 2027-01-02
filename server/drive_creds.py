"""Zero-browser Google DriveFS OAuth credential store in macOS Keychain.

Stores one-time DriveFS OAuth credentials per Google storage account under an isolated
macOS Keychain service (`colabhub-drive-accounts`), keeping long-lived refresh tokens
and client secrets strictly on the user's Mac (NEVER uploaded to Colab VMs):

- Supports `sdk` flavor (reuses google-colab-cli's verified installed-app OAuth client
  with Google's copy-paste landing page; refresh tokens do not expire after 7 days)
  and `custom` flavor (user's own GCP Desktop OAuth client).
- Captures the account's Gaia `sub` (`user_id`) and `email` required by `/opt/google/drive/drive`.
- Mints and caches short-lived (~60m) `access_token`s on Mac via ColabHub's no-TUN proxy
  engine for either Reverse SSH metadata serving or memory-only short-lived token push.
- Supports cross-account shared Drive binding (`default_drive_account`) and default
  read-only mounting (`default_drive_readonly`) per compute account.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional

import keyring
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from auth_adapter import (
    create_proxied_session,
    load_oauth_client_config,
)
from colab_cli.auth import REMOTE_REDIRECT_URI
from proxy_tunnel import get_requests_proxies, sync_process_proxy_env
from settings import (
    MAX_ACCOUNT_LABEL_LEN,
    get_account_settings,
    get_active_account_id,
    get_mutable_account_bucket,
    load_settings,
    normalize_account_id,
    resolve_account_id,
    update_settings,
)

logger = logging.getLogger("colabhub.drive-creds")

DRIVE_KEYRING_SERVICE = "colabhub-drive-accounts"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
DRIVE_SCOPE_CORE = "https://www.googleapis.com/auth/drive"

# Matches Colab's DriveFS consent scopes (drive is required; extras silence phenotype/config warnings).
DFS_SCOPES: list[str] = [
    "openid",
    "email",
    "https://www.googleapis.com/auth/client_channel",
    "https://www.googleapis.com/auth/docs.test",
    DRIVE_SCOPE_CORE,
    "https://www.googleapis.com/auth/drive.activity.readonly",
    "https://www.googleapis.com/auth/drive.photos.readonly",
    "https://www.googleapis.com/auth/experimentsandconfigs",
    "https://www.googleapis.com/auth/peopleapi.readonly",
]

DFS_SCOPES_MINIMAL: list[str] = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    DRIVE_SCOPE_CORE,
]

_drive_auth_lock = threading.Lock()
_pending_drive_flow: Optional[dict[str, Any]] = None

_token_cache_lock = threading.Lock()
# drive_aid -> {"access_token": str, "expires_at": float, "user_id": str, "email": str, "scopes": list[str]}
_access_token_cache: dict[str, dict[str, Any]] = {}
_refresh_locks_guard = threading.Lock()
_account_refresh_locks: dict[str, threading.Lock] = {}


def _get_account_refresh_lock(drive_aid: str) -> threading.Lock:
    """Return a dedicated per-account lock serializing OAuth access_token refreshes."""
    with _refresh_locks_guard:
        if len(_account_refresh_locks) > 256:
            stale = [
                k
                for k, lk in _account_refresh_locks.items()
                if k != drive_aid and not lk.locked()
            ]
            for k in stale[: len(stale) // 2 + 1]:
                _account_refresh_locks.pop(k, None)
        lock = _account_refresh_locks.get(drive_aid)
        if lock is None:
            lock = threading.Lock()
            _account_refresh_locks[drive_aid] = lock
        return lock


def _cached_token_response(drive_aid: str, now: float) -> Optional[dict[str, Any]]:
    with _token_cache_lock:
        cached = _access_token_cache.get(drive_aid)
        if cached and cached.get("access_token") and float(cached.get("expires_at") or 0) - 120 > now:
            return {
                "drive_account": drive_aid,
                "access_token": cached["access_token"],
                "expires_at": float(cached["expires_at"]),
                "expires_in": max(60, int(float(cached["expires_at"]) - now)),
                "user_id": cached["user_id"],
                "email": cached["email"],
                "scopes": list(cached.get("scopes") or []),
            }
    return None


def _read_drive_secret_raw(drive_aid: str) -> Optional[dict[str, Any]]:
    key = normalize_account_id(drive_aid)
    if not key:
        return None
    try:
        raw = keyring.get_password(DRIVE_KEYRING_SERVICE, key)
        if not raw:
            return None
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except Exception as exc:
        logger.warning("Failed reading DriveFS credential for %s: %s", key, exc)
        return None


def _write_drive_secret_raw(drive_aid: str, payload: dict[str, Any]) -> None:
    key = normalize_account_id(drive_aid)
    if not key:
        raise ValueError("drive_account 不能为空")
    keyring.set_password(DRIVE_KEYRING_SERVICE, key, json.dumps(payload, ensure_ascii=False))


def _delete_drive_secret_raw(drive_aid: str) -> None:
    key = normalize_account_id(drive_aid)
    if not key:
        return
    try:
        keyring.delete_password(DRIVE_KEYRING_SERVICE, key)
    except keyring.errors.KeyringError:
        pass
    except Exception as exc:
        logger.debug("Ignoring DriveFS keyring delete error for %s: %s", key, exc)
    with _token_cache_lock:
        _access_token_cache.pop(key, None)


def clear_drive_token_cache(drive_aid: Optional[str] = None) -> None:
    with _token_cache_lock:
        if drive_aid is None:
            _access_token_cache.clear()
        else:
            _access_token_cache.pop(normalize_account_id(drive_aid), None)


def _fetch_drive_userinfo(access_token: str) -> dict[str, Any]:
    with create_proxied_session() as sess:
        resp = sess.get(
            "https://www.googleapis.com/oauth2/v3/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {}


def _extract_client_fields(client_cfg: dict[str, Any]) -> tuple[str, str, str]:
    inner = client_cfg.get("installed") or client_cfg.get("web") or client_cfg
    cid = str(inner.get("client_id") or "").strip()
    csec = str(inner.get("client_secret") or "").strip()
    turi = str(inner.get("token_uri") or DEFAULT_TOKEN_URI).strip() or DEFAULT_TOKEN_URI
    return cid, csec, turi


def begin_drive_oauth_flow(
    *,
    account_hint: str = "",
    label: str = "",
    flavor: str = "sdk",
    client_id: str = "",
    client_secret: str = "",
    minimal: bool = False,
) -> dict[str, Any]:
    """Start one-time Google DriveFS OAuth consent (App-Only, never exposed to LLMs)."""
    global _pending_drive_flow
    sync_process_proxy_env()
    os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")

    clean_flavor = (flavor or "sdk").strip().lower()
    if client_id.strip():
        clean_flavor = "custom"
    if clean_flavor not in ("sdk", "custom"):
        raise ValueError(f"不支持的 Drive 授权模式：{flavor}（请使用 sdk 或 custom）")

    scopes = list(DFS_SCOPES_MINIMAL if minimal else DFS_SCOPES)
    if clean_flavor == "custom":
        cid = client_id.strip()
        if not cid:
            raise ValueError("使用 custom 模式时请提供 GCP Desktop OAuth client_id")
        csec = client_secret.strip()
        turi = DEFAULT_TOKEN_URI
        cfg = {
            "installed": {
                "client_id": cid,
                "client_secret": csec,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": turi,
                "redirect_uris": [REMOTE_REDIRECT_URI],
            }
        }
        flow = InstalledAppFlow.from_client_config(cfg, scopes)
        flow.redirect_uri = REMOTE_REDIRECT_URI
    else:
        cfg = load_oauth_client_config()
        cid, csec, turi = _extract_client_fields(cfg)
        flow = InstalledAppFlow.from_client_config(cfg, scopes)
        flow.redirect_uri = REMOTE_REDIRECT_URI

    proxies = get_requests_proxies()
    flow.oauth2session.trust_env = False
    if proxies:
        flow.oauth2session.proxies.update(proxies)

    # Never pass include_granted_scopes: it drags in flexible-api -> HTTP 400 invalid_scope.
    auth_kwargs: dict[str, Any] = {
        "prompt": "select_account consent",
        "access_type": "offline",
    }
    if clean_flavor == "sdk":
        auth_kwargs["token_usage"] = "remote"
    hint = (account_hint or "").strip()
    if hint and "@" in hint:
        auth_kwargs["login_hint"] = hint

    auth_url, _state = flow.authorization_url(**auth_kwargs)
    with _drive_auth_lock:
        _pending_drive_flow = {
            "flow": flow,
            "flavor": clean_flavor,
            "client_id": cid,
            "client_secret": csec,
            "token_uri": turi,
            "scopes": scopes,
            "label": (label or "").strip()[:MAX_ACCOUNT_LABEL_LEN],
            "created_at": time.monotonic(),
        }
    return {
        "auth_url": auth_url,
        "flavor": clean_flavor,
        "account_hint": hint,
    }


def complete_drive_oauth_flow(code: str, *, label: str = "") -> dict[str, Any]:
    """Complete DriveFS OAuth consent and persist refresh_token + Gaia user_id in macOS Keychain."""
    global _pending_drive_flow
    cleaned = (code or "").strip()
    if not cleaned:
        raise ValueError("请先粘贴 Google 授权页面返回的授权码")

    with _drive_auth_lock:
        pending = _pending_drive_flow

    if not pending or pending.get("flow") is None:
        raise RuntimeError("请先点击「授权零浏览器 Drive」打开 Google 授权页")

    os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
    flow: InstalledAppFlow = pending["flow"]
    proxies = get_requests_proxies()
    flow.oauth2session.trust_env = False
    if proxies:
        flow.oauth2session.proxies.update(proxies)

    flow.fetch_token(code=cleaned)
    creds = flow.credentials
    if not creds.refresh_token:
        raise RuntimeError(
            "Google 未返回 refresh_token，请重新打开授权页并确保完成完整权限确认"
        )
    granted_scopes = list(creds.scopes or pending["scopes"] or [])
    if DRIVE_SCOPE_CORE not in granted_scopes:
        raise ValueError(
            "授权结果缺少 Google Drive 完整权限（auth/drive），请重新打开授权页并勾选「查看、编辑、创建和删除您的所有 Google 云端硬盘文件」"
        )

    info = _fetch_drive_userinfo(str(creds.token or ""))
    user_id = str(info.get("sub") or "").strip()
    email = str(info.get("email") or "").strip()
    if not user_id or not email:
        raise RuntimeError("未能从 Google userinfo 获取账号邮箱与 Gaia user_id，请重试授权")

    drive_aid = normalize_account_id(email)
    now_iso = datetime.now(timezone.utc).isoformat()
    secret_payload = {
        "flavor": pending["flavor"],
        "client_id": pending["client_id"],
        "client_secret": pending["client_secret"],
        "refresh_token": creds.refresh_token,
        "token_uri": creds.token_uri or pending["token_uri"] or DEFAULT_TOKEN_URI,
        "scopes": granted_scopes,
        "user_id": user_id,
        "email": email,
        "created_at": now_iso,
    }
    _write_drive_secret_raw(drive_aid, secret_payload)

    # Seed Mac-side short-lived access_token cache immediately
    exp_ts = (
        creds.expiry.replace(tzinfo=timezone.utc).timestamp()
        if getattr(creds, "expiry", None) is not None and creds.expiry.tzinfo is None
        else (creds.expiry.timestamp() if getattr(creds, "expiry", None) is not None else time.time() + 3300)
    )
    with _token_cache_lock:
        _access_token_cache[drive_aid] = {
            "access_token": str(creds.token or ""),
            "expires_at": float(exp_ts),
            "user_id": user_id,
            "email": email,
            "scopes": granted_scopes,
        }

    chosen_label = (label or "").strip()[:MAX_ACCOUNT_LABEL_LEN] or pending.get("label", "")

    def _mutate(s: dict[str, Any]) -> dict[str, Any]:
        bucket = s.get("drive_accounts")
        if not isinstance(bucket, dict):
            bucket = {}
            s["drive_accounts"] = bucket
        prev = bucket.get(drive_aid) if isinstance(bucket.get(drive_aid), dict) else {}
        entry = {
            "id": drive_aid,
            "email": email,
            "label": chosen_label or str(prev.get("label") or "").strip(),
            "user_id": user_id,
            "flavor": pending["flavor"],
            "authorized_at": now_iso,
        }
        bucket[drive_aid] = entry
        return entry

    _, entry = update_settings(_mutate)
    with _drive_auth_lock:
        if _pending_drive_flow is pending:
            _pending_drive_flow = None

    return {
        "id": entry["id"],
        "email": entry["email"],
        "label": entry.get("label", ""),
        "flavor": entry["flavor"],
        "authorized_at": entry["authorized_at"],
    }


def save_drive_credentials_direct(
    *,
    email: str,
    user_id: str,
    refresh_token: str,
    client_id: str,
    client_secret: str = "",
    token_uri: str = DEFAULT_TOKEN_URI,
    scopes: Optional[list[str]] = None,
    flavor: str = "imported",
    label: str = "",
) -> dict[str, Any]:
    """Store pre-minted DriveFS credentials directly into macOS Keychain (used by tests/import)."""
    clean_email = (email or "").strip()
    clean_uid = (user_id or "").strip()
    if not clean_email or not clean_uid or not (refresh_token or "").strip() or not (client_id or "").strip():
        raise ValueError("email, user_id, refresh_token, client_id 均不能为空")
    drive_aid = normalize_account_id(clean_email)
    now_iso = datetime.now(timezone.utc).isoformat()
    payload = {
        "flavor": flavor,
        "client_id": client_id.strip(),
        "client_secret": (client_secret or "").strip(),
        "refresh_token": refresh_token.strip(),
        "token_uri": (token_uri or DEFAULT_TOKEN_URI).strip(),
        "scopes": list(scopes or DFS_SCOPES),
        "user_id": clean_uid,
        "email": clean_email,
        "created_at": now_iso,
    }
    _write_drive_secret_raw(drive_aid, payload)
    clear_drive_token_cache(drive_aid)

    def _mutate(s: dict[str, Any]) -> dict[str, Any]:
        bucket = s.get("drive_accounts")
        if not isinstance(bucket, dict):
            bucket = {}
            s["drive_accounts"] = bucket
        entry = {
            "id": drive_aid,
            "email": clean_email,
            "label": (label or "").strip()[:MAX_ACCOUNT_LABEL_LEN],
            "user_id": clean_uid,
            "flavor": flavor,
            "authorized_at": now_iso,
        }
        bucket[drive_aid] = entry
        return entry

    _, entry = update_settings(_mutate)
    return dict(entry)


def remove_drive_account(drive_account: str) -> dict[str, Any]:
    """Delete a DriveFS account from macOS Keychain and clear references in settings.json."""
    settings = load_settings()
    target = resolve_drive_account_selector(settings, drive_account)
    if not target:
        raise ValueError(f"未找到已授权的零浏览器 Drive 账号：{drive_account}")
    _delete_drive_secret_raw(target)

    def _mutate(s: dict[str, Any]) -> None:
        da = s.get("drive_accounts")
        if isinstance(da, dict):
            da.pop(target, None)
        accts = s.get("accounts")
        if isinstance(accts, dict):
            for entry in accts.values():
                if isinstance(entry, dict) and normalize_account_id(entry.get("default_drive_account")) == target:
                    entry["default_drive_account"] = ""
        if normalize_account_id(s.get("default_drive_account")) == target:
            s["default_drive_account"] = ""

    update_settings(_mutate)
    return {"ok": True, "removed": target}


def list_drive_accounts(settings: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
    """Return sanitized list of authorized zero-browser DriveFS accounts (no tokens/secrets)."""
    s = settings if settings is not None else load_settings()
    raw = s.get("drive_accounts")
    if not isinstance(raw, dict):
        return []
    out: list[dict[str, Any]] = []
    for key, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        aid = normalize_account_id(entry.get("id") or key)
        if not aid:
            continue
        has_secret = _read_drive_secret_raw(aid) is not None
        out.append(
            {
                "id": aid,
                "email": str(entry.get("email") or aid),
                "label": str(entry.get("label") or "").strip(),
                "flavor": str(entry.get("flavor") or "sdk"),
                "authorized_at": str(entry.get("authorized_at") or ""),
                "has_credentials": has_secret,
            }
        )
    out.sort(key=lambda x: (not x["has_credentials"], x["email"]))
    return out


def resolve_drive_account_selector(
    settings: dict[str, Any], selector: str
) -> Optional[str]:
    """Resolve a user selector (email, label, id, or unique prefix) among authorized Drive accounts."""
    cleaned = (selector or "").strip()
    if not cleaned:
        return None
    low = cleaned.lower().rstrip(".。")
    da = settings.get("drive_accounts")
    if not isinstance(da, dict) or not da:
        return None
    if low in da:
        return low
    for key, entry in da.items():
        if not isinstance(entry, dict):
            continue
        email = str(entry.get("email") or key).strip().lower()
        lbl = str(entry.get("label") or "").strip().lower()
        if low == email or (lbl and low == lbl):
            return normalize_account_id(key)
    # Also resolve through registered Colab account label -> email
    try:
        colab_aid = resolve_account_id(settings, cleaned, strict=False)
        if colab_aid and colab_aid in da:
            return colab_aid
    except Exception:
        pass
    local_matches: list[str] = []
    for key, entry in da.items():
        if not isinstance(entry, dict):
            continue
        email = str(entry.get("email") or key).strip().lower()
        if "@" in email and email.split("@", 1)[0] == low:
            local_matches.append(normalize_account_id(key))
    if len(local_matches) == 1:
        return local_matches[0]
    return None


def set_account_drive_defaults(
    *,
    account: str = "",
    default_drive_account: Optional[str] = None,
    default_drive_readonly: Optional[bool] = None,
) -> dict[str, Any]:
    """Configure default shared Drive account and default read-only mode for a compute account."""
    def _mutate(s: dict[str, Any]) -> dict[str, Any]:
        aid = resolve_account_id(s, account, strict=bool((account or "").strip()))
        bucket = get_mutable_account_bucket(s, aid)
        if default_drive_account is not None:
            clean_drv = default_drive_account.strip()
            if not clean_drv:
                bucket["default_drive_account"] = ""
            else:
                resolved_drv = resolve_drive_account_selector(s, clean_drv)
                if not resolved_drv:
                    raise ValueError(
                        f"指定的共享 Drive 账号 '{clean_drv}' 尚未完成零浏览器 Drive 授权"
                    )
                bucket["default_drive_account"] = resolved_drv
        if default_drive_readonly is not None:
            bucket["default_drive_readonly"] = bool(default_drive_readonly)
        return {
            "account_id": aid or "",
            "default_drive_account": str(bucket.get("default_drive_account") or ""),
            "default_drive_readonly": bool(bucket.get("default_drive_readonly", False)),
        }

    _, res = update_settings(_mutate)
    return res


def get_drive_auth_summary(account: str = "", settings: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Sanitized DriveFS status included in ColabHub snapshots for dashboard rendering."""
    s = settings if settings is not None else load_settings()
    aid = resolve_account_id(s, account, strict=False) or get_active_account_id(s) or ""
    acct_bucket = get_account_settings(s, aid)
    drive_accounts = list_drive_accounts(s)
    default_drv = str(acct_bucket.get("default_drive_account") or "").strip()
    default_ro = bool(acct_bucket.get("default_drive_readonly", False))
    effective_drv = default_drv or (aid if any(d["id"] == aid and d["has_credentials"] for d in drive_accounts) else "")
    ready = bool(effective_drv and any(d["id"] == effective_drv and d["has_credentials"] for d in drive_accounts))
    return {
        "account_id": aid,
        "ready": ready,
        "effective_drive_account": effective_drv,
        "default_drive_account": default_drv,
        "default_drive_readonly": default_ro,
        "accounts": drive_accounts,
    }


def resolve_effective_drive_target(
    *,
    compute_account: str = "",
    explicit_drive_account: str = "",
    explicit_read_only: Optional[bool] = None,
) -> dict[str, Any]:
    """Resolve effective `(drive_account_id, has_dfs_creds, is_cross_account, read_only)`."""
    s = load_settings()
    raw_compute = (compute_account or "").strip()
    if raw_compute:
        resolved_compute = resolve_account_id(s, raw_compute, strict=False)
        compute_aid = resolved_compute or normalize_account_id(raw_compute)
        compute_resolved = resolved_compute is not None
        acct_bucket = get_account_settings(s, resolved_compute) if resolved_compute else {}
    else:
        compute_aid = get_active_account_id(s) or ""
        compute_resolved = bool(compute_aid)
        acct_bucket = get_account_settings(s, compute_aid)
    default_drv = normalize_account_id(acct_bucket.get("default_drive_account"))
    default_ro = bool(acct_bucket.get("default_drive_readonly", False))
    read_only = default_ro if explicit_read_only is None else bool(explicit_read_only)

    explicit_clean = (explicit_drive_account or "").strip()
    if explicit_clean:
        resolved = resolve_drive_account_selector(s, explicit_clean)
        target_aid = resolved or normalize_account_id(explicit_clean)
        source = "explicit"
    elif default_drv:
        target_aid = default_drv
        source = "account_default"
    else:
        target_aid = compute_aid or ""
        source = "compute_account"

    has_creds = bool(target_aid and _read_drive_secret_raw(target_aid) is not None)
    is_cross_account = bool(target_aid and compute_aid and target_aid != compute_aid)
    return {
        "compute_account": compute_aid or "",
        "compute_account_resolved": compute_resolved,
        "drive_account": target_aid,
        "source": source,
        "has_dfs_creds": has_creds,
        "is_cross_account": is_cross_account,
        "read_only": read_only,
    }


def mint_drive_access_token(
    drive_account: str, *, force_refresh: bool = False
) -> dict[str, Any]:
    """Mint a short-lived (~60m) DriveFS access_token on Mac from macOS Keychain.

    NEVER returns refresh_token or client_secret.
    """
    s = load_settings()
    drive_aid = resolve_drive_account_selector(s, drive_account) or normalize_account_id(drive_account)
    if not drive_aid:
        raise RuntimeError("未指定已授权的零浏览器 Drive 账号")

    if not force_refresh:
        hit = _cached_token_response(drive_aid, time.time())
        if hit is not None:
            return hit

    refresh_lock = _get_account_refresh_lock(drive_aid)
    with refresh_lock:
        if not force_refresh:
            hit = _cached_token_response(drive_aid, time.time())
            if hit is not None:
                return hit

        secret = _read_drive_secret_raw(drive_aid)
        if not secret or not secret.get("refresh_token") or not secret.get("client_id"):
            raise RuntimeError(
                f"账号 {drive_aid} 尚未完成一次性零浏览器 Drive 授权，请在 ColabHub 面板「账号管理」中先授权"
            )
        user_id = str(secret.get("user_id") or "").strip()
        if not user_id:
            raise RuntimeError(f"账号 {drive_aid} 的 DriveFS 凭据缺少 Gaia user_id，请重新授权")

        sync_process_proxy_env()
        creds = Credentials(
            token=None,
            refresh_token=str(secret["refresh_token"]),
            client_id=str(secret["client_id"]),
            client_secret=str(secret.get("client_secret") or "") or None,
            token_uri=str(secret.get("token_uri") or DEFAULT_TOKEN_URI),
            scopes=list(secret.get("scopes") or DFS_SCOPES),
        )
        sess = create_proxied_session()
        try:
            creds.refresh(Request(session=sess))
        finally:
            try:
                sess.close()
            except Exception:
                pass

        access_token = str(creds.token or "").strip()
        if not access_token:
            raise RuntimeError(f"刷新账号 {drive_aid} 的 Drive access_token 失败")

        if getattr(creds, "expiry", None) is not None:
            exp_dt = creds.expiry
            exp_ts = (
                exp_dt.replace(tzinfo=timezone.utc).timestamp()
                if exp_dt.tzinfo is None
                else exp_dt.timestamp()
            )
        else:
            exp_ts = time.time() + 3500.0

        email = str(secret.get("email") or drive_aid)
        scopes = list(creds.scopes or secret.get("scopes") or DFS_SCOPES)
        rec = {
            "access_token": access_token,
            "expires_at": float(exp_ts),
            "user_id": user_id,
            "email": email,
            "scopes": scopes,
        }
        with _token_cache_lock:
            _access_token_cache[drive_aid] = rec
        return {
            "drive_account": drive_aid,
            "access_token": access_token,
            "expires_at": float(exp_ts),
            "expires_in": max(60, int(exp_ts - time.time())),
            "user_id": user_id,
            "email": email,
            "scopes": scopes,
        }
