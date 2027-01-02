import { FALLBACK_CATALOG, localizeHardwareSpec } from "./constants.js";
import { t } from "./i18n.js";
import type {
  AppState,
  ExecResult,
  HardwareOption,
  HardwareSpecRef,
  Snapshot,
} from "./types.js";

export const state: AppState = {
  currentSnapshot: null,
  activeTab: "overview",
  isRefreshing: false,
  isRefreshingPricing: false,
  pollIntervalSeconds: 15,
  pollTimer: null,
  sniperPollTimer: null,
  sniperPollBusy: false,
  refreshEpoch: 0,
  sniperPollEpoch: 0,
  filesLoadEpoch: 0,
  consolePollErrorStreak: 0,
  prefsInitialized: false,

  showSettings: false,
  savingSettings: false,
  checkingUpdate: false,
  installingUpdate: false,
  dismissingUpdate: false,
  confirmingSignOut: false,
  settingsPollDraft: 15,
  settingsDefaultHwDraft: "CPU",
  settingsAutoUpdateDraft: true,
  settingsKeepAliveDraft: true,
  settingsBillingDayDraft: 0,
  settingsMonthlyGrantDraft: 200,
  settingsPricingUrlDraft: "",
  settingsIdleAlertDraft: 20,
  settingsLowBalanceDraft: 20,
  settingsBalanceFloorDraft: 0,
  settingsSpendingCapDraft: 0,
  settingsKeepPathsDraft: "",
  settingsKeepDestDraft: "/content/drive/MyDrive/colabhub_keep",
  settingsKeepLocalDirDraft: "",
  settingsHistoryLimitDraft: 10,

  watchdogEditEndpoint: null,
  watchdogBusyEndpoint: null,
  watchdogMaxMinDraft: 120,
  watchdogIdleMinDraft: 30,
  watchdogSpendCapDraft: 0,
  watchdogKeepPathsDraft: "",
  watchdogKeepLocalDraft: "",

  secretNameDraft: "",
  secretValueDraft: "",
  secretNoteDraft: "",
  secretsBusy: false,
  daemonBusy: false,
  ledgerHistoryHw: "",
  ledgerHistoryAccount: "",
  ledgerHistoryReason: "",
  ledgerHistoryDateFrom: "",
  ledgerHistoryDateTo: "",
  ledgerHistorySearch: "",
  ledgerHistoryEntries: [],
  ledgerHistoryTotalMatched: 0,
  ledgerHistoryTotalArchived: 0,
  ledgerHistoryHasMore: false,
  ledgerHistoryNextOffset: 0,
  ledgerHistoryByHw: {},
  ledgerHistoryAccounts: [],
  ledgerHistoryTotals: null,
  ledgerHistoryFilePath: "",
  ledgerHistoryLoading: false,
  ledgerHistoryExporting: false,
  ledgerHistoryLastExportPath: "",
  ledgerHistoryError: null,
  ledgerHistoryLoadedOnce: false,
  ledgerHistoryEpoch: 0,

  sshPanelEndpoint: null,
  sshBusyEndpoint: null,
  sshConfigCache: {},
  sshCustomRemotePortDraft: "",
  sshCustomLocalPortDraft: "",

  detachedJobBusy: false,
  selectedDetachedJobId: null,
  detachedJobLogText: "",
  detachedJobLineOffset: 0,
  detachedJobDetail: null,
  detachedHighlightLine: null,
  detachedAutoStopDraft: false,

  proxyEnabledDraft: false,
  proxyUrlDraft: "",
  proxyFallbackDraft: "",
  proxyBypassDraft: "localhost,127.0.0.1,::1",
  proxyAutoDiscoverDraft: true,
  proxyDetecting: false,
  proxyTesting: false,
  proxySaving: false,
  proxyCandidates: [],
  proxyTestMessage: null,
  proxyTestOk: null,

  keepAliveBusy: false,
  sniperMode: "web",
  sniperBusy: false,
  sniperHwDraft: "L4",
  sniperHighMemDraft: false,
  sniperIntervalDraft: 30,
  sniperAccountDraft: "",
  sniperFallbackDraft: "",
  sniperMinVramDraft: 0,
  sniperStartAtDraft: "",
  sniperOffPeakModeDraft: "off",
  sniperInitScriptDraft: "",
  sniperInitAutoStopDraft: false,
  sniperAutoMountDriveDraft: false,
  sniperDriveReadOnlyDraft: false,
  sniperDriveAccountDraft: "",
  webSniperBusy: false,
  webSniperAutoRejectDraft: false,
  webSniperWdMaxMinDraft: 0,
  webSniperWdIdleMinDraft: 0,
  webSniperWdSpendCapDraft: 0,
  webSniperKeepPathsDraft: "",
  webSniperKeepLocalDraft: "",
  webSniperShowBridgeToken: false,
  webBridgeSecrets: null,

  sniperLogTab: "live",
  sniperArchiveHw: "",
  sniperArchiveMode: "all",
  sniperArchiveLevel: "all",
  sniperArchiveSearch: "",
  sniperArchiveEntries: [],
  sniperArchiveTotalMatched: 0,
  sniperArchiveTotalArchived: 0,
  sniperArchiveHasMore: false,
  sniperArchiveNextOffset: 0,
  sniperArchiveFilePath: "",
  sniperArchiveDir: "",
  sniperArchiveByHw: {},
  sniperArchiveLoading: false,
  sniperArchiveExporting: false,
  sniperArchiveLastExportPath: "",
  sniperArchiveError: null,
  sniperArchiveLoadedOnce: false,
  sniperArchiveEpoch: 0,

  authUrl: null,
  authCodeDraft: "",
  authBusy: false,
  authError: null,

  showAccountDrawer: false,
  showAddAccountForm: false,
  addAccountLabelDraft: "",
  addAccountCodeDraft: "",
  switchingAccountId: null,
  renamingAccountId: null,
  renameAccountDraft: "",
  confirmingRemoveAccountId: null,
  removingAccountId: null,

  toastMessage: null,
  toastType: "info",
  toastTimer: null,

  confirmingStopEndpoint: null,
  confirmRestartEndpoint: null,
  stoppingEndpoint: null,
  restartingEndpoint: null,
  probingEndpoint: null,
  driveMountBusyEndpoint: null,
  driveMountJobs: {},
  copiedKey: null,
  copyTimer: null,

  showCreateForm: false,
  pricingFilter: "all",
  showAdvancedCreate: false,
  creatingRuntime: false,
  createNameDraft: "",
  createHwDraft: "CPU",
  createHighMemDraft: false,
  createInitKernelDraft: true,
  createWorkDirDraft: "/content",
  createPackagesDraft: "",
  createEnvDraft: "",
  createStartupCodeDraft: "",

  showBillingEditor: false,
  savingBillingDay: false,
  billingDayDraft: 1,
  billingGrantDraft: 200,

  consoleTarget: "auto:CPU",
  consoleCode:
    "import platform, os\nprint('Host:', platform.node(), '| CWD:', os.getcwd())",
  consoleRunning: false,
  consoleJobId: null,
  consoleJobStatus: "idle",
  consoleJobElapsed: 0,
  consoleInterrupting: false,
  consolePollTimer: null,
  lastExecResult: null,
  lastExecError: null,
  showConsoleHistory: true,
  consolePinBottom: true,
  consoleScrollTop: null,

  showFileBrowser: false,
  filesPath: "/content",
  filesSession: null,
  filesEntries: [],
  filesLoading: false,
  filesError: null,
  filesUploading: false,
  filesDownloadingPath: null,
  filesShowPathUpload: false,
  filesLocalUploadDraft: "",
  filesDownloadDirDraft: "",
  filesLastDownloaded: null,
  confirmingDeleteFile: null,
  deletingFile: null,

  uiLocale: "zh",
  publicApiBusy: false,
  publicApiTosUrl: null,
  settingsApiBackendDraft: "auto",
  settingsQuietEnabledDraft: false,
  settingsQuietStartDraft: "02:00",
  settingsQuietEndDraft: "07:00",
  settingsHotPoolDraft: true,
  settingsRsyncThresholdDraft: 16,

  editorPath: null,
  editorSession: null,
  editorContent: "",
  editorOriginalContent: "",
  editorSha256: "",
  editorLoading: false,
  editorSaving: false,
  editorError: null,
  editorConflict: false,
  editorDiscardPrompt: null,
  editorEpoch: 0,

  showTerminal: false,
  terminalId: null,
  terminalSession: null,
  terminalOpening: false,
  terminalConnected: false,
  terminalError: null,

  leaseBusyEndpoint: null,

  showDriveAuthForm: false,
  driveAuthUrl: null,
  driveAuthCodeDraft: "",
  driveAuthLabelDraft: "",
  driveAuthBusy: false,
  driveAuthError: null,
  driveDefaultsBusy: false,

  showBlankCleanupPanel: false,
  driveCleanupDriveAccount: "",
  driveCleanupScanning: false,
  driveCleanupTrashing: false,
  driveCleanupResult: null,
  driveCleanupSelectedIds: [],
  driveCleanupError: null,
  driveCleanupEpoch: 0,
};

