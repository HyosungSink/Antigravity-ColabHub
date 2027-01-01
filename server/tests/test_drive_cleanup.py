"""Unit and integration tests for safe Google Drive blank notebook cleanup (v1.7.9)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
from typing import Any

import pytest

SERVER_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = SERVER_DIR.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import drive_cleanup  # noqa: E402
from drive_creds import DRIVE_SCOPE_CORE  # noqa: E402


def _make_ipynb(cells: list[dict[str, Any]]) -> bytes:
    return json.dumps(
        {
            "nbformat": 4,
            "nbformat_minor": 0,
            "metadata": {"colab": {"provenance": []}},
            "cells": cells,
        }
    ).encode("utf-8")


class _FakeResp:
    def __init__(
        self,
        status_code: int = 200,
        *,
        json_data: Any = None,
        content: bytes = b"",
        text: str = "",
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self.content = content if content or json_data is None else json.dumps(json_data).encode("utf-8")
        self.text = text or (self.content.decode("utf-8", errors="replace") if self.content else "")

    def json(self) -> Any:
        if self._json_data is not None:
            return self._json_data
        return json.loads(self.text)


# ---------------------------------------------------------------------------
# 1. Filename matching & strict .ipynb content inspection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name,expected",
    [
        ("Untitled.ipynb", True),
        ("Untitled0.ipynb", True),
        ("Untitled1.ipynb", True),
        ("Untitled99.ipynb", True),
        ("Untitled0 (1).ipynb", True),
        ("Untitled12(2).ipynb", True),
        ("Untitled_experiment.ipynb", False),
        ("Untitled-train.ipynb", False),
        ("my_Untitled1.ipynb", False),
        ("Untitled1.txt", False),
        ("Untitled1.ipynb.bak", False),
        ("train.ipynb", False),
        ("", False),
    ],
)
def test_is_untitled_notebook_name(name: str, expected: bool) -> None:
    assert drive_cleanup.is_untitled_notebook_name(name) is expected


def test_inspect_ipynb_blank_content_accepts_genuinely_empty() -> None:
    # 0 cells
    ok, reason, count = drive_cleanup.inspect_ipynb_blank_content(_make_ipynb([]))
    assert (ok, reason, count) == (True, "empty_notebook", 0)

    # Default Colab single empty code cell
    ok, reason, count = drive_cleanup.inspect_ipynb_blank_content(
        _make_ipynb([{"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": []}])
    )
    assert (ok, reason, count) == (True, "empty_cells_only", 1)

    # Multiple whitespace-only cells (list & str source) + UTF-8 BOM
    raw = b"\xef\xbb\xbf" + _make_ipynb(
        [
            {"cell_type": "code", "source": ["  ", "\n\t"], "outputs": []},
            {"cell_type": "markdown", "source": "   \n  "},
            {"cell_type": "raw", "source": None},
        ]
    )
    ok, reason, count = drive_cleanup.inspect_ipynb_blank_content(raw)
    assert (ok, reason, count) == (True, "empty_cells_only", 3)


def test_inspect_ipynb_blank_content_rejects_any_content_output_or_malformed() -> None:
    # Code comment
    ok, reason, _ = drive_cleanup.inspect_ipynb_blank_content(
        _make_ipynb([{"cell_type": "code", "source": ["# hello"], "outputs": []}])
    )
    assert (ok, reason) == (False, "has_cell_content")

    # Markdown text
    ok, reason, _ = drive_cleanup.inspect_ipynb_blank_content(
        _make_ipynb([{"cell_type": "markdown", "source": "Title"}])
    )
    assert (ok, reason) == (False, "has_cell_content")

    # Empty source but has output
    ok, reason, _ = drive_cleanup.inspect_ipynb_blank_content(
        _make_ipynb(
            [
                {
                    "cell_type": "code",
                    "source": [],
                    "outputs": [{"output_type": "stream", "text": ["ok\n"]}],
                }
            ]
        )
    )
    assert (ok, reason) == (False, "has_outputs")

    # Empty source but has attachment
    ok, reason, _ = drive_cleanup.inspect_ipynb_blank_content(
        _make_ipynb(
            [
                {
                    "cell_type": "markdown",
                    "source": "",
                    "attachments": {"a.png": {"image/png": "AAAA"}},
                }
            ]
        )
    )
    assert (ok, reason) == (False, "has_attachments")

    # Oversized file
    ok, reason, _ = drive_cleanup.inspect_ipynb_blank_content(b" " * (drive_cleanup.MAX_BLANK_NOTEBOOK_BYTES + 1))
    assert (ok, reason) == (False, "file_too_large")

    # Empty / invalid JSON / missing cells / invalid UTF-8
    assert drive_cleanup.inspect_ipynb_blank_content(b"")[0:2] == (False, "invalid_ipynb_json")
    assert drive_cleanup.inspect_ipynb_blank_content(b"{not-json")[0:2] == (False, "invalid_ipynb_json")
    assert drive_cleanup.inspect_ipynb_blank_content(b"[]")[0:2] == (False, "invalid_ipynb_json")
    assert drive_cleanup.inspect_ipynb_blank_content(b'{"nbformat": 4}')[0:2] == (False, "missing_cells_field")
    assert drive_cleanup.inspect_ipynb_blank_content(b"\xff\xfe")[0:2] == (False, "invalid_encoding")
    assert drive_cleanup.inspect_ipynb_blank_content(_make_ipynb([{"source": [123]}]))[0:2] == (
        False,
        "invalid_cell_source",
    )


# ---------------------------------------------------------------------------
# 2. Drive API v3 workflow, safety invariants, TOCTOU, 401 refresh
# ---------------------------------------------------------------------------


def _make_mock_drive_harness(
    *,
    folders: list[dict[str, Any]],
    folder_files: dict[str, list[dict[str, Any]]],
    contents: dict[str, bytes],
    fail_trash_ids: set[str] | None = None,
    first_401: bool = False,
):
    calls: list[dict[str, Any]] = []
    fail_trash = set(fail_trash_ids or set())
    state = {"returned_401": False, "mint_calls": 0}

    def token_minter(drive_aid: str, *, force_refresh: bool = False) -> dict[str, Any]:
        state["mint_calls"] += 1
        tok = "tok-refreshed" if force_refresh else "tok-initial"
        return {
            "drive_account": drive_aid,
            "access_token": tok,
            "expires_at": 9999999999.0,
            "expires_in": 3600,
            "user_id": "uid-123",
            "email": drive_aid,
            "scopes": [DRIVE_SCOPE_CORE],
        }

    class _MockSession:
        def get(self, url: str, *, headers=None, params=None, timeout=None):
            calls.append({"method": "GET", "url": url, "headers": dict(headers or {}), "params": dict(params or {})})
            if first_401 and not state["returned_401"]:
                state["returned_401"] = True
                return _FakeResp(401, json_data={"error": {"message": "Invalid Credentials"}})

            if url == drive_cleanup.DRIVE_FILES_API_URL:
                q = str((params or {}).get("q") or "")
                if "mimeType = 'application/vnd.google-apps.folder'" in q:
                    return _FakeResp(200, json_data={"files": list(folders)})
                for fid, flist in folder_files.items():
                    if f"'{fid}' in parents" in q:
                        return _FakeResp(200, json_data={"files": list(flist)})
                return _FakeResp(200, json_data={"files": []})

            if url.startswith(drive_cleanup.DRIVE_FILES_API_URL + "/") and (params or {}).get("alt") == "media":
                fid = url.rsplit("/", 1)[-1]
                if fid in contents:
                    return _FakeResp(200, content=contents[fid])
                return _FakeResp(404, json_data={"error": {"message": "File not found"}})

            return _FakeResp(404)

        def patch(self, url: str, *, headers=None, params=None, json=None, timeout=None):
            calls.append(
                {
                    "method": "PATCH",
                    "url": url,
                    "headers": dict(headers or {}),
                    "params": dict(params or {}),
                    "json": json,
                }
            )
            fid = url.rsplit("/", 1)[-1]
            if fid in fail_trash:
                return _FakeResp(500, json_data={"error": {"message": "Backend Error"}})
            return _FakeResp(200, json_data={"id": fid, "name": fid, "trashed": True})

        def delete(self, *args, **kwargs):
            raise AssertionError("Permanent DELETE must NEVER be called by drive_cleanup")

        def close(self) -> None:
            pass

    return calls, state, token_minter, lambda: _MockSession()


def test_cleanup_requires_drivefs_credentials(monkeypatch) -> None:
    monkeypatch.setattr(
        drive_cleanup,
        "resolve_effective_drive_target",
        lambda **kw: {"drive_account": "user@gmail.com", "has_dfs_creds": False},
    )
    with pytest.raises(RuntimeError, match="尚未完成零浏览器 Google Drive 授权"):
        drive_cleanup.cleanup_blank_notebooks(dry_run=True)


def test_cleanup_refuses_non_get_patch_methods(monkeypatch) -> None:
    calls, _, token_minter, session_factory = _make_mock_drive_harness(
        folders=[], folder_files={}, contents={}
    )
    client = drive_cleanup._DriveApiClient(
        "user@gmail.com", token_minter=token_minter, session_factory=session_factory
    )
    with pytest.raises(ValueError, match="only permits GET and PATCH"):
        client.request("DELETE", drive_cleanup.DRIVE_FILES_API_URL + "/abc")
    assert calls == []


def test_cleanup_no_colab_notebooks_folder(monkeypatch) -> None:
    monkeypatch.setattr(
        drive_cleanup,
        "resolve_effective_drive_target",
        lambda **kw: {"drive_account": "user@gmail.com", "has_dfs_creds": True},
    )
    calls, _, token_minter, session_factory = _make_mock_drive_harness(
        folders=[], folder_files={}, contents={}
    )
    res = drive_cleanup.cleanup_blank_notebooks(
        dry_run=True, token_minter=token_minter, session_factory=session_factory
    )
    assert res["ok"] is True
    assert res["folder_found"] is False
    assert res["blank_count"] == 0
    assert all(c["method"] == "GET" for c in calls)


def test_cleanup_dry_run_and_strict_protections(monkeypatch) -> None:
    monkeypatch.setattr(
        drive_cleanup,
        "resolve_effective_drive_target",
        lambda **kw: {"drive_account": "user@gmail.com", "has_dfs_creds": True},
    )
    blank_nb = _make_ipynb([{"cell_type": "code", "source": [], "outputs": []}])
    code_nb = _make_ipynb([{"cell_type": "code", "source": ["x = 1"], "outputs": []}])
    out_nb = _make_ipynb([{"cell_type": "code", "source": [], "outputs": [{"output_type": "stream", "text": ["1"]}]}])

    files = [
        {"id": "f-blank-1", "name": "Untitled1.ipynb", "size": str(len(blank_nb)), "modifiedTime": "2027-01-01T10:00:00Z", "ownedByMe": True, "capabilities": {"canTrash": True}},
        {"id": "f-blank-2", "name": "Untitled9.ipynb", "size": str(len(blank_nb)), "modifiedTime": "2027-01-02T00:03:00Z", "ownedByMe": True, "capabilities": {"canTrash": True}},
        {"id": "f-code", "name": "Untitled0.ipynb", "size": str(len(code_nb)), "modifiedTime": "2027-01-01T09:00:00Z", "ownedByMe": True, "capabilities": {"canTrash": True}},
        {"id": "f-out", "name": "Untitled3.ipynb", "size": str(len(out_nb)), "modifiedTime": "2027-01-01T08:00:00Z", "ownedByMe": True, "capabilities": {"canTrash": True}},
        {"id": "f-big", "name": "Untitled4.ipynb", "size": str(500 * 1024), "modifiedTime": "2027-01-01T07:00:00Z", "ownedByMe": True, "capabilities": {"canTrash": True}},
        {"id": "f-other-owner", "name": "Untitled5.ipynb", "size": "200", "modifiedTime": "2027-01-01T06:00:00Z", "ownedByMe": False, "capabilities": {"canTrash": True}},
        {"id": "f-no-trash", "name": "Untitled6.ipynb", "size": "200", "modifiedTime": "2027-01-01T05:00:00Z", "ownedByMe": True, "capabilities": {"canTrash": False}},
        {"id": "f-custom-name", "name": "Untitled_research.ipynb", "size": "200", "modifiedTime": "2027-01-01T04:00:00Z", "ownedByMe": True, "capabilities": {"canTrash": True}},
    ]
    contents = {
        "f-blank-1": blank_nb,
        "f-blank-2": blank_nb,
        "f-code": code_nb,
        "f-out": out_nb,
        "f-custom-name": blank_nb,
    }
    calls, state, token_minter, session_factory = _make_mock_drive_harness(
        folders=[{"id": "folder-colab", "name": "Colab Notebooks"}],
        folder_files={"folder-colab": files},
        contents=contents,
        first_401=True,
    )

    res = drive_cleanup.cleanup_blank_notebooks(
        dry_run=True, token_minter=token_minter, session_factory=session_factory
    )
    assert res["ok"] is True
    assert res["dry_run"] is True
    assert res["trashed_count"] == 0
    # 401 auto-refresh worked
    assert state["mint_calls"] == 2
    # Strictly GET-only during dry_run
    assert all(c["method"] == "GET" for c in calls)
    # Huge / unowned / non-trashable / non-matching files were NEVER downloaded
    downloaded_urls = [c["url"] for c in calls if c["params"].get("alt") == "media"]
    assert not any(u.endswith(("f-big", "f-other-owner", "f-no-trash", "f-custom-name")) for u in downloaded_urls)

    # Sorted newest-first
    assert [f["id"] for f in res["blank_files"]] == ["f-blank-2", "f-blank-1"]
    assert res["blank_count"] == 2
    # Protected skips: code, out, big, other-owner, no-trash (custom-name isn't even a candidate)
    skipped_by_id = {s["id"]: s["reason"] for s in res["skipped_files"]}
    assert skipped_by_id == {
        "f-code": "has_cell_content",
        "f-out": "has_outputs",
        "f-big": "file_too_large",
        "f-other-owner": "not_owned_by_me",
        "f-no-trash": "cannot_trash",
    }


def test_cleanup_execute_trashes_via_patch_with_toctou_and_allowlist(monkeypatch) -> None:
    monkeypatch.setattr(
        drive_cleanup,
        "resolve_effective_drive_target",
        lambda **kw: {"drive_account": "user@gmail.com", "has_dfs_creds": True},
    )
    blank_nb = _make_ipynb([])
    edited_nb = _make_ipynb([{"cell_type": "code", "source": ["import torch"], "outputs": []}])

    files = [
        {"id": "f-1", "name": "Untitled1.ipynb", "size": str(len(blank_nb)), "modifiedTime": "2027-01-01T10:00:00Z", "ownedByMe": True, "capabilities": {"canTrash": True}},
        {"id": "f-2", "name": "Untitled2.ipynb", "size": str(len(edited_nb)), "modifiedTime": "2027-01-01T11:00:00Z", "ownedByMe": True, "capabilities": {"canTrash": True}},
        {"id": "f-3", "name": "Untitled3.ipynb", "size": str(len(blank_nb)), "modifiedTime": "2027-01-01T12:00:00Z", "ownedByMe": True, "capabilities": {"canTrash": True}},
    ]
    contents = {
        "f-1": blank_nb,
        # Simulate TOCTOU: user wrote code into f-2 after preview!
        "f-2": edited_nb,
        "f-3": blank_nb,
    }
    calls, _, token_minter, session_factory = _make_mock_drive_harness(
        folders=[{"id": "folder-colab", "name": "Colab Notebooks"}],
        folder_files={"folder-colab": files},
        contents=contents,
    )

    # Empty explicit file_ids safely trashes 0 files
    res_empty = drive_cleanup.cleanup_blank_notebooks(
        dry_run=False, file_ids=[], token_minter=token_minter, session_factory=session_factory
    )
    assert res_empty["trashed_count"] == 0
    assert calls == []

    # Request f-1 (still blank), f-2 (modified -> must be skipped!), and f-outside (out-of-scope -> skipped!)
    # Note f-3 was NOT selected so it must NOT be touched.
    res = drive_cleanup.cleanup_blank_notebooks(
        dry_run=False,
        file_ids=["f-1", "f-2", "f-outside"],
        token_minter=token_minter,
        session_factory=session_factory,
    )
    assert res["ok"] is True
    assert res["dry_run"] is False
    assert res["trashed_count"] == 1
    assert [f["id"] for f in res["blank_files"]] == ["f-1"]
    assert res["blank_files"][0]["trashed"] is True

    skipped_map = {s["id"]: s["reason"] for s in res["skipped_files"]}
    assert skipped_map == {
        "f-2": "has_cell_content",
        "f-outside": "not_found_or_out_of_scope",
    }

    patch_calls = [c for c in calls if c["method"] == "PATCH"]
    assert len(patch_calls) == 1
    assert patch_calls[0]["url"].endswith("/f-1")
    assert patch_calls[0]["json"] == {"trashed": True}


def test_cleanup_partial_trash_failure_isolated(monkeypatch) -> None:
    monkeypatch.setattr(
        drive_cleanup,
        "resolve_effective_drive_target",
        lambda **kw: {"drive_account": "user@gmail.com", "has_dfs_creds": True},
    )
    blank_nb = _make_ipynb([])
    files = [
        {"id": "f-ok", "name": "Untitled1.ipynb", "size": str(len(blank_nb)), "modifiedTime": "2027-01-01T10:00:00Z", "ownedByMe": True, "capabilities": {"canTrash": True}},
        {"id": "f-err", "name": "Untitled2.ipynb", "size": str(len(blank_nb)), "modifiedTime": "2027-01-01T11:00:00Z", "ownedByMe": True, "capabilities": {"canTrash": True}},
    ]
    _, _, token_minter, session_factory = _make_mock_drive_harness(
        folders=[{"id": "folder-colab", "name": "Colab Notebooks"}],
        folder_files={"folder-colab": files},
        contents={"f-ok": blank_nb, "f-err": blank_nb},
        fail_trash_ids={"f-err"},
    )
    res = drive_cleanup.cleanup_blank_notebooks(
        dry_run=False, token_minter=token_minter, session_factory=session_factory
    )
    assert res["ok"] is False
    assert res["trashed_count"] == 1
    assert res["failed_count"] == 1
    assert res["failed_files"][0]["id"] == "f-err"


# ---------------------------------------------------------------------------
# 3. MCP tool colab_drive integration & UI wiring checks
# ---------------------------------------------------------------------------


def test_mcp_colab_drive_cleanup_action(monkeypatch) -> None:
    import server as srv

    captured: dict[str, Any] = {}

    def _fake_cleanup(**kw):
        captured.update(kw)
        return {
            "ok": True,
            "dry_run": kw["dry_run"],
            "drive_account": "user@gmail.com",
            "folder_found": True,
            "folder_ids": ["fcol"],
            "scanned_count": 2,
            "blank_count": 1,
            "skipped_count": 1,
            "trashed_count": 0 if kw["dry_run"] else 1,
            "failed_count": 0,
            "truncated": False,
            "blank_files": [
                {
                    "id": "id-1",
                    "name": "Untitled9.ipynb",
                    "size": 320,
                    "modified_time": "2027-01-02T00:03:00Z",
                    "cell_count": 1,
                    "trashed": not kw["dry_run"],
                }
            ],
            "skipped_files": [
                {
                    "id": "id-0",
                    "name": "Untitled0.ipynb",
                    "reason": "has_cell_content",
                    "reason_label": "包含代码或文本内容",
                }
            ],
            "failed_files": [],
            "message": "预览完成" if kw["dry_run"] else "已移入回收站",
        }

    monkeypatch.setattr(srv, "cleanup_blank_notebooks", _fake_cleanup)

    # Preview (default dry_run=True)
    res_preview = asyncio.run(
        srv.colab_drive(action="cleanup_blank_notebooks", drive_account="user@gmail.com")
    )
    assert res_preview.is_error is False
    assert captured["dry_run"] is True
    assert captured["drive_account"] == "user@gmail.com"
    assert res_preview.structured_content["cleanup"]["blank_count"] == 1
    assert "Untitled9.ipynb" in res_preview.content[0].text
    assert "已保护跳过" in res_preview.content[0].text

    # Execute with explicit file_ids
    res_exec = asyncio.run(
        srv.colab_drive(
            action="cleanup_blank_notebooks",
            dry_run=False,
            file_ids=["id-1"],
            drive_account="user@gmail.com",
        )
    )
    assert res_exec.is_error is False
    assert captured["dry_run"] is False
    assert captured["file_ids"] == ["id-1"]
    assert res_exec.structured_content["cleanup"]["trashed_count"] == 1


def test_ui_cleanup_panel_wired_and_bundled() -> None:
    app_ts = (REPO_ROOT / "ui" / "src" / "app.ts").read_text(encoding="utf-8")
    cleanup_ts = (REPO_ROOT / "ui" / "src" / "views" / "drive_cleanup.ts").read_text(encoding="utf-8")
    accounts_ts = (REPO_ROOT / "ui" / "src" / "views" / "accounts.ts").read_text(encoding="utf-8")
    sniper_ts = (REPO_ROOT / "ui" / "src" / "views" / "sniper.ts").read_text(encoding="utf-8")
    dashboard_html = (REPO_ROOT / "ui" / "dist" / "dashboard.html").read_text(encoding="utf-8")

    assert 'action: "cleanup_blank_notebooks"' in app_ts
    assert "resetBlankCleanupState();" in app_ts
    assert "renderBlankNotebookCleanupPanel" in accounts_ts
    assert "renderBlankNotebookCleanupPanel" in sniper_ts
    assert 'data-cleanup-action="trash"' in cleanup_ts
    assert "cleanup_blank_notebooks" in dashboard_html
