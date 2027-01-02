"""Route 1: Browser Web Sniper + Local Loopback Webhook & Web Adopt Bridge.

Why Route 1 exists:
- Browser-side Colab Web allocation (`RuntimeService/CreateAssignment`) avoids the legacy
  `/tun/m/assign` 30-second edge timeout (HTTP 503) and carries full native web allocation priority.
- Any runtime acquired in Chrome/Edge under the same Google account immediately appears in
  `client.list_assignments()` with full `runtime_proxy_info (url + token)`.

This module decouples browser-side GPU acquisition from ColabHub execution & governance:
1. Local authenticated loopback HTTP bridge (`127.0.0.1:19731` by default, strict CORS allowlist):
   - `POST /webhook/<token>` (and `POST /webhook` with Bearer/Header token): out-of-the-box compatible
     with `colab-gpu-grabber` (MIT) custom webhooks, Bark/Discord-style JSON, or manual POSTs.
   - `GET /api/state`, `POST /api/heartbeat`, `POST /api/acquired`, `POST /api/pause_human`:
     bidirectional protocol for ColabHub's built-in Chrome MV3 companion extension (`extension/`).
2. `WebSniperManager` (Web Adopt Pipeline):
   - Snapshots existing endpoints before watching (`baseline_endpoints`) so pre-existing runtimes are
     never misclassified; wakes up immediately (<50ms) on webhook/extension hit, plus low-frequency
     `list_assignments()` fallback polling so even zero-extension manual browser clicks are auto-adopted.
   - On detecting a new browser runtime: adopts via `engine.adopt_web_assignment()` (with silent
     in-memory Keychain Secrets injection & real GPU/VRAM/region probe), checks `min_vram_gb` (optional
     auto-release of downgraded 40GB A100), auto-deploys Cloud VM Watchdog, launches `init_script` as
     a detached job, and sends a native macOS notification.
   - Strictly human-in-the-loop: if the companion extension detects login expiry or CAPTCHA, it
     pauses immediately and notifies the user to complete verification manually in Chrome.
"""

from __future__ import annotations

import hmac
import html
import json
import logging
import re
import secrets
import subprocess
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from colab_cli.client import shape_display_label

from auth_adapter import (
    create_colab_client,
    list_assignments_with_retry,
    load_credentials_for_account,
)
from engine_utils import build_colab_web_url, hardware_label
from keepalive import append_hub_log, mark_endpoint_active
from secrets_vault import scrub_secrets
from settings import (
    PLUGIN_ROOT,
    atomic_write_json,
    get_active_account_id,
    get_data_dir,
    load_settings,
    lookup_endpoint_by_runtime_name,
    lookup_runtime_name,
    resolve_account_id,
    update_settings,
)
from sniper import (
    _send_macos_notification,
    parse_scheduled_start,
    parse_target_chain,
    vram_meets_minimum,
)
from sniper_heatmap import (
    evaluate_off_peak_window,
    normalize_off_peak_mode,
    record_sniper_outcome,
)
from sniper_logs import append_sniper_log, get_sniper_log_summary

logger = logging.getLogger("colabhub.web_sniper")

DEFAULT_WEB_BRIDGE_PORT = 19731
MIN_WEB_POLL_SEC = 5
MAX_WEB_POLL_SEC = 60
MAX_WEBHOOK_BODY_BYTES = 65536
MAX_WEB_SNIPER_LOGS = 80
EXTENSION_HEARTBEAT_TTL_SEC = 90.0
EXTENSION_DIR = PLUGIN_ROOT / "extension"

_ALLOWED_ORIGIN_RE = re.compile(
    r"^(?:"
    r"chrome-extension://[a-z]{32}|"
    r"moz-extension://[a-zA-Z0-9-]+|"
    r"https://colab\.research\.google\.com|"
    r"http://(?:127\.0\.0\.1|localhost)(?::\d{1,5})?"
    r")$",
    flags=re.I,
)


_ALLOWED_PAIR_ORIGIN_RE = re.compile(
    r"^(?:"
    r"chrome-extension://[a-z]{32}|"
    r"http://127\.0\.0\.1(?::\d{1,5})?"
    r")$",
    flags=re.I,
)
_WEBHOOK_TOKEN_PATH_RE = re.compile(r"/webhook/[^/\s\"']+")
_ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]"})
PAIR_NONCE_TTL_SEC = 300.0
MAX_PENDING_PAIR_NONCES = 16


def _is_allowed_loopback_host(host_header: str) -> bool:
    """Validate HTTP Host header against strict loopback allowlist (blocks DNS Rebinding)."""
    raw = (host_header or "").strip().lower()
    if not raw:
        return False
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return False
        host_part = raw[: end + 1]
        rest = raw[end + 1 :]
        if rest:
            if not rest.startswith(":") or not rest[1:].isdigit():
                return False
            port = int(rest[1:])
            if not (1 <= port <= 65535):
                return False
        return host_part in _ALLOWED_LOOPBACK_HOSTS
    if raw.count(":") > 1:
        return False
    if ":" in raw:
        host_part, port_str = raw.rsplit(":", 1)
        if not port_str.isdigit():
            return False
        port = int(port_str)
        if not (1 <= port <= 65535):
            return False
    else:
        host_part = raw
    return host_part in _ALLOWED_LOOPBACK_HOSTS


def _expand_endpoint_ids(
    ep: str, runtime_name: str = "", account_id: str = ""
) -> set[str]:
    """Expand an endpoint / runtime_name into all equivalent dual-key IDs (Tunnel endpoint + Public API runtime_name)."""
    ids: set[str] = set()
    clean_ep = (ep or "").strip()
    clean_rn = (runtime_name or "").strip().lstrip("/")
    aid = (account_id or "").strip() or None

    def _add_rn_forms(raw_rn: str) -> None:
        r = (raw_rn or "").strip().lstrip("/")
        if not r:
            return
        if r.startswith("runtimes/"):
            ids.add(r)
            stripped = r.removeprefix("runtimes/").strip()
            if stripped:
                ids.add(stripped)
        else:
            ids.add(r)
            ids.add(f"runtimes/{r}")

    if clean_ep:
        ids.add(clean_ep)
        if clean_ep.startswith("runtimes/"):
            stripped = clean_ep.removeprefix("runtimes/").strip()
            if stripped:
                ids.add(stripped)
    if clean_rn:
        _add_rn_forms(clean_rn)

    # Forward lookup: endpoint -> runtime_name
    for cand in list(ids):
        if not cand.startswith("runtimes/"):
            found_rn = lookup_runtime_name(cand, account_id=aid)
            if found_rn:
                _add_rn_forms(found_rn)

    # Reverse lookup: runtime_name (or stripped runtime ID) -> endpoint
    for cand in list(ids):
        found_ep = lookup_endpoint_by_runtime_name(cand, account_id=aid)
        if found_ep:
            ids.add(found_ep)
            found_rn2 = lookup_runtime_name(found_ep, account_id=aid)
            if found_rn2:
                _add_rn_forms(found_rn2)

    return ids


def _default_open_chrome_url(url: str, background: bool = False) -> bool:
    """Open a local pairing URL in Google Chrome on macOS (optionally in background with -g)."""
    cmd = ["open"]
    if background:
        cmd.append("-g")
    cmd.extend(["-a", "Google Chrome", url])
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
        if res.returncode == 0:
            return True
    except Exception:
        pass
    try:
        fb = ["open", *(["-g"] if background else []), url]
        res2 = subprocess.run(fb, capture_output=True, text=True, timeout=5, check=False)
        return res2.returncode == 0
    except Exception:
        return False


