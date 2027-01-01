# Changelog

## v1.7.7 (2027-01-01)
- **Fix `FAILED_PRECONDITION` Soft-Throttle Misclassification, Raise Cooldown Cap to 30m, and Persist Backoff Across Reloads (`server/sniper.py`, `server/daemon.py`, `ui/src/views/sniper.ts`, `ui/src/types.ts`)**:
  - **Stop Mislabeling `gRPC code=9 (FAILED_PRECONDITION / HTTP 412)` as Plain Stockout**: `_is_public_api_stockout()` now returns `False` for outer `FAILED_PRECONDITION` (`code=9` / `412`) even when Google's inner backend text contains `generic::resource_exhausted ... [NO_RUNTIMES]`, and `_format_sniper_attempt_error()` prioritizes `429` and `FAILED_PRECONDITION` ahead of `code=8` stockout so logs show the true raw Google rejection and dynamic-cooldown warning instead of contradictory "no inventory" text.
  - **Extend Dynamic Cooldown Ceiling from 180s to 30 Minutes (`1800s`)**: `compute_precondition_cooldown_seconds()` now escalates `30s -> 60s -> 120s -> 300s (5m) -> 600s (10m) -> 900s (15m) -> 1800s (30m)` on consecutive 0-active `FAILED_PRECONDITION` rejections (and `compute_backoff_seconds()` honors explicit `Retry-After` headers up to `1800s`), preventing 3-minute probes from continuously renewing Google's soft-cooldown window.
  - **Persist Cooldown Streak & Remaining Wait Window Across Hot-Reloads and Daemon Handoffs**: Persists `consecutive_zero_precondition`, `backoff_seconds`, `next_attempt_at`, and `last_attempt_started_at` in `sniper_state.json`, reconciles them on lock takeover, and waits out the remaining cooldown (`resume_wait_dt`) on `restore_from_disk()` instead of resetting back to 30s and immediately firing.
  - **Prevent Daemon False Takeover During ~1s MCP Hot-Reloads**: Added a `12s` grace period (`DAEMON_SNIPER_TAKEOVER_GRACE_SEC`) in `server/daemon.py` before the standalone daemon hijacks the sniper queue when MCP briefly restarts, eliminating reload double-firing.
  - **Accurate Sniper Cooldown Banner**: Exposed `consecutive_zero_precondition` in `sniper.get_status()` so `ui/src/views/sniper.ts` accurately distinguishes `412 FAILED_PRECONDITION` dynamic cooldown from HTTP `429` backoff.

## v1.7.6 (2027-01-01)
- **Single-Row Merged Overview Header (`ui/src/views/overview.ts`, `ui/src/styles.css`)**:
  - Merged the **Hub Status Strip** (4m background keep-alive toggle, Ping Now, heartbeat count, Public API badge, Quiet Hours, proxy route, live GPU Sniper pill) directly into the **Compute Quota Overview** card header row alongside the account title and auto-refresh indicator, eliminating the redundant sparse status bar above the card while wrapping cleanly on narrow panes.

## v1.7.5 (2027-01-01)
- **Prominent Top Hub Status Bar on Overview (`ui/src/views/overview.ts`, `ui/src/styles.css`)**:
  - Moved the **Hub Status Strip** (4m background keep-alive toggle, Ping Now, heartbeat count, Public API badge, Quiet Hours, proxy route, and live GPU Sniper status pill) to the top of the **Overview** page directly above **Compute Quota Overview**, styled as a crisp top surface bar for immediate visibility.

## v1.7.4 (2027-01-01)
- **Compact Machine Usage History Table (`ui/src/views/history.ts`, `ui/src/styles.css`)**:
  - Removed verbose random session IDs from the first column (**Hardware** now shows only the hardware badge, optional `High-RAM` tag, and region/account subtext, while preserving the full session ID on cell hover and in CSV/JSON exports).
  - Prevented `High-RAM` and stop-reason badges from line-wrapping (`white-space: nowrap`) and allowed hardware peak metrics to wrap gracefully so all 6 columns (**Hardware**, **Time Window**, **Duration**, **CU Spend**, **Hardware & Peak Load**, **Stop Reason**) fit cleanly without horizontal clipping.

## v1.7.3 (2027-01-01)
- **Machine Usage History Data Table & Filter Bar Polish (`ui/src/views/history.ts`, `ui/src/styles.css`)**:
  - Replaced the centered stacked card rows in **Usage & Billing** with a full-width, structured 6-column data table (**Hardware / Session**, **Time Window**, **Duration**, **CU Spend**, **Hardware & Peak Load**, **Stop Reason**) featuring tabular-nums alignment, truncated long endpoint IDs with hover tooltips, sticky-style header tint, hover row highlighting, and semantic stop-reason badges.
  - Styled `.text-input` / `.input-xs` date and search controls, aligned filter-bar height to `28px`, fixed date-preset active state highlighting (`All` / `Today` / `7d` / `30d`), and fixed `.usage-totals-strip` to use valid `--card-tray-bg` / `--card-border` theme tokens.

## v1.7.2 (2027-01-01)
- **Dedicated Usage & Billing Tab and Streamlined Overview (`ui/src/views/history.ts`, `ui/src/views/overview.ts`, `ui/src/views/console.ts`, `ui/src/app.ts`, `ui/src/types.ts`, `ui/src/styles.css`)**:
  - Added a dedicated 4th top-level tab **Usage & Billing (`使用记录与账单`)** powered by `ui/src/views/history.ts`, separating the 14-day CU Billing Ledger (with 4 KPI tiles and stacked Active/Idle bar chart) and the always-expanded unlimited **Machine Usage History** viewer (chip/account/stop-reason/date/keyword filters, matched totals, hardware & load telemetry peaks, `+50`/`+200` pagination, and CSV/JSON export) out of the Overview page.
  - Moved the **Cloud Runtime launch / configuration** section (`+ 新建服务器` and quick-config hardware chips) from Overview into the top of the **Console & SSH (`控制台与终端`)** tab; clicking `启动` on any hardware card in Overview now jumps directly to Console with that hardware pre-selected in the configurator.
  - Overview (`监控与实例`) now stays compact and focused strictly on Compute Quota KPIs, Hub Status, and the 4×2 Hardware & Pricing grid when idle, only showing the **Active Cloud Runtimes** card when one or more cloud VMs are actually running.

