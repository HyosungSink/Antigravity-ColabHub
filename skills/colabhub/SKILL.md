---
name: colabhub
description: All-in-one Google Colab workbench, GPU sniper, 4-minute background keep-alive daemon, and no-TUN proxy manager for Antigravity. Use whenever the user wants to open ColabHub, inspect CU balance/VRAM/region/idle countdown/90-day expiry, switch accounts, queue/snipe a scarce GPU/TPU, toggle or trigger silent WebSocket keep-alive, run Python/Shell/Jupyter Notebooks on Colab, transfer files, mount Google Drive, configure no-TUN proxy, or check/install plugin updates.
---

# Antigravity-ColabHub Guide

`Antigravity-ColabHub` combines official `google-colab-cli` OAuth (Keychain multi-account, zero GCP setup), native Antigravity MCP App UI, direct execution/file/Drive workflows, 4-minute cross-account silent WebSocket keep-alive, 15–300s GPU sniper queue with 429 backoff, a zero-dependency pure-Python HTTP/HTTPS/SOCKS5 + WebSocket no-TUN proxy engine (with `agy-powertools` smart backoff), and one-click SHA-256 verified hot updates.

## Available Tools

### Dashboard, Accounts & Monitoring
- `open_colabhub`: Opens the interactive native **ColabHub** MCP App dashboard (side pane & sidebar).
- `get_colab_status(refresh_pricing=False, check_update=False, account="", all_accounts=False)`: Returns CU balance, live burn rate, 90-day FIFO expiry, 3-tier dynamic pricing catalog, active runtimes (RAM/GPU VRAM/temp/util/region/idle countdown/CUDA/PyTorch), keep-alive stats, sniper status, and proxy routing status.
- `colab_accounts_switch(account="")`: Lists all connected Keychain accounts with live balances, or switches the active account by email or label.
- `set_billing_day(day_of_month, monthly_grant_units=0)`: Sets monthly CU grant day (`1–31`, or `0` for auto-detect) and monthly quota.

### Direct Execution, Files & Google Drive
- `run_colab_code(code="", file_path="", session="", accelerator="", high_mem=False, auto_create=True, auto_stop=False, timeout=180, save_images_dir="", env=None, account="")`
- `run_colab_shell(command, session="", accelerator="", high_mem=False, auto_create=True, auto_stop=False, timeout=180, cwd="", account="")`
- `run_colab_notebook(notebook_path, session="", accelerator="", high_mem=False, auto_create=True, auto_stop=False, in_place=True, output_path="", cell_indices=None, stop_on_error=True, timeout=300, save_images_dir="", account="")`
- `install_colab_packages(packages, requirements_file="", session="", accelerator="", high_mem=False, auto_create=True, timeout=300, account="")`
- `mount_colab_drive(action="start", session="", job_id="", mount_path="/content/drive", account="")`: Official Colab `credentials-propagation` Drive mount (`start` → browser Allow → `confirm`).
- `colab_list_files`, `colab_upload_file`, `colab_download_file`, `colab_delete_file`

### Runtime Lifecycle, Background Keep-Alive & GPU Sniper
- `create_colab_runtime`, `inspect_colab_runtime`, `restart_colab_kernel`, `interrupt_colab_kernel`, `stop_colab_runtime`, `get_colab_web_url`
- `colab_runtime_keepalive(enabled=None, trigger=True, account="")`: Toggle 4-minute cross-account silent WebSocket keep-alive (idle kernels receive `_agy_keepalive = 1`, busy kernels receive `kernel_info_request`), and/or trigger an immediate heartbeat sweep.
- `colab_sniper_start(accelerator, high_mem=False, interval=30, account="")`: Start background GPU/TPU/CPU auto-queue (15–300s interval, automatic 429 backoff, auto-stops & probes specs on acquisition).
- `colab_sniper_status()`: Inspect sniper queue attempts, backoff ETA, acquired runtime, and rolling logs.
- `colab_sniper_stop()`: Stop the active sniper queue immediately.

## Workflow Tips
1. Check `get_colab_status(all_accounts=True)` first to confirm CU balance, active runtimes, and proxy/keep-alive health.
2. When a scarce GPU (`A100` / `H100` / `G4`) isn't immediately available, start `colab_sniper_start` and check `colab_sniper_status`; once acquired, run code/notebooks directly on that runtime.
3. Keep-alive & sniper logs are written to `${PLUGIN_DATA}/logs/colabhub.log`.
