"""Full, append-only persistent queue log archive for all chip models (API & Web Sniper).

Design goals:
- Never drop or truncate historical sniper logs across rounds, chip switches, reloads,
  restarts, or MCP Server <-> Standalone Daemon handoffs.
- Store every log entry durably under `<PLUGIN_DATA>/logs/sniper/`:
    - `<CHIP>.jsonl` (e.g. `H100.jsonl`, `A100.jsonl`, `G4.jsonl`, `L4.jsonl`,
      `T4.jsonl`, `V6E1.jsonl`, `V5E1.jsonl`, `CPU.jsonl`, `GENERAL.jsonl`)
    - `all.jsonl` (unified chronological archive across all chips)
    - `index.json` (lightweight O(1) per-chip entry counts for dashboard snapshots)
- Cross-process safe via `file_lock` + `threading.RLock`, `0o600` file permissions,
  and automatic secret scrubbing.
- Fast reverse-chunk pagination for large archives, keyword/mode/level filtering,
  plain-text `.log` export, and idempotent one-time backfill from legacy `colabhub.log`.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from settings import atomic_write_json, file_lock, get_data_dir, log_file_path

logger = logging.getLogger("colabhub.sniper_logs")

KNOWN_CHIPS_ORDER: tuple[str, ...] = (
    "H100",
    "G4",
    "A100",
    "L4",
    "T4",
    "V6E1",
    "V5E1",
    "V2-8",
    "CPU",
)

_CHIP_ALIASES: dict[str, str] = {
    "NONE": "CPU",
    "TPU_V6E1": "V6E1",
    "TPU-V6E1": "V6E1",
    "V6E1": "V6E1",
    "TPU_V5E1": "V5E1",
    "TPU-V5E1": "V5E1",
    "V5E1": "V5E1",
    "V28": "V2-8",
    "V2_8": "V2-8",
    "TPU_V2_8": "V2-8",
    "TPU_V2-8": "V2-8",
    "NVIDIA_H100": "H100",
    "NVIDIA_A100": "A100",
    "NVIDIA_L4": "L4",
    "NVIDIA_T4": "T4",
    "RTX_PRO_6000": "G4",
}

_CHIP_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])(H100|A100|G4|L4|T4|V6E1|V5E1|V2-8|CPU)(?![A-Za-z0-9])",
    flags=re.I,
)
_SAFE_CHIP_RE = re.compile(r"^[A-Z0-9_-]{1,24}$")
_HUB_LOG_LINE_RE = re.compile(
    r"^\[(?P<ts>[^\]]+)\]\s+\[(?P<level>[A-Z]+)\]\s+\[(?P<tag>sniper|web_sniper)\]\s+(?P<msg>.*)$"
)
_ROUND_NUM_RE = re.compile(r"第\s*(\d+)\s*轮")

_archive_lock = threading.RLock()


def sniper_logs_dir() -> Path:
    d = get_data_dir() / "logs" / "sniper"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _lock_path() -> Path:
    return get_data_dir() / ".sniper_logs.lock"


def _index_path() -> Path:
    return sniper_logs_dir() / "index.json"


def _all_log_path() -> Path:
    return sniper_logs_dir() / "all.jsonl"


def normalize_chip_key(raw: str) -> str:
    """Normalize a hardware/chip label into a safe uppercase filename key."""
    s = str(raw or "").strip().upper()
    if not s:
        return "GENERAL"
    if ":" in s:
        s = s.split(":", 1)[0].strip()
    if s in ("ALL", "*", "ANY"):
        return "ALL"
    if s in _CHIP_ALIASES:
        return _CHIP_ALIASES[s]
    for tok in ("H100", "A100", "G4", "L4", "T4", "V6E1", "V5E1", "V2-8", "CPU"):
        if re.search(rf"(?<![A-Z0-9]){re.escape(tok)}(?![A-Z0-9])", s):
            return tok
    cleaned = re.sub(r"[^A-Z0-9_-]+", "_", s).strip("_")[:24]
    if cleaned and _SAFE_CHIP_RE.fullmatch(cleaned):
        return cleaned
    return "GENERAL"


def extract_hardwares_from_message(message: str) -> list[str]:
    """Best-effort extraction of canonical chip keys mentioned in a sniper log line."""
    found: list[str] = []
    seen: set[str] = set()
    for m in _CHIP_TOKEN_RE.finditer(message or ""):
        key = normalize_chip_key(m.group(1))
        if key not in ("ALL", "GENERAL") and key not in seen:
            seen.add(key)
            found.append(key)
    return found


def chip_log_path(hardware: str) -> Path:
    key = normalize_chip_key(hardware)
    if key == "ALL":
        return _all_log_path()
    return sniper_logs_dir() / f"{key}.jsonl"


def _scrub(text: str) -> str:
    try:
        from secrets_vault import scrub_secrets

        return scrub_secrets(str(text or ""))
    except Exception:
        return str(text or "")


def _append_jsonl_line(path: Path, payload_line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        os.write(fd, (payload_line + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _count_lines_fast(path: Path) -> int:
    if not path.is_file():
        return 0
    cnt = 0
    try:
        with path.open("rb") as fh:
            while True:
                buf = fh.read(262144)
                if not buf:
                    break
                cnt += buf.count(b"\n")
    except OSError:
        return 0
    return cnt


def _sort_chip_keys(keys: Iterable[str]) -> list[str]:
    order_map = {k: i for i, k in enumerate(KNOWN_CHIPS_ORDER)}
    uniq = sorted(
        set(keys),
        key=lambda k: (
            0 if k in order_map else (2 if k == "GENERAL" else 1),
            order_map.get(k, 999),
            k,
        ),
    )
    return uniq


def _rebuild_index_locked() -> dict[str, Any]:
    d = sniper_logs_dir()
    by_hw: dict[str, int] = {}
    for p in d.glob("*.jsonl"):
        stem = p.stem
        if stem == "all":
            continue
        cnt = _count_lines_fast(p)
        if cnt > 0:
            by_hw[stem] = cnt
    ordered_by_hw = {k: by_hw[k] for k in _sort_chip_keys(by_hw.keys())}
    total = _count_lines_fast(_all_log_path())
    if total == 0 and ordered_by_hw:
        total = sum(ordered_by_hw.values())
    idx = {
        "version": 1,
        "total": total,
        "by_hardware": ordered_by_hw,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        atomic_write_json(_index_path(), idx, mode=0o600)
    except OSError:
        pass
    return idx


def _load_or_rebuild_index_locked() -> dict[str, Any]:
    ip = _index_path()
    if ip.is_file():
        try:
            raw = json.loads(ip.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("by_hardware"), dict):
                return raw
        except Exception:
            pass
    return _rebuild_index_locked()


def append_sniper_log(
    message: str,
    *,
    level: str = "info",
    mode: str = "poll",
    hardware: str = "",
    hardwares: Optional[Iterable[str]] = None,
    attempt: Optional[int] = None,
    account: str = "",
    ts_dt: Optional[datetime] = None,
) -> dict[str, Any]:
    """Append a sniper queue log entry permanently to `all.jsonl` and each target chip's `.jsonl`."""
    safe_msg = _scrub(message).replace("\r", " ").replace("\n", " ").strip()
    dt = ts_dt if ts_dt is not None else datetime.now().astimezone()
    if dt.tzinfo is None:
        dt = dt.astimezone()
    eff_mode = "web" if str(mode or "").strip().lower() == "web" else "poll"
    eff_level = str(level or "info").strip().lower()
    if eff_level not in ("info", "warn", "success", "error"):
        eff_level = "info"

    chips: list[str] = []
    seen_chips: set[str] = set()

    def _add_chip(raw_c: str) -> None:
        k = normalize_chip_key(raw_c)
        if k in ("ALL", ""):
            return
        if k not in seen_chips:
            seen_chips.add(k)
            chips.append(k)

    if hardware:
        _add_chip(hardware)
    if hardwares:
        for h in hardwares:
            if h:
                _add_chip(str(h))
    if not chips:
        for extracted in extract_hardwares_from_message(safe_msg):
            _add_chip(extracted)
    if not chips:
        chips = ["GENERAL"]
    elif len(chips) > 1 and "GENERAL" in chips:
        chips = [c for c in chips if c != "GENERAL"]

    primary_chip = chips[0]
    eff_attempt: Optional[int] = None
    if attempt is not None:
        try:
            a_int = int(attempt)
            if a_int > 0:
                eff_attempt = a_int
        except (TypeError, ValueError):
            pass
    if eff_attempt is None:
        m_round = _ROUND_NUM_RE.search(safe_msg)
        if m_round:
            eff_attempt = int(m_round.group(1))

    entry: dict[str, Any] = {
        "ts": dt.isoformat(timespec="milliseconds"),
        "date": dt.strftime("%Y-%m-%d"),
        "time": dt.strftime("%H:%M:%S"),
        "hardware": primary_chip,
        "mode": eff_mode,
        "level": eff_level,
        "message": safe_msg,
    }
    if len(chips) > 1:
        entry["hardwares"] = list(chips)
    if eff_attempt is not None:
        entry["attempt"] = eff_attempt
    if (account or "").strip():
        entry["account"] = _scrub(account).strip()[:120]

    serialized = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))

    with _archive_lock:
        with file_lock(_lock_path()):
            idx = _load_or_rebuild_index_locked()
            _append_jsonl_line(_all_log_path(), serialized)
            for chip in chips:
                _append_jsonl_line(chip_log_path(chip), serialized)
            idx["total"] = int(idx.get("total") or 0) + 1
            by_hw = dict(idx.get("by_hardware") or {})
            for chip in chips:
                by_hw[chip] = int(by_hw.get(chip) or 0) + 1
            idx["by_hardware"] = {k: by_hw[k] for k in _sort_chip_keys(by_hw.keys())}
            idx["updated_at"] = datetime.now(timezone.utc).isoformat()
            try:
                atomic_write_json(_index_path(), idx, mode=0o600)
            except OSError:
                pass
    return entry


