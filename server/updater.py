"""GitHub Release update checker and one-click hot updater with domain allowlist, SHA-256 verification, Zip Slip guard & dirty Git protection."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote, unquote, urljoin, urlparse

from auth_adapter import create_proxied_session
from settings import (
    PLUGIN_ROOT,
    atomic_write_json,
    load_settings,
    parse_iso_timestamp,
    update_cache_path,
)

logger = logging.getLogger("colabhub.updater")

CHECK_TTL_SECONDS = 6 * 3600
MANUAL_COOLDOWN_SECONDS = 5.0
MAX_ZIP_BYTES = 32 * 1024 * 1024
MAX_EXTRACTED_BYTES = 128 * 1024 * 1024
MAX_ZIP_ENTRIES = 2000
MAX_REDIRECT_HOPS = 5

DEFAULT_REPO_URL = "https://github.com/HyosungSink/Antigravity-ColabHub"
TRUSTED_HOSTS = frozenset(
    {
        "github.com",
        "api.github.com",
        "codeload.github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "github-releases.githubusercontent.com",
    }
)
SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")

_check_lock = threading.Lock()
_install_lock = threading.Lock()
_last_manual_ts: float = 0.0
_bg_check_lock = threading.Lock()
_bg_check_running = False
_bg_last_attempt_ts: float = 0.0
BG_CHECK_RETRY_COOLDOWN_SEC = 60.0


def parse_semver(raw: Any) -> Optional[tuple[int, int, int, list[str]]]:
    if not isinstance(raw, str):
        return None
    m = SEMVER_RE.match(raw.strip())
    if not m:
        return None
    pre = [p for p in (m.group(4) or "").split(".") if p]
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), pre


def compare_semver(a: str, b: str) -> Optional[int]:
    pa = parse_semver(a)
    pb = parse_semver(b)
    if pa is None or pb is None:
        return None
    for x, y in zip(pa[:3], pb[:3]):
        if x != y:
            return 1 if x > y else -1
    pre_a, pre_b = pa[3], pb[3]
    if not pre_a and not pre_b:
        return 0
    if not pre_a and pre_b:
        return 1
    if pre_a and not pre_b:
        return -1
    for i in range(max(len(pre_a), len(pre_b))):
        if i >= len(pre_a):
            return -1
        if i >= len(pre_b):
            return 1
        xa, xb = pre_a[i], pre_b[i]
        if xa == xb:
            continue
        na, nb = xa.isdigit(), xb.isdigit()
        if na and nb:
            return 1 if int(xa) > int(xb) else -1
        if na != nb:
            return -1 if na else 1
        return 1 if xa > xb else -1
    return 0


def parse_repo_slug(repo_url: str) -> Optional[tuple[str, str]]:
    try:
        u = urlparse(str(repo_url or "").strip())
        if u.scheme != "https" or (u.hostname or "").lower() != "github.com":
            return None
        path = re.sub(r"\.git$", "", u.path or "", flags=re.I)
        m = re.match(r"^/([\w.-]+)/([\w.-]+)/?$", path)
        return (m.group(1), m.group(2)) if m else None
    except ValueError:
        return None


def is_trusted_url(raw_url: str, repo_slug: Optional[tuple[str, str]] = None) -> bool:
    try:
        u = urlparse(str(raw_url or "").strip())
        if u.scheme != "https" or u.username or u.password:
            return False
        if u.port is not None and u.port != 443:
            return False
        host = (u.hostname or "").lower()
        if host not in TRUSTED_HOSTS:
            return False
        if repo_slug and host == "github.com":
            raw_path = unquote(u.path or "")
            if "\\" in raw_path:
                return False
            norm_path = posixpath.normpath(raw_path or "/")
            if raw_path.endswith("/") and not norm_path.endswith("/"):
                norm_path += "/"
            prefix = f"/{repo_slug[0]}/{repo_slug[1]}/".lower()
            return norm_path.lower().startswith(prefix)
        return True
    except ValueError:
        return False


def read_plugin_manifest(plugin_root: Path = PLUGIN_ROOT) -> dict[str, str]:
    manifest_path = plugin_root / "plugin.json"
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        repo = raw.get("repository")
        if isinstance(repo, dict):
            repo = repo.get("url")
        return {
            "name": str(raw.get("name") or "colabhub"),
            "displayName": str(raw.get("displayName") or "ColabHub"),
            "version": str(raw.get("version") or "1.0.0").strip().lstrip("vV"),
            "repository": str(repo or DEFAULT_REPO_URL).strip(),
        }
    except Exception:
        return {
            "name": "colabhub",
            "displayName": "ColabHub",
            "version": "1.0.0",
            "repository": DEFAULT_REPO_URL,
        }


RUNNING_VERSION: str = read_plugin_manifest()["version"]


def safe_extract_zip(
    zip_path: Path,
    dest_dir: Path,
    *,
    max_bytes: Optional[int] = None,
    max_total_bytes: int = MAX_EXTRACTED_BYTES,
    max_entries: int = MAX_ZIP_ENTRIES,
) -> None:
    """Extract a ZIP archive while preventing Zip Slip, symlink escapes, and decompression bombs."""
    limit_bytes = max_total_bytes if max_bytes is None else int(max_bytes)
    resolved_dest = dest_dir.resolve()
    resolved_dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        members = zf.infolist()
        if len(members) > max_entries:
            raise ValueError(f"安全校验拦截：压缩包内文件数量超出限制 ({len(members)} > {max_entries})")

        total_uncompressed = 0
        for member in members:
            # Reject ZIP symlinks (Unix mode bits stored in upper 16 bits of external_attr)
            mode = (member.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise ValueError(f"安全校验拦截：压缩包包含禁止的符号链接 ({member.filename})")
            if member.file_size < 0:
                raise ValueError(f"安全校验拦截：压缩包条目大小异常 ({member.filename})")
            total_uncompressed += member.file_size
            if total_uncompressed > limit_bytes:
                raise ValueError(f"安全校验拦截：解压总大小超出 {max(1, limit_bytes // (1024 * 1024))} MiB 限制")

            member_path = (resolved_dest / member.filename).resolve()
            if resolved_dest != member_path and resolved_dest not in member_path.parents:
                raise ValueError(f"安全校验拦截：压缩包包含非法路径 ({member.filename})")

        written_bytes = 0
        for member in members:
            target = (resolved_dest / member.filename).resolve()
            # Ensure no ancestor component inside dest_dir is an existing symlink
            rel = target.relative_to(resolved_dest)
            cur = resolved_dest
            for part in rel.parts:
                cur = cur / part
                if cur.is_symlink():
                    raise ValueError(f"安全校验拦截：目标路径存在符号链接 ({part})")
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member, "r") as src_fh, open(target, "wb") as dst_fh:
                while True:
                    chunk = src_fh.read(65536)
                    if not chunk:
                        break
                    written_bytes += len(chunk)
                    if written_bytes > limit_bytes:
                        raise ValueError("安全校验拦截：解压实际写入字节超出限制")
                    dst_fh.write(chunk)


def _find_plugin_root(extracted_dir: Path) -> Optional[Path]:
    if (extracted_dir / "plugin.json").is_file() and (extracted_dir / "server").is_dir():
        return extracted_dir
    for child in extracted_dir.iterdir():
        if child.is_dir() and (child / "plugin.json").is_file() and (child / "server").is_dir():
            return child
    return None


def _parse_sha256sums(text: str, target_filename: str) -> str:
    for line in str(text or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            fname = parts[1].lstrip("*").rsplit("/", 1)[-1]
            if fname == target_filename:
                return parts[0].lower()
    return ""


def _list_git_tracked_files(plugin_root: Path) -> frozenset[str]:
    if not (plugin_root / ".git").exists():
        return frozenset()
    try:
        proc = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=str(plugin_root),
            capture_output=True,
            timeout=8,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            return frozenset(
                part.decode("utf-8", errors="surrogateescape")
                for part in proc.stdout.split(b"\x00")
                if part
            )
    except Exception:
        pass
    return frozenset()


def _check_dirty_git(plugin_root: Path) -> Optional[str]:
    if not (plugin_root / ".git").exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(plugin_root),
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return "当前插件目录包含未提交的 Git 修改，已跳过自动热更新保护工作区；请先提交代码或手动 git pull。"
    except Exception:
        pass
    return None


def _download_with_limit(
    sess: Any, url: str, *, max_bytes: int, repo_slug: Optional[tuple[str, str]]
) -> bytes:
    """Download from allowlisted URL with per-hop redirect validation and strict size cap."""
    cur_url = url
    for _hop in range(MAX_REDIRECT_HOPS + 1):
        if not is_trusted_url(cur_url, repo_slug):
            raise ValueError(f"更新包下载地址未通过白名单域名校验：{cur_url}")
        resp = sess.get(
            cur_url,
            headers={"User-Agent": f"Antigravity-ColabHub/{RUNNING_VERSION}"},
            stream=True,
            allow_redirects=False,
            timeout=60,
        )
        try:
            status = getattr(resp, "status_code", 200)
            if status in (301, 302, 303, 307, 308):
                loc = (getattr(resp, "headers", None) or {}).get("location") or (
                    getattr(resp, "headers", None) or {}
                ).get("Location")
                if not loc:
                    raise RuntimeError(f"下载更新包重定向缺少 Location (HTTP {status})")
                cur_url = urljoin(cur_url, str(loc))
                continue
            if not resp.ok:
                raise RuntimeError(f"下载更新包失败 (HTTP {status})")
            if getattr(resp, "url", "") and not is_trusted_url(str(resp.url), repo_slug):
                raise ValueError(f"更新包重定向域名不受信任：{resp.url}")
            cl = (getattr(resp, "headers", None) or {}).get("content-length")
            if cl and str(cl).isdigit() and int(cl) > max_bytes:
                raise ValueError(f"更新包体积超出 {max(1, max_bytes // (1024 * 1024))} MiB 安全限制")
            buf = bytearray()
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise ValueError(f"更新包体积超出 {max(1, max_bytes // (1024 * 1024))} MiB 安全限制")
            return bytes(buf)
        finally:
            close_fn = getattr(resp, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
    raise ValueError("更新包重定向次数超出安全限制")


def _trigger_background_update_check(
    *,
    plugin_root: Path = PLUGIN_ROOT,
    session_factory: Callable[[], Any] = create_proxied_session,
) -> None:
    global _bg_check_running, _bg_last_attempt_ts
    now = time.time()
    with _bg_check_lock:
        if _bg_check_running:
            return
        if (now - _bg_last_attempt_ts) < BG_CHECK_RETRY_COOLDOWN_SEC:
            return
        _bg_check_running = True
        _bg_last_attempt_ts = now

    def _worker() -> None:
        global _bg_check_running
        try:
            check_for_updates(
                manual=False,
                non_blocking=False,
                plugin_root=plugin_root,
                session_factory=session_factory,
            )
        except Exception:
            pass
        finally:
            with _bg_check_lock:
                _bg_check_running = False

    threading.Thread(target=_worker, daemon=True, name="colabhub-update-check").start()


def check_for_updates(
    *,
    manual: bool = False,
    non_blocking: bool = False,
    plugin_root: Path = PLUGIN_ROOT,
    session_factory: Callable[[], Any] = create_proxied_session,
) -> dict[str, Any]:
    """Check GitHub Releases for a newer ColabHub version (6h cache, rate-limit fallback)."""
    global _last_manual_ts
    manifest = read_plugin_manifest(plugin_root)
    current_ver = manifest["version"]
    repo_slug = parse_repo_slug(manifest["repository"]) or ("HyosungSink", "Antigravity-ColabHub")
    releases_url = f"https://github.com/{repo_slug[0]}/{repo_slug[1]}/releases"
    settings = load_settings()
    dismissed_ver = str(settings.get("dismissed_update_version") or "").strip().lstrip("vV")

    cached = None
    cpath = update_cache_path()
    if cpath.exists():
        try:
            cached = json.loads(cpath.read_text(encoding="utf-8"))
        except Exception:
            cached = None

    now = time.time()
    if not manual and isinstance(cached, dict) and cached.get("checked_at"):
        dt = parse_iso_timestamp(str(cached["checked_at"]))
        if dt is not None and (datetime.now(timezone.utc) - dt).total_seconds() < CHECK_TTL_SECONDS:
            return _decorate_result(cached, current_ver, releases_url, dismissed_ver, cached_flag=True)

    if not manual and non_blocking:
        if settings.get("auto_check_updates", True):
            _trigger_background_update_check(
                plugin_root=plugin_root, session_factory=session_factory
            )
        if isinstance(cached, dict):
            return _decorate_result(cached, current_ver, releases_url, dismissed_ver, cached_flag=True)
        return {
            "ok": True,
            "status": "checking",
            "current_version": current_ver,
            "running_version": RUNNING_VERSION,
            "disk_version": current_ver,
            "needs_restart": compare_semver(current_ver, RUNNING_VERSION) == 1,
            "has_update": False,
            "dismissed": False,
            "latest_version": current_ver,
            "release_url": releases_url,
            "release_title": "",
            "notes": "",
            "download_url": "",
            "sha256": "",
            "can_install": False,
            "cached": True,
            "checking": True,
        }

    if manual and isinstance(cached, dict) and (now - _last_manual_ts) < MANUAL_COOLDOWN_SECONDS:
        return _decorate_result(cached, current_ver, releases_url, dismissed_ver, cached_flag=True)

    with _check_lock:
        if manual:
            _last_manual_ts = time.time()
        sess = session_factory()
        api_url = f"https://api.github.com/repos/{repo_slug[0]}/{repo_slug[1]}/releases/latest"
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": f"Antigravity-ColabHub/{current_ver}",
        }
        result: dict[str, Any]
        try:
            resp = sess.get(api_url, headers=headers, timeout=10)
            if resp.status_code == 404:
                result = {
                    "ok": True,
                    "status": "no-release",
                    "latest_version": current_ver,
                    "release_url": releases_url,
                    "release_title": "",
                    "notes": "",
                    "download_url": "",
                    "sha256": "",
                    "can_install": False,
                }
            elif resp.status_code in (403, 429):
                fallback = _check_via_redirect(sess, repo_slug, current_ver, releases_url)
                if fallback is not None:
                    result = fallback
                else:
                    return {
                        "ok": False,
                        "status": "rate-limited",
                        "current_version": current_ver,
                        "running_version": RUNNING_VERSION,
                        "disk_version": current_ver,
                        "needs_restart": compare_semver(current_ver, RUNNING_VERSION) == 1,
                        "has_update": False,
                        "dismissed": False,
                        "latest_version": None,
                        "release_url": releases_url,
                        "can_install": False,
                        "error": "GitHub API 频率受限，请稍后再试或前往 Releases 页面查看。",
                    }
            elif not resp.ok:
                raise RuntimeError(f"检查更新失败 (HTTP {resp.status_code})")
            else:
                rel = resp.json()
                tag = str(rel.get("tag_name") or "").strip()
                cmp = compare_semver(tag, current_ver)
                if rel.get("draft") or rel.get("prerelease") or cmp is None:
                    result = {
                        "ok": True,
                        "status": "no-release",
                        "latest_version": current_ver,
                        "release_url": releases_url,
                        "release_title": "",
                        "notes": "",
                        "download_url": "",
                        "sha256": "",
                        "can_install": False,
                    }
                else:
                    latest_ver = tag.lstrip("vV")
                    assets = rel.get("assets") if isinstance(rel.get("assets"), list) else []
                    zip_asset = next(
                        (
                            a
                            for a in assets
                            if a.get("name") in ("antigravity-colabhub.zip", "colabhub.zip")
                            and a.get("browser_download_url")
                        ),
                        None,
                    ) or next(
                        (
                            a
                            for a in assets
                            if str(a.get("name") or "").lower().endswith(".zip")
                            and a.get("browser_download_url")
                        ),
                        None,
                    )
                    fallback_tag_zip = f"https://github.com/{repo_slug[0]}/{repo_slug[1]}/archive/refs/tags/{quote(tag)}.zip"
                    dl_url = str((zip_asset or {}).get("browser_download_url") or fallback_tag_zip)
                    sha256 = ""
                    if zip_asset:
                        m_sha = re.match(r"^sha256:([0-9a-f]{64})$", str(zip_asset.get("digest") or ""), flags=re.I)
                        if m_sha:
                            sha256 = m_sha.group(1).lower()
                        else:
                            sums_asset = next(
                                (a for a in assets if str(a.get("name") or "").upper() in ("SHA256SUMS", "SHA256SUMS.TXT")),
                                None,
                            )
                            if sums_asset and is_trusted_url(str(sums_asset.get("browser_download_url") or ""), repo_slug):
                                try:
                                    sums_bytes = _download_with_limit(
                                        sess,
                                        str(sums_asset["browser_download_url"]),
                                        max_bytes=256 * 1024,
                                        repo_slug=repo_slug,
                                    )
                                    sha256 = _parse_sha256sums(
                                        sums_bytes.decode("utf-8", errors="replace"),
                                        str(zip_asset.get("name") or ""),
                                    )
                                except Exception:
                                    pass

                    rel_html = str(rel.get("html_url") or "")
                    if not is_trusted_url(rel_html, repo_slug):
                        rel_html = f"https://github.com/{repo_slug[0]}/{repo_slug[1]}/releases/tag/{quote(tag)}"
                    trusted_dl = is_trusted_url(dl_url, repo_slug)
                    result = {
                        "ok": True,
                        "status": "available" if cmp > 0 else "current",
                        "latest_version": latest_ver,
                        "tag": tag,
                        "release_url": rel_html,
                        "release_title": str(rel.get("name") or f"ColabHub v{latest_ver}"),
                        "notes": str(rel.get("body") or "").strip()[:6000],
                        "download_url": dl_url if (cmp > 0 and trusted_dl) else "",
                        "sha256": sha256,
                        "can_install": bool(cmp > 0 and trusted_dl and bool(sha256)),
                    }
        except Exception as exc:
            fallback = _check_via_redirect(sess, repo_slug, current_ver, releases_url)
            if fallback is not None:
                result = fallback
            else:
                return {
                    "ok": False,
                    "status": "error",
                    "current_version": current_ver,
                    "running_version": RUNNING_VERSION,
                    "disk_version": current_ver,
                    "needs_restart": compare_semver(current_ver, RUNNING_VERSION) == 1,
                    "has_update": False,
                    "dismissed": False,
                    "latest_version": None,
                    "release_url": releases_url,
                    "can_install": False,
                    "error": str(exc),
                }
        finally:
            close_fn = getattr(sess, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

        result["checked_at"] = datetime.now(timezone.utc).isoformat()
        try:
            atomic_write_json(cpath, result)
        except OSError:
            pass
        return _decorate_result(result, current_ver, releases_url, dismissed_ver, cached_flag=False)


def _check_via_redirect(
    sess: Any, repo_slug: tuple[str, str], current_ver: str, releases_url: str
) -> Optional[dict[str, Any]]:
    try:
        latest_url = f"https://github.com/{repo_slug[0]}/{repo_slug[1]}/releases/latest"
        resp = sess.head(latest_url, allow_redirects=False, timeout=8)
        if resp.status_code == 404:
            return {
                "ok": True,
                "status": "no-release",
                "latest_version": current_ver,
                "release_url": releases_url,
                "release_title": "",
                "notes": "",
                "download_url": "",
                "sha256": "",
                "can_install": False,
            }
        loc = resp.headers.get("location") or ""
        if not loc:
            return None
        target = urljoin(latest_url, loc)
        m = re.search(r"/releases/tag/([^/?#]+)$", urlparse(target).path)
        if not m:
            return None
        tag = m.group(1)
        cmp = compare_semver(tag, current_ver)
        if cmp is None:
            return None
        latest_ver = tag.lstrip("vV")
        dl_url = f"https://github.com/{repo_slug[0]}/{repo_slug[1]}/releases/download/{quote(tag)}/antigravity-colabhub.zip"
        sha256 = ""
        if cmp > 0:
            sums_url = f"https://github.com/{repo_slug[0]}/{repo_slug[1]}/releases/download/{quote(tag)}/SHA256SUMS"
            try:
                sums_bytes = _download_with_limit(
                    sess, sums_url, max_bytes=256 * 1024, repo_slug=repo_slug
                )
                sha256 = _parse_sha256sums(
                    sums_bytes.decode("utf-8", errors="replace"),
                    "antigravity-colabhub.zip",
                )
            except Exception:
                sha256 = ""
        return {
            "ok": True,
            "status": "available" if cmp > 0 else "current",
            "latest_version": latest_ver,
            "tag": tag,
            "release_url": target,
            "release_title": f"ColabHub v{latest_ver}",
            "notes": "",
            "download_url": dl_url if cmp > 0 else "",
            "sha256": sha256,
            "can_install": bool(cmp > 0 and sha256),
        }
    except Exception:
        return None


def _decorate_result(
    raw: dict[str, Any],
    current_ver: str,
    releases_url: str,
    dismissed_ver: str,
    *,
    cached_flag: bool,
) -> dict[str, Any]:
    latest = raw.get("latest_version")
    cmp = compare_semver(str(latest), current_ver) if latest else None
    has_update = bool(cmp is not None and cmp > 0)
    needs_restart = bool(compare_semver(current_ver, RUNNING_VERSION) == 1)
    return {
        "ok": bool(raw.get("ok", True)),
        "status": "available" if has_update else raw.get("status", "current"),
        "current_version": current_ver,
        "running_version": RUNNING_VERSION,
        "disk_version": current_ver,
        "needs_restart": needs_restart,
        "latest_version": latest,
        "has_update": has_update,
        "dismissed": bool(has_update and latest and dismissed_ver == str(latest).lstrip("vV")),
        "release_url": raw.get("release_url") or releases_url,
        "release_title": raw.get("release_title") or "",
        "notes": raw.get("notes") or "",
        "download_url": raw.get("download_url") if has_update else "",
        "sha256": raw.get("sha256") or "",
        "can_install": bool(has_update and raw.get("can_install") and bool(raw.get("sha256"))),
        "checked_at": raw.get("checked_at"),
        "repo_url": DEFAULT_REPO_URL,
        "cached": cached_flag,
        "error": raw.get("error"),
    }


def install_update(
    *,
    plugin_root: Path = PLUGIN_ROOT,
    session_factory: Callable[[], Any] = create_proxied_session,
    run_uv_sync: bool = True,
    trigger_reload: bool = True,
) -> dict[str, Any]:
    """Download, verify SHA-256 & domain allowlist, check dirty Git, and apply hot update with rollback."""
    with _install_lock:
        info = check_for_updates(manual=False, plugin_root=plugin_root, session_factory=session_factory)
        if not info.get("ok"):
            return {"ok": False, "error": info.get("error") or "无法获取最新版本信息"}
        if not info.get("has_update"):
            return {"ok": True, "already_current": True, "version": info["current_version"]}

        dl_url = str(info.get("download_url") or "")
        manifest = read_plugin_manifest(plugin_root)
        repo_slug = parse_repo_slug(manifest["repository"]) or ("HyosungSink", "Antigravity-ColabHub")
        if not dl_url or not is_trusted_url(dl_url, repo_slug):
            return {"ok": False, "error": "更新包下载地址未通过白名单域名校验"}

        # Fail closed when release lacks a verified SHA-256 digest
        expected_sha = str(info.get("sha256") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
            return {
                "ok": False,
                "error": "该版本缺少 SHA-256 校验摘要，为确保安全已拒绝自动热更新，请前往 GitHub Releases 手动核验安装。",
            }

        dirty_err = _check_dirty_git(plugin_root)
        if dirty_err:
            return {"ok": False, "error": dirty_err, "dirty_git": True}

        sess = session_factory()
        try:
            archive_bytes = _download_with_limit(
                sess, dl_url, max_bytes=MAX_ZIP_BYTES, repo_slug=repo_slug
            )
            actual_sha = hashlib.sha256(archive_bytes).hexdigest().lower()
            if actual_sha != expected_sha:
                try:
                    update_cache_path().unlink(missing_ok=True)
                except OSError:
                    pass
                return {
                    "ok": False,
                    "error": f"更新包 SHA-256 完整性校验未通过（期望 {expected_sha[:12]}…，实际 {actual_sha[:12]}…）",
                }

            uv_warning = ""
            with tempfile.TemporaryDirectory(prefix="colabhub-upd-") as td:
                td_path = Path(td)
                zip_path = td_path / "release.zip"
                extract_dir = td_path / "extracted"
                backup_dir = td_path / "backup"
                extract_dir.mkdir(parents=True, exist_ok=True)
                backup_dir.mkdir(parents=True, exist_ok=True)
                zip_path.write_bytes(archive_bytes)

                safe_extract_zip(zip_path, extract_dir)
                extracted_root = _find_plugin_root(extract_dir)
                if extracted_root is None:
                    return {"ok": False, "error": "解压后的更新包缺少 plugin.json 或 server 目录"}

                next_manifest = read_plugin_manifest(extracted_root)
                if next_manifest["name"] != manifest["name"]:
                    return {"ok": False, "error": f"插件标识不匹配 ({next_manifest['name']})"}

                prev_pyproject = (
                    (plugin_root / "server" / "pyproject.toml").read_bytes()
                    if (plugin_root / "server" / "pyproject.toml").is_file()
                    else b""
                )
                prev_uvlock = (
                    (plugin_root / "server" / "uv.lock").read_bytes()
                    if (plugin_root / "server" / "uv.lock").is_file()
                    else b""
                )

                preserve_names = frozenset(
                    {
                        ".git",
                        ".venv",
                        "client_secret.json",
                        "node_modules",
                        "__pycache__",
                        ".pytest_cache",
                        ".env",
                        "tests",
                        "screenshots",
                    }
                )
                git_tracked_posix = _list_git_tracked_files(plugin_root)

                def _is_preserved_name(name: str) -> bool:
                    return name in preserve_names or name.startswith(".env.")

                def _has_preserved_part(rel_path: Path) -> bool:
                    return any(_is_preserved_name(part) for part in rel_path.parts)

                def _sync_dir_contents(
                    src_dir: Path, dst_dir: Path, *, rel_prefix: Path = Path(".")
                ) -> None:
                    """Copy src_dir into dst_dir and prune stale files absent from src_dir while preserving user data."""
                    if dst_dir.is_symlink() or (dst_dir.exists() and not dst_dir.is_dir()):
                        dst_dir.unlink()
                    dst_dir.mkdir(parents=True, exist_ok=True)
                    expected_files: set[Path] = set()
                    expected_dirs: set[Path] = set()

                    for dirpath, dirnames, filenames in os.walk(src_dir, followlinks=False):
                        rel_root = Path(dirpath).relative_to(src_dir)
                        kept_dirs: list[str] = []
                        for d in dirnames:
                            if _is_preserved_name(d):
                                continue
                            src_d = Path(dirpath) / d
                            rel_d = rel_root / d
                            target_d = dst_dir / rel_d
                            if src_d.is_symlink():
                                # Symlinked directory (e.g. during rollback of backed-up symlinks)
                                expected_files.add(rel_d)
                                target_d.parent.mkdir(parents=True, exist_ok=True)
                                if target_d.is_symlink():
                                    target_d.unlink()
                                elif target_d.is_dir():
                                    shutil.rmtree(target_d)
                                elif target_d.exists():
                                    target_d.unlink()
                                os.symlink(os.readlink(src_d), target_d)
                                continue
                            kept_dirs.append(d)
                            expected_dirs.add(rel_d)
                            if target_d.is_symlink() or (target_d.exists() and not target_d.is_dir()):
                                target_d.unlink()
                            target_d.mkdir(parents=True, exist_ok=True)
                        dirnames[:] = kept_dirs
                        for fn in filenames:
                            if _is_preserved_name(fn):
                                continue
                            src_f = Path(dirpath) / fn
                            rel_f = rel_root / fn
                            expected_files.add(rel_f)
                            target_f = dst_dir / rel_f
                            target_f.parent.mkdir(parents=True, exist_ok=True)
                            if target_f.is_symlink():
                                target_f.unlink()
                            elif target_f.is_dir():
                                shutil.rmtree(target_f)
                            if src_f.is_symlink():
                                os.symlink(os.readlink(src_f), target_f)
                            else:
                                shutil.copy2(src_f, target_f)

                    for dirpath, dirnames, filenames in os.walk(dst_dir, topdown=False, followlinks=False):
                        rel_root = Path(dirpath).relative_to(dst_dir)
                        if _has_preserved_part(rel_root):
                            continue
                        for fn in filenames:
                            if _is_preserved_name(fn):
                                continue
                            rel_f = rel_root / fn
                            if rel_f not in expected_files:
                                if (
                                    git_tracked_posix
                                    and (rel_prefix / rel_f).as_posix() in git_tracked_posix
                                ):
                                    continue
                                try:
                                    (dst_dir / rel_f).unlink(missing_ok=True)
                                except OSError:
                                    pass
                        for d in dirnames:
                            if _is_preserved_name(d):
                                continue
                            rel_d = rel_root / d
                            if rel_d not in expected_dirs:
                                try:
                                    (dst_dir / rel_d).rmdir()
                                except OSError:
                                    pass

                # Collect sync targets; when release contains only ui/dist, sync ui/dist so ui/src stays intact.
                sync_targets: list[Path] = []
                for item in extracted_root.iterdir():
                    if _is_preserved_name(item.name):
                        continue
                    if (
                        item.is_dir()
                        and item.name == "ui"
                        and (item / "dist").is_dir()
                        and [c.name for c in item.iterdir() if not _is_preserved_name(c.name)] == ["dist"]
                    ):
                        sync_targets.append(Path("ui") / "dist")
                    else:
                        sync_targets.append(Path(item.name))

                backed_up: list[tuple[Path, bool, bool]] = []
                ignore_fn = shutil.ignore_patterns(*preserve_names, ".env.*")
                try:
                    for rel_target in sync_targets:
                        src = extracted_root / rel_target
                        dst = plugin_root / rel_target
                        bak = backup_dir / rel_target
                        if dst.exists() or dst.is_symlink():
                            bak.parent.mkdir(parents=True, exist_ok=True)
                            if dst.is_symlink():
                                os.symlink(os.readlink(dst), bak)
                                backed_up.append((rel_target, True, False))
                            elif dst.is_dir():
                                shutil.copytree(dst, bak, ignore=ignore_fn, symlinks=True)
                                backed_up.append((rel_target, True, True))
                            else:
                                shutil.copy2(dst, bak)
                                backed_up.append((rel_target, True, False))
                        else:
                            backed_up.append((rel_target, False, src.is_dir()))

                        if src.is_dir():
                            if dst.is_symlink() or (dst.exists() and not dst.is_dir()):
                                dst.unlink()
                            _sync_dir_contents(src, dst, rel_prefix=rel_target)
                        else:
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            if dst.is_symlink():
                                dst.unlink()
                            elif dst.is_dir():
                                shutil.rmtree(dst)
                            shutil.copy2(src, dst)

                    next_pyproject = (
                        (plugin_root / "server" / "pyproject.toml").read_bytes()
                        if (plugin_root / "server" / "pyproject.toml").is_file()
                        else b""
                    )
                    next_uvlock = (
                        (plugin_root / "server" / "uv.lock").read_bytes()
                        if (plugin_root / "server" / "uv.lock").is_file()
                        else b""
                    )
                    if run_uv_sync and (next_pyproject != prev_pyproject or next_uvlock != prev_uvlock):
                        uv_bin = shutil.which("uv")
                        if not uv_bin:
                            raise RuntimeError(
                                "依赖文件（pyproject.toml / uv.lock）已更新，但未找到 uv 命令，已自动回滚以防止热重载崩溃"
                            )
                        uv_cmd = (
                            [uv_bin, "--directory", str(plugin_root / "server"), "sync", "--frozen"]
                            if next_uvlock
                            else [uv_bin, "--directory", str(plugin_root / "server"), "sync"]
                        )
                        uv_proc = subprocess.run(
                            uv_cmd,
                            capture_output=True,
                            text=True,
                            timeout=120,
                            check=False,
                        )
                        if uv_proc.returncode != 0:
                            err_detail = (
                                uv_proc.stderr
                                or uv_proc.stdout
                                or f"uv sync exit {uv_proc.returncode}"
                            ).strip()[:260]
                            raise RuntimeError(
                                f"uv sync 依赖同步失败（已自动回滚更新）：{err_detail}"
                            )
                except Exception:
                    # Roll back partial update cleanly, pruning any newly added files too.
                    for rel_target, existed, was_dir in reversed(backed_up):
                        dst = plugin_root / rel_target
                        bak = backup_dir / rel_target
                        try:
                            if not existed:
                                if dst.is_symlink():
                                    dst.unlink(missing_ok=True)
                                elif dst.is_dir():
                                    shutil.rmtree(dst, ignore_errors=True)
                                elif dst.exists():
                                    dst.unlink(missing_ok=True)
                            elif was_dir and bak.is_dir():
                                _sync_dir_contents(bak, dst, rel_prefix=rel_target)
                            elif bak.is_symlink():
                                if dst.is_symlink():
                                    dst.unlink(missing_ok=True)
                                elif dst.is_dir():
                                    shutil.rmtree(dst, ignore_errors=True)
                                elif dst.exists():
                                    dst.unlink(missing_ok=True)
                                dst.parent.mkdir(parents=True, exist_ok=True)
                                os.symlink(os.readlink(bak), dst)
                            elif bak.is_file():
                                if dst.is_symlink():
                                    dst.unlink(missing_ok=True)
                                elif dst.is_dir():
                                    shutil.rmtree(dst, ignore_errors=True)
                                dst.parent.mkdir(parents=True, exist_ok=True)
                                shutil.copy2(bak, dst)
                        except Exception:
                            pass
                    raise

            latest_ver = str(info.get("latest_version") or next_manifest["version"])
            try:
                atomic_write_json(
                    update_cache_path(),
                    {
                        **info,
                        "status": "current",
                        "latest_version": latest_ver,
                        "can_install": False,
                        "checked_at": datetime.now(timezone.utc).isoformat(),
                    },
                )
            except OSError:
                pass

            hot_reloading = False
            if trigger_reload and os.environ.get("COLABHUB_SUPERVISED") == "1":
                try:
                    from daemon import trigger_supervisor_hot_reload

                    trigger_supervisor_hot_reload(reason=f"hot_update_v{latest_ver}")
                    hot_reloading = True
                except Exception as exc:
                    logger.debug("Failed triggering zero-restart supervisor reload: %s", exc)

            msg = (
                f"已成功热更新至 v{latest_ver}，Supervisor 正在零重启无感切换，无需重启 Antigravity。"
                if (hot_reloading or os.environ.get("COLABHUB_SUPERVISED") == "1")
                else f"已成功热更新至 v{latest_ver}，请在插件页重载或重启 Antigravity 使新版本生效。"
            )
            if uv_warning:
                msg += f"（注意：依赖同步出现告警：{uv_warning}）"

            return {
                "ok": True,
                "updated": True,
                "version": latest_ver,
                "sha256_verified": True,
                "needs_restart": not (hot_reloading or os.environ.get("COLABHUB_SUPERVISED") == "1"),
                "hot_reloading": hot_reloading,
                "uv_sync_warning": uv_warning,
                "message": msg,
            }
        except Exception as exc:
            return {"ok": False, "updated": False, "error": f"热更新失败：{exc}"}
        finally:
            close_fn = getattr(sess, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass


def check_and_notify_on_startup() -> None:
    """Background silent update check on MCP server boot."""
    def _worker() -> None:
        try:
            settings = load_settings()
            if not settings.get("auto_check_updates", True):
                return
            info = check_for_updates(manual=False)
            if (
                info.get("has_update")
                and not info.get("dismissed")
                and sys.platform == "darwin"
                and not os.environ.get("PYTEST_CURRENT_TEST")
                and os.environ.get("COLABHUB_DISABLE_NOTIFICATIONS") != "1"
            ):
                ver = info.get("latest_version")
                proc = subprocess.Popen(
                    [
                        "osascript",
                        "-e",
                        f'display notification "ColabHub 新版本 v{ver} 已发布，可在设置面板热更新" with title "Antigravity-ColabHub"',
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                threading.Thread(target=proc.wait, daemon=True).start()
        except Exception:
            pass

    threading.Thread(target=_worker, name="colabhub-update-check", daemon=True).start()
