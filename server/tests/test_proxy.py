"""Unit & loopback integration tests for zero-dep proxy tunnel, RFC 6455 WS, smart backoff & detector."""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import threading
from pathlib import Path

from proxy_detect import (
    detect_local_proxies,
    parse_gsettings_proxy,
    parse_mac_scutil_proxy,
    parse_windows_reg_proxy,
    sanitize_proxy_candidate,
)
from proxy_tunnel import (
    DEFAULT_PROXY_BYPASS,
    LoopbackProxyRelay,
    WS_GUID,
    detect_external_notun_proxy,
    detect_powertools_proxy,
    dial_socks5,
    is_valid_proxy_bypass,
    is_valid_proxy_url,
    mask_proxy_url,
    normalize_proxy_bypass,
    normalize_proxy_url,
    open_rfc6455_websocket,
    resolve_effective_proxy,
    should_bypass_proxy,
)


def test_proxy_url_normalization_and_masking() -> None:
    assert normalize_proxy_url("http://127.0.0.1:7897") == "http://127.0.0.1:7897"
    assert normalize_proxy_url("socks5://user:pass@127.0.0.1:1080") == "socks5://user:pass@127.0.0.1:1080"
    assert mask_proxy_url("socks5://user:pass@127.0.0.1:1080") == "socks5://***@127.0.0.1:1080"
    assert normalize_proxy_url("ftp://127.0.0.1:21") is None
    assert normalize_proxy_url("http://127.0.0.1:7890/badpath") is None
    assert not is_valid_proxy_url("http://bad host:7890")
    assert is_valid_proxy_url("")


def test_bypass_rules() -> None:
    csv = normalize_proxy_bypass("*.internal.local, 10.20.0.0/16, .corp.example:8443")
    assert csv is not None
    assert is_valid_proxy_bypass(csv)
    assert should_bypass_proxy("http://127.0.0.1:8080/test", csv)
    assert should_bypass_proxy("https://localhost/foo", csv)
    assert should_bypass_proxy("https://api.internal.local/v1", csv)
    assert should_bypass_proxy("https://10.20.5.9/x", csv)
    assert should_bypass_proxy("https://sub.corp.example:8443/x", csv)
    assert not should_bypass_proxy("https://sub.corp.example:443/x", csv)
    assert not should_bypass_proxy("https://colaboratory.googleapis.com/", csv)


def test_powertools_smart_backoff_and_priority(tmp_path: Path) -> None:
    pt_file = tmp_path / ".gemini" / "antigravity" / "plugin_data" / "agy-powertools" / "settings.json"
    pt_file.parent.mkdir(parents=True)
    pt_file.write_text(
        json.dumps({"proxyEnabled": True, "proxyUrl": "socks5://127.0.0.1:7897", "proxyBypass": "*.cn"}),
        encoding="utf-8",
    )

    pt = detect_powertools_proxy(home=tmp_path, env={})
    assert pt["detected"] is True
    assert pt["proxy_url"] == "socks5://127.0.0.1:7897"

    eff = resolve_effective_proxy(
        {"proxy_enabled": True, "proxy_url": "http://127.0.0.1:10809", "proxy_bypass": DEFAULT_PROXY_BYPASS},
        home=tmp_path,
        env={},
        system_reader=lambda: [],
    )
    assert eff["mode"] == "powertools"
    assert eff["backed_off"] is True
    assert eff["proxy_url"] == "socks5://127.0.0.1:7897"

    # Explicit proxyEnabled=False in powertools must override stale AGY_POWERTOOLS_PROXY_SPEC
    pt_file.write_text(json.dumps({"proxyEnabled": False, "proxyUrl": "socks5://127.0.0.1:7897"}), encoding="utf-8")
    ext = detect_external_notun_proxy(
        home=tmp_path,
        env={"AGY_POWERTOOLS_PROXY_SPEC": "socks5://127.0.0.1:7897"},
    )
    assert ext["detected"] is False

    # Now self proxy takes effect
    eff2 = resolve_effective_proxy(
        {"proxy_enabled": True, "proxy_url": "http://127.0.0.1:10809"},
        home=tmp_path,
        env={},
        system_reader=lambda: [],
    )
    assert eff2["mode"] == "self"
    assert eff2["backed_off"] is False
    assert eff2["proxy_url"] == "http://127.0.0.1:10809"

    # System fallback when self disabled
    eff3 = resolve_effective_proxy(
        {"proxy_enabled": False},
        home=tmp_path,
        env={},
        system_reader=lambda: [{"url": "http://127.0.0.1:7890", "source": "system"}],
    )
    assert eff3["mode"] == "system"
    assert eff3["proxy_url"] == "http://127.0.0.1:7890"


