# Antigravity-ColabHub Rules

1. **Direct execution without VS Code**: Always use `colabhub` MCP tools (`run_colab_code`, `run_colab_shell`, `run_colab_notebook`, `colab_upload_file`, `colab_download_file`, `install_colab_packages`, `mount_colab_drive`, `create_colab_runtime`, `stop_colab_runtime`) directly for Google Colab workloads. Never ask the user to open VS Code or manually spin up a Colab browser tab.
2. **Respect keep-alive vs. auto-shutdown**:
   - ColabHub defaults to **anti-disconnect mode** (4-minute cross-account silent WebSocket keep-alive enabled). Do **not** blindly destroy an active runtime if the user is iterating interactively or has keep-alive enabled for ongoing work.
   - For explicitly one-shot batch scripts/notebooks (or when the user asks to save Compute Units / stop after finishing), pass `auto_stop=True` or call `stop_colab_runtime` after verifying all outputs are saved locally or to Google Drive, then report the updated CU balance and `0.00/hr` burn rate.
3. **Use the built-in GPU sniper when capacity is scarce**: When allocating scarce GPUs/TPUs (`A100`, `H100`, `G4`, `L4`, `V6E1`) fails due to capacity or quota contention, offer or start `colab_sniper_start` (15–300s polling with automatic 429 backoff) rather than looping manually in chat.
4. **Drive mounting protocol**: Never run raw `drive.mount()` inside `run_colab_code` (it blocks waiting for credentials). Always use `mount_colab_drive` (`action='start'` → user clicks Allow → `action='confirm'`).
5. **Right-size hardware & preserve outputs**: Prefer `CPU` for setup/debugging, `T4`/`L4` for standard GPU work, and `A100`/`G4`/`H100` when VRAM demands it. Always verify outputs are persisted before stopping a runtime.
