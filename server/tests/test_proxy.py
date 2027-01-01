"""Unit & loopback integration tests for zero-dep proxy tunnel, RFC 6455 WS, smart backoff & detector."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import ssl
import struct
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
import websocket
from websocket._url import get_proxy_info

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
    _pipe_sockets,
    detect_external_notun_proxy,
    detect_powertools_proxy,
    dial_socks5,
    dial_via_proxy,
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


def test_powertools_pipe_spec_sidecar_path_and_disabled_stale_env(tmp_path: Path) -> None:
    # 1. Pipe-delimited AGY_POWERTOOLS_PROXY_SPEC "<url>|<bypass>"
    pt = detect_powertools_proxy(
        home=tmp_path,
        env={"AGY_POWERTOOLS_PROXY_SPEC": "socks5://127.0.0.1:7897|*.cn,*.corp.local"},
    )
    assert pt["detected"] is True
    assert pt["proxy_url"] == "socks5://127.0.0.1:7897"
    assert "*.cn" in pt["bypass"]
    assert "*.corp.local" in pt["bypass"]

    # 2. Legacy sidecar_data/agy-powertools/data/settings.json fallback
    sc_file = tmp_path / ".gemini" / "antigravity" / "sidecar_data" / "agy-powertools" / "data" / "settings.json"
    sc_file.parent.mkdir(parents=True)
    sc_file.write_text(
        json.dumps({"proxyEnabled": True, "proxyUrl": "http://127.0.0.1:7890", "proxyBypass": "*.local"}),
        encoding="utf-8",
    )
    pt2 = detect_powertools_proxy(home=tmp_path, env={})
    assert pt2["detected"] is True
    assert pt2["proxy_url"] == "http://127.0.0.1:7890"

    # 3. When Powertools explicitly disables proxy while stale AGY_POWERTOOLS_PROXY_SPEC + HTTPS_PROXY remain,
    #    detect_external_notun_proxy MUST NOT misclassify stale HTTPS_PROXY as an active external proxy.
    sc_file.write_text(json.dumps({"proxyEnabled": False, "proxyUrl": "http://127.0.0.1:7890"}), encoding="utf-8")
    ext = detect_external_notun_proxy(
        home=tmp_path,
        env={
            "AGY_POWERTOOLS_PROXY_SPEC": "http://127.0.0.1:7890|localhost",
            "HTTPS_PROXY": "http://127.0.0.1:7890",
        },
    )
    assert ext["detected"] is False


def test_detect_local_proxies_alternate_protocol_fallback() -> None:
    # System lists http://127.0.0.1:1080 which fails probe; fallback pass tries socks5://127.0.0.1:1080 and succeeds
    res = detect_local_proxies(
        ports=(1080,),
        env={},
        system_reader=lambda: [
            {"url": "http://127.0.0.1:1080", "protocol": "http", "host": "127.0.0.1", "port": 1080, "source": "system"}
        ],
        check_tcp_port=lambda host, port, timeout: port == 1080,
        probe_fn=lambda url, **kw: (
            {"ok": True, "verified": True, "needs_auth": False, "latency_ms": 9}
            if url.startswith("socks5://")
            else {"ok": False, "verified": False, "needs_auth": False, "latency_ms": 50}
        ),
    )
    assert res["ok"] is True
    assert res["recommended"]["url"] == "socks5://127.0.0.1:1080"


def test_requests_and_websocket_client_through_relay_to_authenticated_socks5() -> None:
    # 1. Origin server supporting both plain HTTP GET and RFC 6455 WebSocket echo
    origin_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    origin_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    origin_srv.bind(("127.0.0.1", 0))
    origin_srv.listen(8)
    origin_port = origin_srv.getsockname()[1]
    stop_evt = threading.Event()

    def _origin_loop() -> None:
        origin_srv.settimeout(0.5)
        while not stop_evt.is_set():
            try:
                conn, _ = origin_srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break

            def _serve_origin(c: socket.socket) -> None:
                with c:
                    c.settimeout(5.0)
                    raw = c.recv(4096)
                    if not raw:
                        return
                    text = raw.decode("latin-1", errors="replace")
                    if "upgrade: websocket" in text.lower():
                        key = ""
                        for line in text.split("\r\n"):
                            if line.lower().startswith("sec-websocket-key:"):
                                key = line.split(":", 1)[1].strip()
                        acc = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
                        c.sendall(
                            f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {acc}\r\n\r\n".encode("ascii")
                        )
                        hdr = c.recv(2)
                        if len(hdr) < 2:
                            return
                        length = hdr[1] & 0x7F
                        mask = c.recv(4)
                        payload = bytes(b ^ mask[i & 3] for i, b in enumerate(c.recv(length)))
                        reply = b"echo:" + payload
                        c.sendall(bytes([0x81, len(reply)]) + reply)
                    else:
                        body = b"hello-from-origin"
                        c.sendall(
                            f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                            + body
                        )

            threading.Thread(target=_serve_origin, args=(conn,), daemon=True).start()

    threading.Thread(target=_origin_loop, daemon=True).start()

    # 2. Authenticated SOCKS5 mock proxy (RFC 1928 + RFC 1929 user:pass) redirecting "colab-mock.test" -> origin_port
    s5_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s5_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s5_srv.bind(("127.0.0.1", 0))
    s5_srv.listen(8)
    s5_port = s5_srv.getsockname()[1]
    socks5_hits: list[str] = []

    def _s5_loop() -> None:
        s5_srv.settimeout(0.5)
        while not stop_evt.is_set():
            try:
                conn, _ = s5_srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break

            def _serve_s5(c: socket.socket) -> None:
                try:
                    c.settimeout(5.0)
                    ver, nmethods = c.recv(2)
                    methods = c.recv(nmethods)
                    assert ver == 0x05 and 0x02 in methods
                    c.sendall(bytes([0x05, 0x02]))  # Require RFC 1929 user/pass auth
                    aver, ulen = c.recv(2)
                    user = c.recv(ulen).decode("utf-8")
                    plen = c.recv(1)[0]
                    pwd = c.recv(plen).decode("utf-8")
                    if aver != 0x01 or user != "u1" or pwd != "p2":
                        c.sendall(bytes([0x01, 0x01]))
                        c.close()
                        return
                    c.sendall(bytes([0x01, 0x00]))
                    hdr = c.recv(4)
                    atyp = hdr[3]
                    if atyp == 0x03:
                        dlen = c.recv(1)[0]
                        host = c.recv(dlen).decode("ascii")
                    elif atyp == 0x01:
                        host = socket.inet_ntoa(c.recv(4))
                    else:
                        c.close()
                        return
                    _port = struct.unpack("!H", c.recv(2))[0]
                    socks5_hits.append(host)
                    up = socket.create_connection(("127.0.0.1", origin_port), timeout=5.0)
                    c.sendall(bytes([0x05, 0x00, 0x00, 0x01, 127, 0, 0, 1]) + struct.pack("!H", origin_port))
                    _pipe_sockets(c, up)
                except Exception:
                    try:
                        c.close()
                    except OSError:
                        pass

            threading.Thread(target=_serve_s5, args=(conn,), daemon=True).start()

    threading.Thread(target=_s5_loop, daemon=True).start()

    relay = LoopbackProxyRelay(
        lambda: {},
        resolver=lambda _cfg: {
            "mode": "self",
            "proxy_url": f"socks5://u1:p2@127.0.0.1:{s5_port}",
            "bypass": DEFAULT_PROXY_BYPASS,
        },
    )
    relay_url = relay.ensure_started()
    r_port = int(relay_url.rsplit(":", 1)[1])

    try:
        # A. Real requests.Session(trust_env=False) over relay -> authenticated SOCKS5 (zero PySocks!)
        sess = requests.Session()
        sess.trust_env = False
        sess.proxies.update({"http": relay_url, "https": relay_url})
        resp = sess.get("http://colab-mock.test:8080/hello", timeout=5)
        assert resp.status_code == 200
        assert resp.text == "hello-from-origin"
        assert socks5_hits == ["colab-mock.test"]

        # B. Real websocket-client (used by ColabRuntime) over relay -> authenticated SOCKS5
        ws = websocket.create_connection(
            "ws://colab-mock.test:8080/ws",
            timeout=5,
            http_proxy_host="127.0.0.1",
            http_proxy_port=r_port,
            http_proxy_auth=("colabhub-relay", relay._secret),
        )
        ws.send("ping-kernel")
        assert ws.recv() == "echo:ping-kernel"
        ws.close()
        assert socks5_hits == ["colab-mock.test", "colab-mock.test"]

        # C. Verify websocket-client env-based proxy resolution picks up relay credentials from https_proxy
        old_hp = os.environ.get("https_proxy")
        old_np = os.environ.get("no_proxy")
        try:
            os.environ["https_proxy"] = relay_url
            os.environ["no_proxy"] = DEFAULT_PROXY_BYPASS
            phost, pport, pauth = get_proxy_info("colab-mock.test", is_secure=True)
            assert phost == "127.0.0.1"
            assert pport == r_port
            assert pauth == ("colabhub-relay", relay._secret)
        finally:
            if old_hp is None:
                os.environ.pop("https_proxy", None)
            else:
                os.environ["https_proxy"] = old_hp
            if old_np is None:
                os.environ.pop("no_proxy", None)
            else:
                os.environ["no_proxy"] = old_np
    finally:
        stop_evt.set()
        relay.stop()
        s5_srv.close()
        origin_srv.close()


def test_https_tls_upstream_proxy_through_relay_no_ssl_deadlock(tmp_path: Path) -> None:
    if not shutil.which("openssl"):
        pytest.skip("openssl not installed")

    cert_file = tmp_path / "proxy.crt"
    key_file = tmp_path / "proxy.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_file),
            "-out",
            str(cert_file),
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )

    # TCP echo server for verifying large (>128 KB) bidirectional transfer over ssl.SSLSocket upstream proxy
    echo_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    echo_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    echo_srv.bind(("127.0.0.1", 0))
    echo_srv.listen(4)
    echo_port = echo_srv.getsockname()[1]

    # HTTPS upstream proxy supporting both CONNECT and plain-HTTP absolute-URI forwarding
    tls_srv_raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    tls_srv_raw.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    tls_srv_raw.bind(("127.0.0.1", 0))
    tls_srv_raw.listen(8)
    tls_proxy_port = tls_srv_raw.getsockname()[1]

    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
    expected_up_auth = base64.b64encode(b"alice:secret").decode("ascii")
    stop_evt = threading.Event()
    observed_methods: list[str] = []

    def _echo_loop() -> None:
        echo_srv.settimeout(0.5)
        while not stop_evt.is_set():
            try:
                conn, _ = echo_srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break

            def _serve_echo(c: socket.socket) -> None:
                with c:
                    while True:
                        chunk = c.recv(16384)
                        if not chunk:
                            break
                        c.sendall(chunk)

            threading.Thread(target=_serve_echo, args=(conn,), daemon=True).start()

    def _tls_proxy_loop() -> None:
        tls_srv_raw.settimeout(0.5)
        while not stop_evt.is_set():
            try:
                raw_conn, _ = tls_srv_raw.accept()
            except socket.timeout:
                continue
            except OSError:
                break

            def _serve_tls(rc: socket.socket) -> None:
                try:
                    c = srv_ctx.wrap_socket(rc, server_side=True)
                except Exception:
                    rc.close()
                    return
                try:
                    c.settimeout(8.0)
                    buf = bytearray()
                    while b"\r\n\r\n" not in buf:
                        chunk = c.recv(4096)
                        if not chunk:
                            c.close()
                            return
                        buf.extend(chunk)
                    head_raw, rest = bytes(buf).split(b"\r\n\r\n", 1)
                    lines = head_raw.decode("latin-1").split("\r\n")
                    req_line = lines[0].split(" ")
                    method, target = req_line[0], req_line[1]
                    observed_methods.append(f"{method} {target}")
                    hdrs = {}
                    for ln in lines[1:]:
                        if ":" in ln:
                            k, v = ln.split(":", 1)
                            hdrs[k.strip().lower()] = v.strip()
                    if hdrs.get("proxy-authorization") != f"Basic {expected_up_auth}":
                        c.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n")
                        c.close()
                        return
                    if method == "CONNECT":
                        up = socket.create_connection(("127.0.0.1", echo_port), timeout=5.0)
                        c.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                        if rest:
                            up.sendall(rest)
                        _pipe_sockets(c, up)
                    else:
                        # Plain HTTP forwarded directly with absolute URI (no CONNECT host:80!)
                        body = f"via-https-proxy:{target}".encode("utf-8")
                        c.sendall(
                            f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                            + body
                        )
                        c.close()
                except Exception:
                    try:
                        c.close()
                    except OSError:
                        pass

            threading.Thread(target=_serve_tls, args=(raw_conn,), daemon=True).start()

    threading.Thread(target=_echo_loop, daemon=True).start()
    threading.Thread(target=_tls_proxy_loop, daemon=True).start()

    relay = LoopbackProxyRelay(
        lambda: {},
        resolver=lambda _cfg: {
            "mode": "self",
            "proxy_url": f"https://alice:secret@127.0.0.1:{tls_proxy_port}",
            "bypass": DEFAULT_PROXY_BYPASS,
        },
        proxy_tls_verify=False,
    )
    relay_url = relay.ensure_started()
    r_port = int(relay_url.rsplit(":", 1)[1])

    try:
        # 1. CONNECT tunnel over HTTPS (ssl.SSLSocket) upstream proxy with 192 KB bidirectional payload
        c = socket.create_connection(("127.0.0.1", r_port), timeout=6.0)
        c.settimeout(8.0)
        tok = base64.b64encode(f"colabhub-relay:{relay._secret}".encode("ascii")).decode("ascii")
        c.sendall(
            f"CONNECT colab-tls.test:443 HTTP/1.1\r\nHost: colab-tls.test:443\r\nProxy-Authorization: Basic {tok}\r\n\r\n".encode("ascii")
        )
        hdr = c.recv(256)
        assert b"200 Connection Established" in hdr

        payload = os.urandom(196608)  # 192 KB — far larger than TLS 16 KB record buffers
        received = bytearray()

        def _reader() -> None:
            while len(received) < len(payload):
                chunk = c.recv(16384)
                if not chunk:
                    break
                received.extend(chunk)

        rt = threading.Thread(target=_reader, daemon=True)
        rt.start()
        c.sendall(payload)
        c.shutdown(socket.SHUT_WR)
        rt.join(timeout=8.0)
        c.close()
        assert bytes(received) == payload

        # 2. Plain HTTP request forwarded via absolute-URI (NOT CONNECT :80!) over HTTPS upstream proxy
        sess = requests.Session()
        sess.trust_env = False
        sess.proxies.update({"http": relay_url, "https": relay_url})
        resp = sess.get("http://colab-tls.test/ping", timeout=6)
        assert resp.status_code == 200
        assert resp.text == "via-https-proxy:http://colab-tls.test/ping"
        assert "CONNECT colab-tls.test:443" in observed_methods
        assert "GET http://colab-tls.test/ping" in observed_methods
    finally:
        stop_evt.set()
        relay.stop()
        tls_srv_raw.close()
        echo_srv.close()


def test_system_proxy_dead_auto_fallback_vs_self_proxy_fails_loudly() -> None:
    # Reserve a guaranteed-refused port
    dead_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    dead_sock.bind(("127.0.0.1", 0))
    dead_port = dead_sock.getsockname()[1]
    dead_sock.close()

    # Live loopback TCP server
    live_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    live_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    live_srv.bind(("127.0.0.1", 0))
    live_srv.listen(4)
    live_port = live_srv.getsockname()[1]

    def _accept_once() -> None:
        conn, _ = live_srv.accept()
        with conn:
            conn.sendall(b"direct-ok")

    threading.Thread(target=_accept_once, daemon=True).start()

    try:
        # System mode (fallback_direct_on_error=True): dead proxy -> falls back to direct and succeeds
        s = dial_via_proxy(
            "127.0.0.1",
            live_port,
            proxy_url=f"http://127.0.0.1:{dead_port}",
            timeout=3.0,
            fallback_direct_on_error=True,
        )
        assert s.recv(32) == b"direct-ok"
        s.close()

        # Explicit mode (fallback_direct_on_error=False): dead proxy -> MUST fail loudly (no silent leak)
        with pytest.raises(OSError):
            dial_via_proxy(
                "127.0.0.1",
                live_port,
                proxy_url=f"http://127.0.0.1:{dead_port}",
                timeout=3.0,
                fallback_direct_on_error=False,
            )

        # Relay with mode="self" and dead proxy -> returns HTTP 502 Bad Gateway
        relay = LoopbackProxyRelay(
            lambda: {},
            resolver=lambda _cfg: {
                "mode": "self",
                "proxy_url": f"http://127.0.0.1:{dead_port}",
                "bypass": DEFAULT_PROXY_BYPASS,
            },
        )
        relay_url = relay.ensure_started()
        r_port = int(relay_url.rsplit(":", 1)[1])
        try:
            c = socket.create_connection(("127.0.0.1", r_port), timeout=3.0)
            tok = base64.b64encode(f"colabhub-relay:{relay._secret}".encode("ascii")).decode("ascii")
            c.sendall(
                f"CONNECT colab-dead.test:443 HTTP/1.1\r\nHost: colab-dead.test:443\r\nProxy-Authorization: Basic {tok}\r\n\r\n".encode("ascii")
            )
            resp = c.recv(256).decode("latin-1")
            c.close()
            assert "502 Bad Gateway" in resp
        finally:
            relay.stop()
    finally:
        live_srv.close()


def test_session_pool_rotates_on_external_proxy_change(monkeypatch: pytest.MonkeyPatch) -> None:
    import auth_adapter

    monkeypatch.setattr(auth_adapter, "load_settings", lambda: {"proxy_enabled": False})
    auth_adapter.invalidate_session_pool(None)

    route = {"mode": "powertools", "proxy_url": "socks5://127.0.0.1:7897", "bypass": DEFAULT_PROXY_BYPASS}
    monkeypatch.setattr(auth_adapter, "resolve_effective_proxy", lambda _cfg: dict(route))

    fake_creds = SimpleNamespace(refresh_token="rt-pool-test", token="tok-1")
    s1 = auth_adapter._get_or_create_session(fake_creds, account_id="acct@example.com")  # type: ignore[arg-type]
    s2 = auth_adapter._get_or_create_session(fake_creds, account_id="acct@example.com")  # type: ignore[arg-type]
    assert s1 is s2
    assert s1.trust_env is False

    # External Powertools proxy URL changes -> pool rotates immediately without manual invalidate!
    route["proxy_url"] = "socks5://127.0.0.1:7898"
    s3 = auth_adapter._get_or_create_session(fake_creds, account_id="acct@example.com")  # type: ignore[arg-type]
    assert s3 is not s1
    assert s3.trust_env is False
    auth_adapter.invalidate_session_pool(None)


def test_mac_tun_route_detection_and_inspect_proxy_state(tmp_path: Path) -> None:
    from proxy_detect import parse_mac_tun_routes
    from proxy_tunnel import inspect_proxy_state

    clash_netstat = """
