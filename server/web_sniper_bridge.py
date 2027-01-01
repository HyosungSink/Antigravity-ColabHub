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
import json
import logging
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
from settings import (
    PLUGIN_ROOT,
    get_active_account_id,
    load_settings,
    resolve_account_id,
    update_settings,
)
from sniper import (
    _send_macos_notification,
    parse_scheduled_start,
    parse_target_chain,
    vram_meets_minimum,
)
from sniper_heatmap import record_sniper_outcome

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


def mask_token(token: str) -> str:
    raw = (token or "").strip()
    if len(raw) <= 8:
        return "****" if raw else ""
    return f"{raw[:4]}...{raw[-4:]}"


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
        self._token = token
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

    def start(self) -> int:
        if self.running:
            return self._port

        bridge = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                logger.debug("web-bridge: " + format, *args)

            def _apply_cors(self) -> None:
                origin = (self.headers.get("Origin") or "").strip()
                if origin and _ALLOWED_ORIGIN_RE.match(origin):
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Vary", "Origin")
                    self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                    self.send_header(
                        "Access-Control-Allow-Headers",
                        "Content-Type, Authorization, X-ColabHub-Token",
                    )
                    self.send_header("Access-Control-Allow-Private-Network", "true")
                    self.send_header("Access-Control-Max-Age", "600")

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self._apply_cors()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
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

            def do_OPTIONS(self) -> None:  # noqa: N802
                self.send_response(204)
                self._apply_cors()
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                route, tok = self._extract_token(parsed.path)
                if route == "/health":
                    self._send_json(
                        200,
                        {"ok": True, "service": "colabhub-web-bridge", "version": "1.3.0"},
                    )
                    return
                if not bridge.verify_token(tok):
                    self._send_json(401, {"ok": False, "error": "Invalid or missing bridge token"})
                    return
                if route == "/api/state":
                    self._send_json(200, bridge._manager.get_extension_state())
                    return
                self._send_json(404, {"ok": False, "error": "Not found"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                route, tok = self._extract_token(parsed.path)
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
        srv = self._server
        self._server = None
        self._port = 0
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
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
        on_acquired: Optional[Callable[[dict[str, Any]], None]] = None,
        notify_fn: Callable[[str, str], None] = _send_macos_notification,
        list_assignments_fn: Callable[[str], Optional[list[Any]]] = _default_list_assignments,
        preferred_port: Optional[int] = None,
        auto_start_bridge: bool = True,
    ) -> None:
        self._engine = engine
        self._watchdog = watchdog_manager
        self._detached_jobs = detached_jobs
        self._on_acquired = on_acquired
        self._notify_fn = notify_fn
        self._list_assignments_fn = list_assignments_fn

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
        self._poll_interval: int = 8
        self._extension_interval: int = 30
        self._session_name: str = ""
        self._init_script: str = ""
        self._scheduled_start_at: str = ""
        self._watchdog_preset: dict[str, Any] = {}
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

        # Companion Chrome MV3 extension live telemetry
        self._ext_last_seen_mono: float = 0.0
        self._ext_last_seen_at: str = ""
        self._ext_state: str = "disconnected"
        self._ext_message: str = ""
        self._ext_attempt: int = 0
        self._ext_target: str = ""
        self._ext_tab_url: str = ""
        self._ext_version: str = ""
        # Cached backend active runtimes snapshot for background-tab WS false-disconnect detection
        self._backend_cache_mono: float = 0.0
        self._backend_active_endpoints: list[str] = []
        self._backend_active_hardwares: list[str] = []
        self._backend_has_new_gpu: bool = False

        token, port = ensure_bridge_credentials(preferred_port=preferred_port)
        self._bridge = LocalWebBridgeServer(self, token=token, preferred_port=port)
        if auto_start_bridge:
            try:
                self._bridge.start()
            except Exception as exc:
                logger.warning("Failed starting local Web Sniper bridge: %s", exc)

    def set_dependencies(self, *, watchdog_manager: Any = None, detached_jobs: Any = None) -> None:
        if watchdog_manager is not None:
            self._watchdog = watchdog_manager
        if detached_jobs is not None:
            self._detached_jobs = detached_jobs

    def ensure_bridge_running(self) -> int:
        if not self._bridge.running:
            return self._bridge.start()
        return self._bridge.port

    def shutdown(self) -> None:
        self.stop_watch()
        self._bridge.stop()

    def _push_log(self, message: str, level: str = "info") -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        with self._lock:
            self._logs.insert(0, {"time": ts, "level": level, "message": message})
            del self._logs[MAX_WEB_SNIPER_LOGS:]
        append_hub_log(level, "web_sniper", message)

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
        token, port = ensure_bridge_credentials()
        self._bridge.set_token(token)
        if not self._bridge.running:
            self._bridge._preferred_port = port

    def clear_endpoint(self, endpoint: str) -> None:
        """Clear adopted-runtime latch when an endpoint is stopped so future runs stay fresh."""
        ep = (endpoint or "").strip()
        if not ep:
            return
        with self._lock:
            self._baseline_endpoints.discard(ep)
            self._rejected_endpoints.discard(ep)
            if self._adopted_runtime and self._adopted_runtime.get("endpoint") == ep:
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
        new_token, _ = ensure_bridge_credentials(rotate=True)
        self._bridge.set_token(new_token)
        self._push_log("已轮换本地 Web 桥接鉴权 Token，旧 Webhook URL 已立即失效", "warn")
        return {"ok": True, **self.get_status(include_secrets=include_secrets)}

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
        init_script: str = "",
        max_runtime_minutes: Optional[int] = None,
        idle_stop_minutes: Optional[int] = None,
        spending_cap_cu: Optional[float] = None,
        keep_paths: str = "",
        keep_dest_dir: str = "",
        keep_local_dir: str = "",
    ) -> dict[str, Any]:
        self.ensure_bridge_running()
        targets = parse_target_chain(
            accelerator or "A100", high_mem=high_mem, fallback_accelerators=fallback_accelerators
        )
        clamped_poll = max(MIN_WEB_POLL_SEC, min(MAX_WEB_POLL_SEC, int(poll_interval or 8)))
        clamped_ext_iv = max(20, min(300, int(extension_interval or 30)))
        vram_floor = round(max(0.0, min(512.0, float(min_vram_gb or 0.0))), 1)
        sched_dt = parse_scheduled_start(start_at)
        aid, alabel = self._resolve_account(account)

        # Snapshot existing endpoints so pre-existing runtimes are not mistakenly re-adopted.
        # Fail closed if list_assignments fails so we never silently treat existing VMs as new.
        existing = self._list_assignments_fn(aid)
        if existing is None:
            raise RuntimeError("查询云端存量实例失败，无法安全建立基线，请检查网络连接或账号授权后重试")
        baseline = {
            str(a.endpoint) for a in existing if getattr(a, "endpoint", None)
        }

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
            self._poll_interval = clamped_poll
            self._extension_interval = clamped_ext_iv
            self._session_name = (session_name or "").strip()
            self._init_script = (init_script or "").strip()
            self._scheduled_start_at = sched_dt.isoformat() if sched_dt else ""
            self._watchdog_preset = wd_preset
            self._baseline_endpoints = set(baseline)
            self._rejected_endpoints = set()
            self._acquired_in_watch = False
            self._checks = 0
            self._paused_human = False
            self._paused_reason = ""
            self._last_error = ""
            self._adopted_runtime = None
            self._status_text = (
                f"已预约网页抢卡接管（{sched_dt.astimezone().strftime('%H:%M:%S')} 开始 · {chain_label}）"
                if sched_dt
                else f"网页抢卡接管监听中（目标 {chain_label} · 账号 {alabel} · 已过滤 {len(baseline)} 台存量实例）"
            )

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

        threading.Thread(
            target=self._watch_worker,
            args=(my_run_id, my_stop, my_wake, sched_dt),
            name=f"colabhub-web-adopt-{my_run_id}",
            daemon=True,
        ).start()
        return {"ok": True, **self.get_status()}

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
            if was:
                self._status_text = "已手动停止网页抢卡监听"
        if was:
            self._push_log("已停止网页抢卡自动接管监听")
        return {"ok": True, **self.get_status()}

    def resume_after_human(self) -> dict[str, Any]:
        with self._lock:
            self._paused_human = False
            self._paused_reason = ""
            if self._watching:
                self._status_text = f"人工验证已确认，继续监听网页抢卡（{self._account_label}）"
            self._wake_event.set()
        self._push_log("用户已确认完成浏览器登录/验证，恢复网页抢卡与自动接管", "info")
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
    ) -> tuple[Optional[dict[str, Any]], bool]:
        """Adopt a browser assignment, probe specs/VRAM, inject secrets, configure watchdog & init script.

        Returns `(adopted_info_or_none, rejected_for_vram)`.
        """
        ep = str(getattr(assignment, "endpoint", ""))
        with self._lock:
            if ep and ep in self._adopting_endpoints:
                self._push_log(f"实例 {ep} 正在接管中，跳过重复并发触发", "info")
                return None, False
            if ep:
                self._adopting_endpoints.add(ep)
        try:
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

            vram_warning = ""
            if min_vram_gb > 0 and not vram_meets_minimum(vram_gb, min_vram_gb):
                actual_str = f"{vram_gb:.1f} GB" if vram_gb is not None else "未知"
                if auto_reject_low_vram:
                    with self._lock:
                        self._vram_rejections += 1
                        self._rejected_endpoints.add(sess.endpoint)
                    self._push_log(
                        f"显存验收未通过：{hw} 实测 {actual_str} < {min_vram_gb:g} GB，已自动释放降级实例 {sess.endpoint} 并继续等待",
                        "warn",
                    )
                    try:
                        self._engine.stop_runtime(sess.endpoint, account=account_id)
                    except Exception as stop_exc:
                        self._push_log(f"自动释放不达标网页实例失败：{stop_exc}", "warn")
                    return None, True
                vram_warning = f"显存 {actual_str} 低于目标 {min_vram_gb:g} GB（已按保守模式保留）"
                self._push_log(vram_warning, "warn")

            # Auto-attach Cloud Watchdog if configured
            watchdog_applied = False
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
                    self._push_log(f"自动挂载看门狗失败（实例已保留）：{str(wd_exc)[:160]}", "warn")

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
                            account=account_id,
                        )
                        init_meta = {"init_job_id": job["job_id"], "init_status": "running"}
                        self._push_log(f"已自动启动接管后初始化长任务：{job['job_id']}", "info")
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
                    self._push_log(f"接管后初始化脚本启动失败：{str(init_exc)[:160]}", "warn")
                    init_meta = {"init_status": "error", "init_error": str(init_exc)[:160]}

            adopted = {
                "session": sess.name,
                "endpoint": sess.endpoint,
                "hardware": hardware_label(sess.accelerator),
                "shape": shape_display_label(sess.machine_shape),
                "account_id": account_id,
                "account_label": account_label,
                "vram_gb": round(vram_gb, 1) if vram_gb is not None else None,
                "gpu_name": specs.get("gpu_name") if isinstance(specs, dict) else None,
                "region": specs.get("region") if isinstance(specs, dict) else None,
                "web_url": build_colab_web_url(sess.endpoint),
                "source": source,
                "watchdog_applied": watchdog_applied,
                "vram_warning": vram_warning,
                "acquired_at": datetime.now(timezone.utc).isoformat(),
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
        max_runtime_minutes: Optional[int] = None,
        idle_stop_minutes: Optional[int] = None,
        spending_cap_cu: Optional[float] = None,
        keep_paths: str = "",
        keep_dest_dir: str = "",
        keep_local_dir: str = "",
        only_unmanaged: bool = False,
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
            local_eps = {s.endpoint for s in store.list().values()}
        except Exception:
            pass

        # Prefer unadopted browser `[?]` assignments; only fall back to managed assignment on explicit manual click.
        candidates = [a for a in assignments if str(getattr(a, "endpoint", "")) not in local_eps]
        if not candidates:
            if only_unmanaged:
                return {"ok": True, "adopted": None, "skipped_already_managed": True, **self.get_status()}
            target_assignment = assignments[0]
        else:
            candidates.sort(
                key=lambda a: (
                    0
                    if hardware_label(getattr(getattr(a, "accelerator", None), "value", "CPU")) != "CPU"
                    else 1
                )
            )
            target_assignment = candidates[0]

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

        adopted, rejected = self._run_post_adopt_pipeline(
            target_assignment,
            account_id=aid,
            account_label=alabel,
            session_name=(session_name or "").strip(),
            min_vram_gb=float(min_vram_gb or 0.0),
            auto_reject_low_vram=bool(auto_reject_low_vram),
            watchdog_preset=wd_preset,
            init_script=(init_script or "").strip(),
            source="manual_adopt_now",
        )
        if rejected or adopted is None:
            return {"ok": False, "rejected_for_vram": True, **self.get_status()}

        with self._lock:
            self._adopted_runtime = adopted
            self._watching = False
            self._run_id += 1
            self._stop_event.set()
            self._status_text = f"已立即接管网页实例：{adopted['hardware']} ({adopted['session']})"
        if self._on_acquired is not None:
            try:
                self._on_acquired(adopted)
            except Exception:
                pass
        return {"ok": True, "adopted": adopted, **self.get_status()}

    def _scan_and_adopt_once(self, run_id: int, source: str) -> bool:
        """Check `list_assignments()` for a newly created runtime outside baseline. Returns True if adopted."""
        with self._lock:
            if run_id != self._run_id or not self._watching:
                return False
            aid = self._account_id
            alabel = self._account_label
            baseline = set(self._baseline_endpoints)
            rejected = set(self._rejected_endpoints)
            session_name = self._session_name
            min_vram_gb = self._min_vram_gb
            auto_reject = self._auto_reject_low_vram
            wd_preset = dict(self._watchdog_preset)
            init_script = self._init_script
            self._checks += 1

        assignments = self._list_assignments_fn(aid)
        if assignments is None:
            with self._lock:
                if run_id == self._run_id:
                    self._last_error = "查询 list_assignments 暂时失败，下周期重试"
            return False

        # Prune stopped endpoints from baseline so re-allocations are cleanly tracked.
        live_eps = {str(a.endpoint) for a in assignments if getattr(a, "endpoint", None)}
        with self._lock:
            self._baseline_endpoints &= live_eps

        new_assignments = [
            a
            for a in assignments
            if str(getattr(a, "endpoint", ""))
            and str(a.endpoint) not in baseline
            and str(a.endpoint) not in rejected
        ]
        if not new_assignments:
            return False

        # Prefer GPU/TPU over plain CPU if multiple appear simultaneously.
        new_assignments.sort(
            key=lambda a: (
                0
                if hardware_label(getattr(getattr(a, "accelerator", None), "value", "CPU")) != "CPU"
                else 1
            )
        )

        for candidate in new_assignments:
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
                )
            except Exception as exc:
                with self._lock:
                    if run_id == self._run_id:
                        self._last_error = f"接管异常：{str(exc)[:200]}"
                self._push_log(f"自动接管网页实例出错：{str(exc)[:180]}", "warn")
                continue

            if was_rejected:
                continue

            if adopted is not None:
                try:
                    record_sniper_outcome(str(adopted.get("hardware") or "GPU"), hit=True, source="web")
                except Exception:
                    pass
                with self._lock:
                    if run_id != self._run_id:
                        return False
                    self._adopted_runtime = adopted
                    self._acquired_in_watch = True
                    self._watching = False
                    self._paused_human = False
                    self._last_error = ""
                    vram_note = f" · {adopted['vram_gb']}GB" if adopted.get("vram_gb") else ""
                    self._status_text = (
                        f"已自动接管网页实例 {adopted['hardware']}{vram_note} ({adopted['session']})"
                    )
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

        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._webhook_hits += 1
            self._last_webhook_at = now_iso
            self._last_webhook_summary = summary[:200]
            watching = self._watching
            if watching:
                self._wake_event.set()

        self._push_log(f"收到网页抢卡 Webhook 通知：{summary[:160]}", "info")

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

    def _refresh_backend_runtime_hint(self) -> tuple[list[str], list[str], bool]:
        """Short-cached backend runtime check so Chrome extension detects background-tab WS false disconnects."""
        now = time.monotonic()
        with self._lock:
            if (now - self._backend_cache_mono) < 8.0:
                return (
                    list(self._backend_active_endpoints),
                    list(self._backend_active_hardwares),
                    self._backend_has_new_gpu,
                )
            aid = self._account_id or get_active_account_id(load_settings()) or ""
            baseline = set(self._baseline_endpoints)
            rejected = set(self._rejected_endpoints)
            watching = self._watching
        if not aid:
            return [], [], False
        try:
            assignments = self._list_assignments_fn(aid)
        except Exception:
            assignments = None
        if assignments is None:
            with self._lock:
                return (
                    list(self._backend_active_endpoints),
                    list(self._backend_active_hardwares),
                    self._backend_has_new_gpu,
                )
        eps: list[str] = []
        hws: list[str] = []
        has_new_gpu = False
        for a in assignments:
            ep = str(getattr(a, "endpoint", "") or "")
            if not ep:
                continue
            acc_obj = getattr(a, "accelerator", None)
            acc_val = acc_obj.value if hasattr(acc_obj, "value") else str(acc_obj or "NONE")
            hw = hardware_label(acc_val)
            eps.append(ep)
            hws.append(hw)
            if hw != "CPU" and ep not in rejected and (not watching or ep not in baseline):
                has_new_gpu = True
        with self._lock:
            self._backend_cache_mono = now
            self._backend_active_endpoints = eps
            self._backend_active_hardwares = hws
            self._backend_has_new_gpu = has_new_gpu
        return eps, hws, has_new_gpu

    def get_extension_state(self) -> dict[str, Any]:
        eps, hws, has_new_gpu = self._refresh_backend_runtime_hint()
        with self._lock:
            return {
                "ok": True,
                "watching": self._watching,
                "paused_human": self._paused_human,
                "paused_reason": self._paused_reason,
                "account_label": self._account_label,
                "targets": [t["accelerator"] for t in self._targets_queue],
                "high_mem": bool(self._targets_queue[0]["high_mem"]) if self._targets_queue else False,
                "min_vram_gb": self._min_vram_gb,
                "interval_seconds": self._extension_interval,
                "scheduled_start_at": self._scheduled_start_at,
                "acquired": bool(self._acquired_in_watch and self._adopted_runtime is not None),
                "backend_active_count": len(eps),
                "backend_active_hardwares": hws,
                "backend_has_new_gpu": has_new_gpu,
            }

    def on_extension_heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
        now_iso = datetime.now(timezone.utc).isoformat()
        st = str(payload.get("state") or "idle").strip()[:40]
        msg = str(payload.get("message") or "").strip()[:200]
        tab_url = str(payload.get("tab_url") or "").strip()[:200]
        target = str(payload.get("current_target") or "").strip()[:32]
        ver = str(payload.get("extension_version") or "").strip()[:24]
        try:
            attempt = int(payload.get("attempt") or 0)
        except (TypeError, ValueError):
            attempt = 0

        with self._lock:
            self._ext_last_seen_mono = time.monotonic()
            self._ext_last_seen_at = now_iso
            self._ext_state = st
            self._ext_message = msg
            self._ext_attempt = attempt
            self._ext_target = target
            self._ext_tab_url = tab_url
            if ver:
                self._ext_version = ver
            if self._watching and msg and not self._paused_human:
                self._status_text = f"Chrome 扩展运行中（{st}）：{msg}"
        if st == "sniping" and target and attempt > 0:
            try:
                record_sniper_outcome(target, hit=False, source="web")
            except Exception:
                pass
        return self.get_extension_state()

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
        reason = str(payload.get("reason") or "captcha_or_login").strip()[:80]
        msg = str(
            payload.get("message") or "Colab 网页端出现登录确认或人机验证，已自动暂停抢卡"
        ).strip()[:200]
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
                "poll_interval": self._poll_interval,
                "extension_interval": self._extension_interval,
                "scheduled_start_at": self._scheduled_start_at,
                "has_init_script": bool(self._init_script),
                "watchdog_preset": dict(self._watchdog_preset),
                "checks": self._checks,
                "webhook_hits": self._webhook_hits,
                "last_webhook_at": self._last_webhook_at,
                "last_webhook_summary": self._last_webhook_summary,
                "paused_human": self._paused_human,
                "paused_reason": self._paused_reason,
                "status_text": self._status_text,
                "last_error": self._last_error,
                "adopted_runtime": dict(self._adopted_runtime) if self._adopted_runtime else None,
                "logs": list(self._logs),
            }
            if include_secrets:
                res["bridge_token"] = tok
            return res
