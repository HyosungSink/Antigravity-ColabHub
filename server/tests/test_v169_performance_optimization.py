"""Regression & performance tests for v1.6.9 instant-open & latency optimizations."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import keyring
import pytest

import auth_adapter
import runtime_manager
import server
import settings
import updater


def test_token_memory_cache_avoids_repeated_keychain_ipc(monkeypatch: pytest.MonkeyPatch) -> None:
    """_read_account_token caches Keychain lookups in memory and stays coherent on write/delete."""
    calls: list[tuple[str, str]] = []
    store: dict[tuple[str, str], str] = {
        (auth_adapter.MULTI_KEYRING_SERVICE, "alice@example.com"): '{"token":"t1"}'
    }

    def _get(svc: str, user: str):
        calls.append((svc, user))
        return store.get((svc, user))

    monkeypatch.setattr(keyring, "get_password", _get)
    monkeypatch.setattr(keyring, "set_password", lambda s, u, v: store.__setitem__((s, u), v))
    monkeypatch.setattr(keyring, "delete_password", lambda s, u: store.pop((s, u), None))
    auth_adapter.invalidate_token_cache()

    assert auth_adapter._read_account_token("alice@example.com") == '{"token":"t1"}'
    assert auth_adapter._read_account_token("alice@example.com") == '{"token":"t1"}'
    assert auth_adapter.has_account_token("alice@example.com") is True
    assert len(calls) == 1

    # Write-through updates memory cache immediately
    auth_adapter._write_account_token("alice@example.com", '{"token":"t2"}')
    assert auth_adapter._read_account_token("alice@example.com") == '{"token":"t2"}'
    assert len(calls) == 1

    # Delete evicts memory cache immediately
    auth_adapter._delete_account_token("alice@example.com")
    assert auth_adapter._read_account_token("alice@example.com") is None


def test_collect_colab_cloud_skips_userinfo_and_parallelizes_ccu_and_assignments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_collect_colab_cloud must skip get_user_email HTTP when email is known and run ccu-info || list_assignments concurrently."""
    settings.save_settings(
        {
            "active_account": "alice@example.com",
            "accounts": {
                "alice@example.com": {
                    "id": "alice@example.com",
                    "email": "alice@example.com",
                    "label": "Primary",
                }
            },
        }
    )

    fake_creds = SimpleNamespace(token="ya29.fake", valid=True)
    monkeypatch.setattr(
        server,
        "load_credentials_for_account",
        lambda account="": (fake_creds, None, "alice@example.com"),
    )

    def _forbid_userinfo(_creds: Any):
        raise AssertionError("get_user_email() must NOT be called when email is already known locally")

    monkeypatch.setattr(server, "get_user_email", _forbid_userinfo)

    slots_seen: list[str] = []

    def _fake_create_client(creds: Any, account_id: Any = None, *, api_backend: Any = None, pool_slot: str = "default"):
        slots_seen.append(pool_slot)
        return SimpleNamespace(slot=pool_slot), SimpleNamespace(slot=pool_slot)

    monkeypatch.setattr(server, "create_colab_client", _fake_create_client)

    def _slow_ccu(*_a: Any, **_kw: Any) -> dict[str, Any]:
        time.sleep(0.22)
        return {
            "currentBalance": 123.45,
            "consumptionRateHourly": 0.0,
            "assignmentsCount": 0,
            "eligibleGpus": ["L4"],
            "ineligibleGpus": [],
            "eligibleTpus": [],
        }

    def _slow_assign(*_a: Any, **_kw: Any) -> list[Any]:
        time.sleep(0.22)
        return []

    monkeypatch.setattr(server, "fetch_raw_ccu_info", _slow_ccu)
    monkeypatch.setattr(server, "list_assignments_with_retry", _slow_assign)

    t0 = time.perf_counter()
    cloud, _notice, aid = server._collect_colab_cloud(force_pricing_refresh=False, account="")
    elapsed = time.perf_counter() - t0

    assert aid == "alice@example.com"
    assert cloud["authenticated"] is True
    assert cloud["email"] == "alice@example.com"
    assert cloud["usage"]["balance"] == 123.45
    assert set(slots_seen) == {"ccu", "assignments"}
    # Parallel execution takes ~0.22s, well under 0.40s (serial would be >= 0.44s)
    assert elapsed < 0.39, f"Expected parallel ccu+assignments (<0.39s), got {elapsed:.3f}s"