def _render_pair_page_html(ext_dir: str, bridge_url: str) -> bytes:
    esc_dir = html.escape(ext_dir)
    esc_url = html.escape(bridge_url)
    doc = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Antigravity-ColabHub · Chrome 一键配对</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 0; padding: 36px 20px; background: #f8fafc; color: #0f172a; }}
  @media (prefers-color-scheme: dark) {{ body {{ background: #0f172a; color: #e2e8f0; }} .card {{ background: #1e293b; border-color: #334155; }} code {{ background: #0f172a; color: #fbbf24; }} }}
  .card {{ max-width: 640px; margin: 0 auto; background: #fff; border: 1px solid #cbd5e1; border-radius: 14px; padding: 24px 26px; box-shadow: 0 8px 28px rgba(15,23,42,.08); }}
  h1 {{ margin: 0 0 8px; font-size: 20px; }}
  .status {{ padding: 10px 14px; border-radius: 10px; background: rgba(249,171,0,.14); border: 1px solid rgba(249,171,0,.45); font-weight: 600; margin: 14px 0 18px; }}
  .status.ok {{ background: rgba(22,163,74,.14); border-color: rgba(22,163,74,.45); }}
  .step {{ margin: 12px 0; line-height: 1.65; font-size: 14px; }}
  .path-row {{ display: flex; gap: 8px; align-items: center; margin-top: 8px; }}
  code {{ padding: 2px 6px; border-radius: 6px; background: #f1f5f9; font-size: 12.5px; word-break: break-all; }}
  .path-row code {{ flex: 1; display: block; padding: 8px 10px; border-radius: 8px; font-size: 12px; }}
  button {{ cursor: pointer; border: none; border-radius: 8px; padding: 8px 14px; font-weight: 600; font-size: 13px; background: #e37400; color: #fff; }}
  button:hover {{ filter: brightness(1.06); }}
  .muted {{ opacity: .75; font-size: 12.5px; margin-top: 14px; }}
</style>
</head>
<body>
  <div class="card">
    <h1>Antigravity-ColabHub · Chrome 伴生扩展一键配对</h1>
    <div id="colabhub-pair-status" class="status">正在检测 Chrome 伴生扩展... 如果已安装，本页会在 1 秒内自动完成配对并关闭。</div>
    <div class="step"><strong>首次使用（仅需 10 秒，之后永久一键）：</strong></div>
    <div class="step">1. 复制下方扩展目录路径：
      <div class="path-row">
        <code id="ext-path">{esc_dir}</code>
        <button id="btn-copy" type="button">复制路径</button>
      </div>
    </div>
    <div class="step">2. 在 Chrome 新标签页打开 <code>chrome://extensions/</code>，打开右上角「开发者模式」，点击「加载已解压的扩展程序」，按 <strong>⌘⇧G</strong> 粘贴路径并选择。</div>
    <div class="step">3. 加载完成后<strong>刷新本页（⌘R）</strong>，扩展将自动同步本地桥接（<code>{esc_url}</code>）与 Token 并立即开始抢卡。</div>
    <div class="muted">本页仅运行于本机回环地址 127.0.0.1，一次性配对凭证 5 分钟内有效且用后即焚，零 Cookie 权限。</div>
  </div>
  <script>
    document.getElementById('btn-copy').addEventListener('click', async function () {{
      var txt = document.getElementById('ext-path').textContent || '';
      try {{ await navigator.clipboard.writeText(txt); this.textContent = '已复制'; }} catch (e) {{
        window.prompt('请手动复制扩展目录路径：', txt);
      }}
    }});
    setTimeout(function () {{
      var el = document.getElementById('colabhub-pair-status');
      if (el && !el.dataset.paired) {{
        el.textContent = '未检测到 ColabHub Chrome 扩展：请按下方 3 步花 10 秒完成首次加载，然后按 ⌘R 刷新本页即可自动配对开抢。';
      }}
    }}, 1400);
  </script>
</body>
</html>"""
    return doc.encode("utf-8")


def mask_token(token: str) -> str:
    raw = (token or "").strip()
    if len(raw) <= 8:
        return "****" if raw else ""
    return f"{raw[:4]}...{raw[-4:]}"


def _read_bridge_credentials_readonly(
    *, preferred_port: Optional[int] = None
) -> tuple[str, int]:
    """Read existing loopback bridge token and port from settings.json without creating or mutating disk."""
    settings = load_settings()
    token = str(settings.get("web_bridge_token") or "").strip()
    port_raw = settings.get("web_bridge_port")
    port = (
        int(preferred_port)
        if preferred_port is not None
        else (
            int(port_raw)
            if isinstance(port_raw, int) and 1024 <= port_raw <= 65535
            else DEFAULT_WEB_BRIDGE_PORT
        )
    )
    return token, port


def ensure_bridge_credentials(
    *, rotate: bool = False, preferred_port: Optional[int] = None
) -> tuple[str, int]:
    """Load or generate a persistent per-install loopback bridge token and preferred port."""
    settings = load_settings()
    token = str(settings.get("web_bridge_token") or "").strip()
    port_raw = settings.get("web_bridge_port")
    port = (
        int(preferred_port)
        if preferred_port is not None
        else (int(port_raw) if isinstance(port_raw, int) and 1024 <= port_raw <= 65535 else DEFAULT_WEB_BRIDGE_PORT)
    )
    if not token or rotate:
        token = secrets.token_urlsafe(24)

        def _save(s: dict[str, Any]) -> None:
            s["web_bridge_token"] = token
            if "web_bridge_port" not in s and preferred_port is None:
                s["web_bridge_port"] = port

        try:
            update_settings(_save)
        except OSError as exc:
            logger.debug("Could not persist web bridge token: %s", exc)
    return token, port


def _default_list_assignments(account_id: str) -> Optional[list[Any]]:
    try:
        creds, _err, _ = load_credentials_for_account(account=account_id)
        if creds is None:
            return None
        _sess, client = create_colab_client(creds, account_id=account_id)
        return list_assignments_with_retry(
            client, creds=creds, account_id=account_id, max_retries=1, total_budget=10.0
        )
    except Exception as exc:
        logger.debug("Web Adopt list_assignments failed for %s: %s", account_id, exc)
        return None


def _default_unassign_endpoint(
    account_id: str, endpoint: str, runtime_name: str = ""
) -> bool:
    ep = (endpoint or "").strip()
    if not ep:
        return False
    try:
        creds, _err, _ = load_credentials_for_account(account=account_id)
        if creds is None:
            return False
        _sess, client = create_colab_client(creds, account_id=account_id)
        client.unassign(ep, runtime_name=runtime_name)
        return True
    except Exception as exc:
        logger.warning(
            "Web Sniper auto-release of downgraded endpoint %s failed for %s: %s",
            ep,
            account_id,
            exc,
        )
        return False


class _BridgeHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class LocalWebBridgeServer:
    """Strictly 127.0.0.1 loopback HTTP bridge for external webhooks & Chrome MV3 extension."""

    def __init__(
        self,
        manager: "WebSniperManager",
        *,
        token: str,
        preferred_port: int = DEFAULT_WEB_BRIDGE_PORT,
    ) -> None:
        self._manager = manager
        self._token_lock = threading.RLock()
        self._lifecycle_lock = threading.Lock()
        self._token = token
        self._pair_nonces: dict[str, tuple[float, bool]] = {}
        self._preferred_port = preferred_port
        self._server: Optional[_BridgeHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._port: int = 0

    @property
    def port(self) -> int:
        return self._port

    @property
    def running(self) -> bool:
        return self._server is not None and self._port > 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._port}" if self._port > 0 else ""

    @property
    def token(self) -> str:
        with self._token_lock:
            return self._token

    def set_token(self, new_token: str) -> None:
        with self._token_lock:
            self._token = new_token

    def verify_token(self, candidate: str) -> bool:
        cand = (candidate or "").strip()
        if not cand:
            return False
        with self._token_lock:
            expected = self._token
        return bool(expected) and hmac.compare_digest(cand, expected)

    def issue_pair_nonce(self, *, autostart: bool = True, ttl_sec: float = PAIR_NONCE_TTL_SEC) -> str:
        nonce = secrets.token_urlsafe(24)
        now = time.monotonic()
        exp = now + max(10.0, min(300.0, float(ttl_sec)))
        with self._token_lock:
            # Prune expired nonces and cap pending count
            self._pair_nonces = {
                k: v for k, v in self._pair_nonces.items() if v[0] > now
            }
            if len(self._pair_nonces) >= MAX_PENDING_PAIR_NONCES:
                oldest = min(self._pair_nonces.items(), key=lambda kv: kv[1][0])[0]
                self._pair_nonces.pop(oldest, None)
            self._pair_nonces[nonce] = (exp, bool(autostart))
        return nonce

    def redeem_pair_nonce(self, candidate: str) -> Optional[dict[str, Any]]:
        cand = (candidate or "").strip()
        if not cand:
            return None
        now = time.monotonic()
        with self._token_lock:
            matched_key = None
            matched_val: Optional[tuple[float, bool]] = None
            for k, v in list(self._pair_nonces.items()):
                if v[0] <= now:
                    self._pair_nonces.pop(k, None)
                    continue
                if hmac.compare_digest(k, cand):
                    matched_key = k
                    matched_val = v
            if matched_key is None or matched_val is None:
                return None
            self._pair_nonces.pop(matched_key, None)
            tok = self._token
            base = self.base_url
        return {
            "ok": True,
            "bridge_url": base,
            "bridge_token": tok,
            "autostart": bool(matched_val[1]),
        }

    def start(self) -> int:
        with self._lifecycle_lock:
            if self.running:
                return self._port

            bridge = self

            class Handler(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"
                timeout = 10

                def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                    try:
                        rendered = format % args if args else str(format)
                    except Exception:
                        rendered = f"{format} {args}"
                    redacted = _WEBHOOK_TOKEN_PATH_RE.sub("/webhook/***", rendered)
                    redacted = scrub_secrets(redacted, use_cache_only=True)
                    logger.debug("web-bridge: %s", redacted)

                def _apply_cors(self) -> None:
                    origin = (self.headers.get("Origin") or "").strip()
                    if origin and _ALLOWED_ORIGIN_RE.match(origin):
                        self.send_header("Access-Control-Allow-Origin", origin)
                        self.send_header("Vary", "Origin")
                        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                        self.send_header(
                            "Access-Control-Allow-Headers",
                            "Content-Type, Authorization, X-ColabHub-Token, X-ColabHub-Extension",
                        )
                        self.send_header("Access-Control-Allow-Private-Network", "true")
                        self.send_header("Access-Control-Max-Age", "600")

                def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    self.close_connection = True
                    self.send_response(status)
                    self._apply_cors()
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)

                def _extract_token(self, parsed_path: str) -> tuple[str, str]:
                    """Return (normalized_route, provided_token). Never accepts ?token= query strings."""
                    path_tok = ""
                    route = parsed_path.rstrip("/") or "/"
                    if route.startswith("/webhook/"):
                        path_tok = route[len("/webhook/") :].strip("/")
                        route = "/webhook"
                    auth_hdr = (self.headers.get("Authorization") or "").strip()
                    bearer = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
                    hdr_tok = (self.headers.get("X-ColabHub-Token") or "").strip()
                    return route, (path_tok or bearer or hdr_tok)

                def _read_body_dict(self) -> Optional[dict[str, Any]]:
                    cl_raw = self.headers.get("Content-Length")
                    if not cl_raw:
                        return {}
                    try:
                        length = int(cl_raw)
                    except ValueError:
                        return None
                    if length < 0 or length > MAX_WEBHOOK_BODY_BYTES:
                        return None
                    if length == 0:
                        return {}
                    raw = self.rfile.read(length)
                    text = raw.decode("utf-8", errors="replace").strip()
                    if not text:
                        return {}
                    try:
                        parsed = json.loads(text)
                        return parsed if isinstance(parsed, dict) else {"value": parsed}
                    except json.JSONDecodeError:
                        return {"raw_text": text[:1000]}

                def _check_loopback_host(self) -> bool:
                    hosts = self.headers.get_all("Host") or []
                    if len(hosts) != 1 or not _is_allowed_loopback_host(hosts[0]):
                        self._send_json(403, {"ok": False, "error": "Forbidden Host header"})
                        return False
                    return True

                def do_OPTIONS(self) -> None:  # noqa: N802
                    if not self._check_loopback_host():
                        return
                    self.close_connection = True
                    self.send_response(204)
                    self._apply_cors()
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()

                def do_GET(self) -> None:  # noqa: N802
                    if not self._check_loopback_host():
                        return
                    parsed = urlparse(self.path)
                    route, tok = self._extract_token(parsed.path)
                    if route == "/health":
                        self._send_json(
                            200,
                            {"ok": True, "service": "colabhub-web-bridge", "version": "1.7.10"},
                        )
                        return
                    if route == "/pair":
                        body = _render_pair_page_html(str(EXTENSION_DIR), bridge.base_url)
                        self.close_connection = True
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("X-Frame-Options", "DENY")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    if not bridge.verify_token(tok):
                        self._send_json(401, {"ok": False, "error": "Invalid or missing bridge token"})
                        return
                    if route == "/api/state":
                        self._send_json(200, bridge._manager.get_extension_state())
                        return
                    self._send_json(404, {"ok": False, "error": "Not found"})

                def do_POST(self) -> None:  # noqa: N802
                    if not self._check_loopback_host():
                        return
                    parsed = urlparse(self.path)
                    route, tok = self._extract_token(parsed.path)
                    if route == "/api/pair":
                        origin = (self.headers.get("Origin") or "").strip()
                        if origin and not _ALLOWED_PAIR_ORIGIN_RE.match(origin):
                            self._send_json(403, {"ok": False, "error": "Forbidden origin for pairing"})
                            return
                        if (self.headers.get("X-ColabHub-Extension") or "").strip() != "1":
                            self._send_json(403, {"ok": False, "error": "Missing extension pairing header"})
                            return
                        payload = self._read_body_dict()
                        if payload is None:
                            self._send_json(413, {"ok": False, "error": "Payload too large or invalid"})
                            return
                        redeemed = bridge.redeem_pair_nonce(str(payload.get("nonce") or ""))
                        if redeemed is None:
                            self._send_json(
                                401,
                                {"ok": False, "error": "配对凭证无效或已过期，请在 ColabHub 面板重新点击一键连接"},
                            )
                            return
                        redeemed["state"] = bridge._manager.get_extension_state()
                        bridge._manager.on_extension_paired(payload)
                        self._send_json(200, redeemed)
                        return
                    if not bridge.verify_token(tok):
                        self._send_json(401, {"ok": False, "error": "Invalid or missing bridge token"})
                        return
                    payload = self._read_body_dict()
                    if payload is None:
                        self._send_json(413, {"ok": False, "error": "Payload too large or invalid"})
                        return
                    if route == "/webhook":
                        res = bridge._manager.on_webhook(payload)
                        self._send_json(200, res)
                        return
                    if route == "/api/heartbeat":
                        res = bridge._manager.on_extension_heartbeat(payload)
                        self._send_json(200, res)
                        return
                    if route == "/api/acquired":
                        res = bridge._manager.on_extension_acquired(payload)
                        self._send_json(200, res)
                        return
                    if route == "/api/pause_human":
                        res = bridge._manager.on_extension_pause_human(payload)
                        self._send_json(200, res)
                        return
                    if route == "/api/resume":
                        res = bridge._manager.resume_after_human()
                        self._send_json(200, res)
                        return
                    if route == "/api/usage-event":
                        res = bridge._manager.on_extension_usage_event(payload)
                        self._send_json(200, res)
                        return
                    self._send_json(404, {"ok": False, "error": "Not found"})

            try:
                srv = _BridgeHTTPServer(("127.0.0.1", self._preferred_port), Handler)
            except OSError:
                srv = _BridgeHTTPServer(("127.0.0.1", 0), Handler)

            self._server = srv
            self._port = int(srv.server_address[1])
            self._thread = threading.Thread(
                target=srv.serve_forever,
                kwargs={"poll_interval": 0.3},
                name=f"colabhub-web-bridge-{self._port}",
                daemon=True,
            )
            self._thread.start()
            logger.info("Local Web Sniper bridge listening on http://127.0.0.1:%d", self._port)
            return self._port

    def stop(self) -> None:
        with self._lifecycle_lock:
            srv = self._server
            thread = self._thread
            self._server = None
            self._thread = None
            self._port = 0
            if srv is not None:
                try:
                    srv.shutdown()
                    srv.server_close()
                except Exception:
                    pass
            if thread is not None and thread.is_alive():
                try:
                    thread.join(timeout=2.0)
                except Exception:
                    pass


class WebSniperManager:
    """Route 1 Web Adopt watcher + companion Chrome extension / Webhook coordinator."""

    def __init__(
        self,
        engine: Any,
        *,
        watchdog_manager: Any = None,
        detached_jobs: Any = None,
        drive_mount_manager: Any = None,
        on_acquired: Optional[Callable[[dict[str, Any]], None]] = None,
        notify_fn: Callable[[str, str], None] = _send_macos_notification,
        list_assignments_fn: Callable[[str], Optional[list[Any]]] = _default_list_assignments,
        unassign_endpoint_fn: Callable[[str, str, str], bool] = _default_unassign_endpoint,
        auto_release_downgraded: bool = True,
        open_url_fn: Optional[Callable[[str, bool], bool]] = None,
        preferred_port: Optional[int] = None,
        auto_start_bridge: bool = True,
        sleep_fn: Callable[[float], None] = time.sleep,
        vram_stop_backoff_sec: tuple[float, ...] = (1.0, 2.0),
    ) -> None:
        self._engine = engine
        self._watchdog = watchdog_manager
        self._detached_jobs = detached_jobs
        self._drive_mount_manager = drive_mount_manager
        self._on_acquired = on_acquired
        self._notify_fn = notify_fn
        self._list_assignments_fn = list_assignments_fn
        self._unassign_endpoint_fn = unassign_endpoint_fn
        self._auto_release_downgraded = bool(auto_release_downgraded)
        self._sleep_fn = sleep_fn
        self._vram_stop_backoff_sec = tuple(vram_stop_backoff_sec)
        self._open_url_fn: Callable[[str, bool], bool] = (
            open_url_fn if open_url_fn is not None else _default_open_chrome_url
        )
        self._on_usage_event: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._run_id = 0
        self._watching = False
        self._account_id = ""
        self._account_label = ""
        self._targets_queue: list[dict[str, Any]] = []
        self._min_vram_gb: float = 0.0
        self._auto_reject_low_vram: bool = False
        self._vram_rejections: int = 0
        self._downgrade_releases: int = 0
        self._downgrade_release_retry_after: dict[str, float] = {}
        self._poll_interval: int = 8
        self._extension_interval: int = 30
        self._session_name: str = ""
        self._init_script: str = ""
        self._init_auto_stop: bool = False
        self._scheduled_start_at: str = ""
        self._off_peak_mode: str = "off"
        self._watchdog_preset: dict[str, Any] = {}
        self._drive_preset: dict[str, Any] = {}
        self._baseline_endpoints: set[str] = set()
        self._rejected_endpoints: set[str] = set()
        self._adopting_endpoints: set[str] = set()
        self._acquired_in_watch: bool = False
        self._checks: int = 0
        self._webhook_hits: int = 0
        self._last_webhook_at: str = ""
        self._last_webhook_summary: str = ""
        self._paused_human: bool = False
        self._paused_reason: str = ""
        self._status_text: str = "空闲（已就绪，等待网页端抢卡或 Webhook）"
        self._last_error: str = ""
        self._adopted_runtime: Optional[dict[str, Any]] = None
        self._logs: list[dict[str, Any]] = []
        self._start_params: dict[str, Any] = {}

        # Companion Chrome MV3 extension live telemetry
        self._ext_last_seen_mono: float = 0.0
        self._ext_last_seen_at: str = ""
        self._ext_state: str = "disconnected"
        self._ext_message: str = ""
        self._ext_attempt: int = 0
        self._ext_target: str = ""
        self._ext_tab_url: str = ""
        self._ext_version: str = ""
        self._recorded_miss_keys: set[tuple[str, int]] = set()
        self._logged_hb_keys: set[tuple[str, int, str]] = set()
        # Cached backend active runtimes snapshot for background-tab WS false-disconnect detection
        self._backend_cache_mono: float = 0.0
        self._backend_active_endpoints: list[str] = []
        self._backend_active_hardwares: list[str] = []
        self._backend_new_hardwares: list[str] = []
        self._backend_downgraded_hardwares: list[str] = []
        self._backend_has_new_gpu: bool = False

        self._preferred_port = preferred_port
        if auto_start_bridge:
            token, port = ensure_bridge_credentials(preferred_port=preferred_port)
            self._bridge = LocalWebBridgeServer(self, token=token, preferred_port=port)
            try:
                self._bridge.start()
            except Exception as exc:
                logger.warning("Failed starting local Web Sniper bridge: %s", exc)
        else:
            token, port = _read_bridge_credentials_readonly(preferred_port=preferred_port)
            self._bridge = LocalWebBridgeServer(self, token=token, preferred_port=port)

    def set_usage_event_hook(
        self, hook: Optional[Callable[[dict[str, Any]], dict[str, Any]]]
    ) -> None:
        self._on_usage_event = hook

    def on_extension_usage_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Forward passive Colab Web connect/disconnect lifecycle events to the machine usage ledger."""
        hook = self._on_usage_event
        if callable(hook):
            try:
                return hook(payload if isinstance(payload, dict) else {})
            except Exception as exc:
                logger.debug("Usage event hook error: %s", exc)
                return {"ok": False, "error": str(exc)}
        return {"ok": True, "ignored": True}

    def _state_file_path(self) -> Path:
        return get_data_dir() / "web_sniper_state.json"

    def _save_state(self) -> None:
        """Atomically persist web sniper watching state, baseline endpoints, and recent logs (no secrets)."""
        with self._lock:
            payload: dict[str, Any] = {
                "version": 1,
                "watching": bool(self._watching),
                "updated_at": time.time(),
                "params": dict(self._start_params),
                "account_id": self._account_id,
                "account_label": self._account_label,
                "targets_queue": list(self._targets_queue),
                "min_vram_gb": self._min_vram_gb,
                "auto_reject_low_vram": self._auto_reject_low_vram,
                "vram_rejections": self._vram_rejections,
                "downgrade_releases": self._downgrade_releases,
                "poll_interval": self._poll_interval,
                "extension_interval": self._extension_interval,
                "session_name": self._session_name,
                "init_script": self._init_script,
                "init_auto_stop": bool(self._init_auto_stop),
                "scheduled_start_at": self._scheduled_start_at,
                "off_peak_mode": self._off_peak_mode,
                "watchdog_preset": dict(self._watchdog_preset),
                "drive_preset": dict(self._drive_preset),
                "baseline_endpoints": sorted(self._baseline_endpoints),
                "rejected_endpoints": sorted(self._rejected_endpoints),
                "checks": self._checks,
                "webhook_hits": self._webhook_hits,
                "paused_human": self._paused_human,
                "paused_reason": self._paused_reason,
                "status_text": self._status_text,
                "last_error": self._last_error,
                "adopted_runtime": dict(self._adopted_runtime) if self._adopted_runtime else None,
                "logs": list(self._logs[:MAX_WEB_SNIPER_LOGS]),
            }
        try:
            atomic_write_json(self._state_file_path(), payload, mode=0o600)
        except Exception as exc:
            logger.debug("Skipping web_sniper_state.json write: %s", exc)

    def restore_from_disk(self, *, max_age_sec: float = 12 * 3600) -> dict[str, Any]:
        """Restore web sniper logs/state and silently resume active watch after reload/restart (no browser popup)."""
        path = self._state_file_path()
        if not path.is_file():
            return {"restored": False, "resumed": False}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.debug("Ignoring unreadable web_sniper_state.json: %s", exc)
            return {"restored": False, "resumed": False}
        if not isinstance(raw, dict):
            return {"restored": False, "resumed": False}

        saved_logs = [
            row
            for row in (raw.get("logs") or [])
            if isinstance(row, dict) and isinstance(row.get("message"), str)
        ][:MAX_WEB_SNIPER_LOGS]
        was_watching = bool(raw.get("watching"))
        updated_at = float(raw.get("updated_at") or 0.0)
        age = max(0.0, time.time() - updated_at) if updated_at > 0 else float("inf")

        with self._lock:
            if self._watching:
                return {"restored": False, "resumed": False, "reason": "already_watching"}
            self._logs = saved_logs
            self._checks = max(0, int(raw.get("checks") or 0))
            self._webhook_hits = max(0, int(raw.get("webhook_hits") or 0))
            self._vram_rejections = max(0, int(raw.get("vram_rejections") or 0))
            self._downgrade_releases = max(0, int(raw.get("downgrade_releases") or 0))
            self._status_text = str(raw.get("status_text") or self._status_text)
            self._last_error = scrub_secrets(str(raw.get("last_error") or ""), use_cache_only=True)
            self._adopted_runtime = (
                dict(raw["adopted_runtime"]) if isinstance(raw.get("adopted_runtime"), dict) else None
            )
            self._account_id = str(raw.get("account_id") or "")
            self._account_label = str(raw.get("account_label") or "")
            self._targets_queue = (
                list(raw["targets_queue"]) if isinstance(raw.get("targets_queue"), list) else []
            )
            self._start_params = dict(raw["params"]) if isinstance(raw.get("params"), dict) else {}

        if not was_watching:
            return {"restored": True, "resumed": False, "reason": "idle"}

        restored_off_peak = normalize_off_peak_mode(raw.get("off_peak_mode") or "off")
        has_future_sched = False
        raw_sched_check = str(raw.get("scheduled_start_at") or "").strip()
        if raw_sched_check:
            try:
                if datetime.fromisoformat(raw_sched_check.replace("Z", "+00:00")) > datetime.now(timezone.utc):
                    has_future_sched = True
            except ValueError:
                pass
        eff_max_age = (
            max(float(max_age_sec), 48.0 * 3600.0)
            if (restored_off_peak != "off" or has_future_sched)
            else float(max_age_sec)
        )
        if age > eff_max_age:
            with self._lock:
                self._watching = False
                self._status_text = "上次网页抢卡监听已超时未自动恢复"
            self._push_log("检测到上次网页抢卡监听距今已超时，已暂停自动恢复；如需继续请重新点击启动", "warn")
            self._save_state()
            return {"restored": True, "resumed": False, "reason": "stale"}

        try:
            aid, alabel = self._resolve_account(str(raw.get("account_id") or ""))
            targets = list(raw.get("targets_queue") or [])
            if not targets:
                p = raw.get("params") or {}
                targets = parse_target_chain(
                    str(p.get("accelerator") or "A100"),
                    high_mem=bool(p.get("high_mem", False)),
                    fallback_accelerators=p.get("fallback_accelerators", ""),
                )
        except Exception as exc:
            with self._lock:
                self._watching = False
            self._push_log(f"重启恢复网页抢卡监听失败：{exc}", "warn")
            self._save_state()
            return {"restored": True, "resumed": False, "reason": str(exc)}

        sched_dt: Optional[datetime] = None
        raw_sched = str(raw.get("scheduled_start_at") or "").strip()
        if raw_sched:
            try:
                cand_dt = datetime.fromisoformat(raw_sched.replace("Z", "+00:00"))
                if cand_dt > datetime.now(timezone.utc):
                    sched_dt = cand_dt
            except ValueError:
                sched_dt = None

        chain_label = " → ".join(t["accelerator"] for t in targets)
        with self._lock:
            self._stop_event.set()
            self._run_id += 1
            my_run_id = self._run_id
            my_stop = threading.Event()
            my_wake = threading.Event()
            self._stop_event = my_stop
            self._wake_event = my_wake
            self._watching = True
            self._account_id = aid
            self._account_label = alabel
            self._targets_queue = targets
            self._min_vram_gb = float(raw.get("min_vram_gb") or 0.0)
            self._auto_reject_low_vram = bool(raw.get("auto_reject_low_vram", False))
            self._poll_interval = max(
                MIN_WEB_POLL_SEC, min(MAX_WEB_POLL_SEC, int(raw.get("poll_interval") or 8))
            )
            self._extension_interval = max(20, min(300, int(raw.get("extension_interval") or 30)))
            self._session_name = str(raw.get("session_name") or "")
            self._init_script = str(raw.get("init_script") or "")
            self._init_auto_stop = bool(raw.get("init_auto_stop", False))
            self._scheduled_start_at = sched_dt.isoformat() if sched_dt else ""
            self._off_peak_mode = restored_off_peak
            self._watchdog_preset = (
                dict(raw["watchdog_preset"]) if isinstance(raw.get("watchdog_preset"), dict) else {}
            )
            self._drive_preset = (
                dict(raw["drive_preset"]) if isinstance(raw.get("drive_preset"), dict) else {}
            )
            self._baseline_endpoints = {str(x) for x in (raw.get("baseline_endpoints") or []) if x}
            self._rejected_endpoints = {str(x) for x in (raw.get("rejected_endpoints") or []) if x}
            self._paused_human = bool(raw.get("paused_human", False))
            self._paused_reason = str(raw.get("paused_reason") or "")
            self._acquired_in_watch = False
            self._status_text = (
                f"已自动恢复网页抢卡接管监听（目标 {chain_label} · 账号 {alabel}）"
            )

        self._push_log(
            f"插件重载/重启后已自动恢复网页抢卡监听：目标 {chain_label} · 账号 {alabel}（已保留 {len(self._baseline_endpoints)} 台基线过滤）",
            "info",
        )
        self._save_state()
        threading.Thread(
            target=self._watch_worker,
            args=(my_run_id, my_stop, my_wake, sched_dt),
            name=f"colabhub-web-adopt-{my_run_id}",
            daemon=True,
        ).start()
        return {"restored": True, "resumed": True}

    def set_dependencies(
        self,
        *,
        watchdog_manager: Any = None,
        detached_jobs: Any = None,
        drive_mount_manager: Any = None,
    ) -> None:
        if watchdog_manager is not None:
            self._watchdog = watchdog_manager
        if detached_jobs is not None:
            self._detached_jobs = detached_jobs
        if drive_mount_manager is not None:
            self._drive_mount_manager = drive_mount_manager

    def _ensure_bridge_token_initialized(self) -> str:
        tok = self._bridge.token
        if tok:
            return tok
        token, port = ensure_bridge_credentials(preferred_port=self._preferred_port)
        self._bridge.set_token(token)
        if not self._bridge.running:
            self._bridge._preferred_port = port
        return token

    def ensure_bridge_running(self) -> int:
        self._ensure_bridge_token_initialized()
        if not self._bridge.running:
            return self._bridge.start()
        return self._bridge.port

    def shutdown(self) -> None:
        """Graceful exit/hot-reload: stop local worker & bridge WITHOUT wiping watching=True on disk."""
        with self._lock:
            self._run_id += 1
            self._stop_event.set()
            self._wake_event.set()
            self._watching = False
        self._bridge.stop()

    def _push_log(
        self,
        message: str,
        level: str = "info",
        *,
        hardware: str = "",
        hardwares: Optional[list[str]] = None,
        attempt: Optional[int] = None,
        account: str = "",
    ) -> None:
        safe_message = scrub_secrets(str(message or ""), use_cache_only=True)
        now_local = datetime.now().astimezone()
        ts = now_local.strftime("%H:%M:%S")
        date_str = now_local.strftime("%Y-%m-%d")
        with self._lock:
            eff_hws: list[str] = []
            if hardwares:
                eff_hws = [str(h) for h in hardwares if str(h).strip()]
            elif hardware:
                eff_hws = [str(hardware)]
            elif self._targets_queue:
                eff_hws = [str(t.get("accelerator") or "") for t in self._targets_queue if t.get("accelerator")]
            elif self._ext_target:
                eff_hws = [str(self._ext_target)]
            eff_acct = (account or self._account_label or "").strip()
            eff_attempt = attempt if attempt is not None else (self._ext_attempt if self._ext_attempt > 0 else None)
            primary_hw = eff_hws[0] if eff_hws else ""
            row: dict[str, Any] = {"time": ts, "date": date_str, "level": level, "message": safe_message}
            if primary_hw:
                row["hardware"] = primary_hw
            self._logs.insert(0, row)
            del self._logs[MAX_WEB_SNIPER_LOGS:]
        try:
            append_sniper_log(
                safe_message,
                level=level,
                mode="web",
                hardware=hardware,
                hardwares=eff_hws or None,
                attempt=eff_attempt,
                account=eff_acct,
                ts_dt=now_local,
            )
        except Exception as exc:
            logger.debug("Skipping web sniper_logs append: %s", exc)
        append_hub_log(level, "web_sniper", safe_message)

    def _resolve_account(self, account: str = "") -> tuple[str, str]:
        settings = load_settings()
        aid = resolve_account_id(settings, account, strict=bool((account or "").strip()))
        if not aid:
            aid = get_active_account_id(settings)
        if not aid:
            raise ValueError("尚未登录 Google Colab 账号，请先完成 OAuth 授权")
        entry = (settings.get("accounts") or {}).get(aid) or {}
        lbl = str(entry.get("label") or entry.get("email") or aid)
        return aid, lbl

    def reload_credentials_from_settings(self) -> None:
        """Reload bridge token/port after set_data_dir() is configured in server.main()."""
        token, port = ensure_bridge_credentials(preferred_port=self._preferred_port)
        self._bridge.set_token(token)
        if not self._bridge.running:
            self._bridge._preferred_port = port

    def clear_endpoint(self, endpoint: str) -> None:
        """Clear adopted-runtime latch when an endpoint is stopped so future runs stay fresh."""
        ep = (endpoint or "").strip()
        if not ep:
            return
        with self._lock:
            aid = self._account_id
            expanded = _expand_endpoint_ids(ep, account_id=aid)
            self._baseline_endpoints -= expanded
            self._rejected_endpoints -= expanded
            self._backend_cache_mono = 0.0
            if self._adopted_runtime:
                ad_ep = str(self._adopted_runtime.get("endpoint") or "")
                ad_rn = str(self._adopted_runtime.get("runtime_name") or "")
                if (ad_ep and ad_ep in expanded) or (ad_rn and ad_rn in expanded):
                    self._adopted_runtime = None
                    self._acquired_in_watch = False

    def get_bridge_credentials(self) -> dict[str, Any]:
        """Return full loopback bridge credentials (intended ONLY for App-Only UI tools)."""
        self.ensure_bridge_running()
        with self._lock:
            base_url = self._bridge.base_url
            tok = self._bridge.token
            webhook_url = f"{base_url}/webhook/{tok}" if (base_url and tok) else ""
            return {
                "ok": True,
                "bridge_running": self._bridge.running,
                "bridge_port": self._bridge.port,
                "bridge_url": base_url,
                "bridge_token": tok,
                "bridge_token_masked": mask_token(tok),
                "webhook_url": webhook_url,
            }

    def rotate_token(self, *, include_secrets: bool = False) -> dict[str, Any]:
        new_token, port = ensure_bridge_credentials(rotate=True, preferred_port=self._preferred_port)
        self._bridge.set_token(new_token)
        if not self._bridge.running:
            self._bridge._preferred_port = port
        self._push_log("已轮换本地 Web 桥接鉴权 Token，旧 Webhook URL 已立即失效", "warn")
        return {"ok": True, **self.get_status(include_secrets=include_secrets)}

    def is_watching(self) -> bool:
        with self._lock:
            return self._watching

    def is_extension_connected(self) -> bool:
        with self._lock:
            return (
                self._ext_last_seen_mono > 0
                and (time.monotonic() - self._ext_last_seen_mono) <= EXTENSION_HEARTBEAT_TTL_SEC
            )

    def on_extension_paired(self, payload: dict[str, Any]) -> None:
        ver = str(payload.get("extension_version") or "").strip()[:24]
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._ext_last_seen_mono = time.monotonic()
            self._ext_last_seen_at = now_iso
            self._ext_state = "sniping" if self._watching else "idle"
            self._ext_message = "Chrome 伴生扩展已完成自动配对"
            if ver:
                self._ext_version = ver
        self._push_log("Chrome 伴生扩展已完成一次性免复制配对并上线", "info")

    def launch_chrome_auto_pair(
        self,
        *,
        autostart: bool = True,
        background: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Issue a short-lived loopback pairing nonce and open Chrome to wake/pair the extension."""
        self.ensure_bridge_running()
        nonce = self._bridge.issue_pair_nonce(autostart=autostart)
        pair_url = f"{self._bridge.base_url}/pair#nonce={nonce}&autostart={'1' if autostart else '0'}"
        ext_online = self.is_extension_connected()
        bg = ext_online if background is None else bool(background)
        launched = False
        try:
            launched = bool(self._open_url_fn(pair_url, bg))
        except Exception as exc:
            logger.debug("launch_chrome_auto_pair open failed: %s", exc)
        if launched:
            self._push_log(
                "已静默唤醒 Chrome 伴生扩展开始抢卡"
                if bg
                else "已在 Chrome 打开一键自动配对页（已装扩展将自动同步 Token 并开抢；未装则显示 10 秒加载指引）",
                "info",
            )
        return {
            "ok": True,
            "launched": launched,
            "background": bg,
            "extension_connected": ext_online,
            "pair_page": f"{self._bridge.base_url}/pair",
        }

    def start_watch(
        self,
        *,
        accelerator: str = "A100",
        fallback_accelerators: Any = "",
        high_mem: bool = False,
        min_vram_gb: float = 0.0,
        auto_reject_low_vram: bool = False,
        poll_interval: int = 8,
        extension_interval: int = 30,
        account: str = "",
        session_name: str = "",
        start_at: str = "",
        off_peak_mode: str = "off",
        init_script: str = "",
        init_auto_stop: bool = False,
        max_runtime_minutes: Optional[int] = None,
        idle_stop_minutes: Optional[int] = None,
        spending_cap_cu: Optional[float] = None,
        keep_paths: str = "",
        keep_dest_dir: str = "",
        keep_local_dir: str = "",
        auto_mount_drive: bool = False,
        drive_mount_path: str = "/content/drive",
        drive_read_only: Optional[bool] = None,
        drive_account: str = "",
        drive_mode: str = "auto",
        auto_launch_chrome: bool = False,
    ) -> dict[str, Any]:
        self.ensure_bridge_running()
        targets = parse_target_chain(
            accelerator or "A100", high_mem=high_mem, fallback_accelerators=fallback_accelerators
        )
        clamped_poll = max(MIN_WEB_POLL_SEC, min(MAX_WEB_POLL_SEC, int(poll_interval or 8)))
        clamped_ext_iv = max(20, min(300, int(extension_interval or 30)))
        vram_floor = round(max(0.0, min(512.0, float(min_vram_gb or 0.0))), 1)
        sched_dt = parse_scheduled_start(start_at)
        eff_off_peak_mode = normalize_off_peak_mode(off_peak_mode)
        aid, alabel = self._resolve_account(account)

        # Snapshot existing endpoints (with dual-key expansion) so pre-existing runtimes are not mistakenly re-adopted.
        # Fail closed if list_assignments fails so we never silently treat existing VMs as new.
        existing = self._list_assignments_fn(aid)
        if existing is None:
            raise RuntimeError("查询云端存量实例失败，无法安全建立基线，请检查网络连接或账号授权后重试")
        baseline: set[str] = set()
        for a in existing:
            ep = str(getattr(a, "endpoint", "") or "").strip()
            rn = str(getattr(a, "runtime_name", "") or "").strip()
            if ep or rn:
                baseline.update(_expand_endpoint_ids(ep, rn, account_id=aid))

        wd_preset: dict[str, Any] = {}
        if max_runtime_minutes is not None and int(max_runtime_minutes) > 0:
            wd_preset["max_runtime_minutes"] = int(max_runtime_minutes)
        if idle_stop_minutes is not None and int(idle_stop_minutes) > 0:
            wd_preset["idle_stop_minutes"] = int(idle_stop_minutes)
        if spending_cap_cu is not None and float(spending_cap_cu) > 0:
            wd_preset["spending_cap_cu"] = round(float(spending_cap_cu), 2)
        if (keep_paths or "").strip():
            wd_preset["keep_paths"] = keep_paths.strip()
        if (keep_dest_dir or "").strip():
            wd_preset["keep_dest_dir"] = keep_dest_dir.strip()
        if (keep_local_dir or "").strip():
            wd_preset["keep_local_dir"] = keep_local_dir.strip()

        drv_preset: dict[str, Any] = (
            {
                "enabled": True,
                "mount_path": (drive_mount_path or "/content/drive").strip() or "/content/drive",
                "read_only": None if drive_read_only is None else bool(drive_read_only),
                "drive_account": (drive_account or "").strip(),
                "mode": (drive_mode or "auto").strip().lower() or "auto",
            }
            if auto_mount_drive
            else {}
        )

        chain_label = " → ".join(t["accelerator"] for t in targets)
        with self._lock:
            self._stop_event.set()
            self._run_id += 1
            my_run_id = self._run_id
            my_stop = threading.Event()
            my_wake = threading.Event()
            self._stop_event = my_stop
            self._wake_event = my_wake
            self._watching = True
            self._account_id = aid
            self._account_label = alabel
            self._targets_queue = list(targets)
            self._min_vram_gb = vram_floor
            self._auto_reject_low_vram = bool(auto_reject_low_vram) and vram_floor > 0
            self._vram_rejections = 0
            self._downgrade_releases = 0
            self._downgrade_release_retry_after.clear()
            self._poll_interval = clamped_poll
            self._extension_interval = clamped_ext_iv
            self._session_name = (session_name or "").strip()
            self._init_script = (init_script or "").strip()
            self._init_auto_stop = bool(init_auto_stop) and bool(self._init_script)
            self._scheduled_start_at = sched_dt.isoformat() if sched_dt else ""
            self._off_peak_mode = eff_off_peak_mode
            self._watchdog_preset = wd_preset
            self._drive_preset = drv_preset
            self._baseline_endpoints = set(baseline)
            self._rejected_endpoints = set()
            self._acquired_in_watch = False
            self._checks = 0
            self._paused_human = False
            self._paused_reason = ""
            self._last_error = ""
            self._adopted_runtime = None
            self._recorded_miss_keys.clear()
            self._logged_hb_keys.clear()
            self._backend_cache_mono = 0.0
            self._backend_active_endpoints = []
            self._backend_active_hardwares = []
            self._backend_new_hardwares = []
            self._backend_downgraded_hardwares = []
            self._backend_has_new_gpu = False
            self._status_text = (
                f"已预约网页抢卡接管（{sched_dt.astimezone().strftime('%H:%M:%S')} 开始 · {chain_label}）"
                if sched_dt
                else f"网页抢卡接管监听中（目标 {chain_label} · 账号 {alabel} · 已过滤 {len(existing)} 台存量实例）"
            )
            self._start_params = {
                "accelerator": targets[0]["accelerator"],
                "fallback_accelerators": (
                    fallback_accelerators
                    if isinstance(fallback_accelerators, str)
                    else ",".join(str(x).strip() for x in (fallback_accelerators or []) if str(x).strip())
                ),
                "high_mem": bool(high_mem),
            }

        extras: list[str] = [f"Webhook {self._bridge.base_url}/webhook/***"]
        if vram_floor > 0:
            extras.append(
                f"显存验收 ≥{vram_floor:g}GB（{'自动释放降级卡' if self._auto_reject_low_vram else '仅告警保留'}）"
            )
        if wd_preset:
            extras.append("接管后自动挂 Watchdog")
        if self._init_script:
            extras.append("含接管后初始化脚本")
        self._push_log(
            f"已启动网页抢卡自动接管：目标 {chain_label} · 账号 {alabel} · {' · '.join(extras)}"
        )
        self._save_state()

        threading.Thread(
            target=self._watch_worker,
            args=(my_run_id, my_stop, my_wake, sched_dt),
            name=f"colabhub-web-adopt-{my_run_id}",
            daemon=True,
        ).start()
        chrome_launch = None
        if auto_launch_chrome:
            chrome_launch = self.launch_chrome_auto_pair(
                autostart=True,
                background=self.is_extension_connected(),
            )
        return {"ok": True, "chrome_launch": chrome_launch, **self.get_status()}

    def stop_watch(self) -> dict[str, Any]:
        with self._lock:
            was = self._watching
            self._run_id += 1
            self._stop_event.set()
            self._wake_event.set()
            self._watching = False
            self._acquired_in_watch = False
            self._scheduled_start_at = ""
            self._paused_human = False
            self._paused_reason = ""
            self._recorded_miss_keys.clear()
            self._logged_hb_keys.clear()
            self._backend_cache_mono = 0.0
            self._backend_active_endpoints = []
            self._backend_active_hardwares = []
            self._backend_new_hardwares = []
            self._backend_downgraded_hardwares = []
            self._backend_has_new_gpu = False
            if was:
                self._status_text = "已手动停止网页抢卡监听"
        if was:
            self._push_log("已停止网页抢卡自动接管监听")
        self._save_state()
        return {"ok": True, **self.get_status()}

    def resume_after_human(self) -> dict[str, Any]:
        with self._lock:
            self._paused_human = False
            self._paused_reason = ""
            if self._watching:
                self._status_text = f"人工验证已确认，继续监听网页抢卡（{self._account_label}）"
            self._wake_event.set()
        self._push_log("用户已确认完成浏览器登录/验证，恢复网页抢卡与自动接管", "info")
        self._save_state()
        return {"ok": True, **self.get_status()}

    def _run_post_adopt_pipeline(
        self,
        assignment: Any,
        *,
        account_id: str,
        account_label: str,
        session_name: str,
        min_vram_gb: float,
        auto_reject_low_vram: bool,
        watchdog_preset: dict[str, Any],
        init_script: str,
        source: str,
        drive_preset: Optional[dict[str, Any]] = None,
        init_auto_stop: bool = False,
    ) -> tuple[Optional[dict[str, Any]], bool]:
        """Adopt a browser assignment, probe specs/VRAM, inject secrets, configure watchdog & init script.

        Returns `(adopted_info_or_none, rejected_for_vram)`.
        """
        ep = str(getattr(assignment, "endpoint", "") or "").strip()
        rn = str(getattr(assignment, "runtime_name", "") or "").strip()
        ep_ids = _expand_endpoint_ids(ep, rn, account_id=account_id)
        with self._lock:
            if ep_ids and any(
                (_expand_endpoint_ids(active_ep, account_id=account_id) & ep_ids)
                for active_ep in self._adopting_endpoints
            ):
                self._push_log(f"实例 {ep} 正在接管中，跳过重复并发触发", "info")
                return None, False
            if ep:
                self._adopting_endpoints.add(ep)
        try:
            # Check BEFORE adopt_web_assignment whether this endpoint is already managed in StateStore
            was_already_managed = False
            try:
                store_fn = getattr(self._engine, "_state_store", None)
                if callable(store_fn):
                    store = store_fn(account_id)
                    sessions = store.list() if hasattr(store, "list") else {}
                    if isinstance(sessions, dict):
                        for existing_sess in sessions.values():
                            s_ep = str(getattr(existing_sess, "endpoint", "") or "").strip()
                            s_rn = str(getattr(existing_sess, "runtime_name", "") or "").strip()
                            if _expand_endpoint_ids(s_ep, s_rn, account_id=account_id) & ep_ids:
                                was_already_managed = True
                                break
            except Exception:
                pass

            hw = hardware_label(getattr(getattr(assignment, "accelerator", None), "value", "CPU"))
            self._push_log(
                f"发现网页端新实例 {hw} ({ep})（触发来源：{source}），开始自动接管与硬件验收…",
                "info",
            )
            sess, specs = self._engine.adopt_web_assignment(
                assignment,
                preferred_name=session_name,
                inject_secrets=True,
                probe_specs=True,
                account=account_id,
            )
            mark_endpoint_active(sess.endpoint, account_id=account_id)

            vram_gb: Optional[float] = None
            if isinstance(specs, dict):
                raw_v = specs.get("gpu_vram_total_gb")
                if isinstance(raw_v, (int, float)) and raw_v > 0:
                    vram_gb = float(raw_v)

            def _is_leased_now() -> bool:
                try:
                    from gpu_leases import GpuLeaseManager

                    leases = GpuLeaseManager().list_leases(
                        account_id=account_id, filter_by_account=True
                    )
                    if isinstance(leases, dict):
                        check_ids = ep_ids | _expand_endpoint_ids(
                            str(getattr(sess, "endpoint", "") or ""),
                            str(getattr(sess, "runtime_name", "") or rn),
                            account_id=account_id,
                        )
                        for lep, lentry in leases.items():
                            lrn = (
                                str(lentry.get("runtime_name") or "")
                                if isinstance(lentry, dict)
                                else ""
                            )
                            if _expand_endpoint_ids(str(lep or ""), lrn, account_id=account_id) & check_ids:
                                return True
                except Exception:
                    pass
                return False

            vram_warning = ""
            if min_vram_gb > 0 and not vram_meets_minimum(vram_gb, min_vram_gb):
                actual_str = f"{vram_gb:.1f} GB" if vram_gb is not None else "未知"
                if auto_reject_low_vram and not was_already_managed and not _is_leased_now():
                    stop_ok = False
                    last_stop_exc: Optional[Exception] = None
                    backoff_delays = self._vram_stop_backoff_sec
                    for attempt_idx in range(3):
                        try:
                            self._engine.stop_runtime(sess.endpoint, account=account_id)
                            stop_ok = True
                            break
                        except Exception as stop_exc:
                            last_stop_exc = stop_exc
                            if attempt_idx < 2:
                                delay = (
                                    backoff_delays[attempt_idx]
                                    if attempt_idx < len(backoff_delays)
                                    else 2.0
                                )
                                if delay > 0:
                                    self._sleep_fn(delay)

                    if stop_ok:
                        with self._lock:
                            self._vram_rejections += 1
                            self._rejected_endpoints.update(
                                ep_ids | _expand_endpoint_ids(sess.endpoint, rn, account_id=account_id)
                            )
                            self._backend_cache_mono = 0.0
                        self._push_log(
                            f"显存验收未通过：{hw} 实测 {actual_str} < {min_vram_gb:g} GB，已自动释放降级实例 {sess.endpoint} 并继续等待",
                            "warn",
                        )
                        self._save_state()
                        return None, True

                    safe_stop_err = scrub_secrets(
                        str(last_stop_exc or "unknown"), use_cache_only=True
                    )[:180]
                    halt_err = (
                        f"显存验收未通过（{hw} 实测 {actual_str} < {min_vram_gb:g} GB），"
                        f"但连续 3 次自动释放降级实例 {sess.endpoint} 均失败（{safe_stop_err}）。"
                        "为防止重复开卡与计费泄漏，已立即停止网页抢卡监听，请手动检查并停止该实例！"
                    )
                    with self._lock:
                        self._watching = False
                        self._run_id += 1
                        self._stop_event.set()
                        self._wake_event.set()
                        self._backend_cache_mono = 0.0
                        self._last_error = halt_err[:260]
                        self._status_text = (
                            f"已自动停止：释放低显存实例 {sess.endpoint} 失败，请手动停机防扣费"
                        )
                    self._push_log(halt_err, "error")
                    self._save_state()
                    self._notify_fn(
                        "ColabHub 告警：低显存 GPU 释放失败，已停止网页抢卡",
                        f"实例 {sess.endpoint} ({hw} {actual_str}) 连续 3 次自动停机失败，请立即手动停止以防持续扣费！",
                    )
                    return None, True
                if auto_reject_low_vram and (was_already_managed or _is_leased_now()):
                    vram_warning = (
                        f"显存 {actual_str} 低于目标 {min_vram_gb:g} GB（实例已由 ColabHub 托管或持有 GPU 租约，已跳过自动停机保护）"
                    )
                    self._push_log(vram_warning, "warn")
                else:
                    vram_warning = f"显存 {actual_str} 低于目标 {min_vram_gb:g} GB（已按保守模式保留）"
                    self._push_log(vram_warning, "warn")

            # Auto-Mount Drive (Zero-browser DriveFS / RO / cross-account) BEFORE watchdog & init script
            drive_meta: dict[str, Any] = {}
            drv = dict(drive_preset or {})
            if drv.get("enabled") and self._drive_mount_manager is not None:
                try:
                    dres = self._drive_mount_manager.start_mount(
                        session=sess.name or sess.endpoint,
                        mount_path=str(drv.get("mount_path") or "/content/drive"),
                        account=account_id,
                        mode=str(drv.get("mode") or "auto"),
                        read_only=drv.get("read_only"),
                        drive_account=str(drv.get("drive_account") or ""),
                    )
                    if dres.get("status") == "mounted":
                        drive_meta["drive_mounted"] = str(dres.get("mount_path") or "/content/drive")
                        drive_meta["drive_read_only"] = bool(dres.get("read_only", False))
                        drive_meta["drive_account"] = str(dres.get("drive_account") or "")
                        self._push_log(
                            f"已为接管实例 {sess.name} 自动挂载 Google Drive：{drive_meta['drive_mounted']}/MyDrive"
                            f"（{'只读 RO' if drive_meta['drive_read_only'] else '读写 RW'}）",
                            "info",
                        )
                    else:
                        drive_meta["drive_status"] = str(dres.get("status") or "pending")
                        self._push_log(f"接管后自动挂载 Drive 状态：{drive_meta['drive_status']}", "warn")
                except Exception as drv_exc:
                    safe_drv_err = scrub_secrets(str(drv_exc), use_cache_only=True)
                    drive_meta["drive_error"] = safe_drv_err[:180]
                    self._push_log(f"接管后自动挂载 Drive 失败（实例已保留）：{safe_drv_err[:160]}", "warn")

            # Auto-attach Cloud Watchdog if configured
            watchdog_applied = False
            watchdog_error = ""
            if watchdog_preset and self._watchdog is not None:
                try:
                    self._watchdog.configure(
                        session=sess.endpoint,
                        account=account_id,
                        **watchdog_preset,
                    )
                    watchdog_applied = True
                    self._push_log(f"已为接管实例 {sess.name} 自动部署云端看门狗与保护策略", "info")
                except Exception as wd_exc:
                    watchdog_error = scrub_secrets(str(wd_exc), use_cache_only=True)[:180]
                    self._push_log(f"自动挂载看门狗失败（实例已保留）：{watchdog_error[:160]}", "warn")

            # Auto-run init script as detached background job if configured
            init_meta: dict[str, Any] = {}
            if init_script:
                try:
                    if self._detached_jobs is not None:
                        job = self._detached_jobs.start_job(
                            command=init_script,
                            label="web-sniper-init",
                            session=sess.name,
                            auto_create=False,
                            auto_stop_on_complete=bool(init_auto_stop),
                            account=account_id,
                        )
                        init_meta = {
                            "init_job_id": job["job_id"],
                            "init_status": "running",
                            "init_auto_stop": bool(init_auto_stop),
                        }
                        self._push_log(
                            f"已自动启动接管后初始化长任务：{job['job_id']}{'（完结自动停机）' if init_auto_stop else ''}",
                            "info",
                        )
                    elif hasattr(self._engine, "run_shell"):
                        res = self._engine.run_shell(
                            command=init_script,
                            session=sess.name,
                            auto_create=False,
                            timeout=90,
                            account=account_id,
                        )
                        init_meta = {"init_status": "ok" if res.get("ok") else "error"}
                except Exception as init_exc:
                    safe_init_err = scrub_secrets(str(init_exc), use_cache_only=True)
                    self._push_log(f"接管后初始化脚本启动失败：{safe_init_err[:160]}", "warn")
                    init_meta = {"init_status": "error", "init_error": safe_init_err[:160]}

            shape_lbl = shape_display_label(sess.machine_shape)
            adopted = {
                "session": sess.name,
                "endpoint": sess.endpoint,
                "runtime_name": str(getattr(sess, "runtime_name", "") or rn),
                "hardware": hardware_label(sess.accelerator),
                "shape": shape_lbl,
                "high_mem": shape_lbl == "High-RAM",
                "account_id": account_id,
                "account_label": account_label,
                "vram_gb": round(vram_gb, 1) if vram_gb is not None else None,
                "gpu_name": specs.get("gpu_name") if isinstance(specs, dict) else None,
                "region": specs.get("region") if isinstance(specs, dict) else None,
                **({"specs": dict(specs)} if isinstance(specs, dict) and specs else {}),
                "web_url": build_colab_web_url(sess.endpoint),
                "source": source,
                "watchdog_applied": watchdog_applied,
                **({"watchdog_error": watchdog_error} if watchdog_error else {}),
                "vram_warning": vram_warning,
                "acquired_at": datetime.now(timezone.utc).isoformat(),
                **drive_meta,
                **init_meta,
            }
            vram_note = f" · 显存 {vram_gb:.1f} GB" if vram_gb is not None else ""
            self._push_log(
                f"网页抢卡接管成功：{adopted['hardware']} / {adopted['shape']}{vram_note} -> {sess.name} ({account_label})",
                "success",
            )
            self._notify_fn(
                "ColabHub 网页抢卡已自动接管",
                f"已无缝接管 {adopted['hardware']}{vram_note} ({sess.name})，可直接在控制台/SSH 使用！",
            )
            return adopted, False
        finally:
            if ep:
                with self._lock:
                    self._adopting_endpoints.discard(ep)

    def adopt_now(
        self,
        *,
        account: str = "",
        session_name: str = "",
        min_vram_gb: float = 0.0,
        auto_reject_low_vram: bool = False,
        init_script: str = "",
        init_auto_stop: bool = False,
        max_runtime_minutes: Optional[int] = None,
        idle_stop_minutes: Optional[int] = None,
        spending_cap_cu: Optional[float] = None,
        keep_paths: str = "",
        keep_dest_dir: str = "",
        keep_local_dir: str = "",
        auto_mount_drive: bool = False,
        drive_mount_path: str = "/content/drive",
        drive_read_only: Optional[bool] = None,
        drive_account: str = "",
        drive_mode: str = "auto",
        only_unmanaged: bool = False,
        owner: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        """Scan current cloud assignments immediately and adopt any unmanaged browser runtime."""
        aid, alabel = self._resolve_account(account)
        assignments = self._list_assignments_fn(aid)
        if assignments is None:
            raise RuntimeError("查询云端活跃实例失败，请检查网络连接或账号授权状态")
        if not assignments:
            raise RuntimeError(f"账号 {alabel} 当前在 Colab 云端没有运行中的实例，请先在浏览器连接后再接管")

        local_eps: set[str] = set()
        try:
            store = self._engine._state_store(aid)
            for s in store.list().values():
                s_ep = str(getattr(s, "endpoint", "") or "").strip()
                s_rn = str(getattr(s, "runtime_name", "") or "").strip()
                if s_ep or s_rn:
                    local_eps.update(_expand_endpoint_ids(s_ep, s_rn, account_id=aid))
        except Exception:
            pass

        def _is_in_local(a: Any) -> bool:
            a_ep = str(getattr(a, "endpoint", "") or "").strip()
            a_rn = str(getattr(a, "runtime_name", "") or "").strip()
            return bool(_expand_endpoint_ids(a_ep, a_rn, account_id=aid) & local_eps)

        # Prefer unadopted browser `[?]` assignments; only fall back to managed assignment on explicit manual click.
        candidates = [a for a in assignments if not _is_in_local(a)]
        selected_already_managed = False
        if not candidates:
            if only_unmanaged:
                return {"ok": True, "adopted": None, "skipped_already_managed": True, **self.get_status()}
            target_assignment = assignments[0]
            selected_already_managed = True
        else:
            candidates.sort(
                key=lambda a: (
                    0
                    if hardware_label(getattr(getattr(a, "accelerator", None), "value", "CPU")) != "CPU"
                    else 1
                )
            )
            target_assignment = candidates[0]

        # Enforce GPU lease lock before mutating Watchdog / running init_script / re-adopting
        target_ep = str(getattr(target_assignment, "endpoint", "") or "").strip()
        target_rn = str(getattr(target_assignment, "runtime_name", "") or "").strip()
        target_ids = _expand_endpoint_ids(target_ep, target_rn, account_id=aid)
        if selected_already_managed or target_ids:
            try:
                from gpu_leases import GpuLeaseManager

                lease_mgr = GpuLeaseManager()
                for check_id in sorted(target_ids):
                    lease_mgr.check_mutation_allowed(
                        check_id,
                        caller_owner=owner,
                        force=force,
                        action_label="重新接管/变更配置",
                    )
            except RuntimeError:
                raise
            except Exception:
                pass

        wd_preset: dict[str, Any] = {}
        if max_runtime_minutes is not None and int(max_runtime_minutes) > 0:
            wd_preset["max_runtime_minutes"] = int(max_runtime_minutes)
        if idle_stop_minutes is not None and int(idle_stop_minutes) > 0:
            wd_preset["idle_stop_minutes"] = int(idle_stop_minutes)
        if spending_cap_cu is not None and float(spending_cap_cu) > 0:
            wd_preset["spending_cap_cu"] = round(float(spending_cap_cu), 2)
        if (keep_paths or "").strip():
            wd_preset["keep_paths"] = keep_paths.strip()
        if (keep_dest_dir or "").strip():
            wd_preset["keep_dest_dir"] = keep_dest_dir.strip()
        if (keep_local_dir or "").strip():
            wd_preset["keep_local_dir"] = keep_local_dir.strip()

        drv_preset: dict[str, Any] = (
            {
                "enabled": True,
                "mount_path": (drive_mount_path or "/content/drive").strip() or "/content/drive",
                "read_only": None if drive_read_only is None else bool(drive_read_only),
                "drive_account": (drive_account or "").strip(),
                "mode": (drive_mode or "auto").strip().lower() or "auto",
            }
            if auto_mount_drive
            else {}
        )

        # NEVER allow auto_reject_low_vram termination on an already-managed endpoint
        eff_auto_reject = False if selected_already_managed else bool(auto_reject_low_vram)
        adopted, was_rejected = self._run_post_adopt_pipeline(
            target_assignment,
            account_id=aid,
            account_label=alabel,
            session_name=(session_name or "").strip(),
            min_vram_gb=float(min_vram_gb or 0.0),
            auto_reject_low_vram=eff_auto_reject,
            watchdog_preset=wd_preset,
            init_script=(init_script or "").strip(),
            source="manual_adopt_now",
            drive_preset=drv_preset,
            init_auto_stop=bool(init_auto_stop),
        )
        if was_rejected:
            return {"ok": False, "rejected_for_vram": True, "already_adopting": False, **self.get_status()}
        if adopted is None:
            return {"ok": False, "rejected_for_vram": False, "already_adopting": True, **self.get_status()}

        with self._lock:
            self._adopted_runtime = adopted
            self._acquired_in_watch = True
            self._watching = False
            self._run_id += 1
            self._stop_event.set()
            self._wake_event.set()
            self._status_text = f"已立即接管网页实例：{adopted['hardware']} ({adopted['session']})"
        self._save_state()
        if self._on_acquired is not None:
            try:
                self._on_acquired(adopted)
            except Exception:
                pass
        return {"ok": True, "adopted": adopted, **self.get_status()}

    def _get_protected_endpoints(self, account_id: str) -> set[str]:
        """Endpoints (dual-key expanded) that MUST NEVER be auto-released as unwanted downgraded GPUs.

        Protects:
        - pre-existing baseline endpoints present before start_watch()
        - endpoints currently being adopted or already adopted
        - endpoints explicitly managed in ColabHub's StateStore (created via ColabHub)
        - endpoints holding an active multi-agent GPU lease (including lease runtime_name)
        """
        protected: set[str] = set()
        with self._lock:
            raw_protected = set(self._baseline_endpoints) | set(self._adopting_endpoints)
            if self._adopted_runtime:
                if self._adopted_runtime.get("endpoint"):
                    raw_protected.add(str(self._adopted_runtime["endpoint"]))
                if self._adopted_runtime.get("runtime_name"):
                    raw_protected.add(str(self._adopted_runtime["runtime_name"]))
        for item in raw_protected:
            protected.update(_expand_endpoint_ids(item, account_id=account_id))
        # Protect runtimes explicitly created/managed through ColabHub
        try:
            store_fn = getattr(self._engine, "_state_store", None)
            if callable(store_fn):
                store = store_fn(account_id)
                sessions = store.list() if hasattr(store, "list") else {}
                if isinstance(sessions, dict):
                    for sess in sessions.values():
                        ep = str(getattr(sess, "endpoint", "") or "")
                        rn = str(getattr(sess, "runtime_name", "") or "")
                        if ep or rn:
                            protected.update(_expand_endpoint_ids(ep, rn, account_id=account_id))
        except Exception:
            pass
        # Protect runtimes leased by concurrent subagents
        try:
            from gpu_leases import GpuLeaseManager

            leases = GpuLeaseManager().list_leases(account_id=account_id, filter_by_account=True)
            if isinstance(leases, dict):
                for ep, lease in leases.items():
                    lrn = str(lease.get("runtime_name") or "") if isinstance(lease, dict) else ""
                    if ep or lrn:
                        protected.update(
                            _expand_endpoint_ids(str(ep or ""), lrn, account_id=account_id)
                        )
        except Exception:
            pass
        return protected

    def _is_cleanup_allowed_locked(self, eff_run_id: int) -> bool:
        """Check under self._lock whether downgraded-runtime auto-cleanup is currently allowed."""
        if (
            not self._watching
            or not self._auto_release_downgraded
            or self._run_id != eff_run_id
            or self._paused_human
        ):
            return False
        if self._scheduled_start_at:
            try:
                sched_dt = datetime.fromisoformat(
                    self._scheduled_start_at.replace("Z", "+00:00")
                )
                if sched_dt.tzinfo is None:
                    sched_dt = sched_dt.replace(tzinfo=timezone.utc)
                if sched_dt > datetime.now(timezone.utc):
                    return False
            except ValueError:
                pass
        if self._off_peak_mode == "offpeak_only":
            primary_hw_gate = (
                str(self._targets_queue[0].get("accelerator") or "")
                if self._targets_queue
                else ""
            )
            op_now = evaluate_off_peak_window(
                primary_hw_gate,
                base_interval=self._poll_interval,
                off_peak_mode=self._off_peak_mode,
            )
            if op_now.get("is_peak"):
                return False
        return True

    def cleanup_downgraded_runtimes(
        self,
        *,
        run_id: Optional[int] = None,
        source: str = "poll",
        assignments: Optional[list[Any]] = None,
        record_miss: bool = True,
    ) -> list[dict[str, str]]:
        """Auto-release newly spawned non-target GPUs silently downgraded by Colab Web (e.g. H100 -> A100/L4/T4).

        Strictly skips baseline, ColabHub-managed, adopting, and GPU-leased endpoints so pre-existing
        or user-owned runtimes are never affected.
        """
        with self._lock:
            eff_run_id = run_id if run_id is not None else self._run_id
            if not self._is_cleanup_allowed_locked(eff_run_id):
                return []
            aid = self._account_id
            target_order = [
                str(t.get("accelerator") or "").upper()
                for t in self._targets_queue
                if t.get("accelerator")
            ]
            target_hws = set(target_order)
            rejected = set(self._rejected_endpoints)
            retry_after = dict(self._downgrade_release_retry_after)
        if not aid or not target_hws:
            return []

        if assignments is None:
            assignments = self._list_assignments_fn(aid)
        if not assignments:
            return []

        protected = self._get_protected_endpoints(aid)
        rejected_expanded: set[str] = set()
        for r_id in rejected:
            rejected_expanded.update(_expand_endpoint_ids(r_id, account_id=aid))
        primary_hw = target_order[0]
        now_mono = time.monotonic()
        released: list[dict[str, str]] = []

        for a in assignments:
            ep = str(getattr(a, "endpoint", "") or "").strip()
            rn = str(getattr(a, "runtime_name", "") or "").strip()
            a_ids = _expand_endpoint_ids(ep, rn, account_id=aid)
            if not ep or (a_ids & protected) or (a_ids & rejected_expanded):
                continue
            if retry_after.get(ep, 0.0) > now_mono:
                continue
            acc_obj = getattr(a, "accelerator", None)
            acc_val = acc_obj.value if hasattr(acc_obj, "value") else str(acc_obj or "NONE")
            hw = hardware_label(acc_val).upper()
            if hw in target_hws:
                continue
            with self._lock:
                if not self._is_cleanup_allowed_locked(eff_run_id):
                    break
            ok = False
            try:
                ok = bool(self._unassign_endpoint_fn(aid, ep, rn))
            except Exception as exc:
                logger.warning("Auto-release downgraded runtime %s (%s) raised: %s", ep, hw, exc)
                ok = False

            if ok:
                mutated = False
                with self._lock:
                    if self._watching and self._run_id == eff_run_id:
                        self._rejected_endpoints.update(a_ids)
                        self._downgrade_releases += 1
                        self._downgrade_release_retry_after.pop(ep, None)
                        self._backend_cache_mono = 0.0
                        mutated = True
                if mutated:
                    if record_miss:
                        try:
                            record_sniper_outcome(primary_hw, hit=False, source="web")
                        except Exception:
                            pass
                    self._push_log(
                        f"检测到 Colab 网页端将 {primary_hw} 静默降级为 {hw}（非目标规格，{ep[:18]}），已自动释放以防空转扣费与触发「会话太多」上限",
                        "warn",
                        hardware=primary_hw,
                    )
                    released.append({"endpoint": ep, "hardware": hw, "target": primary_hw})
            else:
                with self._lock:
                    if self._watching and self._run_id == eff_run_id:
                        self._downgrade_release_retry_after[ep] = now_mono + 25.0

        if released:
            with self._lock:
                still_current = self._watching and self._run_id == eff_run_id
            if still_current:
                self._save_state()
        return released

    def _scan_and_adopt_once(self, run_id: int, source: str) -> bool:
        """Check `list_assignments()` for a newly created runtime outside baseline. Returns True if adopted."""
        with self._lock:
            if run_id != self._run_id or not self._watching:
                return False
            aid = self._account_id
            alabel = self._account_label
            baseline = set(self._baseline_endpoints)
            rejected = set(self._rejected_endpoints)
            target_order = [
                str(t.get("accelerator") or "").upper()
                for t in self._targets_queue
                if t.get("accelerator")
            ]
            target_hws = set(target_order)
            session_name = self._session_name
            min_vram_gb = self._min_vram_gb
            auto_reject = self._auto_reject_low_vram
            wd_preset = dict(self._watchdog_preset)
            drv_preset = dict(self._drive_preset)
            init_script = self._init_script
            init_auto_stop = bool(self._init_auto_stop)
            self._checks += 1

        assignments = self._list_assignments_fn(aid)
        if assignments is None:
            with self._lock:
                if run_id == self._run_id:
                    self._last_error = "查询 list_assignments 暂时失败，下周期重试"
            return False

        # Prune stopped endpoints from baseline using dual-key expansion (only prune a baseline entry
        # if NONE of its expanded IDs appear in live expanded IDs).
        live_expanded: set[str] = set()
        for a in assignments:
            a_ep = str(getattr(a, "endpoint", "") or "").strip()
            a_rn = str(getattr(a, "runtime_name", "") or "").strip()
            if a_ep or a_rn:
                live_expanded.update(_expand_endpoint_ids(a_ep, a_rn, account_id=aid))
        with self._lock:
            if run_id != self._run_id or not self._watching:
                return False
            kept_baseline: set[str] = set()
            for b_id in self._baseline_endpoints:
                if _expand_endpoint_ids(b_id, account_id=aid) & live_expanded:
                    kept_baseline.add(b_id)
            self._baseline_endpoints = kept_baseline

        # Automatically release any newly-spawned silent downgrade (e.g. H100 -> A100/L4/T4)
        # outside baseline/managed/leased endpoints so downgraded GPUs never burn CU or cause "会话太多".
        if target_hws:
            self.cleanup_downgraded_runtimes(
                run_id=run_id,
                source=source,
                assignments=assignments,
                record_miss=True,
            )

        protected_expanded = self._get_protected_endpoints(aid)
        baseline_expanded: set[str] = set()
        for b_id in baseline:
            baseline_expanded.update(_expand_endpoint_ids(b_id, account_id=aid))
        rejected_expanded: set[str] = set()
        for r_id in rejected:
            rejected_expanded.update(_expand_endpoint_ids(r_id, account_id=aid))

        new_assignments = []
        for a in assignments:
            ep = str(getattr(a, "endpoint", "") or "").strip()
            rn = str(getattr(a, "runtime_name", "") or "").strip()
            a_ids = _expand_endpoint_ids(ep, rn, account_id=aid)
            if (
                not a_ids
                or (a_ids & baseline_expanded)
                or (a_ids & protected_expanded)
                or (a_ids & rejected_expanded)
            ):
                continue
            acc_obj = getattr(a, "accelerator", None)
            acc_val = acc_obj.value if hasattr(acc_obj, "value") else str(acc_obj or "NONE")
            hw = hardware_label(acc_val).upper()
            if target_hws and hw not in target_hws:
                continue
            new_assignments.append(a)
        if not new_assignments:
            return False

        # Prefer queued target priority (or GPU/TPU over plain CPU when no target filter is active).
        def _rank_assignment(a: Any) -> tuple[int, int]:
            acc_obj = getattr(a, "accelerator", None)
            acc_val = acc_obj.value if hasattr(acc_obj, "value") else str(acc_obj or "NONE")
            hw = hardware_label(acc_val).upper()
            if target_order:
                idx = target_order.index(hw) if hw in target_order else len(target_order)
                return (idx, 0 if hw != "CPU" else 1)
            return (0 if hw != "CPU" else 1, 0)

        new_assignments.sort(key=_rank_assignment)

        for candidate in new_assignments:
            with self._lock:
                if run_id != self._run_id or not self._watching:
                    return False
            try:
                adopted, was_rejected = self._run_post_adopt_pipeline(
                    candidate,
                    account_id=aid,
                    account_label=alabel,
                    session_name=session_name,
                    min_vram_gb=min_vram_gb,
                    auto_reject_low_vram=auto_reject,
                    watchdog_preset=wd_preset,
                    init_script=init_script,
                    source=source,
                    drive_preset=drv_preset,
                    init_auto_stop=init_auto_stop,
                )
            except Exception as exc:
                safe_exc = scrub_secrets(str(exc), use_cache_only=True)
                with self._lock:
                    if run_id == self._run_id:
                        self._last_error = f"接管异常：{safe_exc[:200]}"
                self._push_log(f"自动接管网页实例出错：{safe_exc[:180]}", "warn")
                continue

            if was_rejected:
                continue

            if adopted is not None:
                try:
                    record_sniper_outcome(str(adopted.get("hardware") or "GPU"), hit=True, source="web")
                except Exception:
                    pass
                # NEVER discard a live adopted GPU if shutdown()/stop_watch() concurrently bumped _run_id:
                # always finalize state, persist watching=False + adopted_runtime, and invoke _on_acquired
                # so reload/restart cannot resume watching and allocate a second billing GPU.
                with self._lock:
                    self._adopted_runtime = adopted
                    self._acquired_in_watch = True
                    self._watching = False
                    self._paused_human = False
                    self._last_error = ""
                    vram_note = f" · {adopted['vram_gb']}GB" if adopted.get("vram_gb") else ""
                    self._status_text = (
                        f"已自动接管网页实例 {adopted['hardware']}{vram_note} ({adopted['session']})"
                    )
                    self._stop_event.set()
                    self._wake_event.set()
                self._save_state()
                if self._on_acquired is not None:
                    try:
                        self._on_acquired(adopted)
                    except Exception:
                        pass
                return True
        return False

    def _watch_worker(
        self,
        run_id: int,
        stop_ev: threading.Event,
        wake_ev: threading.Event,
        sched_dt: Optional[datetime] = None,
    ) -> None:
        # Honor scheduled start_at before active polling (allows waking early only on stop)
        if sched_dt is not None:
            while not stop_ev.is_set():
                rem = (sched_dt - datetime.now(timezone.utc)).total_seconds()
                if rem <= 0:
                    break
                if stop_ev.wait(min(5.0, rem)):
                    return
            with self._lock:
                if run_id != self._run_id or not self._watching:
                    return
                self._scheduled_start_at = ""
                chain_label = " → ".join(t["accelerator"] for t in self._targets_queue)
                self._status_text = (
                    f"已到达预约时间，网页抢卡接管监听中（目标 {chain_label} · 账号 {self._account_label}）"
                )
            self._push_log("已到达预约时间，开始网页抢卡自动接管监听", "info")

        trigger_source = "poll"
        while not stop_ev.is_set():
            with self._lock:
                if run_id != self._run_id or not self._watching:
                    return
                interval = self._poll_interval
                paused_human = self._paused_human
                off_peak_mode = self._off_peak_mode
                primary_hw = (
                    str(self._targets_queue[0]["accelerator"])
                    if self._targets_queue
                    else ""
                )

            if paused_human:
                # Never scan or auto-release user VMs while paused for human CAPTCHA/login verification.
                woken = wake_ev.wait(timeout=float(interval))
                if stop_ev.is_set():
                    return
                if woken:
                    wake_ev.clear()
                trigger_source = "poll"
                continue

            if off_peak_mode == "offpeak_only":
                op_now = evaluate_off_peak_window(
                    primary_hw,
                    base_interval=interval,
                    off_peak_mode=off_peak_mode,
                )
                if op_now.get("is_peak"):
                    # Sleep during EU/US workday peak without scanning or cleaning up user-launched VMs.
                    sleep_sec = min(
                        60.0,
                        max(1.0, float(op_now.get("seconds_to_offpeak") or interval)),
                    )
                    woken = wake_ev.wait(timeout=sleep_sec)
                    if stop_ev.is_set():
                        return
                    if woken:
                        wake_ev.clear()
                    trigger_source = "poll"
                    continue

            if self._scan_and_adopt_once(run_id, source=trigger_source):
                return

            trigger_source = "poll"
            # Wait for either webhook/extension instant wakeup or periodic fallback poll.
            woken = wake_ev.wait(timeout=float(interval))
            if stop_ev.is_set():
                return
            if woken:
                wake_ev.clear()
                trigger_source = "webhook_or_extension"
                # Brief 0.6s settle delay so Google backend registers the brand-new assignment in list_assignments.
                if stop_ev.wait(0.6):
                    return

    def _adopt_async_from_bridge(self, source_label: str) -> None:
        def _worker() -> None:
            try:
                time.sleep(0.5)
                self.adopt_now(only_unmanaged=True)
            except Exception as exc:
                self._push_log(f"{source_label} 异步接管未发现未托管新卡（{str(exc)[:120]}）", "info")

        threading.Thread(
            target=_worker, name="colabhub-web-adopt-async", daemon=True
        ).start()

    # ==================== Bridge Callbacks (Webhook & Chrome Extension) ====================

    def on_webhook(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Handle incoming webhook from `colab-gpu-grabber` or custom browser notifier."""
        raw_event = str(payload.get("event") or payload.get("eventKind") or "").strip()
        event = raw_event or "ping"
        title = str(payload.get("title") or "").strip()
        msg = str(payload.get("message") or payload.get("body") or payload.get("raw_text") or "").strip()
        summary = " · ".join(p for p in (event, title, msg[:120]) if p) or "webhook ping"
        safe_summary = scrub_secrets(summary, use_cache_only=True)

        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._webhook_hits += 1
            self._last_webhook_at = now_iso
            self._last_webhook_summary = safe_summary[:200]
            watching = self._watching
            if watching:
                self._wake_event.set()

        self._push_log(f"收到网页抢卡 Webhook 通知：{safe_summary[:160]}", "info")

        # Never block HTTP handler synchronously; only trigger async adoption on explicit acquisition events
        adopting_async = False
        if not watching and raw_event.lower() in ("grabbed", "acquired", "connected", "success"):
            adopting_async = True
            self._adopt_async_from_bridge("Webhook")

        return {
            "ok": True,
            "triggered": True,
            "watching": watching,
            "adopting_async": adopting_async,
        }

    def _refresh_backend_runtime_hint(self) -> tuple[list[str], list[str], list[str], list[str], bool]:
        """Short-cached backend runtime check so Chrome extension detects false disconnects and silent downgrades."""
        now = time.monotonic()
        with self._lock:
            if self._backend_cache_mono > 0.0 and (now - self._backend_cache_mono) < 8.0:
                return (
                    list(self._backend_active_endpoints),
                    list(self._backend_active_hardwares),
                    list(self._backend_new_hardwares),
                    list(self._backend_downgraded_hardwares),
                    self._backend_has_new_gpu,
                )
            run_id = self._run_id
            aid = self._account_id or get_active_account_id(load_settings()) or ""
            baseline = set(self._baseline_endpoints)
            rejected = set(self._rejected_endpoints)
            watching = self._watching
            target_hws = {
                str(t.get("accelerator") or "").upper()
                for t in self._targets_queue
                if t.get("accelerator")
            }
        if not aid:
            return [], [], [], [], False
        try:
            assignments = self._list_assignments_fn(aid)
        except Exception:
            assignments = None
        if assignments is None:
            with self._lock:
                return (
                    list(self._backend_active_endpoints),
                    list(self._backend_active_hardwares),
                    list(self._backend_new_hardwares),
                    list(self._backend_downgraded_hardwares),
                    self._backend_has_new_gpu,
                )
        protected = self._get_protected_endpoints(aid)
        baseline_expanded: set[str] = set()
        for b_id in baseline:
            baseline_expanded.update(_expand_endpoint_ids(b_id, account_id=aid))
        rejected_expanded: set[str] = set()
        for r_id in rejected:
            rejected_expanded.update(_expand_endpoint_ids(r_id, account_id=aid))
        eps: list[str] = []
        hws: list[str] = []
        new_hws: list[str] = []
        downgraded_hws: list[str] = []
        has_new_gpu = False
        for a in assignments:
            ep = str(getattr(a, "endpoint", "") or "").strip()
            rn = str(getattr(a, "runtime_name", "") or "").strip()
            if not ep:
                continue
            a_ids = _expand_endpoint_ids(ep, rn, account_id=aid)
            acc_obj = getattr(a, "accelerator", None)
            acc_val = acc_obj.value if hasattr(acc_obj, "value") else str(acc_obj or "NONE")
            hw = hardware_label(acc_val)
            eps.append(ep)
            hws.append(hw)
            if (
                watching
                and not (a_ids & baseline_expanded)
                and not (a_ids & rejected_expanded)
                and not (a_ids & protected)
            ):
                if target_hws and hw.upper() not in target_hws:
                    downgraded_hws.append(hw)
                elif hw != "CPU":
                    has_new_gpu = True
                    new_hws.append(hw)
        with self._lock:
            if self._run_id == run_id:
                self._backend_cache_mono = now
                self._backend_active_endpoints = eps
                self._backend_active_hardwares = hws
                self._backend_new_hardwares = new_hws
                self._backend_downgraded_hardwares = downgraded_hws
                self._backend_has_new_gpu = has_new_gpu
        return eps, hws, new_hws, downgraded_hws, has_new_gpu

    def get_extension_state(self) -> dict[str, Any]:
        eps, hws, new_hws, downgraded_hws, has_new_gpu = self._refresh_backend_runtime_hint()
        with self._lock:
            primary_hw = str(self._targets_queue[0]["accelerator"]) if self._targets_queue else ""
            op_win = evaluate_off_peak_window(
                primary_hw,
                base_interval=self._extension_interval,
                off_peak_mode=self._off_peak_mode,
            )
            eff_ext_iv = (
                max(20, int(op_win["effective_interval"]))
                if self._off_peak_mode != "off"
                else self._extension_interval
            )
            eff_sched = self._scheduled_start_at
            paused_off_peak = bool(self._off_peak_mode == "offpeak_only" and op_win["is_peak"])
            if paused_off_peak and not eff_sched:
                eff_sched = op_win["next_offpeak_at"]
            return {
                "ok": True,
                "watching": self._watching,
                "paused_human": self._paused_human,
                "paused_reason": self._paused_reason,
                "paused_off_peak": paused_off_peak,
                "off_peak_mode": self._off_peak_mode,
                "off_peak_phase": op_win["phase"],
                "account_label": self._account_label,
                "targets": [t["accelerator"] for t in self._targets_queue],
                "high_mem": bool(self._targets_queue[0]["high_mem"]) if self._targets_queue else False,
                "min_vram_gb": self._min_vram_gb,
                "interval_seconds": eff_ext_iv,
                "scheduled_start_at": eff_sched,
                "adopting": bool(self._adopting_endpoints),
                "acquired": bool(self._acquired_in_watch and self._adopted_runtime is not None),
                "backend_active_count": len(eps),
                "backend_active_hardwares": hws,
                "backend_new_hardwares": new_hws,
                "backend_downgraded_hardwares": downgraded_hws,
                "backend_has_new_gpu": has_new_gpu,
            }

    def on_extension_heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
        now_iso = datetime.now(timezone.utc).isoformat()
        st = str(payload.get("state") or "idle").strip()[:40]
        st_lower = st.lower()
        reply_status = str(payload.get("reply_status") or "").strip().lower()[:32]
        heartbeat_only = bool(payload.get("heartbeat_only", False))
        msg = str(payload.get("message") or "").strip()[:200]
        tab_url = str(payload.get("tab_url") or "").strip()[:200]
        target = str(payload.get("current_target") or "").strip()[:32]
        outcome = str(payload.get("outcome") or "").strip().lower()
        ver = str(payload.get("extension_version") or "").strip()[:24]
        prev_miss_raw = payload.get("previous_miss")
        try:
            attempt = int(payload.get("attempt") or 0)
        except (TypeError, ValueError):
            attempt = 0

        pending_misses: list[tuple[str, int, str, bool]] = []
        round_log_item: Optional[tuple[str, int, str, str]] = None

        def _claim_miss_key(hw_str: str, att_no: int) -> bool:
            if not hw_str or att_no <= 0:
                return False
            key = (hw_str.upper(), att_no)
            if key in self._recorded_miss_keys:
                return False
            if len(self._recorded_miss_keys) >= 256:
                self._recorded_miss_keys.clear()
            self._recorded_miss_keys.add(key)
            return True

        def _claim_hb_log_key(hw_str: str, att_no: int, tag: str) -> bool:
            key = (hw_str.upper(), att_no, tag)
            if key in self._logged_hb_keys:
                return False
            if len(self._logged_hb_keys) >= 256:
                self._logged_hb_keys.clear()
            self._logged_hb_keys.add(key)
            return True

        with self._lock:
            hb_run_id = self._run_id
            self._ext_last_seen_mono = time.monotonic()
            self._ext_last_seen_at = now_iso
            self._ext_state = st
            if msg or st_lower == "idle":
                self._ext_message = msg
            if attempt > 0 or st_lower == "idle":
                self._ext_attempt = attempt
            if st_lower == "idle":
                self._ext_target = target
                self._ext_tab_url = tab_url
                self._recorded_miss_keys.clear()
                self._logged_hb_keys.clear()
            else:
                if target:
                    self._ext_target = target
                if tab_url:
                    self._ext_tab_url = tab_url
            if ver:
                self._ext_version = ver
            if self._watching and msg and not self._paused_human:
                self._status_text = f"Chrome 扩展运行中（{st}）：{msg}"

            eff_target = target or self._ext_target or (
                str(self._targets_queue[0]["accelerator"]) if self._targets_queue else ""
            )

            # 1. Delayed failure from previous round (e.g. stale "Cannot connect to GPU backend" dialog
            #    or silent disconnect after 15-30s Colab Web allocation failed)
            if isinstance(prev_miss_raw, dict):
                pm_target = str(prev_miss_raw.get("target") or eff_target).strip()[:32]
                pm_reason = str(prev_miss_raw.get("reason") or "").strip()[:160]
                pm_quota = bool(prev_miss_raw.get("is_quota", False))
                try:
                    pm_attempt = int(prev_miss_raw.get("attempt") or 0)
                except (TypeError, ValueError):
                    pm_attempt = 0
                if _claim_miss_key(pm_target, pm_attempt):
                    pending_misses.append((pm_target, pm_attempt, pm_reason, pm_quota))

            # 2. Explicit immediate miss on current round
            is_explicit_miss = outcome == "miss" or st_lower in (
                "miss",
                "failed",
                "unavailable",
                "no_gpu",
            )
            if is_explicit_miss and eff_target and attempt > 0:
                if _claim_miss_key(eff_target, attempt):
                    is_q = "配额" in msg or "quota" in msg.lower() or "usage limit" in msg.lower()
                    pending_misses.append((eff_target, attempt, msg, is_q))
            elif not heartbeat_only and st_lower == "sniping" and attempt > 0 and msg:
                # 3. Record per-round extension attempt/retry/waiting progress (deduped per round+status)
                dedup_tag = reply_status or msg[:48]
                if _claim_hb_log_key(eff_target, attempt, dedup_tag):
                    lvl = "warn" if reply_status == "retry" else "info"
                    round_log_item = (eff_target, attempt, msg, lvl)

        logged_any = False
        for miss_hw, miss_att, miss_reason, miss_quota in pending_misses:
            try:
                record_sniper_outcome(miss_hw, hit=False, source="web")
            except Exception:
                pass
            detail_note = f"（{miss_reason}）" if miss_reason else ""
            self._push_log(
                f"Chrome 扩展第 {miss_att} 轮未获分配：{miss_hw}{detail_note}",
                "warn" if miss_quota else "info",
                hardware=miss_hw,
                attempt=miss_att,
            )
            logged_any = True

        if round_log_item is not None:
            r_hw, r_att, r_msg, r_lvl = round_log_item
            hw_lbl = r_hw or "GPU"
            self._push_log(
                f"Chrome 扩展第 {r_att} 轮（{hw_lbl}）：{r_msg}",
                r_lvl,
                hardware=r_hw,
                attempt=r_att,
            )
            logged_any = True

        if logged_any:
            self._save_state()

        # When extension reports a silent downgrade or "会话太多", immediately sweep & release
        # any newly-spawned unwanted downgraded runtimes so the session slot frees up right away.
        recovered_downgraded = 0
        if bool(payload.get("cleanup_downgraded")) or reply_status in (
            "downgraded",
            "too_many_sessions",
        ):
            released_items = self.cleanup_downgraded_runtimes(
                run_id=hb_run_id,
                source="extension_cleanup",
                record_miss=False,
            )
            recovered_downgraded = len(released_items)

        state_resp = self.get_extension_state()
        if recovered_downgraded > 0 or bool(payload.get("too_many_sessions")):
            state_resp["recovered_downgraded"] = recovered_downgraded
        return state_resp

    def on_extension_acquired(self, payload: dict[str, Any]) -> dict[str, Any]:
        gpu_hint = str(payload.get("gpu_hint") or payload.get("gpu") or "").strip()
        msg = str(payload.get("message") or "").strip()
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._ext_last_seen_mono = time.monotonic()
            self._ext_last_seen_at = now_iso
            self._ext_state = "connected"
            self._ext_message = msg or f"网页端已连上 {gpu_hint or 'GPU'}，通知 ColabHub 接管"
            watching = self._watching
            if watching:
                self._wake_event.set()
        self._push_log(
            f"Chrome 伴生扩展上报网页已分配算力（{gpu_hint or 'GPU'}），立即触发自动接管",
            "info",
        )
        adopting_async = False
        if not watching:
            adopting_async = True
            self._adopt_async_from_bridge("Chrome 扩展")
        return {"ok": True, "triggered": True, "watching": watching, "adopting_async": adopting_async}

    def on_extension_pause_human(self, payload: dict[str, Any]) -> dict[str, Any]:
        reason = scrub_secrets(
            str(payload.get("reason") or "captcha_or_login").strip(), use_cache_only=True
        )[:80]
        msg = scrub_secrets(
            str(
                payload.get("message") or "Colab 网页端出现登录确认或人机验证，已自动暂停抢卡"
            ).strip(),
            use_cache_only=True,
        )[:200]
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._ext_last_seen_mono = time.monotonic()
            self._ext_last_seen_at = now_iso
            self._ext_state = "paused_human"
            self._ext_message = msg
            self._paused_human = True
            self._paused_reason = reason
            self._status_text = f"已暂停：等待人工在 Chrome 完成验证（{reason}）"
        self._push_log(f"人工介入提醒：{msg}（原因：{reason}），已停止自动操作", "warn")
        self._save_state()
        self._notify_fn("ColabHub 需要人工验证", f"{msg}，请在 Chrome 浏览器中手动处理后继续。")
        return {"ok": True, "paused_human": True}

    def get_status(self, *, include_secrets: bool = False) -> dict[str, Any]:
        with self._lock:
            ext_connected = (
                self._ext_last_seen_mono > 0
                and (time.monotonic() - self._ext_last_seen_mono) <= EXTENSION_HEARTBEAT_TTL_SEC
            )
            base_url = self._bridge.base_url
            tok = self._bridge.token
            masked_tok = mask_token(tok)
            webhook_url = (
                f"{base_url}/webhook/{tok if include_secrets else masked_tok}"
                if (base_url and tok)
                else ""
            )
            res: dict[str, Any] = {
                "watching": self._watching,
                "bridge_running": self._bridge.running,
                "bridge_port": self._bridge.port,
                "bridge_url": base_url,
                "webhook_url": webhook_url,
                "bridge_token_masked": masked_tok,
                "extension_dir": str(EXTENSION_DIR),
                "extension_connected": ext_connected,
                "extension_state": self._ext_state if ext_connected else "disconnected",
                "extension_message": self._ext_message,
                "extension_attempt": self._ext_attempt,
                "extension_target": self._ext_target,
                "extension_tab_url": self._ext_tab_url,
                "extension_version": self._ext_version,
                "extension_last_seen_at": self._ext_last_seen_at,
                "account_id": self._account_id,
                "account_label": self._account_label,
                "targets_queue": list(self._targets_queue),
                "min_vram_gb": self._min_vram_gb,
                "auto_reject_low_vram": self._auto_reject_low_vram,
                "vram_rejections": self._vram_rejections,
                "downgrade_releases": self._downgrade_releases,
                "poll_interval": self._poll_interval,
                "extension_interval": self._extension_interval,
                "scheduled_start_at": self._scheduled_start_at,
                "off_peak_mode": self._off_peak_mode,
                "off_peak_window": evaluate_off_peak_window(
                    str(self._targets_queue[0]["accelerator"]) if self._targets_queue else "",
                    base_interval=self._extension_interval,
                    off_peak_mode=self._off_peak_mode,
                ),
                "has_init_script": bool(self._init_script),
                "init_auto_stop": bool(self._init_auto_stop),
                "watchdog_preset": dict(self._watchdog_preset),
                "drive_preset": dict(self._drive_preset),
                "checks": self._checks,
                "webhook_hits": self._webhook_hits,
                "last_webhook_at": self._last_webhook_at,
                "last_webhook_summary": self._last_webhook_summary,
                "paused_human": self._paused_human,
                "paused_reason": self._paused_reason,
                "status_text": self._status_text,
                "last_error": self._last_error,
                "adopted_runtime": dict(self._adopted_runtime) if self._adopted_runtime else None,
                "log_archive": get_sniper_log_summary(),
                "logs": list(self._logs),
            }
            if include_secrets:
                res["bridge_token"] = tok
            return res
