export interface UsageInfo {
  balance: number;
  rate_hourly: number;
  assignments_count: number;
  estimated_hours_remaining: number | null;
}

export interface ExpiringBatch {
  granted_at: string;
  expires_at: string;
  days_until_expiry: number;
  remaining_units: number;
  source: string;
}

export interface NextExpiringInfo {
  units: number;
  granted_at: string;
  expires_at: string;
  days_until_expiry: number;
  expiry_window_days: number;
  source: "recorded" | "estimated";
  batches?: ExpiringBatch[];
}

export interface RenewalInfo {
  billing_day: number | null;
  billing_day_source: "auto" | "manual" | null;
  monthly_grant_units: number;
  next_renewal_date: string | null;
  days_until_renewal: number | null;
  last_grant_detected_at: string | null;
  last_grant_delta: number | null;
  next_expiring?: NextExpiringInfo | null;
}

export interface HardwareSpecRef {
  category?: "cpu" | "gpu" | "tpu";
  vram: string;
  ram_standard: string;
  ram_high_mem: string | null;
  supports_high_mem: boolean;
  rate_standard?: number | null;
  rate_high_mem?: number | null;
  rate_standard_source?: "live" | "remote" | "bundled" | "unknown";
  rate_high_mem_source?: "live" | "remote" | "bundled" | "unknown";
  rate_observed_at?: string | null;
  eligible?: boolean;
  note: string;
}

export interface PricingMeta {
  source: "remote" | "bundled";
  catalog_updated_at?: string | null;
  last_synced_at?: string | null;
  models_synced_at?: string | null;
  auto_refresh_hours?: number;
  usd_per_cu_approx?: number;
  observed_count?: number;
  sync_error?: string | null;
}

export interface RuntimeSpecs {
  hostname?: string | null;
  cwd?: string | null;
  python_version?: string | null;
  cpu_count?: number | null;
  ram_used_gb?: number | null;
  ram_total_gb?: number | null;
  disk_used_gb?: number | null;
  disk_total_gb?: number | null;
  gpu_name?: string | null;
  gpu_vram_used_gb?: number | null;
  gpu_vram_total_gb?: number | null;
  gpu_util_pct?: number | null;
  gpu_temp_c?: number | null;
  cuda_version?: string | null;
  torch_version?: string | null;
  region?: string | null;
  zone?: string | null;
  location_label?: string | null;
  probed_at?: string | null;
}

export interface DriveMountJobInfo {
  job_id: string;
  endpoint: string;
  session: string;
  account_id: string;
  account_email: string;
  mount_path: string;
  status: "starting" | "awaiting_auth" | "mounting" | "mounted" | "error" | "cancelled";
  auth_url: string | null;
  message: string;
  error: string | null;
  finished: boolean;
}

export interface DriveMountInfo {
  mounted: boolean;
  mount_path: string;
  mode: "dfs" | "official" | string;
  transport: "dfs_ssh" | "dfs_push" | "official" | string;
  read_only: boolean;
  drive_account: string;
  mounted_at?: string;
}

export interface DriveAccountItem {
  id: string;
  email: string;
  label: string;
  flavor: string;
  authorized_at: string;
  has_credentials: boolean;
}

export interface DriveAuthInfo {
  account_id: string;
  ready: boolean;
  effective_drive_account: string;
  default_drive_account: string;
  default_drive_readonly: boolean;
  accounts: DriveAccountItem[];
}

export interface GpuLeaseInfo {
  endpoint: string;
  runtime_name?: string;
  session: string;
  account_id?: string;
  hardware?: string;
  owner: string;
  state: "in_use" | "ready" | string;
  shard_index: number;
  shard_total: number;
  note?: string;
  ttl_minutes?: number;
  remaining_minutes?: number | null;
  expires_at?: string;
}

export interface PublicApiInfo {
  account_id: string;
  quota_project_id: string;
  colab_api_enabled: boolean;
  ready: boolean;
  api_backend: "auto" | "public" | "tunnel" | string;
  tos_url: string;
  eligible_specs_count: number;
  eligible_specs?: Array<{
    variant: string;
    accelerator: string;
    shape: string;
    high_mem: boolean;
    eligible: boolean;
  }>;
}

export interface HeatmapCell {
  hour: number;
  attempts: number;
  hits: number;
  rate: number;
}

