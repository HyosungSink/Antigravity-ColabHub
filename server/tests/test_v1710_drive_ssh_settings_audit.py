"""Comprehensive deterministic regression tests for v1.7.10 Track 3 audit fixes.

Covers all 11 verified findings across settings, DriveFS mount/creds/cleanup, and SSH tunnels:
- [P0-4]  settings._load_settings_strict() prevents update_settings() clobbering on OSError/corrupt JSON
- [P1-1]  drive_mount.reattach_dfs_ssh_tunnel() fixes drive_account attribute typo (healthy fast path)
- [P1-2]  drive_creds.resolve_effective_drive_target() & drive_cleanup fail closed on unresolved account
- [P1-3]  drive_cleanup.cleanup_blank_notebooks() directly fetches & verifies explicit file_ids outside max_scan
- [P1-4]  drive_cleanup.download_file_bytes() enforces MAX_BLANK_NOTEBOOK_BYTES via streaming & early close
- [P1-5]  ssh_tunnel._ensure_master() invalidates -R / reapplies -L; restore_from_disk() checks local port
- [P1-6]  drive_mount.unmount_drive() fails closed on missing sentinel / non-dict / error output
- [P1-7]  drive_mount.clear_endpoint() serializes with reattach_dfs_ssh_tunnel() & prevents leaked meta servers
- [P2-14] drive_cleanup safe JSON dict parsing, fixed pageSize=100, cycle/page cap, and 429/503/403 backoff
- [P2-15] drive_mount dfs_push mount & token refresh scripts leave zero secrets in remote IPython globals()
- [P2-16] drive_creds complete_drive_oauth_flow CAS clear & mint_drive_access_token per-account singleflight
- [P2-17] ssh_tunnel.list_forwards() probes ControlMaster liveness outside self._lock without clobbering
"""

from __future__ import annotations

import errno
import http.server
import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import drive_cleanup  # noqa: E402
import drive_creds  # noqa: E402
import drive_mount  # noqa: E402
import settings  # noqa: E402
import ssh_tunnel  # noqa: E402


class _MemKeyring:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.store.get((service, username))

    def set_password(self, service: str, username: str, value: str) -> None:
        self.store[(service, username)] = value

    def delete_password(self, service: str, username: str) -> None:
        self.store.pop((service, username), None)


def _make_ipynb(cells: list[dict[str, Any]]) -> bytes:
    return json.dumps(
        {
            "nbformat": 4,
            "nbformat_minor": 0,
            "metadata": {},
            "cells": cells,
        }
    ).encode("utf-8")


# ---------------------------------------------------------------------------
# 1. [P0-4] settings._load_settings_strict() protects settings.json from clobber
# ---------------------------------------------------------------------------


def test_p0_4_update_settings_missing_file_creates_fresh_and_load_stays_resilient(
    tmp_path: Path,
) -> None:
    settings.set_data_dir(tmp_path)
    assert not settings.settings_path().exists()

    # Missing file -> _load_settings_strict returns {} and update_settings writes cleanly
    data, res = settings.update_settings(lambda s: s.__setitem__("ui_locale", "zh") or "ok")
    assert res == "ok"
    assert data == {"ui_locale": "zh"}
    assert settings.load_settings() == {"ui_locale": "zh"}


def test_p0_4_update_settings_raises_on_oserror_without_clobbering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.set_data_dir(tmp_path)
    original = {
        "active_account": "alice@example.com",
        "accounts": {"alice@example.com": {"id": "alice@example.com", "email": "alice@example.com"}},
    }
    settings.save_settings(original)
    raw_before = settings.settings_path().read_text(encoding="utf-8")

    orig_read_text = Path.read_text

    def _flaky_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == settings.settings_path():
            raise OSError(errno.EMFILE, "Too many open files")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _flaky_read_text)

    # Read-only load_settings() stays resilient (returns {})
    assert settings.load_settings() == {}

    # Mutating update_settings() MUST raise OSError and MUST NOT overwrite settings.json
    mutator_called = {"n": 0}

    def _mut(s: dict[str, Any]) -> None:
        mutator_called["n"] += 1
        s["ui_locale"] = "en"

    with pytest.raises(OSError, match="Too many open files"):
        settings.update_settings(_mut)

    assert mutator_called["n"] == 0
    monkeypatch.undo()
    assert settings.settings_path().read_text(encoding="utf-8") == raw_before
    assert settings.load_settings() == original


