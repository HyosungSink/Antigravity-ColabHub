"""Zero-dependency pure-Python HTTP/HTTPS/SOCKS5 + RFC 6455 WebSocket proxy engine.

Features:
- Pure Python stdlib sockets + TLS (no PySocks / socksio / extra packages required).
- Supports http://, https://, socks5://, socks5h:// upstream proxies with optional Basic/RFC1929 auth.
- Smart routing priority with external no-TUN smart backoff:
    1. agy-powertools no-TUN (reads plugin_data/agy-powertools/settings.json + AGY_POWERTOOLS_PROXY_SPEC)
    2. External process proxy env vars (HTTPS_PROXY / HTTP_PROXY / ALL_PROXY)
    3. User-configured standalone ColabHub proxy (takes effect live without restart)
    4. OS system proxy fallback (macOS scutil / Windows Registry / Linux gsettings / WSL) -> auto direct fallback if unreachable
    5. Direct connection
- Always-on authenticated loopback HTTP CONNECT bridge (127.0.0.1:0 with per-process random Basic token)
  that dynamically resolves the live effective proxy per connection, allowing requests, AuthorizedSession,
  google-colab-cli, ContentsClient, and websocket-client (ColabRuntime) to traverse HTTP/HTTPS/SOCKS5/SOCKS5h
  transparently with zero third-party proxy libraries and instant zero-restart reconfiguration.
- Pure-Python RFC 6455 WebSocket client for silent 4-minute keep-alive heartbeats over any proxy.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import selectors
import socket
import ssl
import struct
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from urllib.parse import unquote, urljoin, urlparse

logger = logging.getLogger("colabhub.proxy")

DEFAULT_PROXY_BYPASS = "localhost,127.0.0.1,::1"
ALLOWED_PROTOCOLS = frozenset({"http", "https", "socks5", "socks5h"})
PROXY_ENV_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
REQUIRED_LOOPBACK = ("localhost", "127.0.0.1", "::1")
UNSAFE_URL_RE = re.compile(r"[\x00-\x1f\x7f\s'\"`\\;$|&<>]")
UNSAFE_BYPASS_RE = re.compile(r"[\x00-\x1f\x7f'\"`\\$|&<>]")
CROSS_ORIGIN_STRIP_HEADERS = frozenset(
    {
        "authorization",
        "x-goog-api-key",
        "ocp-apim-subscription-key",
        "ocp-apim-subscription-region",
        "x-api-key",
        "api-key",
        "cookie",
        "proxy-authorization",
    }
)
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
RELAY_USERNAME = "colabhub-relay"

# Capture external environment at import time before ColabHub manages process proxy env.
_INITIAL_ENV: dict[str, str] = dict(os.environ)

_SYSTEM_PROXY_TTL_SEC = 30.0
_AUTO_LOCAL_HIT_TTL_SEC = 60.0
_AUTO_LOCAL_MISS_TTL_SEC = 15.0
_sys_cache_lock = threading.Lock()
_sys_cache_expires: float = 0.0
_sys_cache_urls: list[str] = []
_tun_cache_expires: float = 0.0
_tun_cache_info: dict[str, Any] = {"detected": False, "interface": "", "gateway": ""}
_AUTO_LOCAL_PROBE_LOCK_UNUSED = None
_auto_local_probe_lock = threading.Lock()
_auto_local_expires: float = 0.0
_auto_local_url: str = ""

# Single-account Proxy Failover Pool circuit breaker (P1-4)
_PROXY_COOLDOWN_SEC = 60.0
_proxy_cb_lock = threading.Lock()
_proxy_unhealthy_until: dict[str, float] = {}


def normalize_proxy_fallback_list(raw: Any = "") -> list[str]:
    """Parse comma/newline/whitespace-separated backup proxy URLs into validated normalized list."""
    if not raw:
        return []
    parts = re.split(r"[,;\n\s]+", raw) if isinstance(raw, str) else [str(x) for x in raw]
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        norm = normalize_proxy_url(p)
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def mark_proxy_unhealthy(proxy_url: str, *, cooldown_sec: float = _PROXY_COOLDOWN_SEC) -> None:
    norm = normalize_proxy_url(proxy_url or "")
    if not norm:
        return
    with _proxy_cb_lock:
        _proxy_unhealthy_until[norm] = time.monotonic() + max(5.0, float(cooldown_sec))


def mark_proxy_healthy(proxy_url: str) -> None:
    norm = normalize_proxy_url(proxy_url or "")
    if not norm:
        return
    with _proxy_cb_lock:
        _proxy_unhealthy_until.pop(norm, None)


def clear_proxy_circuit_breakers() -> None:
    with _proxy_cb_lock:
        _proxy_unhealthy_until.clear()


def get_unhealthy_proxies() -> list[dict[str, Any]]:
    now = time.monotonic()
    out: list[dict[str, Any]] = []
    with _proxy_cb_lock:
        for url, until in list(_proxy_unhealthy_until.items()):
            rem = int(round(until - now))
            if rem <= 0:
                _proxy_unhealthy_until.pop(url, None)
            else:
                out.append({"display_url": mask_proxy_url(url), "cooldown_remaining_sec": rem})
    return out


def order_proxy_candidates(primary_url: Optional[str], fallback_urls: Optional[list[str]] = None) -> list[str]:
    """Return proxy candidates with healthy nodes prioritized ahead of circuit-broken nodes."""
    raw_list: list[str] = []
    if primary_url:
        norm = normalize_proxy_url(primary_url)
        if norm:
            raw_list.append(norm)
    for fb in (fallback_urls or []):
        norm = normalize_proxy_url(fb)
        if norm and norm not in raw_list:
            raw_list.append(norm)
    if len(raw_list) <= 1:
        return raw_list

    now = time.monotonic()
    healthy: list[str] = []
    cooling: list[tuple[float, str]] = []
    with _proxy_cb_lock:
        for u in raw_list:
            until = _proxy_unhealthy_until.get(u, 0.0)
            if until > now:
                cooling.append((until, u))
            else:
                if u in _proxy_unhealthy_until:
                    _proxy_unhealthy_until.pop(u, None)
                healthy.append(u)
    cooling.sort(key=lambda item: item[0])
    return healthy + [u for _, u in cooling]


class ProxyAuthRequiredError(RuntimeError):
    """Raised when an upstream HTTP (407) or SOCKS5 proxy demands authentication."""

    def __init__(self, message: str, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.needs_auth = True


class ProxyUpstreamRejectionError(ConnectionError):
    """Raised when a reachable proxy explicitly rejects a target (e.g. HTTP 403/404), not a dead proxy."""

    def __init__(self, message: str, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _create_ssl_context(verify: bool = True) -> ssl.SSLContext:
    if not verify:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    for env_key in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
        ca_path = (os.environ.get(env_key) or "").strip()
        if ca_path and os.path.isfile(ca_path):
            try:
                return ssl.create_default_context(cafile=ca_path)
            except Exception:
                pass
    try:
        import certifi  # bundled transitively with requests

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _format_host_header(host: str, port: int, explicit_port: Optional[int]) -> str:
    clean = host.strip("[]")
    fmt_h = f"[{clean}]" if ":" in clean else clean
    return f"{fmt_h}:{port}" if explicit_port else fmt_h


def default_port_for_scheme(scheme: str) -> int:
    s = (scheme or "").lower().rstrip(":")
    if s in ("https", "wss"):
        return 443
    if s in ("socks5", "socks5h"):
        return 1080
    return 80


def normalize_proxy_url(raw: str = "") -> Optional[str]:
    """Validate and normalize a proxy URL. Returns '' for empty, None for invalid."""
    if not isinstance(raw, str):
        return ""
    trimmed = raw.strip()
    if not trimmed:
        return ""
    if len(trimmed) > 256 or UNSAFE_URL_RE.search(trimmed):
        return None
    try:
        parsed = urlparse(trimmed)
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_PROTOCOLS:
        return None
    host = parsed.hostname
    if not host:
        return None
    if (parsed.path and parsed.path != "/") or parsed.params or parsed.query or parsed.fragment:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is not None and (port < 1 or port > 65535):
        return None
    auth = ""
    if parsed.username is not None or parsed.password is not None:
        user = parsed.username or ""
        pwd = parsed.password or ""
        auth = f"{user}:{pwd}@" if pwd else f"{user}@"
    formatted_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    port_part = f":{port}" if port is not None else ""
    return f"{scheme}://{auth}{formatted_host}{port_part}"


def is_valid_proxy_url(raw: str = "") -> bool:
    if not isinstance(raw, str):
        return False
    if not raw.strip():
        return True
    return normalize_proxy_url(raw) is not None


def mask_proxy_url(raw: str = "") -> str:
    trimmed = str(raw or "").strip()
    if not trimmed:
        return ""
    normalized = normalize_proxy_url(trimmed)
    candidate = normalized or trimmed
    try:
        parsed = urlparse(candidate)
        if parsed.username is None and parsed.password is None:
            return normalized or trimmed
        host = parsed.hostname or ""
        fmt_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
        port_part = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://***@{fmt_host}{port_part}"
    except ValueError:
        return re.sub(r"([a-z][a-z0-9+.-]*://)[^/?#]+@", r"\1***@", trimmed, flags=re.I)


def normalize_proxy_bypass(raw: str = "") -> Optional[str]:
    if not isinstance(raw, str):
        return None
    if len(raw) > 512 or UNSAFE_BYPASS_RE.search(raw):
        return None
    seen: set[str] = set()
    ordered: list[str] = []

    def _push(item: str) -> None:
        clean = "::1" if item == "[::1]" else item.strip()
        key = clean.lower()
        if not clean or key in seen:
            return
        seen.add(key)
        ordered.append(clean)

    for req in REQUIRED_LOOPBACK:
        _push(req)
    for part in re.split(r"[,;\s]+", raw):
        if part.strip():
            _push(part)
    combined = ",".join(ordered)
    if len(combined) > 480:
        return None
    return combined


def is_valid_proxy_bypass(raw: str = "") -> bool:
    return normalize_proxy_bypass(raw) is not None


def _combine_bypass(*lists: Optional[str]) -> str:
    joined = ",".join(v.strip() for v in lists if isinstance(v, str) and v.strip())
    return normalize_proxy_bypass(joined) or DEFAULT_PROXY_BYPASS


def _is_loopback_or_private_host(host: str, scheme: str) -> bool:
    if host in ("localhost", "::1") or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
        if ip.is_loopback:
            return True
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped and ip.ipv4_mapped.is_loopback:
            return True
        if scheme in ("http", "ws") and (ip.is_private or ip.is_link_local):
            return True
    except ValueError:
        if scheme in ("http", "ws") and host.endswith(".local"):
            return True
    return False


def should_bypass_proxy(url_or_host: str, bypass_csv: str = DEFAULT_PROXY_BYPASS) -> bool:
    """Return True if the target URL or host:port should bypass the proxy."""
    if "://" in url_or_host:
        parsed = urlparse(url_or_host)
        scheme = (parsed.scheme or "https").lower()
        host = (parsed.hostname or "").strip("[]").rstrip(".").lower()
        try:
            port = parsed.port or default_port_for_scheme(scheme)
        except ValueError:
            port = default_port_for_scheme(scheme)
    else:
        scheme = "https"
        if url_or_host.startswith("["):
            m = re.match(r"^\[([^\]]+)\](?::(\d+))?$", url_or_host)
            host = (m.group(1) if m else url_or_host).lower()
            port = int(m.group(2)) if (m and m.group(2)) else 443
        else:
            # Handle bare IPv6 literals without brackets (e.g. "::1") before splitting host:port
            bare_v6 = False
            try:
                if isinstance(ipaddress.ip_address(url_or_host.split("%", 1)[0]), ipaddress.IPv6Address):
                    bare_v6 = True
            except ValueError:
                pass
            if bare_v6:
                host = url_or_host.lower()
                port = 443
            elif ":" in url_or_host:
                h, p = url_or_host.rsplit(":", 1)
                host = h.rstrip(".").lower()
                port = int(p) if p.isdigit() else 443
            else:
                host = url_or_host.rstrip(".").lower()
                port = 443

    if not host:
        return False
    if _is_loopback_or_private_host(host, scheme):
        return True

    target_ip = None
    try:
        target_ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        pass

    port_str = str(port)
    for raw_rule in re.split(r"[,;\s]+", bypass_csv or ""):
        rule = raw_rule.strip().lower()
        if not rule:
            continue
        if rule == "*":
            return True
        rule_host = rule
        rule_port = ""
        if "/" not in rule_host:
            m = re.match(r"^(\[[^\]]+\]|[^:]+):(\d{1,5})$", rule_host)
            if m:
                rule_host, rule_port = m.group(1), m.group(2)
        rule_host = rule_host.strip("[]")
        if not rule_host:
            continue
        if rule_port and rule_port != port_str:
            continue
        if "/" in rule_host:
            if target_ip is not None:
                try:
                    net = ipaddress.ip_network(rule_host, strict=False)
                    if target_ip in net:
                        return True
                except ValueError:
                    pass
            continue
        if rule_host.startswith("*."):
            suffix = rule_host[2:]
            if suffix and host.endswith(f".{suffix}"):
                return True
            continue
        if rule_host.startswith("."):
            suffix = rule_host[1:]
            if suffix and (host == suffix or host.endswith(f".{suffix}")):
                return True
            continue
        if "*" in rule_host:
            pattern = "^" + re.escape(rule_host).replace(r"\*", ".*") + "$"
            if re.match(pattern, host, flags=re.I):
                return True
            continue
        if host == rule_host:
            return True
    return False


def _is_own_relay_url(raw: str) -> bool:
    try:
        parsed = urlparse(raw)
        return parsed.username == RELAY_USERNAME
    except ValueError:
        return False


def _read_env_proxy_url(env: Mapping[str, str], protocol: str = "https") -> str:
    keys = (
        ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy", "HTTPS_PROXY", "https_proxy")
        if protocol == "http"
        else PROXY_ENV_KEYS
    )
    for key in keys:
        val = env.get(key)
        if isinstance(val, str) and val.strip() and not _is_own_relay_url(val):
            norm = normalize_proxy_url(val)
            if norm:
                return norm
    return ""


def _powertools_settings_candidates(base_home: Path) -> list[Path]:
    return [
        base_home / ".gemini" / "antigravity" / "plugin_data" / "agy-powertools" / "settings.json",
        base_home / ".gemini" / "antigravity" / "sidecar_data" / "agy-powertools" / "data" / "settings.json",
    ]


def detect_powertools_proxy(
    *, home: Optional[Path] = None, env: Optional[Mapping[str, str]] = None
) -> dict[str, Any]:
    """Detect whether agy-powertools no-TUN proxy is active (supports pipe-delimited AGY_POWERTOOLS_PROXY_SPEC)."""
    base_home = Path(home) if home is not None else Path.home()
    use_env = _INITIAL_ENV if env is None else env
    env_bypass = use_env.get("NO_PROXY") or use_env.get("no_proxy") or ""
    managed_spec = str(use_env.get("AGY_POWERTOOLS_PROXY_SPEC") or "").strip()

    for settings_path in _powertools_settings_candidates(base_home):
        try:
            if not settings_path.exists():
                continue
            saved = json.loads(settings_path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict):
                continue
            if saved.get("proxyEnabled") is True and saved.get("proxyUrl"):
                norm = normalize_proxy_url(str(saved["proxyUrl"]))
                if norm:
                    return {
                        "detected": True,
                        "source": "powertools",
                        "reason": "env+settings" if managed_spec else "settings",
                        "active_in_env": bool(managed_spec),
                        "proxy_url": norm,
                        "display_url": mask_proxy_url(norm),
                        "bypass": _combine_bypass(saved.get("proxyBypass"), env_bypass),
                    }
            elif saved.get("proxyEnabled") is False:
                # Explicitly disabled in Powertools -> respect latest switch even if stale env remains
                return {
                    "detected": False,
                    "source": "",
                    "reason": "",
                    "active_in_env": bool(managed_spec),
                    "proxy_url": "",
                    "display_url": "",
                    "bypass": _combine_bypass(env_bypass),
                }
        except Exception:
            pass

    if managed_spec:
        spec_parts = managed_spec.split("|", 1)
        spec_url_part = spec_parts[0].strip()
        spec_bypass_part = spec_parts[1].strip() if len(spec_parts) > 1 else ""
        spec_url = _read_env_proxy_url(use_env) or normalize_proxy_url(spec_url_part) or ""
        if spec_url:
            return {
                "detected": True,
                "source": "powertools",
                "reason": "env",
                "active_in_env": True,
                "proxy_url": spec_url,
                "display_url": mask_proxy_url(spec_url),
                "bypass": _combine_bypass(spec_bypass_part, env_bypass),
            }

    return {
        "detected": False,
        "source": "",
        "reason": "",
        "active_in_env": False,
        "proxy_url": "",
        "display_url": "",
        "bypass": _combine_bypass(env_bypass),
    }


def detect_external_notun_proxy(
    *, home: Optional[Path] = None, env: Optional[Mapping[str, str]] = None, protocol: str = "https"
) -> dict[str, Any]:
    """Detect agy-powertools or externally injected proxy environment variables."""
    use_env = _INITIAL_ENV if env is None else env
    pt = detect_powertools_proxy(home=home, env=use_env)
    if pt["detected"]:
        return {
            "detected": True,
            "source": "powertools",
            "reason": pt["reason"],
            "proxy_url": pt["proxy_url"],
            "display_url": pt["display_url"],
            "bypass": pt["bypass"],
            "powertools": pt,
        }

    # If Powertools explicitly disabled no-TUN while stale AGY_POWERTOOLS_PROXY_SPEC & HTTPS_PROXY
    # still linger in process env, do NOT misclassify those stale vars as an active external proxy.
    if not pt["active_in_env"]:
        env_url = _read_env_proxy_url(use_env, protocol=protocol)
        if env_url:
            env_bypass = use_env.get("NO_PROXY") or use_env.get("no_proxy") or ""
            return {
                "detected": True,
                "source": "env",
                "reason": "process_env",
                "proxy_url": env_url,
                "display_url": mask_proxy_url(env_url),
                "bypass": _combine_bypass(env_bypass),
                "powertools": pt,
            }

    return {
        "detected": False,
        "source": "",
        "reason": "",
        "proxy_url": "",
        "display_url": "",
        "bypass": pt["bypass"],
        "powertools": pt,
    }


def _get_cached_system_proxy_urls(
    reader: Optional[Callable[[], list[dict[str, Any]]]] = None,
) -> list[str]:
    global _sys_cache_expires, _sys_cache_urls
    if reader is not None:
        try:
            cands = reader() or []
            return list(
                dict.fromkeys(
                    u for c in cands if (u := normalize_proxy_url(str(c.get("url") or "")))
                )
            )
        except Exception:
            return []

    now = time.monotonic()
    with _sys_cache_lock:
        if now < _sys_cache_expires:
            return list(_sys_cache_urls)

    urls: list[str] = []
    try:
        from proxy_detect import read_system_proxy_candidates

        cands = read_system_proxy_candidates(timeout_sec=0.8)
        urls = list(
            dict.fromkeys(
                u for c in cands if (u := normalize_proxy_url(str(c.get("url") or "")))
            )
        )
    except Exception:
        urls = []

    with _sys_cache_lock:
        _sys_cache_urls = urls
        _sys_cache_expires = time.monotonic() + _SYSTEM_PROXY_TTL_SEC
    return list(urls)


def _get_cached_tun_info(
    reader: Optional[Callable[[], dict[str, Any]]] = None,
) -> dict[str, Any]:
    global _tun_cache_expires, _tun_cache_info
    if reader is not None:
        try:
            raw = reader() or {}
            return {
                "detected": bool(raw.get("detected")),
                "interface": str(raw.get("interface") or ""),
                "gateway": str(raw.get("gateway") or ""),
            }
        except Exception:
            return {"detected": False, "interface": "", "gateway": ""}

    now = time.monotonic()
    with _sys_cache_lock:
        if now < _tun_cache_expires:
            return dict(_tun_cache_info)

    info: dict[str, Any] = {"detected": False, "interface": "", "gateway": ""}
    try:
        from proxy_detect import detect_active_tun_route

        raw = detect_active_tun_route(timeout_sec=0.8) or {}
        info = {
            "detected": bool(raw.get("detected")),
            "interface": str(raw.get("interface") or ""),
            "gateway": str(raw.get("gateway") or ""),
        }
    except Exception:
        pass

    with _sys_cache_lock:
        _tun_cache_info = dict(info)
        _tun_cache_expires = time.monotonic() + _SYSTEM_PROXY_TTL_SEC
    return info


def _discover_local_proxy_fast() -> str:
    """Fast local port discovery: <1ms TCP check first; only HTTP-verifies actually open ports."""
    try:
        from proxy_detect import COMMON_PROXY_PORTS, detect_local_proxies, is_tcp_port_open

        open_ports = [
            p for p in COMMON_PROXY_PORTS if is_tcp_port_open("127.0.0.1", p, timeout_sec=0.12)
        ]
        if not open_ports:
            return ""
        res = detect_local_proxies(
            ports=tuple(open_ports),
            timeout_sec=2.6,
            tcp_timeout_sec=0.12,
            probe_timeout_sec=2.0,
            env={},
            system_reader=lambda: [],
        )
        rec = res.get("recommended") or {}
        if rec.get("verified") and rec.get("url"):
            return normalize_proxy_url(str(rec["url"])) or ""
    except Exception as exc:
        logger.debug("Auto local proxy discovery failed: %s", exc)
    return ""


def _get_cached_auto_local_proxy(
    reader: Optional[Callable[[], str]] = None,
) -> str:
    global _auto_local_expires, _auto_local_url
    if reader is not None:
        try:
            return normalize_proxy_url(str(reader() or "")) or ""
        except Exception:
            return ""

    now = time.monotonic()
    with _sys_cache_lock:
        if now < _auto_local_expires:
            return _auto_local_url

    # Single-flight lock prevents thundering herd when multiple requests arrive on a cold cache
    with _auto_local_probe_lock:
        now = time.monotonic()
        with _sys_cache_lock:
            if now < _auto_local_expires:
                return _auto_local_url
        found = _discover_local_proxy_fast()
        ttl = _AUTO_LOCAL_HIT_TTL_SEC if found else _AUTO_LOCAL_MISS_TTL_SEC
        with _sys_cache_lock:
            _auto_local_url = found
            _auto_local_expires = time.monotonic() + ttl
        if found:
            logger.info("Auto-discovered local no-TUN proxy: %s", mask_proxy_url(found))
        return found


def invalidate_system_proxy_cache() -> None:
    global _sys_cache_expires, _sys_cache_urls, _tun_cache_expires, _tun_cache_info, _auto_local_expires, _auto_local_url
    with _sys_cache_lock:
        _sys_cache_expires = 0.0
        _sys_cache_urls = []
        _tun_cache_expires = 0.0
        _tun_cache_info = {"detected": False, "interface": "", "gateway": ""}
        _auto_local_expires = 0.0
        _auto_local_url = ""


def resolve_effective_proxy(
    config: Optional[Mapping[str, Any]] = None,
    *,
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    system_reader: Optional[Callable[[], list[dict[str, Any]]]] = None,
    tun_reader: Optional[Callable[[], dict[str, Any]]] = None,
    auto_local_reader: Optional[Callable[[], str]] = None,
    allow_system_fallback: bool = True,
    allow_auto_local: bool = True,
) -> dict[str, Any]:
    """Resolve active proxy route across 6 tiers:
    powertools > env > self > system > auto_local (only when no TUN & no system proxy) > direct.
    """
    cfg = dict(config or {})
    external = detect_external_notun_proxy(home=home, env=env)
    self_enabled = bool(cfg.get("proxy_enabled", False))
    self_url = normalize_proxy_url(str(cfg.get("proxy_url") or "")) or ""
    self_fallbacks = [
        u for u in normalize_proxy_fallback_list(cfg.get("proxy_fallback_urls") or "") if u != self_url
    ]
    self_bypass = normalize_proxy_bypass(str(cfg.get("proxy_bypass") or "")) or DEFAULT_PROXY_BYPASS
    auto_discover_enabled = bool(cfg.get("proxy_auto_discover", True))

    common = {
        "self_enabled": self_enabled,
        "self_url": self_url,
        "self_display_url": mask_proxy_url(self_url),
        "self_fallback_urls": self_fallbacks,
        "self_bypass": self_bypass,
        "auto_discover_enabled": auto_discover_enabled,
        "powertools": external["powertools"],
    }

    if external["detected"]:
        return {
            "mode": external["source"],  # "powertools" | "env"
            "proxy_url": external["proxy_url"],
            "display_url": external["display_url"],
            "bypass": external["bypass"],
            "backed_off": True,
            "backoff_source": external["source"],
            **common,
        }

    if self_enabled and self_url:
        ordered = order_proxy_candidates(self_url, self_fallbacks)
        active_url = ordered[0] if ordered else self_url
        active_fbs = ordered[1:] if len(ordered) > 1 else []
        return {
            "mode": "self",
            "proxy_url": active_url,
            "fallback_proxies": active_fbs,
            "display_url": mask_proxy_url(active_url),
            "bypass": self_bypass,
            "backed_off": False,
            "backoff_source": "",
            **common,
        }

    if allow_system_fallback:
        sys_urls = _get_cached_system_proxy_urls(reader=system_reader)
        if sys_urls:
            ordered_sys = order_proxy_candidates(sys_urls[0], sys_urls[1:])
            first = ordered_sys[0] if ordered_sys else sys_urls[0]
            return {
                "mode": "system",
                "proxy_url": first,
                "fallback_proxies": ordered_sys[1:] if len(ordered_sys) > 1 else [],
                "display_url": mask_proxy_url(first),
                "bypass": self_bypass,
                "backed_off": False,
                "backoff_source": "",
                **common,
            }

    # Tier 5: Ephemeral auto-discovery of local Clash/proxy ports ONLY when TUN is off & auto_discover is on
    if allow_auto_local and auto_discover_enabled:
        tun = _get_cached_tun_info(reader=tun_reader)
        if not tun["detected"]:
            auto_url = _get_cached_auto_local_proxy(reader=auto_local_reader)
            if auto_url:
                return {
                    "mode": "auto_local",
                    "proxy_url": auto_url,
                    "display_url": mask_proxy_url(auto_url),
                    "bypass": self_bypass,
                    "backed_off": False,
                    "backoff_source": "",
                    **common,
                }

    return {
        "mode": "direct",
        "proxy_url": "",
        "display_url": "",
        "bypass": self_bypass,
        "backed_off": False,
        "backoff_source": "",
        **common,
    }


def inspect_proxy_state(
    config: Optional[Mapping[str, Any]] = None,
    *,
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    system_reader: Optional[Callable[[], list[dict[str, Any]]]] = None,
    tun_reader: Optional[Callable[[], dict[str, Any]]] = None,
    auto_local_reader: Optional[Callable[[], str]] = None,
    include_secrets: bool = False,
) -> dict[str, Any]:
    tun = _get_cached_tun_info(reader=tun_reader)
    eff = resolve_effective_proxy(
        config=config,
        home=home,
        env=env,
        system_reader=system_reader,
        tun_reader=lambda: tun,
        auto_local_reader=auto_local_reader,
    )
    tun_if = tun["interface"]
    if tun["detected"] and tun_if:
        direct_label = f"应用层直连 · 已由系统 TUN（{tun_if}）自动接管"
    elif not eff.get("auto_discover_enabled", True):
        direct_label = "强制应用层直连（已关闭自动发现本地代理）"
    else:
        direct_label = "应用层直连（未检测到系统代理、TUN 或可用本地代理端口）"
    mode_labels = {
        "powertools": "已自动退让并复用 Agy Powertools 免 TUN 代理",
        "env": "已自动退让并复用外部进程代理环境变量",
        "self": "使用 ColabHub 独立免 TUN 代理（固定本地代理端口）",
        "system": "自动跟随系统代理（Clash 等开启「系统代理」时自动生效，不可达自动直连）",
        "auto_local": "自动免 TUN · 已发现并临时接入本机代理端口（端口关闭自动回退直连）",
        "direct": direct_label,
    }
    raw_fbs = list(eff.get("self_fallback_urls") or [])
    masked_fbs = [mask_proxy_url(u) for u in raw_fbs]
    has_creds = (
        (eff["self_url"] != eff["self_display_url"])
        or any(r != m for r, m in zip(raw_fbs, masked_fbs))
    )
    return {
        "effective_mode": eff["mode"],
        "mode_label": mode_labels.get(eff["mode"], eff["mode"]),
        "effective_display_url": eff["display_url"],
        "backed_off": eff["backed_off"],
        "backoff_source": eff["backoff_source"],
        "proxy_enabled": eff["self_enabled"],
        "proxy_url": eff["self_url"] if include_secrets else eff["self_display_url"],
        "proxy_display_url": eff["self_display_url"],
        "proxy_fallback_urls": ", ".join(raw_fbs if include_secrets else masked_fbs),
        "proxy_fallback_display_urls": masked_fbs,
        "has_proxy_credentials": has_creds,
        "unhealthy_proxies": get_unhealthy_proxies(),
        "proxy_bypass": eff["self_bypass"],
        "proxy_auto_discover": eff["auto_discover_enabled"],
        "powertools_detected": eff["powertools"]["detected"],
        "powertools_display_url": eff["powertools"]["display_url"],
        "tun_detected": tun["detected"],
        "tun_interface": tun_if,
        "tun_gateway": tun["gateway"],
    }


# ==================== Pure-Python Socket Tunneling Primitives ====================


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("Unexpected EOF while reading from proxy socket")
        buf.extend(chunk)
    return bytes(buf)


def _read_http_header_block(sock: socket.socket, max_bytes: int = 65536) -> tuple[bytes, bytes]:
    buf = bytearray()
    while True:
        idx = buf.find(b"\r\n\r\n")
        if idx != -1:
            return bytes(buf[:idx]), bytes(buf[idx + 4 :])
        if len(buf) >= max_bytes:
            raise ValueError("HTTP header block exceeded limit")
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("Unexpected EOF before end of HTTP headers")
        buf.extend(chunk)


def dial_socks5(
    proxy_host: str,
    proxy_port: int,
    target_host: str,
    target_port: int,
    *,
    username: str = "",
    password: str = "",
    timeout: float = 8.0,
    resolve_local: bool = False,
) -> socket.socket:
    """Establish a raw TCP tunnel through a SOCKS5/SOCKS5h proxy using pure stdlib sockets."""
    sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
    try:
        sock.settimeout(timeout)
        has_auth = bool(username or password)
        methods = bytes([0x05, 0x02, 0x00, 0x02]) if has_auth else bytes([0x05, 0x01, 0x00])
        sock.sendall(methods)
        ver, chosen = _recv_exact(sock, 2)
        if ver != 0x05:
            raise ConnectionError(f"Invalid SOCKS5 version: {ver}")
        if chosen == 0xFF:
            raise ProxyAuthRequiredError("SOCKS5 代理需要认证或拒绝了认证方式")
        if chosen == 0x02:
            if not has_auth:
                raise ProxyAuthRequiredError("SOCKS5 代理要求用户名/密码认证")
            ub = username.encode("utf-8")
            pb = password.encode("utf-8")
            if len(ub) > 255 or len(pb) > 255:
                raise ValueError("SOCKS5 credentials exceed 255 bytes")
            sock.sendall(bytes([0x01, len(ub)]) + ub + bytes([len(pb)]) + pb)
            aver, astatus = _recv_exact(sock, 2)
            if aver != 0x01 or astatus != 0x00:
                raise ProxyAuthRequiredError("SOCKS5 代理用户名或密码认证失败")
        elif chosen != 0x00:
            raise ConnectionError(f"Unsupported SOCKS5 auth method: {chosen}")

        clean_target = target_host.strip("[]")
        if resolve_local:
            try:
                ipaddress.ip_address(clean_target)
            except ValueError:
                clean_target = socket.gethostbyname(clean_target)

        addr_payload: bytes
        try:
            ip = ipaddress.ip_address(clean_target)
            if isinstance(ip, ipaddress.IPv4Address):
                addr_payload = bytes([0x01]) + ip.packed
            else:
                addr_payload = bytes([0x04]) + ip.packed
        except ValueError:
            host_bytes = clean_target.encode("idna")
            if len(host_bytes) > 255:
                raise ValueError("Target hostname too long for SOCKS5")
            addr_payload = bytes([0x03, len(host_bytes)]) + host_bytes

        req = bytes([0x05, 0x01, 0x00]) + addr_payload + struct.pack("!H", target_port)
        sock.sendall(req)

        rver, rep, _rsv, atyp = _recv_exact(sock, 4)
        if rver != 0x05:
            raise ConnectionError(f"Invalid SOCKS5 reply version: {rver}")
        if atyp == 0x01:
            _recv_exact(sock, 4 + 2)
        elif atyp == 0x04:
            _recv_exact(sock, 16 + 2)
        elif atyp == 0x03:
            dlen = _recv_exact(sock, 1)[0]
            _recv_exact(sock, dlen + 2)
        else:
            raise ConnectionError(f"Unknown SOCKS5 reply ATYP: {atyp}")

        if rep != 0x00:
            raise ConnectionError(f"SOCKS5 CONNECT failed with code 0x{rep:02x}")
        return sock
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


def dial_http_connect(
    proxy_host: str,
    proxy_port: int,
    target_host: str,
    target_port: int,
    *,
    username: str = "",
    password: str = "",
    use_tls_proxy: bool = False,
    proxy_tls_verify: bool = True,
    timeout: float = 8.0,
    extra_out: Optional[bytearray] = None,
) -> socket.socket:
    """Establish a TCP tunnel via HTTP or HTTPS CONNECT proxy."""
    raw_sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
    sock: socket.socket = raw_sock
    try:
        sock.settimeout(timeout)
        if use_tls_proxy:
            ctx = _create_ssl_context(verify=proxy_tls_verify)
            sock = ctx.wrap_socket(raw_sock, server_hostname=proxy_host)

        clean = target_host.strip("[]")
        host_port = f"[{clean}]:{target_port}" if ":" in clean else f"{clean}:{target_port}"
        lines = [
            f"CONNECT {host_port} HTTP/1.1",
            f"Host: {host_port}",
            "Proxy-Connection: Keep-Alive",
        ]
        if username or password:
            token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
            lines.append(f"Proxy-Authorization: Basic {token}")
        payload = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
        sock.sendall(payload)

        header_bytes, rest = _read_http_header_block(sock)
        status_line = header_bytes.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
        m = re.match(r"^HTTP/\d\.\d\s+(\d{3})", status_line)
        status = int(m.group(1)) if m else 0
        if status == 407:
            raise ProxyAuthRequiredError("HTTP 代理需要认证 (HTTP 407)", status_code=407)
        if 400 <= status < 500:
            raise ProxyUpstreamRejectionError(f"HTTP CONNECT rejected: {status_line}", status_code=status)
        if not (200 <= status < 300):
            raise ConnectionError(f"HTTP CONNECT failed: {status_line}")
        if rest and extra_out is not None:
            extra_out.extend(rest)
        return sock
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


def dial_via_proxy(
    target_host: str,
    target_port: int,
    *,
    proxy_url: Optional[str] = None,
    fallback_proxies: Optional[list[str]] = None,
    timeout: float = 8.0,
    wrap_tls: bool = False,
    tls_verify: bool = True,
    proxy_tls_verify: bool = True,
    fallback_direct_on_error: bool = False,
    extra_out: Optional[bytearray] = None,
) -> socket.socket:
    """Connect TCP (and optionally TLS) to target_host:target_port directly or via proxy pool with failover."""
    clean_target = target_host.strip("[]")
    sock: Optional[socket.socket] = None
    candidates = order_proxy_candidates(proxy_url, fallback_proxies) if proxy_url else []
    last_exc: Optional[Exception] = None

    for idx, cand_url in enumerate(candidates):
        try:
            parsed = urlparse(cand_url)
            scheme = (parsed.scheme or "http").lower()
            phost = parsed.hostname or ""
            pport = parsed.port or default_port_for_scheme(scheme)
            user = unquote(parsed.username or "")
            pwd = unquote(parsed.password or "")
            if scheme in ("socks5", "socks5h"):
                sock = dial_socks5(
                    phost,
                    pport,
                    clean_target,
                    target_port,
                    username=user,
                    password=pwd,
                    timeout=timeout,
                    resolve_local=False,
                )
            elif scheme in ("http", "https"):
                sock = dial_http_connect(
                    phost,
                    pport,
                    clean_target,
                    target_port,
                    username=user,
                    password=pwd,
                    use_tls_proxy=(scheme == "https"),
                    proxy_tls_verify=proxy_tls_verify,
                    timeout=timeout,
                    extra_out=extra_out,
                )
            else:
                raise ValueError(f"Unsupported proxy scheme: {scheme}")
            mark_proxy_healthy(cand_url)
            break
        except ProxyUpstreamRejectionError:
            # The proxy itself is alive and explicitly rejected the target (4xx); do not poison healthy proxy
            raise
        except (ProxyAuthRequiredError, OSError) as exc:
            last_exc = exc
            has_next = idx + 1 < len(candidates)
            if has_next:
                mark_proxy_unhealthy(cand_url)
                logger.warning(
                    "Proxy node %s failed (%s), failing over to next proxy in pool",
                    mask_proxy_url(cand_url),
                    exc,
                )
                continue
            if isinstance(exc, ProxyAuthRequiredError) or not fallback_direct_on_error:
                if len(candidates) > 1:
                    mark_proxy_unhealthy(cand_url)
                raise
            logger.debug("Proxy %s unreachable (%s), falling back to direct", mask_proxy_url(cand_url), exc)
            invalidate_system_proxy_cache()
            sock = None
            break

    if sock is None and candidates and last_exc is not None and not fallback_direct_on_error:
        raise last_exc

    if sock is None:
        sock = socket.create_connection((clean_target, target_port), timeout=timeout)
        sock.settimeout(timeout)

    if wrap_tls:
        try:
            ctx = _create_ssl_context(verify=tls_verify)
            return ctx.wrap_socket(sock, server_hostname=clean_target)
        except Exception:
            try:
                sock.close()
            except OSError:
                pass
            raise
    return sock


@dataclass
class SimpleHttpResponse:
    status: int
    reason: str
    headers: dict[str, str]
    body: bytes
    url: str


def _read_chunked_body(sock: socket.socket, initial: bytes, max_bytes: int) -> bytes:
    buf = bytearray(initial)
    out = bytearray()

    def _ensure_line() -> bytes:
        while True:
            idx = buf.find(b"\r\n")
            if idx != -1:
                line = bytes(buf[:idx])
                del buf[: idx + 2]
                return line
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("EOF while reading chunked size")
            buf.extend(chunk)

    def _ensure_bytes(n: int) -> bytes:
        while len(buf) < n:
            chunk = sock.recv(max(4096, n - len(buf)))
            if not chunk:
                raise ConnectionError("EOF while reading chunked payload")
            buf.extend(chunk)
        data = bytes(buf[:n])
        del buf[:n]
        return data

    while True:
        size_line = _ensure_line().split(b";", 1)[0].strip()
        size = int(size_line, 16)
        if size < 0:
            raise ValueError("Invalid negative HTTP chunk length")
        if size == 0:
            break
        if len(out) + size > max_bytes:
            raise ValueError("HTTP response exceeded max_bytes")
        out.extend(_ensure_bytes(size))
        _ensure_bytes(2)  # CRLF
    return bytes(out)


def https_request_via_proxy(
    url: str,
    proxy_url: Optional[str] = None,
    *,
    bypass_csv: str = DEFAULT_PROXY_BYPASS,
    method: str = "GET",
    headers: Optional[Mapping[str, str]] = None,
    body: Optional[bytes] = None,
    timeout: float = 8.0,
    follow_redirects: bool = False,
    max_redirects: int = 5,
    max_bytes: int = 32 * 1024 * 1024,
    fallback_direct_on_error: bool = False,
) -> SimpleHttpResponse:
    """Zero-dependency HTTP/HTTPS request through HTTP/HTTPS/SOCKS5/SOCKS5h proxy."""
    current_url = url
    req_method = method.upper()
    req_headers = dict(headers or {})
    req_body = body

    for _ in range(max_redirects + 1):
        parsed = urlparse(current_url)
        scheme = (parsed.scheme or "https").lower()
        host = parsed.hostname or ""
        port = parsed.port or default_port_for_scheme(scheme)
        path_q = parsed.path or "/"
        if parsed.query:
            path_q += f"?{parsed.query}"

        use_proxy = proxy_url if (proxy_url and not should_bypass_proxy(current_url, bypass_csv)) else None
        is_plain_http_over_http_proxy = (
            scheme == "http"
            and use_proxy is not None
            and urlparse(use_proxy).scheme.lower() in ("http", "https")
        )

        if is_plain_http_over_http_proxy:
            p = urlparse(use_proxy or "")
            phost = p.hostname or ""
            pport = p.port or default_port_for_scheme(p.scheme)
            raw: Optional[socket.socket] = None
            try:
                raw = socket.create_connection((phost, pport), timeout=timeout)
                raw.settimeout(timeout)
                sock: socket.socket = (
                    _create_ssl_context().wrap_socket(raw, server_hostname=phost)
                    if p.scheme.lower() == "https"
                    else raw
                )
                req_target = current_url
            except OSError:
                if raw is not None:
                    try:
                        raw.close()
                    except OSError:
                        pass
                if not fallback_direct_on_error:
                    raise
                invalidate_system_proxy_cache()
                sock = socket.create_connection((host, port), timeout=timeout)
                is_plain_http_over_http_proxy = False
                req_target = path_q
        else:
            sock = dial_via_proxy(
                host,
                port,
                proxy_url=use_proxy,
                timeout=timeout,
                wrap_tls=(scheme == "https"),
                fallback_direct_on_error=fallback_direct_on_error,
            )
            req_target = path_q

        try:
            sock.settimeout(timeout)
            host_hdr = _format_host_header(host, port, parsed.port)
            hdrs = {
                "Host": host_hdr,
                "Connection": "close",
                "User-Agent": "Antigravity-ColabHub/1.0",
                **req_headers,
            }
            if is_plain_http_over_http_proxy and use_proxy:
                p = urlparse(use_proxy)
                if p.username or p.password:
                    tok = base64.b64encode(
                        f"{unquote(p.username or '')}:{unquote(p.password or '')}".encode("utf-8")
                    ).decode("ascii")
                    hdrs["Proxy-Authorization"] = f"Basic {tok}"
            if req_body is not None:
                hdrs["Content-Length"] = str(len(req_body))

            head = f"{req_method} {req_target} HTTP/1.1\r\n" + "".join(
                f"{k}: {v}\r\n" for k, v in hdrs.items()
            ) + "\r\n"
            sock.sendall(head.encode("latin-1"))
            if req_body:
                sock.sendall(req_body)

            # Skip any 1xx interim responses (100 Continue, 103 Early Hints)
            rest_buf = bytearray()
            for _interim in range(8):
                if b"\r\n\r\n" in rest_buf:
                    idx_hdr = rest_buf.find(b"\r\n\r\n")
                    header_bytes = bytes(rest_buf[:idx_hdr])
                    rest = bytes(rest_buf[idx_hdr + 4 :])
                    rest_buf.clear()
                else:
                    hb, r_tail = _read_http_header_block(sock)
                    if rest_buf:
                        combined = bytes(rest_buf) + hb + b"\r\n\r\n" + r_tail
                        idx_hdr = combined.find(b"\r\n\r\n")
                        header_bytes = combined[:idx_hdr]
                        rest = combined[idx_hdr + 4 :]
                        rest_buf.clear()
                    else:
                        header_bytes, rest = hb, r_tail
                lines = header_bytes.decode("latin-1", errors="replace").split("\r\n")
                status_parts = lines[0].split(" ", 2)
                status = int(status_parts[1]) if len(status_parts) >= 2 and status_parts[1].isdigit() else 0
                reason = status_parts[2] if len(status_parts) >= 3 else ""
                if 100 <= status < 200 and status != 101:
                    rest_buf.extend(rest)
                    continue
                break
            if status == 407 and is_plain_http_over_http_proxy:
                raise ProxyAuthRequiredError("HTTP 代理需要认证 (HTTP 407)", status_code=407)

            resp_headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    resp_headers[k.strip().lower()] = v.strip()

            if req_method == "HEAD" or status in (204, 304) or (100 <= status < 200):
                resp_body = b""
            elif "chunked" in resp_headers.get("transfer-encoding", "").lower():
                resp_body = _read_chunked_body(sock, rest, max_bytes=max_bytes)
            elif "content-length" in resp_headers and resp_headers["content-length"].isdigit():
                cl = int(resp_headers["content-length"])
                if cl > max_bytes:
                    raise ValueError("HTTP response Content-Length exceeded max_bytes")
                buf = bytearray(rest)
                while len(buf) < cl:
                    chunk = sock.recv(min(65536, cl - len(buf)))
                    if not chunk:
                        break
                    buf.extend(chunk)
                resp_body = bytes(buf[:cl])
            else:
                buf = bytearray(rest)
                while True:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    if len(buf) + len(chunk) > max_bytes:
                        raise ValueError("HTTP response exceeded max_bytes")
                    buf.extend(chunk)
                resp_body = bytes(buf)
        finally:
            try:
                sock.close()
            except OSError:
                pass

        if follow_redirects and status in (301, 302, 303, 307, 308) and "location" in resp_headers:
            next_url = urljoin(current_url, resp_headers["location"])
            prev_origin = (parsed.scheme, parsed.hostname, parsed.port)
            np = urlparse(next_url)
            next_origin = (np.scheme, np.hostname, np.port)
            if prev_origin != next_origin:
                req_headers = {
                    k: v for k, v in req_headers.items() if k.lower() not in CROSS_ORIGIN_STRIP_HEADERS
                }
            if status == 303 or (status in (301, 302) and req_method == "POST"):
                req_method = "GET"
                req_body = None
            current_url = next_url
            continue

        return SimpleHttpResponse(
            status=status,
            reason=reason,
            headers=resp_headers,
            body=resp_body,
            url=current_url,
        )

    raise RuntimeError("Too many HTTP redirects")


def probe_proxy_connectivity(
    proxy_url: Optional[str],
    *,
    verify_url: str = "https://colaboratory.googleapis.com/",
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Verify proxy connectivity & measure round-trip latency against Google Colab."""
    t0 = time.monotonic()
    norm = normalize_proxy_url(proxy_url or "") if proxy_url else ""
    if proxy_url and norm is None:
        return {"ok": False, "needs_auth": False, "latency_ms": 0, "error": "代理 URL 格式无效"}
    try:
        resp = https_request_via_proxy(
            verify_url,
            norm or None,
            method="HEAD",
            timeout=timeout,
            follow_redirects=False,
        )
        latency_ms = max(1, int((time.monotonic() - t0) * 1000))
        ok = 100 <= resp.status < 600
        return {
            "ok": ok,
            "verified": ok,
            "needs_auth": False,
            "status": resp.status,
            "latency_ms": latency_ms,
            "mode": "proxy" if norm else "direct",
            "error": None if ok else f"HTTP {resp.status}",
        }
    except ProxyAuthRequiredError as exc:
        return {
            "ok": False,
            "verified": False,
            "needs_auth": True,
            "latency_ms": max(1, int((time.monotonic() - t0) * 1000)),
            "mode": "proxy" if norm else "direct",
            "error": str(exc),
        }
    except Exception as exc:
        return {
            "ok": False,
            "verified": False,
            "needs_auth": False,
            "latency_ms": max(1, int((time.monotonic() - t0) * 1000)),
            "mode": "proxy" if norm else "direct",
            "error": str(exc),
        }