export interface HeatmapSummaryInfo {
  window_days: number;
  total_attempts: number;
  total_hits: number;
  overall_hit_rate: number;
  hardwares: string[];
  matrix: Record<string, HeatmapCell[]>;
  best_windows: Array<{
    hardware: string;
    hour: number;
    hour_label: string;
    attempts: number;
    hits: number;
    rate: number;
  }>;
}

export interface PendingShutdownInfo {
  endpoint: string;
  session: string;
  hardware: string;
  kind: "deadline" | "quiet_hours" | string;
  reason: string;
  remaining_sec: number;
  account_id?: string;
}

export interface QuietHoursInfo {
  enabled: boolean;
  start: string;
  end: string;
  active_now: boolean;
}

export interface AssignmentItem {
  endpoint: string;
  runtime_name?: string | null;
  name: string | null;
  hardware: string;
  variant: string;
  shape: string;
  proxy_url: string;
  web_url?: string;
  token_expires_in_seconds: number;
  kernel_id?: string | null;
  kernel_status?: "busy" | "idle" | "ready";
  running_task?: string | null;
  last_execution?: string | null;
  jupyter_started?: string | null;
  jupyter_last_activity?: string | null;
  specs?: RuntimeSpecs | null;
  estimated_specs?: HardwareSpecRef | null;
  rate_hourly?: number | null;
  rate_source?: "live" | "remote" | "bundled" | "unknown";
  idle_minutes?: number | null;
  idle_countdown_minutes?: number | null;
  is_idle_alert?: boolean;
  drive_mounted?: string | null;
  drive_info?: DriveMountInfo | null;
  drive_mount_job?: DriveMountJobInfo | null;
  watchdog?: RuntimeWatchdogInfo | null;
  lease?: GpuLeaseInfo | null;
}

export interface RuntimeWatchdogInfo {
  enabled: boolean;
  endpoint: string;
  session: string;
  max_runtime_minutes: number;
  remaining_minutes: number | null;
  deadline_iso: string;
  idle_stop_minutes: number;
  spending_cap_cu: number;
  session_spent_cu?: number;
  keep_paths: string[];
  keep_dest_dir: string;
  keep_local_dir?: string;
  vm_pid?: number | null;
  warning_countdown_sec?: number | null;
  warning_reason?: string | null;
}

export interface WatchdogStatusInfo {
  balance_floor_cu: number;
  default_spending_cap_cu: number;
  default_keep_paths: string;
  default_keep_dest_dir: string;
  default_keep_local_dir?: string;
  quiet_hours?: QuietHoursInfo;
  pending_shutdowns?: PendingShutdownInfo[];
  policies: Record<string, RuntimeWatchdogInfo>;
  recent_events: KeepAliveEvent[];
}

export interface LedgerDayPoint {
  date: string;
  label: string;
  cu: number;
  active_cu: number;
  idle_cu: number;
  sessions: number;
}

export interface LedgerSessionEntry {
  session_id?: string;
  endpoint: string;
  session: string;
  account_id?: string;
  hardware: string;
  shape: string;
  started_at: string;
  ended_at: string;
  day?: string;
  duration_seconds: number;
  active_seconds?: number;
  idle_seconds?: number;
  rate_hourly?: number;
  estimated_cu?: number;
  actual_drop_cu?: number | null;
  spent_cu: number;
  active_cu: number;
  idle_cu: number;
  stop_reason: string;
  source?: string;
  start_precision?: string;
  gpu_name?: string | null;
  gpu_vram_total_gb?: number | null;
  ram_total_gb?: number | null;
  disk_total_gb?: number | null;
  region?: string | null;
  zone?: string | null;
  location_label?: string | null;
  peak_vram_used_gb?: number | null;
  peak_gpu_util_pct?: number | null;
  avg_gpu_util_pct?: number | null;
  peak_gpu_temp_c?: number | null;
  peak_ram_used_gb?: number | null;
  telemetry_samples?: number;
}

export interface LedgerHistoryTotals {
  sessions: number;
  duration_seconds: number;
  active_seconds: number;
  idle_seconds: number;
  spent_cu: number;
  active_cu: number;
  idle_cu: number;
}