def test_platform_proxy_parsers() -> None:
    scutil_out = """
<dictionary> {
  HTTPEnable : 1
  HTTPPort : 7897
  HTTPProxy : 127.0.0.1
  HTTPSEnable : 1
  HTTPSPort : 7897
  HTTPSProxy : 127.0.0.1
  SOCKSEnable : 1
  SOCKSPort : 7898
  SOCKSProxy : 127.0.0.1
}
"""
    mac_cands = parse_mac_scutil_proxy(scutil_out)
    assert [c["url"] for c in mac_cands] == ["http://127.0.0.1:7897", "socks5://127.0.0.1:7898"]

    reg_out = """
HKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\Internet Settings
    ProxyEnable    REG_DWORD    0x1
    ProxyServer    REG_SZ    http=127.0.0.1:7890;socks=127.0.0.1:7891
"""
    win_cands = parse_windows_reg_proxy(reg_out)
    assert [c["url"] for c in win_cands] == ["http://127.0.0.1:7890", "socks5://127.0.0.1:7891"]

    gnome_cands = parse_gsettings_proxy(
        {"mode": "'manual'", "https_host": "'127.0.0.1'", "https_port": "8080"}
    )
    assert [c["url"] for c in gnome_cands] == ["http://127.0.0.1:8080"]
    assert sanitize_proxy_candidate("socks://127.0.0.1:1080", allow_socks_alias=True)["protocol"] == "socks5"


def test_detect_local_proxies_ranking() -> None:
    res = detect_local_proxies(
        ports=(7897, 7890),
        env={},
        system_reader=lambda: [
            {"url": "http://127.0.0.1:7890", "protocol": "http", "host": "127.0.0.1", "port": 7890, "source": "system"}
        ],
        check_tcp_port=lambda host, port, timeout: port in (7897, 7890),
        probe_fn=lambda url, **kw: {
            "ok": True,
            "verified": True,
            "needs_auth": False,
            "latency_ms": 12 if "7897" in url else 25,
        },
    )
    assert res["ok"] is True
    assert res["recommended"]["url"] == "http://127.0.0.1:7890"  # system ranks ahead of port
    assert len(res["candidates"]) == 2


def test_pure_python_socks5_and_rfc6455_ws_end_to_end() -> None:
    # 1. Start a minimal RFC 6455 echo WebSocket server on loopback
    ws_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ws_srv.bind(("127.0.0.1", 0))
    ws_srv.listen(4)
    ws_port = ws_srv.getsockname()[1]

    def _ws_handler() -> None:
        conn, _ = ws_srv.accept()
        with conn:
            req_bytes = conn.recv(4096)
            if not req_bytes:
                return
            req = req_bytes.decode("latin-1")
            key = ""
            for line in req.split("\r\n"):
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
            conn.sendall(
                f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode("ascii")
            )
            hdr = conn.recv(2)
            if len(hdr) < 2:
                return
            b1, b2 = hdr
            length = b2 & 0x7F
            mask = conn.recv(4)
            payload = bytes(b ^ mask[i & 3] for i, b in enumerate(conn.recv(length)))
            reply = b"echo:" + payload
            conn.sendall(bytes([0x81, len(reply)]) + reply)

    threading.Thread(target=_ws_handler, daemon=True).start()

    # 2. Start a minimal SOCKS5 server forwarding to ws_port
    s5_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s5_srv.bind(("127.0.0.1", 0))
    s5_srv.listen(4)
    s5_port = s5_srv.getsockname()[1]

    def _s5_handler() -> None:
        c, _ = s5_srv.accept()
        try:
            ver, nmethods = c.recv(2)
            _methods = c.recv(nmethods)
            c.sendall(bytes([0x05, 0x00]))
            hdr = c.recv(4)
            atyp = hdr[3]
            if atyp == 0x01:
                host = socket.inet_ntoa(c.recv(4))
            else:
                dlen = c.recv(1)[0]
                host = c.recv(dlen).decode("ascii")
            port = struct.unpack("!H", c.recv(2))[0]
            up = socket.create_connection((host, port), timeout=5.0)
            c.sendall(bytes([0x05, 0x00, 0x00, 0x01, 127, 0, 0, 1]) + struct.pack("!H", port))
            from proxy_tunnel import _pipe_sockets

            _pipe_sockets(c, up)
        except Exception:
            c.close()

    threading.Thread(target=_s5_handler, daemon=True).start()

    # Test direct dial_socks5 + RFC 6455 WebSocket (passing bypass_csv="" and non-loopback check via direct dial)
    sock = dial_socks5("127.0.0.1", s5_port, "127.0.0.1", ws_port, timeout=4.0)
    sock.close()

    # Direct RFC 6455 WebSocket roundtrip against a second accept
    threading.Thread(target=_ws_handler, daemon=True).start()
    ws = open_rfc6455_websocket(f"ws://127.0.0.1:{ws_port}/api/kernels/k1/channels", timeout=4.0)
    ws.send_text("hello-colabhub")
    assert ws.recv_text(timeout=4.0) == "echo:hello-colabhub"
    ws.close()

    # Verify authenticated LoopbackProxyRelay rejects unauthenticated requests with 407
    relay = LoopbackProxyRelay(lambda: {"proxy_enabled": False})
    relay_url = relay.ensure_started()
    assert "colabhub-relay:" in relay_url
    try:
        r_port = int(relay_url.rsplit(":", 1)[1])
        c = socket.create_connection(("127.0.0.1", r_port), timeout=3.0)
        c.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
        resp = c.recv(512).decode("latin-1")
        c.close()
        assert "407 Proxy Authentication Required" in resp
    finally:
        relay.stop()
        ws_srv.close()
        s5_srv.close()