@pytest.mark.parametrize(
    "corrupt_bytes",
    [
        b'{"active_account": "alice@example.com", broken',  # JSONDecodeError
        b'["not", "a", "dict"]',  # non-dict JSON
        b"\xff\xfe\x00invalid-utf8",  # UnicodeDecodeError
    ],
)
def test_p0_4_update_settings_backs_up_and_refuses_corrupt_settings(
    tmp_path: Path, corrupt_bytes: bytes
) -> None:
    settings.set_data_dir(tmp_path)
    sp = settings.settings_path()
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_bytes(corrupt_bytes)

    # Read-only load_settings() remains resilient
    assert settings.load_settings() == {}

    # update_settings() preserves a timestamped backup and raises RuntimeError without overwriting
    with pytest.raises(RuntimeError, match="已拒绝覆盖"):
        settings.update_settings(lambda s: s.__setitem__("ui_locale", "en"))

    # Original file is completely untouched
    assert sp.read_bytes() == corrupt_bytes
    backups = sorted(tmp_path.glob("settings.json.corrupt.*"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == corrupt_bytes


# ---------------------------------------------------------------------------
# 2. [P1-1 / v1.7.8 Regression] drive_mount.reattach_dfs_ssh_tunnel() fast path
# ---------------------------------------------------------------------------


def test_p1_1_reattach_dfs_ssh_tunnel_healthy_fast_path_for_real_server_and_fake(
    tmp_path: Path,
) -> None:
    settings.set_data_dir(tmp_path)
    start_rev_calls: list[dict[str, Any]] = []

    class _FakeSsh:
        def __init__(self) -> None:
            self.alive = True

        def is_reverse_forward_alive(self, ep: str, vm_port: int) -> bool:
            return self.alive

        def start_reverse_forward(self, **kw: Any) -> dict[str, Any]:
            start_rev_calls.append(dict(kw))
            return {"ok": True}

        def stop_reverse_forward(self, *a: Any, **kw: Any) -> dict[str, Any]:
            return {"ok": True}

    class _FakeEngine:
        def resolve_or_create_session(self, **_kw: Any):
            return SimpleNamespace(endpoint="m-s-p11", name="gpu-1"), False

    ssh = _FakeSsh()
    mgr = drive_mount.DriveMountManager(
        engine=_FakeEngine(),
        get_credentials_for_account_fn=lambda _a: (None, None, "comp@example.com"),
        get_user_email_fn=lambda _c: "comp@example.com",
        ssh_tunnel_manager=ssh,
        mint_token_fn=lambda acct, force_refresh=False: {
            "access_token": "tok",
            "expires_at": time.time() + 3600,
            "expires_in": 3600,
            "user_id": "1",
            "email": acct,
            "scopes": ["openid"],
        },
    )

    real_srv = drive_mount._LocalDriveMetadataServer(
        "Storage@Example.com",
        lambda _a: {"access_token": "t", "expires_in": 3600, "user_id": "1", "email": "storage@example.com", "scopes": []},
    )
    try:
        mgr._mount_info_by_endpoint["m-s-p11"] = {
            "mount_path": "/content/drive",
            "account_id": "comp@example.com",
            "drive_account": "storage@example.com",
            "mode": "dfs",
            "transport": "dfs_ssh",
            "vm_port": 18211,
            "local_port": real_srv.port,
        }
        mgr._local_meta_servers["m-s-p11"] = real_srv

        # 1. Real _LocalDriveMetadataServer uses .drive_account -> MUST hit healthy fast path!
        res1 = mgr.reattach_dfs_ssh_tunnel("m-s-p11")
        assert res1["ok"] is True
        assert res1.get("already_alive") is True
        assert start_rev_calls == []
        assert mgr._local_meta_servers["m-s-p11"] is real_srv
        assert real_srv._thread.is_alive()

        # 2. Fake server using legacy ._drive_account attribute ALSO hits healthy fast path!
        class _LegacyFakeSrv:
            def __init__(self, acct: str, port: int) -> None:
                self._drive_account = acct
                self.port = port
                self.closed = False

            def close(self) -> None:
                self.closed = True

        fake_srv = _LegacyFakeSrv("storage@example.com", 55111)
        mgr._local_meta_servers["m-s-p11"] = fake_srv  # type: ignore[assignment]
        res2 = mgr.reattach_dfs_ssh_tunnel("m-s-p11")
        assert res2["ok"] is True
        assert res2.get("already_alive") is True
        assert fake_srv.closed is False
        assert start_rev_calls == []

        # 3. Account mismatch -> closes old server and creates new server + reattaches -R
        mgr._mount_info_by_endpoint["m-s-p11"]["drive_account"] = "other@example.com"
        res3 = mgr.reattach_dfs_ssh_tunnel("m-s-p11")
        assert res3["ok"] is True
        assert res3.get("reattached") is True
        assert fake_srv.closed is True
        assert len(start_rev_calls) == 1
        assert mgr._local_meta_servers["m-s-p11"].drive_account == "other@example.com"
    finally:
        real_srv.close()
        mgr.shutdown()


# ---------------------------------------------------------------------------
# 3. [P1-2 / v1.7.9] Unresolved compute account never falls back to active account
# ---------------------------------------------------------------------------


def test_p1_2_resolve_effective_drive_target_and_cleanup_never_fallback_to_active_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.set_data_dir(tmp_path)
    drive_creds.clear_drive_token_cache()
    mem = _MemKeyring()
    monkeypatch.setattr(drive_creds.keyring, "get_password", mem.get_password)
    monkeypatch.setattr(drive_creds.keyring, "set_password", mem.set_password)
    monkeypatch.setattr(drive_creds.keyring, "delete_password", mem.delete_password)

    settings.save_settings(
        {
            "active_account": "alice@example.com",
            "accounts": {
                "alice@example.com": {
                    "id": "alice@example.com",
                    "email": "alice@example.com",
                    "label": "Alice",
                    "default_drive_account": "alice@example.com",
                },
                "bob@example.com": {
                    "id": "bob@example.com",
                    "email": "bob@example.com",
                    "label": "Bob",
                },
            },
        }
    )
    drive_creds.save_drive_credentials_direct(
        email="alice@example.com",
        user_id="1001",
        refresh_token="1//tok-alice",
        client_id="cid",
        client_secret="sec",
    )

    # Empty compute_account falls back to active account (alice)
    t_empty = drive_creds.resolve_effective_drive_target(compute_account="")
    assert t_empty["compute_account"] == "alice@example.com"
    assert t_empty["compute_account_resolved"] is True
    assert t_empty["drive_account"] == "alice@example.com"
    assert t_empty["has_dfs_creds"] is True

    # Unknown non-empty compute_account MUST NOT substitute alice@example.com!
    t_unknown = drive_creds.resolve_effective_drive_target(compute_account="GhostTypo@Example.com")
    assert t_unknown["compute_account"] == "ghosttypo@example.com"
    assert t_unknown["compute_account_resolved"] is False
    assert t_unknown["drive_account"] == "ghosttypo@example.com"
    assert t_unknown["has_dfs_creds"] is False

    # cleanup_blank_notebooks(account="GhostTypo@Example.com") fails closed mentioning that account
    with pytest.raises(RuntimeError, match="GhostTypo@Example.com"):
        drive_cleanup.cleanup_blank_notebooks(account="GhostTypo@Example.com", dry_run=True)

    # Known account bob@example.com without DriveFS creds fails closed mentioning bob@example.com
    with pytest.raises(RuntimeError, match="bob@example.com"):
        drive_cleanup.cleanup_blank_notebooks(account="bob@example.com", dry_run=True)

    # Even if a signed-out/unregistered account still has DriveFS creds in Keychain,
    # passing it as `account=` (with empty `drive_account=`) fails closed instead of silently proceeding
    drive_creds.save_drive_credentials_direct(
        email="signedout@example.com",
        user_id="1002",
        refresh_token="1//tok-signedout",
        client_id="cid",
        client_secret="sec",
    )
    with pytest.raises(RuntimeError, match="signedout@example.com"):
        drive_cleanup.cleanup_blank_notebooks(account="signedout@example.com", dry_run=True)


# ---------------------------------------------------------------------------
# 4. [P1-3 / v1.7.9] Direct metadata fetch for explicit file_ids beyond max_scan
# ---------------------------------------------------------------------------


def test_p1_3_explicit_file_ids_outside_max_scan_verified_via_direct_metadata_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        drive_cleanup,
        "resolve_effective_drive_target",
        lambda **kw: {"drive_account": "user@gmail.com", "has_dfs_creds": True, "compute_account_resolved": True},
    )
    blank_nb = _make_ipynb([])
    edited_nb = _make_ipynb([{"cell_type": "code", "source": ["print(1)"], "outputs": []}])

    top_listing = [
        {
            "id": "f-top-1",
            "name": "Untitled1.ipynb",
            "size": str(len(blank_nb)),
            "modifiedTime": "2027-01-02T00:00:00Z",
            "ownedByMe": True,
            "capabilities": {"canTrash": True},
        }
    ]
    direct_meta: dict[str, dict[str, Any]] = {
        "f-205-blank": {
            "id": "f-205-blank",
            "name": "Untitled205.ipynb",
            "parents": ["folder-colab"],
            "mimeType": "application/octet-stream",
            "size": str(len(blank_nb)),
            "modifiedTime": "2026-12-01T00:00:00Z",
            "trashed": False,
            "ownedByMe": True,
            "capabilities": {"canTrash": True},
        },
        "f-206-edited": {
            "id": "f-206-edited",
            "name": "Untitled206.ipynb",
            "parents": ["folder-colab"],
            "mimeType": "application/octet-stream",
            "size": str(len(edited_nb)),
            "modifiedTime": "2026-12-02T00:00:00Z",
            "trashed": False,
            "ownedByMe": True,
            "capabilities": {"canTrash": True},
        },
        "f-other-folder": {
            "id": "f-other-folder",
            "name": "Untitled207.ipynb",
            "parents": ["folder-secret-other"],
            "mimeType": "application/octet-stream",
            "trashed": False,
            "ownedByMe": True,
            "capabilities": {"canTrash": True},
        },
        "f-trashed": {
            "id": "f-trashed",
            "name": "Untitled208.ipynb",
            "parents": ["folder-colab"],
            "mimeType": "application/octet-stream",
            "trashed": True,
            "ownedByMe": True,
            "capabilities": {"canTrash": True},
        },
        "f-folder": {
            "id": "f-folder",
            "name": "Untitled209.ipynb",
            "parents": ["folder-colab"],
            "mimeType": drive_cleanup.FOLDER_MIME_TYPE,
            "trashed": False,
            "ownedByMe": True,
            "capabilities": {"canTrash": True},
        },
        "f-shortcut": {
            "id": "f-shortcut",
            "name": "Untitled210.ipynb",
            "parents": ["folder-colab"],
            "mimeType": drive_cleanup.SHORTCUT_MIME_TYPE,
            "trashed": False,
            "ownedByMe": True,
            "capabilities": {"canTrash": True},
        },
        "f-non-untitled": {
            "id": "f-non-untitled",
            "name": "train.ipynb",
            "parents": ["folder-colab"],
            "mimeType": "application/octet-stream",
            "trashed": False,
            "ownedByMe": True,
            "capabilities": {"canTrash": True},
        },
    }
    contents = {"f-top-1": blank_nb, "f-205-blank": blank_nb, "f-206-edited": edited_nb}
    trashed_ids: list[str] = []
    direct_meta_params: list[dict[str, Any]] = []

    class _Resp:
        def __init__(self, status_code: int, json_data: Any = None, content: bytes = b"") -> None:
            self.status_code = status_code
            self._json = json_data
            self.content = content
            self.headers: dict[str, str] = {}
            self.text = ""

        def json(self) -> Any:
            return self._json

    class _Sess:
        def get(self, url: str, *, headers=None, params=None, timeout=None, stream=False):
            p = dict(params or {})
            if url == drive_cleanup.DRIVE_FILES_API_URL:
                q = str(p.get("q") or "")
                if "mimeType = 'application/vnd.google-apps.folder'" in q:
                    return _Resp(200, {"files": [{"id": "folder-colab", "name": "Colab Notebooks"}]})
                return _Resp(200, {"files": list(top_listing), "nextPageToken": "more-pages"})
            fid = url.rsplit("/", 1)[-1]
            if p.get("alt") == "media":
                return _Resp(200, content=contents[fid])
            direct_meta_params.append({"fid": fid, "params": p})
            if fid in direct_meta:
                return _Resp(200, direct_meta[fid])
            return _Resp(404, {"error": {"message": "Not found"}})

        def patch(self, url: str, *, headers=None, params=None, json=None, timeout=None):
            fid = url.rsplit("/", 1)[-1]
            trashed_ids.append(fid)
            return _Resp(200, {"id": fid, "name": fid, "trashed": True})

        def close(self) -> None:
            pass

    def _mint(aid: str, *, force_refresh: bool = False):
        return {"access_token": "tok", "email": aid, "scopes": [drive_creds.DRIVE_SCOPE_CORE]}

    res = drive_cleanup.cleanup_blank_notebooks(
        dry_run=False,
        max_scan=1,
        file_ids=[
            "f-205-blank",
            "f-206-edited",
            "f-other-folder",
            "f-trashed",
            "f-folder",
            "f-shortcut",
            "f-non-untitled",
            "f-404",
        ],
        token_minter=_mint,
        session_factory=_Sess,
        sleep_fn=lambda _d: None,
    )

    assert res["ok"] is True
    assert res["trashed_count"] == 1
    assert trashed_ids == ["f-205-blank"]
    assert [f["id"] for f in res["blank_files"]] == ["f-205-blank"]

    # Direct metadata requests pass supportsAllDrives=false and parents field
    meta_205 = next(x for x in direct_meta_params if x["fid"] == "f-205-blank")
    assert meta_205["params"]["supportsAllDrives"] == "false"
    assert "parents" in meta_205["params"]["fields"]

    skipped = {s["id"]: s["reason"] for s in res["skipped_files"]}
    assert skipped == {
        "f-206-edited": "has_cell_content",
        "f-other-folder": "not_found_or_out_of_scope",
        "f-trashed": "not_found_or_out_of_scope",
        "f-folder": "not_found_or_out_of_scope",
        "f-shortcut": "not_found_or_out_of_scope",
        "f-non-untitled": "not_found_or_out_of_scope",
        "f-404": "not_found_or_out_of_scope",
    }


# ---------------------------------------------------------------------------
# 5. [P1-4 / v1.7.9] Streaming media download enforces MAX_BLANK_NOTEBOOK_BYTES
# ---------------------------------------------------------------------------


def test_p1_4_streaming_download_enforces_max_bytes_header_and_chunks_and_closes_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        drive_cleanup,
        "resolve_effective_drive_target",
        lambda **kw: {"drive_account": "user@gmail.com", "has_dfs_creds": True, "compute_account_resolved": True},
    )

    observed_streams: list[bool] = []
    chunks_read: dict[str, int] = {"f-big-header": 0, "f-big-stream": 0, "f-exact-limit": 0}
    closed_resps: dict[str, int] = {"f-big-header": 0, "f-big-stream": 0, "f-exact-limit": 0}
    closed_sessions = {"n": 0}

    # Exact 256 KB valid blank JSON notebook
    base_blank = _make_ipynb([])
    pad_len = drive_cleanup.MAX_BLANK_NOTEBOOK_BYTES - len(base_blank)
    exact_limit_nb = base_blank + (b" " * pad_len)
    assert len(exact_limit_nb) == drive_cleanup.MAX_BLANK_NOTEBOOK_BYTES

    class _StreamResp:
        def __init__(self, fid: str, *, headers: dict[str, str], total_chunks: int, raw: bytes | None = None) -> None:
            self.status_code = 200
            self.headers = headers
            self._fid = fid
            self._total_chunks = total_chunks
            self._raw = raw

        def iter_content(self, chunk_size: int = 16384):
            assert chunk_size == 16384
            if self._raw is not None:
                for i in range(0, len(self._raw), chunk_size):
                    chunks_read[self._fid] += 1
                    yield self._raw[i : i + chunk_size]
                return
            for _ in range(self._total_chunks):
                chunks_read[self._fid] += 1
                yield b"A" * chunk_size

        def close(self) -> None:
            closed_resps[self._fid] += 1

    class _JsonResp:
        def __init__(self, data: Any) -> None:
            self.status_code = 200
            self._data = data
            self.headers: dict[str, str] = {}

        def json(self) -> Any:
            return self._data

    # Files intentionally omit `size` in listing so only streaming guards protect memory!
    listing = [
        {"id": "f-big-header", "name": "Untitled1.ipynb", "modifiedTime": "2027-01-01T00:00:00Z", "ownedByMe": True, "capabilities": {"canTrash": True}},
        {"id": "f-big-stream", "name": "Untitled2.ipynb", "modifiedTime": "2027-01-01T00:01:00Z", "ownedByMe": True, "capabilities": {"canTrash": True}},
        {"id": "f-exact-limit", "name": "Untitled3.ipynb", "modifiedTime": "2027-01-01T00:02:00Z", "ownedByMe": True, "capabilities": {"canTrash": True}},
    ]

    class _Sess:
        def get(self, url: str, *, headers=None, params=None, timeout=None, stream: bool = False):
            p = dict(params or {})
            if url == drive_cleanup.DRIVE_FILES_API_URL:
                q = str(p.get("q") or "")
                if "mimeType = 'application/vnd.google-apps.folder'" in q:
                    return _JsonResp({"files": [{"id": "fcol", "name": "Colab Notebooks"}]})
                return _JsonResp({"files": list(listing)})
            observed_streams.append(stream)
            fid = url.rsplit("/", 1)[-1]
            if fid == "f-big-header":
                return _StreamResp(fid, headers={"Content-Length": str(50 * 1024 * 1024)}, total_chunks=3200)
            if fid == "f-big-stream":
                # Missing Content-Length, claims to stream 100 MB (6400 x 16 KB chunks)
                return _StreamResp(fid, headers={}, total_chunks=6400)
            return _StreamResp(fid, headers={"Content-Length": str(len(exact_limit_nb))}, total_chunks=0, raw=exact_limit_nb)

        def close(self) -> None:
            closed_sessions["n"] += 1

    res = drive_cleanup.cleanup_blank_notebooks(
        dry_run=True,
        token_minter=lambda aid, force_refresh=False: {
            "access_token": "tok",
            "email": aid,
            "scopes": [drive_creds.DRIVE_SCOPE_CORE],
        },
        session_factory=_Sess,
        sleep_fn=lambda _d: None,
    )

    assert all(observed_streams) and len(observed_streams) == 3
    # Header-rejected file never read a single chunk!
    assert chunks_read["f-big-header"] == 0
    # Chunk-aborted file stopped on the 17th chunk (~272 KB), NEVER read 6400 chunks (100 MB)!
    assert chunks_read["f-big-stream"] == 17
    # All streaming responses and sessions were closed immediately
    assert closed_resps["f-big-header"] == 1
    assert closed_resps["f-big-stream"] == 1
    assert closed_resps["f-exact-limit"] == 1
    assert closed_sessions["n"] >= 5

    # Exact 256 KB blank notebook was accepted; both oversized files classified as file_too_large
    assert [f["id"] for f in res["blank_files"]] == ["f-exact-limit"]
    skipped = {s["id"]: s["reason"] for s in res["skipped_files"]}
    assert skipped == {"f-big-header": "file_too_large", "f-big-stream": "file_too_large"}