export interface CuLedgerInfo {
  today_cu: number;
  days_7_cu: number;
  days_30_cu: number;
  active_30_cu: number;
  idle_30_cu: number;
  idle_pct: number;
  total_sessions: number;
  active_sessions: number;
  archive_total?: number;
  archive_by_hardware?: Record<string, number>;
  archive_file_path?: string;
  daily_trend: LedgerDayPoint[];
  recent_sessions: LedgerSessionEntry[];
}

export interface SecretMetaItem {
  name: string;
  masked: string;
  enabled: boolean;
  note: string;
  updated_at: string;
}

export interface SecretsVaultInfo {
  count: number;
  enabled_count: number;
  items: SecretMetaItem[];
}

export interface DaemonStatusInfo {
  running: boolean;
  pid: number | null;
  supervised_mcp: boolean;
  mcp_alive?: boolean;
  started_at: string;
  last_sweep_at: string;
  sweeps: number;
  active_runtimes: number;
  sniper_active?: boolean;
  sniper_queued_on_disk?: boolean;
  drive_mounts_count?: number;
  ssh_forwards_count?: number;
  running_jobs_count?: number;
  empty_streak: number;
  interval_seconds: number;
  last_error: string;
  exit_reason: string;
}

export interface DetachedJobTelemetry {
  progress_pct: number | null;
  current: number | null;
  total: number | null;
  unit: string;
  rate: string;
  eta_seconds: number | null;
  eta_human: string;
  eta_iso: string;
  latest_metrics: Record<string, number>;
  loss_series: Array<{ step: number; loss?: number; val_loss?: number }>;
  loss_points_total: number;
  error_lines: Array<{ line: number; text: string }>;
}

export interface DetachedJobItem {
  job_id: string;
  label: string;
  kind: "python" | "bash" | string;
  session: string;
  endpoint: string;
  account_id?: string;
  hardware: string;
  pid?: number | null;
  log_path: string;
  status: "running" | "succeeded" | "failed" | "stopped" | "vm_gone" | "missing" | string;
  exit_code?: number | null;
  auto_stop_on_complete?: boolean;
  started_at: string;
  finished_at?: string;
  total_bytes?: number;
  telemetry?: DetachedJobTelemetry | null;
}

export interface SshForwardItem {
  session: string;
  endpoint: string;
  account_id?: string;
  hardware: string;
  local_port: number;
  remote_port: number;
  local_url: string;
  label: string;
  control_path: string;
  created_at: string;
}

export interface SshStatusInfo {
  forwards: SshForwardItem[];
  presets: Array<{ label: string; port: number; desc: string }>;
}

export interface SshConfigInfo {
  session: string;
  endpoint: string;
  hardware: string;
  host_alias: string;
  key_path: string;
  key_type: string;
  control_path: string;
  master_alive: boolean;
  ssh_command: string;
  full_ssh_command: string;
  ssh_config_block: string;
  written_ssh_config_path?: string;
}

export interface PreferencesInfo {
  poll_interval_seconds: number;
  default_accelerator: string;
  auto_check_updates: boolean;
  pricing_url: string;
  keep_alive_enabled: boolean;
  idle_alert_minutes: number;
  low_balance_threshold: number;
  balance_floor_cu?: number;
  default_spending_cap_cu?: number;
  default_keep_paths?: string;
  default_keep_dest_dir?: string;
  default_keep_local_dir?: string;
  console_history_limit: number;
  sniper_interval_sec?: number;
  sniper_accelerator?: string;
  sniper_high_mem?: boolean;
  hot_pool_focus?: boolean;
  api_backend?: "auto" | "public" | "tunnel" | string;
  ui_locale?: "zh" | "en" | string;
  rsync_threshold_mb?: number;
  quiet_hours_enabled?: boolean;
  quiet_hours_start?: string;
  quiet_hours_end?: string;
  proxy_enabled?: boolean;
  proxy_url?: string;
  proxy_fallback_urls?: string;
  proxy_bypass?: string;
  proxy_auto_discover?: boolean;
}

export interface KeepAliveEvent {
  time: string;
  level: string;
  message: string;
}

export interface KeepAliveInfo {
  enabled: boolean;
  interval_seconds: number;
  running_sweep: boolean;
  runs: number;
  last_run_at: string;
  last_ok_at: string;
  last_error: string;
  active_runtimes: number;
  recent_events: KeepAliveEvent[];
}

export interface SniperLogEntry {
  time: string;
  date?: string;
  level: string;
  hardware?: string;
  message: string;
}

