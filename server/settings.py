"""Thread-safe atomic settings, multi-account metadata, proxy & keep-alive persistence for ColabHub."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, TypeVar
from urllib.parse import urlparse

logger = logging.getLogger("colabhub.settings")

SERVER_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SERVER_DIR.parent
DEFAULT_DATA_DIR = Path.home() / ".gemini" / "antigravity" / "plugin_data" / "colabhub"

_data_dir: Path = DEFAULT_DATA_DIR
_settings_lock = threading.RLock()
_thread_file_locks = threading.local()

T = TypeVar("T")

ALLOWED_POLL_INTERVALS = (0, 15, 30, 60)
DEFAULT_IDLE_ALERT_MINUTES = 20
MAX_IDLE_ALERT_MINUTES = 1440
DEFAULT_LOW_BALANCE_THRESHOLD = 20.0
MAX_LOW_BALANCE_THRESHOLD = 100000.0
DEFAULT_CONSOLE_HISTORY_LIMIT = 10
MIN_CONSOLE_HISTORY_LIMIT = 1
MAX_CONSOLE_HISTORY_LIMIT = 50
MIN_MONTHLY_GRANT_UNITS = 1
MAX_MONTHLY_GRANT_UNITS = 100000
MAX_ACCOUNT_LABEL_LEN = 32
DEFAULT_KEEP_ALIVE_ENABLED = True
DEFAULT_SNIPER_INTERVAL_SEC = 30
MIN_SNIPER_INTERVAL_SEC = 15
MAX_SNIPER_INTERVAL_SEC = 300
DEFAULT_PROXY_BYPASS = "localhost,127.0.0.1,::1"
DEFAULT_KEEP_DEST_DIR = "/content/drive/MyDrive/colabhub_keep"
MAX_COST_LIMIT_CU = 100000.0
ALLOWED_API_BACKENDS = ("auto", "public", "tunnel")
ALLOWED_UI_LOCALES = ("zh", "en")
DEFAULT_RSYNC_THRESHOLD_MB = 16
DEFAULT_QUIET_HOURS_START = "02:00"
DEFAULT_QUIET_HOURS_END = "07:00"

ACCOUNT_SCOPED_KEYS = (
    "billing_day",
    "billing_day_source",
    "monthly_grant_units",
    "grant_batches",
    "last_seen_balance",
    "last_grant_detected_at",
    "last_grant_delta",
    "active_session",
    "runtime_specs_cache",
    "balance_floor_cu",
    "observed_rates",
    "quota_project_id",
    "colab_api_enabled",
    "runtime_names_map",
    "runtime_specs_catalog",
    "default_drive_account",
    "default_drive_readonly",
)


def set_data_dir(path: Path | str) -> Path:
    """Configure the persistent data directory (thread-safe)."""
    global _data_dir
    with _settings_lock:
        _data_dir = Path(path)
        return _data_dir


def get_data_dir() -> Path:
    with _settings_lock:
        return _data_dir


def logs_dir() -> Path:
    d = get_data_dir() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def log_file_path() -> Path:
    return logs_dir() / "colabhub.log"


def settings_path() -> Path:
    return get_data_dir() / "settings.json"


def pricing_cache_path() -> Path:
    return get_data_dir() / "pricing_cache.json"


def update_cache_path() -> Path:
    return get_data_dir() / "update_cache.json"


def normalize_account_id(raw: Optional[str]) -> str:
    return (raw or "").strip().lower()


def safe_account_dir_name(account_id: str) -> str:
    norm = normalize_account_id(account_id) or "default"
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", norm).strip("._")[:40] or "account"
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:8]
    return f"{slug}_{digest}"


def account_sessions_path(account_id: Optional[str]) -> Path:
    """Return isolated StateStore sessions.json path for a specific account."""
    norm = normalize_account_id(account_id)
    if not norm:
        return Path.home() / ".config" / "colab-cli" / "sessions.json"
    return get_data_dir() / "accounts" / safe_account_dir_name(norm) / "sessions.json"


@contextlib.contextmanager
def file_lock(lock_path: Path) -> Iterator[None]:
    """Re-entrancy-safe macOS inter-process exclusive file lock via fcntl.flock."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    key = os.path.realpath(str(lock_path))
    counts: dict[str, int] = getattr(_thread_file_locks, "counts", None)
    if counts is None:
        counts = {}
        _thread_file_locks.counts = counts

    if counts.get(key, 0) > 0:
        counts[key] += 1
        try:
            yield
        finally:
            counts[key] -= 1
            if counts[key] <= 0:
                counts.pop(key, None)
        return

    fh = open(lock_path, "a+b")
    locked = False
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        locked = True
        counts[key] = 1
        yield
    finally:
        if locked:
            rem = counts.get(key, 1) - 1
            if rem <= 0:
                counts.pop(key, None)
            else:
                counts[key] = rem
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            fh.close()
        except OSError:
            pass