## v1.7.1 (2027-01-01)
- **Overview Layout, KPI Semantics & Machine Card Contrast Polish (`ui/src/views/overview.ts`, `ui/src/styles.css`)**:
  - Expanded `.shell` from `960px` to full-width responsive layout (`max-width: 1560px`) and switched **Hardware & Pricing** to a balanced **4-column grid** (`4×2` for all 8 models) on wide views (`>=1040px`), eliminating wasted side margins and bottom orphan cards while scaling smoothly down to 3/2/1 columns in narrow side panes.
  - Removed the meaningless horizontal progress bars from the **Active Runtimes** and idle **Burn Rate** KPI cards, replacing them with discrete active-runtime chips (`G4 · 12.35/hr`, or idle status chip) and real today / 7-day CU spend summaries.
  - Strengthened visual boundaries between machine cards, KPI tiles, active runtime cards, and usage history rows using explicit `--card-border` / `--card-tray-bg` / `--card-surface` tokens immune to ultra-faint host border variables in both Light and Dark themes.

## v1.7.0 (2027-01-01)
- **Full Machine Usage History Archive, Hardware/Load Profiling & Short-Session Capture (`server/cu_ledger.py`, `server/server.py`, `server/agent_tools.py`, `server/daemon.py`, `server/web_sniper_bridge.py`, `extension/content.js`, `extension/background.js`, `ui/src/views/overview.ts`, `ui/src/app.ts`)**:
  - **Unlimited Append-Only Usage Archive (Zero Truncation)**: Appends every finalized machine session permanently to `<PLUGIN_DATA>/logs/usage/sessions.jsonl` (`0o600`, cross-process `file_lock` safe, with O(1) `index.json` summary and automatic one-time idempotent migration from legacy `cu_ledger.json`).
  - **Sticky Hardware Profile & Load Telemetry Peaks**: Captures and persists real GPU model (`gpu_name`), total VRAM (`gpu_vram_total_gb`), RAM (`ram_total_gb`), datacenter region/zone (`region`, `zone`, `location_label`), `peak_vram_used_gb`, `peak_gpu_util_pct`, `avg_gpu_util_pct`, `peak_gpu_temp_c`, and `peak_ram_used_gb` across heartbeats and `inspect` probes, plus granular watchdog stop reasons (`watchdog_deadline`, `watchdog_idle`, `spending_cap`, `balance_floor`, `quiet_hours`).
  - **Short-Session Capture & Second-Level Start/End Accuracy**:
    - Records exact creation/adoption timestamps on `colab_runtime(create)` and API/Web Sniper acquisitions (`exact_colabhub` / `exact_web`), and automatically back-anchors externally discovered VMs to Jupyter `/api/status` `started` timestamps (`exact_jupyter`).
    - Added a passive read-only Colab Web lifecycle monitor in `extension/content.js` & `extension/background.js` posting connect/disconnect/tab-close transitions to `POST /api/usage-event`, capturing even `<45s` Colab Web sessions that open and close between API polls (`stop_reason="web_disconnect"`).
    - Added a lightweight adaptive usage watcher (`30s` active / `45s` idle) in `server/server.py` so non-extension browser sessions are discovered quickly and GPU VRAM/utilization peaks are sampled densely.
  - **Interactive History Panel & CSV/JSON Export**: Added `colab_status(action="ledger_history"|"ledger_export")` and upgraded the Overview CU Ledger card into an interactive **Machine Usage History** viewer with per-chip quick filters, account/stop-reason/date-range/keyword filters, matched totals summary, pagination (`+50` / `+200`), and one-click UTF-8-BOM CSV & JSON export.

## v1.6.9 (2027-01-01)
- **Instant-Open Dashboard & Deep Startup/Refresh Performance Optimization (`server/server.py`, `server/agent_tools.py`, `server/auth_adapter.py`, `server/runtime_manager.py`, `server/updater.py`, `ui/src/app.ts`, `ui/src/styles.css`, `ui/build.mjs`)**:
  - **Instant-Open Stale-While-Revalidate + Single-Flight Coalescing (`5.3–13.5s -> ~12 ms` first paint)**: Persists scrubbed cloud snapshots in memory + `<data_dir>/dashboard_cache.json` (`0o600`, zero secrets); `open_colabhub()` now returns cached cloud state overlaid with 100% live local state in `~12–15 ms` and starts a single-flight background live refresh that the UI's follow-up `colab_status(action="overview")` joins automatically with zero duplicate API calls.
  - **Eliminated `~1.37s` Wasted `get_user_email()` HTTP Call**: Prefers locally stored account email / `resolved_aid` before hitting Google's OAuth `userinfo` endpoint on cold start or hourly token refresh.
  - **Parallelized Cloud API Waterfall & Warm TLS Pooling**: Runs `fetch_raw_ccu_info()` and `list_assignments_with_retry()` concurrently on a persistent worker pool with dedicated per-slot keep-alive `AuthorizedSession`s (`pool_slot="ccu"` / `"assignments"`), cutting warm live refresh time from `~5.9s` to `~1.8s`.
  - **Pooled, Parallel & Cached Jupyter Telemetry (`~3.5s -> 0 ms` warm)**: Reuses keep-alive proxy sessions in `fetch_jupyter_telemetry()`, fetches `/api/status` and `/api/colab/resources` in parallel (skipping unused `/api/kernels` in dashboard snapshots), and serves fresh/cached VM telemetry immediately with non-blocking async background refresh.
  - **Instant Local Mutations (`~12 ms`)**: Purely local actions (settings save, language switch, secrets vault edits, watchdog policy/extend/cancel, daemon start/stop, sniper start/stop, GPU lease acquire/renew/release, SSH port forwards) reuse recent cached cloud state (`<120s`) while recomputing 100% live local state (`renewal`, `hardware_catalog`, `preferences`, `alerts`, `watchdog`, `sniper`, `gpu_leases`, `proxy`).
  - **Non-Blocking Update Checks, Keychain Token Cache & Fast MCP Startup**: Added `non_blocking=True` stale-while-revalidate to `check_for_updates()`, 60s write-through in-memory Keychain token caching (`auth_adapter`), in-memory `dashboard.html` resource caching (`0.03 ms`), deferred non-critical startup restores (`warm_secrets_cache`, SSH/Drive restore, log backfill, startup update notify) off the `mcp.run()` critical path, CSS minification in `ui/build.mjs`, and a smooth shimmer skeleton + non-blocking topbar `Syncing...` pill in `ui/src/app.ts`.

