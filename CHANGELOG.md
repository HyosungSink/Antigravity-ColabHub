# Changelog

## v1.2.0 (2027-01-01)
- **OS Keychain Secrets Vault & Zero-Leak Scrubbing (P1-1)**:
  - Encrypted secret storage in OS Keyring via strictly UI-only `app_secrets` (`visibility: ["app"]`, never exposed to LLM).
  - Silent in-memory injection into new Colab runtimes and detached long jobs (never written to VM disk), with full-chain secret scrubbing across outputs, logs, and errors.
- **Persistent CU Ledger & 14-Day Trend Analytics (P1-2)**:
  - Persistent `cu_ledger.json` recording dual-rail CU spend, active vs. idle consumption breakdown, stop reasons, and today/7d/30d summaries via `colab_cu_ledger`, plus a 14-day stacked SVG chart on the Overview tab.
- **Standalone Daemon & Zero-Restart MCP Hot-Reload Supervisor (P1-3)**:
  - Detached local daemon (`server/daemon.py`, `colab_daemon`) with `flock` singleton lock, running keep-alive/breakers/ledger even when Antigravity is closed and exiting cleanly when 0 runtimes remain.
  - Zero-restart stdio supervisor (`server/supervisor.py`) caching MCP `initialize` handshake and hot-swapping updated worker processes without dropping IDE connections or SSH tunnels.
- **Single-Account Proxy Failover Pool & `auto_local` Clash Discovery (P1-4)**:
  - `proxy_fallback_urls` pool with automatic 60-second circuit-breaking cooldown and failover.
  - Automatic ephemeral local Clash port discovery (`auto_local`) when TUN and system proxy are off, falling back seamlessly to direct when closed.
- **Keep Plan Local Mac Pull-Back & In-Place Google Drive FUSE Self-Healing (P1-5)**:
  - `keep_local_dir` support to pull runtime artifacts directly to a local Mac directory before watchdog/breaker shutdown.
  - `mount_colab_drive(action="heal")` in-place FUSE recovery without losing GPU VRAM or runtime state.
  - Fixed CPU-only VM watchdog idle detection using `/proc/stat` and Jupyter kernel busy state.
- **Route 1 Browser Web Sniper & Local Web Adopt Bridge**:
  - Added `server/web_sniper_bridge.py` (`127.0.0.1` authenticated loopback bridge with strict CORS allowlist and persistent token), `colab_web_sniper` MCP tool, native dashboard Route 1 mode, and built-in lightweight Chrome MV3 companion extension (`extension/`).
  - Out-of-the-box compatible with manual browser connects, `colab-gpu-grabber` custom webhooks, and companion extension bidirectional sync; automatically adopts new browser GPUs with VRAM guard, in-memory Keychain secrets injection, Watchdog auto-deploy, and detached `init_script`, while strictly pausing on any login or CAPTCHA prompt for manual user action.
- **Online Documentation Site**:
  - Built complete PyTorch-style documentation site with authentic Google Colab amber palette and GitHub Pages CI/CD (`docs/`, `.github/workflows/docs.yml`).

## v1.1.0 (2027-01-01)
- **Cloud Auto-Stop Watchdog & Cost Breakers (P0-1)**:
  - In-VM self-destruct watchdog (`colab_watchdog`) surviving IDE close/Mac sleep, with `+2h` extension, Keep Plan pre-stop sync, and local Spending Cap / Balance Floor hard breakers.
- **Detached Long Jobs & 0-Token Telemetry (P0-2)**:
  - Cloud-side background execution bypassing the 180s MCP timeout (`colab_job_start`, `colab_job_logs`, `colab_job_stop`) with zero-token local regex parsing for `tqdm`, Epoch, Loss, Auto-ETA, SVG Loss charts, and highlighted error lines.
- **Advanced GPU Sniper (P0-3)**:
  - Min VRAM guard (rejecting A100 40GB downgrades), priority fallback queue (`H100 -> A100 -> L4 -> T4:highmem`), anti-duplicate allocation reconciliation on network timeouts, scheduled start (`start_at`), and post-acquire `init_script`.
- **ControlMaster No-TUN SSH & Local Port Forwarding (P0-4)**:
  - Multi-account no-TUN OpenSSH `ProxyCommand` bridge (`colab_ssh_config`) with Ed25519 key management and multiplexed local port forwarding (`colab_port_forward`) for TensorBoard, Gradio, vLLM, and ComfyUI.
- **Proxy Engine Deep Hardening & macOS TUN Detection**:
  - Single-threaded `SSL-Safe` pump for `https://` upstream proxies, absolute-URI plain-HTTP forwarding, `agy-powertools` pipe-spec & `proxyEnabled: false` fixes, `netstat -rn -f inet` TUN route detection, and session pool rotation on proxy change.

## v1.0.0 (2027-01-01)
- Initial release of **Antigravity-ColabHub**:
  - Official `google-colab-cli` OAuth + OS Keyring (macOS Keychain) multi-account storage with zero GCP project setup.
  - Native Antigravity MCP App dashboard (`aux_pane` + `global` entrypoints, light/dark host theming).
  - Live CU balance, hourly burn rate, 90-day FIFO expiry estimation, 3-tier dynamic pricing catalog, live `/api/colab/resources` + deep hardware/region probe (GPU model, VRAM, util, temp, GCP zone/region, CUDA/PyTorch), and 90-min idle countdown.
  - Direct streaming console (interrupt, inline chart preview, persistent history), cloud file browser, cell-by-cell `.ipynb` runner, and official `credentials-propagation` Google Drive mount.
  - 4-minute independent cross-account silent WebSocket keep-alive daemon (default ON; idle: `_agy_keepalive = 1`, busy: `kernel_info_request`).
  - 15–300s background GPU/TPU/CPU sniper queue with automatic HTTP 429 / `Retry-After` backoff, rolling logs, and macOS desktop notifications.
  - Zero-dependency pure-Python HTTP/HTTPS/SOCKS5 + RFC 6455 WebSocket no-TUN proxy engine with authenticated loopback relay, `agy-powertools` smart backoff, and local proxy auto-detection.
  - One-click SHA-256 verified hot updater with trusted GitHub host allowlist, Zip Slip guard, and dirty Git worktree protection.
