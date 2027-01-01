"""Zero-leak OS Keychain Secrets Vault + silent memory injection & output scrubbing (P1-1).

Security guarantees:
- Secret plaintext values live EXCLUSIVELY in macOS Keychain / OS keyring
  (`service = "colabhub-secrets"`), NEVER in settings.json and NEVER returned to LLMs.
- Management is restricted to App-only (`visibility: ["app"]`) MCP tools.
- Enabled secrets are silently injected into remote runtime / detached job memory
  environments with `store_history=False` without writing secret values to remote disk.
- `scrub_secrets()` masks every active AND previously seen secret value (including
  escaped/ephemeral forms) across stdout/stderr/display/tracebacks, notebook outputs,
  detached job logs, and local ColabHub logs before anything reaches LLM context or disk.
"""

from __future__ import annotations

import logging
import re
import sys
import threading
import traceback
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

import keyring
from keyring.errors import KeyringError, PasswordDeleteError

from settings import load_settings, settings_path, update_settings

logger = logging.getLogger("colabhub.secrets")

SECRETS_KEYRING_SERVICE = "colabhub-secrets"
MAX_SECRETS_COUNT = 64
MAX_SECRET_VALUE_LEN = 8192
MAX_SEEN_SCRUB_ENTRIES = 256
_VALID_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_RESERVED_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "SHELL",
        "PWD",
        "PYTHONPATH",
        "LD_LIBRARY_PATH",
        "CUDA_VISIBLE_DEVICES",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
    }
)

_cache_lock = threading.RLock()
_cached_values: Optional[dict[str, str]] = None
_cached_settings_sig: Optional[tuple[str, int, int, int]] = None
# Stale-while-revalidate snapshot used by cache-only scrubbing; never cleared on invalidate.
_last_known_values: dict[str, str] = {}
_cache_generation: int = 0
# Retain every vault secret value ever observed in this process so toggling OFF / deleting a
# secret still redacts outputs emitted by already-running remote VMs or detached jobs.
_seen_scrub_values: dict[str, str] = {}
_ephemeral_scrub_tokens: dict[str, str] = {}
_filter_tls = threading.local()


def _settings_file_sig() -> tuple[str, int, int, int]:
    """Return `(path, mtime_ns, size, ino)` for cross-process settings.json change detection."""
    path = settings_path()
    path_str = str(path)
    try:
        st = path.stat()
        return (path_str, int(st.st_mtime_ns), int(st.st_size), int(st.st_ino))
    except OSError:
        return (path_str, 0, 0, 0)


def invalidate_secrets_cache() -> None:
    global _cached_values, _cached_settings_sig, _cache_generation
    with _cache_lock:
        _cached_values = None
        _cached_settings_sig = None
        _cache_generation += 1


def warm_secrets_cache() -> dict[str, str]:
    """Eagerly load enabled Keychain secrets into memory so cache-only scrubbing never runs cold."""
    try:
        return get_enabled_secrets()
    except Exception as exc:
        logger.debug("warm_secrets_cache failed: %s", exc)
        return {}


def register_ephemeral_scrub_token(label: str, token: str) -> None:
    """Register a sensitive derived token (e.g. encoded blob) for process-lifetime scrubbing."""
    tok = (token or "").strip()
    if len(tok) < 6:
        return
    with _cache_lock:
        if len(_ephemeral_scrub_tokens) >= MAX_SEEN_SCRUB_ENTRIES:
            oldest = next(iter(_ephemeral_scrub_tokens))
            _ephemeral_scrub_tokens.pop(oldest, None)
        _ephemeral_scrub_tokens[tok] = (label or "SECRET").strip()[:48]


def _remember_seen_secret(name: str, val: str) -> None:
    if len(val) < 6:
        return
    with _cache_lock:
        if len(_seen_scrub_values) >= MAX_SEEN_SCRUB_ENTRIES and val not in _seen_scrub_values:
            oldest = next(iter(_seen_scrub_values))
            _seen_scrub_values.pop(oldest, None)
        _seen_scrub_values[val] = name