# ---------------------------------------------------------------------------
# 6. [P1-5] ssh_tunnel._ensure_master() invalidates -R / reapplies -L & restore checks port
# ---------------------------------------------------------------------------


def test_p1_5_ensure_master_recycle_invalidates_reverse_forwards_and_reapplies_local_forwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.set_data_dir(tmp_path)
    monkeypatch.setattr(ssh_tunnel.shutil, "which", lambda n: f"/usr/bin/{n}")
    monkeypatch.setattr(ssh_tunnel, "_is_local_port_in_use", lambda _p: False)

    priv = tmp_path / "id_ed25519"
    priv.write_text("k", encoding="utf-8")
    monkeypatch.setattr(ssh_tunnel, "ensure_ssh_keypair", lambda _id="": (priv, "ssh-ed25519 AAAA"))

    ep = "m-s-p15"
    cp = ssh_tunnel.build_control_socket_path(ep)
    cp.parent.mkdir(parents=True, exist_ok=True)
    master_alive = {"ok": False}
    forward_l_calls: list[str] = []

    def _fake_run(cmd: list[str], **_kw: Any) -> SimpleNamespace:
        if "-M" in cmd:
            master_alive["ok"] = True
            cp.write_text("new-master", encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "-O" in cmd:
            op = cmd[cmd.index("-O") + 1]
            if op == "check":
                return SimpleNamespace(returncode=0 if master_alive["ok"] else 1, stdout="", stderr="")
            if op == "exit":
                master_alive["ok"] = False
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if op == "forward" and "-L" in cmd:
                forward_l_calls.append(cmd[cmd.index("-L") + 1])
                return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    class _Eng:
        def resolve_or_create_session(self, **_kw: Any):
            return SimpleNamespace(endpoint=ep, name="gpu-1", accelerator="L4"), False

        def _execute_on_session(self, *a: Any, **kw: Any):
            return []

    mgr = ssh_tunnel.SshTunnelManager(engine=_Eng(), run_cmd=_fake_run)
    sess = SimpleNamespace(endpoint=ep, name="gpu-1", accelerator="L4")

    # Seed an active -L forward and -R DriveFS forward on master #1
    master_alive["ok"] = True
    cp.write_text("master-1", encoding="utf-8")
    mgr._masters[ep] = cp
    mgr._forwards[ep] = {
        6006: {"endpoint": ep, "session": "gpu-1", "local_port": 6006, "remote_port": 6006, "control_path": str(cp)}
    }
    mgr._reverse_forwards[ep] = {
        18123: {"endpoint": ep, "session": "gpu-1", "remote_port": 18123, "local_port": 55123, "control_path": str(cp)}
    }
    assert mgr.is_reverse_forward_alive(ep, 18123) is True

    # Master #1 dies, then interactive terminal calls build_interactive_ssh_argv() -> _ensure_master()
    master_alive["ok"] = False
    mgr.build_interactive_ssh_argv(sess)

    # Brand-new master #2 is alive, stale -R was invalidated (so DriveFS knows to reattach!),
    # AND tracked -L 6006 was automatically re-applied onto master #2!
    assert mgr.is_reverse_forward_alive(ep, 18123) is False
    assert ep not in mgr._reverse_forwards
    assert forward_l_calls == ["127.0.0.1:6006:127.0.0.1:6006"]

    # Also verify start_forward(force=True) invalidates any tracked -R forward
    mgr._reverse_forwards[ep] = {
        18123: {"endpoint": ep, "session": "gpu-1", "remote_port": 18123, "local_port": 55124, "control_path": str(cp)}
    }
    assert mgr.is_reverse_forward_alive(ep, 18123) is True
    mgr.start_forward(remote_port=8000, local_port=8000, session="gpu-1", force=True)
    assert mgr.is_reverse_forward_alive(ep, 18123) is False


def test_p1_5_restore_from_disk_checks_local_port_in_use_for_existing_in_memory_forwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.set_data_dir(tmp_path)
    monkeypatch.setattr(ssh_tunnel.shutil, "which", lambda n: f"/usr/bin/{n}")
    priv = tmp_path / "id_ed25519"
    priv.write_text("k", encoding="utf-8")
    monkeypatch.setattr(ssh_tunnel, "ensure_ssh_keypair", lambda _id="": (priv, "ssh-ed25519 AAAA"))

    ep = "m-s-p15-restore"
    cp = ssh_tunnel.build_control_socket_path(ep)
    cp.parent.mkdir(parents=True, exist_ok=True)
    cp.write_text("live", encoding="utf-8")

    reapplied: list[str] = []

    def _fake_run(cmd: list[str], **_kw: Any) -> SimpleNamespace:
        if "-O" in cmd and "forward" in cmd and "-L" in cmd:
            reapplied.append(cmd[cmd.index("-L") + 1])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    class _Eng:
        def resolve_or_create_session(self, **_kw: Any):
            return SimpleNamespace(endpoint=ep, name="gpu-1", accelerator="L4"), False

    mgr = ssh_tunnel.SshTunnelManager(engine=_Eng(), run_cmd=_fake_run)
    monkeypatch.setattr(mgr, "_is_master_alive", lambda _cp: True)
    monkeypatch.setattr(mgr, "_ensure_master", lambda *a, **kw: (cp, priv))

    # Track 6006 (live listener) and 7860 (dead listener on recreated live master) in memory AND on disk
    mgr._masters[ep] = cp
    mgr._forwards[ep] = {
        6006: {"endpoint": ep, "session": "gpu-1", "account_id": "u@example.com", "local_port": 6006, "remote_port": 6006, "control_path": str(cp)},
        7860: {"endpoint": ep, "session": "gpu-1", "account_id": "u@example.com", "local_port": 7860, "remote_port": 7860, "control_path": str(cp)},
    }
    mgr._save_forwards_state(upsert_endpoints={ep})

    monkeypatch.setattr(ssh_tunnel, "_is_local_port_in_use", lambda p: p == 6006)
    res = mgr.restore_from_disk(reestablish=True, sync=True)

    # 6006 was skipped (alive), while 7860 was detected as dead and re-applied!
    assert res["reestablished"] == 1
    assert reapplied == ["127.0.0.1:7860:127.0.0.1:7860"]
    assert set(mgr._forwards[ep].keys()) == {6006, 7860}


# ---------------------------------------------------------------------------
# 7. [P1-6] drive_mount.unmount_drive() fails closed on unconfirmed unmount
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "case_name,outputs",
    [
        ("empty_output", []),
        ("missing_sentinel", [{"output_type": "stream", "text": "some log line\n"}]),
        ("non_dict_sentinel", [{"output_type": "stream", "text": 'COLABHUB_DFS_UNMOUNT ["not-a-dict"]\n'}]),
        ("still_mounted", [{"output_type": "stream", "text": 'COLABHUB_DFS_UNMOUNT {"ok": false, "still_mounted": true}\n'}]),
        (
            "error_output_present",
            [
                {"output_type": "stream", "text": 'COLABHUB_DFS_UNMOUNT {"ok": true, "still_mounted": false}\n'},
                {"output_type": "error", "ename": "RuntimeError", "evalue": "kernel interrupted"},
            ],
        ),
    ],
)
def test_p1_6_unmount_drive_fails_closed_on_missing_sentinel_nondict_or_error_output(
    tmp_path: Path, case_name: str, outputs: list[dict[str, Any]]
) -> None:
    settings.set_data_dir(tmp_path)

    class _FakeEng:
        def resolve_or_create_session(self, **_kw: Any):
            return SimpleNamespace(endpoint="m-s-p16", name="gpu-1"), False

        def _execute_on_session(self, *a: Any, **kw: Any):
            return list(outputs)

    class _StubSrv:
        def __init__(self) -> None:
            self.port = 52016
            self.closed = False

        def close(self) -> None:
            self.closed = True

    mgr = drive_mount.DriveMountManager(
        engine=_FakeEng(),
        get_credentials_for_account_fn=lambda _a: (None, None, "u@example.com"),
        get_user_email_fn=lambda _c: "u@example.com",
    )
    stub_srv = _StubSrv()
    mgr._mounted_by_endpoint["m-s-p16"] = ("/mnt/custom_drive", "u@example.com")
    mgr._mount_info_by_endpoint["m-s-p16"] = {
        "mount_path": "/mnt/custom_drive",
        "account_id": "u@example.com",
        "session": "gpu-1",
        "drive_account": "u@example.com",
        "mode": "dfs",
        "transport": "dfs_ssh",
        "read_only": True,
        "vm_port": 18216,
        "local_port": 52016,
    }
    mgr._local_meta_servers["m-s-p16"] = stub_srv  # type: ignore[assignment]
    mgr._save_mounts_state(upsert_endpoints={"m-s-p16"})

    res = mgr.unmount_drive(session="gpu-1")
    assert res["ok"] is False, f"Expected fail-closed for {case_name}"
    assert res["status"] == "error"
    # Tracking state, local server, AND drive_mounts.json MUST remain intact!
    assert mgr.get_mounted_path("m-s-p16") == "/mnt/custom_drive"
    assert mgr.get_mount_info("m-s-p16") is not None
    assert mgr._local_meta_servers.get("m-s-p16") is stub_srv
    assert stub_srv.closed is False
    disk = json.loads((tmp_path / "drive_mounts.json").read_text(encoding="utf-8"))["mounts"]
    assert "m-s-p16" in disk


