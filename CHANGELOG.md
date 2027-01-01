# Changelog

## v1.1.0 (2027-01-01)
- **Cloud Auto-Stop Watchdog & Cost Breakers**:
  - In-VM self-destruct watchdog (`colab_watchdog`) surviving IDE close/Mac sleep, with `+2h` extension, Keep Plan pre-stop sync, and local Spending Cap / Balance Floor hard stops.
- **Detached Long Jobs & Local Telemetry Parsing**:
  - Cloud-side background execution bypassing the 180s MCP timeout (`colab_job_start`, `colab_job_logs`, `colab_job_stop`) with local regex parsing for `tqdm`, Epoch, Loss, Auto-ETA, SVG Loss charts, and highlighted error lines.
- **Advanced GPU Sniper**:
  - Min VRAM guard (rejecting A100 40GB downgrades), priority fallback queue (`H100 -> A100 -> L4 -> T4:highmem`), anti-duplicate allocation reconciliation on network timeouts, scheduled start (`start_at`), and post-acquire `init_script`.
- **ControlMaster No-TUN SSH & Local Port Forwarding**:
  - Multi-account no-TUN OpenSSH `ProxyCommand` bridge (`colab_ssh_config`) with Ed25519 key management and multiplexed local port forwarding (`colab_port_forward`) for TensorBoard, Gradio, vLLM, and ComfyUI.
- **Proxy Engine Hardening & macOS TUN / `auto_local` Discovery**:
  - Single-threaded `SSL-Safe` pump for `https://` upstream proxies, absolute-URI plain-HTTP forwarding, `agy-powertools` pipe-spec & `proxyEnabled: false` fixes, `netstat -rn -f inet` TUN route detection, ephemeral local Clash port discovery (`auto_local`), and session pool rotation on proxy change.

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