def get_sniper_log_summary() -> dict[str, Any]:
    """Return lightweight O(1) archive metadata (safe to include in every dashboard snapshot)."""
    d = sniper_logs_dir()
    with _archive_lock:
        with file_lock(_lock_path()):
            idx = _load_or_rebuild_index_locked()
            by_hw_raw = idx.get("by_hardware") or {}
            by_hw = {
                k: int(by_hw_raw[k])
                for k in _sort_chip_keys(by_hw_raw.keys())
                if int(by_hw_raw.get(k) or 0) > 0
            }
            total = int(idx.get("total") or 0)
            if total == 0 and by_hw:
                total = sum(by_hw.values())
    return {
        "dir": str(d),
        "all_file": str(_all_log_path()),
        "total_entries": total,
        "by_hardware": by_hw,
        "hardwares": list(by_hw.keys()),
        "updated_at": str(idx.get("updated_at") or ""),
    }


def _read_tail_lines_reversed(path: Path, need: int) -> tuple[list[str], int]:
    """Read up to `need` lines from EOF in reverse chronological order plus exact total line count."""
    if not path.is_file():
        return [], 0
    size = path.stat().st_size
    if size == 0:
        return [], 0
    # Fast path for modest files (<4 MiB): read once and slice cleanly
    if size <= 4 * 1024 * 1024:
        raw_lines = [ln for ln in path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        total = len(raw_lines)
        if need >= total:
            return list(reversed(raw_lines)), total
        return list(reversed(raw_lines[-need:])), total

    # Streaming reverse chunk read for very large multi-MB archives
    chunk_size = 131072
    collected: list[bytes] = []
    pos = size
    buf = b""
    with path.open("rb") as fh:
        while pos > 0 and len(collected) < need:
            read_sz = min(chunk_size, pos)
            pos -= read_sz
            fh.seek(pos)
            data = fh.read(read_sz) + buf
            parts = data.split(b"\n")
            buf = parts[0]
            for line_b in reversed(parts[1:]):
                if line_b.strip():
                    collected.append(line_b)
                    if len(collected) >= need:
                        break
        if pos == 0 and buf.strip() and len(collected) < need:
            collected.append(buf)
    total = _count_lines_fast(path)
    return [b.decode("utf-8", errors="replace") for b in collected[:need]], total


def _parse_entry(line: str) -> Optional[dict[str, Any]]:
    try:
        obj = json.loads(line)
        if isinstance(obj, dict) and isinstance(obj.get("message"), str):
            return obj
    except Exception:
        return None
    return None


def _entry_matches(
    entry: dict[str, Any],
    *,
    mode_filter: str,
    level_filter: str,
    search_lower: str,
    date_from: str,
    date_to: str,
) -> bool:
    if mode_filter and str(entry.get("mode") or "poll").lower() != mode_filter:
        return False
    if level_filter and str(entry.get("level") or "info").lower() != level_filter:
        return False
    entry_date = str(entry.get("date") or "")
    if date_from and entry_date and entry_date < date_from:
        return False
    if date_to and entry_date and entry_date > date_to:
        return False
    if search_lower:
        hay = " ".join(
            [
                str(entry.get("message") or ""),
                str(entry.get("hardware") or ""),
                str(entry.get("account") or ""),
                str(entry.get("date") or ""),
                str(entry.get("time") or ""),
                str(entry.get("attempt") or ""),
            ]
        ).lower()
        if search_lower not in hay:
            return False
    return True


def query_sniper_logs(
    *,
    hardware: str = "",
    mode: str = "",
    level: str = "",
    search: str = "",
    date_from: str = "",
    date_to: str = "",
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any]:
    """Query full archived sniper logs newest-first with chip/mode/level/search filtering & pagination."""
    hw_raw = (hardware or "").strip()
    hw_key = "ALL" if not hw_raw or hw_raw.upper() in ("ALL", "*") else normalize_chip_key(hw_raw)
    mode_f = (mode or "").strip().lower()
    if mode_f in ("all", "*"):
        mode_f = ""
    elif mode_f in ("api", "cli", "headless"):
        mode_f = "poll"
    level_f = (level or "").strip().lower()
    if level_f in ("all", "*"):
        level_f = ""
    search_l = (search or "").strip().lower()
    d_from = (date_from or "").strip()
    d_to = (date_to or "").strip()
    lim = max(1, min(2000, int(limit or 200)))
    off = max(0, int(offset or 0))

    target_path = _all_log_path() if hw_key == "ALL" else chip_log_path(hw_key)
    summary = get_sniper_log_summary()
    has_filters = bool(mode_f or level_f or search_l or d_from or d_to)

    entries: list[dict[str, Any]] = []
    total_matched = 0

    if target_path.is_file():
        if not has_filters:
            rev_lines, total_lines = _read_tail_lines_reversed(target_path, off + lim)
            total_matched = total_lines
            for raw_ln in rev_lines[off : off + lim]:
                parsed = _parse_entry(raw_ln)
                if parsed is not None:
                    entries.append(parsed)
        else:
            raw_lines = [
                ln
                for ln in target_path.read_text(encoding="utf-8", errors="replace").splitlines()
                if ln.strip()
            ]
            matched_idx = 0
            for raw_ln in reversed(raw_lines):
                parsed = _parse_entry(raw_ln)
                if parsed is None:
                    continue
                if not _entry_matches(
                    parsed,
                    mode_filter=mode_f,
                    level_filter=level_f,
                    search_lower=search_l,
                    date_from=d_from,
                    date_to=d_to,
                ):
                    continue
                if off <= matched_idx < off + lim:
                    entries.append(parsed)
                matched_idx += 1
            total_matched = matched_idx

    has_more = (off + len(entries)) < total_matched
    return {
        "ok": True,
        "hardware": hw_key,
        "mode": mode_f or "all",
        "level": level_f or "all",
        "search": (search or "").strip(),
        "offset": off,
        "limit": lim,
        "count": len(entries),
        "total_matched": total_matched,
        "has_more": has_more,
        "next_offset": off + len(entries),
        "file_path": str(target_path),
        "archive_dir": summary["dir"],
        "total_archived": summary["total_entries"],
        "by_hardware": summary["by_hardware"],
        "hardwares": summary["hardwares"],
        "entries": entries,
    }


def export_sniper_logs(
    *,
    hardware: str = "",
    mode: str = "",
    level: str = "",
    search: str = "",
    date_from: str = "",
    date_to: str = "",
) -> dict[str, Any]:
    """Export matching full sniper logs in chronological order to a human-readable `.log` file."""
    hw_raw = (hardware or "").strip()
    hw_key = "ALL" if not hw_raw or hw_raw.upper() in ("ALL", "*") else normalize_chip_key(hw_raw)
    mode_f = (mode or "").strip().lower()
    if mode_f in ("all", "*"):
        mode_f = ""
    elif mode_f in ("api", "cli", "headless"):
        mode_f = "poll"
    level_f = (level or "").strip().lower()
    if level_f in ("all", "*"):
        level_f = ""
    search_l = (search or "").strip().lower()
    d_from = (date_from or "").strip()
    d_to = (date_to or "").strip()

    target_path = _all_log_path() if hw_key == "ALL" else chip_log_path(hw_key)
    export_dir = sniper_logs_dir() / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(export_dir, 0o700)
    except OSError:
        pass
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = export_dir / f"sniper_{hw_key}_{stamp}.log"

    lines_out: list[str] = []
    if target_path.is_file():
        for raw_ln in target_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not raw_ln.strip():
                continue
            parsed = _parse_entry(raw_ln)
            if parsed is None:
                continue
            if not _entry_matches(
                parsed,
                mode_filter=mode_f,
                level_filter=level_f,
                search_lower=search_l,
                date_from=d_from,
                date_to=d_to,
            ):
                continue
            m_tag = "WEB" if parsed.get("mode") == "web" else "API"
            lvl_tag = str(parsed.get("level") or "info").upper()
            hw_tag = str(parsed.get("hardware") or "GENERAL")
            acct_tag = f" [{parsed['account']}]" if parsed.get("account") else ""
            att_tag = f" (#{parsed['attempt']})" if parsed.get("attempt") else ""
            lines_out.append(
                f"[{parsed.get('date', '')} {parsed.get('time', '')}] [{hw_tag}] [{m_tag}] [{lvl_tag}]{att_tag}{acct_tag} {parsed.get('message', '')}"
            )

    fd = os.open(str(out_path), os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    try:
        os.write(fd, ("\n".join(lines_out) + ("\n" if lines_out else "")).encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.chmod(out_path, 0o600)
    except OSError:
        pass

    return {
        "ok": True,
        "hardware": hw_key,
        "count": len(lines_out),
        "export_path": str(out_path),
    }


def backfill_from_hub_log() -> dict[str, Any]:
    """One-time idempotent migration of historical [sniper]/[web_sniper] lines from colabhub.log."""
    marker = sniper_logs_dir() / ".backfilled_v1"
    if marker.is_file():
        return {"ran": False, "imported": 0}

    with _archive_lock:
        with file_lock(_lock_path()):
            if marker.is_file():
                return {"ran": False, "imported": 0}

            existing_sigs: set[tuple[str, str]] = set()
            all_p = _all_log_path()
            if all_p.is_file():
                try:
                    for raw_ln in all_p.read_text(encoding="utf-8", errors="replace").splitlines():
                        parsed = _parse_entry(raw_ln)
                        if parsed is not None:
                            existing_sigs.add((str(parsed.get("time") or ""), str(parsed.get("message") or "")))
                except OSError:
                    pass

            hub_lp = log_file_path()
            sources = [hub_lp.with_suffix(".log.1"), hub_lp]
            imported = 0
            last_chips: dict[str, list[str]] = {"poll": [], "web": []}

            for src in sources:
                if not src.is_file():
                    continue
                try:
                    raw_lines = src.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    continue
                for line in raw_lines:
                    m = _HUB_LOG_LINE_RE.match(line.strip())
                    if not m:
                        continue
                    tag = m.group("tag")
                    eff_mode = "web" if tag == "web_sniper" else "poll"
                    lvl = m.group("level").lower()
                    if lvl not in ("info", "warn", "success", "error"):
                        lvl = "info"
                    msg = _scrub(m.group("msg")).strip()
                    if not msg:
                        continue
                    try:
                        dt = datetime.fromisoformat(m.group("ts").replace("Z", "+00:00")).astimezone()
                    except ValueError:
                        dt = datetime.now().astimezone()

                    sig = (dt.strftime("%H:%M:%S"), msg)
                    if sig in existing_sigs:
                        continue
                    existing_sigs.add(sig)

                    chips = extract_hardwares_from_message(msg)
                    if chips:
                        last_chips[eff_mode] = chips
                    elif last_chips[eff_mode]:
                        chips = list(last_chips[eff_mode])
                    else:
                        chips = ["GENERAL"]

                    m_round = _ROUND_NUM_RE.search(msg)
                    entry: dict[str, Any] = {
                        "ts": dt.isoformat(timespec="milliseconds"),
                        "date": dt.strftime("%Y-%m-%d"),
                        "time": dt.strftime("%H:%M:%S"),
                        "hardware": chips[0],
                        "mode": eff_mode,
                        "level": lvl,
                        "message": msg,
                    }
                    if len(chips) > 1:
                        entry["hardwares"] = chips
                    if m_round:
                        entry["attempt"] = int(m_round.group(1))
                    serialized = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
                    _append_jsonl_line(all_p, serialized)
                    for chip in chips:
                        _append_jsonl_line(chip_log_path(chip), serialized)
                    imported += 1

            _rebuild_index_locked()
            try:
                fd = os.open(str(marker), os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
                try:
                    os.write(
                        fd,
                        f"backfilled_at={datetime.now(timezone.utc).isoformat()} imported={imported}\n".encode("utf-8"),
                    )
                finally:
                    os.close(fd)
            except OSError:
                pass
            return {"ran": True, "imported": imported}
