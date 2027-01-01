"""Multi-Agent shared GPU pool leases & 1-4 card sharding lock (Item 11).

Prevents concurrent Antigravity subagents from accidentally stopping or restarting
another agent's in-use Colab runtime, and coordinates 1-4 card shard assignment
across parallel agent workers.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from settings import atomic_write_json, file_lock, get_data_dir, normalize_account_id

logger = logging.getLogger("colabhub.leases")

DEFAULT_LEASE_TTL_MINUTES = 120
MIN_LEASE_TTL_MINUTES = 5
MAX_LEASE_TTL_MINUTES = 1440
MAX_SHARDS = 4


def leases_path() -> Path:
    return get_data_dir() / "gpu_leases.json"


def _parse_iso_epoch(raw: Any) -> float:
    if not isinstance(raw, str) or not raw.strip():
        return 0.0
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


class GpuLeaseManager:
    """File-locked cross-agent GPU ownership lease & 1-4 shard coordinator."""

    def __init__(self) -> None:
        self._lock = threading.RLock()

    def _load_locked(self) -> dict[str, dict[str, Any]]:
        p = leases_path()
        if not p.exists():
            return {}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            raw = data.get("leases") if isinstance(data, dict) else None
            if isinstance(raw, dict):
                return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}
        except Exception as exc:
            logger.debug("Failed reading gpu_leases.json: %s", exc)
        return {}

    def _save_locked(self, leases: dict[str, dict[str, Any]]) -> None:
        payload = {
            "version": 1,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "leases": leases,
        }
        atomic_write_json(leases_path(), payload)

    @staticmethod
    def _is_expired(entry: dict[str, Any], now: float) -> bool:
        exp = _parse_iso_epoch(entry.get("expires_at"))
        return exp > 0 and now >= exp

    @staticmethod
    def _format_view(entry: dict[str, Any], now: float) -> dict[str, Any]:
        exp = _parse_iso_epoch(entry.get("expires_at"))
        rem_min = max(0, int(round((exp - now) / 60.0))) if exp > 0 else None
        return {
            **entry,
            "remaining_minutes": rem_min,
            "expired": exp > 0 and now >= exp,
        }

    def list_leases(
        self,
        *,
        active_endpoints: Optional[set[str]] = None,
        account_id: str = "",
        filter_by_account: bool = False,
        now_ts: Optional[float] = None,
    ) -> dict[str, dict[str, Any]]:
        now = now_ts if now_ts is not None else time.time()
        norm_acct = normalize_account_id(account_id)
        with self._lock:
            with file_lock(get_data_dir() / ".gpu_leases.lock"):
                raw = self._load_locked()
                changed = False
                persisted: dict[str, dict[str, Any]] = {}
                visible: dict[str, dict[str, Any]] = {}
                for ep, entry in raw.items():
                    if self._is_expired(entry, now):
                        changed = True
                        continue
                    entry_acct = normalize_account_id(entry.get("account_id"))
                    if active_endpoints is not None:
                        if norm_acct:
                            # Scope endpoint pruning strictly to the caller's account so
                            # other accounts' live leases are never wiped.
                            if entry_acct == norm_acct and ep not in active_endpoints:
                                changed = True
                                continue
                        elif ep not in active_endpoints:
                            changed = True
                            continue
                    persisted[ep] = entry
                    if filter_by_account and norm_acct and entry_acct not in ("", norm_acct):
                        continue
                    visible[ep] = self._format_view(entry, now)
                if changed:
                    self._save_locked(persisted)
                return visible

    def acquire_lease(
        self,
        endpoint: str,
        *,
        owner: str,
        session: str = "",
        account_id: str = "",
        hardware: str = "",
        runtime_name: str = "",
        note: str = "",
        ttl_minutes: int = DEFAULT_LEASE_TTL_MINUTES,
        shard_index: int = 1,
        shard_total: int = 1,
        state: str = "in_use",
        force: bool = False,
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        ep = (endpoint or "").strip()
        clean_owner = (owner or "").strip()[:64]
        if not ep:
            raise ValueError("请指定要租用的实例 endpoint")
        if not clean_owner:
            raise ValueError("请提供租约持有者标识 owner（如 agent-1 / trainer-worker）")

        s_tot = max(1, min(MAX_SHARDS, int(shard_total or 1)))
        s_idx = max(1, min(s_tot, int(shard_index or 1)))
        ttl = max(MIN_LEASE_TTL_MINUTES, min(MAX_LEASE_TTL_MINUTES, int(ttl_minutes or DEFAULT_LEASE_TTL_MINUTES)))
        clean_state = "ready" if str(state or "").strip().lower() == "ready" else "in_use"
        now = now_ts if now_ts is not None else time.time()
        now_iso = datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
        exp_iso = datetime.fromtimestamp(now + ttl * 60.0, tz=timezone.utc).isoformat()

        with self._lock:
            with file_lock(get_data_dir() / ".gpu_leases.lock"):
                leases = self._load_locked()
                existing = leases.get(ep)
                if existing and not self._is_expired(existing, now):
                    cur_owner = str(existing.get("owner") or "")
                    cur_state = str(existing.get("state") or "in_use")
                    if cur_state == "in_use" and cur_owner and cur_owner != clean_owner and not force:
                        raise RuntimeError(
                            f"实例 {session or ep} 已被其他 Agent 占用（owner={cur_owner}, "
                            f"shard={existing.get('shard_index', 1)}/{existing.get('shard_total', 1)}, "
                            f"到期 {existing.get('expires_at', '')}）。请改用其他实例或传入 force=True 接管。"
                        )

                entry = {
                    "endpoint": ep,
                    "runtime_name": (runtime_name or (existing or {}).get("runtime_name") or "").strip(),
                    "session": (session or (existing or {}).get("session") or ep).strip(),
                    "account_id": normalize_account_id(account_id)
                    or normalize_account_id((existing or {}).get("account_id")),
                    "hardware": (hardware or (existing or {}).get("hardware") or "GPU").strip(),
                    "owner": clean_owner,
                    "state": clean_state,
                    "shard_index": s_idx,
                    "shard_total": s_tot,
                    "note": (note or "").strip()[:160],
                    "ttl_minutes": ttl,
                    "acquired_at": (
                        str(existing.get("acquired_at"))
                        if (existing and existing.get("owner") == clean_owner and existing.get("acquired_at"))
                        else now_iso
                    ),
                    "heartbeat_at": now_iso,
                    "expires_at": exp_iso,
                }
                leases[ep] = entry
                self._save_locked(leases)
                return {"ok": True, "lease": self._format_view(entry, now)}

    def renew_lease(
        self,
        endpoint: str,
        *,
        owner: str,
        ttl_minutes: int = DEFAULT_LEASE_TTL_MINUTES,
        note: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        ep = (endpoint or "").strip()
        clean_owner = (owner or "").strip()[:64]
        if not ep or not clean_owner:
            raise ValueError("续期租约需要同时提供 endpoint 与 owner")
        ttl = max(MIN_LEASE_TTL_MINUTES, min(MAX_LEASE_TTL_MINUTES, int(ttl_minutes or DEFAULT_LEASE_TTL_MINUTES)))
        now = now_ts if now_ts is not None else time.time()

        with self._lock:
            with file_lock(get_data_dir() / ".gpu_leases.lock"):
                leases = self._load_locked()
                existing = leases.get(ep)
                if not existing or self._is_expired(existing, now):
                    raise RuntimeError(f"未找到实例 {ep} 的有效租约，请先重新申请 (action='acquire')")
                if str(existing.get("owner") or "") != clean_owner:
                    raise RuntimeError(
                        f"无法续期：实例 {ep} 当前归属 {existing.get('owner')}，与请求者 {clean_owner} 不一致"
                    )
                existing["ttl_minutes"] = ttl
                existing["heartbeat_at"] = datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
                existing["expires_at"] = datetime.fromtimestamp(now + ttl * 60.0, tz=timezone.utc).isoformat()
                if note is not None:
                    existing["note"] = str(note).strip()[:160]
                leases[ep] = existing
                self._save_locked(leases)
                return {"ok": True, "lease": self._format_view(existing, now)}

    def release_lease(
        self,
        endpoint: str,
        *,
        owner: str = "",
        force: bool = False,
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        ep = (endpoint or "").strip()
        clean_owner = (owner or "").strip()
        if not ep:
            raise ValueError("请提供要释放租约的 endpoint")
        now = now_ts if now_ts is not None else time.time()

        with self._lock:
            with file_lock(get_data_dir() / ".gpu_leases.lock"):
                leases = self._load_locked()
                existing = leases.get(ep)
                if not existing:
                    return {"ok": True, "endpoint": ep, "released": False}
                if not self._is_expired(existing, now) and not force:
                    cur_owner = str(existing.get("owner") or "").strip()
                    if cur_owner and cur_owner != clean_owner:
                        raise RuntimeError(
                            f"拒绝释放：实例 {ep} 当前由 {cur_owner} 持有，请使用一致的 owner 或 force=True"
                        )
                leases.pop(ep, None)
                self._save_locked(leases)
                return {"ok": True, "endpoint": ep, "released": True, "previous_owner": existing.get("owner")}

    def claim_shard(
        self,
        *,
        owner: str,
        available_runtimes: list[dict[str, Any]],
        shard_total: int = 2,
        preferred_hardware: str = "",
        account_id: str = "",
        note: str = "",
        ttl_minutes: int = DEFAULT_LEASE_TTL_MINUTES,
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        """Claim an available GPU from the shared pool and assign the next free shard index (1..4)."""
        clean_owner = (owner or "").strip()[:64]
        if not clean_owner:
            raise ValueError("请提供 Agent 标识 owner")
        s_tot = max(1, min(MAX_SHARDS, int(shard_total or 2)))
        want_hw = (preferred_hardware or "").strip().upper()
        if want_hw == "NONE":
            want_hw = "CPU"
        norm_acct = normalize_account_id(account_id)
        now = now_ts if now_ts is not None else time.time()

        with self._lock:
            with file_lock(get_data_dir() / ".gpu_leases.lock"):
                leases = self._load_locked()
                # Prune expired globally
                leases = {ep: e for ep, e in leases.items() if not self._is_expired(e, now)}

                # Build eligible candidate pool (exclude CPU unless explicitly requested)
                candidates: list[dict[str, Any]] = []
                for rt in available_runtimes:
                    ep = str(rt.get("endpoint") or "").strip()
                    if not ep:
                        continue
                    hw = str(rt.get("hardware") or "CPU").strip().upper()
                    if hw in ("CPU", "NONE", "") and want_hw != "CPU":
                        continue
                    if want_hw and hw != want_hw:
                        continue
                    if norm_acct:
                        rt_acct = normalize_account_id(rt.get("account_id"))
                        if rt_acct and rt_acct != norm_acct:
                            continue
                    candidates.append(rt)

                candidate_eps = {str(rt.get("endpoint") or "").strip() for rt in candidates}

                # Scope used shard indices strictly to live in_use leases within this candidate pool
                used_shards = {
                    int(e.get("shard_index") or 1)
                    for ep, e in leases.items()
                    if ep in candidate_eps
                    and e.get("state") == "in_use"
                    and int(e.get("shard_total") or 1) == s_tot
                }
                free_shard = next((idx for idx in range(1, s_tot + 1) if idx not in used_shards), None)
                if free_shard is None:
                    raise RuntimeError(f"1–{s_tot} 卡分片槽位已全部分配完毕，请等待已有 Agent 释放租约")

                # Pick first runtime that is unleased or marked 'ready' (never overwrite caller's existing in_use shard)
                chosen = None
                for rt in candidates:
                    ep = str(rt.get("endpoint") or "").strip()
                    cur = leases.get(ep)
                    if cur is None or cur.get("state") == "ready":
                        chosen = rt
                        break

                if chosen is None:
                    hw_hint = f" ({want_hw})" if want_hw else ""
                    raise RuntimeError(
                        f"当前共享卡池中没有空闲可分配的实例{hw_hint}（共 {len(candidates)} 台符合条件的活跃实例，均已被占用）"
                    )

                ep = str(chosen["endpoint"]).strip()
                ttl = max(MIN_LEASE_TTL_MINUTES, min(MAX_LEASE_TTL_MINUTES, int(ttl_minutes or DEFAULT_LEASE_TTL_MINUTES)))
                now_iso = datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
                exp_iso = datetime.fromtimestamp(now + ttl * 60.0, tz=timezone.utc).isoformat()
                entry = {
                    "endpoint": ep,
                    "runtime_name": str(chosen.get("runtime_name") or "").strip(),
                    "session": str(chosen.get("name") or ep).strip(),
                    "account_id": normalize_account_id(chosen.get("account_id")) or norm_acct,
                    "hardware": str(chosen.get("hardware") or "GPU").strip(),
                    "owner": clean_owner,
                    "state": "in_use",
                    "shard_index": free_shard,
                    "shard_total": s_tot,
                    "note": (note or f"Shard {free_shard}/{s_tot}").strip()[:160],
                    "ttl_minutes": ttl,
                    "acquired_at": now_iso,
                    "heartbeat_at": now_iso,
                    "expires_at": exp_iso,
                }
                leases[ep] = entry
                self._save_locked(leases)
                return {
                    "ok": True,
                    "shard_index": free_shard,
                    "shard_total": s_tot,
                    "lease": self._format_view(entry, now),
                }

    def check_mutation_allowed(
        self,
        endpoint: str,
        *,
        caller_owner: str = "",
        force: bool = False,
        action_label: str = "停止/重启",
        account_id: str = "",
        now_ts: Optional[float] = None,
    ) -> None:
        """Guard stop/restart calls so one subagent never kills another agent's actively leased GPU."""
        if force:
            return
        ep = (endpoint or "").strip()
        if not ep:
            return
        now = now_ts if now_ts is not None else time.time()
        clean_caller = (caller_owner or "").strip()
        norm_acct = normalize_account_id(account_id)

        def _norm_rn(val: Any) -> str:
            s = str(val or "").strip().lstrip("/")
            if not s:
                return ""
            return s if s.startswith("runtimes/") else f"runtimes/{s}"

        target_rn = _norm_rn(ep)
        with self._lock:
            with file_lock(get_data_dir() / ".gpu_leases.lock"):
                leases = self._load_locked()
                matches: list[dict[str, Any]] = []
                direct = leases.get(ep)
                if direct is not None:
                    matches.append(direct)
                else:
                    for cand in leases.values():
                        if not isinstance(cand, dict):
                            continue
                        if norm_acct:
                            cand_acct = normalize_account_id(cand.get("account_id"))
                            if cand_acct and cand_acct != norm_acct:
                                continue
                        cand_ep = str(cand.get("endpoint") or "").strip()
                        cand_sess = str(cand.get("session") or "").strip()
                        cand_rn = _norm_rn(cand.get("runtime_name"))
                        if (
                            cand_ep == ep
                            or (cand_sess and cand_sess == ep)
                            or (cand_rn and target_rn and cand_rn == target_rn)
                        ):
                            matches.append(cand)
                for entry in matches:
                    if not entry or self._is_expired(entry, now):
                        continue
                    if str(entry.get("state") or "in_use") != "in_use":
                        continue
                    holder = str(entry.get("owner") or "").strip()
                    if not holder or holder == clean_caller:
                        continue
                    shard_txt = (
                        f" [分片 {entry.get('shard_index', 1)}/{entry.get('shard_total', 1)}]"
                        if int(entry.get("shard_total") or 1) > 1
                        else ""
                    )
                    raise RuntimeError(
                        f"操作被多 Agent GPU 租约锁拦截：实例 {entry.get('session') or ep} 当前正由 "
                        f"owner='{holder}'{shard_txt} 独占使用（备注：{entry.get('note') or '无'}，"
                        f"租约到期 {entry.get('expires_at') or '未知'}）。"
                        f"如需{action_label}，请传入相同的 owner='{holder}'，或显式传 force=True 强制操作。"
                    )

    def clear_endpoint(self, endpoint: str) -> None:
        ep = (endpoint or "").strip()
        if not ep:
            return
        try:
            self.release_lease(ep, force=True)
        except Exception:
            pass

    def clear_for_account(self, account_id: str) -> int:
        """Remove all leases scoped to a specific account (e.g. during sign-out cleanup)."""
        norm_acct = normalize_account_id(account_id)
        if not norm_acct:
            return 0
        with self._lock:
            with file_lock(get_data_dir() / ".gpu_leases.lock"):
                leases = self._load_locked()
                remaining = {
                    ep: entry
                    for ep, entry in leases.items()
                    if normalize_account_id(entry.get("account_id")) != norm_acct
                }
                removed = len(leases) - len(remaining)
                if removed > 0:
                    self._save_locked(remaining)
                return removed
