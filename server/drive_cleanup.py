"""Safe blank Colab notebook scanner & trasher via Google Drive API v3.

Reuses ColabHub's one-time Zero-Browser DriveFS OAuth credentials stored in macOS Keychain
(`drive_creds.py`) and routes all HTTP requests through ColabHub's no-TUN proxy engine.

Safety invariants:
1. Only scans personal `My Drive/Colab Notebooks/` (`'root' in parents`, `trashed = false`,
   non-folder, non-shortcut, `ownedByMe = true`, `canTrash = true`).
2. Only considers filenames strictly matching `^Untitled(?:\\d+)?(?:\\s*\\(\\d+\\))?\\.ipynb$`.
3. Downloads and strictly parses every candidate `.ipynb` JSON before classifying it as blank:
   - File size must be <= 256 KB.
   - Valid UTF-8 JSON dict with a `cells` list.
   - Either 0 cells, or EVERY cell has whitespace-only/empty `source`, no `outputs`, and no
     `attachments`. Any code, comment, markdown text, output, or attachment causes an immediate skip.
4. Defaults to `dry_run=True` (GET-only preview).
5. When `dry_run=False`, re-verifies folder membership, filename, and live `.ipynb` content
   immediately before trashing (TOCTOU guard) and ONLY issues `PATCH {"trashed": true}` —
   NEVER permanent `DELETE`.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
import re
import threading
from typing import Any, Callable, Optional
from urllib.parse import quote

from auth_adapter import create_proxied_session
from drive_creds import (
    DRIVE_SCOPE_CORE,
    mint_drive_access_token,
    resolve_effective_drive_target,
)

logger = logging.getLogger("colabhub.drive-cleanup")

DRIVE_FILES_API_URL = "https://www.googleapis.com/drive/v3/files"
COLAB_NOTEBOOKS_FOLDER_NAME = "Colab Notebooks"
FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
SHORTCUT_MIME_TYPE = "application/vnd.google-apps.shortcut"

# Matches Untitled.ipynb, Untitled0.ipynb, Untitled9.ipynb, Untitled0 (1).ipynb
BLANK_NOTEBOOK_NAME_RE = re.compile(r"^Untitled(?:\d+)?(?:\s*\(\d+\))?\.ipynb$")

# A genuinely blank .ipynb is typically ~300 B - 2 KB; never download huge files.
MAX_BLANK_NOTEBOOK_BYTES = 256 * 1024
DEFAULT_MAX_SCAN = 200
MAX_SCAN_LIMIT = 500
REQUEST_TIMEOUT_SEC = 20

SKIP_REASON_LABELS: dict[str, str] = {
    "has_cell_content": "包含代码或文本内容",
    "has_outputs": "包含单元格输出",
    "has_attachments": "包含附件",
    "file_too_large": "文件体积超过空白本上限 (>256 KB)",
    "invalid_ipynb_json": "非标准 .ipynb JSON 格式",
    "invalid_encoding": "非 UTF-8 编码",
    "missing_cells_field": "缺少 cells 字段",
    "invalid_cell_structure": "单元格结构异常",
    "invalid_cell_source": "单元格内容格式异常",
    "cannot_trash": "当前账号无权移入回收站",
    "not_owned_by_me": "非本人所有文件（已保护跳过）",
    "not_found_or_out_of_scope": "不在 My Drive/Colab Notebooks/ 中或已移除",
    "download_failed": "读取内容失败（保守跳过）",
}


def is_untitled_notebook_name(name: str) -> bool:
    """Return True strictly for Colab default Untitled*.ipynb names."""
    return bool(BLANK_NOTEBOOK_NAME_RE.match((name or "").strip()))


def inspect_ipynb_blank_content(raw_bytes: bytes) -> tuple[bool, str, int]:
    """Strictly verify whether raw `.ipynb` bytes represent a completely blank notebook.

    Returns `(is_blank, reason_code, cell_count)`.
    A notebook is blank ONLY if:
    - Size <= MAX_BLANK_NOTEBOOK_BYTES and valid UTF-8 JSON object;
    - Contains a `cells` list;
    - Either `len(cells) == 0`, OR every cell has empty/whitespace-only `source`,
      empty `outputs`, and empty `attachments`.
    """
    if not isinstance(raw_bytes, (bytes, bytearray)):
        return False, "invalid_encoding", 0
    if len(raw_bytes) > MAX_BLANK_NOTEBOOK_BYTES:
        return False, "file_too_large", 0
    try:
        text = bytes(raw_bytes).decode("utf-8-sig")
    except UnicodeDecodeError:
        return False, "invalid_encoding", 0

    if not text.strip():
        return False, "invalid_ipynb_json", 0

    try:
        data = json.loads(text)
    except Exception:
        return False, "invalid_ipynb_json", 0

    if not isinstance(data, dict):
        return False, "invalid_ipynb_json", 0

    cells = data.get("cells")
    if not isinstance(cells, list):
        return False, "missing_cells_field", 0

    cell_count = len(cells)
    if cell_count == 0:
        return True, "empty_notebook", 0

    for cell in cells:
        if not isinstance(cell, dict):
            return False, "invalid_cell_structure", cell_count

        source = cell.get("source")
        if source is None:
            source_text = ""
        elif isinstance(source, str):
            source_text = source
        elif isinstance(source, list):
            if not all(isinstance(part, str) for part in source):
                return False, "invalid_cell_source", cell_count
            source_text = "".join(source)
        else:
            return False, "invalid_cell_source", cell_count

        if source_text.strip():
            return False, "has_cell_content", cell_count

        outputs = cell.get("outputs")
        if outputs:
            return False, "has_outputs", cell_count

        attachments = cell.get("attachments")
        if attachments:
            return False, "has_attachments", cell_count

    return True, "empty_cells_only", cell_count


def _escape_drive_query_literal(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _extract_google_api_error(resp: Any) -> str:
    status = getattr(resp, "status_code", "?")
    try:
        payload = resp.json()
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message") or "").strip()
                if msg:
                    return f"HTTP {status}: {msg}"
            elif isinstance(err, str) and err.strip():
                return f"HTTP {status}: {err.strip()}"
    except Exception:
        pass
    body = str(getattr(resp, "text", "") or "").strip()
    if body:
        return f"HTTP {status}: {body[:200]}"
    return f"HTTP {status}"


class _DriveApiClient:
    """Thread-safe Google Drive API v3 client with automatic 401 token refresh (GET & PATCH only)."""

    def __init__(
        self,
        drive_account: str,
        *,
        token_minter: Callable[..., dict[str, Any]] = mint_drive_access_token,
        session_factory: Callable[[], Any] = create_proxied_session,
    ) -> None:
        self._drive_account = drive_account
        self._token_minter = token_minter
        self._session_factory = session_factory
        self._token_lock = threading.Lock()
        self._token_info: dict[str, Any] = self._mint_initial()

    def _mint_initial(self) -> dict[str, Any]:
        info = self._token_minter(self._drive_account, force_refresh=False)
        scopes = info.get("scopes") or []
        if scopes and DRIVE_SCOPE_CORE not in scopes:
            raise RuntimeError(
                f"账号 {self._drive_account} 的 DriveFS 凭据缺少完整 Google Drive 权限（auth/drive），"
                "请在 ColabHub 面板「账号管理」中重新授权零浏览器 Drive"
            )
        return info

    @property
    def email(self) -> str:
        return str(self._token_info.get("email") or self._drive_account)

    def _get_token(self) -> str:
        with self._token_lock:
            return str(self._token_info.get("access_token") or "")

    def _refresh_token(self, failed_token: str) -> str:
        with self._token_lock:
            current = str(self._token_info.get("access_token") or "")
            if current and current != failed_token:
                return current
            self._token_info = self._token_minter(self._drive_account, force_refresh=True)
            return str(self._token_info.get("access_token") or "")

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
        timeout: int = REQUEST_TIMEOUT_SEC,
    ) -> Any:
        upper = method.upper()
        if upper not in ("GET", "PATCH"):
            raise ValueError(f"Drive cleanup client only permits GET and PATCH, refused: {upper}")

        token = self._get_token()
        for attempt in range(2):
            sess = self._session_factory()
            try:
                headers = {"Authorization": f"Bearer {token}"}
                if upper == "GET":
                    resp = sess.get(url, headers=headers, params=params, timeout=timeout)
                else:
                    resp = sess.patch(
                        url,
                        headers=headers,
                        params=params,
                        json=json_body,
                        timeout=timeout,
                    )
            finally:
                try:
                    sess.close()
                except Exception:
                    pass

            if resp.status_code == 401 and attempt == 0:
                token = self._refresh_token(token)
                continue
            return resp
        return resp  # pragma: no cover

    def list_colab_notebook_folders(self) -> list[dict[str, Any]]:
        escaped_name = _escape_drive_query_literal(COLAB_NOTEBOOKS_FOLDER_NAME)
        query = (
            f"name = '{escaped_name}' "
            f"and mimeType = '{FOLDER_MIME_TYPE}' "
            "and 'root' in parents "
            "and trashed = false"
        )
        folders: list[dict[str, Any]] = []
        page_token: Optional[str] = None
        for _ in range(5):
            params: dict[str, Any] = {
                "q": query,
                "fields": "nextPageToken, files(id, name, modifiedTime)",
                "pageSize": 50,
                "spaces": "drive",
                "includeItemsFromAllDrives": "false",
                "supportsAllDrives": "false",
            }
            if page_token:
                params["pageToken"] = page_token
            resp = self.request("GET", DRIVE_FILES_API_URL, params=params)
            if resp.status_code >= 400:
                raise RuntimeError(
                    f"查询 My Drive/Colab Notebooks 目录失败：{_extract_google_api_error(resp)}"
                )
            data = resp.json() if hasattr(resp, "json") else {}
            for item in data.get("files") or []:
                if isinstance(item, dict) and item.get("id"):
                    folders.append(item)
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        return folders

    def list_untitled_candidates(
        self, folder_ids: list[str], *, max_scan: int
    ) -> tuple[list[dict[str, Any]], bool]:
        candidates: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        truncated = False

        for folder_idx, folder_id in enumerate(folder_ids):
            escaped_fid = _escape_drive_query_literal(folder_id)
            query = (
                f"'{escaped_fid}' in parents "
                "and trashed = false "
                "and name contains 'Untitled' "
                f"and mimeType != '{FOLDER_MIME_TYPE}' "
                f"and mimeType != '{SHORTCUT_MIME_TYPE}'"
            )
            page_token: Optional[str] = None
            while len(candidates) < max_scan:
                page_size = min(100, max(10, max_scan - len(candidates)))
                params: dict[str, Any] = {
                    "q": query,
                    "fields": (
                        "nextPageToken, "
                        "files(id, name, mimeType, size, modifiedTime, trashed, "
                        "ownedByMe, webViewLink, capabilities(canTrash))"
                    ),
                    "orderBy": "modifiedTime desc",
                    "pageSize": page_size,
                    "spaces": "drive",
                    "includeItemsFromAllDrives": "false",
                    "supportsAllDrives": "false",
                }
                if page_token:
                    params["pageToken"] = page_token
                resp = self.request("GET", DRIVE_FILES_API_URL, params=params)
                if resp.status_code >= 400:
                    raise RuntimeError(
                        f"扫描 Colab Notebooks 文件列表失败：{_extract_google_api_error(resp)}"
                    )
                data = resp.json() if hasattr(resp, "json") else {}
                files = data.get("files") or []
                for idx, item in enumerate(files):
                    if not isinstance(item, dict):
                        continue
                    fid = str(item.get("id") or "").strip()
                    fname = str(item.get("name") or "").strip()
                    if not fid or fid in seen_ids:
                        continue
                    if not is_untitled_notebook_name(fname):
                        continue
                    if item.get("trashed") is True:
                        continue
                    seen_ids.add(fid)
                    candidates.append(item)
                    if len(candidates) >= max_scan:
                        has_more_in_page = any(
                            isinstance(rem, dict)
                            and is_untitled_notebook_name(str(rem.get("name") or ""))
                            and rem.get("trashed") is not True
                            and str(rem.get("id") or "").strip() not in seen_ids
                            for rem in files[idx + 1 :]
                        )
                        if data.get("nextPageToken") or has_more_in_page or folder_idx < len(folder_ids) - 1:
                            truncated = True
                        break
                page_token = data.get("nextPageToken")
                if not page_token:
                    break
                if len(candidates) >= max_scan:
                    truncated = True
                    break
            if len(candidates) >= max_scan:
                break

        candidates.sort(key=lambda x: str(x.get("modifiedTime") or ""), reverse=True)
        return candidates, truncated

    def download_file_bytes(self, file_id: str) -> bytes:
        url = f"{DRIVE_FILES_API_URL}/{quote(file_id, safe='')}"
        resp = self.request("GET", url, params={"alt": "media"})
        if resp.status_code >= 400:
            raise RuntimeError(_extract_google_api_error(resp))
        content = getattr(resp, "content", None)
        if content is None:
            txt = str(getattr(resp, "text", "") or "")
            return txt.encode("utf-8")
        return bytes(content)

    def trash_file(self, file_id: str) -> dict[str, Any]:
        """Move a file to Google Drive Trash via PATCH `trashed=true` (NEVER permanent DELETE)."""
        url = f"{DRIVE_FILES_API_URL}/{quote(file_id, safe='')}"
        resp = self.request(
            "PATCH",
            url,
            params={"fields": "id, name, trashed"},
            json_body={"trashed": True},
        )
        if resp.status_code >= 400:
            raise RuntimeError(_extract_google_api_error(resp))
        data = resp.json() if hasattr(resp, "json") else {}
        if not isinstance(data, dict) or data.get("trashed") is not True:
            raise RuntimeError("Drive API 未确认文件已进入回收站")
        return data


def _parse_file_size(raw: Any) -> Optional[int]:
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _build_colab_link(file_id: str, web_view_link: Optional[str] = None) -> str:
    if file_id:
        return f"https://colab.research.google.com/drive/{quote(file_id, safe='')}"
    return str(web_view_link or "")


def _classify_candidate(
    client: _DriveApiClient, item: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    """Inspect a single candidate file. Returns `('blank' | 'skipped', record)`."""
    fid = str(item.get("id") or "").strip()
    fname = str(item.get("name") or "").strip()
    size = _parse_file_size(item.get("size"))
    mtime = str(item.get("modifiedTime") or "")
    base_rec: dict[str, Any] = {
        "id": fid,
        "name": fname,
        "size": size,
        "modified_time": mtime,
        "web_view_link": _build_colab_link(fid, item.get("webViewLink")),
    }

    if item.get("ownedByMe") is False:
        return "skipped", {
            **base_rec,
            "reason": "not_owned_by_me",
            "reason_label": SKIP_REASON_LABELS["not_owned_by_me"],
        }

    caps = item.get("capabilities")
    if isinstance(caps, dict) and caps.get("canTrash") is False:
        return "skipped", {
            **base_rec,
            "reason": "cannot_trash",
            "reason_label": SKIP_REASON_LABELS["cannot_trash"],
        }

    if size is not None and size > MAX_BLANK_NOTEBOOK_BYTES:
        return "skipped", {
            **base_rec,
            "reason": "file_too_large",
            "reason_label": SKIP_REASON_LABELS["file_too_large"],
        }

    try:
        raw = client.download_file_bytes(fid)
    except Exception as exc:
        logger.warning("Failed downloading candidate notebook %s (%s): %s", fname, fid, exc)
        return "skipped", {
            **base_rec,
            "reason": "download_failed",
            "reason_label": f"{SKIP_REASON_LABELS['download_failed']}：{exc}",
        }

    if size is None:
        base_rec["size"] = len(raw)

    is_blank, reason, cell_count = inspect_ipynb_blank_content(raw)
    if is_blank:
        return "blank", {
            **base_rec,
            "cell_count": cell_count,
            "reason": reason,
            "trashed": False,
        }
    return "skipped", {
        **base_rec,
        "cell_count": cell_count,
        "reason": reason,
        "reason_label": SKIP_REASON_LABELS.get(reason, reason),
    }


def cleanup_blank_notebooks(
    *,
    account: str = "",
    drive_account: str = "",
    dry_run: bool = True,
    file_ids: Optional[list[str]] = None,
    max_scan: int = DEFAULT_MAX_SCAN,
    token_minter: Callable[..., dict[str, Any]] = mint_drive_access_token,
    session_factory: Callable[[], Any] = create_proxied_session,
) -> dict[str, Any]:
    """Scan and optionally trash blank `Untitled*.ipynb` notebooks in `My Drive/Colab Notebooks/`.

    - `dry_run=True` (default): strictly read-only scan & preview.
    - `dry_run=False`: re-verifies every target file right before trashing via `PATCH {"trashed": true}`.
    - `file_ids`: optional allowlist of file IDs (from preview). Passing an explicit empty list `[]`
      with `dry_run=False` safely trashes 0 files.
    """
    target = resolve_effective_drive_target(
        compute_account=account,
        explicit_drive_account=drive_account,
    )
    resolved_drive_aid = str(target.get("drive_account") or "").strip()
    if not target.get("has_dfs_creds") or not resolved_drive_aid:
        acct_disp = resolved_drive_aid or "当前账号"
        raise RuntimeError(
            f"账号 {acct_disp} 尚未完成零浏览器 Google Drive 授权，无法直连 Drive API 清理空白笔记本。"
            "请先在 ColabHub 面板右上角「账号管理」→「授权 Drive 账号」完成一次授权（Refresh Token 仅存本机 macOS Keychain）。"
        )

    capped_max = max(1, min(int(max_scan or DEFAULT_MAX_SCAN), MAX_SCAN_LIMIT))

    requested_ids: Optional[list[str]] = None
    if file_ids is not None:
        cleaned: list[str] = []
        seen_req: set[str] = set()
        for fid in file_ids:
            s = str(fid or "").strip()
            if s and s not in seen_req:
                seen_req.add(s)
                cleaned.append(s)
        requested_ids = cleaned

    if not dry_run and requested_ids is not None and len(requested_ids) == 0:
        return {
            "ok": True,
            "dry_run": False,
            "drive_account": resolved_drive_aid,
            "folder_found": True,
            "folder_ids": [],
            "scanned_count": 0,
            "blank_count": 0,
            "skipped_count": 0,
            "trashed_count": 0,
            "failed_count": 0,
            "truncated": False,
            "blank_files": [],
            "skipped_files": [],
            "failed_files": [],
            "message": "未选择任何要移入回收站的空白笔记本（未执行清理）",
        }

    client = _DriveApiClient(
        resolved_drive_aid,
        token_minter=token_minter,
        session_factory=session_factory,
    )
    drive_email = client.email

    folders = client.list_colab_notebook_folders()
    folder_ids = [str(f["id"]) for f in folders if f.get("id")]
    if not folder_ids:
        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "drive_account": drive_email,
            "folder_found": False,
            "folder_ids": [],
            "scanned_count": 0,
            "blank_count": 0,
            "skipped_count": 0,
            "trashed_count": 0,
            "failed_count": 0,
            "truncated": False,
            "blank_files": [],
            "skipped_files": [],
            "failed_files": [],
            "message": f"未在 {drive_email} 的 My Drive 下找到 Colab Notebooks 目录，无需清理",
        }

    candidates, truncated = client.list_untitled_candidates(folder_ids, max_scan=capped_max)
    skipped_files: list[dict[str, Any]] = []

    if requested_ids is not None:
        by_id = {str(c.get("id") or ""): c for c in candidates}
        filtered_candidates: list[dict[str, Any]] = []
        for req_id in requested_ids:
            matched = by_id.get(req_id)
            if matched is not None:
                filtered_candidates.append(matched)
            else:
                skipped_files.append(
                    {
                        "id": req_id,
                        "name": req_id,
                        "size": None,
                        "modified_time": "",
                        "web_view_link": _build_colab_link(req_id),
                        "reason": "not_found_or_out_of_scope",
                        "reason_label": SKIP_REASON_LABELS["not_found_or_out_of_scope"],
                    }
                )
        inspect_targets = filtered_candidates
    else:
        inspect_targets = candidates

    blank_files: list[dict[str, Any]] = []
    if inspect_targets:
        workers = min(4, len(inspect_targets))
        if workers <= 1:
            results = [_classify_candidate(client, item) for item in inspect_targets]
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(lambda it: _classify_candidate(client, it), inspect_targets))
        for kind, rec in results:
            if kind == "blank":
                blank_files.append(rec)
            else:
                skipped_files.append(rec)

    blank_files.sort(key=lambda x: str(x.get("modified_time") or ""), reverse=True)
    skipped_files.sort(key=lambda x: str(x.get("modified_time") or ""), reverse=True)

    failed_files: list[dict[str, Any]] = []
    trashed_count = 0

    if not dry_run and blank_files:
        for rec in blank_files:
            fid = str(rec["id"])
            try:
                client.trash_file(fid)
                rec["trashed"] = True
                trashed_count += 1
            except Exception as exc:
                logger.warning("Failed trashing blank notebook %s (%s): %s", rec["name"], fid, exc)
                failed_files.append(
                    {
                        "id": fid,
                        "name": rec["name"],
                        "error": str(exc),
                    }
                )

    scanned_count = len(inspect_targets)
    blank_count = len(blank_files)
    skipped_count = len(skipped_files)
    failed_count = len(failed_files)

    if dry_run:
        if blank_count == 0:
            msg = (
                f"已扫描 {drive_email} 的 My Drive/Colab Notebooks/（共 {scanned_count} 个 Untitled*.ipynb），"
                f"未发现空白笔记本"
                + (f"（已保护跳过 {skipped_count} 个含内容/输出文件）" if skipped_count else "")
            )
        else:
            msg = (
                f"预览完成（{drive_email}）：发现 {blank_count} 个严格空白的 Untitled*.ipynb 可移入回收站"
                + (f"，已保护跳过 {skipped_count} 个非空文件" if skipped_count else "")
                + "。确认后仅移入 Google Drive 回收站，绝不永久删除。"
            )
    else:
        if trashed_count > 0 and failed_count == 0:
            msg = (
                f"已将 {trashed_count} 个空白笔记本移入 {drive_email} 的 Google Drive 回收站"
                + (f"（已保护跳过 {skipped_count} 个非空或已变更文件）" if skipped_count else "")
            )
        elif trashed_count > 0 and failed_count > 0:
            msg = (
                f"已将 {trashed_count} 个空白笔记本移入回收站，{failed_count} 个失败"
                + (f"，跳过 {skipped_count} 个" if skipped_count else "")
            )
        elif failed_count > 0:
            msg = f"移入回收站失败（{failed_count} 个文件出错）"
        else:
            msg = (
                f"未移入任何文件：扫描的 {scanned_count} 个文件中无可清理空白本"
                + (f"（已保护跳过 {skipped_count} 个非空文件）" if skipped_count else "")
            )

    return {
        "ok": failed_count == 0,
        "dry_run": bool(dry_run),
        "drive_account": drive_email,
        "folder_found": True,
        "folder_ids": folder_ids,
        "scanned_count": scanned_count,
        "blank_count": blank_count,
        "skipped_count": skipped_count,
        "trashed_count": trashed_count,
        "failed_count": failed_count,
        "truncated": truncated,
        "blank_files": blank_files,
        "skipped_files": skipped_files,
        "failed_files": failed_files,
        "message": msg,
    }