def atomic_write_json(path: Path, payload: Any, *, mode: int = 0o600) -> None:
    """Atomically write JSON via a sibling temp file created with restrictive permissions + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp_path = path.parent / tmp_name
    serialized = json.dumps(payload, indent=2, ensure_ascii=False)
    file_mode = mode if mode else 0o600
    try:
        fd = os.open(
            str(tmp_path),
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            file_mode,
        )
        try:
            try:
                os.fchmod(fd, file_mode)
            except OSError:
                pass
            fh = os.fdopen(fd, "w", encoding="utf-8")
        except Exception:
            os.close(fd)
            raise
        with fh:
            fh.write(serialized)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def load_settings() -> dict[str, Any]:
    """Read settings.json safely under the settings lock."""
    with _settings_lock:
        path = settings_path()
        if not path.exists():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            logger.warning("Failed reading settings from %s: %s", path, exc)
            return {}


def _backup_corrupt_settings(path: Path) -> Optional[Path]:
    """Best-effort preservation of a corrupted settings.json before refusing to overwrite."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = path.with_name(f"{path.name}.corrupt.{ts}")
    try:
        shutil.copy2(path, backup)
        try:
            os.chmod(backup, 0o600)
        except OSError:
            pass
        return backup
    except OSError as exc:
        logger.warning("Failed backing up corrupt settings %s -> %s: %s", path, backup, exc)
        return None


def _load_settings_strict() -> dict[str, Any]:
    """Read settings.json strictly for read-modify-write mutations.

    - Missing file (`FileNotFoundError`): returns `{}`.
    - Any other `OSError` (e.g. `EMFILE`, `EACCES`, `EIO`): re-raises directly so
      callers never clobber existing settings with `{}`.
    - Corrupt JSON / invalid UTF-8 / non-dict root: preserves a timestamped backup
      `settings.json.corrupt.<ts>` (best-effort) and raises `RuntimeError`.
    """
    with _settings_lock:
        path = settings_path()
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except UnicodeDecodeError as exc:
            backup = _backup_corrupt_settings(path)
            backup_note = f"（已备份损坏文件至 {backup}）" if backup else ""
            logger.error("Corrupt non-UTF-8 settings.json at %s: %s%s", path, exc, backup_note)
            raise RuntimeError(
                f"settings.json 编码损坏，已拒绝覆盖以保护现有配置{backup_note}：{exc}"
            ) from exc

        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            backup = _backup_corrupt_settings(path)
            backup_note = f"（已备份损坏文件至 {backup}）" if backup else ""
            logger.error("Corrupt JSON in settings.json at %s: %s%s", path, exc, backup_note)
            raise RuntimeError(
                f"settings.json JSON 格式损坏，已拒绝覆盖以保护现有配置{backup_note}：{exc}"
            ) from exc

        if not isinstance(parsed, dict):
            backup = _backup_corrupt_settings(path)
            backup_note = f"（已备份损坏文件至 {backup}）" if backup else ""
            logger.error(
                "Invalid settings.json root type %s at %s%s",
                type(parsed).__name__,
                path,
                backup_note,
            )
            raise RuntimeError(
                f"settings.json 根节点不是 JSON 对象（实际为 {type(parsed).__name__}），"
                f"已拒绝覆盖以保护现有配置{backup_note}"
            )
        return parsed


