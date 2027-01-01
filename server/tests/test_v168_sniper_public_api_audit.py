"""Comprehensive regression tests for v1.6.8 Sniper, Public API, Quota Project, and Web Bridge audit fixes."""

from __future__ import annotations

import http.client
import json
import logging
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import MagicMock

import pytest
import requests
from google.auth.exceptions import RefreshError
from pydantic import ValidationError

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from colab_cli.client import (
    Accelerator,
    ColabRequestError,
    Prod,
    Shape,
    TooManyAssignmentsError,
    Variant,
)

import gpu_leases
import public_api
import quota_project
import secrets_vault
import settings
import sniper
import web_sniper_bridge


class _FakeAccel(Enum):
    CPU = "NONE"
    T4 = "T4"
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
    token: str = "tok-1"
    url: str = "https://proxy.example.invalid"

    def expires_at(self) -> float:
        return time.time() + 3600


def _make_assignment(
    endpoint: str, accelerator: str = "A100", runtime_name: str = ""
) -> SimpleNamespace:
    acc_enum = getattr(_FakeAccel, accelerator.upper(), _FakeAccel.CPU)
    return SimpleNamespace(
        endpoint=endpoint,
        runtime_name=runtime_name,
        accelerator=acc_enum,
        variant=_FakeVariant.GPU if acc_enum != _FakeAccel.CPU else _FakeVariant.DEFAULT,
        machine_shape=_FakeShape.STANDARD,
        runtime_proxy_info=_FakeProxyInfo(),
    )


def _setup_account(tmp_path: Path, *, api_backend: str = "auto") -> str:
    settings.set_data_dir(tmp_path)
    settings.save_settings(
        {
            "active_account": "u@example.com",
            "api_backend": api_backend,
            "accounts": {
                "u@example.com": {
                    "id": "u@example.com",
                    "email": "u@example.com",
                    "label": "Primary",
                    "quota_project_id": "colabhub-api-test",
                    "colab_api_enabled": True,
                }
            },
        }
    )
    return "u@example.com"


def _make_http_err(
    status: int,
    msg: str = "error",
    *,
    reason: str = "",
    body: str = "",
    headers: Optional[dict[str, str]] = None,
) -> ColabRequestError:
    resp = requests.Response()
    resp.status_code = status
    resp.reason = reason or msg[:80]
    for hk, hv in (headers or {}).items():
        resp.headers[hk] = hv
    return ColabRequestError(msg, request=None, response=resp, response_body=body)


# ==================== [P0-4] DualEngineClient.unassign ====================


def test_p0_4_unassign_public_mode_never_swallows_list_errors_and_confirms_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P0-4] unassign() in public mode re-raises list errors and only returns {} when listed_ok confirms absence."""
    _setup_account(tmp_path, api_backend="public")

    for err in (
        TimeoutError("list timed out"),
        requests.exceptions.Timeout("read timed out"),
        ConnectionError("connection reset"),
        RefreshError("token expired"),
        RuntimeError("unexpected boom"),
    ):
        client = public_api.DualEngineClient(Prod(), SimpleNamespace(), account_id="u@example.com", api_backend="public")
        monkeypatch.setattr(client, "_list_assignments_public_v1beta", lambda e=err: (_ for _ in ()).throw(e))
        with pytest.raises(type(err)):
            client.unassign("m-s-unmapped-gpu")

    # Confirmed absence: _list_assignments_public_v1beta succeeds with empty list -> returns {}
    client_ok = public_api.DualEngineClient(Prod(), SimpleNamespace(), account_id="u@example.com", api_backend="public")
    monkeypatch.setattr(client_ok, "_list_assignments_public_v1beta", lambda: [])
    assert client_ok.unassign("m-s-gone") == {}

    # In auto mode, a list failure falls back to tunnel unassign instead of returning {}
    tunnel_called: list[str] = []
    client_auto = public_api.DualEngineClient(Prod(), SimpleNamespace(), account_id="u@example.com", api_backend="auto")
    monkeypatch.setattr(
        client_auto,
        "_list_assignments_public_v1beta",
        lambda: (_ for _ in ()).throw(TimeoutError("public timeout")),
    )
    monkeypatch.setattr(
        public_api.Client,
        "unassign",
        lambda self, ep: (tunnel_called.append(ep) or {"tunnel": ep}),
    )
    res = client_auto.unassign("m-s-auto-ep")
    assert res == {"tunnel": "m-s-auto-ep"}
    assert tunnel_called == ["m-s-auto-ep"]


# ==================== [P0-5] DualEngineClient._assign_public_v1beta & assign ====================


def test_p0_5_assign_never_falls_back_to_tunnel_after_post_dispatched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P0-5] Never fall back to /tun/m/assign after POST /v1beta/runtimes was dispatched."""
    _setup_account(tmp_path, api_backend="auto")
    tunnel_calls: list[str] = []

    def _fake_tunnel_assign(self, notebook_hash, variant=None, accelerator=None, shape=None):
        tunnel_calls.append(str(notebook_hash))
        return SimpleNamespace(endpoint="m-s-tunnel-dup")

    monkeypatch.setattr(public_api.Client, "assign", _fake_tunnel_assign)

    # 1. Clear pre-POST 403 / 404 / QuotaProjectError MAY fall back to tunnel in auto mode
    for pre_err in (
        quota_project.QuotaProjectError("BOOTSTRAP_FAILED", "no project"),
        _make_http_err(400, "Bad Request"),
        _make_http_err(403, "Forbidden"),
        _make_http_err(404, "Not Found"),
    ):
        tunnel_calls.clear()
        client = public_api.DualEngineClient(Prod(), SimpleNamespace(), account_id="u@example.com", api_backend="auto")
        monkeypatch.setattr(client, "_issue_public_request", lambda *a, e=pre_err, **kw: (_ for _ in ()).throw(e))
        res = client.assign(uuid.uuid4(), Variant.GPU, Accelerator.A100, Shape.STANDARD)
        assert res.endpoint == "m-s-tunnel-dup"
        assert len(tunnel_calls) == 1

    # 2. Post-dispatch 500 on POST -> MUST NOT fall back to tunnel
    tunnel_calls.clear()
    client_500 = public_api.DualEngineClient(Prod(), SimpleNamespace(), account_id="u@example.com", api_backend="auto")
    monkeypatch.setattr(
        client_500,
        "_issue_public_request",
        lambda *a, **kw: (_ for _ in ()).throw(_make_http_err(500, "Internal Server Error")),
    )
    with pytest.raises(ColabRequestError) as exc_info:
        client_500.assign(uuid.uuid4(), Variant.GPU, Accelerator.A100, Shape.STANDARD, single_attempt=True)
    assert getattr(exc_info.value, "_colabhub_no_tunnel_fallback", False) is True
    assert tunnel_calls == []

    # 3. POST succeeds, then :wait fails with 404 or ValidationError -> MUST NOT fall back to tunnel
    tunnel_calls.clear()
    client_wait = public_api.DualEngineClient(Prod(), SimpleNamespace(), account_id="u@example.com", api_backend="auto")
    step = {"n": 0}

    def _post_then_wait_fail(path, method="GET", **kw):
        step["n"] += 1
        if method == "POST":
            return {"name": "operations/op-post-ok", "done": False}
        raise _make_http_err(404, "Operation not found")

    monkeypatch.setattr(client_wait, "_issue_public_request", _post_then_wait_fail)
    with pytest.raises(ColabRequestError) as exc_wait:
        client_wait.assign(uuid.uuid4(), Variant.GPU, Accelerator.A100, Shape.STANDARD, single_attempt=True)
    assert getattr(exc_wait.value, "_colabhub_no_tunnel_fallback", False) is True
    assert tunnel_calls == []

    # 4. POST returns malformed Operation (ValidationError) -> MUST NOT fall back to tunnel
    tunnel_calls.clear()
    client_val = public_api.DualEngineClient(Prod(), SimpleNamespace(), account_id="u@example.com", api_backend="auto")
    monkeypatch.setattr(client_val, "_issue_public_request", lambda *a, **kw: {"done": "not-a-bool-obj", "error": "bad"})
    with pytest.raises(ValidationError) as exc_val:
        client_val.assign(uuid.uuid4(), Variant.GPU, Accelerator.A100, Shape.STANDARD, single_attempt=True)
    assert getattr(exc_val.value, "_colabhub_no_tunnel_fallback", False) is True
    assert tunnel_calls == []