export function escapeHtml(value: unknown): string {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function isUserTyping(): boolean {
  const el = document.activeElement;
  if (!el) return false;
  if (el.closest("#xterm-mount")) return true;
  const tag = el.tagName.toUpperCase();
  if (tag === "TEXTAREA" || tag === "SELECT") return true;
  if (tag === "INPUT") {
    const inp = el as HTMLInputElement;
    if (inp.readOnly || inp.disabled) return false;
    const tp = (inp.type || "text").toLowerCase();
    return !["checkbox", "radio", "button", "submit", "reset", "file", "range"].includes(tp);
  }
  return false;
}

export function formatLocalTime(iso: string | undefined | null): string {
  if (!iso) return "--:--:--";
  try {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  } catch {
    return iso;
  }
}

export function formatTtl(sec: number): string {
  if (!Number.isFinite(sec) || sec <= 0) return t("即将刷新", "Refreshing");
  const mins = Math.floor(sec / 60);
  if (mins < 60) return `${mins}m`;
  const hrs = Math.floor(mins / 60);
  const rem = mins % 60;
  return rem > 0 ? `${hrs}h ${rem}m` : `${hrs}h`;
}

export function formatBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || !Number.isFinite(bytes)) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function getUpdateCommand(): string {
  return "git -C ~/.gemini/config/plugins/colabhub pull";
}