# ---------------------------------------------------------------------------
# 8. [P1-7] clear_endpoint() serializes with reattach_dfs_ssh_tunnel() & closes leaked srv
# ---------------------------------------------------------------------------


def test_p1_7_clear_endpoint_serializes_with_reattach_and_prevents_leaked_meta_server(
    tmp_path: Path,
) -> None:
    settings.set_data_dir(tmp_path)
    ep = "m-s-p17"

    # Part A: clear_endpoint() acquires endpoint meta lock so it waits until in-flight reattach finishes,
    # leaving zero leaked servers and zero deadlock.
    in_start_rev = threading.Event()
    release_start_rev = threading.Event()
    stopped_revs: list[tuple[str, int | None, int | None]] = []

    class _BlockingSsh:
        def is_reverse_forward_alive(self, _ep: str, _vp: int) -> bool:
            return False

        def start_reverse_forward(self, **kw: Any) -> dict[str, Any]:
            in_start_rev.set()
            release_start_rev.wait(timeout=3.0)
            return {"ok": True}

        def stop_reverse_forward(
            self, endpoint: str, *, remote_port: int | None = None, local_port: int | None = None
        ) -> dict[str, Any]:
            stopped_revs.append((endpoint, remote_port, local_port))
            return {"ok": True}

    class _FakeEng:
        def resolve_or_create_session(self, **_kw: Any):
            return SimpleNamespace(endpoint=ep, name="gpu-1"), False

    mgr = drive_mount.DriveMountManager(
        engine=_FakeEng(),
        get_credentials_for_account_fn=lambda _a: (None, None, "u@example.com"),
        get_user_email_fn=lambda _c: "u@example.com",
        ssh_tunnel_manager=_BlockingSsh(),
        mint_token_fn=lambda acct, force_refresh=False: {
            "access_token": "tok",
            "expires_at": time.time() + 3600,
            "expires_in": 3600,
            "user_id": "1",
            "email": acct,
            "scopes": ["openid"],
        },
    )
    mgr._mounted_by_endpoint[ep] = ("/content/drive", "u@example.com")
    mgr._mount_info_by_endpoint[ep] = {
        "mount_path": "/content/drive",
        "account_id": "u@example.com",
        "drive_account": "u@example.com",
        "mode": "dfs",
        "transport": "dfs_ssh",
        "vm_port": 18217,
    }
    mgr._save_mounts_state(upsert_endpoints={ep})

    reattach_res: dict[str, Any] = {}
    t_reattach = threading.Thread(target=lambda: reattach_res.update(mgr.reattach_dfs_ssh_tunnel(ep)))
    t_reattach.start()
    assert in_start_rev.wait(timeout=2.0)

    clear_done = threading.Event()

    def _do_clear() -> None:
        mgr.clear_endpoint(ep)
        clear_done.set()

    t_clear = threading.Thread(target=_do_clear)
    t_clear.start()
    # clear_endpoint() MUST block on endpoint meta lock while reattach holds it
    assert not clear_done.wait(timeout=0.12)

    release_start_rev.set()
    t_reattach.join(timeout=3.0)
    t_clear.join(timeout=3.0)
    assert clear_done.is_set()
    assert ep not in mgr._local_meta_servers
    assert ep not in mgr._mount_info_by_endpoint
    assert ep not in json.loads((tmp_path / "drive_mounts.json").read_text(encoding="utf-8"))["mounts"]

    # Part B: Even if _mount_info_by_endpoint is cleared mid-flight (e.g. via restore_from_disk/teardown),
    # reattach_dfs_ssh_tunnel() re-verifies under self._lock, closes srv, cancels -R, and refuses to store!
    stopped_revs.clear()

    class _ConcurrentDropSsh:
        def is_reverse_forward_alive(self, _ep: str, _vp: int) -> bool:
            return False

        def start_reverse_forward(self, **kw: Any) -> dict[str, Any]:
            # Simulate sibling teardown removing ep while start_reverse_forward is in flight
            with mgr._lock:
                mgr._mount_info_by_endpoint.pop(ep, None)
                mgr._mounted_by_endpoint.pop(ep, None)
            return {"ok": True}

        def stop_reverse_forward(
            self, endpoint: str, *, remote_port: int | None = None, local_port: int | None = None
        ) -> dict[str, Any]:
            stopped_revs.append((endpoint, remote_port, local_port))
            return {"ok": True}

    mgr.set_ssh_tunnel_manager(_ConcurrentDropSsh())
    mgr._mounted_by_endpoint[ep] = ("/content/drive", "u@example.com")
    mgr._mount_info_by_endpoint[ep] = {
        "mount_path": "/content/drive",
        "account_id": "u@example.com",
        "drive_account": "u@example.com",
        "mode": "dfs",
        "transport": "dfs_ssh",
        "vm_port": 18218,
    }
    res_drop = mgr.reattach_dfs_ssh_tunnel(ep)
    assert res_drop["ok"] is False
    assert res_drop["reason"] == "endpoint_cleared"
    assert ep not in mgr._local_meta_servers
    assert len(stopped_revs) == 1
    assert stopped_revs[0][0] == ep and stopped_revs[0][1] == 18218
    assert isinstance(stopped_revs[0][2], int) and stopped_revs[0][2] > 0


