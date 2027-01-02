"""Remote Colab VM filesystem sync: list, upload files/dirs/bytes, download, and delete."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import shutil
import sys
import tempfile
import uuid
import zipfile
from pathlib import Path
from typing import Any, Optional

from colab_cli.contents import ContentsClient
from colab_cli.utils import get_status_code

from engine_utils import get_endpoint_lock, normalize_remote_path
from proxy_tunnel import sync_process_proxy_env
from secrets_vault import scrub_secrets
from settings import collect_preferences, get_data_dir, load_settings
from updater import safe_extract_zip

logger = logging.getLogger("colabhub.file_transfer")

MAX_DIRECT_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_EDITABLE_TEXT_BYTES = 512 * 1024

_PROTECTED_DELETE_ROOTS = frozenset({
    "content",
    "root",
    "etc",
    "usr",
    "var",
    "tmp",
    "opt",
    "bin",
    "sbin",
    "lib",
    "lib64",
    "home",
    "mnt",
    "proc",
    "sys",
    "dev",
    "boot",
})
_PROTECTED_DRIVE_ROOTS = (
    "content/drive",
    "content/drive/MyDrive",
    "content/drive/My Drive",
    "content/drive/Shared drives",
    "content/drive/Shareddrives",
)


def _is_same_or_ancestor_path(candidate_norm: str, protected_norm: str) -> bool:
    """Return True if candidate_norm equals protected_norm or is an ancestor directory of it."""
    cand = candidate_norm.strip("/")
    prot = protected_norm.strip("/")
    if not cand:
        return True
    return cand == prot or prot.startswith(cand + "/")


def _local_tree_size_bytes(path: Path, cap_bytes: int) -> int:
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", "node_modules", ".venv")]
        for fn in files:
            fp = Path(root) / fn
            if fp.is_symlink() or not fp.is_file():
                continue
            try:
                total += fp.stat().st_size
            except OSError:
                continue
            if total >= cap_bytes:
                return total
    return total


def _decode_contents_payload_bytes(data: dict[str, Any]) -> bytes:
    fmt = str(data.get("format") or "").lower()
    content = data.get("content")
    if fmt == "base64":
        return base64.b64decode(content or "")
    if fmt == "json":
        import json

        return json.dumps(content, indent=2, ensure_ascii=False).encode("utf-8")
    if isinstance(content, str):
        return content.encode("utf-8")
    return b""


class FileTransferMixin:
    """Mixin implementing hybrid Jupyter Contents REST API + ControlMaster rsync file transfers and remote text editing."""

    _ssh_tunnel_mgr: Any = None

    def set_ssh_tunnel_manager(self, mgr: Any) -> None:
        self._ssh_tunnel_mgr = mgr

    def _rsync_threshold_bytes(self) -> int:
        mb = collect_preferences(load_settings()).get("rsync_threshold_mb", 16)
        return max(1, int(mb)) * 1024 * 1024

    def _can_use_rsync(self) -> bool:
        return bool(self._ssh_tunnel_mgr is not None and shutil.which("rsync") and shutil.which("ssh"))

    def _ensure_remote_dir(self, contents: ContentsClient, remote_dir: str) -> None:
        parts = [p for p in remote_dir.strip("/").split("/") if p]
        current = ""
        for part in parts:
            current = f"{current}/{part}" if current else part
            try:
                contents._request("GET", current, params={"content": "0"})
            except FileNotFoundError:
                contents._request("PUT", current, json_data={"type": "directory"})
            except Exception:
                try:
                    contents._request("PUT", current, json_data={"type": "directory"})
                except Exception:
                    pass

    def list_files(
        self, path: str = "/content", session: str = "", account: str = ""
    ) -> dict[str, Any]:
        """List files or inspect a remote path on the Colab VM."""
        s, _ = self.resolve_or_create_session(session=session, auto_create=False, account=account)  # type: ignore[attr-defined]
        s = self._refresh_session_token_if_needed(s, account=account)  # type: ignore[attr-defined]
        remote_norm = normalize_remote_path(path)
        sync_process_proxy_env()
        contents = ContentsClient(s)
        data = contents.list_dir(remote_norm)

        entries: list[dict[str, Any]] = []
        if data.get("type") == "directory":
            for item in sorted(
                data.get("content") or [],
                key=lambda x: (x.get("type") != "directory", x.get("name", "")),
            ):
                entries.append(
                    {
                        "name": item.get("name"),
                        "path": "/" + (item.get("path") or "").lstrip("/"),
                        "type": item.get("type"),
                        "size": item.get("size"),
                        "last_modified": item.get("last_modified"),
                    }
                )
        else:
            entries.append(
                {
                    "name": data.get("name"),
                    "path": "/" + (data.get("path") or remote_norm).lstrip("/"),
                    "type": data.get("type"),
                    "size": data.get("size"),
                    "last_modified": data.get("last_modified"),
                }
            )

        return {
            "ok": True,
            "session": s.name,
            "endpoint": s.endpoint,
            "path": "/" + remote_norm,
            "type": data.get("type"),
            "entries": entries,
        }

    def upload_file(
        self,
        local_path: str,
        remote_path: str = "",
        session: str = "",
        accelerator: str = "",
        high_mem: bool = False,
        auto_create: bool = True,
        account: str = "",
        use_rsync: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Upload a local file OR entire local directory to the Colab VM (auto-uses ControlMaster rsync for large transfers)."""
        lp = Path(local_path).expanduser().resolve()
        if not lp.exists():
            raise FileNotFoundError(f"本地路径不存在：{local_path}")

        s, was_created = self.resolve_or_create_session(  # type: ignore[attr-defined]
            session=session,
            accelerator=accelerator,
            high_mem=high_mem,
            auto_create=auto_create,
            account=account,
        )
        s = self._refresh_session_token_if_needed(s, account=account)  # type: ignore[attr-defined]
        sync_process_proxy_env()
        contents = ContentsClient(s)

        threshold = self._rsync_threshold_bytes()
        est_size = _local_tree_size_bytes(lp, threshold + 1)
        want_rsync = (
            (use_rsync is True)
            or (use_rsync is None and est_size >= threshold and self._can_use_rsync())
        )

        if lp.is_file():
            target_remote = (
                normalize_remote_path(remote_path)
                if remote_path
                else f"content/{lp.name}"
            )
            if not target_remote:
                raise ValueError("目标远端文件路径不能为根目录 '/'")
            # If target_remote points to an existing remote directory (or ends with '/'), place file inside it.
            if (remote_path or "").strip().endswith("/"):
                target_remote = f"{target_remote.rstrip('/')}/{lp.name}"
            else:
                try:
                    existing_meta = contents._request(
                        "GET", target_remote, params={"content": "0"}
                    )
                    if isinstance(existing_meta, dict) and existing_meta.get("type") == "directory":
                        target_remote = f"{target_remote.rstrip('/')}/{lp.name}"
                except Exception:
                    pass

            if want_rsync and self._ssh_tunnel_mgr is not None:
                try:
                    rs_res = self._ssh_tunnel_mgr.rsync_transfer(
                        s,
                        direction="upload",
                        local_path=lp,
                        remote_abs_path="/" + target_remote,
                        is_dir=False,
                        account=account,
                    )
                    return {
                        "ok": True,
                        "kind": "file",
                        "transport": "rsync",
                        "elapsed_seconds": rs_res.get("elapsed_seconds"),
                        "local_path": str(lp),
                        "remote_path": "/" + target_remote,
                        "size_bytes": lp.stat().st_size,
                        "session": s.name,
                        "endpoint": s.endpoint,
                        "auto_created": was_created,
                    }
                except Exception as exc:
                    if use_rsync is True:
                        raise
                    logger.warning("rsync upload fallback to Contents API: %s", exc)

            parent = "/".join(target_remote.split("/")[:-1])
            if parent and parent != "content":
                self._ensure_remote_dir(contents, parent)
            contents.upload(str(lp), target_remote)
            return {
                "ok": True,
                "kind": "file",
                "transport": "contents_api",
                "local_path": str(lp),
                "remote_path": "/" + target_remote,
                "size_bytes": lp.stat().st_size,
                "session": s.name,
                "endpoint": s.endpoint,
                "auto_created": was_created,
            }

        target_dir = (
            normalize_remote_path(remote_path)
            if remote_path
            else f"content/{lp.name}"
        )
        if not target_dir:
            raise ValueError("目标远端目录不能为根目录 '/'")

        if want_rsync and self._ssh_tunnel_mgr is not None:
            try:
                rs_res = self._ssh_tunnel_mgr.rsync_transfer(
                    s,
                    direction="upload",
                    local_path=lp,
                    remote_abs_path="/" + target_dir,
                    is_dir=True,
                    account=account,
                )
                return {
                    "ok": True,
                    "kind": "directory",
                    "transport": "rsync",
                    "elapsed_seconds": rs_res.get("elapsed_seconds"),
                    "local_path": str(lp),
                    "remote_path": "/" + target_dir,
                    "session": s.name,
                    "endpoint": s.endpoint,
                    "auto_created": was_created,
                }
            except Exception as exc:
                if use_rsync is True:
                    raise
                logger.warning("rsync dir upload fallback to Contents API: %s", exc)

        tmp_zip_name = f".colab_upload_{uuid.uuid4().hex[:8]}.zip"
        remote_zip = f"content/{tmp_zip_name}"
        file_count = 0

        with tempfile.TemporaryDirectory() as td:
            local_zip = Path(td) / tmp_zip_name
            with zipfile.ZipFile(local_zip, "w", zipfile.ZIP_DEFLATED) as zf:
                for root, dirs, files in os.walk(lp):
                    dirs[:] = [
                        d
                        for d in dirs
                        if d not in (".git", "__pycache__", "node_modules", ".venv")
                    ]
                    for fname in files:
                        fpath = Path(root) / fname
                        if fpath.is_symlink() or not fpath.is_file():
                            continue
                        arcname = fpath.relative_to(lp).as_posix()
                        zf.write(fpath, arcname)
                        file_count += 1
            contents.upload(str(local_zip), remote_zip)

        target_abs = "/" + target_dir
        archive_abs = "/" + remote_zip
        extract_code = (
            "import os, zipfile\n"
            f"target = {target_abs!r}\n"
            f"archive = {archive_abs!r}\n"
            "os.makedirs(target, exist_ok=True)\n"
            "try:\n"
            "    with zipfile.ZipFile(archive, 'r') as zf:\n"
            "        zf.extractall(target)\n"
            "finally:\n"
            "    if os.path.exists(archive):\n"
            "        os.remove(archive)\n"
            "print(f'Extracted to {target}')\n"
        )
        try:
            exec_res = self.run_code(  # type: ignore[attr-defined]
                code=extract_code,
                session=s.name,
                auto_create=False,
                timeout=180.0,
                account=account,
            )
            if not exec_res["ok"]:
                raise RuntimeError(f"远程解压目录失败：{exec_res.get('errors')}")
        finally:
            try:
                contents.rm(remote_zip)
            except Exception:
                pass

        return {
            "ok": True,
            "kind": "directory",
            "local_path": str(lp),
            "remote_path": "/" + target_dir,
            "file_count": file_count,
            "session": s.name,
            "endpoint": s.endpoint,
            "auto_created": was_created,
        }

    def upload_bytes(
        self,
        filename: str,
        content_bytes: bytes,
        remote_dir: str = "/content",
        session: str = "",
        account: str = "",
    ) -> dict[str, Any]:
        """Upload raw file bytes directly to a remote directory on an active Colab VM."""
        safe_name = Path(filename or "").name.strip()
        if not safe_name or safe_name in (".", ".."):
            raise ValueError("无效的文件名")
        if len(content_bytes) > MAX_DIRECT_UPLOAD_BYTES:
            raise ValueError("浏览器直传限制 20 MB 以内；更大文件请使用「按本机路径上传」")

        s, _ = self.resolve_or_create_session(session=session, auto_create=False, account=account)  # type: ignore[attr-defined]
        s = self._refresh_session_token_if_needed(s, account=account)  # type: ignore[attr-defined]
        sync_process_proxy_env()
        contents = ContentsClient(s)

        base_dir = normalize_remote_path(remote_dir or "/content").rstrip("/")
        target_remote = f"{base_dir}/{safe_name}" if base_dir else safe_name
        if base_dir and base_dir != "content":
            self._ensure_remote_dir(contents, base_dir)

        payload = {
            "name": safe_name,
            "path": target_remote,
            "type": "file",
            "format": "base64",
            "content": base64.b64encode(content_bytes).decode("ascii"),
        }
        contents._request("PUT", target_remote, json_data=payload)
        return {
            "ok": True,
            "kind": "file",
            "filename": safe_name,
            "remote_path": "/" + target_remote,
            "size_bytes": len(content_bytes),
            "session": s.name,
            "endpoint": s.endpoint,
        }

    def download_file(
        self,
        remote_path: str,
        local_path: str = "",
        session: str = "",
        account: str = "",
        use_rsync: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Download a remote file or directory from the Colab VM (auto-uses ControlMaster rsync for large files/dirs)."""
        remote_norm = normalize_remote_path(remote_path)
        if not remote_norm or remote_norm == "/":
            raise ValueError("禁止打包下载整个根文件系统 '/'，请指定具体子目录（如 /content/outputs）")
        s, _ = self.resolve_or_create_session(session=session, auto_create=False, account=account)  # type: ignore[attr-defined]
        s = self._refresh_session_token_if_needed(s, account=account)  # type: ignore[attr-defined]
        remote_name = Path(remote_norm).name or "download"
        if not (local_path or "").strip():
            dl_dir = Path.home() / "Downloads"
            if not dl_dir.exists():
                dl_dir = Path.home()
            lp = (dl_dir / remote_name).resolve()
        else:
            lp = Path(local_path).expanduser().resolve()
            if lp.exists() and lp.is_dir():
                lp = (lp / remote_name).resolve()
        sync_process_proxy_env()
        contents = ContentsClient(s)

        meta = contents._request("GET", remote_norm, params={"content": "0"})
        threshold = self._rsync_threshold_bytes()
        remote_size = int(meta.get("size") or 0) if isinstance(meta.get("size"), (int, float)) else 0
        is_dir = meta.get("type") == "directory"
        want_rsync = (
            (use_rsync is True)
            or (
                use_rsync is None
                and self._can_use_rsync()
                and (is_dir or remote_size >= threshold)
            )
        )

        if want_rsync and self._ssh_tunnel_mgr is not None:
            try:
                rs_res = self._ssh_tunnel_mgr.rsync_transfer(
                    s,
                    direction="download",
                    local_path=lp,
                    remote_abs_path="/" + remote_norm,
                    is_dir=is_dir,
                    account=account,
                )
                return {
                    "ok": True,
                    "kind": "directory" if is_dir else "file",
                    "transport": "rsync",
                    "elapsed_seconds": rs_res.get("elapsed_seconds"),
                    "remote_path": "/" + remote_norm,
                    "local_path": str(lp),
                    "size_bytes": lp.stat().st_size if (not is_dir and lp.exists()) else remote_size,
                    "session": s.name,
                    "endpoint": s.endpoint,
                }
            except Exception as exc:
                if use_rsync is True:
                    raise
                logger.warning("rsync download fallback to Contents API: %s", exc)

        if not is_dir:
            lp.parent.mkdir(parents=True, exist_ok=True)
            contents.download(remote_norm, str(lp))
            return {
                "ok": True,
                "kind": "file",
                "transport": "contents_api",
                "remote_path": "/" + remote_norm,
                "local_path": str(lp),
                "size_bytes": lp.stat().st_size,
                "session": s.name,
                "endpoint": s.endpoint,
            }

        tmp_zip_name = f".colab_download_{uuid.uuid4().hex[:8]}.zip"
        remote_zip = f"content/{tmp_zip_name}"
        src_abs = "/" + remote_norm
        archive_abs = "/" + remote_zip
        zip_code = (
            "import os, zipfile\n"
            f"src = {src_abs!r}\n"
            f"archive = {archive_abs!r}\n"
            "archive_abs = os.path.abspath(archive)\n"
            "with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as zf:\n"
            "    for root, _, files in os.walk(src):\n"
            "        for fname in files:\n"
            "            full = os.path.join(root, fname)\n"
            "            if os.path.abspath(full) == archive_abs:\n"
            "                continue\n"
            "            if os.path.islink(full) or not os.path.isfile(full):\n"
            "                continue\n"
            "            zf.write(full, os.path.relpath(full, src))\n"
            "print('Zipped')\n"
        )
        try:
            exec_res = self.run_code(  # type: ignore[attr-defined]
                code=zip_code,
                session=s.name,
                auto_create=False,
                timeout=180.0,
                account=account,
                force=True,
            )
            if not exec_res["ok"]:
                raise RuntimeError(f"远程打包目录失败：{exec_res.get('errors')}")

            with tempfile.TemporaryDirectory() as td:
                local_zip = Path(td) / tmp_zip_name
                contents.download(remote_zip, str(local_zip))
                lp.mkdir(parents=True, exist_ok=True)
                safe_extract_zip(
                    local_zip,
                    lp,
                    max_bytes=4 * 1024 * 1024 * 1024,
                    max_entries=200_000,
                )
        finally:
            try:
                contents.rm(remote_zip)
            except Exception:
                pass

        return {
            "ok": True,
            "kind": "directory",
            "remote_path": "/" + remote_norm,
            "local_path": str(lp),
            "session": s.name,
            "endpoint": s.endpoint,
        }

    def read_remote_text_file(
        self,
        remote_path: str,
        *,
        session: str = "",
        account: str = "",
        max_bytes: int = MAX_EDITABLE_TEXT_BYTES,
        redact_secrets: bool = False,
    ) -> dict[str, Any]:
        """Read a small remote text file (e.g. .py/.yaml/.json/.log) with SHA-256 fingerprint for optimistic editing."""
        remote_norm = normalize_remote_path(remote_path)
        if not remote_norm or remote_norm == "/":
            raise ValueError("请指定具体的远端文件路径")
        s, _ = self.resolve_or_create_session(session=session, auto_create=False, account=account)  # type: ignore[attr-defined]
        s = self._refresh_session_token_if_needed(s, account=account)  # type: ignore[attr-defined]
        sync_process_proxy_env()
        contents = ContentsClient(s)

        meta = contents._request("GET", remote_norm, params={"content": "0"})
        if isinstance(meta, dict) and meta.get("type") == "directory":
            raise ValueError(f"/{remote_norm} 是目录，无法作为文本文件打开")
        size_est = int(meta.get("size") or 0) if isinstance(meta, dict) and isinstance(meta.get("size"), (int, float)) else 0
        limit = max(4096, min(int(max_bytes), 2 * 1024 * 1024))
        if size_est > limit:
            raise ValueError(
                f"文件过大 ({size_est / 1024:.1f} KB > 限制 {limit / 1024:.0f} KB)，请下载后在本地查看或编辑"
            )

        data = contents._request(
            "GET",
            remote_norm,
            params={"content": "1", "type": "file", "format": "base64"},
        )
        raw_bytes = _decode_contents_payload_bytes(data if isinstance(data, dict) else {})
        if len(raw_bytes) > limit:
            raise ValueError(
                f"文件过大 ({len(raw_bytes) / 1024:.1f} KB > 限制 {limit / 1024:.0f} KB)，请下载后在本地查看"
            )
        if b"\x00" in raw_bytes[:8192]:
            raise ValueError("检测到二进制内容（包含 NUL 字节），不支持在线文本查看/编辑")
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"文件不是有效的 UTF-8 文本：{exc}") from exc

        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        returned_text = scrub_secrets(text) if redact_secrets else text
        return {
            "ok": True,
            "remote_path": "/" + remote_norm,
            "name": Path(remote_norm).name,
            "content": returned_text,
            "redacted": bool(redact_secrets and returned_text != text),
            "sha256": sha256,
            "size_bytes": len(raw_bytes),
            "last_modified": (data.get("last_modified") if isinstance(data, dict) else None),
            "session": s.name,
            "endpoint": s.endpoint,
        }

    def write_remote_text_file(
        self,
        remote_path: str,
        content: str,
        *,
        expected_sha256: str = "",
        force: bool = False,
        session: str = "",
        account: str = "",
    ) -> dict[str, Any]:
        """Write UTF-8 text to a remote file with optional SHA-256 optimistic-lock conflict guard."""
        remote_norm = normalize_remote_path(remote_path)
        if not remote_norm or remote_norm == "/":
            raise ValueError("请指定具体的远端文件路径")
        text_new = content if isinstance(content, str) else str(content)
        raw_new = text_new.encode("utf-8")
        if len(raw_new) > 2 * 1024 * 1024:
            raise ValueError("在线编辑写入限制 2 MB 以内，更大文件请使用上传功能")

        s, _ = self.resolve_or_create_session(session=session, auto_create=False, account=account)  # type: ignore[attr-defined]
        s = self._refresh_session_token_if_needed(s, account=account)  # type: ignore[attr-defined]
        sync_process_proxy_env()
        contents = ContentsClient(s)

        exp = (expected_sha256 or "").strip().lower()
        need_redaction_check = (not force) and ("***[REDACTED:" in text_new)

        with get_endpoint_lock(s.endpoint):
            cur_bytes: Optional[bytes] = None
            cur_fetched = False

            if (exp and not force) or need_redaction_check:
                try:
                    cur_data = contents._request(
                        "GET",
                        remote_norm,
                        params={"content": "1", "type": "file", "format": "base64"},
                    )
                    cur_bytes = _decode_contents_payload_bytes(
                        cur_data if isinstance(cur_data, dict) else {}
                    )
                    cur_fetched = True
                except FileNotFoundError:
                    cur_bytes = None
                    cur_fetched = True
                except Exception as exc:
                    if get_status_code(exc) == 404:
                        cur_bytes = None
                        cur_fetched = True
                    else:
                        raise

            if exp and not force:
                if cur_bytes is None:
                    return {
                        "ok": False,
                        "conflict": True,
                        "deleted": True,
                        "remote_path": "/" + remote_norm,
                        "expected_sha256": exp,
                        "remote_sha256": "",
                        "remote_size_bytes": 0,
                        "error": "保存被拦截：远端文件已被删除。如需重新创建请点击「强制覆盖保存」。",
                    }
                cur_sha = hashlib.sha256(cur_bytes).hexdigest()
                if cur_sha != exp:
                    return {
                        "ok": False,
                        "conflict": True,
                        "remote_path": "/" + remote_norm,
                        "expected_sha256": exp,
                        "remote_sha256": cur_sha,
                        "remote_size_bytes": len(cur_bytes),
                        "error": "保存被拦截：远端文件在此期间已被修改（SHA-256 冲突）。请重新加载最新内容，或点击「强制覆盖保存」。",
                    }

            if need_redaction_check:
                existing_has_marker = bool(
                    cur_fetched and cur_bytes is not None and b"***[REDACTED:" in cur_bytes
                )
                if not existing_has_marker:
                    raise ValueError(
                        "检测到待保存内容包含脱敏占位符 ***[REDACTED:...]***，已拦截保存以防覆盖远端真实密钥；如确认文件本身包含此文本请使用强制覆盖。"
                    )

            parent = "/".join(remote_norm.split("/")[:-1])
            if parent and parent != "content":
                self._ensure_remote_dir(contents, parent)

            payload = {
                "name": Path(remote_norm).name,
                "path": remote_norm,
                "type": "file",
                "format": "base64",
                "content": base64.b64encode(raw_new).decode("ascii"),
            }
            contents._request("PUT", remote_norm, json_data=payload)

        new_sha = hashlib.sha256(raw_new).hexdigest()
        return {
            "ok": True,
            "conflict": False,
            "remote_path": "/" + remote_norm,
            "sha256": new_sha,
            "size_bytes": len(raw_new),
            "session": s.name,
            "endpoint": s.endpoint,
        }

    def _lookup_tracked_drive_mountpoint(self, endpoint: str) -> Optional[str]:
        ep = (endpoint or "").strip()
        if not ep:
            return None
        for attr in ("_drive_mount_mgr", "_drive_mount_manager"):
            mgr = getattr(self, attr, None)
            if mgr is not None and hasattr(mgr, "get_mounted_path"):
                try:
                    mp = mgr.get_mounted_path(ep)
                    if isinstance(mp, str) and mp.strip():
                        return mp.strip()
                except Exception:
                    pass
        for mod_name in ("server", "__main__"):
            mod = sys.modules.get(mod_name)
            mgr = getattr(mod, "drive_mount_manager", None) if mod is not None else None
            if mgr is not None and hasattr(mgr, "get_mounted_path"):
                try:
                    mp = mgr.get_mounted_path(ep)
                    if isinstance(mp, str) and mp.strip():
                        return mp.strip()
                except Exception:
                    pass
        try:
            data_dir_fn = getattr(self, "_get_data_dir", None)
            base_dir = data_dir_fn() if callable(data_dir_fn) else get_data_dir()
            state_path = Path(base_dir) / "drive_mounts.json"
            if state_path.is_file():
                raw = json.loads(state_path.read_text(encoding="utf-8"))
                mounts = raw.get("mounts") if isinstance(raw, dict) else None
                rec = mounts.get(ep) if isinstance(mounts, dict) else None
                if isinstance(rec, dict) and isinstance(rec.get("mount_path"), str) and rec["mount_path"].strip():
                    return rec["mount_path"].strip()
        except Exception:
            pass
        return None

    def delete_file(
        self, remote_path: str, session: str = "", account: str = ""
    ) -> dict[str, Any]:
        """Delete a file on the Colab VM."""
        raw_clean = (remote_path or "").strip()
        remote_norm = normalize_remote_path(remote_path)
        if not raw_clean or raw_clean == "/" or not remote_norm or remote_norm == "/":
            raise ValueError(
                "安全拦截：禁止删除根目录 '/' 或空路径，请指定具体文件或子目录路径"
            )
        if remote_norm in _PROTECTED_DELETE_ROOTS:
            raise ValueError(
                f"安全拦截：禁止删除受保护的系统或工作区顶层目录 '/{remote_norm}'，请指定其下的具体文件或子目录"
            )
        for prot_drive in _PROTECTED_DRIVE_ROOTS:
            if _is_same_or_ancestor_path(remote_norm, prot_drive):
                raise ValueError(
                    f"安全拦截：禁止删除 Google Drive 挂载路径或其祖先目录 '/{remote_norm}'，以防误删云盘数据"
                )

        s, _ = self.resolve_or_create_session(session=session, auto_create=False, account=account)  # type: ignore[attr-defined]
        tracked_mp = self._lookup_tracked_drive_mountpoint(s.endpoint)
        if tracked_mp:
            tracked_norm = normalize_remote_path(tracked_mp)
            if tracked_norm:
                for prot_tracked in (
                    tracked_norm,
                    f"{tracked_norm}/MyDrive",
                    f"{tracked_norm}/My Drive",
                    f"{tracked_norm}/Shared drives",
                    f"{tracked_norm}/Shareddrives",
                ):
                    if _is_same_or_ancestor_path(remote_norm, prot_tracked):
                        raise ValueError(
                            f"安全拦截：禁止删除当前实例 Google Drive 挂载点 ({tracked_mp}) 或其祖先目录 '/{remote_norm}'，以防误删云盘数据"
                        )

        s = self._refresh_session_token_if_needed(s, account=account)  # type: ignore[attr-defined]
        sync_process_proxy_env()
        contents = ContentsClient(s)
        contents.rm(remote_norm)
        return {
            "ok": True,
            "remote_path": "/" + remote_norm,
            "session": s.name,
            "endpoint": s.endpoint,
        }