export function getHardwareRef(snap: Snapshot | null, hw: string): HardwareSpecRef {
  const key = (hw || "CPU").toUpperCase();
  const base =
    snap?.cloud.hardware_catalog?.[key] ||
    FALLBACK_CATALOG[key] || {
      vram: t("以实时检测为准", "Live probe"),
      ram_standard: "Standard",
      ram_high_mem: "High-RAM",
      supports_high_mem: true,
      note: t("Google Colab 云端加速实例", "Google Colab accelerator"),
    };
  return localizeHardwareSpec(key, base);
}

export function hardwareTier(hw: string): "cpu" | "t4" | "mid" | "high" | "tpu" {
  const upper = (hw || "CPU").toUpperCase();
  if (upper === "CPU" || upper === "NONE") return "cpu";
  if (upper.includes("A100") || upper.includes("H100")) return "high";
  if (upper.includes("L4") || upper.includes("G4")) return "mid";
  if (upper.includes("V5") || upper.includes("V6") || upper.includes("TPU")) {
    return "tpu";
  }
  return "t4";
}

export function hardwareBadgeClass(hw: string): string {
  const tier = hardwareTier(hw);
  if (tier === "cpu") return "badge-cpu";
  if (tier === "high") return "badge-high-gpu";
  if (tier === "mid") return "badge-mid-gpu";
  if (tier === "tpu") return "badge-tpu";
  return "badge-t4";
}