# ==================== [P0-6] _is_uncertain_network_error ====================


def test_p0_6_uncertain_network_error_treats_502_503_504_as_uncertain_not_stockout() -> None:
    """[P0-6] HTTP 502/503/504 (including 'Service Unavailable') are uncertain network errors; real stockouts are False."""
    assert sniper._is_uncertain_network_error(_make_http_err(502, "502 Bad Gateway")) is True
    assert sniper._is_uncertain_network_error(_make_http_err(503, "503 Service Unavailable", reason="Service Unavailable")) is True
    assert sniper._is_uncertain_network_error(_make_http_err(504, "504 Gateway Timeout")) is True
    assert sniper._is_uncertain_network_error(RuntimeError("HTTP 503 Service Unavailable")) is True

    # Real stockouts and explicit capacity phrases remain False
    stockout_503 = _make_http_err(
        503,
        "RESOURCE_EXHAUSTED",
        reason="RESOURCE_EXHAUSTED",
        headers={"X-ColabHub-Grpc-Code": "8"},
    )
    assert sniper._is_uncertain_network_error(stockout_503) is False
    assert sniper._is_uncertain_network_error(RuntimeError("A100 is currently unavailable")) is False
    assert sniper._is_uncertain_network_error(RuntimeError("No backend available for GPU")) is False


# ==================== [P0-7 part 4] adopt_now lease & low-VRAM protection ====================


def test_p0_7_part4_adopt_now_respects_gpu_lease_and_never_stops_managed_or_leased(
    tmp_path: Path,
) -> None:
    """[P0-7 part 4] adopt_now checks GpuLeaseManager before mutating managed VMs and never stops managed/leased VMs."""
    aid = _setup_account(tmp_path)
    managed_a100 = _make_assignment("m-s-managed-40g", "A100", "runtimes/r-managed-40g")

    stopped: list[str] = []
    wd_calls: list[dict[str, Any]] = []
    init_calls: list[dict[str, Any]] = []

    class _FakeEngine:
        def _state_store(self, _aid: str):
            return SimpleNamespace(
                list=lambda: {
                    "my-a100": SimpleNamespace(
                        name="my-a100",
                        endpoint="m-s-managed-40g",
                        runtime_name="runtimes/r-managed-40g",
                    )
                }
            )

        def adopt_web_assignment(self, a, **_kw):
            return (
                SimpleNamespace(
                    name="my-a100",
                    endpoint=a.endpoint,
                    accelerator="A100",
                    machine_shape="STANDARD",
                ),
                {"gpu_vram_total_gb": 40.0},
            )

        def stop_runtime(self, ep: str, account: str = "") -> str:
            stopped.append(ep)
            return ep

    wd = SimpleNamespace(configure=lambda **kw: wd_calls.append(kw))
    jobs = SimpleNamespace(start_job=lambda **kw: (init_calls.append(kw) or {"job_id": "j-1"}))

    gpu_leases.GpuLeaseManager().acquire_lease(
        "m-s-managed-40g",
        owner="agent-owner-A",
        session="my-a100",
        account_id=aid,
        hardware="A100",
        runtime_name="runtimes/r-managed-40g",
    )

    mgr = web_sniper_bridge.WebSniperManager(
        engine=_FakeEngine(),
        watchdog_manager=wd,
        detached_jobs=jobs,
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _aid: [managed_a100],
        preferred_port=0,
        auto_start_bridge=False,
    )
    try:
        # Another agent (or unauthenticated caller) is blocked by lease BEFORE any mutation
        with pytest.raises(RuntimeError, match="agent-owner-A"):
            mgr.adopt_now(
                owner="agent-other-B",
                max_runtime_minutes=60,
                init_script="echo hi",
                min_vram_gb=80.0,
                auto_reject_low_vram=True,
            )
        assert wd_calls == []
        assert init_calls == []
        assert stopped == []

        # Lease owner can re-adopt, BUT auto_reject_low_vram MUST NEVER stop the managed/leased 40GB VM
        res = mgr.adopt_now(
            owner="agent-owner-A",
            min_vram_gb=80.0,
            auto_reject_low_vram=True,
        )
        assert res["ok"] is True
        assert res["adopted"]["endpoint"] == "m-s-managed-40g"
        assert stopped == []

        # Also directly test _run_post_adopt_pipeline on an UNMANAGED but leased VM -> still never stops
        unmanaged_leased = _make_assignment("m-s-unmanaged-leased", "A100", "runtimes/r-ul")
        gpu_leases.GpuLeaseManager().acquire_lease(
            "m-s-unmanaged-leased",
            owner="agent-owner-C",
            session="ul",
            account_id=aid,
            hardware="A100",
            runtime_name="runtimes/r-ul",
        )
        adopted_ul, rejected_ul = mgr._run_post_adopt_pipeline(
            unmanaged_leased,
            account_id=aid,
            account_label="Primary",
            session_name="",
            min_vram_gb=80.0,
            auto_reject_low_vram=True,
            watchdog_preset={},
            init_script="",
            source="test",
        )
        assert rejected_ul is False
        assert adopted_ul is not None
        assert stopped == []
    finally:
        mgr.shutdown()