# ==================== Pure-Python RFC 6455 WebSocket Client ====================


MAX_WS_FRAME_BYTES = 16 * 1024 * 1024  # 16 MiB cap per WS message/frame


class SimpleWebSocket:
    """Minimal RFC 6455 client WebSocket over any proxied or direct TCP/TLS socket."""

    def __init__(self, sock: socket.socket, initial_buf: bytes = b"") -> None:
        self._sock = sock
        self._buf = bytearray(initial_buf)
        self._closed = False

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise ConnectionError("WebSocket closed unexpectedly")
            self._buf.extend(chunk)
        data = bytes(self._buf[:n])
        del self._buf[:n]
        return data

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._closed:
            raise ConnectionError("WebSocket already closed")
        mask_key = secrets.token_bytes(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self, timeout: float = 5.0) -> Optional[str]:
        self._sock.settimeout(timeout)
        fragments: list[bytes] = []
        total_len = 0
        while True:
            b1, b2 = self._read_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            if length > MAX_WS_FRAME_BYTES or (total_len + length) > MAX_WS_FRAME_BYTES:
                raise ValueError(f"WebSocket frame exceeded {MAX_WS_FRAME_BYTES} byte safety limit")
            mask = self._read_exact(4) if masked else b""
            payload = self._read_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))

            if opcode == 0x8:  # close
                self._closed = True
                return None
            if opcode == 0x9:  # ping -> pong
                try:
                    self._send_frame(0xA, payload)
                except OSError:
                    pass
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode in (0x1, 0x2, 0x0):
                fragments.append(payload)
                total_len += len(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")

    def close(self) -> None:
        if not self._closed:
            try:
                self._send_frame(0x8, b"")
            except Exception:
                pass
            self._closed = True
        try:
            self._sock.close()
        except OSError:
            pass


def open_rfc6455_websocket(
    ws_url: str,
    *,
    proxy_url: Optional[str] = None,
    fallback_proxies: Optional[list[str]] = None,
    bypass_csv: str = DEFAULT_PROXY_BYPASS,
    headers: Optional[Mapping[str, str]] = None,
    timeout: float = 6.0,
    fallback_direct_on_error: bool = False,
) -> SimpleWebSocket:
    """Open an RFC 6455 WebSocket directly or through HTTP/HTTPS/SOCKS5/SOCKS5h proxy pool."""
    parsed = urlparse(ws_url)
    scheme = (parsed.scheme or "wss").lower()
    host = parsed.hostname or ""
    port = parsed.port or default_port_for_scheme(scheme)
    path_q = parsed.path or "/"
    if parsed.query:
        path_q += f"?{parsed.query}"

    use_proxy = proxy_url if (proxy_url and not should_bypass_proxy(ws_url, bypass_csv)) else None
    sock = dial_via_proxy(
        host,
        port,
        proxy_url=use_proxy,
        fallback_proxies=fallback_proxies if use_proxy else None,
        timeout=timeout,
        wrap_tls=(scheme == "wss"),
        fallback_direct_on_error=fallback_direct_on_error,
    )
    try:
        sock.settimeout(timeout)
        ws_key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        host_hdr = _format_host_header(host, port, parsed.port)
        req_headers = {
            "Host": host_hdr,
            "Upgrade": "websocket",
            "Connection": "Upgrade",
            "Sec-WebSocket-Key": ws_key,
            "Sec-WebSocket-Version": "13",
            "User-Agent": "Antigravity-ColabHub/1.0",
            **dict(headers or {}),
        }
        req = f"GET {path_q} HTTP/1.1\r\n" + "".join(
            f"{k}: {v}\r\n" for k, v in req_headers.items()
        ) + "\r\n"
        sock.sendall(req.encode("latin-1"))

        header_bytes, rest = _read_http_header_block(sock)
        lines = header_bytes.decode("latin-1", errors="replace").split("\r\n")
        if not re.match(r"^HTTP/\d\.\d\s+101(?:\s|$)", lines[0]):
            raise ConnectionError(f"WebSocket upgrade rejected: {lines[0]}")
        resp_hdrs: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                resp_hdrs[k.strip().lower()] = v.strip()
        if resp_hdrs.get("sec-websocket-accept") != expected_accept:
            raise ConnectionError("Invalid Sec-WebSocket-Accept header")
        return SimpleWebSocket(sock, rest)
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


# ==================== Authenticated Loopback HTTP CONNECT Relay ====================


def _pump_half_duplex(src: socket.socket, dst: socket.socket) -> None:
    """Copy bytes from src to dst until EOF; works cleanly for both raw TCP and ssl.SSLSocket."""
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _ssl_pending(sock: socket.socket) -> int:
    if isinstance(sock, ssl.SSLSocket):
        try:
            return int(sock.pending())
        except Exception:
            return 0
    return 0


def _pipe_sockets_ssl_safe(a: socket.socket, b: socket.socket) -> None:
    """Single-threaded non-blocking bidirectional pipe safe for ssl.SSLSocket.

    OpenSSL SSL* objects are not thread-safe for concurrent SSL_read/SSL_write from
    two threads, so whenever either side is an ssl.SSLSocket we multiplex both
    directions on a single thread while honoring SSLSocket.pending(), SSLWantReadError,
    SSLWantWriteError, partial writes, and backpressure.
    """
    max_buf = 262144
    buf_a_to_b = bytearray()
    buf_b_to_a = bytearray()
    eof_a = False
    eof_b = False
    shutdown_a_sent = False
    shutdown_b_sent = False
    a_want_r = a_want_w = False
    b_want_r = b_want_w = False

    sel = selectors.DefaultSelector()
    try:
        a.setblocking(False)
        b.setblocking(False)
        while True:
            made_progress = False

            # 1. Flush pending writes first
            if buf_a_to_b:
                try:
                    n = b.send(memoryview(buf_a_to_b)[:32768])
                    if n > 0:
                        del buf_a_to_b[:n]
                        b_want_r = b_want_w = False
                        made_progress = True
                except ssl.SSLWantWriteError:
                    b_want_w = True
                except ssl.SSLWantReadError:
                    b_want_r = True
                except BlockingIOError:
                    b_want_w = True
                except OSError:
                    break

            if buf_b_to_a:
                try:
                    n = a.send(memoryview(buf_b_to_a)[:32768])
                    if n > 0:
                        del buf_b_to_a[:n]
                        a_want_r = a_want_w = False
                        made_progress = True
                except ssl.SSLWantWriteError:
                    a_want_w = True
                except ssl.SSLWantReadError:
                    a_want_r = True
                except BlockingIOError:
                    a_want_w = True
                except OSError:
                    break

            # Propagate half-close cleanly to plain TCP peers once drained
            if eof_a and not buf_a_to_b and not shutdown_b_sent and not isinstance(b, ssl.SSLSocket):
                shutdown_b_sent = True
                try:
                    b.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
            if eof_b and not buf_b_to_a and not shutdown_a_sent and not isinstance(a, ssl.SSLSocket):
                shutdown_a_sent = True
                try:
                    a.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

            if eof_a and eof_b and not buf_a_to_b and not buf_b_to_a:
                break

            # 2. Read from a (if buffer has room and not EOF)
            if not eof_a and len(buf_a_to_b) < max_buf:
                try:
                    data = a.recv(32768)
                    if not data:
                        eof_a = True
                        made_progress = True
                    else:
                        buf_a_to_b.extend(data)
                        a_want_r = a_want_w = False
                        made_progress = True
                except ssl.SSLWantReadError:
                    a_want_r = True
                except ssl.SSLWantWriteError:
                    a_want_w = True
                except BlockingIOError:
                    a_want_r = True
                except OSError:
                    eof_a = True
                    made_progress = True

            # 3. Read from b (if buffer has room and not EOF)
            if not eof_b and len(buf_b_to_a) < max_buf:
                try:
                    data = b.recv(32768)
                    if not data:
                        eof_b = True
                        made_progress = True
                    else:
                        buf_b_to_a.extend(data)
                        b_want_r = b_want_w = False
                        made_progress = True
                except ssl.SSLWantReadError:
                    b_want_r = True
                except ssl.SSLWantWriteError:
                    b_want_w = True
                except BlockingIOError:
                    b_want_r = True
                except OSError:
                    eof_b = True
                    made_progress = True

            if (
                made_progress
                or (not eof_a and len(buf_a_to_b) < max_buf and _ssl_pending(a) > 0)
                or (not eof_b and len(buf_b_to_a) < max_buf and _ssl_pending(b) > 0)
            ):
                continue

            events_a = 0
            if (not eof_a and len(buf_a_to_b) < max_buf) or a_want_r:
                events_a |= selectors.EVENT_READ
            if (buf_b_to_a and not a_want_r) or a_want_w:
                events_a |= selectors.EVENT_WRITE

            events_b = 0
            if (not eof_b and len(buf_b_to_a) < max_buf) or b_want_r:
                events_b |= selectors.EVENT_READ
            if (buf_a_to_b and not b_want_r) or b_want_w:
                events_b |= selectors.EVENT_WRITE

            if not events_a and not events_b:
                break

            for sock_obj, ev_mask in ((a, events_a), (b, events_b)):
                try:
                    existing = sel.get_key(sock_obj)
                except KeyError:
                    existing = None
                if ev_mask:
                    if existing is None:
                        sel.register(sock_obj, ev_mask)
                    elif existing.events != ev_mask:
                        sel.modify(sock_obj, ev_mask)
                elif existing is not None:
                    sel.unregister(sock_obj)

            # Short drain timeout when one side already hit EOF (e.g. client closed over SSLSocket)
            sel_timeout = 2.0 if (eof_a or eof_b) else 30.0
            try:
                ready = sel.select(timeout=sel_timeout)
            except (OSError, ValueError):
                break
            if not ready:
                if eof_a or eof_b:
                    break
            else:
                for key, mask in ready:
                    if key.fileobj is a:
                        if mask & selectors.EVENT_READ:
                            a_want_r = False
                        if mask & selectors.EVENT_WRITE:
                            a_want_w = False
                    elif key.fileobj is b:
                        if mask & selectors.EVENT_READ:
                            b_want_r = False
                        if mask & selectors.EVENT_WRITE:
                            b_want_w = False
    finally:
        try:
            sel.close()
        except Exception:
            pass
        for s in (a, b):
            try:
                s.close()
            except OSError:
                pass


def _relay_fixed_body(
    src: socket.socket, dst: socket.socket, initial: bytes, length: int
) -> None:
    """Relay an exact Content-Length byte count from src to dst."""
    remaining = max(0, int(length))
    if remaining <= 0:
        return
    if initial:
        take = initial[:remaining]
        dst.sendall(take)
        remaining -= len(take)
    while remaining > 0:
        chunk = src.recv(min(65536, remaining))
        if not chunk:
            break
        dst.sendall(chunk)
        remaining -= len(chunk)


def _relay_chunked_body(
    src: socket.socket, dst: socket.socket, initial: bytes
) -> None:
    """Relay a single HTTP/1.1 Transfer-Encoding: chunked message from src to dst and stop at the 0-chunk."""
    buf = bytearray(initial)

    def _read_line() -> Optional[bytes]:
        while True:
            idx = buf.find(b"\r\n")
            if idx != -1:
                line = bytes(buf[: idx + 2])
                del buf[: idx + 2]
                return line
            if len(buf) > 65536:
                raise ValueError("HTTP chunk line exceeded limit")
            data = src.recv(65536)
            if not data:
                return None
            buf.extend(data)

    while True:
        size_line = _read_line()
        if size_line is None:
            if buf:
                dst.sendall(bytes(buf))
            return
        dst.sendall(size_line)
        size_token = size_line.split(b";", 1)[0].strip()
        try:
            chunk_size = int(size_token, 16)
        except ValueError as exc:
            raise ValueError(f"Invalid HTTP chunk size: {size_token!r}") from exc
        if chunk_size < 0:
            raise ValueError(f"Negative HTTP chunk size: {chunk_size}")
        if chunk_size == 0:
            while True:
                tline = _read_line()
                if tline is None:
                    return
                dst.sendall(tline)
                if tline == b"\r\n":
                    return
        need = chunk_size + 2
        while need > 0:
            if buf:
                take = min(len(buf), need)
                dst.sendall(memoryview(buf)[:take])
                del buf[:take]
                need -= take
            else:
                data = src.recv(min(65536, need))
                if not data:
                    return
                dst.sendall(data)
                need -= len(data)


def _read_http_header_block_from_buf(
    sock: socket.socket, buf: bytearray, max_bytes: int = 65536
) -> bytes:
    """Read the next HTTP header block using a persistent read buffer (modifies buf in place)."""
    while True:
        idx = buf.find(b"\r\n\r\n")
        if idx != -1:
            hdr = bytes(buf[:idx])
            del buf[: idx + 4]
            return hdr
        if len(buf) >= max_bytes:
            raise ValueError("HTTP header block exceeded limit")
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("Unexpected EOF before end of HTTP headers")
        buf.extend(chunk)


def _pipe_sockets(a: socket.socket, b: socket.socket) -> None:
    """Bidirectional byte pipe: single-threaded SSL-safe multiplexer when TLS is involved,
    two-thread blocking half-duplex pump for plain TCP sockets."""
    if isinstance(a, ssl.SSLSocket) or isinstance(b, ssl.SSLSocket):
        _pipe_sockets_ssl_safe(a, b)
        return
    try:
        a.settimeout(None)
        b.settimeout(None)
        t_ab = threading.Thread(target=_pump_half_duplex, args=(a, b), daemon=True)
        t_ba = threading.Thread(target=_pump_half_duplex, args=(b, a), daemon=True)
        t_ab.start()
        t_ba.start()
        t_ab.join()
        t_ba.join()
    finally:
        for s in (a, b):
            try:
                s.close()
            except OSError:
                pass


class LoopbackProxyRelay:
    """Always-on authenticated loopback HTTP CONNECT bridge to the live effective proxy.

    Resolves the active proxy route on every connection (powertools > env > self > system > direct),
    so toggling Powertools, changing macOS system proxy, or saving ColabHub settings takes effect
    immediately on the very next HTTP or WebSocket connection with zero restart and zero PySocks.
    """

    def __init__(
        self,
        config_getter: Callable[[], Mapping[str, Any]],
        *,
        resolver: Optional[Callable[[Mapping[str, Any]], dict[str, Any]]] = None,
        proxy_tls_verify: bool = True,
    ) -> None:
        self._config_getter = config_getter
        self._resolver = resolver or resolve_effective_proxy
        self._proxy_tls_verify = proxy_tls_verify
        self._secret = secrets.token_hex(16)
        self._expected_auth = base64.b64encode(
            f"{RELAY_USERNAME}:{self._secret}".encode("ascii")
        ).decode("ascii")
        self._lock = threading.Lock()
        self._server_sock: Optional[socket.socket] = None
        self._port: int = 0
        self._running = False

    def ensure_started(self) -> str:
        with self._lock:
            if self._running and self._port > 0:
                return self.relay_url
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", 0))
            srv.listen(64)
            self._port = int(srv.getsockname()[1])
            self._server_sock = srv
            self._running = True
            threading.Thread(
                target=self._accept_loop, args=(srv,), name="colabhub-proxy-relay", daemon=True
            ).start()
            return self.relay_url

    @property
    def relay_url(self) -> str:
        return f"http://{RELAY_USERNAME}:{self._secret}@127.0.0.1:{self._port}"

    def stop(self) -> None:
        with self._lock:
            self._running = False
            if self._server_sock is not None:
                try:
                    self._server_sock.close()
                except OSError:
                    pass
                self._server_sock = None
            self._port = 0

    def _accept_loop(self, srv: socket.socket) -> None:
        while self._running:
            try:
                client, _addr = srv.accept()
            except OSError:
                break
            threading.Thread(
                target=self._handle_client, args=(client,), daemon=True
            ).start()

    def _check_auth(self, headers: dict[str, str]) -> bool:
        raw = headers.get("proxy-authorization", "")
        if not raw.lower().startswith("basic "):
            return False
        return secrets.compare_digest(raw[6:].strip(), self._expected_auth)

    def _handle_client(self, client: socket.socket) -> None:
        upstream: Optional[socket.socket] = None
        response_started = False
        try:
            client.settimeout(15.0)
            header_bytes, rest = _read_http_header_block(client)
            lines = header_bytes.decode("latin-1", errors="replace").split("\r\n")
            if not lines:
                return
            parts = lines[0].split(" ")
            if len(parts) < 3:
                return
            method, target, _proto = parts[0].upper(), parts[1], parts[2]
            hdrs: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    hdrs[k.strip().lower()] = v.strip()

            if not self._check_auth(hdrs):
                response_started = True
                client.sendall(
                    b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                    b"Proxy-Authenticate: Basic realm=\"colabhub\"\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                return

            eff = self._resolver(self._config_getter())
            eff_proxy = eff["proxy_url"] or None
            eff_fallbacks = list(eff.get("fallback_proxies") or [])
            bypass = eff["bypass"]
            fallback_direct = eff["mode"] in ("system", "auto_local")

            if method == "CONNECT":
                if target.startswith("["):
                    m = re.match(r"^\[([^\]]+)\]:(\d+)$", target)
                    thost, tport = (m.group(1), int(m.group(2))) if m else (target, 443)
                elif ":" in target:
                    thost, p_str = target.rsplit(":", 1)
                    tport = int(p_str)
                else:
                    thost, tport = target, 443

                url_host = f"[{thost}]" if ":" in thost else thost
                use_proxy = (
                    None
                    if should_bypass_proxy(f"https://{url_host}:{tport}", bypass)
                    else eff_proxy
                )
                upstream_extra = bytearray()
                upstream = dial_via_proxy(
                    thost,
                    tport,
                    proxy_url=use_proxy,
                    fallback_proxies=eff_fallbacks if use_proxy else None,
                    timeout=12.0,
                    proxy_tls_verify=self._proxy_tls_verify,
                    fallback_direct_on_error=fallback_direct,
                    extra_out=upstream_extra,
                )
                response_started = True
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if upstream_extra:
                    client.sendall(bytes(upstream_extra))
                if rest:
                    upstream.sendall(rest)
                _pipe_sockets(client, upstream)
                upstream = None
                return

            # Plain HTTP request forwarding (supports failover pool + forces Connection: close to prevent auth leak)
            parsed = urlparse(target)
            thost = parsed.hostname or ""
            tport = parsed.port or 80
            path_q = parsed.path or "/"
            if parsed.query:
                path_q += f"?{parsed.query}"
            use_proxy = None if should_bypass_proxy(target, bypass) else eff_proxy
            is_http_upstream = False
            active_http_proxy: Optional[str] = None

            if use_proxy:
                all_cands = order_proxy_candidates(use_proxy, eff_fallbacks)
                last_err: Optional[Exception] = None
                for idx_c, cand_u in enumerate(all_cands):
                    p = urlparse(cand_u)
                    c_scheme = (p.scheme or "http").lower()
                    if c_scheme in ("http", "https"):
                        phost = p.hostname or ""
                        pport = p.port or default_port_for_scheme(c_scheme)
                        raw_up: Optional[socket.socket] = None
                        try:
                            raw_up = socket.create_connection((phost, pport), timeout=12.0)
                            raw_up.settimeout(12.0)
                            if c_scheme == "https":
                                ctx = _create_ssl_context(verify=self._proxy_tls_verify)
                                upstream = ctx.wrap_socket(raw_up, server_hostname=phost)
                            else:
                                upstream = raw_up
                            is_http_upstream = True
                            active_http_proxy = cand_u
                            mark_proxy_healthy(cand_u)
                            break
                        except OSError as exc:
                            last_err = exc
                            if raw_up is not None:
                                try:
                                    raw_up.close()
                                except OSError:
                                    pass
                            if idx_c + 1 < len(all_cands) or len(all_cands) > 1:
                                mark_proxy_unhealthy(cand_u)
                            continue
                    else:
                        try:
                            upstream = dial_via_proxy(
                                thost,
                                tport,
                                proxy_url=cand_u,
                                fallback_proxies=None,
                                timeout=12.0,
                                proxy_tls_verify=self._proxy_tls_verify,
                                fallback_direct_on_error=False,
                            )
                            is_http_upstream = False
                            active_http_proxy = None
                            mark_proxy_healthy(cand_u)
                            break
                        except Exception as exc:
                            last_err = exc
                            if idx_c + 1 < len(all_cands) or len(all_cands) > 1:
                                mark_proxy_unhealthy(cand_u)
                            continue

                if upstream is None:
                    if not fallback_direct:
                        raise last_err or ConnectionError("All upstream proxies failed")
                    invalidate_system_proxy_cache()
                    is_http_upstream = False
                    active_http_proxy = None
                    upstream = socket.create_connection((thost, tport), timeout=12.0)
                    upstream.settimeout(12.0)
            else:
                upstream = socket.create_connection((thost, tport), timeout=12.0)
                upstream.settimeout(12.0)

            req_target = target if is_http_upstream else path_q
            out_lines = [f"{method} {req_target} HTTP/1.1"]
            for line in lines[1:]:
                low_k = line.split(":", 1)[0].strip().lower()
                if low_k in ("proxy-authorization", "proxy-connection", "connection", "keep-alive"):
                    continue
                out_lines.append(line)
            out_lines.append("Connection: close")
            if is_http_upstream and active_http_proxy:
                p = urlparse(active_http_proxy)
                if p.username or p.password:
                    tok = base64.b64encode(
                        f"{unquote(p.username or '')}:{unquote(p.password or '')}".encode("utf-8")
                    ).decode("ascii")
                    out_lines.append(f"Proxy-Authorization: Basic {tok}")

            upstream.settimeout(60.0)
            client.settimeout(30.0)
            upstream.sendall(("\r\n".join(out_lines) + "\r\n\r\n").encode("latin-1"))

            # Relay ONLY the single request's body (never forward a pipelined/pooled 2nd request).
            req_te = hdrs.get("transfer-encoding", "").lower()
            req_cl_raw = hdrs.get("content-length", "").strip()
            if "chunked" in req_te:
                _relay_chunked_body(client, upstream, rest)
            elif req_cl_raw.isdigit() and int(req_cl_raw) > 0:
                _relay_fixed_body(client, upstream, rest, int(req_cl_raw))

            # Read upstream HTTP response headers, inject Connection: close, relay one response body,
            # and close client so keep-alive pools can NEVER reuse this socket and leak relay auth.
            resp_buf = bytearray()
            while True:
                resp_hdr_bytes = _read_http_header_block_from_buf(upstream, resp_buf)
                resp_lines = resp_hdr_bytes.decode("latin-1", errors="replace").split("\r\n")
                if not resp_lines or not resp_lines[0]:
                    raise ConnectionError("Empty HTTP status line from upstream")
                status_line = resp_lines[0]
                m_st = re.match(r"^HTTP/\d\.\d\s+(\d{3})(?:\s|$)", status_line)
                status_code = int(m_st.group(1)) if m_st else 0

                # Forward 1xx interim responses (except 101) and continue waiting for final response
                if 100 <= status_code < 200 and status_code != 101:
                    response_started = True
                    client.sendall(resp_hdr_bytes + b"\r\n\r\n")
                    continue

                out_resp_lines = [status_line]
                resp_chunked = False
                resp_cl: Optional[int] = None
                for rline in resp_lines[1:]:
                    if not rline:
                        continue
                    low_k = rline.split(":", 1)[0].strip().lower()
                    if low_k in ("connection", "proxy-connection", "keep-alive"):
                        continue
                    if low_k == "transfer-encoding":
                        if "chunked" in rline.split(":", 1)[1].lower():
                            resp_chunked = True
                    elif low_k == "content-length":
                        v_cl = rline.split(":", 1)[1].strip()
                        if v_cl.isdigit():
                            parsed_cl = int(v_cl)
                            if resp_cl is not None and resp_cl != parsed_cl:
                                raise ValueError("Conflicting upstream Content-Length headers")
                            resp_cl = parsed_cl
                    out_resp_lines.append(rline)
                out_resp_lines.append("Connection: close")

                response_started = True
                client.sendall(("\r\n".join(out_resp_lines) + "\r\n\r\n").encode("latin-1"))

                if method == "HEAD" or status_code in (204, 304) or (100 <= status_code < 200):
                    break
                if resp_chunked:
                    _relay_chunked_body(upstream, client, bytes(resp_buf))
                elif resp_cl is not None:
                    _relay_fixed_body(upstream, client, bytes(resp_buf), resp_cl)
                else:
                    if resp_buf:
                        client.sendall(bytes(resp_buf))
                    while True:
                        chunk = upstream.recv(65536)
                        if not chunk:
                            break
                        client.sendall(chunk)
                break
        except Exception as exc:
            logger.debug("Loopback proxy relay connection error: %s", exc)
            if not response_started:
                try:
                    client.sendall(
                        b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                except OSError:
                    pass
        finally:
            if upstream is not None:
                try:
                    upstream.close()
                except OSError:
                    pass
            try:
                client.close()
            except OSError:
                pass


_relay_lock = threading.Lock()
_global_relay: Optional[LoopbackProxyRelay] = None


def _default_config_getter() -> dict[str, Any]:
    try:
        from settings import collect_proxy_config, load_settings

        return collect_proxy_config(load_settings())
    except Exception:
        return {}


def get_proxy_relay() -> LoopbackProxyRelay:
    global _global_relay
    with _relay_lock:
        if _global_relay is None:
            _global_relay = LoopbackProxyRelay(_default_config_getter)
        return _global_relay


def get_requests_proxies(config: Optional[Mapping[str, Any]] = None) -> dict[str, str]:
    """Return a requests-compatible proxies dict routed through our live loopback relay."""
    relay_url = get_proxy_relay().ensure_started()
    return {"http": relay_url, "https": relay_url}


def build_child_proxy_env(base_env: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """Build a child-process env restoring original Tier-2 external proxy vars instead of our ephemeral loopback relay."""
    env = dict(os.environ if base_env is None else base_env)
    for k in (*PROXY_ENV_KEYS, "NO_PROXY", "no_proxy"):
        cur = env.get(k, "")
        if _is_own_relay_url(cur):
            env.pop(k, None)
        if k in _INITIAL_ENV and not _is_own_relay_url(_INITIAL_ENV[k]):
            env[k] = _INITIAL_ENV[k]
        elif k in ("NO_PROXY", "no_proxy") and k not in _INITIAL_ENV:
            env.pop(k, None)
    return env


def sync_process_proxy_env(config: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """Always route process proxy env through our dynamic loopback relay (zero restart, zero PySocks)."""
    cfg = dict(config) if config is not None else _default_config_getter()
    eff = resolve_effective_proxy(cfg)
    relay_url = get_proxy_relay().ensure_started()
    os.environ["HTTPS_PROXY"] = relay_url
    os.environ["https_proxy"] = relay_url
    os.environ["HTTP_PROXY"] = relay_url
    os.environ["http_proxy"] = relay_url
    # Keep only loopback in NO_PROXY so all external hosts hit our dynamic relay (which enforces full bypass rules)
    os.environ["NO_PROXY"] = DEFAULT_PROXY_BYPASS
    os.environ["no_proxy"] = DEFAULT_PROXY_BYPASS
    # Clear ALL_PROXY/all_proxy so requests/urllib3 never tries to load PySocks directly
    os.environ.pop("ALL_PROXY", None)
    os.environ.pop("all_proxy", None)
    return eff
