"""Unit tests for one-click hot updater: domain allowlist, SHA-256 verification, Zip Slip & dirty Git guard."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import zipfile
from pathlib import Path

import pytest

from settings import set_data_dir
from updater import (
    compare_semver,
    install_update,
    is_trusted_url,
    parse_semver,
    safe_extract_zip,
)


def _make_release_zip(version: str = "1.1.0", plugin_name: str = "colabhub") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "Antigravity-ColabHub/plugin.json",
            json.dumps({"name": plugin_name, "version": version, "repository": "https://github.com/HyosungSink/Antigravity-ColabHub"}),
        )
        zf.writestr("Antigravity-ColabHub/server/marker.txt", f"updated-{version}")
    return buf.getvalue()


class _FakeResp:
    def __init__(self, status_code: int = 200, json_data=None, content: bytes = b"", url: str = "") -> None:
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self._json = json_data
        self._content = content
        self.url = url
        self.headers = {"content-length": str(len(content))} if content else {}
        self.text = content.decode("utf-8", errors="ignore")

    def json(self):
        return self._json

    def iter_content(self, chunk_size: int = 65536):
        yield self._content


def test_semver_and_trusted_url_allowlist() -> None:
    assert parse_semver("v1.2.3") == (1, 2, 3, [])
    assert compare_semver("1.2.0", "1.1.9") == 1
    assert compare_semver("1.2.0-beta.1", "1.2.0") == -1
    assert compare_semver("1.0.0", "v1.0.0") == 0

    slug = ("HyosungSink", "Antigravity-ColabHub")
    assert is_trusted_url("https://github.com/HyosungSink/Antigravity-ColabHub/releases/download/v1.1.0/antigravity-colabhub.zip", slug)
    assert is_trusted_url("https://objects.githubusercontent.com/some/asset.zip", slug)
    assert not is_trusted_url("http://github.com/HyosungSink/Antigravity-ColabHub/releases/latest", slug)
    assert not is_trusted_url("https://github.com/evil/other/releases/download/v1.0.0/x.zip", slug)
    assert not is_trusted_url("https://evil.example.com/antigravity-colabhub.zip", slug)


def test_zip_slip_blocked(tmp_path: Path) -> None:
    zip_path = tmp_path / "evil.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("../../outside.txt", "pwned")
    with pytest.raises(ValueError, match="非法路径"):
        safe_extract_zip(zip_path, tmp_path / "extract")


def test_hot_update_sha256_dirty_git_and_success(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    set_data_dir(data_dir)
    plugin_root = tmp_path / "plugin"
    (plugin_root / "server").mkdir(parents=True)
    (plugin_root / "plugin.json").write_text(
        json.dumps({"name": "colabhub", "version": "1.0.0", "repository": "https://github.com/HyosungSink/Antigravity-ColabHub"}),
        encoding="utf-8",
    )
    (plugin_root / "client_secret.json").write_text('{"keep":"me"}', encoding="utf-8")

    zip_bytes = _make_release_zip("1.1.0")
    good_sha = hashlib.sha256(zip_bytes).hexdigest()
    bad_sha = "0" * 64
    dl_url = "https://github.com/HyosungSink/Antigravity-ColabHub/releases/download/v1.1.0/antigravity-colabhub.zip"

    def _make_sess(digest_sha: str):
        class _FakeSess:
            def get(self, url, **kwargs):
                if "api.github.com" in url:
                    return _FakeResp(
                        200,
                        json_data={
                            "tag_name": "v1.1.0",
                            "html_url": "https://github.com/HyosungSink/Antigravity-ColabHub/releases/tag/v1.1.0",
                            "assets": [
                                {
                                    "name": "antigravity-colabhub.zip",
                                    "browser_download_url": dl_url,
                                    "digest": f"sha256:{digest_sha}",
                                }
                            ],
                        },
                    )
                return _FakeResp(200, content=zip_bytes, url=dl_url)

        return _FakeSess()

    # 1. SHA-256 mismatch MUST fail
    res_bad = install_update(
        plugin_root=plugin_root,
        session_factory=lambda: _make_sess(bad_sha),
        run_uv_sync=False,
    )
    assert res_bad["ok"] is False
    assert "SHA-256" in res_bad["error"]

    # 2. Dirty Git worktree MUST block overwrite
    subprocess.run(["git", "init"], cwd=str(plugin_root), check=True, capture_output=True)
    res_dirty = install_update(
        plugin_root=plugin_root,
        session_factory=lambda: _make_sess(good_sha),
        run_uv_sync=False,
    )
    assert res_dirty["ok"] is False
    assert res_dirty.get("dirty_git") is True

    # 3. Clean install (remove .git) succeeds, verifies SHA-256, updates files & preserves client_secret.json
    import shutil

    shutil.rmtree(plugin_root / ".git")
    res_ok = install_update(
        plugin_root=plugin_root,
        session_factory=lambda: _make_sess(good_sha),
        run_uv_sync=False,
    )
    assert res_ok["ok"] is True
    assert res_ok["sha256_verified"] is True
    assert res_ok["version"] == "1.1.0"
    assert (plugin_root / "server" / "marker.txt").read_text(encoding="utf-8") == "updated-1.1.0"
    assert (plugin_root / "client_secret.json").read_text(encoding="utf-8") == '{"keep":"me"}'