def save_settings(data: dict[str, Any]) -> None:
    """Persist settings.json atomically under intra-process and cross-process locks."""
    with _settings_lock:
        with file_lock(get_data_dir() / ".settings.lock"):
            atomic_write_json(settings_path(), data)


def update_settings(mutator: Callable[[dict[str, Any]], T]) -> tuple[dict[str, Any], T]:
    """Perform an intra-process + cross-process locked read-modify-write cycle on settings.json."""
    with _settings_lock:
        with file_lock(get_data_dir() / ".settings.lock"):
            data = _load_settings_strict()
            result = mutator(data)
            atomic_write_json(settings_path(), data)
            return data, result


def list_registered_accounts(settings: dict[str, Any]) -> list[dict[str, Any]]:
    raw = settings.get("accounts")
    if not isinstance(raw, dict):
        return []
    active_id = normalize_account_id(settings.get("active_account"))
    items: list[dict[str, Any]] = []
    for key, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        aid = normalize_account_id(entry.get("id") or key)
        if not aid:
            continue
        items.append(
            {
                "id": aid,
                "email": str(entry.get("email") or aid),
                "label": str(entry.get("label") or "").strip(),
                "added_at": entry.get("added_at"),
                "active": aid == active_id,
            }
        )
    items.sort(key=lambda x: (not x["active"], str(x.get("added_at") or ""), x["id"]))
    return items


def get_active_account_id(settings: dict[str, Any]) -> Optional[str]:
    accounts = settings.get("accounts")
    if not isinstance(accounts, dict) or not accounts:
        return None
    active = normalize_account_id(settings.get("active_account"))
    if active and active in accounts:
        return active
    for key in accounts:
        norm = normalize_account_id(key)
        if norm:
            return norm
    return None


def resolve_account_id(
    settings: dict[str, Any], selector: str = "", strict: bool = False
) -> Optional[str]:
    """Resolve an account selector (id, email, label, or unique prefix) to its account_id."""
    accounts = settings.get("accounts")
    if not isinstance(accounts, dict) or not accounts:
        if strict and (selector or "").strip():
            raise ValueError(f"未找到账号 '{selector}'：当前尚未登录任何 Google Colab 账号")
        return None

    cleaned = (selector or "").strip()
    if not cleaned:
        return get_active_account_id(settings)

    low = cleaned.lower().rstrip(".。")
    if low in accounts:
        return low

    for key, entry in accounts.items():
        if not isinstance(entry, dict):
            continue
        email = str(entry.get("email") or key).strip().lower()
        label = str(entry.get("label") or "").strip().lower()
        if low == email or (label and low == label):
            return normalize_account_id(key)

    local_matches: list[str] = []
    for key, entry in accounts.items():
        if not isinstance(entry, dict):
            continue
        email = str(entry.get("email") or key).strip().lower()
        if "@" in email and email.split("@", 1)[0] == low:
            local_matches.append(normalize_account_id(key))
    if len(local_matches) == 1:
        return local_matches[0]

    matches: list[str] = []
    for key, entry in accounts.items():
        if not isinstance(entry, dict):
            continue
        email = str(entry.get("email") or key).strip().lower()
        label = str(entry.get("label") or "").strip().lower()
        if low in email or (label and low in label):
            matches.append(normalize_account_id(key))

    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1 and strict:
        raise ValueError(f"账号匹配不唯一 '{selector}'，候选：{', '.join(matches)}")
    if strict:
        avail = [
            f"{e.get('label')} ({e.get('email')})" if e.get("label") else str(e.get("email") or k)
            for k, e in accounts.items()
            if isinstance(e, dict)
        ]
        raise ValueError(f"未找到账号 '{selector}'，当前已登录账号：{', '.join(avail)}")
    return None


