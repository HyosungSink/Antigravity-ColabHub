---
name: colabhub
description: All-in-one macOS Google Colab workbench, GPU sniper, 4-minute background keep-alive daemon, cloud auto-stop watchdog, detached jobs, SSH port forwarding, and no-TUN proxy manager for Antigravity. Use whenever the user wants to open ColabHub, inspect CU balance/VRAM/region/idle countdown/90-day expiry, switch accounts, queue/snipe a scarce GPU/TPU, toggle or trigger silent WebSocket keep-alive, run Python/Shell/Jupyter Notebooks on Colab, run detached background training jobs, transfer files, mount/heal Google Drive, or configure SSH port forwarding.
---

# Antigravity-ColabHub Guide

`Antigravity-ColabHub` combines official `google-colab-cli` OAuth (macOS Keychain multi-account, zero GCP setup), native Antigravity MCP App UI, direct execution/file/Drive workflows, 4-minute cross-account silent WebSocket keep-alive, browser-assisted & headless GPU sniper queues, a zero-dependency pure-Python HTTP/HTTPS/SOCKS5 + WebSocket no-TUN proxy engine (with `agy-powertools` smart backoff), and SHA-256 verified hot updates.

> Note: Proxy settings, OS Keychain secrets, OAuth login, and hot-update installation are App-Only (`visibility: ["app"]`) for security isolation — call `open_colabhub` when the user wants to edit those in the dashboard.

## Available Tools

### Dashboard, Accounts & Monitoring
- `open_colabhub`: Opens the interactive native **ColabHub** MCP App dashboard (side pane & sidebar).
- `get_colab_status(refresh_pricing=False, check_update=False, account="", all_accounts=False)`: Returns CU balance, live burn rate, 90-day FIFO expiry, 3-tier dynamic pricing catalog, active runtimes (RAM/GPU VRAM/temp/util/region/idle countdown/CUDA/PyTorch), keep-alive stats, sniper status, and proxy routing status.
- `colab_accounts_switch(account="")`: Lists all connected Keychain accounts with live balances, or switches the active account by email or label.
- `set_billing_day(day_of_month, monthly_grant_units=0, account="")`: Sets monthly CU grant day (`1–31`, or `0` for auto-detect) and monthly quota.

### Direct Execution, Files & Google Drive
- `run_colab_code(code="", file_path="", session="", accelerator="", high_mem=False, auto_create=True, auto_stop=False, timeout=180, save_images_dir="", env=None, account="")`
- `run_colab_shell(command, session="", accelerator="", high_mem=False, auto_create=True, auto_stop=False, timeout=180, cwd="", account="")`
- `run_colab_notebook(notebook_path, session="", accelerator="", high_mem=False, auto_create=True, auto_stop=False, in_place=True, output_path="", cell_indices=None, stop_on_error=True, timeout=300, save_images_dir="", account="")`
- `install_colab_packages(packages=None, requirements_file="", session="", accelerator="", high_mem=False, auto_create=True, timeout=300, account="")`
- `mount_colab_drive(action="start", session="", job_id="", mount_path="/content/drive", account="")`: Official Colab `credentials-propagation` Drive mount (`start` → browser Allow → `confirm`), plus `action="heal"` for in-place Drive FUSE stale-mount self-healing without restarting the GPU kernel.
- `colab_list_files(path="/content", session="", account="")`, `colab_upload_file(local_path, remote_path="", session="", accelerator="", high_mem=False, auto_create=True, account="")`, `colab_download_file(remote_path, local_path="", session="", account="")`, `colab_delete_file(remote_path, session="", account="")`
- `colab_cu_ledger(days=14, account="")`: Query persistent CU billing ledger (today / 7d / 30d totals, active vs. idle waste breakdown, daily trends, and session stop reasons).
- `colab_public_api(action="status", backend="auto", project_id="", account="")`: Manage official Colab Public API (`v1beta/runtimes`) dual engine and zero-`gcloud` free GCP Quota Project (`x-goog-user-project`), plus `/v1beta/runtimespecs` eligibility pre-check.
- `colab_gpu_lease(action="list", endpoint_or_name="", owner="", shard_index=1, shard_total=1, preferred_hardware="", note="", ttl_minutes=120, force=False, account="")`: Coordinate shared GPU pool ownership and 1–4 card sharding across concurrent subagents so sibling agents never stop or restart each other's active GPUs.
- `colab_daemon(action="status", interval_seconds=240)`: Start/stop the standalone IDE-independent background keep-alive & cost-breaker daemon (auto-exits when 0 runtimes are active) or trigger zero-restart MCP hot reload (`action="reload"`).