export interface SniperLogArchiveSummary {
  dir: string;
  all_file: string;
  total_entries: number;
  by_hardware: Record<string, number>;
  hardwares: string[];
  updated_at: string;
}

export interface SniperArchivedLogEntry {
  ts: string;
  date: string;
  time: string;
  hardware: string;
  hardwares?: string[];
  mode: "poll" | "web" | string;
  level: string;
  attempt?: number;
  account?: string;
  message: string;
}

export interface SniperAcquiredRuntime {
  session: string;
  endpoint: string;
  hardware: string;
  shape: string;
  account_id: string;
  account_label?: string;
  vram_gb?: number | null;
  gpu_name?: string | null;
  region?: string | null;
  source?: string;
  watchdog_applied?: boolean;
  drive_mounted?: string;
  drive_read_only?: boolean;
  drive_account?: string;
  init_job_id?: string;
  init_auto_stop?: boolean;
  vram_warning?: string;
  web_url: string;
  acquired_at: string;
}

export interface OffPeakWindowInfo {
  phase: "prime_offpeak" | "offpeak" | "peak" | string;
  is_peak: boolean;
  is_prime: boolean;
  is_weekend: boolean;
  heatmap_boosted?: boolean;
  heatmap_hour_rate?: number | null;
  off_peak_mode: "off" | "adaptive" | "offpeak_only" | string;
  base_interval: number;
  effective_interval: number;
  label_zh: string;
  label_en: string;
  advice_zh: string;
  advice_en: string;
  windows_local: {
    prime: string;
    offpeak: string;
    peak: string;
    prime_start_hhmm: string;
    offpeak_start_hhmm: string;
  };
  next_offpeak_at: string;
  next_offpeak_local: string;
  seconds_to_offpeak: number;
  next_prime_at: string;
  next_prime_local: string;
  seconds_to_prime: number;
}

export interface WebSniperInfo {
  watching: boolean;
  bridge_running: boolean;
  bridge_port: number;
  bridge_url: string;
  webhook_url: string;
  bridge_token?: string;
  bridge_token_masked: string;
  extension_dir: string;
  extension_connected: boolean;
  extension_state: string;
  extension_message: string;
  extension_attempt: number;
  extension_target: string;
  extension_tab_url: string;
  extension_version: string;
  extension_last_seen_at: string;
  account_id: string;
  account_label: string;
  targets_queue: Array<{
    priority: number;
    accelerator: string;
    variant: string;
    high_mem: boolean;
    shape: string;
  }>;
  min_vram_gb: number;
  auto_reject_low_vram: boolean;
  vram_rejections: number;
  poll_interval: number;
  extension_interval: number;
  scheduled_start_at: string;
  off_peak_mode?: "off" | "adaptive" | "offpeak_only" | string;
  off_peak_window?: OffPeakWindowInfo;
  has_init_script: boolean;
  init_auto_stop?: boolean;
  watchdog_preset: Record<string, unknown>;
  drive_preset?: Record<string, unknown>;
  checks: number;
  webhook_hits: number;
  last_webhook_at: string;
  last_webhook_summary: string;
  paused_human: boolean;
  paused_reason: string;
  status_text: string;
  last_error: string;
  adopted_runtime: SniperAcquiredRuntime | null;
  log_archive?: SniperLogArchiveSummary;
  logs: SniperLogEntry[];
}

export interface SniperInfo {
  running: boolean;
  account_id: string;
  account_label: string;
  accounts_count?: number;
  target: {
    accelerator: string;
    variant: string;
    high_mem: boolean;
    shape: string;
    session_name?: string;
    fallback_chain?: string[];
    min_vram_gb?: number;
  } | null;
  targets_queue?: Array<{ priority: number; accelerator: string; shape: string }>;
  min_vram_gb?: number;
  vram_rejections?: number;
  anti_dup_recoveries?: number;
  scheduled_start_at?: string;
  off_peak_mode?: "off" | "adaptive" | "offpeak_only" | string;
  off_peak_sleeping?: boolean;
  off_peak_window?: OffPeakWindowInfo;
  has_init_script?: boolean;
  init_auto_stop?: boolean;
  init_label?: string;
  watchdog_preset?: Record<string, unknown>;
  drive_preset?: Record<string, unknown>;
  interval: number;
  attempts: number;
  consecutive_429: number;
  consecutive_zero_precondition?: number;
  backoff_seconds: number;
  next_attempt_at: string;
  active_engine?: string;
  attempt_started_at?: string;
  attempt_elapsed_sec?: number | null;
  status_text: string;
  last_error: string;
  acquired_runtime: SniperAcquiredRuntime | null;
  hot_pool_focus?: boolean;
  cold_streak_threshold?: number;
  card_miss_streak?: Record<string, number>;
  throttled_cards?: string[];
  ineligible_skipped?: string[];
  heatmap?: HeatmapSummaryInfo;
  log_archive?: SniperLogArchiveSummary;
  logs: SniperLogEntry[];
}