# ==================== [P0-8] Dual-key endpoint expansion ====================


def test_p0_8_dual_key_endpoint_expansion_protects_baseline_managed_and_leased(
    tmp_path: Path,
) -> None:
    """[P0-8] Dual-key expansion protects baseline/managed/leased runtimes across Tunnel endpoint <-> Public runtime_name."""
    aid = _setup_account(tmp_path)
    settings.record_runtime_name("m-s-base-t4", "runtimes/r-base-t4", account_id=aid)

    expanded = web_sniper_bridge._expand_endpoint_ids("m-s-base-t4", account_id=aid)
    assert {"m-s-base-t4", "runtimes/r-base-t4", "r-base-t4"}.issubset(expanded)
    assert "m-s-base-t4" in web_sniper_bridge._expand_endpoint_ids("r-base-t4", account_id=aid)

    # Lease stored with Tunnel endpoint + runtime_name (no settings map required!)
    gpu_leases.GpuLeaseManager().acquire_lease(
        "m-s-leased-l4",
        owner="subagent-1",
        session="leased-l4",
        account_id=aid,
        hardware="L4",
        runtime_name="runtimes/r-leased-l4",
    )

    # Start watch while Tunnel returns m-s-base-t4
    live: list[Any] = [_make_assignment("m-s-base-t4", "T4", "")]
    unassigned: list[tuple[str, str, str]] = []

    engine = MagicMock()
    engine._state_store.return_value = MagicMock(list=MagicMock(return_value={}))

    mgr = web_sniper_bridge.WebSniperManager(
        engine=engine,
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _aid: list(live),
        unassign_endpoint_fn=lambda a, e, r: (unassigned.append((a, e, r)) or True),
        preferred_port=0,
        auto_start_bridge=False,
    )
    try:
        mgr.start_watch(accelerator="H100", account=aid)
        with mgr._lock:
            mgr._stop_event.set()
            run_id = mgr._run_id
            # Simulate legacy persisted baseline containing only the Tunnel endpoint
            mgr._baseline_endpoints = {"m-s-base-t4"}

        # Now Public API returns the baseline VM by runtime ID `r-base-t4`, the leased VM by `r-leased-l4`,
        # AND a genuinely new unprotected downgraded T4 (`r-new-down`)
        live[:] = [
            _make_assignment("r-base-t4", "T4", "runtimes/r-base-t4"),
            _make_assignment("r-leased-l4", "L4", "runtimes/r-leased-l4"),
            _make_assignment("r-new-down", "T4", "runtimes/r-new-down"),
        ]

        protected = mgr._get_protected_endpoints(aid)
        assert "r-base-t4" in protected
        assert "runtimes/r-leased-l4" in protected
        assert "r-leased-l4" in protected

        mgr._scan_and_adopt_once(run_id, source="poll")

        # Baseline MUST NOT have been pruned, and ONLY r-new-down may be released!
        assert "m-s-base-t4" in mgr._baseline_endpoints
        assert [ep for (_, ep, _) in unassigned] == ["r-new-down"]

        # Once baseline VM truly disappears, it IS pruned cleanly
        live[:] = []
        mgr._scan_and_adopt_once(run_id, source="poll")
        assert mgr._baseline_endpoints == set()
    finally:
        mgr.shutdown()


# ==================== [P0-14 part 2] No settings.json write on auto_start_bridge=False ====================