# ---------------------------------------------------------------------------
# 9. [P2-14 / v1.7.9] Safe JSON parsing, fixed pageSize=100, cycle/cap, backoff
# ---------------------------------------------------------------------------


def test_p2_14_safe_json_parsing_fixed_page_size_cycle_cap_and_rate_limit_retries() -> None:
    def _mint(aid: str, *, force_refresh: bool = False):
        return {"access_token": "tok", "email": aid, "scopes": [drive_creds.DRIVE_SCOPE_CORE]}

    class _Resp:
        def __init__(
            self,
            status_code: int = 200,
            *,
            json_data: Any = None,
            raw_text: str = "",
            headers: dict[str, str] | None = None,
            bad_json: bool = False,
        ) -> None:
            self.status_code = status_code
            self._json_data = json_data
            self.text = raw_text
            self.headers = dict(headers or {})
            self._bad_json = bad_json

        def json(self) -> Any:
            if self._bad_json:
                raise json.JSONDecodeError("Expecting value", self.text, 0)
            return self._json_data

    # Part A: _parse_json_dict rejects HTML/corrupt JSON and non-dict JSON cleanly
    with pytest.raises(RuntimeError, match="非 JSON"):
        drive_cleanup._parse_json_dict(_Resp(200, raw_text="<html>502</html>", bad_json=True), "测试")
    with pytest.raises(RuntimeError, match="非对象 JSON"):
        drive_cleanup._parse_json_dict(_Resp(200, json_data=["list-body"]), "测试")

    # Part B: list_untitled_candidates keeps pageSize=100, stops on cyclic pageToken, caps at MAX_LIST_PAGES
    seen_page_sizes: list[int] = []
    page_counter = {"n": 0}

    class _CycleSess:
        def get(self, url: str, *, headers=None, params=None, timeout=None):
            seen_page_sizes.append(int((params or {}).get("pageSize") or 0))
            page_counter["n"] += 1
            tok = (params or {}).get("pageToken")
            if tok is None:
                return _Resp(200, json_data={"files": [{"id": "f1", "name": "Untitled1.ipynb"}], "nextPageToken": "tok-a"})
            if tok == "tok-a":
                return _Resp(200, json_data={"files": [{"id": "f2", "name": "Untitled2.ipynb"}], "nextPageToken": "tok-b"})
            # Cycle back to tok-a!
            return _Resp(200, json_data={"files": [{"id": "f3", "name": "Untitled3.ipynb"}], "nextPageToken": "tok-a"})

        def close(self) -> None:
            pass

    cli_cycle = drive_cleanup._DriveApiClient(
        "user@gmail.com", token_minter=_mint, session_factory=_CycleSess, sleep_fn=lambda _d: None
    )
    cands, _trunc = cli_cycle.list_untitled_candidates(["fcol"], max_scan=5)
    assert len(cands) == 3
    assert page_counter["n"] == 3  # Stopped immediately on repeated tok-a
    # Even with max_scan=5 and remaining < 10, pageSize MUST remain 100!
    assert seen_page_sizes == [100, 100, 100]

    # Max page cap (MAX_LIST_PAGES = 20)
    cap_pages = {"n": 0}

    class _InfiniteSess:
        def get(self, url: str, *, headers=None, params=None, timeout=None):
            cap_pages["n"] += 1
            # Return non-matching filenames so candidates stays below max_scan
            return _Resp(
                200,
                json_data={
                    "files": [{"id": f"other-{cap_pages['n']}", "name": f"Untitled_custom_{cap_pages['n']}.ipynb"}],
                    "nextPageToken": f"next-{cap_pages['n']}",
                },
            )

        def close(self) -> None:
            pass

    cli_cap = drive_cleanup._DriveApiClient(
        "user@gmail.com", token_minter=_mint, session_factory=_InfiniteSess, sleep_fn=lambda _d: None
    )
    cands_cap, trunc_cap = cli_cap.list_untitled_candidates(["fcol"], max_scan=200)
    assert cands_cap == []
    assert cap_pages["n"] == drive_cleanup.MAX_LIST_PAGES
    assert trunc_cap is True

    # Part C: Exponential backoff retry on 429, 503, 403 userRateLimitExceeded; NO retry on 403 forbidden
    sleeps: list[float] = []
    seq = iter(
        [
            _Resp(429, json_data={"error": {"message": "Rate limit"}}, headers={"Retry-After": "1.5"}),
            _Resp(503, json_data={"error": {"message": "Backend Error"}}),
            _Resp(
                403,
                json_data={"error": {"message": "Rate Limit Exceeded", "errors": [{"reason": "userRateLimitExceeded"}]}},
            ),
            _Resp(200, json_data={"files": []}),
        ]
    )

    class _RetrySess:
        def get(self, url: str, *, headers=None, params=None, timeout=None):
            return next(seq)

        def close(self) -> None:
            pass

    cli_retry = drive_cleanup._DriveApiClient(
        "user@gmail.com", token_minter=_mint, session_factory=_RetrySess, sleep_fn=sleeps.append
    )
    resp_ok = cli_retry.request("GET", drive_cleanup.DRIVE_FILES_API_URL)
    assert resp_ok.status_code == 200
    assert sleeps == [1.5, 1.0, 2.0]

    # Non-rate-limit 403 (forbidden) MUST NOT sleep or retry
    sleeps_forb: list[float] = []
    forb_calls = {"n": 0}

    class _ForbSess:
        def get(self, url: str, *, headers=None, params=None, timeout=None):
            forb_calls["n"] += 1
            return _Resp(403, json_data={"error": {"message": "Forbidden", "errors": [{"reason": "forbidden"}]}})

        def close(self) -> None:
            pass

    cli_forb = drive_cleanup._DriveApiClient(
        "user@gmail.com", token_minter=_mint, session_factory=_ForbSess, sleep_fn=sleeps_forb.append
    )
    resp_forb = cli_forb.request("GET", drive_cleanup.DRIVE_FILES_API_URL)
    assert resp_forb.status_code == 403
    assert forb_calls["n"] == 1
    assert sleeps_forb == []