Routing tables

Internet:
Destination        Gateway            Flags               Netif Expire
default            10.138.255.254     UGScg                 en0
1                  198.18.0.1         UGSc                utun5
128.0/1            198.18.0.1         UGSc                utun5
"""
    tun = parse_mac_tun_routes(clash_netstat)
    assert tun == {"detected": True, "interface": "utun5", "gateway": "198.18.0.1"}

    plain_netstat = """
Destination        Gateway            Flags               Netif Expire
default            192.168.1.1        UGScg                 en0
100.64/10          link#14            UCS                 utun2
"""
    no_tun = parse_mac_tun_routes(plain_netstat)
    assert no_tun["detected"] is False

    st_tun = inspect_proxy_state(
        {"proxy_enabled": False},
        home=tmp_path,
        env={},
        system_reader=lambda: [],
        tun_reader=lambda: tun,
    )
    assert st_tun["effective_mode"] == "direct"
    assert st_tun["tun_detected"] is True
    assert st_tun["tun_interface"] == "utun5"
    assert "TUN" in st_tun["mode_label"] and "utun5" in st_tun["mode_label"]

    st_plain = inspect_proxy_state(
        {"proxy_enabled": False},
        home=tmp_path,
        env={},
        system_reader=lambda: [],
        tun_reader=lambda: no_tun,
        auto_local_reader=lambda: "",
    )
    assert st_plain["tun_detected"] is False
    assert st_plain["effective_mode"] == "direct"
    assert "应用层直连" in st_plain["mode_label"]

    # 1. No TUN + no system proxy + local Clash port discovered -> ephemeral auto_local mode!
    st_auto = inspect_proxy_state(
        {"proxy_enabled": False, "proxy_auto_discover": True},
        home=tmp_path,
        env={},
        system_reader=lambda: [],
        tun_reader=lambda: no_tun,
        auto_local_reader=lambda: "http://127.0.0.1:7897",
    )
    assert st_auto["effective_mode"] == "auto_local"
    assert st_auto["effective_display_url"] == "http://127.0.0.1:7897"
    assert "自动免 TUN" in st_auto["mode_label"]

    # 2. TUN active -> skips auto_local completely (0 overhead, no double-hop!)
    auto_called = {"n": 0}

    def _spy_auto() -> str:
        auto_called["n"] += 1
        return "http://127.0.0.1:7897"

    st_tun_skip = inspect_proxy_state(
        {"proxy_enabled": False, "proxy_auto_discover": True},
        home=tmp_path,
        env={},
        system_reader=lambda: [],
        tun_reader=lambda: tun,
        auto_local_reader=_spy_auto,
    )
    assert st_tun_skip["effective_mode"] == "direct"
    assert st_tun_skip["tun_detected"] is True
    assert auto_called["n"] == 0

    # 3. User disables proxy_auto_discover -> forced direct even if local port exists
    st_forced = inspect_proxy_state(
        {"proxy_enabled": False, "proxy_auto_discover": False},
        home=tmp_path,
        env={},
        system_reader=lambda: [],
        tun_reader=lambda: no_tun,
        auto_local_reader=_spy_auto,
    )
    assert st_forced["effective_mode"] == "direct"
    assert st_forced["proxy_auto_discover"] is False
    assert auto_called["n"] == 0
    assert "强制应用层直连" in st_forced["mode_label"]