def validate_secret_name(raw: str) -> str:
    name = (raw or "").strip()
    if not _VALID_ENV_NAME_RE.match(name):
        raise ValueError("密钥名称必须为合法环境变量名（字母/下划线开头，仅含字母数字下划线，≤64 字符）")
    if name.upper() in _RESERVED_NAMES:
        raise ValueError(f"不能覆盖系统保留环境变量：{name}")
    return name


def mask_secret_preview(value: str) -> str:
    v = value or ""
    if len(v) <= 4:
        return "••••"
    if len(v) <= 10:
        return f"••••{v[-2:]}"
    return f"{v[:3]}••••{v[-4:]}"


def _read_keyring_secret(name: str) -> tuple[Optional[str], bool]:
    """Return `(value_or_none, had_error)` so transient keyring locks never poison the cache."""
    try:
        val = keyring.get_password(SECRETS_KEYRING_SERVICE, name)
        return (val if isinstance(val, str) and val != "" else None), False
    except Exception as exc:
        logger.warning("Failed reading secret %s from keyring: %s", name, exc)
        return None, True


def _write_keyring_secret(name: str, value: str) -> None:
    try:
        keyring.set_password(SECRETS_KEYRING_SERVICE, name, value)
    except Exception as exc:
        raise RuntimeError(
            f"写入 macOS Keychain 失败（请确认钥匙串已解锁）：{exc}"
        ) from exc


def _delete_keyring_secret(name: str) -> None:
    try:
        keyring.delete_password(SECRETS_KEYRING_SERVICE, name)
    except PasswordDeleteError:
        pass
    except KeyringError as exc:
        raise RuntimeError(
            f"从系统凭据库删除密钥 {name} 失败（凭据库可能已锁定）：{exc}"
        ) from exc


def list_secrets_metadata() -> list[dict[str, Any]]:
    """Return non-sensitive metadata for UI display (never includes plaintext values)."""
    raw = load_settings().get("secrets_meta")
    if not isinstance(raw, dict):
        return []
    items: list[dict[str, Any]] = []
    for name, entry in sorted(raw.items()):
        if not isinstance(entry, dict):
            continue
        items.append(
            {
                "name": str(name),
                "masked": str(entry.get("masked") or "••••"),
                "enabled": bool(entry.get("enabled", True)),
                "note": str(entry.get("note") or ""),
                "updated_at": str(entry.get("updated_at") or ""),
            }
        )
    return items