def ensure_account_entry(
    settings: dict[str, Any],
    account_id: str,
    email: Optional[str] = None,
    label: Optional[str] = None,
) -> dict[str, Any]:
    """Ensure `settings['accounts'][account_id]` exists, migrating legacy top-level fields on first account."""
    aid = normalize_account_id(account_id)
    if not aid:
        raise ValueError("account_id 不能为空")
    accounts = settings.get("accounts")
    if not isinstance(accounts, dict):
        accounts = {}
        settings["accounts"] = accounts

    is_first_account = len(accounts) == 0
    existing = accounts.get(aid)
    if not isinstance(existing, dict):
        existing = {
            "id": aid,
            "email": (email or aid).strip(),
            "label": "",
            "added_at": datetime.now(timezone.utc).isoformat(),
        }
        if is_first_account:
            for k in ACCOUNT_SCOPED_KEYS:
                if k in settings:
                    existing[k] = settings.pop(k)
        accounts[aid] = existing
    else:
        existing["id"] = aid
        if email:
            existing["email"] = email.strip()

    if label is not None:
        cleaned_label = label.strip()[:MAX_ACCOUNT_LABEL_LEN]
        existing["label"] = cleaned_label

    return existing


def get_account_settings(
    settings: dict[str, Any], account_id: Optional[str] = None
) -> dict[str, Any]:
    """Return a dict containing account-scoped fields for reading (with legacy top-level fallback)."""
    accounts = settings.get("accounts")
    raw = (account_id or "").strip()
    if isinstance(accounts, dict) and accounts:
        aid = resolve_account_id(settings, raw, strict=False) if raw else get_active_account_id(settings)
        if aid and isinstance(accounts.get(aid), dict):
            return accounts[aid]
        if raw:
            return {}
    return settings


def get_mutable_account_bucket(
    settings: dict[str, Any], account_id: Optional[str] = None
) -> dict[str, Any]:
    """Return the mutable dict for writing account-scoped fields without creating phantom accounts."""
    raw = (account_id or "").strip()
    accounts = settings.get("accounts")
    if isinstance(accounts, dict):
        if accounts:
            aid = resolve_account_id(settings, raw, strict=False) if raw else get_active_account_id(settings)
            if aid and isinstance(accounts.get(aid), dict):
                return accounts[aid]
            if raw:
                # Explicit account_id does not exist (e.g. recently signed out): return a detached
                # scratch dict so background probes never resurrect a phantom account entry.
                return {}
        elif raw:
            # Accounts registry exists but is empty (all accounts signed out): never resurrect.
            return {}
        return settings
    if raw and settings.get("legacy_account_migrated"):
        return {}
    return settings


def normalize_hhmm(value: str) -> Optional[str]:
    """Normalize an H:MM or HH:MM 24-hour clock string to canonical HH:MM, or return None if invalid."""
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(value or "").strip())
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return f"{hh:02d}:{mm:02d}"


def has_any_balance_floor(settings: dict[str, Any]) -> bool:
    """Return True if top-level settings or any registered account has balance_floor_cu > 0."""
    def _pos(val: Any) -> bool:
        return isinstance(val, (int, float)) and not isinstance(val, bool) and float(val) > 0.0

    if _pos(settings.get("balance_floor_cu")):
        return True
    accounts = settings.get("accounts")
    if isinstance(accounts, dict):
        for entry in accounts.values():
            if isinstance(entry, dict) and _pos(entry.get("balance_floor_cu")):
                return True
    return False