def test_p0_14_part2_web_sniper_auto_start_false_does_not_write_settings_json(
    tmp_path: Path,
) -> None:
    """[P0-14 part 2] WebSniperManager(auto_start_bridge=False) and get_status() must not create/write settings.json."""
    settings.set_data_dir(tmp_path)
    sp = settings.settings_path()
    assert not sp.exists()

    mgr = web_sniper_bridge.WebSniperManager(
        engine=SimpleNamespace(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _aid: [],
        preferred_port=0,
        auto_start_bridge=False,
    )
    try:
        assert not sp.exists()
        st = mgr.get_status()
        assert st["bridge_running"] is False
        assert st["bridge_token_masked"] == ""
        assert st["webhook_url"] == ""
        assert not sp.exists()

        # Lazy init happens when credentials/bridge are actually requested
        creds = mgr.get_bridge_credentials()
        assert creds["bridge_running"] is True
        assert creds["bridge_token"]
        assert sp.exists()
        persisted = settings.load_settings()
        assert persisted.get("web_bridge_token") == creds["bridge_token"]
    finally:
        mgr.shutdown()


# ==================== [P1-1] Rate-limit 429 vs stockout gRPC 8 ====================


def test_p1_1_grpc_code8_rate_limit_429_classified_as_rate_limit_not_stockout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P1-1] gRPC code 8 rate-limit maps to HTTP 429 without grpc_code=8; HTTP 429 with RESOURCE_EXHAUSTED body is rate-limit."""
    _setup_account(tmp_path, api_backend="public")
    client = public_api.DualEngineClient(Prod(), SimpleNamespace(), account_id="u@example.com", api_backend="public")
    op_resp = {
        "name": "operations/op-rl",
        "done": True,
        "error": {
            "code": 8,
            "status": "RESOURCE_EXHAUSTED",
            "message": "Rate limit exceeded; too many requests.",
        },
    }
    monkeypatch.setattr(client, "_issue_public_request", lambda *a, **kw: op_resp)

    with pytest.raises(ColabRequestError) as exc_info:
        client._assign_public_v1beta(
            uuid.uuid4(), Variant.GPU, Accelerator.A100, Shape.STANDARD, single_attempt=True
        )
    exc = exc_info.value
    assert exc.response is not None
    assert exc.response.status_code == 429
    assert exc.response.headers.get("X-ColabHub-Grpc-Code") != "8"
    assert getattr(exc, "grpc_code", None) != 8
    assert sniper._is_public_api_stockout(exc) is False
    assert sniper._is_rate_limit_error(exc) is True

    # Direct HTTP 429 whose JSON body contains RESOURCE_EXHAUSTED + code 8 MUST still be rate limit
    raw_429 = _make_http_err(
        429,
        "Too Many Requests",
        body='{"error":{"code":8,"status":"RESOURCE_EXHAUSTED","message":"Quota exceeded"}}',
    )
    assert sniper._is_public_api_stockout(raw_429) is False
    assert sniper._is_rate_limit_error(raw_429) is True


# ==================== [P1-2] Ineligible fallback + cold throttle abort guard ====================


def test_p1_2_ineligible_fallback_does_not_throttle_or_abort_eligible_cold_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P1-2] An ineligible fallback card must neither throttle an eligible cold card nor trigger premature abort."""
    aid = _setup_account(tmp_path)
    probed_hws: list[str] = []

    class _FakeEngine:
        def create_runtime(self, accelerator="", **_kw):
            probed_hws.append(accelerator)
            raise RuntimeError("RESOURCE_EXHAUSTED")

    class _FakePubClient:
        def should_use_public_api(self) -> bool:
            return True

        def is_spec_eligible(self, hw: str, high_mem: bool = False) -> Optional[bool]:
            return False if hw == "A100" else True

    monkeypatch.setattr(sniper, "load_credentials_for_account", lambda _a: (object(), None, aid))
    monkeypatch.setattr(sniper, "create_colab_client", lambda _c, account_id="": (None, _FakePubClient()))

    mgr = sniper.SniperQueueManager(
        engine=_FakeEngine(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _a: set(),
    )
    # Pre-seed H100 as cold (streak=12 >= COLD_STREAK_THRESHOLD) and attempt=12 so next round is 13 (13 % 3 != 0)
    mgr._running = True
    mgr._attempts = 12
    mgr._card_miss_streak = {"H100:std": 12}

    rounds_done = {"n": 0}

    def _fake_wait(stop_ev, _sec: float) -> str:
        rounds_done["n"] += 1
        if rounds_done["n"] >= 3:
            stop_ev.set()
            return "stop"
        return "timeout"

    monkeypatch.setattr(mgr, "_wait_interruptible", _fake_wait)

    targets = [
        {"priority": 1, "accelerator": "H100", "variant": "GPU", "high_mem": False, "shape": "Standard"},
        {"priority": 2, "accelerator": "A100", "variant": "GPU", "high_mem": False, "shape": "Standard"},
    ]
    mgr._worker(
        run_id=mgr._run_id,
        stop_ev=mgr._stop_event,
        acct_pool=[{"id": aid, "label": "Primary"}],
        targets=targets,
        base_interval=30,
        session_name="",
        min_vram_gb=0.0,
        sched_dt=None,
        init_script="",
        off_peak_mode="off",
    )

    # Sniper MUST NOT have permanently aborted on round 13 when H100 was throttled and A100 was ineligible;
    # and on rounds 14 & 15, A100 is in known_ineligible_keys so H100 is probed every round!
    assert rounds_done["n"] == 3
    assert len(probed_hws) >= 2
    assert all(hw == "H100" for hw in probed_hws)


# ==================== [P1-3] Anti-duplicate reconciliation filtering ====================


def test_p1_3_sniper_anti_dup_reconciliation_filters_managed_leased_and_wrong_hw(
    tmp_path: Path,
) -> None:
    """[P1-3] Anti-dup reconciliation skips StateStore-managed, GpuLease-leased, and wrong-hardware endpoints."""
    aid = _setup_account(tmp_path)

    gpu_leases.GpuLeaseManager().acquire_lease(
        "ep-leased-a100",
        owner="agent-busy",
        session="busy-a100",
        account_id=aid,
        hardware="A100",
    )

    snapshots = [
        [],
        [
            _make_assignment("ep-managed-a100", "A100"),
            _make_assignment("ep-leased-a100", "A100"),
            _make_assignment("ep-wrong-l4", "L4"),
        ],
    ]

    class _FakeEngine:
        def _state_store(self, _aid: str):
            return SimpleNamespace(
                list=lambda: {"m": SimpleNamespace(endpoint="ep-managed-a100")}
            )

        def create_runtime(self, **_kw):
            raise TimeoutError("Read timed out")

        def resolve_or_create_session(self, session="", **_kw):
            return SimpleNamespace(name=session, endpoint=session, accelerator="A100", machine_shape=0), False

    mgr = sniper.SniperQueueManager(
        engine=_FakeEngine(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _aid: snapshots.pop(0),
    )
    sess, _vram, err, rej = mgr._try_acquire_once(
        acct={"id": aid, "label": "Primary"},
        target={"accelerator": "A100", "high_mem": False},
        session_name="",
        min_vram_gb=80.0,
    )
    assert sess is None
    assert isinstance(err, TimeoutError)
    assert rej is False
    assert mgr.get_status()["anti_dup_recoveries"] == 0

    # Now test: reconciled VM gets leased before VRAM rejection -> stop_runtime MUST NOT be called!
    stopped: list[str] = []
    snapshots2 = [[], [_make_assignment("ep-reconciled-40g", "A100")]]

    class _FakeEngineLeaseRace:
        def _state_store(self, _aid: str):
            return SimpleNamespace(list=lambda: {})

        def create_runtime(self, **_kw):
            raise TimeoutError("Read timed out")

        def resolve_or_create_session(self, session="", **_kw):
            # Simulate concurrent subagent leasing the endpoint right as we probe specs
            gpu_leases.GpuLeaseManager().acquire_lease(
                session,
                owner="concurrent-agent",
                session=session,
                account_id=aid,
                hardware="A100",
            )
            return SimpleNamespace(name="rec-40g", endpoint=session, accelerator="A100", machine_shape=0), False

        def get_cached_specs(self, _ep, account_id=None):
            return {"gpu_vram_total_gb": 40.0}

        def stop_runtime(self, ep: str, account: str = ""):
            stopped.append(ep)
            return ep

    mgr2 = sniper.SniperQueueManager(
        engine=_FakeEngineLeaseRace(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _aid: snapshots2.pop(0),
    )
    sess2, vram2, _err2, rej2 = mgr2._try_acquire_once(
        acct={"id": aid, "label": "Primary"},
        target={"accelerator": "A100", "high_mem": False},
        session_name="",
        min_vram_gb=80.0,
    )
    assert sess2 is None and vram2 == 40.0 and rej2 is True
    assert stopped == []


# ==================== [P1-4] run_uuid & no resurrection / no stale merge on fresh start ====================


def test_p1_4_sniper_run_uuid_prevents_resurrection_and_fresh_start_skips_disk_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P1-4] _save_state aborts when disk is stopped or has a newer run_uuid; fresh start ignores stale disk attempts."""
    aid = _setup_account(tmp_path)
    monkeypatch.setattr(sniper, "load_credentials_for_account", lambda _a: (None, None, aid))

    mgr = sniper.SniperQueueManager(
        engine=SimpleNamespace(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _a: set(),
    )
    mgr._run_uuid = "uuid-run-1"
    mgr._running = True
    assert mgr._save_state(force=True) is True

    # Simulate another process stopping uuid-run-1 on disk
    sp = tmp_path / "sniper_state.json"
    disk = json.loads(sp.read_text(encoding="utf-8"))
    disk["running"] = False
    sp.write_text(json.dumps(disk), encoding="utf-8")

    # Worker/yield handler with same run_uuid and running=True MUST abort write (no resurrection!)
    assert mgr._save_state() is False
    assert json.loads(sp.read_text(encoding="utf-8"))["running"] is False

    # Simulate newer run_uuid on disk -> stale uuid-run-1 write MUST abort
    disk["run_uuid"] = "uuid-run-2"
    disk["running"] = True
    sp.write_text(json.dumps(disk), encoding="utf-8")
    assert mgr._save_state() is False
    assert json.loads(sp.read_text(encoding="utf-8"))["run_uuid"] == "uuid-run-2"

    # Brand-new start() with use_process_lock=True MUST NOT merge stale disk attempts/running=False
    sp.write_text(
        json.dumps(
            {
                "version": 2,
                "run_uuid": "old-run",
                "running": False,
                "attempts": 99,
                "updated_at": time.time(),
            }
        ),
        encoding="utf-8",
    )
    ran_attempt = threading.Event()

    class _CountingEngine:
        def create_runtime(self, **_kw):
            ran_attempt.set()
            raise RuntimeError("RESOURCE_EXHAUSTED")

    mgr_fresh = sniper.SniperQueueManager(
        engine=_CountingEngine(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _a: set(),
        use_process_lock=True,
    )
    mgr_fresh.start(accelerator="L4", interval=15)
    try:
        assert ran_attempt.wait(timeout=4.0)
        st = mgr_fresh.get_status()
        assert st["attempts"] == 1
        assert st["running"] is True
    finally:
        mgr_fresh.stop()


# ==================== [P1-5] Stale worker guard, active_count meta, lock timeout save ====================


def test_p1_5_stopped_worker_exits_before_post_acquire_and_lock_timeout_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P1-5 / v1.7.8 P0-4] Stopped worker exits cleanly on failure; if a live GPU was already allocated mid-flight, it is finalized & persisted (never leaked); lock timeout saves state."""
    aid = _setup_account(tmp_path)
    monkeypatch.setattr(sniper, "load_credentials_for_account", lambda _a: (None, None, aid))

    # 1. Stopped worker whose in-flight request fails (sess=None) exits immediately with zero side effects
    in_fail = threading.Event()
    release_fail = threading.Event()
    fail_effects: list[str] = []

    class _SlowFailEngine:
        def create_runtime(self, **_kw):
            in_fail.set()
            release_fail.wait(timeout=4.0)
            raise RuntimeError("RESOURCE_EXHAUSTED")

    mgr_fail = sniper.SniperQueueManager(
        engine=_SlowFailEngine(),
        notify_fn=lambda _t, _b: fail_effects.append("notify"),
        list_endpoints_fn=lambda _a: set(),
        on_acquired=lambda _a: fail_effects.append("on_acquired"),
    )
    mgr_fail.start(accelerator="L4", interval=15)
    assert in_fail.wait(timeout=4.0)
    mgr_fail.stop()
    release_fail.set()
    time.sleep(0.2)
    assert fail_effects == []
    assert mgr_fail.get_status()["running"] is False
    assert mgr_fail.get_status()["acquired_runtime"] is None

    # 2. Stopped worker whose in-flight request already allocated a live billing GPU finalizes & persists it (v1.7.8 P0-4)
    in_create = threading.Event()
    release_create = threading.Event()
    side_effects: list[str] = []

    class _SlowWinEngine:
        def create_runtime(self, **_kw):
            in_create.set()
            release_create.wait(timeout=4.0)
            return SimpleNamespace(
                name="late-win",
                endpoint="ep-late-win",
                accelerator="L4",
                machine_shape="STANDARD",
            )

    mgr = sniper.SniperQueueManager(
        engine=_SlowWinEngine(),
        notify_fn=lambda _t, _b: side_effects.append("notify"),
        list_endpoints_fn=lambda _a: set(),
        watchdog_manager=SimpleNamespace(configure=lambda **kw: side_effects.append("watchdog")),
        drive_mount_manager=SimpleNamespace(start_mount=lambda **kw: (side_effects.append("drive") or {"status": "mounted"})),
        detached_jobs=SimpleNamespace(start_job=lambda **kw: (side_effects.append("job") or {"job_id": "j"})),
        on_acquired=lambda _a: side_effects.append("on_acquired"),
    )
    mgr.start(
        accelerator="L4",
        interval=15,
        auto_mount_drive=True,
        max_runtime_minutes=60,
        init_script="echo should-not-run",
    )
    assert in_create.wait(timeout=4.0)
    mgr.stop()
    release_create.set()
    time.sleep(0.25)

    assert "watchdog" in side_effects and "notify" in side_effects
    assert mgr.get_status()["running"] is False
    assert mgr.get_status()["acquired_runtime"] is not None
    assert mgr.get_status()["acquired_runtime"]["endpoint"] == "ep-late-win"

    # Verify lock timeout sets running=False AND persists it to sniper_state.json
    import daemon

    monkeypatch.setattr(daemon, "try_acquire_sniper_lock", lambda: None)
    mono_calls = {"n": 0}
    real_mono = time.monotonic

    def _fast_timeout_mono() -> float:
        mono_calls["n"] += 1
        return 1000.0 if mono_calls["n"] == 1 else 2000.0

    monkeypatch.setattr(sniper.time, "monotonic", _fast_timeout_mono)
    mgr_lock = sniper.SniperQueueManager(
        engine=SimpleNamespace(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _a: set(),
        use_process_lock=True,
    )
    mgr_lock._run_uuid = "uuid-lock-to"
    mgr_lock._running = True
    mgr_lock._save_state(force=True)
    mgr_lock._worker(
        run_id=mgr_lock._run_id,
        stop_ev=mgr_lock._stop_event,
        acct_pool=[{"id": aid, "label": "Primary"}],
        targets=[{"priority": 1, "accelerator": "L4", "variant": "GPU", "high_mem": False, "shape": "Standard"}],
        base_interval=30,
        session_name="",
        min_vram_gb=0.0,
        sched_dt=None,
        init_script="",
    )
    monkeypatch.setattr(sniper.time, "monotonic", real_mono)
    assert mgr_lock.get_status()["running"] is False
    disk_after = json.loads((tmp_path / "sniper_state.json").read_text(encoding="utf-8"))
    assert disk_after["running"] is False
    assert "超时" in disk_after["status_text"]


# ==================== [P1-6] Atomic CAS in invalidate_quota_project ====================


def test_p1_6_invalidate_quota_project_atomic_cas(tmp_path: Path) -> None:
    """[P1-6] invalidate_quota_project performs expected_project_id CAS check atomically inside update_settings."""
    aid = _setup_account(tmp_path)
    assert quota_project.get_cached_quota_project(aid) == ("colabhub-api-test", True)

    # Mismatched expected_project_id MUST NOT invalidate
    assert (
        quota_project.invalidate_quota_project(
            aid, clear_project=True, expected_project_id="colabhub-api-stale"
        )
        is False
    )
    assert quota_project.get_cached_quota_project(aid) == ("colabhub-api-test", True)

    # Matching expected_project_id atomically disables (and clears when clear_project=True)
    assert (
        quota_project.invalidate_quota_project(
            aid, clear_project=True, expected_project_id="colabhub-api-test"
        )
        is True
    )
    assert quota_project.get_cached_quota_project(aid) == ("", False)


# ==================== [P2-1] on_extension_pause_human persists state ====================


def test_p2_1_on_extension_pause_human_persists_across_restore(tmp_path: Path) -> None:
    """[P2-1] on_extension_pause_human() persists paused_human=True so hot-reload/restart preserves pause."""
    aid = _setup_account(tmp_path)
    mgr = web_sniper_bridge.WebSniperManager(
        engine=SimpleNamespace(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [],
        preferred_port=0,
        auto_start_bridge=False,
    )
    try:
        mgr.start_watch(accelerator="H100", account=aid)
        mgr.on_extension_pause_human({"reason": "recaptcha", "message": "需要完成人机验证"})
        disk = json.loads((tmp_path / "web_sniper_state.json").read_text(encoding="utf-8"))
        assert disk["paused_human"] is True
        assert disk["paused_reason"] == "recaptcha"
    finally:
        mgr.shutdown()

    mgr2 = web_sniper_bridge.WebSniperManager(
        engine=SimpleNamespace(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [],
        preferred_port=0,
        auto_start_bridge=False,
    )
    try:
        res = mgr2.restore_from_disk()
        assert res["resumed"] is True
        assert mgr2.get_status()["paused_human"] is True
        assert mgr2.get_status()["paused_reason"] == "recaptcha"
    finally:
        mgr2.shutdown()


# ==================== [P2-2] Preserve inline A100:highmem on reload ====================


def test_p2_2_sniper_preserves_inline_highmem_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P2-2] start(accelerator='A100:highmem', high_mem=False) persists high_mem=True and restores High-RAM."""
    aid = _setup_account(tmp_path)
    monkeypatch.setattr(sniper, "load_credentials_for_account", lambda _a: (None, None, aid))

    block_ev = threading.Event()

    class _BlockingEngine:
        def create_runtime(self, **_kw):
            block_ev.wait(timeout=3.0)
            raise RuntimeError("RESOURCE_EXHAUSTED")

    mgr1 = sniper.SniperQueueManager(
        engine=_BlockingEngine(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _a: set(),
    )
    mgr1.start(
        accelerator="A100:highmem",
        high_mem=False,
        fallback_accelerators="T4:highmem,L4",
        interval=30,
    )
    try:
        disk = json.loads((tmp_path / "sniper_state.json").read_text(encoding="utf-8"))
        assert disk["params"]["high_mem"] is True
        assert disk["targets_queue"][0]["accelerator"] == "A100"
        assert disk["targets_queue"][0]["high_mem"] is True
        assert disk["targets_queue"][1]["accelerator"] == "T4"
        assert disk["targets_queue"][1]["high_mem"] is True
        assert disk["targets_queue"][2]["accelerator"] == "L4"
        assert disk["targets_queue"][2]["high_mem"] is False
    finally:
        mgr1.shutdown()
        block_ev.set()

    block_ev2 = threading.Event()

    class _BlockingEngine2:
        def create_runtime(self, **_kw):
            block_ev2.wait(timeout=3.0)
            raise RuntimeError("RESOURCE_EXHAUSTED")

    mgr2 = sniper.SniperQueueManager(
        engine=_BlockingEngine2(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _a: set(),
    )
    try:
        restored = mgr2.restore_from_disk()
        assert restored["resumed"] is True
        st2 = mgr2.get_status()
        assert st2["target"]["accelerator"] == "A100"
        assert st2["target"]["high_mem"] is True
        assert st2["target"]["shape"] == "High-RAM"
        assert st2["targets_queue"][1]["accelerator"] == "T4"
        assert st2["targets_queue"][1]["high_mem"] is True
    finally:
        mgr2.stop()
        block_ev2.set()


# ==================== [P2-3] Secret scrubbing & bridge log redaction ====================


def test_p2_3_secret_scrubbing_and_bridge_log_redaction(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """[P2-3] Sniper & WebSniper scrub secrets in logs/errors/webhooks; bridge log_message redacts /webhook/<token>."""
    aid = _setup_account(tmp_path)
    secret_val = "sk-audit-ultra-secret-99887766"
    secrets_vault.register_ephemeral_scrub_token("AUDIT_KEY", secret_val)

    # 1. SniperQueueManager scrubbing
    s_mgr = sniper.SniperQueueManager(
        engine=SimpleNamespace(),
        notify_fn=lambda _t, _b: None,
        list_endpoints_fn=lambda _a: set(),
        drive_mount_manager=SimpleNamespace(
            start_mount=lambda **_kw: (_ for _ in ()).throw(RuntimeError(f"drive fail {secret_val}"))
        ),
        watchdog_manager=SimpleNamespace(
            configure=lambda **_kw: (_ for _ in ()).throw(RuntimeError(f"wd fail {secret_val}"))
        ),
        detached_jobs=SimpleNamespace(
            start_job=lambda **_kw: (_ for _ in ()).throw(RuntimeError(f"init fail {secret_val}"))
        ),
    )
    s_mgr._push_log(f"raw leak {secret_val}", "warn")
    assert secret_val not in s_mgr.get_status()["logs"][0]["message"]
    assert "REDACTED:AUDIT_KEY" in s_mgr.get_status()["logs"][0]["message"]

    meta = s_mgr._run_post_acquire_pipeline(
        SimpleNamespace(name="s1", endpoint="ep1"),
        aid,
        watchdog_preset={"max_runtime_minutes": 10},
        drive_preset={"enabled": True},
        init_script="echo hi",
    )
    assert secret_val not in meta["drive_error"]
    assert secret_val not in meta["watchdog_error"]
    assert secret_val not in meta["init_error"]

    # 2. WebSniperManager scrubbing + bridge Handler.log_message /webhook/*** redaction
    w_mgr = web_sniper_bridge.WebSniperManager(
        engine=SimpleNamespace(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [],
        preferred_port=0,
        auto_start_bridge=True,
    )
    try:
        w_mgr._push_log(f"web log {secret_val}", "warn")
        assert secret_val not in w_mgr.get_status()["logs"][0]["message"]

        w_mgr.on_webhook({"event": "ping", "message": f"payload {secret_val}"})
        assert secret_val not in w_mgr.get_status()["last_webhook_summary"]

        creds = w_mgr.get_bridge_credentials()
        tok = creds["bridge_token"]
        with caplog.at_level(logging.DEBUG, logger="colabhub.web_sniper"):
            req = urllib.request.Request(
                creds["webhook_url"],
                data=b'{"event":"ping"}',
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 200
        bridge_logs = [r.getMessage() for r in caplog.records if "web-bridge:" in r.getMessage()]
        assert any("/webhook/***" in m for m in bridge_logs)
        assert all(tok not in m for m in bridge_logs)
    finally:
        w_mgr.shutdown()


# ==================== [P2-4] Bridge Handler timeout, Connection: close & lifecycle lock ====================


def test_p2_4_bridge_connection_close_timeout_and_concurrent_start_stop(tmp_path: Path) -> None:
    """[P2-4] Bridge sets Handler.timeout=10, sends Connection: close on all responses (incl. 413), and locks start/stop."""
    _setup_account(tmp_path)
    mgr = web_sniper_bridge.WebSniperManager(
        engine=SimpleNamespace(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: [],
        preferred_port=0,
        auto_start_bridge=True,
    )
    try:
        creds = mgr.get_bridge_credentials()
        port = creds["bridge_port"]
        tok = creds["bridge_token"]
        assert mgr._bridge._server is not None
        assert mgr._bridge._server.RequestHandlerClass.timeout == 10

        # 1. GET /health returns Connection: close
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/health")
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 200
        assert (resp.getheader("Connection") or "").lower() == "close"
        conn.close()

        # 2. Oversized POST (>65536 bytes) returns HTTP 413 with Connection: close
        conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn2.request(
            "POST",
            f"/webhook/{tok}",
            body=b"x" * (web_sniper_bridge.MAX_WEBHOOK_BODY_BYTES + 100),
            headers={"Content-Type": "application/json"},
        )
        resp2 = conn2.getresponse()
        resp2.read()
        assert resp2.status == 413
        assert (resp2.getheader("Connection") or "").lower() == "close"
        conn2.close()

        # 3. Concurrent start() / stop() calls serialize cleanly under _lifecycle_lock
        errors: list[Exception] = []

        def _toggle(i: int) -> None:
            try:
                if i % 2 == 0:
                    mgr._bridge.start()
                else:
                    mgr._bridge.stop()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_toggle, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        assert errors == []
    finally:
        mgr.shutdown()


# ==================== [P2-5] adopt_now already_adopting, protected downgrade hint, adopting flag ====================


def test_p2_5_adopt_now_already_adopting_protected_downgrade_hint_and_adopting_flag(
    tmp_path: Path,
) -> None:
    """[P2-5] Distinguish already_adopting vs rejected_for_vram; exclude protected VMs from downgrade hint; expose adopting."""
    aid = _setup_account(tmp_path)
    ep_busy = _make_assignment("ep-busy-a100", "A100", "runtimes/r-busy")
    ep_managed_l4 = _make_assignment("ep-managed-l4", "L4", "runtimes/r-man-l4")
    ep_leased_t4 = _make_assignment("ep-leased-t4", "T4", "runtimes/r-lease-t4")
    ep_unprot_t4 = _make_assignment("ep-unprot-t4", "T4", "runtimes/r-unprot-t4")

    gpu_leases.GpuLeaseManager().acquire_lease(
        "ep-leased-t4",
        owner="agent-1",
        session="leased-t4",
        account_id=aid,
        hardware="T4",
        runtime_name="runtimes/r-lease-t4",
    )

    live: list[Any] = [ep_busy]

    class _FakeEngine:
        def _state_store(self, _aid: str):
            return SimpleNamespace(
                list=lambda: {"man-l4": SimpleNamespace(endpoint="ep-managed-l4", runtime_name="runtimes/r-man-l4")}
            )

        def adopt_web_assignment(self, a, **_kw):
            return (
                SimpleNamespace(name="low", endpoint=a.endpoint, accelerator="A100", machine_shape="STANDARD"),
                {"gpu_vram_total_gb": 40.0},
            )

        def stop_runtime(self, ep: str, account: str = ""):
            return ep

    mgr = web_sniper_bridge.WebSniperManager(
        engine=_FakeEngine(),
        notify_fn=lambda _t, _b: None,
        list_assignments_fn=lambda _a: list(live),
        preferred_port=0,
        auto_start_bridge=False,
    )
    try:
        # 1. While ep-busy-a100 is already adopting, extension state exposes adopting=True and adopt_now reports already_adopting=True
        with mgr._lock:
            mgr._adopting_endpoints.add("ep-busy-a100")
        assert mgr.get_extension_state()["adopting"] is True

        res_dup = mgr.adopt_now(account=aid, min_vram_gb=80.0, auto_reject_low_vram=True)
        assert res_dup["ok"] is False
        assert res_dup["already_adopting"] is True
        assert res_dup["rejected_for_vram"] is False

        with mgr._lock:
            mgr._adopting_endpoints.discard("ep-busy-a100")
        assert mgr.get_extension_state()["adopting"] is False

        # 2. Genuine VRAM rejection reports rejected_for_vram=True, already_adopting=False
        res_vram = mgr.adopt_now(account=aid, min_vram_gb=80.0, auto_reject_low_vram=True)
        assert res_vram["ok"] is False
        assert res_vram["rejected_for_vram"] is True
        assert res_vram["already_adopting"] is False

        # 3. _refresh_backend_runtime_hint excludes managed & leased non-target VMs from backend_downgraded_hardwares
        live[:] = []
        mgr.start_watch(accelerator="H100", account=aid)
        with mgr._lock:
            mgr._stop_event.set()
            mgr._backend_cache_mono = 0.0
        live[:] = [ep_managed_l4, ep_leased_t4, ep_unprot_t4]
        ext_st = mgr.get_extension_state()
        assert ext_st["backend_downgraded_hardwares"] == ["T4"]
        assert "L4" not in ext_st["backend_downgraded_hardwares"]
    finally:
        mgr.shutdown()


# ==================== [P2-6] No self-referential `raise exc from exc` on HTTP 412 ====================


def test_p2_6_call_with_public_retries_412_no_self_cause_cycle(tmp_path: Path) -> None:
    """[P2-6] _call_with_public_retries on non-concurrency HTTP 412 avoids `raise exc from exc` cycle."""
    _setup_account(tmp_path, api_backend="public")
    client = public_api.DualEngineClient(Prod(), SimpleNamespace(), account_id="u@example.com", api_backend="public")

    raw_non_concur = _make_http_err(
        412,
        "FAILED_PRECONDITION",
        body='{"error":{"message":"Account temporarily restricted [COOLDOWN]"}}',
    )
    with pytest.raises(ColabRequestError) as exc_info:
        client._call_with_public_retries(lambda: (_ for _ in ()).throw(raw_non_concur))
    assert exc_info.value is raw_non_concur
    assert exc_info.value.__cause__ is not exc_info.value

    raw_too_many = _make_http_err(
        412,
        "FAILED_PRECONDITION",
        body='{"error":{"message":"Too many active runtimes"}}',
    )
    with pytest.raises(TooManyAssignmentsError) as exc_tm:
        client._call_with_public_retries(lambda: (_ for _ in ()).throw(raw_too_many))
    assert exc_tm.value.__cause__ is raw_too_many