### Runtime Lifecycle, Background Keep-Alive, Watchdog & GPU Sniper
- `create_colab_runtime`, `inspect_colab_runtime`, `restart_colab_kernel`, `interrupt_colab_kernel`, `stop_colab_runtime`, `get_colab_web_url`
- `colab_runtime_keepalive(enabled=None, trigger=True, account="")`: Toggle 4-minute cross-account silent WebSocket keep-alive (idle kernels receive `_agy_keepalive = 1`, busy kernels receive `kernel_info_request`), and/or trigger an immediate heartbeat sweep.
- `colab_watchdog(action="status", session="", account="", max_runtime_minutes=None, idle_stop_minutes=None, extend_hours=2.0, snooze_minutes=30, spending_cap_cu=None, balance_floor_cu=None, keep_paths=None, keep_dest_dir=None, keep_local_dir=None)`: Deploy/extend (`+2h`)/cancel_shutdown (`+30m` 60s pre-shutdown buffer)/disable cloud-side Colab VM auto-stop watchdog (survives client close/sleep, enforces Quiet Hours, syncs `keep_paths` to Drive/local Mac before stopping) and local CU hard limits (`spending_cap_cu`, `balance_floor_cu`).
- `colab_web_sniper(action="status", accelerator="A100", fallback_accelerators="", high_mem=False, min_vram_gb=0.0, auto_reject_low_vram=False, poll_interval=8, extension_interval=30, account="", session_name="", start_at="", init_script="", max_runtime_minutes=None, idle_stop_minutes=None, spending_cap_cu=None, keep_paths="", keep_dest_dir="", keep_local_dir="", auto_launch_chrome=True)`: Browser-side GPU sniping (native Colab Web allocation) + local `127.0.0.1` authenticated Webhook & built-in Chrome MV3 companion extension (`extension/`). Supports one-click zero-copy auto-pairing (`action="pair_extension"` or `action="start"` with `auto_launch_chrome=True`, automatically waking Chrome, syncing port/token via one-time `/pair#nonce`, opening a Colab notebook tab, and starting/stopping remotely). Auto-adopts browser GPUs with VRAM guard, in-memory Keychain secrets injection, Watchdog & init script; supports `adopt_now`, `resume`, `rotate_token`.
- `colab_sniper_start(accelerator, high_mem=False, interval=30, account="", session_name="", fallback_accelerators="", min_vram_gb=0.0, accounts="", start_at="", init_script="")`: Start headless CLI GPU sniper with Min VRAM Guard (e.g. `min_vram_gb=80` to reject downgraded A100 40GB), multi-GPU priority fallback (`"A100,L4"`), multi-account rotation (`accounts="all"`), Anti-Duplicate timeout reconciliation, scheduled start (`"02:30"`), post-acquire init script, and automatic 429 backoff.
- `colab_sniper_status()` / `colab_sniper_stop()`: Inspect or stop the active CLI sniper queue.

### Detached Long Jobs (0-Token Telemetry) & Direct SSH / Port Forwarding
- `colab_job_start(code="", command="", file_path="", label="", session="", accelerator="", high_mem=False, auto_create=True, auto_stop_on_complete=False, account="")`: Launch detached background training/inference jobs directly on the Colab VM (`/tmp/colabhub_jobs/<job_id>/`), returning immediately without hitting the 180s sync timeout.
- `colab_job_logs(job_id="", tail_lines=120, offset_bytes=0, account="")`: List detached jobs or inspect tail/offset logs with 0-LLM-Token parsed tqdm/Epoch progress, Auto-ETA, Loss/Val-Loss curve series, and error-line highlights.
- `colab_job_stop(job_id, account="")`: Terminate a detached job process group cleanly.
- `colab_ssh_config(session="", account="", identity="", write_ssh_config=False, force=False)`: Generate ControlMaster OpenSSH command & `~/.ssh/config` stanza (auto-Ed25519 key, multi-account Keychain + no-TUN proxy bridge).
- `colab_port_forward(action="list", remote_port=None, local_port=None, session="", account="", label="", force=False)`: Multiplex TensorBoard (`6006`), Gradio (`7860`), vLLM/OpenAI (`8000`), ComfyUI (`8188`), Jupyter (`8888`) or custom ports to `127.0.0.1` over one ControlMaster tunnel.

## Workflow Tips
1. Check `get_colab_status(all_accounts=True)` first to confirm CU balance, active runtimes, and proxy/keep-alive health.
2. When a scarce GPU (`A100` / `H100` / `G4`) isn't immediately available, offer `colab_web_sniper` (browser-side allocation with one-click Chrome extension auto-pairing) or `colab_sniper_start` (headless CLI / Public API `v1beta`); once acquired, run code/notebooks directly on that runtime.
3. **Zero-Extension Web Sniping via `chrome-devtools` MCP** (when the user has the `chrome-devtools` plugin connected to Chrome and prefers not to load the companion extension):
   - First arm the backend handoff watcher with `colab_web_sniper(action="start", accelerator="<GPU>", auto_launch_chrome=False, min_vram_gb=..., max_runtime_minutes=...)` so baseline endpoints are recorded without opening `/pair`.
   - Use `chrome-devtools` `list_pages` to locate an open `colab.research.google.com` notebook tab (if only the landing page `https://colab.research.google.com/` or no tab is open, call `new_page` on `https://colab.research.google.com/#create=true`).
   - Use `take_snapshot` / `click` (or `evaluate_script` traversing Shadow DOM) on that Colab notebook tab to open Runtime → Change runtime type → pick the target GPU (`H100` / `A100` / `L4` / `G4` / `T4`) → Save → click Connect.
   - Strictly obey safety gates: if Google sign-in or a CAPTCHA / "verify you are human" challenge appears, stop immediately and ask the user to complete it manually in Chrome.
   - As soon as the notebook shows connected (or right after clicking Connect), call `colab_web_sniper(action="adopt_now", ...)` so ColabHub seamlessly adopts the GPU, verifies real VRAM, injects Keychain secrets in-memory, and arms the Cloud Watchdog.
4. Keep-alive & sniper logs are written to `${PLUGIN_DATA}/logs/colabhub.log`.
