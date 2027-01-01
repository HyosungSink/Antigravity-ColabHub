"""Cross-platform zero-dependency local proxy detector (macOS scutil, Windows Registry, Linux gsettings, WSL & port scan)."""

from __future__ import annotations

import ipaddress
import os
import platform as py_platform
import re
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from urllib.parse import urlparse

from proxy_tunnel import (
    PROXY_ENV_KEYS,
    default_port_for_scheme,
    mask_proxy_url,
    normalize_proxy_url,
    probe_proxy_connectivity,
)

DEFAULT_VERIFY_URL = "https://colaboratory.googleapis.com/"
COMMON_PROXY_PORTS = (7897, 7890, 10808, 10809, 1080, 20171)
SOURCE_RANK = {"system": 0, "env": 1, "port": 2}
WIN_INET_KEY = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings"


def is_wsl_environment(
    *, platform: Optional[str] = None, env: Optional[Mapping[str, str]] = None
) -> bool:
    plat = platform or sys.platform
    if not plat.startswith("linux"):
        return False
    use_env = os.environ if env is None else env
    if use_env.get("WSL_DISTRO_NAME") or use_env.get("WSL_INTEROP"):
        return True
    try:
        return "microsoft" in py_platform.release().lower()
    except Exception:
        return False


def _format_host(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def _canonical_host(host: str) -> str:
    return "127.0.0.1" if host == "localhost" else host


def _dedup_key(cand: Mapping[str, Any]) -> str:
    proto = "socks5" if cand["protocol"] == "socks5h" else cand["protocol"]
    return f"{proto}://{_format_host(_canonical_host(cand['host']))}:{cand['port']}"


def _host_port_key(cand: Mapping[str, Any]) -> str:
    return f"{_canonical_host(cand['host'])}:{cand['port']}"


def sanitize_proxy_candidate(
    raw: str, *, default_protocol: str = "", allow_socks_alias: bool = False
) -> Optional[dict[str, Any]]:
    if not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val or len(val) > 512 or re.search(r"[\x00-\x1f\x7f\s]", val):
        return None
    if "://" in val:
        if allow_socks_alias and val.lower().startswith("socks://"):
            val = "socks5://" + val[8:]
    else:
        if not default_protocol or "?" in val or "#" in val:
            return None
        val = f"{default_protocol}//{val}"

    try:
        parsed = urlparse(val)
    except ValueError:
        return None
    if (parsed.path and parsed.path != "/") or parsed.query or parsed.fragment:
        return None
    host = (parsed.hostname or "").strip("[]").lower()
    if not host or host in ("0.0.0.0", "::"):
        return None
    try:
        port = parsed.port or default_port_for_scheme(parsed.scheme)
    except ValueError:
        return None
    if port < 1 or port > 65535:
        return None
    scheme = parsed.scheme.lower()
    auth = ""
    if parsed.username is not None or parsed.password is not None:
        user = parsed.username or ""
        pwd = parsed.password or ""
        auth = f"{user}:{pwd}@" if pwd else f"{user}@"
    url = f"{scheme}://{auth}{_format_host(host)}:{port}"
    if not normalize_proxy_url(url):
        return None
    return {
        "url": url,
        "display_url": mask_proxy_url(url),
        "protocol": scheme,
        "host": host,
        "port": port,
    }


def _build_host_port_candidate(
    raw_host: Any, raw_port: Any, default_proto: str, source: str
) -> Optional[dict[str, Any]]:
    host_str = str(raw_host or "").strip()
    try:
        port_num = int(raw_port)
    except (TypeError, ValueError):
        return None
    if not host_str or port_num < 1 or port_num > 65535:
        return None
    if "://" in host_str:
        try:
            p = urlparse(host_str)
            clean_h = (p.hostname or "").strip("[]")
            port_use = p.port or port_num
            cand_in = f"{p.scheme}://{_format_host(clean_h)}:{port_use}"
        except ValueError:
            return None
    else:
        clean = host_str.strip("[]")
        try:
            is_v6 = isinstance(ipaddress.ip_address(clean), ipaddress.IPv6Address)
        except ValueError:
            is_v6 = False
        cand_in = f"{default_proto}//{f'[{clean}]' if is_v6 else host_str}:{port_num}"
    cand = sanitize_proxy_candidate(cand_in, allow_socks_alias=True)
    return {**cand, "source": source} if cand else None


def _dedupe_candidates(items: list[Optional[dict[str, Any]]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for item in items:
        if not item:
            continue
        k = _dedup_key(item)
        if k not in seen:
            seen.add(k)
            out.append(item)
    return out


def parse_mac_scutil_proxy(output: str = "") -> list[dict[str, Any]]:
    mapping: dict[str, str] = {}
    depth = 0
    for line in str(output or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        leading_close = 0
        for ch in stripped:
            if ch == "}":
                leading_close += 1
            else:
                break
        if leading_close:
            depth = max(0, depth - leading_close)
        if depth <= 1:
            m = re.match(r"^[ \t]*([A-Za-z][A-Za-z0-9_]*)[ \t]*:[ \t]*(.+?)[ \t]*$", line)
            if m and not m.group(2).startswith("<"):
                mapping[m.group(1)] = m.group(2)
        rest = stripped[leading_close:]
        depth = max(0, depth + rest.count("{") - rest.count("}"))
    return _dedupe_candidates(
        [
            _build_host_port_candidate(mapping.get("HTTPSProxy"), mapping.get("HTTPSPort"), "http:", "system")
            if mapping.get("HTTPSEnable") == "1"
            else None,
            _build_host_port_candidate(mapping.get("HTTPProxy"), mapping.get("HTTPPort"), "http:", "system")
            if mapping.get("HTTPEnable") == "1"
            else None,
            _build_host_port_candidate(mapping.get("SOCKSProxy"), mapping.get("SOCKSPort"), "socks5:", "system")
            if mapping.get("SOCKSEnable") == "1"
            else None,
        ]
    )


def parse_windows_reg_proxy(output: str = "") -> list[dict[str, Any]]:
    text = str(output or "")
    m_en = re.search(r"^[ \t]+ProxyEnable[ \t]+REG_\w+[ \t]+([^\r\n]+?)[ \t]*$", text, flags=re.I | re.M)
    if not m_en:
        return []
    raw_en = m_en.group(1).strip()
    try:
        enabled = int(raw_en, 16) if raw_en.lower().startswith("0x") else int(raw_en, 10)
    except ValueError:
        return []
    if enabled != 1:
        return []

    m_srv = re.search(r"^[ \t]+ProxyServer[ \t]+REG_\w+[ \t]+([^\r\n]+?)[ \t]*$", text, flags=re.I | re.M)
    server = m_srv.group(1).strip() if m_srv else ""
    if not server:
        return []
    if "=" not in server:
        item = sanitize_proxy_candidate(server, default_protocol="http:", allow_socks_alias=True)
        return [{**item, "source": "system"}] if item else []

    buckets: dict[str, list[dict[str, Any]]] = {"https": [], "http": [], "socks": []}
    for part in server.split(";"):
        m = re.match(r"^([a-z0-9]+)\s*=\s*(.+)$", part.strip(), flags=re.I)
        if not m:
            continue
        scheme = m.group(1).lower()
        bucket = scheme if scheme in ("https", "http") else ("socks" if re.match(r"^socks(?:5h?)?$", scheme) else "")
        if not bucket:
            continue
        dproto = ("socks5h:" if scheme == "socks5h" else "socks5:") if bucket == "socks" else "http:"
        item = sanitize_proxy_candidate(m.group(2).strip(), default_protocol=dproto, allow_socks_alias=True)
        if item:
            buckets[bucket].append({**item, "source": "system"})
    return _dedupe_candidates([*buckets["https"], *buckets["http"], *buckets["socks"]])


def _unquote_gvariant(raw: Any) -> str:
    s = str(raw or "").strip()
    if (s.startswith("'") and s.endswith("'")) or (s.startswith('"') and s.endswith('"')):
        return s[1:-1].strip()
    return s


def parse_gsettings_proxy(values: Mapping[str, Any]) -> list[dict[str, Any]]:
    if _unquote_gvariant(values.get("mode")).lower() != "manual":
        return []
    specs = (
        (values.get("https_host"), values.get("https_port"), "http:"),
        (values.get("http_host"), values.get("http_port"), "http:"),
        (values.get("socks_host"), values.get("socks_port"), "socks5:"),
    )
    out: list[Optional[dict[str, Any]]] = []
    for rh, rp, proto in specs:
        host = _unquote_gvariant(rh)
        pstr = re.sub(r"^(?:u?int(?:16|32|64))\s+", "", _unquote_gvariant(rp), flags=re.I).strip()
        port = int(pstr) if re.fullmatch(r"\d{1,5}", pstr) else 0
        out.append(_build_host_port_candidate(host, port, proto, "system") if host and 1 <= port <= 65535 else None)
    return _dedupe_candidates(out)


def read_env_proxy_candidates(env: Optional[Mapping[str, str]] = None) -> list[dict[str, Any]]:
    from proxy_tunnel import _INITIAL_ENV, _is_own_relay_url

    use_env = _INITIAL_ENV if env is None else env
    out: list[Optional[dict[str, Any]]] = []
    for key in PROXY_ENV_KEYS:
        raw = use_env.get(key)
        if not isinstance(raw, str) or not raw.strip() or _is_own_relay_url(raw):
            continue
        item = sanitize_proxy_candidate(raw)
        if item:
            out.append({**item, "source": "env"})
    return _dedupe_candidates(out)


def read_wsl_host_ip() -> str:
    try:
        for line in Path("/proc/net/route").read_text(encoding="utf-8").splitlines()[1:]:
            cols = line.strip().split()
            if len(cols) >= 4 and cols[1] == "00000000" and re.fullmatch(r"[0-9a-fA-F]{8}", cols[2]) and cols[2] != "00000000":
                flags = int(cols[3], 16)
                if flags & 0x2:
                    ip = ".".join(str(int(cols[2][i : i + 2], 16)) for i in (6, 4, 2, 0))
                    if not ip.startswith("127.") and ip != "0.0.0.0":
                        return ip
    except OSError:
        pass
    try:
        for line in Path("/etc/resolv.conf").read_text(encoding="utf-8").splitlines():
            m = re.match(r"^nameserver\s+(\d{1,3}(?:\.\d{1,3}){3})$", line.split("#", 1)[0].strip())
            if m and not m.group(1).startswith("127.") and m.group(1) != "0.0.0.0":
                return m.group(1)
    except OSError:
        pass
    return ""


def _exec_quiet(cmd: list[str], timeout_sec: float = 1.5) -> str:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=max(0.2, timeout_sec),
            check=False,
        )
        return proc.stdout or ""
    except Exception:
        return ""


def parse_mac_tun_routes(stdout: str) -> dict[str, Any]:
    """Detect active macOS TUN/VPN global takeover routes (e.g. Clash/Mihomo/Surge utun + 198.18.x.x).

    Ignores interface-scoped (`IFSCOPE`, flag 'I') split-VPN routes (Tailscale/WireGuard) unless
    they carry a 198.18.x.x Fake-IP gateway, so split-VPN users can still use `auto_local` no-TUN.
    """
    takeover_dests = {"default", "0.0.0.0/0", "0/1", "128.0/1", "128.0.0.0/1", "1", "2/7", "4/6", "8/5", "16/4", "32/3", "64/2"}
    for raw in (stdout or "").splitlines():
        parts = raw.split()
        if len(parts) < 4:
            continue
        dest, gw, flags, netif = parts[0].strip(), parts[1].strip(), parts[2].strip(), parts[3].strip()
        if not re.match(r"^(utun|tun|wg|feth|ppp)\d+$", netif, flags=re.I):
            continue
        # Interface-scoped routes ('I' flag) only apply to traffic bound to that specific interface
        if "I" in flags and not gw.startswith("198.18."):
            continue
        if dest in takeover_dests or gw.startswith("198.18."):
            return {
                "detected": True,
                "interface": netif,
                "gateway": gw if re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", gw) else "",
            }
    return {"detected": False, "interface": "", "gateway": ""}


def parse_linux_tun_routes(stdout: str) -> dict[str, Any]:
    """Detect active Linux TUN/VPN global takeover routes from `ip route show`."""
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if not (
            line.startswith(("default ", "0.0.0.0/1 ", "128.0.0.0/1 "))
            or "198.18." in line
        ):
            continue
        m_dev = re.search(r"\bdev\s+(\S+)", line)
        if not m_dev:
            continue
        iface = m_dev.group(1)
        if re.match(r"^(utun|tun|wg|mihomo|meta|clash|singbox)\w*$", iface, flags=re.I):
            m_gw = re.search(r"\bvia\s+(\d{1,3}(?:\.\d{1,3}){3})", line)
            return {
                "detected": True,
                "interface": iface,
                "gateway": m_gw.group(1) if m_gw else "",
            }
    return {"detected": False, "interface": "", "gateway": ""}


def detect_active_tun_route(
    *,
    platform: Optional[str] = None,
    timeout_sec: float = 0.8,
    exec_fn: Callable[[list[str], float], str] = _exec_quiet,
) -> dict[str, Any]:
    """Best-effort detection of an active kernel-level TUN/VPN interface (Clash TUN, Surge, etc.)."""
    plat = platform or sys.platform
    if plat == "darwin":
        return parse_mac_tun_routes(exec_fn(["/usr/sbin/netstat", "-rn", "-f", "inet"], timeout_sec))
    if plat.startswith("linux"):
        return parse_linux_tun_routes(exec_fn(["ip", "route", "show"], timeout_sec))
    return {"detected": False, "interface": "", "gateway": ""}


def read_system_proxy_candidates(
    *,
    platform: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    timeout_sec: float = 1.5,
    exec_fn: Callable[[list[str], float], str] = _exec_quiet,
) -> list[dict[str, Any]]:
    plat = platform or sys.platform
    use_env = os.environ if env is None else env

    if plat == "darwin":
        return parse_mac_scutil_proxy(exec_fn(["/usr/sbin/scutil", "--proxy"], timeout_sec))

    if plat.startswith("win"):
        sys_root = str(use_env.get("SystemRoot") or use_env.get("SYSTEMROOT") or "").strip()
        reg_exe = os.path.join(sys_root, "System32", "reg.exe") if sys_root else "reg.exe"
        return parse_windows_reg_proxy(exec_fn([reg_exe, "query", WIN_INET_KEY], timeout_sec))

    if plat.startswith("linux"):
        if is_wsl_environment(platform=plat, env=use_env):
            reg_out = exec_fn(["reg.exe", "query", WIN_INET_KEY], timeout_sec) or exec_fn(
                ["/mnt/c/Windows/System32/reg.exe", "query", WIN_INET_KEY], timeout_sec
            )
            host_ip = read_wsl_host_ip()
            expanded: list[Optional[dict[str, Any]]] = []
            for item in parse_windows_reg_proxy(reg_out):
                expanded.append(item)
                if host_ip and _canonical_host(item["host"]) == "127.0.0.1":
                    mapped = sanitize_proxy_candidate(f"{item['protocol']}://{host_ip}:{item['port']}")
                    if mapped:
                        expanded.append({**mapped, "source": "system"})
            return _dedupe_candidates(expanded)

        mode = exec_fn(["gsettings", "get", "org.gnome.system.proxy", "mode"], timeout_sec)
        if _unquote_gvariant(mode).lower() != "manual":
            return []
        vals = {
            "mode": mode,
            "https_host": exec_fn(["gsettings", "get", "org.gnome.system.proxy.https", "host"], timeout_sec),
            "https_port": exec_fn(["gsettings", "get", "org.gnome.system.proxy.https", "port"], timeout_sec),
            "http_host": exec_fn(["gsettings", "get", "org.gnome.system.proxy.http", "host"], timeout_sec),
            "http_port": exec_fn(["gsettings", "get", "org.gnome.system.proxy.http", "port"], timeout_sec),
            "socks_host": exec_fn(["gsettings", "get", "org.gnome.system.proxy.socks", "host"], timeout_sec),
            "socks_port": exec_fn(["gsettings", "get", "org.gnome.system.proxy.socks", "port"], timeout_sec),
        }
        return parse_gsettings_proxy(vals)

    return []


def is_tcp_port_open(host: str, port: int, timeout_sec: float = 0.25) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.settimeout(max(0.05, timeout_sec))
        return sock.connect_ex((host, port)) == 0
    except OSError:
        return False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def detect_local_proxies(
    *,
    verify_url: str = DEFAULT_VERIFY_URL,
    ports: tuple[int, ...] = COMMON_PROXY_PORTS,
    timeout_sec: float = 4.5,
    tcp_timeout_sec: float = 0.25,
    probe_timeout_sec: float = 3.0,
    platform: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    check_tcp_port: Callable[[str, int, float], bool] = is_tcp_port_open,
    probe_fn: Callable[..., dict[str, Any]] = probe_proxy_connectivity,
    system_reader: Optional[Callable[[], list[dict[str, Any]]]] = None,
) -> dict[str, Any]:
    """Scan system proxy, process env, and common local ports, verifying reachability to Google Colab."""
    deadline = time.monotonic() + max(1.0, timeout_sec)
    plat = platform or sys.platform
    wsl = is_wsl_environment(platform=plat, env=env)
    wsl_ip = read_wsl_host_ip() if wsl else ""
    scan_hosts = ["127.0.0.1", wsl_ip] if (wsl and wsl_ip) else ["127.0.0.1"]

    env_cands = read_env_proxy_candidates(env=env)
    sys_cands = (
        system_reader()
        if system_reader is not None
        else read_system_proxy_candidates(platform=plat, env=env, timeout_sec=min(1.5, timeout_sec))
    )

    open_endpoints: list[tuple[str, int]] = []
    with ThreadPoolExecutor(max_workers=12) as pool:
        futs = [
            (h, p, pool.submit(check_tcp_port, h, p, tcp_timeout_sec))
            for h in scan_hosts
            for p in dict.fromkeys(ports)
            if 1 <= p <= 65535
        ]
        for h, p, fut in futs:
            try:
                if fut.result(timeout=max(0.2, deadline - time.monotonic())):
                    open_endpoints.append((h, p))
            except Exception:
                pass

    known = _dedupe_candidates([*sys_cands, *env_cands])
    known_keys = {_dedup_key(c) for c in known}
    known_hp = {_host_port_key(c) for c in known}

    def _run_probe(cand: dict[str, Any]) -> Optional[dict[str, Any]]:
        rem = deadline - time.monotonic()
        if rem <= 0.15:
            return None
        res = probe_fn(cand["url"], verify_url=verify_url, timeout=min(probe_timeout_sec, rem))
        verified = bool(res.get("verified") or res.get("ok"))
        needs_auth = (not verified) and bool(res.get("needs_auth"))
        if not verified and not needs_auth:
            return None
        return {
            "url": cand["url"],
            "display_url": cand.get("display_url") or mask_proxy_url(cand["url"]),
            "protocol": cand["protocol"],
            "host": cand["host"],
            "port": cand["port"],
            "source": cand["source"],
            "verified": verified,
            "needs_auth": needs_auth,
            "latency_ms": int(res.get("latency_ms") or 0),
        }

    def _probe_port(ep: tuple[str, int]) -> Optional[dict[str, Any]]:
        host, port = ep
        for proto in ("http", "socks5"):
            cand = sanitize_proxy_candidate(f"{proto}://{_format_host(host)}:{port}")
            if not cand or _dedup_key(cand) in known_keys:
                continue
            hit = _run_probe({**cand, "source": "port"})
            if hit:
                return hit
        return None

    unmapped_open = [ep for ep in open_endpoints if f"{_canonical_host(ep[0])}:{ep[1]}" not in known_hp]
    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=10) as pool:
        f_known = [pool.submit(_run_probe, c) for c in known]
        f_ports = [pool.submit(_probe_port, ep) for ep in unmapped_open]
        for fut in [*f_known, *f_ports]:
            try:
                item = fut.result(timeout=max(0.2, deadline - time.monotonic() + 0.5))
                if item:
                    results.append(item)
            except Exception:
                pass

    # Fallback pass: if a known system/env endpoint failed verification (e.g. scutil reported http:// on a SOCKS5-only port),
    # probe alternate protocols on that open port before giving up.
    hit_hp = {_host_port_key(r) for r in results}
    fallback_open = [
        ep
        for ep in open_endpoints
        if f"{_canonical_host(ep[0])}:{ep[1]}" in known_hp
        and f"{_canonical_host(ep[0])}:{ep[1]}" not in hit_hp
    ]
    if fallback_open and (deadline - time.monotonic()) > 0.2:
        with ThreadPoolExecutor(max_workers=6) as pool:
            for fut in [pool.submit(_probe_port, ep) for ep in fallback_open]:
                try:
                    item = fut.result(timeout=max(0.2, deadline - time.monotonic() + 0.5))
                    if item:
                        results.append(item)
                except Exception:
                    pass

    best_by_key: dict[str, dict[str, Any]] = {}
    for item in results:
        k = _dedup_key(item)
        prev = best_by_key.get(k)
        rank_item = (not item["verified"], SOURCE_RANK.get(item["source"], 9), item["latency_ms"], item["url"])
        rank_prev = (
            (not prev["verified"], SOURCE_RANK.get(prev["source"], 9), prev["latency_ms"], prev["url"])
            if prev
            else None
        )
        if prev is None or rank_item < rank_prev:  # type: ignore[operator]
            best_by_key[k] = item

    sorted_cands = sorted(
        best_by_key.values(),
        key=lambda x: (not x["verified"], SOURCE_RANK.get(x["source"], 9), x["latency_ms"], x["url"]),
    )
    recommended = next((c for c in sorted_cands if c["verified"]), None)
    return {"ok": True, "candidates": sorted_cands, "recommended": recommended}