# ---------------------------------------------------------------------------
# 10. [P2-15] Remote dfs_push mount & refresh scripts leave ZERO globals in IPython
# ---------------------------------------------------------------------------


def test_p2_15_dfs_mount_and_refresh_scripts_leave_no_secrets_in_ipython_globals(
    tmp_path: Path,
) -> None:
    # Part A: _build_dfs_mount_script(dfs_push) leaves zero globals on execution
    script = drive_mount._build_dfs_mount_script(
        mount_path=str(tmp_path / "mp"),
        transport="dfs_push",
        read_only=True,
        force_remount=True,
        purge_state=False,
        timeout_sec=5,
        vm_port=18112,
        push_init_payload={
            "access_token": "ya29.super-secret-access-token",
            "expires_at": time.time() + 3600,
            "user_id": "12345",
            "email": "u@example.com",
            "scopes": ["openid"],
            "shim_secret": "shim-secret-xyz987",
        },
    )
    compile(script, "dfs_mount_push.py", "exec")
    # Point _drive_dir to nonexistent path so it takes the fast binary-missing branch cleanly
    safe_script = script.replace("'/opt/google/drive'", repr(str(tmp_path / "no_drive_dir")))
    ns_mount: dict[str, Any] = {}
    exec(safe_script, ns_mount)
    residual_mount = {k: v for k, v in ns_mount.items() if k != "__builtins__"}
    assert residual_mount == {}
    assert "_cfg" not in ns_mount

    # Part B: refresh_expiring_shims() push script leaves zero globals on BOTH success and error!
    received_headers: list[str] = []

    class _RefreshHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            received_headers.append(str(self.headers.get("X-ColabHub-Shim-Secret") or ""))
            length = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(length)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok": true}')

        def log_message(self, *_args: Any) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RefreshHandler)
    port = int(srv.server_address[1])
    thr = threading.Thread(target=srv.serve_forever, daemon=True)
    thr.start()

    captured_code: list[str] = []

    class _FakeEng:
        def resolve_or_create_session(self, **_kw: Any):
            return SimpleNamespace(endpoint="m-s-p215", name="gpu-1"), False

        def _execute_on_session(self, s, code, label="", timeout=15.0, account="", no_history=False):
            captured_code.append(code)
            return []

    try:
        settings.set_data_dir(tmp_path)
        mgr = drive_mount.DriveMountManager(
            engine=_FakeEng(),
            get_credentials_for_account_fn=lambda _a: (None, None, "u@example.com"),
            get_user_email_fn=lambda _c: "u@example.com",
            mint_token_fn=lambda acct, force_refresh=False: {
                "access_token": "ya29.fresh-token-p215",
                "expires_at": time.time() + 3600.0,
            },
        )
        mgr._mount_info_by_endpoint["m-s-p215"] = {
            "mount_path": "/content/drive",
            "account_id": "u@example.com",
            "session": "gpu-1",
            "drive_account": "u@example.com",
            "mode": "dfs",
            "transport": "dfs_push",
            "vm_port": port,
            "shim_secret": "secret-p215-abc",
            "token_expires_at": time.time() + 60.0,
        }
        res = mgr.refresh_expiring_shims(include_dfs_ssh=False, reload_from_disk=False)
        assert res["refreshed"] == 1
        assert len(captured_code) == 1

        # Execute against live local HTTP server -> succeeds & leaves zero globals!
        ns_ok: dict[str, Any] = {}
        exec(captured_code[0], ns_ok)
        assert received_headers == ["secret-p215-abc"]
        assert {k: v for k, v in ns_ok.items() if k != "__builtins__"} == {}
    finally:
        srv.shutdown()
        srv.server_close()

    # Execute after server closed (raises URLError) -> STILL leaves zero globals!
    ns_err: dict[str, Any] = {}
    with pytest.raises(Exception):
        exec(captured_code[0], ns_err)
    assert {k: v for k, v in ns_err.items() if k != "__builtins__"} == {}