export interface ProxyStateInfo {
  effective_mode: "powertools" | "env" | "self" | "system" | "auto_local" | "direct" | string;
  mode_label: string;
  effective_display_url: string;
  backed_off: boolean;
  backoff_source: string;
  proxy_enabled: boolean;
  proxy_url: string;
  proxy_display_url: string;
  proxy_fallback_urls?: string;
  proxy_fallback_display_urls?: string[];
  has_proxy_credentials?: boolean;
  unhealthy_proxies?: Array<{ display_url: string; cooldown_remaining_sec: number }>;
  proxy_bypass: string;
  proxy_auto_discover?: boolean;
  powertools_detected: boolean;
  powertools_display_url: string;
  tun_detected?: boolean;
  tun_interface?: string;
  tun_gateway?: string;
}

export interface DetectedProxyCandidate {
  url: string;
  protocol: string;
  host: string;
  port: number;
  source: "system" | "env" | "port" | string;
  verified: boolean;
  needs_auth: boolean;
  latency_ms: number;
}

export interface IdleAlertItem {
  endpoint: string;
  name: string | null;
  hardware: string;
  idle_minutes: number;
  idle_countdown_minutes?: number;
  rate_hourly?: number | null;
}

export interface AlertsInfo {
  low_balance: {
    active: boolean;
    balance: number | null;
    threshold: number;
  };
  idle_runtimes: IdleAlertItem[];
  idle_threshold_minutes: number;
  keep_alive_enabled?: boolean;
}

export interface ConsoleHistoryEntry {
  id: string;
  timestamp: string;
  code: string;
  session: string;
  hardware: string;
  ok: boolean;
  elapsed_seconds?: number | null;
  output_preview?: string;
}

export interface RemoteFileEntry {
  name: string;
  path?: string;
  type: "file" | "directory" | string;
  size?: number | null;
  last_modified?: string | null;
}

export interface UpdateInfo {
  current_version: string;
  running_version?: string;
  disk_version?: string;
  needs_restart?: boolean;
  latest_version: string | null;
  has_update: boolean;
  dismissed: boolean;
  release_url: string;
  release_title?: string | null;
  notes?: string;
  can_install?: boolean;
  sha256?: string;
  checked_at?: string | null;
  source?: string;
  repo_url?: string;
  error?: string | null;
}

export interface AccountSummaryItem {
  id: string;
  email: string;
  label: string;
  added_at?: string | null;
  active: boolean;
  authenticated: boolean;
  balance: number | null;
  rate_hourly: number;
  assignments_count: number;
  error?: string | null;
}

export interface BurningAccountRef {
  id: string;
  email: string;
  label: string;
  assignments_count: number;
  rate_hourly: number;
}

export interface AccountsOverview {
  active_id: string | null;
  count: number;
  total_balance?: number;
  items: AccountSummaryItem[];
  other_active_count: number;
  other_rate_hourly: number;
  other_burning_accounts: BurningAccountRef[];
}

