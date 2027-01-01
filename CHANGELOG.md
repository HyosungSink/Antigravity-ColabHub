# Changelog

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
