---
name: colabhub
description: All-in-one macOS Google Colab workbench, zero-browser DriveFS (read-only & cross-account), GPU sniper, 4-minute background keep-alive daemon, cloud auto-stop watchdog, detached jobs, SSH port forwarding, and no-TUN proxy manager for Antigravity. Use whenever the user wants to open ColabHub, inspect CU balance/VRAM/region/idle countdown/90-day expiry, switch accounts, queue/snipe a scarce GPU/TPU, toggle or trigger silent WebSocket keep-alive, run Python/Shell/Jupyter Notebooks on Colab, run detached background training jobs, transfer files, mount/unmount/heal Google Drive, or configure SSH port forwarding.
---

# Antigravity-ColabHub Guide

`Antigravity-ColabHub` combines official `google-colab-cli` OAuth (macOS Keychain multi-account, zero GCP setup), official Colab Public API (`v1beta/runtimes`), native Antigravity MCP App UI, zero-browser DriveFS mounting (native read-only + cross-account shared Drive with refresh tokens kept strictly in macOS Keychain), direct execution/file/notebook workflows, 4-minute cross-account silent WebSocket keep-alive, browser-assisted & headless GPU sniper queues, a zero-dependency pure-Python HTTP/HTTPS/SOCKS5 + WebSocket no-TUN proxy engine (with `agy-powertools` smart backoff), and SHA-256 verified hot updates.

> Note: Proxy settings, OS Keychain secrets, OAuth / DriveFS login, remote file editing, embedded SSH PTY terminal, and hot-update installation are App-Only (`visibility: ["app"]`) for security isolation — call `open_colabhub` when the user wants to configure those in the dashboard.
>
> Backward compatibility: v1.4.0 consolidates 34 Agent tools into **15 slim tools** to cut context token overhead by >50%. Set `COLABHUB_LEGACY_TOOLS=1` only if external scripts still call legacy pre-v1.4 tool names.

## Available Agent Tools (15 Tools)

### Dashboard, Status, Accounts & Billing
- `open_colabhub()`: Opens the interactive native **ColabHub** MCP App dashboard (side pane & sidebar).
- `colab_status(action="overview"|"switch_account"|"ledger"|"ledger_history"|"ledger_export"|"set_billing", account="", all_accounts=False, refresh_pricing=False, check_update=False, days=14, day_of_month=0, monthly_grant_units=0, hardware="", stop_reason="", date_from="", date_to="", search="", limit=50, offset=0, export_format="csv"|"json", verbose=False)`:
  - `overview` (default): Compact CU balance, live burn rate, active runtimes, keep-alive/API/DriveFS/proxy status (pass `verbose=True` for 90-day expiry, eligible lists, and full multi-account breakdown).
  - `switch_account`: List all connected Keychain accounts or switch active account by email/label.
  - `ledger`: Persistent CU billing summary (today / 7d / 30d totals, active vs. idle breakdown, 14d daily trend, archive count).
  - `ledger_history` / `ledger_export`: Query or export (UTF-8-BOM CSV / JSON) the unlimited append-only machine usage archive (`${PLUGIN_DATA}/logs/usage/sessions.jsonl`), including hardware profile (`gpu_name`, `gpu_vram_total_gb`, `region`/`zone`), peak VRAM / peak & avg GPU utilization / peak temp / peak RAM, exact start/end timestamps, and filters by hardware/account/stop_reason/date/keyword.
  - `set_billing`: Set monthly CU grant day (`1–31`, or `0` for auto-detect) and monthly quota.

### Runtime Lifecycle, Public API & Kernel / Keep-Alive
- `colab_runtime(action="create"|"inspect"|"stop"|"web_url"|"api_status"|"api_init"|"check_specs"|"set_backend"|"reset_quota_project", session="", accelerator="CPU", name="", high_mem=False, init_kernel=True, work_dir="", packages=None, env=None, startup_code="", backend="auto", project_id="", account="", owner="", force=False)`:
  - Lifecycle: `create`, `inspect` (GPU/VRAM/util/temp/RAM/region/CUDA/PyTorch), `stop` (lease-protected), `web_url`.
  - Public API (`v1beta/runtimes`): `api_status`, `api_init` (zero-`gcloud` free GCP quota project + enable API), `check_specs` (`/v1beta/runtimespecs`), `set_backend` (`auto|public|tunnel`), `reset_quota_project`.
- `colab_kernel(action="restart"|"interrupt"|"keepalive", session="", enabled=None, trigger=True, account="", owner="", force=False)`:
  - `restart` / `interrupt` (lease-protected), or `keepalive` (toggle/trigger 4-minute cross-account silent WebSocket keep-alive: idle kernels get `_agy_keepalive = 1`, busy kernels get `kernel_info_request`).