def set_secret(
    name: str,
    value: str,
    *,
    enabled: bool = True,
    note: str = "",
) -> dict[str, Any]:
    """Store or update a secret in OS Keychain and persist only masked metadata."""
    clean_name = validate_secret_name(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("密钥值不能为空")
    clean_val = value.strip()
    if "\x00" in clean_val:
        raise ValueError("密钥值不能包含 NUL (\\x00) 控制字符")
    if len(clean_val) > MAX_SECRET_VALUE_LEN:
        raise ValueError(f"密钥长度不能超过 {MAX_SECRET_VALUE_LEN} 字符")

    existing = load_settings().get("secrets_meta")
    if isinstance(existing, dict) and clean_name not in existing and len(existing) >= MAX_SECRETS_COUNT:
        raise ValueError(f"密钥数量已达上限（最多 {MAX_SECRETS_COUNT} 项）")

    # Remember any previous Keychain value BEFORE overwriting so rotated secrets stay scrubbed.
    old_val, old_err = _read_keyring_secret(clean_name)
    if old_val and not old_err:
        _remember_seen_secret(clean_name, old_val)

    _write_keyring_secret(clean_name, clean_val)
    _remember_seen_secret(clean_name, clean_val)
    masked = mask_secret_preview(clean_val)
    now_iso = datetime.now(timezone.utc).isoformat()
    clean_note = (note or "").strip()[:80]

    def _mut(s: dict[str, Any]) -> None:
        meta = s.get("secrets_meta")
        if not isinstance(meta, dict):
            meta = {}
            s["secrets_meta"] = meta
        meta[clean_name] = {
            "masked": masked,
            "enabled": bool(enabled),
            "note": clean_note,
            "updated_at": now_iso,
        }

    update_settings(_mut)
    with _cache_lock:
        if enabled:
            _last_known_values[clean_name] = clean_val
        else:
            _last_known_values.pop(clean_name, None)
    invalidate_secrets_cache()
    warm_secrets_cache()
    return {
        "ok": True,
        "name": clean_name,
        "masked": masked,
        "enabled": bool(enabled),
        "note": clean_note,
        "updated_at": now_iso,
    }


def toggle_secret(name: str, enabled: bool) -> dict[str, Any]:
    clean_name = validate_secret_name(name)
    # Remember current value before disabling so outputs from running VMs stay scrubbed.
    val, had_err = _read_keyring_secret(clean_name)
    if val and not had_err:
        _remember_seen_secret(clean_name, val)

    found = {"ok": False}

    def _mut(s: dict[str, Any]) -> None:
        meta = s.get("secrets_meta")
        if isinstance(meta, dict) and clean_name in meta and isinstance(meta[clean_name], dict):
            meta[clean_name]["enabled"] = bool(enabled)
            meta[clean_name]["updated_at"] = datetime.now(timezone.utc).isoformat()
            found["ok"] = True

    update_settings(_mut)
    if not found["ok"]:
        raise ValueError(f"未找到密钥：{clean_name}")
    with _cache_lock:
        if enabled and val and not had_err:
            _last_known_values[clean_name] = val
        elif not enabled:
            _last_known_values.pop(clean_name, None)
    invalidate_secrets_cache()
    warm_secrets_cache()
    return {"ok": True, "name": clean_name, "enabled": bool(enabled)}


def delete_secret(name: str) -> dict[str, Any]:
    clean_name = validate_secret_name(name)
    val, had_err = _read_keyring_secret(clean_name)
    if val and not had_err:
        _remember_seen_secret(clean_name, val)

    _delete_keyring_secret(clean_name)

    def _mut(s: dict[str, Any]) -> None:
        meta = s.get("secrets_meta")
        if isinstance(meta, dict):
            meta.pop(clean_name, None)

    update_settings(_mut)
    with _cache_lock:
        _last_known_values.pop(clean_name, None)
    invalidate_secrets_cache()
    warm_secrets_cache()
    return {"ok": True, "name": clean_name, "deleted": True}


def get_enabled_secrets() -> dict[str, str]:
    """Load all enabled secrets from OS Keychain into memory (auto-reloads when settings.json changes cross-process)."""
    global _cached_values, _cached_settings_sig, _last_known_values
    cur_sig = _settings_file_sig()
    with _cache_lock:
        if _cached_values is not None and _cached_settings_sig == cur_sig:
            return dict(_cached_values)
        gen_before = _cache_generation

    meta_items = list_secrets_metadata()
    resolved: dict[str, str] = {}
    any_error = False
    for item in meta_items:
        if not item["enabled"]:
            continue
        val, had_err = _read_keyring_secret(item["name"])
        if had_err:
            any_error = True
        elif val:
            resolved[item["name"]] = val
            _remember_seen_secret(item["name"], val)

    sig_after = _settings_file_sig()
    # Never poison the cache when keyring transiently failed or a concurrent mutation bumped generation / settings.json.
    if not any_error:
        with _cache_lock:
            if _cache_generation == gen_before and sig_after == cur_sig:
                _cached_values = dict(resolved)
                _cached_settings_sig = cur_sig
                _last_known_values = dict(resolved)
    elif resolved:
        with _cache_lock:
            _last_known_values.update(resolved)
    return resolved


def merge_vault_env(explicit_env: Optional[Mapping[str, str]] = None) -> Optional[dict[str, str]]:
    """Merge enabled Keychain secrets underneath explicit caller env (explicit wins)."""
    vault = get_enabled_secrets()
    if not vault and not explicit_env:
        return None
    merged: dict[str, str] = dict(vault)
    if explicit_env:
        for k, v in explicit_env.items():
            sk, sv = str(k), str(v)
            if "\x00" in sv:
                raise ValueError(f"环境变量 {sk} 不能包含 NUL (\\x00) 控制字符")
            merged[sk] = sv
            # Only remember overrides of actual vault secret keys; never pollute _seen_scrub_values
            # with ordinary non-secret caller env vars (e.g. OUTPUT_DIR, DEVICE).
            if sk in vault:
                _remember_seen_secret(sk, sv)
    return merged if merged else None


def get_scrub_candidates(
    *,
    extra_secrets: Optional[Mapping[str, str]] = None,
    use_cache_only: bool = False,
) -> dict[str, str]:
    """Return expanded mapping of secret literal (including repr-escaped forms) -> key name."""
    candidates: dict[str, str] = {}
    if use_cache_only:
        with _cache_lock:
            if _cached_values is not None:
                active_map = dict(_cached_values)
            else:
                active_map = dict(_last_known_values)
    else:
        active_map = get_enabled_secrets()
    for name, val in active_map.items():
        if len(val) >= 6:
            candidates[val] = name

    with _cache_lock:
        for val, name in _seen_scrub_values.items():
            candidates.setdefault(val, name)
        for tok, label in _ephemeral_scrub_tokens.items():
            candidates.setdefault(tok, label)

    if extra_secrets:
        for k, v in extra_secrets.items():
            sv = str(v)
            if len(sv) >= 6:
                candidates[sv] = str(k)

    if not candidates:
        return {}

    expanded: dict[str, str] = dict(candidates)
    for val, name in candidates.items():
        escaped = repr(val)[1:-1]
        if escaped != val and len(escaped) >= 6:
            expanded.setdefault(escaped, name)
    return expanded


def scrub_secrets(
    text: str,
    *,
    extra_secrets: Optional[Mapping[str, str]] = None,
    use_cache_only: bool = False,
) -> str:
    """Replace active, previously seen, escaped, and ephemeral secret values with `[REDACTED:<KEY>]`."""
    if not text:
        return text

    expanded = get_scrub_candidates(
        extra_secrets=extra_secrets,
        use_cache_only=use_cache_only,
    )
    if not expanded:
        return text

    out = text
    # Sort longest values first so substrings never partially mask longer tokens
    for secret_lit, name in sorted(expanded.items(), key=lambda kv: len(kv[0]), reverse=True):
        if secret_lit in out:
            out = out.replace(secret_lit, f"***[REDACTED:{name}]***")
    return out


class SecretScrubbingFilter(logging.Filter):
    """Logging filter that redacts known vault secrets from all stdlib log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(_filter_tls, "active", False):
            return True
        _filter_tls.active = True
        try:
            rendered = record.getMessage()
            scrubbed = scrub_secrets(rendered, use_cache_only=True)
            if scrubbed != rendered:
                record.msg = scrubbed
                record.args = ()
            if record.exc_info and not record.exc_text:
                exc_info = record.exc_info
                if exc_info is True:
                    exc_info = sys.exc_info()
                elif isinstance(exc_info, BaseException):
                    exc_info = (type(exc_info), exc_info, exc_info.__traceback__)
                if isinstance(exc_info, tuple) and len(exc_info) == 3 and any(exc_info):
                    tb_text = "".join(traceback.format_exception(*exc_info)).rstrip("\n")
                    record.exc_text = scrub_secrets(tb_text, use_cache_only=True)
                    record.exc_info = None
            elif record.exc_text:
                record.exc_text = scrub_secrets(record.exc_text, use_cache_only=True)
            if isinstance(record.stack_info, str) and record.stack_info:
                record.stack_info = scrub_secrets(record.stack_info, use_cache_only=True)
        except Exception:
            pass
        finally:
            _filter_tls.active = False
        return True


def get_vault_status() -> dict[str, Any]:
    """Safe summary for dashboard snapshot (metadata only, zero secret values)."""
    items = list_secrets_metadata()
    return {
        "count": len(items),
        "enabled_count": sum(1 for it in items if it["enabled"]),
        "items": items,
    }