export function hardwareAccentClass(hw: string): string {
  return `accent-${hardwareTier(hw)}`;
}

export function pctTone(pct: number): string {
  if (pct >= 88) return "tone-danger";
  if (pct >= 68) return "tone-warn";
  return "tone-ok";
}

export function formatModelRate(
  ref: HardwareSpecRef,
  highMem = false
): { text: string; rate: number | null; isLive: boolean } {
  const useHm = highMem && ref.supports_high_mem && ref.rate_high_mem != null;
  const rate = useHm ? ref.rate_high_mem ?? null : ref.rate_standard ?? null;
  const src = useHm ? ref.rate_high_mem_source : ref.rate_standard_source;
  const isLive = src === "live";
  if (rate === null || rate === undefined) {
    return { text: t("待实测", "TBD"), rate: null, isLive: false };
  }
  const prefix = isLive ? "" : "~";
  return { text: `${prefix}${rate.toFixed(2)} CU/hr`, rate, isLive };
}

export function buildHardwareOptions(snap: Snapshot): HardwareOption[] {
  const opts: HardwareOption[] = [{ value: "CPU", label: "CPU", group: "cpu" }];
  const seen = new Set<string>(["CPU"]);
  const gpuOrder = ["T4", "L4", "A100", "G4", "H100"];
  const eligibleGpus = (snap.cloud.eligible_gpus || []).map((g) => g.toUpperCase());
  const eligibleGpuSet = new Set(eligibleGpus);

  for (const g of gpuOrder) {
    if ((eligibleGpuSet.size === 0 || eligibleGpuSet.has(g)) && !seen.has(g)) {
      opts.push({ value: g, label: g, group: "gpu" });
      seen.add(g);
    }
  }
  for (const g of eligibleGpus) {
    if (!seen.has(g)) {
      opts.push({ value: g, label: g, group: "gpu" });
      seen.add(g);
    }
  }
  for (const tRaw of snap.cloud.eligible_tpus || []) {
    const t = tRaw.toUpperCase();
    if (!seen.has(t)) {
      opts.push({ value: t, label: t, group: "tpu" });
      seen.add(t);
    }
  }
  return opts;
}

export function buildCombinedOutput(r: ExecResult): string {
  const parts: string[] = [];
  if (r.stdout) parts.push(r.stdout);
  if (r.display) parts.push(r.display);
  if (r.stderr) parts.push(`[stderr]\n${r.stderr}`);
  if (r.errors && r.errors.length > 0) {
    for (const err of r.errors) {
      parts.push(err.traceback || `${err.ename}: ${err.evalue}`);
    }
  }
  return parts.join("\n").trim() || t("(无文本输出)", "(no text output)");
}

export function parseEnvDraft(
  raw: string
): { env: Record<string, string> | null; error?: string } {
  const trimmed = raw.trim();
  if (!trimmed) return { env: null };
  const result: Record<string, string> = {};
  for (const line of trimmed.split(/\r?\n/)) {
    const l = line.trim();
    if (!l || l.startsWith("#")) continue;
    const eq = l.indexOf("=");
    if (eq <= 0) {
      return {
        env: null,
        error: t(
          `环境变量格式错误（应为 KEY=VALUE）：${l}`,
          `Invalid env var format (expected KEY=VALUE): ${l}`
        ),
      };
    }
    const k = l.slice(0, eq).trim();
    const v = l.slice(eq + 1).trim();
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(k)) {
      return {
        env: null,
        error: t(`无效的环境变量名：${k}`, `Invalid env var name: ${k}`),
      };
    }
    result[k] = v;
  }
  return { env: Object.keys(result).length > 0 ? result : null };
}

export function parsePackagesDraft(raw: string): string[] | null {
  const parts = raw
    .split(/[\s,]+/)
    .map((s) => s.trim())
    .filter(Boolean);
  return parts.length > 0 ? parts : null;
}