## v1.6.8 (2027-01-01)
- **Full-Codebase Deep Audit Remediation (48 Verified P0/P1/P2 Fixes across Backend, Extension, UI, Tests, Packaging & Docs)**:
  - **File & DriveFS Data Safety (`server/file_transfer.py`, `server/agent_tools.py`, `server/drive_mount.py`)**:
    - Prevented `colab_files(action="delete"|"download")` from silently defaulting to `"/content"` when `remote_path` is omitted; hardened `delete_file()` against deleting `/`, system dirs, `/content`, or mounted Google Drive paths.
    - Hardened DriveFS `normalize_mount_path()`, checked descendant mounts in `_in_mounts()`, replaced unconditional `shutil.rmtree(_mp)` with empty-directory `os.rmdir()`, fixed `already_mounted` teardown/lie on mismatched `read_only`/`drive_account`, moved `heal_mount()` `MyDrive` probe inside the 8s timeout subprocess, persisted `-R` reverse forward `local_port` with ControlMaster recycle on stale port bind, and closed remote log FDs with `with open(...)`.
  - **Sniper, Public API & GPU Lease Integrity (`server/public_api.py`, `server/sniper.py`, `server/web_sniper_bridge.py`, `server/gpu_leases.py`, `server/detached_jobs.py`, `server/quota_project.py`)**:
    - Stopped `DualEngineClient.unassign()` from swallowing timeouts/network errors in `public` mode; blocked fallback to `/tun/m/assign` after `POST /v1beta/runtimes` was dispatched; fixed `_is_uncertain_network_error()` for HTTP `503 Service Unavailable`; fixed Public API HTTP `429` rate-limit detection vs `RESOURCE_EXHAUSTED` stockouts; fixed self-referential `raise exc from exc`.
    - Closed all 4 GPU lease bypasses (`colab_watchdog` empty `session=""`, `colab_job(start)` accelerator target check, `check_mutation_allowed()` matching `runtime_name` & `session`, and `adopt_now()` refusing to stop/mutate managed or leased VMs); added dual-key (`endpoint` + `runtime_name`) protection in `WebSniperManager` baseline/downgrade guards; fixed multi-target Round 13 abort with ineligible specs, cross-process `sniper_state.json` `run_uuid` locking, in-process `stop()`/`start()` worker races, atomic CAS in `invalidate_quota_project()`, `on_extension_pause_human()` persistence, `:highmem` reload preservation, secret scrubbing in state/bridge logs, and `LocalWebBridgeServer` HTTP/1.1 timeouts & locking.
  - **Daemon, Keep-Alive, SSH, Watchdog, Supervisor & Updater (`server/daemon.py`, `server/ssh_tunnel.py`, `server/ssh_bridge.py`, `server/keepalive.py`, `server/watchdog.py`, `server/supervisor.py`, `server/updater.py`, `server/secrets_vault.py`, `server/auth_adapter.py`, `server/runtime_manager.py`, `server/notifications.py`)**:
    - Fixed `SecretScrubbingFilter` redaction for `logger.exception()`/`exc_info=True` tracebacks; centralized test-safe macOS notifications in `server/notifications.py` across `watchdog`, `detached_jobs`, and `updater`.
    - Added `file_lock` read-modify-write merging for `ssh_forwards.json` and `drive_mounts.json` so MCP/Daemon never clobber each other; kept MCP post-sweep DriveFS token refresh running when daemon is alive; set `stdout_fd` non-blocking in `ssh_bridge.py`; fixed busy-kernel keep-alive timeouts, canonical `account_id` in `start_forward()`, Watchdog 60s cancel-buffer reload at deadline + `keep_local_dir` in synthetic views, `supervisor.py` hot-swap generation guard & `MAX_CRASH_BURST` error synthesis, `colab_sniper(mode="all")` status/stop, `updater.py` preserving `tests`/`screenshots`/`.env.*`/git-tracked files, `resolve_or_create_session()` `runtime_name` matching, and `list_assignments_with_retry()` timeout cleanup.
  - **Chrome Companion Extension & Dashboard UI (`extension/content.js`, `extension/background.js`, `ui/src/app.ts`, `ui/src/views/sniper.ts`, `ui/src/views/console.ts`, `ui/src/styles.css`)**:
    - Fixed Round 2+ disabled `Save` button deadlock in `selectHardwareInDialog()`, `resolveBackendHwHint()` using `newHardwares`/`downgradedHardwares` instead of baseline `activeHardwares`, `confirmTerminateSessionDialog()` nested Shadow DOM exclusion, `V2-8` & generic `"TPU"` downgrade handling, logged-out Chrome `accounts.google.com` tab leak guard, `runIdleHeartbeat()` `tickInFlight`/`adopting` races, and `dismissInformationalDialog()` visibility + Traditional Chinese labels.
    - Fixed dashboard self-lockout on `"dashboard-user"` GPU leases across 6 UI actions, `pollConsoleJob()` & `pollSniperStatus()` render/focus/scroll preservation, Detached Jobs live row updates, stale account/Drive draft clearing, and Light/Dark status color contrast + undefined `--warn-fg`.
  - **Test Isolation, CI Packaging & Docs (`server/tests/conftest.py`, `scripts/package_release.py`, `.github/workflows/*.yml`, `docs/**/*.md`, `extension/README.md`)**:
    - Isolated pytest completely from `~/.gemini`, macOS Keychain, live port `19731`, Chrome launches, `osascript`, and `/tmp/ch-ssh-*` sockets (53 new regression tests; **157 passed**).
    - Added `node --check extension/pair.js` to CI/Release, `EXT_VERSION` + `server/uv.lock` checks to `package_release.py`, and migrated all 11 VitePress doc pages to consolidated v1.4+ MCP tool names and updated architecture/config specs.