def test_fetch_jupyter_telemetry_parallel_skip_kernels_and_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """fetch_jupyter_telemetry fetches endpoints concurrently, skips /api/kernels when disabled, and caches results."""
    runtime_manager.invalidate_telemetry_sessions()
    runtime_manager.invalidate_telemetry_cache()

    requested_paths: list[str] = []
    lock = threading.Lock()

    class _Resp:
        def __init__(self, payload: Any) -> None:
            self.ok = True
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self) -> Any:
            return self._payload

    class _FakeSess:
        def get(self, url: str, **_kw: Any) -> _Resp:
            with lock:
                requested_paths.append(url)
            time.sleep(0.18)
            if url.endswith("/api/status"):
                return _Resp({"started": "2027-01-01T00:00:00Z", "last_activity": "2027-01-01T00:01:00Z"})
            if url.endswith("/api/colab/resources"):
                return _Resp({"memory": {"totalBytes": 16 * 1024**3, "freeBytes": 8 * 1024**3}})
            if url.endswith("/api/kernels"):
                return _Resp([{"id": "k1", "execution_state": "idle"}])
            raise AssertionError(f"Unexpected URL: {url}")

        def close(self) -> None:
            pass

    monkeypatch.setattr(runtime_manager, "create_proxied_session", lambda: _FakeSess())

    t0 = time.perf_counter()
    res = runtime_manager.fetch_jupyter_telemetry(
        "https://vm-1.example.com", "tok", timeout=3.0, include_kernels=False, use_cache=True
    )
    elapsed = time.perf_counter() - t0

    assert elapsed < 0.33, f"Expected parallel telemetry (<0.33s), got {elapsed:.3f}s"
    assert "jupyter_status" in res and "resources" in res
    assert all(not u.endswith("/api/kernels") for u in requested_paths)
    assert len(requested_paths) == 2

    # Second call with use_cache=True hits memory cache (0 extra requests)
    t1 = time.perf_counter()
    res2 = runtime_manager.fetch_jupyter_telemetry(
        "https://vm-1.example.com", "tok", timeout=3.0, include_kernels=False, use_cache=True
    )
    assert (time.perf_counter() - t1) < 0.05
    assert res2["jupyter_status"] == res["jupyter_status"]
    assert len(requested_paths) == 2


def test_check_for_updates_non_blocking_never_stalls_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """check_for_updates(manual=False, non_blocking=True) returns immediately when cache is missing/stale."""
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    (plugin_root / "plugin.json").write_text(
        json.dumps({"name": "colabhub", "version": "1.6.9", "repository": "https://github.com/HyosungSink/Antigravity-ColabHub"}),
        encoding="utf-8",
    )

    started = threading.Event()
    release = threading.Event()

    class _SlowSess:
        def get(self, *_a: Any, **_kw: Any):
            started.set()
            release.wait(timeout=2.0)
            return SimpleNamespace(
                status_code=200,
                ok=True,
                json=lambda: {
                    "tag_name": "v1.6.9",
                    "draft": False,
                    "prerelease": False,
                    "html_url": "https://github.com/HyosungSink/Antigravity-ColabHub/releases/tag/v1.6.9",
                    "assets": [],
                },
            )

        def close(self) -> None:
            pass

    monkeypatch.setattr(updater, "_bg_check_running", False)
    monkeypatch.setattr(updater, "_bg_last_attempt_ts", 0.0)

    t0 = time.perf_counter()
    res = updater.check_for_updates(
        manual=False,
        non_blocking=True,
        plugin_root=plugin_root,
        session_factory=lambda: _SlowSess(),
    )
    elapsed = time.perf_counter() - t0
    release.set()

    assert elapsed < 0.15, f"Non-blocking update check stalled for {elapsed:.3f}s"
    assert res["ok"] is True
    assert res["status"] == "checking"
    assert started.wait(timeout=1.0)