# ---------------------------------------------------------------------------
# 11. [P2-16 & P2-17] OAuth CAS clear, token singleflight, lock-free list_forwards
# ---------------------------------------------------------------------------


def test_p2_16_complete_oauth_preserves_newer_pending_flow_and_mint_singleflight_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.set_data_dir(tmp_path)
    drive_creds.clear_drive_token_cache()
    mem = _MemKeyring()
    monkeypatch.setattr(drive_creds.keyring, "get_password", mem.get_password)
    monkeypatch.setattr(drive_creds.keyring, "set_password", mem.set_password)
    monkeypatch.setattr(drive_creds.keyring, "delete_password", mem.delete_password)

    # Part A: complete_drive_oauth_flow() only clears _pending_drive_flow when it is still `pending`
    newer_flow = {"flow": object(), "flavor": "sdk", "marker": "flow-B"}

    class _FakeFlow:
        def __init__(self, replace_with_newer: bool) -> None:
            self._replace = replace_with_newer
            self.oauth2session = SimpleNamespace(trust_env=True, proxies={})
            self.credentials = SimpleNamespace(
                token="ya29.oauth-done",
                refresh_token="1//refresh-done",
                token_uri=drive_creds.DEFAULT_TOKEN_URI,
                scopes=[drive_creds.DRIVE_SCOPE_CORE],
                expiry=None,
            )

        def fetch_token(self, code: str) -> None:
            if self._replace:
                with drive_creds._drive_auth_lock:
                    drive_creds._pending_drive_flow = newer_flow

    monkeypatch.setattr(
        drive_creds,
        "_fetch_drive_userinfo",
        lambda _tok: {"sub": "999001", "email": "oauth@example.com"},
    )
    monkeypatch.setattr(drive_creds, "get_requests_proxies", lambda: {})

    flow_a = {
        "flow": _FakeFlow(replace_with_newer=True),
        "flavor": "sdk",
        "client_id": "cid-a",
        "client_secret": "csec-a",
        "token_uri": drive_creds.DEFAULT_TOKEN_URI,
        "scopes": [drive_creds.DRIVE_SCOPE_CORE],
        "label": "A",
        "created_at": time.monotonic(),
    }
    with drive_creds._drive_auth_lock:
        drive_creds._pending_drive_flow = flow_a

    drive_creds.complete_drive_oauth_flow("code-a")
    # Newer flow-B MUST NOT have been clobbered!
    with drive_creds._drive_auth_lock:
        assert drive_creds._pending_drive_flow is newer_flow

    # When no newer flow replaced it, _pending_drive_flow IS cleared cleanly
    flow_c = {
        "flow": _FakeFlow(replace_with_newer=False),
        "flavor": "sdk",
        "client_id": "cid-c",
        "client_secret": "csec-c",
        "token_uri": drive_creds.DEFAULT_TOKEN_URI,
        "scopes": [drive_creds.DRIVE_SCOPE_CORE],
        "label": "C",
        "created_at": time.monotonic(),
    }
    with drive_creds._drive_auth_lock:
        drive_creds._pending_drive_flow = flow_c

    drive_creds.complete_drive_oauth_flow("code-c")
    with drive_creds._drive_auth_lock:
        assert drive_creds._pending_drive_flow is None

    # Part B: mint_drive_access_token() singleflight lock deduplicates 4 parallel refreshes for same account
    drive_creds.save_drive_credentials_direct(
        email="acct-a@example.com",
        user_id="111",
        refresh_token="1//ref-a",
        client_id="cid-a",
        client_secret="sec-a",
    )
    drive_creds.save_drive_credentials_direct(
        email="acct-b@example.com",
        user_id="222",
        refresh_token="1//ref-b",
        client_id="cid-b",
        client_secret="sec-b",
    )
    drive_creds.clear_drive_token_cache()

    refresh_counts: dict[str, int] = {"1//ref-a": 0, "1//ref-b": 0}
    refresh_count_lock = threading.Lock()
    acct_a_in_refresh = threading.Event()
    acct_b_completed_during_a = threading.Event()

    def _slow_refresh(self_creds: Any, _req: Any) -> None:
        rt = str(self_creds.refresh_token)
        with refresh_count_lock:
            refresh_counts[rt] = refresh_counts.get(rt, 0) + 1
        if rt == "1//ref-a":
            acct_a_in_refresh.set()
            # Wait briefly so all 3 sibling threads for acct-a pile up on the lock,
            # AND acct-b can prove it refreshes concurrently without blocking on acct-a!
            acct_b_completed_during_a.wait(timeout=2.0)
            time.sleep(0.05)
            self_creds.token = "ya29.singleflight-a"
        else:
            self_creds.token = "ya29.parallel-b"
            acct_b_completed_during_a.set()
        self_creds.expiry = None

    monkeypatch.setattr(drive_creds.Credentials, "refresh", _slow_refresh)
    monkeypatch.setattr(drive_creds, "sync_process_proxy_env", lambda: None)

    barrier = threading.Barrier(4)
    results_a: list[str] = []
    errors: list[Exception] = []

    def _worker_a() -> None:
        try:
            barrier.wait(timeout=3.0)
            tok = drive_creds.mint_drive_access_token("acct-a@example.com")
            results_a.append(tok["access_token"])
        except Exception as exc:
            errors.append(exc)

    threads_a = [threading.Thread(target=_worker_a) for _ in range(4)]
    for t in threads_a:
        t.start()

    assert acct_a_in_refresh.wait(timeout=3.0)
    # Different account acct-b refreshes immediately in parallel without waiting for acct-a's lock!
    tok_b = drive_creds.mint_drive_access_token("acct-b@example.com")
    assert tok_b["access_token"] == "ya29.parallel-b"

    for t in threads_a:
        t.join(timeout=3.0)

    assert errors == []
    assert results_a == ["ya29.singleflight-a"] * 4
    assert refresh_counts["1//ref-a"] == 1
    assert refresh_counts["1//ref-b"] == 1