## v1.6.7 (2027-01-01)
- **Preserve Raw Google `FAILED_PRECONDITION` (`code=9` / HTTP `412`) Errors & Zero-Active Cooldown (`server/public_api.py`, `server/sniper.py`, `server/engine_utils.py`)**:
  - Stopped blindly translating every Public API gRPC `code = 9` (`FAILED_PRECONDITION`) or HTTP `412` into `"账号已达同时运行实例数量上限"`: now extracts and preserves Google's raw `op.error.message` and `google.rpc.ErrorInfo.reason`, only raising `TooManyAssignmentsError` when Google explicitly reports a concurrency/session limit while still printing Google's exact raw error string in sniper logs and UI alerts.
  - Added zero-active precondition diagnostics & progressive cooldown (`compute_precondition_cooldown_seconds`: `30s -> 60s -> 120s -> 180s`) when Google rejects allocation with `FAILED_PRECONDITION` despite `0` active API runtimes, preventing tight 30s loops against temporary Google cooldowns or lingering web sessions.
  - Added pytest notification suppression (`COLABHUB_DISABLE_NOTIFICATIONS=1` / `PYTEST_CURRENT_TEST`) so unit tests never pop real macOS desktop notifications.

## v1.6.6 (2027-01-01)
- **Clearer Sniper UI Copy & High-RAM Rate Scaling (`ui/src/views/sniper.ts`, `server/pricing.py`)**:
  - Replaced jargony fallback queue labels (`伴生扩展顺位回退队列（可选）` / `优先级回退队列（可选）`) with plain, self-explanatory `备选显卡（可选）` (`Fallback GPUs (Optional)`) and explicit placeholder guidance (`留空只抢目标卡，可填如 G4,A100`).
  - Prevented uncalibrated High-RAM reference rates in `build_merged_catalog()` from displaying lower than a higher live-calibrated Standard rate (e.g. when `A100:Standard` is live-calibrated to `9.59 CU/hr`, uncalibrated `A100:High-RAM` scales proportionally instead of falling back to the stale `~6.77 CU/hr` reference).