### Direct Execution, Notebooks, Packages & Detached Long Jobs
- `run_colab_code(code="", file_path="", session="", accelerator="", high_mem=False, auto_create=True, auto_stop=False, timeout=180, save_images_dir="", env=None, account="", owner="", force=False)`
- `run_colab_shell(command, session="", accelerator="", high_mem=False, auto_create=True, auto_stop=False, timeout=180, cwd="", account="", owner="", force=False)`
- `run_colab_notebook(notebook_path, session="", accelerator="", high_mem=False, auto_create=True, auto_stop=False, in_place=True, output_path="", cell_indices=None, stop_on_error=True, timeout=300, save_images_dir="", account="", owner="", force=False)`
- `install_colab_packages(packages=None, requirements_file="", session="", timeout=300, account="", owner="", force=False)`: Installs packages via `uv`/`pip` on an active runtime (lease-protected; call `colab_runtime(action="create")` first if no runtime exists).
- `colab_job(action="start"|"logs"|"stop", job_id="", code="", command="", file_path="", label="", session="", accelerator="", high_mem=False, auto_create=True, auto_stop_on_complete=False, tail_lines=120, offset_bytes=0, account="", owner="", force=False)`: Detached background jobs in `/tmp/colabhub_jobs/<job_id>/` (>2 min workloads) with 0-LLM-Token tqdm/Epoch progress, Auto-ETA, Loss curves, and error highlights.

### Remote Files & Zero-Browser Google DriveFS
- `colab_files(action="list"|"upload"|"download"|"delete", path="/content", local_path="", remote_path="", session="", use_rsync=None, account="", owner="", force=False)`: Operates on an active VM; large files/directories automatically use ControlMaster SSH `rsync --partial`.
- `colab_drive(action="mount"|"unmount"|"status"|"heal"|"confirm"|"cancel"|"cleanup_blank_notebooks", session="", mount_path="/content/drive", mode="auto"|"dfs"|"official", read_only=None, drive_account="", purge_state=False, force_remount=False, job_id="", account="", dry_run=True, file_ids=None)`:
  - **Zero-Browser DriveFS** (`mode="auto"` when Drive account is authorized once in the ColabHub Accounts drawer, or `mode="dfs"`): keeps refresh tokens strictly in macOS Keychain (`colabhub-drive-accounts`), serves short-lived tokens over ControlMaster Reverse SSH (`-R`, zero tokens on VM disk) with automatic memory-only token-push fallback refreshed by the 4-min keep-alive loop.
  - **Native Read-Only (`read_only=True`)**: passes DriveFS `--features=...,read_only_mode:true` to prevent training scripts or agents from modifying/deleting cloud files.
  - **Cross-Account Shared Drive (`drive_account="..."`)**: mount storage account B's large Drive onto compute account A's paid GPU.
  - **Official fallback (`mode="official"` or unconfigured `auto`)**: `mount` -> user Allow -> `confirm`.
  - **Safe `unmount` & `heal`**: always checks `/proc/mounts` before cleaning mountpoint (never `rm -rf` over a live FUSE mount); pass `purge_state=True` with `heal`/`mount` to reset corrupt DriveFS sqlite metadata.
  - **Safe Blank Notebook Cleanup (`action="cleanup_blank_notebooks"`)**: reuses authorized DriveFS credentials over Drive API v3 to scan only `My Drive/Colab Notebooks/` non-trashed `Untitled*.ipynb` files, strictly verifying 0 cells or empty cells with no outputs/attachments. Defaults to `dry_run=True` preview; pass `dry_run=False` (and optional `file_ids=[...]`) after confirmation to move verified blank notebooks to Google Drive Trash (`trashed=true`, never permanent delete), with live TOCTOU re-verification right before trashing.