def test_instant_open_swr_disk_cache_single_flight_and_local_mutation_fast_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """open_colabhub instant SWR returns cached cloud (<50ms) and coalesces the follow-up overview call onto ONE live fetch."""
    aid = "alice@example.com"
    settings.save_settings(
        {
            "active_account": aid,
            "accounts": {aid: {"id": aid, "email": aid, "label": "Work"}},
        }
    )
    auth_adapter._write_account_token(aid, '{"token":"t1"}')

    live_calls = 0
    live_lock = threading.Lock()
    gate = threading.Event()

    def _fake_cloud(force_pricing_refresh: bool = False, account: str = ""):
        nonlocal live_calls
        with live_lock:
            live_calls += 1
            n = live_calls
        if n >= 2:
            gate.wait(timeout=2.0)
        return (
            {
                "authenticated": True,
                "direct_mode": True,
                "account_id": aid,
                "account_label": "Work",
                "email": aid,
                "error": None,
                "usage": {
                    "balance": 100.0 + n,
                    "rate_hourly": 0.0,
                    "assignments_count": 0,
                    "estimated_hours_remaining": None,
                },
                "eligible_gpus": ["L4"],
                "ineligible_gpus": [],
                "eligible_tpus": [],
                "renewal": {"billing_day": None, "monthly_grant_units": 200},
                "hardware_catalog": {},
                "pricing_meta": {"source": "bundled"},
                "assignments": [],
                "assignments_failed": False,
            },
            None,
            aid,
        )

    monkeypatch.setattr(server, "_collect_colab_cloud", _fake_cloud)
    monkeypatch.setattr(
        server,
        "check_for_updates",
        lambda manual=False, non_blocking=False: {
            "ok": True,
            "status": "current",
            "has_update": False,
            "dismissed": False,
            "current_version": "1.6.9",
        },
    )

    # 1. Initial cold fetch populates memory + disk cache
    snap1 = server._collect_snapshot(instant_swr=True)
    assert snap1["cloud"]["usage"]["balance"] == 101.0
    assert snap1["syncing"] is False
    assert live_calls == 1
    assert server._dashboard_cache_path().is_file()

    # 2. Immediate reopen (< 12s fresh memory cache) returns in < 50ms with 0 network calls
    t0 = time.perf_counter()
    snap2 = server._collect_snapshot(instant_swr=True)
    assert (time.perf_counter() - t0) < 0.05
    assert snap2["from_cache"] is True
    assert snap2["syncing"] is False
    assert live_calls == 1

    # 3. Local-only mutation (e.g. changing billing day / preferences) reuses cached cloud (0 network calls)
    settings.update_settings(lambda s: s.__setitem__("ui_locale", "en"))
    snap_local = server._collect_snapshot("设置已保存", prefer_cached_cloud=True)
    assert snap_local["preferences"]["ui_locale"] == "en"
    assert snap_local["notice"] == "设置已保存"
    assert snap_local["from_cache"] is True
    assert live_calls == 1

    # 4. Simulate restart: clear memory cache, keep disk cache -> instant SWR returns cached data immediately
    #    with syncing=True and starts ONE single-flight refresh; concurrent overview call joins it!
    server._invalidate_snapshot_cache(clear_disk=False)
    t1 = time.perf_counter()
    snap_instant = server._collect_snapshot(instant_swr=True)
    dt_instant = time.perf_counter() - t1
    assert dt_instant < 0.08, f"Instant disk SWR took {dt_instant:.3f}s"
    assert snap_instant["from_cache"] is True
    assert snap_instant["syncing"] is True
    assert snap_instant["cloud"]["usage"]["balance"] == 101.0

    # Concurrent follow-up live refresh from UI joins the already-running single-flight future
    joined: list[dict[str, Any]] = []
    th = threading.Thread(target=lambda: joined.append(server._collect_snapshot()))
    th.start()
    time.sleep(0.05)
    gate.set()
    th.join(timeout=3.0)

    assert len(joined) == 1
    assert joined[0]["syncing"] is False
    assert joined[0]["cloud"]["usage"]["balance"] == 102.0
    assert live_calls == 2  # NOT 3! Follow-up coalesced onto the background refresh!

    # 5. clear_disk=True wipes persisted cache cleanly (used on sign_out)
    server._invalidate_snapshot_cache(clear_disk=True)
    assert not server._dashboard_cache_path().exists()


def test_dashboard_html_resource_is_cached_in_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """colabhub_dashboard_html caches HTML by (path, mtime, size) and invalidates when file changes."""
    html_file = tmp_path / "dash.html"
    html_file.write_text("<html>v1</html>", encoding="utf-8")
    monkeypatch.setenv("COLABHUB_APP_HTML", str(html_file))

    read_count = 0
    orig_read_text = Path.read_text

    def _counting_read_text(self: Path, *a: Any, **kw: Any) -> str:
        nonlocal read_count
        if self == html_file:
            read_count += 1
        return orig_read_text(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", _counting_read_text)

    assert server.colabhub_dashboard_html() == "<html>v1</html>"
    assert server.colabhub_dashboard_html() == "<html>v1</html>"
    assert read_count == 1

    html_file.write_text("<html>v2-longer</html>", encoding="utf-8")
    assert server.colabhub_dashboard_html() == "<html>v2-longer</html>"
    assert read_count == 2