def parse_iso_timestamp(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def validate_pricing_url(raw: str) -> tuple[Optional[str], Optional[str]]:
    """Validate a custom remote pricing URL."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return None, None
    if cleaned.lower() == "off":
        return "off", None
    parsed = urlparse(cleaned)
    if parsed.scheme == "https" and bool(parsed.netloc):
        return cleaned, None
    return None, "远端费率源需留空、填写 off，或以 https:// 开头"


def collect_proxy_config(settings: dict[str, Any]) -> dict[str, Any]:
    return {
        "proxy_enabled": bool(settings.get("proxy_enabled", False)),
        "proxy_url": str(settings.get("proxy_url") or "").strip(),
        "proxy_fallback_urls": str(settings.get("proxy_fallback_urls") or "").strip(),
        "proxy_bypass": (
            str(settings.get("proxy_bypass") or "").strip() or DEFAULT_PROXY_BYPASS
        ),
        "proxy_auto_discover": bool(settings.get("proxy_auto_discover", True)),
    }


def collect_preferences(settings: dict[str, Any], account_id: str = "") -> dict[str, Any]:
    raw_poll = settings.get("poll_interval_seconds")
    poll_sec = (
        int(raw_poll)
        if isinstance(raw_poll, (int, float)) and int(raw_poll) in ALLOWED_POLL_INTERVALS
        else 15
    )
    default_accel = str(settings.get("default_accelerator") or "CPU").strip().upper() or "CPU"
    auto_check = bool(settings.get("auto_check_updates", True))
    pricing_url = str(settings.get("pricing_url") or "").strip()
    keep_alive_enabled = (
        bool(settings.get("keep_alive_enabled"))
        if "keep_alive_enabled" in settings
        else DEFAULT_KEEP_ALIVE_ENABLED
    )

    raw_idle = settings.get("idle_alert_minutes")
    if isinstance(raw_idle, (int, float)) and 0 <= int(raw_idle) <= MAX_IDLE_ALERT_MINUTES:
        idle_alert_minutes = int(raw_idle)
    else:
        idle_alert_minutes = DEFAULT_IDLE_ALERT_MINUTES

    raw_low_bal = settings.get("low_balance_threshold")
    if (
        isinstance(raw_low_bal, (int, float))
        and 0.0 <= float(raw_low_bal) <= MAX_LOW_BALANCE_THRESHOLD
    ):
        low_balance_threshold = round(float(raw_low_bal), 2)
    else:
        low_balance_threshold = DEFAULT_LOW_BALANCE_THRESHOLD

    raw_hist_limit = settings.get("console_history_limit")
    if (
        isinstance(raw_hist_limit, (int, float))
        and MIN_CONSOLE_HISTORY_LIMIT <= int(raw_hist_limit) <= MAX_CONSOLE_HISTORY_LIMIT
    ):
        console_history_limit = int(raw_hist_limit)
    else:
        console_history_limit = DEFAULT_CONSOLE_HISTORY_LIMIT

    raw_sniper_iv = settings.get("sniper_interval_sec")
    if (
        isinstance(raw_sniper_iv, (int, float))
        and MIN_SNIPER_INTERVAL_SEC <= int(raw_sniper_iv) <= MAX_SNIPER_INTERVAL_SEC
    ):
        sniper_interval_sec = int(raw_sniper_iv)
    else:
        sniper_interval_sec = DEFAULT_SNIPER_INTERVAL_SEC

    acct_cfg = get_account_settings(settings, account_id or None)
    if isinstance(acct_cfg, dict) and "balance_floor_cu" in acct_cfg:
        raw_bal_floor = acct_cfg.get("balance_floor_cu")
    else:
        raw_bal_floor = settings.get("balance_floor_cu")
    balance_floor_cu = (
        round(float(raw_bal_floor), 2)
        if isinstance(raw_bal_floor, (int, float))
        and not isinstance(raw_bal_floor, bool)
        and 0.0 <= float(raw_bal_floor) <= MAX_COST_LIMIT_CU
        else 0.0
    )
    raw_spend_cap = settings.get("default_spending_cap_cu")
    default_spending_cap_cu = (
        round(float(raw_spend_cap), 2)
        if isinstance(raw_spend_cap, (int, float))
        and not isinstance(raw_spend_cap, bool)
        and 0.0 <= float(raw_spend_cap) <= MAX_COST_LIMIT_CU
        else 0.0
    )

    proxy_cfg = collect_proxy_config(settings)

    raw_backend = str(settings.get("api_backend") or "auto").strip().lower()
    api_backend = raw_backend if raw_backend in ALLOWED_API_BACKENDS else "auto"

    raw_locale = str(settings.get("ui_locale") or "").strip().lower()
    ui_locale = raw_locale if raw_locale in ALLOWED_UI_LOCALES else ""

    raw_rsync_mb = settings.get("rsync_threshold_mb")
    rsync_threshold_mb = (
        int(raw_rsync_mb)
        if isinstance(raw_rsync_mb, (int, float)) and 1 <= int(raw_rsync_mb) <= 1024
        else DEFAULT_RSYNC_THRESHOLD_MB
    )

    quiet_start = normalize_hhmm(str(settings.get("quiet_hours_start") or "")) or DEFAULT_QUIET_HOURS_START
    quiet_end = normalize_hhmm(str(settings.get("quiet_hours_end") or "")) or DEFAULT_QUIET_HOURS_END

    return {
        "poll_interval_seconds": poll_sec,
        "default_accelerator": default_accel,
        "auto_check_updates": auto_check,
        "pricing_url": pricing_url,
        "keep_alive_enabled": keep_alive_enabled,
        "idle_alert_minutes": idle_alert_minutes,
        "low_balance_threshold": low_balance_threshold,
        "balance_floor_cu": balance_floor_cu,
        "default_spending_cap_cu": default_spending_cap_cu,
        "default_keep_paths": str(settings.get("default_keep_paths") or "").strip(),
        "default_keep_dest_dir": str(settings.get("default_keep_dest_dir") or DEFAULT_KEEP_DEST_DIR).strip()
        or DEFAULT_KEEP_DEST_DIR,
        "default_keep_local_dir": str(settings.get("default_keep_local_dir") or "").strip(),
        "console_history_limit": console_history_limit,
        "sniper_interval_sec": sniper_interval_sec,
        "sniper_accelerator": str(settings.get("sniper_accelerator") or "L4").strip().upper() or "L4",
        "sniper_high_mem": bool(settings.get("sniper_high_mem", False)),
        "hot_pool_focus": bool(settings.get("hot_pool_focus", True)),
        "api_backend": api_backend,
        "ui_locale": ui_locale,
        "rsync_threshold_mb": rsync_threshold_mb,
        "quiet_hours_enabled": bool(settings.get("quiet_hours_enabled", False)),
        "quiet_hours_start": quiet_start,
        "quiet_hours_end": quiet_end,
        **proxy_cfg,
    }


def record_runtime_name(
    endpoint: str, runtime_name: str, account_id: Optional[str] = None
) -> None:
    """Persist endpoint <-> Public API runtime_name (`runtimes/<id>`) dual-key mapping."""
    ep = (endpoint or "").strip()
    rn = (runtime_name or "").strip().lstrip("/")
    if not ep or not rn:
        return
    if not rn.startswith("runtimes/"):
        rn = f"runtimes/{rn}"
    try:
        def _mut(s: dict[str, Any]) -> None:
            accounts = s.get("accounts")
            if isinstance(accounts, dict):
                if not accounts:
                    return
                resolved = resolve_account_id(s, (account_id or "").strip(), strict=False)
                if not resolved or not isinstance(accounts.get(resolved), dict):
                    return
                bucket = accounts[resolved]
            else:
                if s.get("legacy_account_migrated") and (account_id or "").strip():
                    return
                bucket = get_mutable_account_bucket(s, account_id)
            rmap = dict(bucket.get("runtime_names_map") or {})
            if rmap.get(ep) == rn:
                return
            rmap[ep] = rn
            if len(rmap) > 64:
                for old_k in list(rmap.keys())[:-48]:
                    rmap.pop(old_k, None)
            bucket["runtime_names_map"] = rmap

        update_settings(_mut)
    except Exception as exc:
        logger.debug("Failed recording runtime_name mapping %s -> %s: %s", ep, rn, exc)


def lookup_runtime_name(
    endpoint: str, account_id: Optional[str] = None
) -> Optional[str]:
    """Look up persisted Public API runtime_name (`runtimes/<id>`) for an endpoint."""
    ep = (endpoint or "").strip()
    if not ep:
        return None
    if ep.startswith("runtimes/"):
        return ep
    try:
        bucket = get_account_settings(load_settings(), account_id)
        rmap = bucket.get("runtime_names_map")
        if isinstance(rmap, dict):
            val = rmap.get(ep)
            if isinstance(val, str) and val.strip():
                clean = val.strip().lstrip("/")
                return clean if clean.startswith("runtimes/") else f"runtimes/{clean}"
    except Exception:
        pass
    return None


def lookup_endpoint_by_runtime_name(
    runtime_name: str, *, account_id: Optional[str] = None
) -> Optional[str]:
    """Reverse-lookup persisted canonical endpoint ID (`m-s-...`) from a Public API runtime_name."""
    clean = (runtime_name or "").strip().lstrip("/")
    if not clean:
        return None
    rn = clean if clean.startswith("runtimes/") else f"runtimes/{clean}"
    try:
        s = load_settings()
        if account_id is not None and str(account_id).strip():
            buckets = [get_account_settings(s, account_id)]
        else:
            buckets = [get_account_settings(s, None)]
            accounts = s.get("accounts")
            if isinstance(accounts, dict):
                for entry in accounts.values():
                    if isinstance(entry, dict) and entry not in buckets:
                        buckets.append(entry)
        for bucket in buckets:
            rmap = bucket.get("runtime_names_map")
            if not isinstance(rmap, dict):
                continue
            for ep, val in rmap.items():
                if not isinstance(val, str) or not isinstance(ep, str):
                    continue
                norm_val = val.strip().lstrip("/")
                if norm_val and not norm_val.startswith("runtimes/"):
                    norm_val = f"runtimes/{norm_val}"
                if norm_val == rn and ep.strip():
                    return ep.strip()
    except Exception:
        pass
    return None


def prune_runtime_name_map(
    active_endpoints: set[str], account_id: Optional[str] = None
) -> None:
    """Prune stale endpoint -> runtime_name entries for a resolved canonical account."""
    try:
        s0 = load_settings()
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

        cur = get_account_settings(s0, resolved_aid).get("runtime_names_map")
        if not isinstance(cur, dict) or not any(ep not in active_endpoints for ep in cur):
            return

        def _mut(s: dict[str, Any]) -> None:
            accounts = s.get("accounts")
            if isinstance(accounts, dict) and accounts:
                if not resolved_aid or not isinstance(accounts.get(resolved_aid), dict):
                    return
                bucket = accounts[resolved_aid]
            else:
                bucket = s
            rmap = bucket.get("runtime_names_map")
            if isinstance(rmap, dict):
                bucket["runtime_names_map"] = {
                    ep: rn for ep, rn in rmap.items() if ep in active_endpoints
                }

        update_settings(_mut)
    except Exception:
        pass


def get_console_history(settings: dict[str, Any]) -> list[dict[str, Any]]:
    prefs = collect_preferences(settings)
    limit = prefs["console_history_limit"]
    raw = settings.get("console_history")
    if not isinstance(raw, list):
        return []
    cleaned: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, dict) and isinstance(item.get("code"), str):
            cleaned.append(item)
        if len(cleaned) >= limit:
            break
    return cleaned


def append_console_history(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """Prepend a console execution entry and trim to the user's configured limit."""
    sanitized = {
        "id": str(entry.get("id") or ""),
        "timestamp": str(entry.get("timestamp") or ""),
        "code": str(entry.get("code") or "")[:4000],
        "session": str(entry.get("session") or ""),
        "hardware": str(entry.get("hardware") or "CPU"),
        "ok": bool(entry.get("ok", True)),
        "elapsed_seconds": entry.get("elapsed_seconds"),
        "output_preview": str(entry.get("output_preview") or "")[:300],
    }
    if entry.get("account"):
        sanitized["account"] = str(entry["account"])

    def _mutate(settings: dict[str, Any]) -> list[dict[str, Any]]:
        limit = collect_preferences(settings)["console_history_limit"]
        existing = get_console_history(settings)
        merged = [sanitized, *existing][:limit]
        settings["console_history"] = merged
        return merged

    _, result = update_settings(_mutate)
    return result