### GPU Sniper, Watchdog/Daemon, SSH & GPU Leases
- `colab_sniper(mode="web"|"poll"|"all", action="status"|"start"|"stop"|"adopt_now"|"resume"|"pair_extension"|"logs"|"export_logs", accelerator="A100", fallback_accelerators="", high_mem=False, min_vram_gb=0.0, auto_reject_low_vram=False, interval=30, poll_interval=8, account="", accounts="", session_name="", start_at="", off_peak_mode="off"|"adaptive"|"offpeak_only", init_script="", init_auto_stop=False, max_runtime_minutes=None, idle_stop_minutes=None, spending_cap_cu=None, keep_paths="", keep_dest_dir="", keep_local_dir="", auto_mount_drive=False, drive_mount_path="/content/drive", drive_read_only=None, drive_account="", drive_mode="auto", auto_launch_chrome=True, log_hardware="", log_level="", log_search="", log_limit=200, log_offset=0)`:
  - `mode="web"`: native Colab Web allocation + local `127.0.0.1` Webhook & Chrome MV3 companion extension (`pair_extension`, `start`, `stop`, `adopt_now`, `resume`), with off-peak smart cadence (`off_peak_mode`), `start_at="next_offpeak"|"next_prime"`, post-adopt auto DriveFS mount, watchdog guardrails, and detached job launch (`init_auto_stop`).
  - `mode="poll"`: headless Public API `v1beta` sniper with Min-VRAM guard, fallback chain, multi-account rotation (`accounts="all"`), off-peak smart scheduling (`off_peak_mode="adaptive"|"offpeak_only"`, `start_at="next_offpeak"|"next_prime"`), post-acquire auto DriveFS mount (`auto_mount_drive`, `drive_read_only`, `drive_account`), watchdog preset (`max_runtime_minutes`, `idle_stop_minutes`, `spending_cap_cu`, `keep_paths`, `keep_local_dir`), detached job (`init_script` + `init_auto_stop`), 429 backoff, and automatic standalone daemon handoff when Antigravity closes.
  - `action="logs"|"export_logs"`: query or export full append-only per-chip sniper logs persisted under `${PLUGIN_DATA}/logs/sniper/<CHIP>.jsonl` and `all.jsonl` (filter by `log_hardware`, `mode="all"|"poll"|"web"`, `log_level`, `log_search`, with pagination).
- `colab_watchdog(action="status"|"configure"|"extend"|"cancel_shutdown"|"disable"|"daemon_status"|"daemon_start"|"daemon_stop"|"reload", session="", account="", max_runtime_minutes=None, idle_stop_minutes=None, extend_hours=2.0, snooze_minutes=30, spending_cap_cu=None, balance_floor_cu=None, keep_paths=None, keep_dest_dir=None, keep_local_dir=None, interval_seconds=240, owner="", force=False)`: Cloud VM auto-stop watchdog (60s cancel buffer, Quiet Hours, Keep Plan Drive/local backup), CU hard limits, standalone offline daemon (takes over keep-alive, cost breakers, headless API sniper, zero-browser DriveFS, SSH forwards & detached job completion alerts when Antigravity closes), and ~150ms zero-restart MCP hot reload.
- `colab_ssh(action="config"|"forward_list"|"forward_start"|"forward_stop"|"forward_stop_all", session="", remote_port=None, local_port=None, label="", identity="", write_ssh_config=False, account="", force=False)`: ControlMaster OpenSSH config (auto-Ed25519, Keychain + no-TUN proxy) and multiplexed local port forwarding (`6006`, `7860`, `8000`, `8188`, `8888`).
- `colab_gpu_lease(action="list"|"acquire"|"renew"|"release"|"claim_shard", endpoint_or_name="", owner="", shard_index=1, shard_total=1, preferred_hardware="", note="", ttl_minutes=120, force=False, account="")`: Shared GPU pool ownership & 1–4 card sharding across concurrent subagents.

## Workflow Tips
1. Check `colab_status(action="overview", all_accounts=True)` first to confirm CU balance, active runtimes, and proxy/DriveFS/keep-alive health.
2. When a scarce GPU (`A100` / `H100` / `G4`) isn't immediately available, offer `colab_sniper(mode="web", ...)` or `colab_sniper(mode="poll", action="start", ...)`; once acquired, run code/notebooks directly on that runtime.
3. **Zero-Extension Web Sniping via `chrome-devtools` MCP** (when `chrome-devtools` is connected and the user prefers not to load the companion extension):
   - First arm the backend watcher with `colab_sniper(mode="web", action="start", accelerator="<GPU>", auto_launch_chrome=False, min_vram_gb=..., max_runtime_minutes=...)`.
   - Use `chrome-devtools` `list_pages` to locate an open `colab.research.google.com` notebook tab (or `new_page` on `https://colab.research.google.com/#create=true`).
   - Use `take_snapshot` / `click` (or `evaluate_script` traversing Shadow DOM) to open Runtime → Change runtime type → select GPU → Save → Connect.
   - Strictly obey safety gates: if Google sign-in or a CAPTCHA / "verify you are human" challenge appears, stop immediately and ask the user to complete it manually in Chrome.
   - Once connected, call `colab_sniper(mode="web", action="adopt_now", ...)` to adopt the GPU, verify VRAM, inject Keychain secrets, and arm Watchdog.
4. Keep-alive & runtime logs are written to `${PLUGIN_DATA}/logs/colabhub.log`; full per-chip sniper queue archives live in `${PLUGIN_DATA}/logs/sniper/<CHIP>.jsonl` and `all.jsonl`.
