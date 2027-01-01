"""Unit & integration tests for Route 1 Browser Web Sniper + Local Loopback Webhook Bridge."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Optional

import pytest

import settings
from web_sniper_bridge import WebSniperManager


class _FakeAccel(Enum):
    CPU = "NONE"
    L4 = "L4"
    A100 = "A100"
    H100 = "H100"


class _FakeVariant(Enum):
    GPU = "GPU"
    DEFAULT = "DEFAULT"


class _FakeShape(Enum):
    STANDARD = 0
    HIGH_RAM = 1


@dataclass
class _FakeProxyInfo:
    token: str = "tok-web-123"
    url: str = "https://mock-proxy.colab.example"

    def expires_at(self) -> float:
        return time.time() + 3600


@dataclass
class _FakeAssignment:
    endpoint: str
    accelerator: _FakeAccel = _FakeAccel.A100
    variant: _FakeVariant = _FakeVariant.GPU
    machine_shape: _FakeShape = _FakeShape.STANDARD
    runtime_proxy_info: _FakeProxyInfo = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.runtime_proxy_info is None:
            self.runtime_proxy_info = _FakeProxyInfo()


@dataclass
class _FakeSession:
    name: str
    endpoint: str
    accelerator: str
    machine_shape: str = "STANDARD"


class _FakeEngine:
    def __init__(self, vram_by_ep: dict[str, float]) -> None:
        self._vram_by_ep = dict(vram_by_ep)
        self.adopted: list[str] = []
        self.stopped: list[str] = []
        self._local: dict[str, _FakeSession] = {}

    def _state_store(self, _aid: str) -> Any:
        eng = self

        class _Store:
            def list(self) -> dict[str, _FakeSession]:
                return dict(eng._local)

        return _Store()

    def adopt_web_assignment(
        self,
        assignment: _FakeAssignment,
        *,
        preferred_name: str = "",
        inject_secrets: bool = True,
        probe_specs: bool = True,
        account: str = "",
    ) -> tuple[_FakeSession, Optional[dict[str, Any]]]:
        ep = assignment.endpoint
        self.adopted.append(ep)
        sess = _FakeSession(
            name=preferred_name or f"web-{ep.split('-')[-1]}",
            endpoint=ep,
            accelerator=assignment.accelerator.value,
            machine_shape=assignment.machine_shape.name,
        )
        self._local[sess.name] = sess
        vram = self._vram_by_ep.get(ep)
        specs = (
            {"gpu_vram_total_gb": vram, "gpu_name": f"NVIDIA {assignment.accelerator.value}", "region": "us-central1"}
            if vram is not None
            else None
        )
        return sess, specs

    def stop_runtime(self, ep: str, account: str = "") -> str:
        self.stopped.append(ep)
        return ep


class _FakeWatchdog:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def configure(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"ok": True}


class _FakeDetachedJobs:
    def __init__(self) -> None:
        self.started: list[dict[str, Any]] = []

    def start_job(self, **kwargs: Any) -> dict[str, Any]:
        self.started.append(kwargs)
        return {"job_id": "job-web-init-01", "status": "running"}


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[dict[str, str]] = None,
    body: Optional[dict[str, Any]] = None,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    req_headers = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8")
        return err.code, {k.lower(): v for k, v in err.headers.items()}, (json.loads(raw) if raw else {})


@pytest.fixture
def isolated_account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(settings, "_data_dir", tmp_path)
    settings.save_settings(
        {
            "active_account": "user@example.com",
            "accounts": {
                "user@example.com": {"email": "user@example.com", "label": "Primary"},
            },
        }
    )
    return "user@example.com"


def test_web_bridge_auth_cors_and_token_rotation(isolated_account: str) -> None:
    eng = _FakeEngine({})
    mgr = WebSniperManager(
        engine=eng,
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _aid: [],
        preferred_port=0,
        auto_start_bridge=True,
    )
    try:
        st = mgr.get_status()
        assert st["bridge_running"] is True
        # Default model-visible status MUST redact raw bridge_token and mask webhook_url (C-3)
        assert "bridge_token" not in st
        assert "..." in st["webhook_url"]
        creds = mgr.get_bridge_credentials()
        base = creds["bridge_url"]
        old_tok = creds["bridge_token"]
        old_webhook = creds["webhook_url"]

        # Unauthenticated /health succeeds
        code, _hdrs, data = _http_json(f"{base}/health")
        assert code == 200 and data["ok"] is True

        # Protected route rejects missing or bad token
        code, _hdrs, _ = _http_json(f"{base}/api/state")
        assert code == 401
        code, _hdrs, _ = _http_json(f"{base}/webhook/wrong-token", method="POST", body={"event": "grabbed"})
        assert code == 401

        # CORS allowlist: allow chrome-extension:// and colab.research.google.com, deny evil origin
        ext_origin = "chrome-extension://" + ("a" * 32)
        code, hdrs, data = _http_json(
            f"{base}/api/state",
            headers={"Authorization": f"Bearer {old_tok}", "Origin": ext_origin},
        )
        assert code == 200 and data["ok"] is True
        assert hdrs.get("access-control-allow-origin") == ext_origin
        assert hdrs.get("access-control-allow-private-network") == "true"

        code, evil_hdrs, _ = _http_json(
            f"{base}/api/state",
            headers={"Authorization": f"Bearer {old_tok}", "Origin": "https://evil.example.com"},
        )
        assert code == 200
        assert "access-control-allow-origin" not in evil_hdrs

        # Rotating token immediately invalidates old webhook URL
        rot = mgr.rotate_token(include_secrets=True)
        assert rot["bridge_token"] != old_tok
        code_old, _, _ = _http_json(old_webhook, method="POST", body={"event": "ping"})
        assert code_old == 401
        code_new, _, res_new = _http_json(rot["webhook_url"], method="POST", body={"event": "ping"})
        assert code_new == 200 and res_new["triggered"] is True
    finally:
        mgr.shutdown()


def test_webhook_triggers_instant_web_adopt_vram_guard_watchdog_and_init(isolated_account: str) -> None:
    """Verify baseline filtering, downgraded 40GB auto-reject, 80GB adoption, Watchdog, and init_script."""
    existing_cpu = _FakeAssignment(endpoint="m-s-existing-cpu", accelerator=_FakeAccel.CPU)
    bad_a100_40g = _FakeAssignment(endpoint="m-s-a100-40g", accelerator=_FakeAccel.A100)
    good_a100_80g = _FakeAssignment(endpoint="m-s-a100-80g", accelerator=_FakeAccel.A100)

    cloud_state: list[_FakeAssignment] = [existing_cpu]
    eng = _FakeEngine({"m-s-a100-40g": 40.0, "m-s-a100-80g": 79.3})
    wd = _FakeWatchdog()
    jobs = _FakeDetachedJobs()
    notifs: list[tuple[str, str]] = []

    mgr = WebSniperManager(
        engine=eng,
        watchdog_manager=wd,
        detached_jobs=jobs,
        notify_fn=lambda t, b: notifs.append((t, b)),
        list_assignments_fn=lambda _aid: list(cloud_state),
        preferred_port=0,
        auto_start_bridge=True,
    )
    try:
        st = mgr.start_watch(
            accelerator="A100",
            fallback_accelerators="L4",
            min_vram_gb=80.0,
            auto_reject_low_vram=True,
            poll_interval=30,
            init_script="pip install -q vllm && nvidia-smi",
            max_runtime_minutes=180,
            idle_stop_minutes=30,
            spending_cap_cu=45.0,
            keep_paths="/content/checkpoints",
        )
        assert st["watching"] is True
        webhook_url = mgr.get_bridge_credentials()["webhook_url"]

        # Pre-existing CPU must NOT be adopted
        time.sleep(0.25)
        assert eng.adopted == []

        # Browser allocates a downgraded 40GB A100 and colab-gpu-grabber fires custom webhook
        cloud_state.append(bad_a100_40g)
        code, _, _ = _http_json(
            webhook_url,
            method="POST",
            body={"event": "grabbed", "title": "GPU Grabbed", "message": "A100 connected"},
        )
        assert code == 200

        # Wait for rejection of 40GB card
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and "m-s-a100-40g" not in eng.stopped:
            time.sleep(0.05)
        assert "m-s-a100-40g" in eng.stopped
        assert mgr.get_status()["vram_rejections"] == 1
        assert mgr.get_status()["watching"] is True

        # Browser retries and wins real 80GB A100 -> webhook fires -> instant adopt + watchdog + init job
        cloud_state.remove(bad_a100_40g)
        cloud_state.append(good_a100_80g)
        code, _, _ = _http_json(webhook_url, method="POST", body={"event": "grabbed"})
        assert code == 200

        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and mgr.get_status()["adopted_runtime"] is None:
            time.sleep(0.05)

        final = mgr.get_status()
        assert final["watching"] is False
        assert final["adopted_runtime"] is not None
        assert final["adopted_runtime"]["endpoint"] == "m-s-a100-80g"
        assert final["adopted_runtime"]["vram_gb"] == 79.3
        assert final["adopted_runtime"]["watchdog_applied"] is True
        assert final["adopted_runtime"]["init_job_id"] == "job-web-init-01"
        assert len(wd.calls) == 1
        assert wd.calls[0]["max_runtime_minutes"] == 180
        assert wd.calls[0]["spending_cap_cu"] == 45.0
        assert len(jobs.started) == 1
        assert any("网页抢卡已自动接管" in title for title, _ in notifs)
    finally:
        mgr.shutdown()


def test_extension_human_pause_resume_and_adopt_now(isolated_account: str) -> None:
    browser_gpu = _FakeAssignment(endpoint="m-s-h100-live", accelerator=_FakeAccel.H100)
    eng = _FakeEngine({"m-s-h100-live": 80.0})
    notifs: list[tuple[str, str]] = []

    mgr = WebSniperManager(
        engine=eng,
        notify_fn=lambda t, b: notifs.append((t, b)),
        list_assignments_fn=lambda _aid: [browser_gpu],
        preferred_port=0,
        auto_start_bridge=True,
    )
    try:
        creds = mgr.get_bridge_credentials()
        base = creds["bridge_url"]
        hdrs = {"Authorization": f"Bearer {creds['bridge_token']}"}

        # Companion extension heartbeat & human verification pause
        code, _, hb = _http_json(
            f"{base}/api/heartbeat",
            method="POST",
            headers=hdrs,
            body={"state": "sniping", "attempt": 3, "current_target": "H100", "extension_version": "1.2.0"},
        )
        assert code == 200 and hb["ok"] is True
        assert mgr.get_status()["extension_connected"] is True

        code, _, paused = _http_json(
            f"{base}/api/pause_human",
            method="POST",
            headers=hdrs,
            body={"reason": "captcha_detected", "message": "检测到 reCAPTCHA，已自动暂停"},
        )
        assert code == 200 and paused["paused_human"] is True
        assert mgr.get_status()["paused_human"] is True
        assert any("人工验证" in t for t, _ in notifs)

        # User completes verification in Chrome and clicks resume
        resumed = mgr.resume_after_human()
        assert resumed["paused_human"] is False

        # One-click adopt_now picks up unmanaged browser GPU immediately
        res = mgr.adopt_now(min_vram_gb=80.0)
        assert res["ok"] is True
        assert res["adopted"]["endpoint"] == "m-s-h100-live"
        assert res["adopted"]["hardware"] == "H100"
    finally:
        mgr.shutdown()


def test_one_click_chrome_auto_pair_nonce_security_and_launch(isolated_account: str) -> None:
    """Verify GET /pair HTML, one-time POST /api/pair CSRF/Origin guards, single-use nonce, and launch_chrome_auto_pair."""
    eng = _FakeEngine({})
    launched_urls: list[tuple[str, bool]] = []

    mgr = WebSniperManager(
        engine=eng,
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _aid: [],
        open_url_fn=lambda u, bg: (launched_urls.append((u, bg)) or True),
        preferred_port=0,
        auto_start_bridge=True,
    )
    try:
        creds = mgr.get_bridge_credentials()
        base = creds["bridge_url"]
        tok = creds["bridge_token"]

        # 1. GET /pair serves loopback HTML setup/handoff page without exposing bridge_token
        req = urllib.request.Request(f"{base}/pair", method="GET")
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            html_body = resp.read().decode("utf-8")
            assert "colabhub-pair-status" in html_body
            assert tok not in html_body

        # 2. start_watch(auto_launch_chrome=True) issues a fragment nonce (#nonce=...&autostart=1) and opens Chrome
        st = mgr.start_watch(accelerator="H100", auto_launch_chrome=True)
        assert st["watching"] is True
        assert len(launched_urls) == 1
        pair_url, was_bg = launched_urls[0]
        assert pair_url.startswith(f"{base}/pair#nonce=")
        assert "&autostart=1" in pair_url
        assert was_bg is False  # extension not connected yet -> foreground setup/handoff
        nonce = pair_url.split("#nonce=", 1)[1].split("&", 1)[0]
        assert nonce and tok not in pair_url

        # 3. CSRF guards: missing X-ColabHub-Extension header -> 403; untrusted Origin -> 403
        code_no_hdr, _, _ = _http_json(f"{base}/api/pair", method="POST", body={"nonce": nonce})
        assert code_no_hdr == 403
        code_bad_origin, _, _ = _http_json(
            f"{base}/api/pair",
            method="POST",
            body={"nonce": nonce},
            headers={"X-ColabHub-Extension": "1", "Origin": "https://evil.example.com"},
        )
        assert code_bad_origin == 403

        # 4. Legitimate extension exchange redeems nonce once and returns bridge_token + watching state
        ext_origin = "chrome-extension://" + ("b" * 32)
        code_ok, _, data_ok = _http_json(
            f"{base}/api/pair",
            method="POST",
            body={"nonce": nonce, "extension_version": "1.3.0"},
            headers={"X-ColabHub-Extension": "1", "Origin": ext_origin},
        )
        assert code_ok == 200 and data_ok["ok"] is True
        assert data_ok["bridge_url"] == base
        assert data_ok["bridge_token"] == tok
        assert data_ok["autostart"] is True
        assert data_ok["state"]["watching"] is True
        assert mgr.is_extension_connected() is True

        # 5. Replaying consumed nonce fails with 401
        code_replay, _, _ = _http_json(
            f"{base}/api/pair",
            method="POST",
            body={"nonce": nonce},
            headers={"X-ColabHub-Extension": "1", "Origin": ext_origin},
        )
        assert code_replay == 401

        # 6. Once extension is online, next auto-pair wake runs silently in background (bg=True)
        res_bg = mgr.launch_chrome_auto_pair(autostart=True)
        assert res_bg["background"] is True
        assert launched_urls[-1][1] is True
    finally:
        mgr.shutdown()
