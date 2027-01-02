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
import inspect
import json
import logging
import re
import threading
import time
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
LIST_PAGE_SIZE = 100
MAX_LIST_PAGES = 20
DOWNLOAD_CHUNK_BYTES = 16384
REQUEST_TIMEOUT_SEC = 20
MAX_TRANSIENT_RETRIES = 3
RETRY_BASE_DELAY_SEC = 0.5
RATE_LIMIT_REASONS = frozenset({"userRateLimitExceeded", "rateLimitExceeded"})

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


class _FileTooLargeError(RuntimeError):
    """Raised when a streaming media download exceeds MAX_BLANK_NOTEBOOK_BYTES."""

    def __init__(self, message: str, *, reported_size: Optional[int] = None) -> None:
        super().__init__(message)
        self.reported_size = reported_size


def _fn_accepts_kwarg(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
        return name in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        return False


def _get_header_ci(resp: Any, header_name: str) -> Optional[str]:
    headers = getattr(resp, "headers", None)
    if not headers:
        return None
    target = header_name.lower()
    if isinstance(headers, dict):
        for k, v in headers.items():
            if str(k).lower() == target:
                return str(v) if v is not None else None
        return None
    if hasattr(headers, "items"):
        try:
            for k, v in headers.items():
                if str(k).lower() == target:
                    return str(v) if v is not None else None
        except Exception:
            pass
    if hasattr(headers, "get"):
        val = headers.get(header_name)
        if val is None:
            val = headers.get(target)
        return str(val) if val is not None else None
    return None


def _parse_json_dict(resp: Any, context: str) -> dict[str, Any]:
    """Safely parse a Drive API JSON response and require a dict payload."""
    if not hasattr(resp, "json"):
        raise RuntimeError(f"{context}失败：响应缺少 JSON 解析方法")
    try:
        data = resp.json()
    except (ValueError, TypeError) as exc:
        snippet = str(getattr(resp, "text", "") or "").strip()[:120]
        detail = f"（响应片段：{snippet}）" if snippet else ""
        raise RuntimeError(f"{context}失败：Drive API 返回非 JSON 响应{detail}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(
            f"{context}失败：Drive API 返回了非对象 JSON（{type(data).__name__}）"
        )
    return data


def _is_retryable_drive_response(resp: Any) -> bool:
    """Return True for transient 429/503 or Drive API 403 rate-limit responses."""
    status = getattr(resp, "status_code", 0)
    if status in (429, 503):
        return True
    if status == 403:
        try:
            payload = resp.json()
            if isinstance(payload, dict):
                err = payload.get("error")
                if isinstance(err, dict):
                    errors = err.get("errors")
                    if isinstance(errors, list):
                        for entry in errors:
                            if (
                                isinstance(entry, dict)
                                and str(entry.get("reason") or "") in RATE_LIMIT_REASONS
                            ):
                                return True
                    msg = str(err.get("message") or "")
                    if any(r in msg for r in RATE_LIMIT_REASONS):
                        return True
        except Exception:
            pass
    return False


def _compute_retry_delay(resp: Any, retry_idx: int) -> float:
    raw_ra = _get_header_ci(resp, "Retry-After")
    if raw_ra is not None:
        try:
            val = float(raw_ra.strip())
            if val > 0:
                return min(val, 5.0)
        except ValueError:
            pass
    return min(RETRY_BASE_DELAY_SEC * (2**retry_idx), 4.0)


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
    """Thread-safe Google Drive API v3 client with automatic 401 refresh & rate-limit retry (GET & PATCH only)."""

    def __init__(
        self,
        drive_account: str,
        *,
        token_minter: Callable[..., dict[str, Any]] = mint_drive_access_token,
        session_factory: Callable[[], Any] = create_proxied_session,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._drive_account = drive_account
        self._token_minter = token_minter
        self._session_factory = session_factory
        self._sleep_fn = sleep_fn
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

    def _send_with_retries(
        self,
        method: str,
        url: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
        timeout: int = REQUEST_TIMEOUT_SEC,
        stream: bool = False,
        on_response: Optional[Callable[[Any], Any]] = None,
    ) -> Any:
        upper = method.upper()
        if upper not in ("GET", "PATCH"):
            raise ValueError(f"Drive cleanup client only permits GET and PATCH, refused: {upper}")

        refreshed_401 = False
        transient_retries = 0
        token = self._get_token()
        while True:
            retry_delay: Optional[float] = None
            should_retry = False
            sess = self._session_factory()
            resp = None
            close_resp = False
            try:
                headers = {"Authorization": f"Bearer {token}"}
                if upper == "GET":
                    get_kwargs: dict[str, Any] = {
                        "headers": headers,
                        "params": params,
                        "timeout": timeout,
                    }
                    if stream and _fn_accepts_kwarg(sess.get, "stream"):
                        get_kwargs["stream"] = True
                    resp = sess.get(url, **get_kwargs)
                else:
                    resp = sess.patch(
                        url,
                        headers=headers,
                        params=params,
                        json=json_body,
                        timeout=timeout,
                    )

                if resp.status_code == 401 and not refreshed_401:
                    refreshed_401 = True
                    close_resp = True
                    should_retry = True
                    token = self._refresh_token(token)
                elif _is_retryable_drive_response(resp) and transient_retries < MAX_TRANSIENT_RETRIES:
                    retry_delay = _compute_retry_delay(resp, transient_retries)
                    transient_retries += 1
                    close_resp = True
                    should_retry = True
                else:
                    if on_response is not None:
                        close_resp = True
                        return on_response(resp)
                    return resp
            except Exception:
                close_resp = True
                raise
            finally:
                if close_resp and resp is not None:
                    try:
                        close_fn = getattr(resp, "close", None)
                        if callable(close_fn):
                            close_fn()
                    except Exception:
                        pass
                try:
                    sess.close()
                except Exception:
                    pass

            if should_retry:
                if retry_delay is not None and retry_delay > 0:
                    self._sleep_fn(retry_delay)
                continue

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
        timeout: int = REQUEST_TIMEOUT_SEC,
    ) -> Any:
        return self._send_with_retries(
            method,
            url,
            params=params,
            json_body=json_body,
            timeout=timeout,
            stream=False,
        )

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
        seen_page_tokens: set[str] = set()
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
            data = _parse_json_dict(resp, "查询 My Drive/Colab Notebooks 目录")
            raw_files = data.get("files")
            for item in (raw_files if isinstance(raw_files, list) else []):
                if isinstance(item, dict) and item.get("id"):
                    folders.append(item)
            next_tok = str(data.get("nextPageToken") or "").strip()
            if not next_tok or next_tok in seen_page_tokens:
                break
            seen_page_tokens.add(next_tok)
            page_token = next_tok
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
            seen_page_tokens: set[str] = set()
            pages_fetched = 0
            while len(candidates) < max_scan and pages_fetched < MAX_LIST_PAGES:
                pages_fetched += 1
                params: dict[str, Any] = {
                    "q": query,
                    "fields": (
                        "nextPageToken, "
                        "files(id, name, mimeType, size, modifiedTime, trashed, "
                        "ownedByMe, webViewLink, capabilities(canTrash))"
                    ),
                    "orderBy": "modifiedTime desc",
                    "pageSize": LIST_PAGE_SIZE,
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
                data = _parse_json_dict(resp, "扫描 Colab Notebooks 文件列表")
                raw_files = data.get("files")
                files = raw_files if isinstance(raw_files, list) else []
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
                next_tok = str(data.get("nextPageToken") or "").strip()
                if not next_tok:
                    break
                if next_tok in seen_page_tokens:
                    logger.warning(
                        "Detected repeated Drive nextPageToken cycle while scanning folder %s; stopping",
                        folder_id,
                    )
                    break
                seen_page_tokens.add(next_tok)
                if len(candidates) >= max_scan:
                    truncated = True
                    break
                if pages_fetched >= MAX_LIST_PAGES:
                    truncated = True
                    break
                page_token = next_tok
            if len(candidates) >= max_scan:
                break

        candidates.sort(key=lambda x: str(x.get("modifiedTime") or ""), reverse=True)
        return candidates, truncated

    def get_file_metadata(self, file_id: str) -> Optional[dict[str, Any]]:
        """Directly fetch live metadata for an explicit file ID outside the top-N listing."""
        url = f"{DRIVE_FILES_API_URL}/{quote(file_id, safe='')}"
        resp = self.request(
            "GET",
            url,
            params={
                "fields": (
                    "id, name, parents, mimeType, size, modifiedTime, trashed, "
                    "ownedByMe, webViewLink, capabilities(canTrash)"
                ),
                "supportsAllDrives": "false",
            },
        )
        if resp.status_code != 200:
            if resp.status_code >= 500:
                logger.warning(
                    "Direct metadata lookup for %s failed: %s",
                    file_id,
                    _extract_google_api_error(resp),
                )
            return None
        try:
            return _parse_json_dict(resp, f"读取文件 {file_id} 元信息")
        except RuntimeError as exc:
            logger.warning("Direct metadata lookup for %s returned invalid JSON: %s", file_id, exc)
            return None

    def download_file_bytes(
        self, file_id: str, *, max_bytes: int = MAX_BLANK_NOTEBOOK_BYTES
    ) -> bytes:
        url = f"{DRIVE_FILES_API_URL}/{quote(file_id, safe='')}"

        def _read_bounded(resp: Any) -> bytes:
            if resp.status_code >= 400:
                raise RuntimeError(_extract_google_api_error(resp))

            raw_cl = _get_header_ci(resp, "Content-Length")
            cl = _parse_file_size(raw_cl)
            if cl is not None and cl > max_bytes:
                raise _FileTooLargeError(
                    f"Content-Length {cl} exceeds limit {max_bytes}",
                    reported_size=cl,
                )

            iter_fn = getattr(resp, "iter_content", None)
            if callable(iter_fn):
                buf = bytearray()
                limit = max_bytes + 1
                for chunk in iter_fn(chunk_size=DOWNLOAD_CHUNK_BYTES):
                    if not chunk:
                        continue
                    if len(buf) + len(chunk) >= limit:
                        raise _FileTooLargeError(
                            f"Streamed body exceeds limit {max_bytes}",
                            reported_size=cl,
                        )
                    buf.extend(chunk)
                return bytes(buf)

            content = getattr(resp, "content", None)
            if content is None:
                txt = str(getattr(resp, "text", "") or "")
                raw_data = txt.encode("utf-8")
            else:
                raw_data = bytes(content)
            if len(raw_data) > max_bytes:
                raise _FileTooLargeError(
                    f"Body size {len(raw_data)} exceeds limit {max_bytes}",
                    reported_size=len(raw_data),
                )
            return raw_data

        return self._send_with_retries(
            "GET",
            url,
            params={"alt": "media"},
            stream=True,
            on_response=_read_bounded,
        )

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
        data = _parse_json_dict(resp, f"将文件 {file_id} 移入回收站")
        if data.get("trashed") is not True:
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
    except _FileTooLargeError as exc:
        if size is None and exc.reported_size is not None:
            base_rec["size"] = exc.reported_size
        return "skipped", {
            **base_rec,
            "reason": "file_too_large",
            "reason_label": SKIP_REASON_LABELS["file_too_large"],
        }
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
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Scan and optionally trash blank `Untitled*.ipynb` notebooks in `My Drive/Colab Notebooks/`.

    - `dry_run=True` (default): strictly read-only scan & preview.
    - `dry_run=False`: re-verifies every target file right before trashing via `PATCH {"trashed": true}`.
    - `file_ids`: optional allowlist of file IDs (from preview). Passing an explicit empty list `[]`
      with `dry_run=False` safely trashes 0 files.
    """
    raw_account = (account or "").strip()
    raw_drive_account = (drive_account or "").strip()
    target = resolve_effective_drive_target(
        compute_account=raw_account,
        explicit_drive_account=raw_drive_account,
    )
    if (
        raw_account
        and not raw_drive_account
        and target.get("compute_account_resolved") is False
    ):
        raise RuntimeError(
            f"未找到指定的账号 '{raw_account}'（可能未登录或拼写有误），"
            "已拒绝回退至当前激活账号的云盘。请检查账号名称/邮箱，或显式传入已授权的 drive_account。"
        )
    resolved_drive_aid = str(target.get("drive_account") or "").strip()
    if not target.get("has_dfs_creds") or not resolved_drive_aid:
        acct_disp = resolved_drive_aid or raw_drive_account or raw_account or "当前账号"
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
        sleep_fn=sleep_fn,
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
        folder_id_set = set(folder_ids)
        filtered_candidates: list[dict[str, Any]] = []
        for req_id in requested_ids:
            matched = by_id.get(req_id)
            if matched is not None:
                filtered_candidates.append(matched)
                continue
            # Explicit ID may fall outside top-max_scan window; fetch live metadata directly
            # and strictly verify folder membership, filename, type, and non-trashed state.
            meta = client.get_file_metadata(req_id)
            if isinstance(meta, dict):
                meta_id = str(meta.get("id") or req_id).strip()
                meta_name = str(meta.get("name") or "").strip()
                meta_mime = str(meta.get("mimeType") or "").strip()
                raw_parents = meta.get("parents")
                parent_list = (
                    [str(p).strip() for p in raw_parents if isinstance(p, str)]
                    if isinstance(raw_parents, list)
                    else []
                )
                in_scope = (
                    meta_id == req_id
                    and meta.get("trashed") is not True
                    and meta_mime not in (FOLDER_MIME_TYPE, SHORTCUT_MIME_TYPE)
                    and is_untitled_notebook_name(meta_name)
                    and any(p in folder_id_set for p in parent_list)
                )
                if in_scope:
                    if not meta.get("id"):
                        meta = {**meta, "id": req_id}
                    filtered_candidates.append(meta)
                    continue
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