## v1.6.5 (2027-01-01)
- **Automatic "Manage Sessions" (`管理会话`) Self-Cleanup & Connected-Downgrade Anti-Misclick Guard (`extension/content.js`, `extension/background.js`, `server/web_sniper_bridge.py`)**:
  - Upgraded `"Too many sessions"` (`会话太多`) handling in `extension/content.js` to click **`管理会话` (`Manage sessions`)** and automatically terminate safe-to-clean sessions (current sniping tab's non-target session, `Untitled*.ipynb` / `未命名*.ipynb` scratch sessions, and unnamed downgraded GPU rows) — confirming secondary prompts and closing the dialog cleanly so sniping resumes automatically without manual intervention, while strictly protecting custom-named user notebooks and any session already running an allowed target GPU.
  - Upgraded `getConnectWidgetMeta()` / `isRuntimeConnected()` to inspect `<colab-connect-button>` `aria-label` / `title` / tooltip attributes in addition to visible text, catching downgraded GPUs (`L4`, `T4`, `A100`) even after Colab's bottom-left snackbar auto-dismisses.
  - Exposed `backend_downgraded_hardwares` from `WebSniperManager.get_extension_state()` into `extension/background.js` -> `content.js` (`backendHints`), and added an explicit anti-misclick guard (`if (conn.connected)` before `openChangeRuntimeDialog()`) so the extension **never** opens Change Runtime Type or misclicks on top of an already-connected downgraded GPU — immediately disconnecting & deleting it (or waiting for backend confirmation) instead.
  - Added `confirmRuntimeChangeDialog()` after clicking `Save` in `selectHardwareInDialog()` so Colab's `"Changing runtime type will terminate your current session"` confirmation modal never stalls a round.

## v1.6.4 (2027-01-01)
- **Web Sniper Silent GPU Downgrade Auto-Release & "Too Many Sessions" Recovery (`extension/content.js`, `extension/background.js`, `server/web_sniper_bridge.py`)**:
  - Detected Colab Web's silent GPU downgrade snackbar (`"所选的 GPU 类型不可用。您现在已连接到 A100/L4/T4。"` / `"The selected GPU type is unavailable. You are now connected to ..."`) and non-target active runtimes in `extension/content.js`; automatically disconnects and deletes the unwanted downgraded runtime on the sniping tab via `"Disconnect and delete runtime"` (`断开连接并删除运行时`) while still accepting cards listed in the user's configured fallback queue.
  - Prioritized `"Too many sessions"` (`会话太多`) and backend error dialog detection **before** `isRuntimeConnected().connecting` so Colab's lingering top-right `"正在连接"` badge can no longer mask blocking modals and deadlock the extension.
  - Added backend defense-in-depth `WebSniperManager.cleanup_downgraded_runtimes()` inside both the 8s watch loop and extension heartbeat recovery (`recovered_downgraded`), automatically releasing newly-spawned unprotected non-target downgraded GPUs while strictly safeguarding pre-existing `baseline_endpoints`, ColabHub-managed `StateStore` sessions, and active `GpuLeaseManager` leases.
  - Added smart auto-recovery vs. safe pause in `extension/background.js` (`tooManySessionsStreak`): automatically recovers and retries when a downgraded session is freed, or safely pauses with a desktop notification if user-owned external sessions genuinely hold all Colab session slots; also prevents spawning duplicate `Untitled*.ipynb` tabs while a Colab tab is still loading.

## v1.6.3 (2027-01-01)
- **Web Sniper Delayed Failure (`previous_miss`) Tracking & Per-Round Logging (`extension/content.js`, `extension/background.js`, `server/web_sniper_bridge.py`)**:
  - Preserved delayed `"Cannot connect to GPU backend"` / quota dialog details when dismissing `staleErr` at the start of the next round in `extension/content.js` instead of silently dropping the previous round's failure, and applied 180s backoff when delayed quota warnings appear.
  - Added `pendingAttempt` tracking in `extension/background.js` so async 15–30s Colab Web allocations that fail before the next 30s tick (whether via stale error dialog or silent revert to disconnected) emit `previous_miss` cleanly, while `waiting` ticks no longer inflate round counters and periodic idle keepalive pings (`heartbeat_only: true`) never spam logs.
  - Updated `WebSniperManager.on_extension_heartbeat()` to record both delayed `previous_miss` and per-round `attempting`/`retry`/`waiting` progress (deduplicated per `(hardware, attempt, status)`) into the 7-day stock release heatmap, live Web Sniper logs, `web_sniper_state.json`, and the full per-chip JSONL archive.

## v1.6.2 (2027-01-01)
- **Full Per-Chip Persistent Sniper Queue Log Archive (`server/sniper_logs.py`, `server/sniper.py`, `server/web_sniper_bridge.py`, `server/agent_tools.py`, `ui/src/views/sniper.ts`)**:
  - Replaced the 60-entry truncation limit with a full, append-only JSONL archive under `<PLUGIN_DATA>/logs/sniper/` (`all.jsonl` plus dedicated per-chip archives such as `H100.jsonl`, `G4.jsonl`, `A100.jsonl`, `L4.jsonl`, `T4.jsonl`, `V6E1.jsonl`, `V5E1.jsonl`, `CPU.jsonl`, `0o600`, cross-process `file_lock` safe across MCP Server and Standalone Daemon, with automatic secret scrubbing and O(1) `index.json` counters).
  - Archived every chip's attempts and outcomes across both Headless API Sniper (including every chip in multi-target fallback chains) and Web Sniper (including Chrome companion extension miss reports), surviving chip switches, hot reloads, restarts, and offline daemon handoffs.
  - Added one-time idempotent startup migration (`backfill_from_hub_log()`) importing earlier `[sniper]` / `[web_sniper]` entries from `logs/colabhub.log` so existing rounds are preserved.
  - Added `colab_sniper(action="logs"|"export_logs", mode="all"|"poll"|"web", log_hardware=..., log_level=..., log_search=..., log_limit=..., log_offset=...)` and an interactive **Full Archive** viewer in the Sniper dashboard with per-chip quick pills, mode/level/keyword filters, newest-first pagination (`+200` / `+1000`), path copy, and chronological `.log` export.
- **Dashboard Visual Redesign (Komodo Neutral Light/Dark + Vast.ai Hardware Pricing Cards, `ui/src/views/overview.ts`, `ui/src/styles.css`, `ui/src/app.ts`)**:
  - Adopted a cohesive shadcn/ui zinc surface hierarchy (`#FAFAFA` / `#FFFFFF` light, `#09090B` / `#111114` dark) with Colab warm amber (`#E37400`) as the single restrained brand accent, eliminating rainbow pill clutter and fixing light-mode log box contrast.
  - Redesigned **Hardware & Pricing** into a responsive 3-column equal-height card grid with `All / GPU / TPU / CPU` segmented filters, clean architecture & full VRAM labels (zero truncation), real 7-day heatmap mini sparklines, tabular hero `CU/hr` pricing, and direct one-click **Launch** / **Snipe** actions.
  - Upgraded the top quota KPI trio, active runtime `System Info` bar + dark-ink resource meter cards (VRAM / RAM / Disk), and the 14-day CU Ledger chart to full-width hairline-divided Komodo styling.

## v1.6.1 (2027-01-01)
- Preserved caller-supplied timezone (`now_dt.tzinfo`) in `evaluate_off_peak_window()` and `next_off_peak_start()` on UTC CI runners.

## v1.6.0 (2027-01-01)
- **Off-Peak Smart Sniping & Global GPU Supply Tide (`server/sniper_heatmap.py`, `server/sniper.py`, `server/web_sniper_bridge.py`, `server/agent_tools.py`, `ui/src/views/sniper.ts`)**:
  - Added timezone-aware GCP/Colab diurnal supply window intelligence (`evaluate_off_peak_window`, `compute_adaptive_interval`, `next_off_peak_start`) anchored in UTC and automatically formatted for the user's local timezone (e.g. Beijing `07:00–10:00` + weekends as Prime Off-Peak, `04:00–16:00` as Off-Peak, and `16:00–04:00` as EU/US Work Peak), fused with self-learning 7-day rolling heatmap overrides (auto-boosting any locally proven `>=20%` hit-rate hour to Prime Off-Peak).
  - Added `off_peak_mode` (`"off" | "adaptive" | "offpeak_only"`) to both Headless API Sniper (`mode="poll"`) and Web Sniper (`mode="web"`):
    - `adaptive`: automatically slows polling to `90–300s` during EU/US workday peaks to preserve quota and avoid HTTP 429, and boosts polling up to `15s` during Prime Off-Peak release windows.
    - `offpeak_only`: automatically sleeps through EU/US peak hours without burning attempts and wakes automatically at the start of the next off-peak window (with 48h resume/daemon staleness allowance for overnight & multi-day unattended sniping).
  - Added magic `start_at` shortcuts (`"next_offpeak"` and `"next_prime"`), a live Global GPU Supply Tide banner with one-click preset buttons (`Use Adaptive Off-Peak`, `Schedule Prime`), and human-readable overnight countdowns in the Sniper UI.

## v1.5.0 (2027-01-01)
- **Full Cross-Reload & Offline Continuity (DriveFS, SSH Forwards, Detached Jobs & Standalone Daemon Takeover)**:
  - **DriveFS Persistence & Self-Healing (`server/drive_mount.py`)**: Persists active Drive mount state (`drive_mounts.json`, `0o600`, zero OAuth tokens on disk) across hot reloads and IDE restarts, automatically re-attaching Mac-side `_LocalDriveMetadataServer` + SSH `-R` reverse forwards (`dfs_ssh`) and continuing 4-minute `dfs_push` short-lived token refresh without losing mounted state.
  - **SSH Port Forwards Persistence & Zero-Downtime Adoption (`server/ssh_tunnel.py`)**: Persists active local port forwards (`ssh_forwards.json`, `0o600`), preserves OpenSSH `ControlMaster` sockets across graceful reloads (`shutdown(preserve_masters=True)`), adopts surviving forwards with zero downtime on startup, and auto-heals dropped tunnels for live VMs while pruning stopped endpoints.
  - **Proactive Detached Job Completion & Failure Alerts (`server/detached_jobs.py`)**: Background sweeps (both MCP Server and Standalone Daemon) proactively check running detached jobs on active VMs and send native macOS alerts immediately on completion (`exit=0`) or failure (with exit code and highlighted error line).
  - **Standalone Daemon Single-Owner Offline Takeover (`server/daemon.py`, `server/server.py`)**: Added OS `fcntl.flock` ownership locks (`mcp_server.lock` & `sniper_worker.lock`) so closing Antigravity cleanly hands off active Headless API Sniper queues, zero-browser DriveFS (`dfs_ssh` / `dfs_push`), SSH port forwards, and detached job monitoring to the standalone daemon (which auto-starts when launching a headless sniper and never exits prematurely while offline queues/mounts/jobs are active), and cleanly yields ownership back when Antigravity reopens with zero double-allocation risk.
  - Fixed `WebSniperManager.shutdown()` overwriting `watching: true` on graceful exit/hot-reload so Web Sniper state also survives Supervisor hot reloads reliably.
- **Turnkey Unattended Headless API Sniper Automation (`server/sniper.py`, `server/web_sniper_bridge.py`, `server/agent_tools.py`, `ui/src/views/sniper.ts`)**:
  - Upgraded `SniperQueueManager` and `colab_sniper(mode="poll")` with full post-acquire guardrails and automation: `watchdog_preset` (`max_runtime_minutes`, `idle_stop_minutes`, `spending_cap_cu`, `keep_paths`, `keep_dest_dir`, `keep_local_dir`), `auto_mount_drive` (zero-browser DriveFS with `drive_read_only` and cross-account `drive_account`, plus RO-vs-Keep-Plan conflict warning), and `init_auto_stop` (auto-stop VM upon detached job completion).
  - Added symmetric `auto_mount_drive` and `init_auto_stop` support to Web Sniper (`mode="web"`), persisted all presets in `sniper_state.json` / `web_sniper_state.json` (executed identically by MCP Server or Standalone Daemon), and updated the Sniper & Daemon Settings UI.

## v1.4.1 (2027-01-01)
- **Persistent Sniper Queue Recovery Across Hot Reloads, Updates & IDE Restarts**:
  - Added atomic `0o600` disk persistence (`sniper_state.json` and `web_sniper_state.json` under `PLUGIN_DATA`) for both `SniperQueueManager` and `WebSniperManager`, preserving active targets, attempt counts, baseline endpoint snapshots, acquired runtime records, and the last 60 rolling logs.
  - Added startup `restore_from_disk()` auto-resume in `server/server.py` (within a 12-hour staleness guard to prevent surprise billing on multi-day old sessions; silently resumes Web Sniper without popping open new browser tabs; never resurrects explicitly stopped or already-acquired queues).

## v1.4.0 (2027-01-01)
- **Zero-Browser Google DriveFS Mount, Native Read-Only & Cross-Account Shared Drive**:
  - Added `server/drive_creds.py` storing one-time DriveFS OAuth credentials (including Gaia `user_id`) in a dedicated macOS Keychain service (`colabhub-drive-accounts`) via App-Only `app_auth` actions (`drive_begin`, `drive_complete`, `drive_remove`, `drive_defaults`), so refresh tokens and client secrets NEVER leave the user's Mac or touch LLM context.
  - Upgraded `server/drive_mount.py` and `server/ssh_tunnel.py` (`start_reverse_forward` / `stop_reverse_forward` via ControlMaster `-R`) to a 3-tier mount architecture: (1) Reverse SSH Mac-side localhost GCE Metadata server (`dfs_ssh`, zero tokens on VM disk), (2) automatic memory-only short-lived access-token shim fallback (`dfs_push`, piped via stdin with zero disk credentials and auto-refreshed by the 4-minute `KeepAliveManager` post-sweep hook), and (3) seamless fallback to official `credentials-propagation`.
  - Unlocked native DriveFS FUSE read-only mode (`read_only=True` -> `--features=...,read_only_mode:true`), cross-account shared Drive mounting (`drive_account`, plus per-account defaults in the Accounts drawer), safe `unmount` + `purge_state`, fail-closed safety guards against silent read-only/account downgrade, and strict `/proc/mounts` checks refusing directory cleanup while FUSE is still mounted.
- **MCP Tool Consolidation (34 Agent Tools -> 15 Tools, >50% Context Reduction)**:
  - Refactored Agent MCP registration into `server/agent_tools.py` with 15 cohesive tools (`open_colabhub`, `colab_status`, `colab_runtime`, `colab_kernel`, `run_colab_code`, `run_colab_shell`, `run_colab_notebook`, `install_colab_packages`, `colab_job`, `colab_files`, `colab_drive`, `colab_sniper`, `colab_watchdog`, `colab_ssh`, `colab_gpu_lease`) + 9 App-Only tools, concise `<=120`-char descriptions, typed `Literal[...]` enums, and trimmed redundant VM-provisioning parameters from `colab_files` and `install_colab_packages`.
  - Made `formatters.format_summary()` return compact 300–600 char default text summaries (with `verbose=True` expansion) while keeping full dashboard snapshots inside MCP App `structuredContent`.
  - Added opt-in backward compatibility via `server/legacy_tools.py` (`COLABHUB_LEGACY_TOOLS=1`), migrated the entire MCP App UI (`ui/src/app.ts`) to the 15 consolidated tools, and synchronized `rules/AGENTS.md`, `skills/colabhub/SKILL.md`, and VitePress docs.

## v1.3.3 (2027-01-01)
- **Headless API Sniper Anti-Stall, Public API Live Spec Parsing & Real-Time UI Feedback**:
  - Fixed `_parse_runtimespecs_payload()` in `server/public_api.py` to parse Google's live `GET /v1beta/runtimespecs` wire format (`{"eligible": true, "key": {...}}`) alongside `runtimeSpec`, restoring full spec eligibility discovery (including `H100`, `G4`, `A100`, `L4`, `T4`, `V6E1`, `V5E1`, `CPU`).
  - Added `single_attempt=True` single-shot mode to `DualEngineClient.assign()` and `RuntimeManager.create_runtime()` for background sniper rounds, eliminating the 3-minute blind stall caused by `google-colab-cli`'s internal 3-retry + 70s sleep backoff on legacy `/tun/m/assign` 503 timeouts.
  - Prevented `auto`-mode `DualEngineClient.assign()` from falling back to slow legacy `/tun/m/assign` when Public API `v1beta` returns genuine capacity, limit, or rate-limit responses (gRPC code `8`/`9`, HTTP `429`, or `RESOURCE_EXHAUSTED`).
  - Added per-round start logging (with active engine name), elapsed duration, concise localized failure translation (`_format_sniper_attempt_error`), 1-second live elapsed/countdown timer (`#sniper-live-timer`), `Public API v1beta Ready` engine badge, and an uninitialized Public API one-click setup banner in the Headless API Sniper view.

## v1.3.2 (2027-01-01)
- **Live-Verified Google Colab Web DOM Fixes for Companion Extension**:
  - Fixed `queryAllDeep(selector, root)` in `extension/content.js` to also traverse `root.shadowRoot` itself (fixing `colab-connect-button` Connect and dropdown button discovery).
  - Added `dispatchClosureClick()` (`mouseover` -> `mousedown` -> `mouseup`) so Google Closure UI `#runtime-menu-button` and `.goog-menuitem` (`Change runtime type` / `更改运行时类型`) reliably open and trigger in live Chrome.
  - Fixed `selectHardwareInDialog()` to match Material Web `mwc-radio` `value="GPU,H100"` / `TPU,V6E1` and host visibility for `opacity: 0` native radio/switch inputs, updated `triggerConnectButton()` to match Chinese prefixed Connect labels (such as `连接 H100 高 RAM`) and `colab-toolbar-button#connect`, added `/notebook` (singular) matching in `extension/background.js`, and polished inline code styling and the 5-minute TTL copy on `GET /pair`.

## v1.3.1 (2027-01-01)
- **One-Click Chrome Web Sniper Auto-Pair & Zero-Extension `chrome-devtools` Support**:
  - Added loopback one-time pairing (`GET /pair` + `POST /api/pair` with single-use fragment nonce, `X-ColabHub-Extension: 1`, and strict Origin guard) plus `colab_web_sniper(action="pair_extension")` and `auto_launch_chrome=True`.
  - Upgraded the Chrome MV3 companion extension (`extension/pair.js`, `extension/background.js`) to auto-sync the local bridge URL and Bearer token with zero manual copy/paste, auto-open a Colab notebook tab when none is open, and auto-start/stop remotely from the ColabHub dashboard.
  - Added a clear disconnected-extension guidance banner in the Web Sniper view and documented the zero-extension `chrome-devtools` MCP orchestration workflow in `skills/colabhub/SKILL.md` and `rules/AGENTS.md`.
- **Comprehensive Round-2 Security & Reliability Audit Hardening (66 issues resolved)**:
  - **SSH / `rsync` / File Editor / PTY**: Fixed missing `import time` in `ssh_tunnel.py` `rsync_transfer()`, `_ensure_master(force=True)` lock-reentrancy deadlock, cold `ssh -f` 30-second stderr hang (`ssh_bridge.py` FD 2 detach + temp error file), `rsync` option injection (`--` + `.resolve()`), GNU `rsync >= 3.2.4` quoting (`-s`), symlink upload (`-rtLz`), `~/.ssh/config` newline injection, multi-GB metadata pre-fetch (`content=0`), `..` path traversal past root guards, `.ipynb` conflict false positives, and single-threaded `selectors` SSL bridging.
  - **Secrets & Editor Integrity**: Stopped redacting files inside the App-Only remote text editor (`app_file_editor`) so saving never overwrites real VM secrets with `***[REDACTED:...]***`, added a `[REDACTED]` write guard, prevented `execute_no_history()` from falling back to `store_history=True`, fixed `scrub_secrets(use_cache_only=True)` fail-open and `merge_vault_env()` scrub-table pollution, and recursively scrubbed nested notebook JSON MIME outputs.
  - **Public API `v1beta` / Auth / Daemon / macOS**: Added ProtoJSON omitted-field normalization before Pydantic validation, empty `op.response` & HTTP `409` recovery, `auto`-mode fallback on `ValidationError`/`QuotaProjectError`, real request timeouts in `list_assignments_with_retry()`, proxied `AuthorizedSession` token refresh, LRU `_session_pool`, single-flight `quota_project.py` concurrency & `exclude_project_id` fixes, phantom-account guards, macOS-only re-entrant `file_lock()` and `0o600` atomic writes, `daemon.py` PID verification, weighted billing rates, and `/api/kernels` telemetry.
  - **Watchdog / GPU Leases / Sniper / Detached Jobs**: Persisted cross-process `watchdog_runtime.json` (fixing `daemon.py` vs `server.py` Quiet Hours cancel split-brain), added VM-side Quiet Hours and 15s urgent countdown polling, fixed `keep_alive=False` balance-floor & Quiet Hours guard, fixed multi-account GPU lease wiping and all lease-lock bypasses (`runtime_name`, empty `session`/`owner`, `auto_stop`), fixed `claim_shard()` CPU/pool isolation, fixed Chrome extension `backend_has_new_gpu` / `looksDisconnected` / dropdown / header / heatmap miss inflation / MV3 start-stop races, and fixed detached job 128 KiB pagination & multi-account isolation.
  - **Dashboard UI, Bilingual EN, Packaging & Docs**: Fixed embedded terminal poll deadlock, concurrent PTY read/close races (`selectors` + `TIOCSCTTY` + background reaper + replay buffer), account/VM switch state leaks, global 60s pre-shutdown countdown banner, and lease-aware Stop/Restart controls; expanded bilingual `EN` UI coverage from 14.8% to 100%; excluded 438 KB README screenshot from release ZIP (~40% smaller), added tag/version/lockfile checks in `scripts/package_release.py` and CI, and synced all VitePress docs pages.

## v1.3.0 (2027-01-01)
- **Official Colab Public API (`v1beta/runtimes`) Dual Engine & Zero-`gcloud` Free GCP Quota Project**:
  - Added `server/quota_project.py` and `server/public_api.py` (`DualEngineClient`) plus `colab_public_api` tool and Settings card: auto-discovers or creates a free GCP quota project (`x-goog-user-project`), enables `colaboratory.googleapis.com` without `gcloud` or billing, detects `TOS_NOT_ACCEPTED` with a direct consent link, uses async `POST /v1beta/runtimes` + `GET /v1/{op}:wait` long-polling (eliminating legacy 30s 503 timeouts), persists `runtime_name` / `endpoint` dual keys, and pre-checks `/v1beta/runtimespecs`.
- **ControlMaster SSH `rsync` Resumable Transfer & Remote Text File Editor**:
  - Large files and directories (`>= rsync_threshold_mb`, default 16 MB) automatically transfer over the existing OpenSSH `ControlMaster` tunnel using `rsync -az --partial` (compatible with both macOS `openrsync` and GNU rsync 3.x) instead of base64 Contents REST API.
  - Added `app_file_editor` and inline file viewer/editor in the Console file browser for `.py` / `.yaml` / `.json` / `.log` files with SHA-256 optimistic-lock conflict detection and force-overwrite protection.
- **Embedded Interactive SSH Terminal (`xterm.js` over SSH)**:
  - Added `server/terminal_pty.py` (macOS native PTY over `ControlMaster` SSH with secret scrubbing and incremental UTF-8 decoding), `app_terminal`, and bundled `@xterm/xterm` + `@xterm/addon-fit` directly inside `ui/dist/dashboard.html` for running `nvtop`, `htop`, `tmux`, and `vim` in the side pane.
- **60-Second Pre-Shutdown Warning Buffer, Quiet Hours & 7-Day Stock Release Heatmap**:
  - Watchdog (`server/watchdog.py` and VM script) now issues a 60-second red dashboard banner + macOS desktop alert before timed or Quiet Hours shutdowns, with one-click cancel (`colab_watchdog(action="cancel_shutdown")`, `+30m` buffer).
  - Added configurable Quiet Hours auto-sweep (`quiet_hours_enabled`, `quiet_hours_start`, `quiet_hours_end`).
  - Added `server/sniper_heatmap.py` recording a 7-day rolling `Hardware × 24h` release heatmap and dynamic hot-pool throttling (cooling cards with 12+ consecutive empty rounds to 1-in-3 rounds).
- **Companion Chrome MV3 Extension Hardening**:
  - Added collapsed top-bar auto-expansion (`#toggle-header-button`) and top-right `colab-connect-button` dropdown fallback in `extension/content.js`.
  - Added backend-verified WebSocket false-disconnect detection (`GET /api/state` active GPU hints + `COLABHUB_PROBE_STATE`) in `extension/background.js` so background-throttled tabs never trigger duplicate GPU grabs.
- **Multi-Agent Shared GPU Pool Leases (`1–4` Card Sharding)**:
  - Added `server/gpu_leases.py` and `colab_gpu_lease` (`list` / `acquire` / `renew` / `release` / `claim_shard`) protecting active runtimes from accidental `stop_colab_runtime` / `restart_colab_kernel` calls by sibling subagents.
- **Bilingual UI (`中文 / EN`) & First Official macOS GitHub Release**:
  - Added `ui/src/i18n.ts` with top-bar `中文 / EN` toggle persisted in settings.
  - Published `v1.3.0` GitHub Release with `antigravity-colabhub.zip` and `SHA256SUMS` activating the built-in SHA-256 hot updater.

## v1.2.0 (2027-01-01)
- **macOS Keychain Secrets Vault & Output Scrubbing**:
  - Encrypted secret storage in macOS Keychain via UI-only `app_secrets` (`visibility: ["app"]`, never exposed to LLM).
  - Silent in-memory injection with `store_history=False` (never written to VM disk or IPython `history.sqlite`), with full-chain secret scrubbing across outputs, logs, and errors.
- **Persistent CU Ledger & 14-Day Trend Analytics**:
  - Persistent `cu_ledger.json` recording dual-rail CU spend, active vs. idle consumption breakdown, stop reasons, and today/7d/30d summaries via `colab_cu_ledger`, plus a 14-day stacked SVG chart on the Overview tab.
- **Standalone Daemon & Zero-Restart MCP Hot-Reload Supervisor**:
  - Detached local daemon (`server/daemon.py`, `colab_daemon`) with `flock` singleton lock, running keep-alive/breakers/ledger even when Antigravity is closed and exiting cleanly when 0 runtimes remain.
  - Zero-restart stdio supervisor (`server/supervisor.py`) caching MCP `initialize` handshake and hot-swapping updated worker processes without dropping IDE connections or SSH tunnels.
- **Proxy Failover Pool & `auto_local` Local Proxy Discovery**:
  - `proxy_fallback_urls` pool with automatic 60-second cooldown and failover.
  - Automatic ephemeral local proxy port discovery (`auto_local`) when TUN and macOS system proxy are off, falling back cleanly to direct when closed.
- **Keep Plan Local Mac Pull-Back & In-Place Google Drive FUSE Recovery**:
  - `keep_local_dir` support to pull runtime artifacts directly to a local Mac directory before watchdog/breaker shutdown.
  - `mount_colab_drive(action="heal")` in-place FUSE recovery without losing GPU VRAM or runtime state.
- **Browser Web Sniper & Local Web Adopt Bridge**:
  - Added `server/web_sniper_bridge.py` (`127.0.0.1` authenticated loopback bridge with strict CORS allowlist and persistent token), `colab_web_sniper` + UI-only `app_web_bridge`, native dashboard browser sniper mode, and lightweight Chrome MV3 companion extension (`extension/`).
  - Compatible with manual browser connects, `colab-gpu-grabber` custom webhooks, and companion extension bidirectional sync (`POST /api/resume`); strictly pauses on any login or CAPTCHA prompt for manual user action.
- **Security & Stability Audit Hardening (56 issues resolved)**:
  - Fixed `daemon.py` / `ssh_bridge.py` `ColabEngine` construction and SSH WebSocket idle timeout; redacted proxy credentials and bridge tokens from all model-visible tool outputs; added fail-closed SHA-256 + redirect-hop verification and symlink/size-bomb zip guards in updater; isolated multi-account watchdog/ledger/Drive state; fixed sniper VRAM probe, proxy IPv6/HTTP-reuse/IFSCOPE handling, file-transfer root block, and dashboard CSS/polling races.
- **Online Documentation Site**:
  - Built PyTorch-style documentation site with Google Colab amber palette and GitHub Pages CI/CD (`docs/`, `.github/workflows/docs.yml`).

## v1.1.0 (2027-01-01)
- **Cloud Auto-Stop Watchdog & Cost Breakers**:
  - In-VM self-destruct watchdog (`colab_watchdog`) surviving IDE close/Mac sleep, with `+2h` extension, Keep Plan pre-stop sync, and local Spending Cap / Balance Floor hard stops.
- **Detached Long Jobs & Local Telemetry Parsing**:
  - Cloud-side background execution bypassing the 180s MCP timeout (`colab_job_start`, `colab_job_logs`, `colab_job_stop`) with local regex parsing for `tqdm`, Epoch, Loss, Auto-ETA, SVG Loss charts, and highlighted error lines.
- **Advanced GPU Sniper**:
  - Min VRAM guard (rejecting A100 40GB downgrades), priority fallback queue (`H100 -> A100 -> L4 -> T4:highmem`), anti-duplicate allocation reconciliation on network timeouts, scheduled start (`start_at`), and post-acquire `init_script`.
- **ControlMaster No-TUN SSH & Local Port Forwarding**:
  - Multi-account no-TUN OpenSSH `ProxyCommand` bridge (`colab_ssh_config`) with Ed25519 key management and multiplexed local port forwarding (`colab_port_forward`) for TensorBoard, Gradio, vLLM, and ComfyUI.
- **Proxy Engine Hardening & macOS TUN Detection**:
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