export interface Snapshot {
  updated_at: string;
  cloud: {
    authenticated: boolean;
    direct_mode?: boolean;
    account_id?: string | null;
    account_label?: string | null;
    email: string | null;
    error: string | null;
    usage: UsageInfo | null;
    eligible_gpus: string[];
    ineligible_gpus: string[];
    eligible_tpus: string[];
    renewal: RenewalInfo;
    hardware_catalog?: Record<string, HardwareSpecRef>;
    pricing_meta?: PricingMeta;
    assignments: AssignmentItem[];
  };
  accounts?: AccountsOverview;
  preferences?: PreferencesInfo;
  alerts?: AlertsInfo;
  keepalive?: KeepAliveInfo;
  watchdog?: WatchdogStatusInfo;
  ledger?: CuLedgerInfo;
  secrets?: SecretsVaultInfo;
  daemon?: DaemonStatusInfo;
  detached_jobs?: DetachedJobItem[];
  ssh?: SshStatusInfo;
  public_api?: PublicApiInfo;
  drive_auth?: DriveAuthInfo;
  gpu_leases?: Record<string, GpuLeaseInfo>;
  heatmap?: HeatmapSummaryInfo;
  sniper_log_archive?: SniperLogArchiveSummary;
  sniper?: SniperInfo;
  web_sniper?: WebSniperInfo;
  proxy?: ProxyStateInfo;
  console_history?: ConsoleHistoryEntry[];
  update?: UpdateInfo;
  notice?: string | null;
  syncing?: boolean;
  from_cache?: boolean;
  cache_age_seconds?: number;
}

export interface ExecResult {
  ok: boolean;
  session: string;
  endpoint: string;
  hardware: string;
  shape: string;
  auto_created?: boolean;
  elapsed_seconds?: number;
  stdout?: string;
  stderr?: string;
  display?: string;
  images?: string[];
  image_previews?: Array<{ mime: string; data: string; path: string }>;
  errors?: Array<{ ename: string; evalue: string; traceback: string }>;
}

export interface HardwareOption {
  value: string;
  label: string;
  group: "cpu" | "gpu" | "tpu";
}

export interface DriveBlankNotebookItem {
  id: string;
  name: string;
  size: number | null;
  modified_time: string;
  cell_count?: number;
  reason?: string;
  reason_label?: string;
  web_view_link?: string;
  trashed?: boolean;
}

export interface DriveCleanupFailedItem {
  id: string;
  name: string;
  error: string;
}

export interface DriveBlankCleanupResult {
  ok: boolean;
  dry_run: boolean;
  drive_account: string;
  folder_found: boolean;
  folder_ids: string[];
  scanned_count: number;
  blank_count: number;
  skipped_count: number;
  trashed_count: number;
  failed_count: number;
  truncated: boolean;
  blank_files: DriveBlankNotebookItem[];
  skipped_files: DriveBlankNotebookItem[];
  failed_files: DriveCleanupFailedItem[];
  message: string;
}

export interface AppState {
  currentSnapshot: Snapshot | null;
  activeTab: "overview" | "sniper" | "console" | "history";
  isRefreshing: boolean;
  isRefreshingPricing: boolean;
  pollIntervalSeconds: number;
  pollTimer: number | null;
  sniperPollTimer: number | null;
  sniperPollBusy: boolean;
  refreshEpoch: number;
  sniperPollEpoch: number;
  filesLoadEpoch: number;
  consolePollErrorStreak: number;
  prefsInitialized: boolean;

  showSettings: boolean;
  savingSettings: boolean;
  checkingUpdate: boolean;
  installingUpdate: boolean;
  dismissingUpdate: boolean;
  confirmingSignOut: boolean;
  settingsPollDraft: number;
  settingsDefaultHwDraft: string;
  settingsAutoUpdateDraft: boolean;
  settingsKeepAliveDraft: boolean;
  settingsBillingDayDraft: number;
  settingsMonthlyGrantDraft: number;
  settingsPricingUrlDraft: string;
  settingsIdleAlertDraft: number;
  settingsLowBalanceDraft: number;
  settingsBalanceFloorDraft: number;
  settingsSpendingCapDraft: number;
  settingsKeepPathsDraft: string;
  settingsKeepDestDraft: string;
  settingsKeepLocalDirDraft: string;
  settingsHistoryLimitDraft: number;

  // Watchdog, SSH & Port Forwarding per-runtime drawers
  watchdogEditEndpoint: string | null;
  watchdogBusyEndpoint: string | null;
  watchdogMaxMinDraft: number;
  watchdogIdleMinDraft: number;
  watchdogSpendCapDraft: number;
  watchdogKeepPathsDraft: string;
  watchdogKeepLocalDraft: string;