def test_p2_17_list_forwards_probes_master_alive_outside_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.set_data_dir(tmp_path)
    mgr = ssh_tunnel.SshTunnelManager(engine=SimpleNamespace())

    cp_dead = ssh_tunnel.build_control_socket_path("ep-dead")
    cp_live = ssh_tunnel.build_control_socket_path("ep-live")
    mgr._masters["ep-dead"] = cp_dead
    mgr._masters["ep-live"] = cp_live
    mgr._forwards["ep-dead"] = {
        6006: {"endpoint": "ep-dead", "session": "s-dead", "local_port": 6006, "remote_port": 6006}
    }
    mgr._forwards["ep-live"] = {
        7860: {"endpoint": "ep-live", "session": "s-live", "local_port": 7860, "remote_port": 7860}
    }

    in_probe = threading.Event()
    release_probe = threading.Event()

    def _blocking_alive(cp: Path) -> bool:
        if cp == cp_dead:
            in_probe.set()
            release_probe.wait(timeout=3.0)
            return False
        return True

    monkeypatch.setattr(mgr, "_is_master_alive", _blocking_alive)

    listed: list[dict[str, Any]] = []
    t_list = threading.Thread(target=lambda: listed.extend(mgr.list_forwards()))
    t_list.start()
    assert in_probe.wait(timeout=2.0)

    # While list_forwards() is blocked inside _is_master_alive(), another thread MUST be able
    # to acquire mgr._lock immediately without blocking AND insert a brand-new forward on ep-dead!
    lock_acquired = mgr._lock.acquire(blocking=False)
    assert lock_acquired is True, "list_forwards() must NOT hold self._lock during _is_master_alive()"
    new_entry = {"endpoint": "ep-dead", "session": "s-dead", "local_port": 8000, "remote_port": 8000}
    mgr._forwards["ep-dead"][8000] = new_entry
    mgr._lock.release()

    release_probe.set()
    t_list.join(timeout=3.0)

    # Only live snapshot entry returned; dead 6006 pruned; concurrently added 8000 NOT clobbered!
    assert [f["local_port"] for f in listed] == [7860]
    assert 6006 not in mgr._forwards.get("ep-dead", {})
    assert mgr._forwards["ep-dead"][8000] is new_entry
    assert "ep-live" in mgr._forwards