  // P1: Secrets Vault, CU Ledger, Detached Daemon & Proxy Failover
  secretNameDraft: string;
  secretValueDraft: string;
  secretNoteDraft: string;
  secretsBusy: boolean;
  daemonBusy: boolean;
  ledgerHistoryHw: string;
  ledgerHistoryAccount: string;
  ledgerHistoryReason: string;
  ledgerHistoryDateFrom: string;
  ledgerHistoryDateTo: string;
  ledgerHistorySearch: string;
  ledgerHistoryEntries: LedgerSessionEntry[];
  ledgerHistoryTotalMatched: number;
  ledgerHistoryTotalArchived: number;
  ledgerHistoryHasMore: boolean;
  ledgerHistoryNextOffset: number;
  ledgerHistoryByHw: Record<string, number>;
  ledgerHistoryAccounts: string[];
  ledgerHistoryTotals: LedgerHistoryTotals | null;
  ledgerHistoryFilePath: string;
  ledgerHistoryLoading: boolean;
  ledgerHistoryExporting: boolean;
  ledgerHistoryLastExportPath: string;
  ledgerHistoryError: string | null;
  ledgerHistoryLoadedOnce: boolean;
  ledgerHistoryEpoch: number;

  sshPanelEndpoint: string | null;
  sshBusyEndpoint: string | null;
  sshConfigCache: Record<string, SshConfigInfo>;
  sshCustomRemotePortDraft: string;
  sshCustomLocalPortDraft: string;

  // Detached long jobs & 0-Token telemetry
  detachedJobBusy: boolean;
  selectedDetachedJobId: string | null;
  detachedJobLogText: string;
  detachedJobLineOffset: number;
  detachedJobDetail: DetachedJobItem | null;
  detachedHighlightLine: number | null;
  detachedAutoStopDraft: boolean;

  // Proxy settings drafts & probe states
  proxyEnabledDraft: boolean;
  proxyUrlDraft: string;
  proxyFallbackDraft: string;
  proxyBypassDraft: string;
  proxyAutoDiscoverDraft: boolean;
  proxyDetecting: boolean;
  proxyTesting: boolean;
  proxySaving: boolean;
  proxyCandidates: DetectedProxyCandidate[];
  proxyTestMessage: string | null;
  proxyTestOk: boolean | null;

  // Keep-alive & Sniper interactive states
  keepAliveBusy: boolean;
  sniperMode: "web" | "cli";
  sniperBusy: boolean;
  sniperHwDraft: string;
  sniperHighMemDraft: boolean;
  sniperIntervalDraft: number;
  sniperAccountDraft: string;
  sniperFallbackDraft: string;
  sniperMinVramDraft: number;
  sniperStartAtDraft: string;
  sniperOffPeakModeDraft: "off" | "adaptive" | "offpeak_only";
  sniperInitScriptDraft: string;
  sniperInitAutoStopDraft: boolean;
  sniperAutoMountDriveDraft: boolean;
  sniperDriveReadOnlyDraft: boolean;
  sniperDriveAccountDraft: string;
  webSniperBusy: boolean;
  webSniperAutoRejectDraft: boolean;
  webSniperWdMaxMinDraft: number;
  webSniperWdIdleMinDraft: number;
  webSniperWdSpendCapDraft: number;
  webSniperKeepPathsDraft: string;
  webSniperKeepLocalDraft: string;
  webSniperShowBridgeToken: boolean;
  webBridgeSecrets: {
    bridge_url: string;
    bridge_token: string;
    webhook_url: string;
  } | null;

  // Full per-chip sniper log archive viewer
  sniperLogTab: "live" | "archive";
  sniperArchiveHw: string;
  sniperArchiveMode: "all" | "poll" | "web";
  sniperArchiveLevel: "all" | "info" | "warn" | "success";
  sniperArchiveSearch: string;
  sniperArchiveEntries: SniperArchivedLogEntry[];
  sniperArchiveTotalMatched: number;
  sniperArchiveTotalArchived: number;
  sniperArchiveHasMore: boolean;
  sniperArchiveNextOffset: number;
  sniperArchiveFilePath: string;
  sniperArchiveDir: string;
  sniperArchiveByHw: Record<string, number>;
  sniperArchiveLoading: boolean;
  sniperArchiveExporting: boolean;
  sniperArchiveLastExportPath: string;
  sniperArchiveError: string | null;
  sniperArchiveLoadedOnce: boolean;
  sniperArchiveEpoch: number;

  authUrl: string | null;
  authCodeDraft: string;
  authBusy: boolean;
  authError: string | null;

  showAccountDrawer: boolean;
  showAddAccountForm: boolean;
  addAccountLabelDraft: string;
  addAccountCodeDraft: string;
  switchingAccountId: string | null;
  renamingAccountId: string | null;
  renameAccountDraft: string;
  confirmingRemoveAccountId: string | null;
  removingAccountId: string | null;

  toastMessage: string | null;
  toastType: "info" | "error" | "success";
  toastTimer: number | null;

  confirmingStopEndpoint: string | null;
  confirmRestartEndpoint: string | null;
  stoppingEndpoint: string | null;
  restartingEndpoint: string | null;
  probingEndpoint: string | null;
  driveMountBusyEndpoint: string | null;
  driveMountJobs: Record<string, DriveMountJobInfo>;
  copiedKey: string | null;
  copyTimer: number | null;

  showCreateForm: boolean;
  pricingFilter: "all" | "gpu" | "tpu" | "cpu";
  showAdvancedCreate: boolean;
  creatingRuntime: boolean;
  createNameDraft: string;
  createHwDraft: string;
  createHighMemDraft: boolean;
  createInitKernelDraft: boolean;
  createWorkDirDraft: string;
  createPackagesDraft: string;
  createEnvDraft: string;
  createStartupCodeDraft: string;

  showBillingEditor: boolean;
  savingBillingDay: boolean;
  billingDayDraft: number;
  billingGrantDraft: number;

  consoleTarget: string;
  consoleCode: string;
  consoleRunning: boolean;
  consoleJobId: string | null;
  consoleJobStatus: "idle" | "starting" | "running" | "done" | "error" | "interrupted";
  consoleJobElapsed: number;
  consoleInterrupting: boolean;
  consolePollTimer: number | null;
  lastExecResult: ExecResult | null;
  lastExecError: string | null;
  showConsoleHistory: boolean;
  consolePinBottom: boolean;
  consoleScrollTop: number | null;

  showFileBrowser: boolean;
  filesPath: string;
  filesSession: string | null;
  filesEntries: RemoteFileEntry[];
  filesLoading: boolean;
  filesError: string | null;
  filesUploading: boolean;
  filesDownloadingPath: string | null;
  filesShowPathUpload: boolean;
  filesLocalUploadDraft: string;
  filesDownloadDirDraft: string;
  filesLastDownloaded: string | null;
  confirmingDeleteFile: string | null;
  deletingFile: string | null;

  // v1.3.0: Bilingual UI, Public API v1beta, Quiet Hours, File Editor, xterm.js PTY & GPU Leases
  uiLocale: "zh" | "en";
  publicApiBusy: boolean;
  publicApiTosUrl: string | null;
  settingsApiBackendDraft: "auto" | "public" | "tunnel";
  settingsQuietEnabledDraft: boolean;
  settingsQuietStartDraft: string;
  settingsQuietEndDraft: string;
  settingsHotPoolDraft: boolean;
  settingsRsyncThresholdDraft: number;

  editorPath: string | null;
  editorSession: string | null;
  editorContent: string;
  editorOriginalContent: string;
  editorSha256: string;
  editorLoading: boolean;
  editorSaving: boolean;
  editorError: string | null;
  editorConflict: boolean;
  editorDiscardPrompt: string | null;
  editorEpoch: number;

  showTerminal: boolean;
  terminalId: string | null;
  terminalSession: string | null;
  terminalOpening: boolean;
  terminalConnected: boolean;
  terminalError: string | null;

  leaseBusyEndpoint: string | null;

  // v1.4.0: Zero-browser DriveFS OAuth & cross-account shared Drive defaults
  showDriveAuthForm: boolean;
  driveAuthUrl: string | null;
  driveAuthCodeDraft: string;
  driveAuthLabelDraft: string;
  driveAuthBusy: boolean;
  driveAuthError: string | null;
  driveDefaultsBusy: boolean;

  // v1.7.9: Safe blank Colab notebook cleanup (preview + move to Google Drive Trash)
  showBlankCleanupPanel: boolean;
  driveCleanupDriveAccount: string;
  driveCleanupScanning: boolean;
  driveCleanupTrashing: boolean;
  driveCleanupResult: DriveBlankCleanupResult | null;
  driveCleanupSelectedIds: string[];
  driveCleanupError: string | null;
  driveCleanupEpoch: number;
}
