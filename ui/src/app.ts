import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";
import { FitAddon } from "@xterm/addon-fit";
import { Terminal } from "@xterm/xterm";

import { ICONS } from "./constants.js";
import { setLocale, t } from "./i18n.js";
import {
  buildCombinedOutput,
  escapeHtml,
  formatLocalTime,
  getHardwareRef,
  getUpdateCommand,
  isUserTyping,
  parseEnvDraft,
  parsePackagesDraft,
  state,
} from "./store.js";
import type { ExecResult, Snapshot } from "./types.js";
import {
  renderAccountDrawer,
  renderAccountTrigger,
  renderOtherAccountsBurnBanner,
} from "./views/accounts.js";
import { renderConsoleTab } from "./views/console.js";
import { resolveEffectiveCleanupDriveAccount } from "./views/drive_cleanup.js";
import { renderHistoryTab } from "./views/history.js";
import { renderOnboarding } from "./views/onboarding.js";
import { renderOverviewTab } from "./views/overview.js";
import { renderSettingsPanel, renderUpdatePopup } from "./views/settings.js";
import { renderSniperTab } from "./views/sniper.js";

const app = new App({ name: "ColabHub", version: "1.7.10" }, {});

// Persistent xterm.js instance + host element preserved across full dashboard re-renders
let xtermInstance: Terminal | null = null;
let xtermFitAddon: FitAddon | null = null;
let xtermHostEl: HTMLDivElement | null = null;
let xtermResizeObserver: ResizeObserver | null = null;
let terminalPollEpoch = 0;
let terminalPollLoopEpoch = 0;
let terminalPollLoopTermId: string | null = null;

// Serialized coalescing write queue for xterm input & Ctrl+C (C-13)
let terminalWriteBuffer = "";
let terminalWriteFlushTimer: number | null = null;
let terminalWriteChain: Promise<void> = Promise.resolve();
let terminalWriteEpoch = 0;

// Pending editor discard action when user has unsaved edits (H-19)
let pendingEditorDiscardAction: (() => void) | null = null;

// Lightweight 1s local countdown timer for 60s pending_shutdowns (H-20)
let pendingShutdownTimer: number | null = null;
let pendingShutdownSyncedAt = 0;
let pendingShutdownZeroRefreshed = false;

// Instant-open stale-while-revalidate follow-up tracking (v1.6.9)
let syncingFollowupForUpdatedAt: string | null = null;
let bootFallbackTimer: number | null = null;

function resetTerminalWriteQueue() {
  terminalWriteEpoch++;
  terminalWriteBuffer = "";
  if (terminalWriteFlushTimer !== null) {
    window.clearTimeout(terminalWriteFlushTimer);
    terminalWriteFlushTimer = null;
  }
}

function enqueueTerminalWrite(data: string, immediate = false) {
  if (!state.terminalId || !state.terminalConnected || !data) return;
  const tid = state.terminalId;
  const epoch = terminalWriteEpoch;
  terminalWriteBuffer += data;

  const flush = () => {
    if (terminalWriteFlushTimer !== null) {
      window.clearTimeout(terminalWriteFlushTimer);
      terminalWriteFlushTimer = null;
    }
    if (epoch !== terminalWriteEpoch || !terminalWriteBuffer) return;
    const payload = terminalWriteBuffer;
    terminalWriteBuffer = "";
    terminalWriteChain = terminalWriteChain
      .then(async () => {
        if (
          epoch !== terminalWriteEpoch ||
          state.terminalId !== tid ||
          !state.terminalConnected
        ) {
          return;
        }
        const res = await app.callServerTool({
          name: "app_terminal",
          arguments: { action: "write", term_id: tid, data: payload },
        });
        if (epoch !== terminalWriteEpoch || state.terminalId !== tid) return;
        const sc: any = res.structuredContent;
        if (sc?.output && xtermInstance) {
          xtermInstance.write(String(sc.output));
        }
        if (sc?.closed) {
          state.terminalConnected = false;
          state.terminalId = null;
          terminalPollEpoch++;
          render();
        }
      })
      .catch(() => {});
  };

  if (immediate) {
    flush();
  } else if (terminalWriteFlushTimer === null) {
    terminalWriteFlushTimer = window.setTimeout(flush, 8);
  }
}

function pauseTerminalPolling() {
  terminalPollEpoch++;
  if (state.terminalOpening) {
    state.terminalOpening = false;
  }
}

function maybeResumeTerminalPoll() {
  if (
    state.activeTab === "console" &&
    !state.showSettings &&
    state.showTerminal &&
    state.terminalConnected &&
    state.terminalId
  ) {
    if (
      terminalPollLoopEpoch !== terminalPollEpoch ||
      terminalPollLoopTermId !== state.terminalId
    ) {
      const nextEpoch = ++terminalPollEpoch;
      void startTerminalPollLoop(state.terminalId, nextEpoch);
    }
  }
}

function setActiveTab(tab: "overview" | "sniper" | "console" | "history") {
  if (state.activeTab === tab) return;
  if (state.activeTab === "console" && tab !== "console") {
    pauseTerminalPolling();
  }
  state.activeTab = tab;
  render();
  if (tab === "console") {
    maybeResumeTerminalPoll();
  } else if (tab === "history") {
    void handleLoadLedgerHistory({ append: false, limit: 50 });
  }
}

function isEditorDirty(): boolean {
  return Boolean(
    state.editorPath && state.editorContent !== state.editorOriginalContent
  );
}

function clearEditorState() {
  state.editorEpoch++;
  state.editorPath = null;
  state.editorSession = null;
  state.editorContent = "";
  state.editorOriginalContent = "";
  state.editorSha256 = "";
  state.editorLoading = false;
  state.editorSaving = false;
  state.editorError = null;
  state.editorConflict = false;
  state.editorDiscardPrompt = null;
  pendingEditorDiscardAction = null;
}

function requestEditorDiscardOrRun(promptMsg: string, action: () => void) {
  if (!isEditorDirty()) {
    state.editorDiscardPrompt = null;
    pendingEditorDiscardAction = null;
    action();
    return;
  }
  state.editorDiscardPrompt = promptMsg;
  pendingEditorDiscardAction = action;
  render();
}

function isEditingInTerminalOrEditor(): boolean {
  const el = document.activeElement;
  if (!el) return false;
  if (el.id === "file-editor-textarea") return true;
  if (el.closest("#xterm-mount")) return true;
  return false;
}

function ensureXtermInstance(): { term: Terminal; fit: FitAddon; host: HTMLDivElement } {
  if (!xtermInstance || !xtermFitAddon || !xtermHostEl) {
    xtermHostEl = document.createElement("div");
    xtermHostEl.style.width = "100%";
    xtermHostEl.style.height = "100%";
    xtermInstance = new Terminal({
      cursorBlink: true,
      fontSize: 12,
      fontFamily: "Menlo, Monaco, 'SFMono-Regular', 'JetBrains Mono', monospace",
      theme: {
        background: "#111318",
        foreground: "#e6edf3",
        cursor: "#f9ab00",
      },
      scrollback: 3000,
    });
    xtermFitAddon = new FitAddon();
    xtermInstance.loadAddon(xtermFitAddon);
    xtermInstance.open(xtermHostEl);

    xtermInstance.onData((data) => {
      enqueueTerminalWrite(data, false);
    });

    xtermInstance.onResize(({ cols, rows }) => {
      if (!state.terminalId || !state.terminalConnected) return;
      void app
        .callServerTool({
          name: "app_terminal",
          arguments: { action: "resize", term_id: state.terminalId, cols, rows },
        })
        .catch(() => {});
    });
  }
  return { term: xtermInstance, fit: xtermFitAddon, host: xtermHostEl };
}

function attachXtermToDom() {
  if (!state.showTerminal || state.activeTab !== "console" || state.showSettings) return;
  const mount = document.getElementById("xterm-mount");
  if (!mount) return;
  const { fit, host } = ensureXtermInstance();
  if (host.parentElement !== mount) {
    mount.innerHTML = "";
    mount.appendChild(host);
  }
  try {
    fit.fit();
  } catch {}
  if (xtermResizeObserver) {
    xtermResizeObserver.disconnect();
  }
  if (typeof ResizeObserver !== "undefined") {
    xtermResizeObserver = new ResizeObserver(() => {
      try {
        xtermFitAddon?.fit();
      } catch {}
    });
    xtermResizeObserver.observe(mount);
  }
}

async function startTerminalPollLoop(termId: string, myEpoch: number) {
  terminalPollLoopEpoch = myEpoch;
  terminalPollLoopTermId = termId;
  try {
    while (
      myEpoch === terminalPollEpoch &&
      state.terminalConnected &&
      state.terminalId === termId &&
      state.showTerminal &&
      state.activeTab === "console" &&
      !state.showSettings
    ) {
      const res = await app.callServerTool({
        name: "app_terminal",
        arguments: { action: "poll", term_id: termId, wait_ms: 350 },
      });
      if (myEpoch !== terminalPollEpoch || state.terminalId !== termId) break;
      const sc: any = res.structuredContent;
      if (sc?.output && xtermInstance) {
        xtermInstance.write(String(sc.output));
      }
      if (res.isError || sc?.closed) {
        state.terminalConnected = false;
        state.terminalId = null;
        if (xtermInstance) {
          xtermInstance.write(
            `\r\n\x1b[33m[ColabHub SSH PTY closed${sc?.exit_code != null ? ` (exit ${sc.exit_code})` : ""}]\x1b[0m\r\n`
          );
        }
        render();
        break;
      }
    }
  } catch {
    if (myEpoch === terminalPollEpoch && state.terminalId === termId) {
      state.terminalConnected = false;
      render();
    }
  } finally {
    if (myEpoch === terminalPollLoopEpoch) {
      terminalPollLoopTermId = null;
    }
  }
}

async function handleOpenTerminal(sessionOverride?: string) {
  if (state.terminalOpening) return;
  const targetSession = sessionOverride || getActiveFileSession();
  if (!targetSession) {
    showToast(t("请先创建或选择一个运行中的实例", "Select or create a running runtime first"), "error");
    return;
  }

  // C-12: If an active terminal is open for a DIFFERENT session, close it cleanly first
  if (state.terminalId && state.terminalSession && state.terminalSession !== targetSession) {
    const oldTid = state.terminalId;
    const closeEpoch = ++terminalPollEpoch;
    resetTerminalWriteQueue();
    state.terminalId = null;
    state.terminalConnected = false;
    state.terminalOpening = true;
    try {
      await app.callServerTool({
        name: "app_terminal",
        arguments: { action: "close", term_id: oldTid },
      });
    } catch {}
    if (closeEpoch !== terminalPollEpoch) {
      return;
    }
  }

  const openEpoch = ++terminalPollEpoch;
  state.showTerminal = true;
  state.terminalOpening = true;
  state.terminalError = null;
  state.terminalSession = targetSession;
  render();
  const { term, fit } = ensureXtermInstance();
  try {
    fit.fit();
  } catch {}
  try {
    const res = await app.callServerTool({
      name: "app_terminal",
      arguments: {
        action: "open",
        session: targetSession,
        cols: term.cols || 100,
        rows: term.rows || 26,
      },
    });
    const sc: any = res.structuredContent;
    if (openEpoch !== terminalPollEpoch) {
      if (sc?.term_id) {
        void app
          .callServerTool({
            name: "app_terminal",
            arguments: { action: "close", term_id: String(sc.term_id) },
          })
          .catch(() => {});
      }
      return;
    }
    if (res.isError || sc?.ok === false || !sc?.term_id) {
      state.terminalError = sc?.error || t("启动 SSH 终端失败", "Failed to open SSH terminal");
      state.terminalConnected = false;
    } else {
      resetTerminalWriteQueue();
      state.terminalId = String(sc.term_id);
      state.terminalSession = String(sc.session || targetSession);
      state.terminalConnected = true;
      state.terminalError = null;
      if (!sc.reused) {
        term.reset();
        term.write(`\x1b[36m[ColabHub] Connected to ${state.terminalSession} via ControlMaster SSH...\x1b[0m\r\n`);
      } else if (sc.replay_output) {
        // L-1: Replay buffered output when re-attaching a reused PTY
        term.reset();
        term.write(String(sc.replay_output));
      }
      if (sc.output) {
        term.write(String(sc.output));
      }
      void startTerminalPollLoop(state.terminalId, openEpoch);
    }
  } catch (err: any) {
    if (openEpoch !== terminalPollEpoch) return;
    state.terminalError = `${t("启动终端失败", "Terminal error")}: ${err?.message || err}`;
    state.terminalConnected = false;
  } finally {
    if (openEpoch === terminalPollEpoch) {
      state.terminalOpening = false;
      render();
      // H-19: Focus xterm AFTER render() completes so focus isn't lost on DOM replacement
      if (
        state.terminalConnected &&
        state.showTerminal &&
        state.activeTab === "console" &&
        !state.showSettings &&
        xtermInstance
      ) {
        xtermInstance.focus();
      }
    }
  }
}

async function handleCloseTerminal() {
  terminalPollEpoch++;
  resetTerminalWriteQueue();
  const tid = state.terminalId;
  state.terminalId = null;
  state.terminalSession = null;
  state.terminalOpening = false;
  state.terminalConnected = false;
  state.showTerminal = false;
  state.terminalError = null;
  render();
  if (tid) {
    try {
      await app.callServerTool({
        name: "app_terminal",
        arguments: { action: "close", term_id: tid },
      });
    } catch {}
  }
}

async function handleToggleLocale() {
  const prevLoc = state.uiLocale;
  const nextLoc = prevLoc === "en" ? "zh" : "en";
  state.refreshEpoch++;
  state.sniperPollEpoch++;
  state.uiLocale = nextLoc;
  setLocale(nextLoc);
  render();
  try {
    const res = await app.callServerTool({
      name: "app_settings",
      arguments: { action: "save", ui_locale: nextLoc },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      state.uiLocale = prevLoc;
      setLocale(prevLoc);
      showToast(sc?.error || t("切换语言失败", "Failed to save language preference"), "error");
      render();
    } else {
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    state.uiLocale = prevLoc;
    setLocale(prevLoc);
    showToast(`${t("切换语言失败", "Failed to save language")}: ${err?.message || err}`, "error");
    render();
  }
}

async function handlePublicApiAction(action: "init_quota_project" | "check_specs" | "set_backend") {
  if (state.publicApiBusy) return;
  state.publicApiBusy = true;
  state.publicApiTosUrl = null;
  render();
  try {
    const actionMap: Record<string, string> = {
      init_quota_project: "api_init",
      check_specs: "check_specs",
      set_backend: "set_backend",
    };
    const res = await app.callServerTool({
      name: "colab_runtime",
      arguments: {
        action: actionMap[action] || "api_status",
        backend: state.settingsApiBackendDraft,
      },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      if (sc?.code === "TOS_NOT_ACCEPTED" && sc?.tos_url) {
        state.publicApiTosUrl = String(sc.tos_url);
      }
      showToast(sc?.error || t("Public API 操作失败", "Public API action failed"), "error");
    } else {
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    showToast(`${t("Public API 操作失败", "Public API error")}: ${err?.message || err}`, "error");
  } finally {
    state.publicApiBusy = false;
    render();
  }
}

async function handleCancelPendingShutdown(
  sessionOrEp: string,
  ep: string,
  accountId = ""
) {
  state.watchdogBusyEndpoint = ep;
  render();
  try {
    const args: Record<string, unknown> = {
      action: "cancel_shutdown",
      session: sessionOrEp,
      snooze_minutes: 30,
    };
    if (accountId) {
      args.account = accountId;
    }
    const res = await app.callServerTool({
      name: "colab_watchdog",
      arguments: args,
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("取消关机失败", "Failed to cancel shutdown"), "error");
    } else {
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    showToast(`${t("取消关机失败", "Cancel shutdown error")}: ${err?.message || err}`, "error");
  } finally {
    state.watchdogBusyEndpoint = null;
    render();
  }
}

async function handleGpuLeaseAction(
  action: "acquire" | "release",
  endpoint: string,
  sessionName = ""
) {
  if (state.leaseBusyEndpoint) return;
  state.leaseBusyEndpoint = endpoint;
  render();
  try {
    const res = await app.callServerTool({
      name: "colab_gpu_lease",
      arguments:
        action === "acquire"
          ? {
              action: "acquire",
              endpoint_or_name: sessionName || endpoint,
              owner: "dashboard-user",
              note: "Locked from ColabHub dashboard",
              ttl_minutes: 120,
            }
          : {
              action: "release",
              endpoint_or_name: endpoint,
              force: true,
            },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("租约操作失败", "Lease action failed"), "error");
    } else {
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    showToast(`${t("租约操作失败", "Lease error")}: ${err?.message || err}`, "error");
  } finally {
    state.leaseBusyEndpoint = null;
    render();
  }
}

async function handleOpenFileEditor(remotePath: string, forceDiscard = false) {
  const targetSession = state.filesSession || getActiveFileSession();
  if (!targetSession) return;
  if (!forceDiscard && isEditorDirty()) {
    const isReload = state.editorPath === remotePath && state.editorSession === targetSession;
    requestEditorDiscardOrRun(
      isReload
        ? t(
            `文件 ${state.editorPath} 有未保存修改，确认重新加载并覆盖？`,
            `Unsaved changes in ${state.editorPath}. Reload from remote and discard edits?`
          )
        : t(
            `文件 ${state.editorPath} 有未保存修改，确认放弃并打开 ${remotePath}？`,
            `Unsaved changes in ${state.editorPath}. Discard edits and open ${remotePath}?`
          ),
      () => {
        void handleOpenFileEditor(remotePath, true);
      }
    );
    return;
  }
  const epoch = ++state.editorEpoch;
  state.editorDiscardPrompt = null;
  pendingEditorDiscardAction = null;
  state.editorPath = remotePath;
  state.editorSession = targetSession;
  state.editorContent = "";
  state.editorOriginalContent = "";
  state.editorSha256 = "";
  state.editorLoading = true;
  state.editorSaving = false;
  state.editorError = null;
  state.editorConflict = false;
  render();
  try {
    const res = await app.callServerTool({
      name: "app_file_editor",
      arguments: { action: "read", remote_path: remotePath, session: targetSession },
    });
    if (epoch !== state.editorEpoch) return;
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      state.editorError = sc?.error || t("读取文件失败", "Failed to read file");
      state.editorContent = "";
      state.editorOriginalContent = "";
      state.editorSha256 = "";
    } else {
      state.editorContent = String(sc.content ?? "");
      state.editorOriginalContent = state.editorContent;
      state.editorSha256 = String(sc.sha256 || "");
      state.editorError = null;
    }
  } catch (err: any) {
    if (epoch !== state.editorEpoch) return;
    state.editorError = `${t("读取文件失败", "Read error")}: ${err?.message || err}`;
  } finally {
    if (epoch === state.editorEpoch) {
      state.editorLoading = false;
      render();
    }
  }
}

async function handleSaveFileEditor(force = false) {
  if (!state.editorPath || state.editorSaving || state.editorLoading) return;
  const targetSession = state.editorSession || state.filesSession || getActiveFileSession();
  if (!targetSession) return;
  const epoch = ++state.editorEpoch;
  const targetPath = state.editorPath;
  const savedContent = state.editorContent;
  const expectedSha = state.editorSha256;
  state.editorSaving = true;
  state.editorError = null;
  render();
  try {
    const res = await app.callServerTool({
      name: "app_file_editor",
      arguments: {
        action: "write",
        remote_path: targetPath,
        content: savedContent,
        expected_sha256: expectedSha,
        force,
        session: targetSession,
      },
    });
    if (epoch !== state.editorEpoch) return;
    const sc: any = res.structuredContent;
    if (sc?.conflict) {
      state.editorConflict = true;
      state.editorError = sc.error || t("远端文件已被修改（SHA-256 冲突）", "Remote file modified (SHA-256 conflict)");
    } else if (res.isError || sc?.ok === false) {
      state.editorError = sc?.error || t("保存文件失败", "Failed to save file");
    } else {
      state.editorConflict = false;
      state.editorError = null;
      state.editorSha256 = String(sc.sha256 || "");
      state.editorOriginalContent = savedContent;
      showToast(`${t("已保存", "Saved")} ${targetPath}`, "success");
    }
  } catch (err: any) {
    if (epoch !== state.editorEpoch) return;
    state.editorError = `${t("保存失败", "Save error")}: ${err?.message || err}`;
  } finally {
    if (epoch === state.editorEpoch) {
      state.editorSaving = false;
      render();
    }
  }
}

function showToast(msg: string, type: "info" | "error" | "success" = "info") {
  state.toastMessage = msg;
  state.toastType = type;
  if (state.toastTimer !== null) window.clearTimeout(state.toastTimer);
  state.toastTimer = window.setTimeout(() => {
    state.toastMessage = null;
    state.toastTimer = null;
    if (isUserTyping()) {
      document.querySelector(".toast")?.remove();
    } else {
      render();
    }
  }, 5500);
  if (isUserTyping()) {
    const existing = document.querySelector(".toast");
    if (existing) {
      existing.className = `toast toast-${type}`;
      existing.textContent = msg;
    } else {
      const shell = document.querySelector(".shell");
      if (shell) {
        const div = document.createElement("div");
        div.className = `toast toast-${type}`;
        div.textContent = msg;
        shell.insertBefore(div, shell.children[1] || null);
      }
    }
  } else {
    render();
  }
}

async function openExternalLink(url: string, copyFallbackKey?: string) {
  if (!url) return;
  try {
    const caps = app.getHostCapabilities();
    if (caps?.openLinks !== false) {
      await app.openLink({ url });
      return;
    }
  } catch {
    // Fall through to clipboard copy fallback (common for 127.0.0.1 forwarded ports)
  }
  await copyText(url, copyFallbackKey || `link:${url}`);
  showToast(
    t(`未能直接拉起浏览器，已复制链接：${url}`, `Could not open browser; link copied: ${url}`),
    "info"
  );
}

async function ensureWebBridgeSecrets(forceRotate = false): Promise<{
  bridge_url: string;
  bridge_token: string;
  webhook_url: string;
} | null> {
  if (!forceRotate && state.webBridgeSecrets?.bridge_token) {
    return state.webBridgeSecrets;
  }
  try {
    const res = await app.callServerTool({
      name: "app_web_bridge",
      arguments: { action: forceRotate ? "rotate_token" : "credentials" },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false || !sc?.credentials) {
      showToast(sc?.error || t("获取本地桥接凭据失败", "Failed to load local bridge credentials"), "error");
      return null;
    }
    state.webBridgeSecrets = {
      bridge_url: String(sc.credentials.bridge_url || ""),
      bridge_token: String(sc.credentials.bridge_token || ""),
      webhook_url: String(sc.credentials.webhook_url || ""),
    };
    if (sc.snapshot) {
      applySnapshotFromResult(res);
    }
    return state.webBridgeSecrets;
  } catch (err: any) {
    showToast(`${t("获取本地桥接凭据失败", "Bridge credentials error")}: ${err?.message || err}`, "error");
    return null;
  }
}

async function copyText(text: string, key: string) {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
    }
    state.copiedKey = key;
    if (state.copyTimer !== null) window.clearTimeout(state.copyTimer);
    state.copyTimer = window.setTimeout(() => {
      state.copiedKey = null;
      if (!isUserTyping()) render();
    }, 1800);
    render();
  } catch {
    showToast(t("复制失败，请手动选择复制", "Copy failed; please copy manually"), "error");
  }
}

function syncConsoleTarget(snap: Snapshot) {
  const assignments = snap.cloud.assignments || [];
  if (state.consoleTarget.startsWith("session:")) {
    const key = state.consoleTarget.slice("session:".length);
    const exists = assignments.some(
      (a) => (a.name || a.endpoint) === key || a.endpoint === key
    );
    if (!exists) {
      state.consoleTarget =
        assignments.length > 0
          ? `session:${assignments[0].name || assignments[0].endpoint}`
          : "auto:CPU";
    }
  } else if (state.consoleTarget.startsWith("auto:") && assignments.length > 0) {
    state.consoleTarget = `session:${assignments[0].name || assignments[0].endpoint}`;
  }
}

function syncPolling() {
  if (state.pollTimer !== null) {
    window.clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
  if (state.pollIntervalSeconds > 0) {
    state.pollTimer = window.setInterval(() => {
      void refreshNow(true);
    }, state.pollIntervalSeconds * 1000);
  }
}

let sniperLiveClockTimer: number | null = null;

function updateSniperLiveClockDom() {
  const el = document.getElementById("sniper-live-timer");
  const sniper = state.currentSnapshot?.sniper;
  if (!el || !sniper || !sniper.running) return;
  if (sniper.attempt_started_at) {
    const startedMs = Date.parse(sniper.attempt_started_at);
    if (Number.isFinite(startedMs)) {
      const sec = Math.max(0, Math.floor((Date.now() - startedMs) / 1000));
      el.textContent = t(`本轮已等待 ${sec}s`, `Elapsed ${sec}s`);
      return;
    }
  }
  if (sniper.next_attempt_at) {
    const nextMs = Date.parse(sniper.next_attempt_at);
    if (Number.isFinite(nextMs)) {
      const rem = Math.max(0, Math.ceil((nextMs - Date.now()) / 1000));
      const remHuman =
        rem < 120
          ? `${rem}s`
          : rem >= 3600
          ? `${Math.floor(rem / 3600)}h ${Math.floor((rem % 3600) / 60)}m`
          : `${Math.floor(rem / 60)}m`;
      el.textContent = sniper.off_peak_sleeping
        ? t(`错峰唤醒倒计时 ${remHuman}`, `Off-peak wake in ${remHuman}`)
        : sniper.scheduled_start_at
        ? t(`预约倒计时 ${remHuman}`, `Starts in ${remHuman}`)
        : t(`距离下轮还有 ${remHuman}`, `Next attempt in ${remHuman}`);
    }
  }
}

function syncSniperPolling() {
  const cliRunning = Boolean(state.currentSnapshot?.sniper?.running);
  const running =
    cliRunning || Boolean(state.currentSnapshot?.web_sniper?.watching);
  if (running && state.sniperPollTimer === null) {
    state.sniperPollTimer = window.setInterval(() => {
      void pollSniperStatus();
    }, 2500);
  } else if (!running && state.sniperPollTimer !== null) {
    window.clearInterval(state.sniperPollTimer);
    state.sniperPollTimer = null;
  }
  if (cliRunning && sniperLiveClockTimer === null) {
    sniperLiveClockTimer = window.setInterval(updateSniperLiveClockDom, 1000);
  } else if (!cliRunning && sniperLiveClockTimer !== null) {
    window.clearInterval(sniperLiveClockTimer);
    sniperLiveClockTimer = null;
  }
}

async function pollSniperStatus() {
  if (state.sniperPollBusy) return;
  const snap = state.currentSnapshot;
  if (!snap) return;
  const myEpoch = ++state.sniperPollEpoch;
  state.sniperPollBusy = true;
  try {
    let shouldRender = false;

    if (snap.sniper?.running) {
      const res = await app.callServerTool({
        name: "colab_sniper",
        arguments: { mode: "poll", action: "status" },
      });
      if (myEpoch !== state.sniperPollEpoch) return;
      const sc: any = res.structuredContent;
      if (sc?.sniper && state.currentSnapshot) {
        const wasRunning = Boolean(state.currentSnapshot.sniper?.running);
        state.currentSnapshot.sniper = sc.sniper;
        if (sc.sniper.log_archive) {
          state.currentSnapshot.sniper_log_archive = sc.sniper.log_archive;
        }
        if (wasRunning && !sc.sniper.running && sc.sniper.acquired_runtime) {
          showToast(
            t(
              `抢卡成功：${sc.sniper.acquired_runtime.hardware} (${sc.sniper.acquired_runtime.session})`,
              `GPU acquired: ${sc.sniper.acquired_runtime.hardware} (${sc.sniper.acquired_runtime.session})`
            ),
            "success"
          );
          syncSniperPolling();
          void refreshNow(false);
          return;
        }
        shouldRender = true;
      }
    }

    if (snap.web_sniper?.watching) {
      const wres = await app.callServerTool({
        name: "colab_sniper",
        arguments: { mode: "web", action: "status" },
      });
      if (myEpoch !== state.sniperPollEpoch) return;
      const wsc: any = wres.structuredContent;
      if (wsc?.web_sniper && state.currentSnapshot) {
        const wasWatching = Boolean(state.currentSnapshot.web_sniper?.watching);
        const wasPaused = Boolean(state.currentSnapshot.web_sniper?.paused_human);
        state.currentSnapshot.web_sniper = wsc.web_sniper;
        if (wsc.web_sniper.log_archive) {
          state.currentSnapshot.sniper_log_archive = wsc.web_sniper.log_archive;
        }
        if (!wasPaused && wsc.web_sniper.paused_human) {
          showToast(
            t(
              "Colab 网页端需要人工验证，请切换到 Chrome 处理后继续",
              "Colab Web requires human verification. Complete it in Chrome, then resume."
            ),
            "error"
          );
        }
        if (wasWatching && !wsc.web_sniper.watching && wsc.web_sniper.adopted_runtime) {
          showToast(
            t(
              `网页抢卡已自动接管：${wsc.web_sniper.adopted_runtime.hardware} (${wsc.web_sniper.adopted_runtime.session})`,
              `Adopted web runtime: ${wsc.web_sniper.adopted_runtime.hardware} (${wsc.web_sniper.adopted_runtime.session})`
            ),
            "success"
          );
          syncSniperPolling();
          void refreshNow(false);
          return;
        }
        shouldRender = true;
      }
    }

    syncSniperPolling();
    if (
      shouldRender &&
      !isUserTyping() &&
      !state.showSettings &&
      !state.showAccountDrawer &&
      state.activeTab === "sniper" &&
      state.sniperLogTab !== "archive" &&
      !state.showBlankCleanupPanel
    ) {
      render();
    }
  } catch {
    // ignore transient poll errors
  } finally {
    state.sniperPollBusy = false;
  }
}

function syncPreferencesFromSnapshot(snap: Snapshot) {
  const prefs = snap.preferences;
  if (!prefs) return;
  if (prefs.poll_interval_seconds !== state.pollIntervalSeconds) {
    state.pollIntervalSeconds = prefs.poll_interval_seconds;
    syncPolling();
  }
  // H-21: Only overwrite uiLocale when backend explicitly has "zh" or "en"; preserve host auto-detect when unset ("")
  if (prefs.ui_locale === "zh" || prefs.ui_locale === "en") {
    state.uiLocale = prefs.ui_locale;
    setLocale(prefs.ui_locale);
  }
  if (!state.prefsInitialized) {
    state.prefsInitialized = true;
    state.createHwDraft = prefs.default_accelerator || "CPU";
    state.sniperHwDraft = prefs.sniper_accelerator || "L4";
    state.sniperHighMemDraft = Boolean(prefs.sniper_high_mem);
    state.sniperIntervalDraft = prefs.sniper_interval_sec || 30;
    if (state.consoleTarget.startsWith("auto:")) {
      state.consoleTarget = `auto:${prefs.default_accelerator || "CPU"}`;
    }
  }
  syncSniperPolling();
}

function renderPendingShutdownsBanner(snap: Snapshot | null): string {
  const pendingShutdowns = snap?.watchdog?.pending_shutdowns || [];
  if (pendingShutdowns.length === 0) return "";
  const elapsedSec =
    pendingShutdownSyncedAt > 0
      ? Math.max(0, Math.floor((Date.now() - pendingShutdownSyncedAt) / 1000))
      : 0;
  return pendingShutdowns
    .map((ps) => {
      const rem = Math.max(0, Math.round(ps.remaining_sec) - elapsedSec);
      const acctTag = ps.account_id ? ` · ${escapeHtml(ps.account_id)}` : "";
      return `
        <div class="pending-shutdown-banner" role="alert">
          <div class="pending-shutdown-text">
            ${ICONS.alert}
            <span>
              <strong>${escapeHtml(t("关机前 60 秒预警", "60s Pre-Shutdown Warning"))}</strong> ·
              <code>${escapeHtml(ps.session)}</code> (${escapeHtml(ps.hardware)})${acctTag} —
              ${escapeHtml(ps.reason)} (<span data-pending-rem-ep="${escapeHtml(ps.endpoint)}" data-pending-base="${Math.round(ps.remaining_sec)}">${rem}s</span>)
            </span>
          </div>
          <button
            type="button"
            class="btn btn-danger btn-sm"
            data-cancel-shutdown="${escapeHtml(ps.session || ps.endpoint)}"
            data-cancel-ep="${escapeHtml(ps.endpoint)}"
            data-cancel-account="${escapeHtml(ps.account_id || "")}"
            ${state.watchdogBusyEndpoint === ps.endpoint ? "disabled" : ""}
          >${escapeHtml(t("取消本次关机 (+30m)", "Cancel Shutdown (+30m)"))}</button>
        </div>
      `;
    })
    .join("");
}

function bindPendingShutdownEvents(container: ParentNode) {
  container.querySelectorAll<HTMLButtonElement>("[data-cancel-shutdown]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.cancelShutdown;
      const ep = btn.dataset.cancelEp || target || "";
      const acct = btn.dataset.cancelAccount || "";
      if (target) void handleCancelPendingShutdown(target, ep, acct);
    });
  });
}

function patchPendingShutdownsBannerDom() {
  const host = document.getElementById("global-pending-shutdowns");
  if (!host) return;
  host.innerHTML = renderPendingShutdownsBanner(state.currentSnapshot);
  bindPendingShutdownEvents(host);
}

function syncPendingShutdownTimer() {
  const pending = state.currentSnapshot?.watchdog?.pending_shutdowns || [];
  if (pending.length === 0) {
    if (pendingShutdownTimer !== null) {
      window.clearInterval(pendingShutdownTimer);
      pendingShutdownTimer = null;
    }
    pendingShutdownZeroRefreshed = false;
    return;
  }
  if (pendingShutdownTimer !== null) return;
  pendingShutdownTimer = window.setInterval(() => {
    const items = state.currentSnapshot?.watchdog?.pending_shutdowns || [];
    if (items.length === 0) {
      if (pendingShutdownTimer !== null) {
        window.clearInterval(pendingShutdownTimer);
        pendingShutdownTimer = null;
      }
      return;
    }
    const elapsedSec = Math.max(0, Math.floor((Date.now() - pendingShutdownSyncedAt) / 1000));
    let anyZero = false;
    document.querySelectorAll<HTMLElement>("[data-pending-rem-ep]").forEach((el) => {
      const base = Number(el.dataset.pendingBase || 0);
      const rem = Math.max(0, base - elapsedSec);
      el.textContent = `${rem}s`;
      if (rem <= 0) anyZero = true;
    });
    if (anyZero && !pendingShutdownZeroRefreshed) {
      pendingShutdownZeroRefreshed = true;
      void refreshNow(true);
    }
  }, 1000);
}

function openSettingsDrawer() {
  pauseTerminalPolling();
  const snap = state.currentSnapshot;
  const prefs = snap?.preferences;
  const renewal = snap?.cloud.renewal;
  const proxy = snap?.proxy;
  state.settingsPollDraft = prefs?.poll_interval_seconds ?? state.pollIntervalSeconds;
  state.settingsDefaultHwDraft = prefs?.default_accelerator || "CPU";
  state.settingsAutoUpdateDraft = prefs?.auto_check_updates ?? true;
  state.settingsKeepAliveDraft = snap?.keepalive?.enabled ?? prefs?.keep_alive_enabled ?? true;
  state.settingsBillingDayDraft = renewal?.billing_day ?? 0;
  state.settingsMonthlyGrantDraft = renewal?.monthly_grant_units ?? 200;
  state.settingsPricingUrlDraft = prefs?.pricing_url || "";
  state.settingsIdleAlertDraft = prefs?.idle_alert_minutes ?? 20;
  state.settingsLowBalanceDraft = prefs?.low_balance_threshold ?? 20;
  state.settingsBalanceFloorDraft = snap?.watchdog?.balance_floor_cu ?? prefs?.balance_floor_cu ?? 0;
  state.settingsSpendingCapDraft = prefs?.default_spending_cap_cu ?? 0;
  state.settingsKeepPathsDraft = prefs?.default_keep_paths ?? "";
  state.settingsKeepDestDraft =
    prefs?.default_keep_dest_dir || "/content/drive/MyDrive/colabhub_keep";
  state.settingsKeepLocalDirDraft = prefs?.default_keep_local_dir ?? "";
  state.settingsHistoryLimitDraft = prefs?.console_history_limit ?? 10;
  state.settingsApiBackendDraft =
    prefs?.api_backend === "public" || prefs?.api_backend === "tunnel" ? prefs.api_backend : "auto";
  state.settingsQuietEnabledDraft = Boolean(prefs?.quiet_hours_enabled ?? false);
  state.settingsQuietStartDraft = prefs?.quiet_hours_start || "02:00";
  state.settingsQuietEndDraft = prefs?.quiet_hours_end || "07:00";
  state.settingsHotPoolDraft = prefs?.hot_pool_focus ?? true;
  state.settingsRsyncThresholdDraft = prefs?.rsync_threshold_mb ?? 16;
  state.publicApiTosUrl = null;
  state.proxyEnabledDraft = proxy?.proxy_enabled ?? prefs?.proxy_enabled ?? false;
  state.proxyUrlDraft = proxy?.proxy_url ?? "";
  state.proxyFallbackDraft = proxy?.proxy_fallback_urls ?? "";
  state.proxyBypassDraft = proxy?.proxy_bypass ?? prefs?.proxy_bypass ?? "localhost,127.0.0.1,::1";
  state.proxyAutoDiscoverDraft = proxy?.proxy_auto_discover ?? prefs?.proxy_auto_discover ?? true;
  state.proxyTestMessage = null;
  state.proxyTestOk = null;
  state.confirmingSignOut = false;
  state.showSettings = true;
  render();

  // If proxy credentials exist, load raw URLs via App-Only tool so the user can edit without seeing ***@
  if (proxy?.has_proxy_credentials) {
    void app
      .callServerTool({ name: "app_proxy", arguments: { action: "get_raw" } })
      .then((res) => {
        const rawProxy = (res.structuredContent as any)?.proxy;
        if (rawProxy && state.showSettings && !isUserTyping()) {
          state.proxyUrlDraft = rawProxy.proxy_url ?? state.proxyUrlDraft;
          state.proxyFallbackDraft = rawProxy.proxy_fallback_urls ?? state.proxyFallbackDraft;
          render();
        }
      })
      .catch(() => {});
  }
}

function closeSettingsDrawer() {
  state.showSettings = false;
  state.secretValueDraft = "";
  render();
  maybeResumeTerminalPoll();
}

function shouldSkipSilentRender(): boolean {
  // Always respect active user typing / xterm / inline editor focus
  if (isUserTyping()) return true;
  // H-20: Never skip render when a 60s pre-shutdown warning is active (unless user is actively typing, handled via DOM patch)
  if ((state.currentSnapshot?.watchdog?.pending_shutdowns?.length ?? 0) > 0) {
    return false;
  }
  if (!state.currentSnapshot?.cloud.authenticated) {
    return Boolean(state.authCodeDraft.trim());
  }
  return (
    state.showSettings ||
    state.showAccountDrawer ||
    state.showBillingEditor ||
    (state.activeTab === "sniper" && state.sniperLogTab === "archive") ||
    (state.activeTab === "sniper" && state.showBlankCleanupPanel) ||
    state.activeTab === "history" ||
    state.activeTab === "console"
  );
}

function updateSyncTimeLabel() {
  const sub = document.getElementById("sync-time-label");
  if (sub && state.currentSnapshot) {
    sub.textContent = formatLocalTime(state.currentSnapshot.updated_at);
  }
  const isSyncingLive = Boolean(state.currentSnapshot?.syncing || state.isRefreshing);
  const badge = document.querySelector<HTMLElement>(".brand-sub .sync-badge");
  if (badge && !isSyncingLive) {
    badge.remove();
  }
  const refreshBtn = document.getElementById("btn-refresh") as HTMLButtonElement | null;
  if (refreshBtn) {
    refreshBtn.classList.toggle("is-spinning", isSyncingLive);
    refreshBtn.disabled = state.isRefreshing;
  }
}

function syncJumpBottomButtonUI() {
  const btn = document.getElementById("btn-jump-bottom");
  if (!btn) return;
  btn.hidden = state.consolePinBottom;
}

function applySnapshotFromResult(result: any, silent = false) {
  const sc = result?.structuredContent;
  const snap = sc?.snapshot || (sc?.cloud ? sc : null);
  if (!snap) return;

  if (bootFallbackTimer !== null) {
    window.clearTimeout(bootFallbackTimer);
    bootFallbackTimer = null;
  }

  const incomingSyncing = Boolean((snap as Snapshot).syncing);
  // Invalidate any stale in-flight silent refresh / sniper poll,
  // EXCEPT when a warm cached snapshot (syncing=true) arrives while a live refresh
  // (e.g. bootFallbackTimer) is already in flight so that live refresh is not discarded.
  if (!silent) {
    if (!(incomingSyncing && state.isRefreshing)) {
      state.refreshEpoch++;
    }
    state.sniperPollEpoch++;
  }
  state.currentSnapshot = snap as Snapshot;
  pendingShutdownSyncedAt = Date.now();
  pendingShutdownZeroRefreshed = false;
  syncPreferencesFromSnapshot(state.currentSnapshot);
  syncPendingShutdownTimer();
  if (state.currentSnapshot.notice) {
    showToast(state.currentSnapshot.notice, "success");
    state.currentSnapshot.notice = null;
  }
  if (state.currentSnapshot.cloud.authenticated && !state.showAddAccountForm) {
    state.authUrl = null;
    state.authCodeDraft = "";
    state.authError = null;
  }
  syncConsoleTarget(state.currentSnapshot);
  const liveEps = new Set(
    (state.currentSnapshot.cloud.assignments || []).map((a) => a.endpoint)
  );
  for (const ep of Object.keys(state.driveMountJobs)) {
    const matched = (state.currentSnapshot.cloud.assignments || []).find(
      (a) => a.endpoint === ep
    );
    if (!liveEps.has(ep) || matched?.drive_mounted || !matched?.drive_mount_job) {
      delete state.driveMountJobs[ep];
    } else if (matched?.drive_mount_job) {
      state.driveMountJobs[ep] = matched.drive_mount_job;
    }
  }
  for (const a of state.currentSnapshot.cloud.assignments || []) {
    if (a.drive_mount_job && !a.drive_mount_job.finished) {
      state.driveMountJobs[a.endpoint] = a.drive_mount_job;
    }
  }

  // Instant-open SWR: when server returned a warm cached snapshot with syncing=true,
  // render immediately and join the server's in-flight live refresh in the background.
  const needsLiveFollowup = Boolean(state.currentSnapshot.syncing);
  const snapUpdatedAt = state.currentSnapshot.updated_at || "";
  if (!needsLiveFollowup) {
    syncingFollowupForUpdatedAt = null;
  } else if (syncingFollowupForUpdatedAt !== snapUpdatedAt && !state.isRefreshing) {
    syncingFollowupForUpdatedAt = snapUpdatedAt;
    window.setTimeout(() => {
      if (state.currentSnapshot?.syncing && !state.isRefreshing) {
        void refreshNow(true);
      }
    }, 0);
  }

  if (silent && shouldSkipSilentRender()) {
    updateSyncTimeLabel();
    // H-20: Keep global 60s warning banner live in DOM without clobbering editor/terminal focus
    patchPendingShutdownsBannerDom();
    return;
  }
  render();
}

function normalizeTimeHHMM(raw: string): string | null {
  const m = raw.trim().match(/^(\d{1,2}):(\d{2})$/);
  if (!m) return null;
  const hh = Number(m[1]);
  const mm = Number(m[2]);
  if (!Number.isInteger(hh) || !Number.isInteger(mm) || hh < 0 || hh > 23 || mm < 0 || mm > 59) {
    return null;
  }
  return `${String(hh).padStart(2, "0")}:${String(mm).padStart(2, "0")}`;
}

async function refreshNow(silent = false) {
  if (state.isRefreshing) return;
  const myEpoch = ++state.refreshEpoch;
  state.isRefreshing = true;
  if (!silent) render();
  let rendered = false;
  try {
    const res = await app.callServerTool({
      name: "colab_status",
      arguments: silent ? { action: "overview" } : { action: "overview", all_accounts: true },
    });
    if (myEpoch !== state.refreshEpoch) return;
    if (res.isError) {
      if (state.currentSnapshot?.syncing) {
        state.currentSnapshot = { ...state.currentSnapshot, syncing: false };
      }
      if (!silent) showToast(t("刷新失败，请稍后重试", "Refresh failed. Please try again."), "error");
    } else {
      state.isRefreshing = false;
      applySnapshotFromResult(res, silent);
      rendered = true;
    }
  } catch (err: any) {
    if (myEpoch === state.refreshEpoch) {
      if (state.currentSnapshot?.syncing) {
        state.currentSnapshot = { ...state.currentSnapshot, syncing: false };
      }
      if (!silent) {
        showToast(`${t("刷新失败", "Refresh error")}: ${err?.message || err}`, "error");
      }
    }
  } finally {
    state.isRefreshing = false;
    if (!rendered) {
      if (silent && shouldSkipSilentRender()) {
        updateSyncTimeLabel();
        patchPendingShutdownsBannerDom();
      } else {
        render();
      }
    }
  }
}

async function handleLoadLedgerHistory(opts: { append?: boolean; limit?: number } = {}) {
  const append = Boolean(opts.append);
  const limit = opts.limit ?? 50;
  const offset = append ? state.ledgerHistoryNextOffset : 0;
  const myEpoch = ++state.ledgerHistoryEpoch;
  state.ledgerHistoryLoading = true;
  state.ledgerHistoryError = null;
  render();
  try {
    const res = await app.callServerTool({
      name: "colab_status",
      arguments: {
        action: "ledger_history",
        hardware: state.ledgerHistoryHw,
        account: state.ledgerHistoryAccount,
        stop_reason: state.ledgerHistoryReason,
        date_from: state.ledgerHistoryDateFrom,
        date_to: state.ledgerHistoryDateTo,
        search: state.ledgerHistorySearch,
        limit,
        offset,
      },
    });
    if (myEpoch !== state.ledgerHistoryEpoch) return;
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      state.ledgerHistoryError = sc?.error || t("加载机器使用记录失败", "Failed loading machine usage history");
    } else if (sc) {
      const incoming = Array.isArray(sc.entries) ? sc.entries : [];
      state.ledgerHistoryEntries = append ? [...state.ledgerHistoryEntries, ...incoming] : incoming;
      state.ledgerHistoryTotalMatched = Number(sc.total_matched ?? state.ledgerHistoryEntries.length);
      state.ledgerHistoryTotalArchived = Number(sc.total_archived ?? state.ledgerHistoryEntries.length);
      state.ledgerHistoryHasMore = Boolean(sc.has_more);
      state.ledgerHistoryNextOffset = Number(sc.next_offset ?? state.ledgerHistoryEntries.length);
      state.ledgerHistoryByHw = sc.by_hardware || {};
      state.ledgerHistoryAccounts = Array.isArray(sc.accounts) ? sc.accounts : [];
      state.ledgerHistoryTotals = sc.totals || null;
      state.ledgerHistoryFilePath = String(sc.file_path || "");
      state.ledgerHistoryLoadedOnce = true;
    }
  } catch (err: any) {
    if (myEpoch === state.ledgerHistoryEpoch) {
      state.ledgerHistoryError = `${t("加载机器使用记录失败", "Load error")}: ${err?.message || err}`;
    }
  } finally {
    if (myEpoch === state.ledgerHistoryEpoch) {
      state.ledgerHistoryLoading = false;
      render();
    }
  }
}

async function handleExportLedgerHistory(fmt: "csv" | "json") {
  if (state.ledgerHistoryExporting) return;
  state.ledgerHistoryExporting = true;
  render();
  try {
    const res = await app.callServerTool({
      name: "colab_status",
      arguments: {
        action: "ledger_export",
        export_format: fmt,
        hardware: state.ledgerHistoryHw,
        account: state.ledgerHistoryAccount,
        stop_reason: state.ledgerHistoryReason,
        date_from: state.ledgerHistoryDateFrom,
        date_to: state.ledgerHistoryDateTo,
        search: state.ledgerHistorySearch,
      },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("导出机器使用记录失败", "Export failed"), "error");
    } else if (sc?.path) {
      state.ledgerHistoryLastExportPath = String(sc.path);
      showToast(
        t(
          `已导出 ${sc.count ?? 0} 条记录 (${fmt.toUpperCase()}) 至 ${sc.path}`,
          `Exported ${sc.count ?? 0} record(s) (${fmt.toUpperCase()}) to ${sc.path}`
        ),
        "success"
      );
    }
  } catch (err: any) {
    showToast(`${t("导出失败", "Export error")}: ${err?.message || err}`, "error");
  } finally {
    state.ledgerHistoryExporting = false;
    render();
  }
}

async function handleSaveSettings(
  opts: { resetObserved?: boolean; clearHistory?: boolean } = {}
) {
  if (state.savingSettings) return;
  const { resetObserved = false, clearHistory = false } = opts;

  if (!resetObserved && !clearHistory) {
    if (
      !Number.isFinite(state.settingsMonthlyGrantDraft) ||
      state.settingsMonthlyGrantDraft < 1 ||
      state.settingsMonthlyGrantDraft > 100000
    ) {
      showToast(t("每月发放额度需为 1 ~ 100000 之间的正整数", "Monthly grant must be between 1 and 100,000 CU"), "error");
      return;
    }
    if (
      !Number.isFinite(state.settingsIdleAlertDraft) ||
      state.settingsIdleAlertDraft < 0 ||
      state.settingsIdleAlertDraft > 1440
    ) {
      showToast(t("闲置预警时长需在 0 ~ 1440 分钟之间", "Idle alert must be between 0 and 1440 minutes"), "error");
      return;
    }
    if (
      !Number.isFinite(state.settingsLowBalanceDraft) ||
      state.settingsLowBalanceDraft < 0 ||
      state.settingsLowBalanceDraft > 100000
    ) {
      showToast(t("低余额预警阈值需在 0 ~ 100000 CU 之间", "Low balance threshold must be between 0 and 100,000 CU"), "error");
      return;
    }
    if (
      !Number.isFinite(state.settingsHistoryLimitDraft) ||
      state.settingsHistoryLimitDraft < 1 ||
      state.settingsHistoryLimitDraft > 50
    ) {
      showToast(t("控制台历史条数需在 1 ~ 50 之间", "Console history limit must be between 1 and 50"), "error");
      return;
    }
    // M-20: Validate & normalize Quiet Hours HH:MM client-side before saving
    const normStart = normalizeTimeHHMM(state.settingsQuietStartDraft);
    const normEnd = normalizeTimeHHMM(state.settingsQuietEndDraft);
    if (!normStart || !normEnd) {
      showToast(
        t(
          "静默时段格式错误，请输入有效的 24 小时制时间（如 02:00 和 07:00）",
          "Invalid quiet hours time. Use 24-hour HH:MM format (e.g. 02:00 and 07:00)."
        ),
        "error"
      );
      return;
    }
    state.settingsQuietStartDraft = normStart;
    state.settingsQuietEndDraft = normEnd;
  }

  state.savingSettings = true;
  render();
  try {
    const args: Record<string, unknown> = {
      action: resetObserved ? "reset_observed" : clearHistory ? "clear_history" : "save",
    };
    if (!resetObserved && !clearHistory) {
      args.poll_interval_seconds = state.settingsPollDraft;
      args.default_accelerator = state.settingsDefaultHwDraft;
      args.auto_check_updates = state.settingsAutoUpdateDraft;
      args.keep_alive_enabled = state.settingsKeepAliveDraft;
      args.billing_day = state.settingsBillingDayDraft;
      args.monthly_grant_units = Math.round(state.settingsMonthlyGrantDraft);
      args.pricing_url = state.settingsPricingUrlDraft.trim();
      args.idle_alert_minutes = Math.round(state.settingsIdleAlertDraft);
      args.low_balance_threshold = state.settingsLowBalanceDraft;
      args.balance_floor_cu = Math.max(0, Number(state.settingsBalanceFloorDraft || 0));
      args.default_spending_cap_cu = Math.max(0, Number(state.settingsSpendingCapDraft || 0));
      args.default_keep_paths = state.settingsKeepPathsDraft.trim();
      args.default_keep_dest_dir = state.settingsKeepDestDraft.trim();
      args.default_keep_local_dir = state.settingsKeepLocalDirDraft.trim();
      args.console_history_limit = Math.round(state.settingsHistoryLimitDraft);
      args.api_backend = state.settingsApiBackendDraft;
      args.quiet_hours_enabled = state.settingsQuietEnabledDraft;
      args.quiet_hours_start = state.settingsQuietStartDraft;
      args.quiet_hours_end = state.settingsQuietEndDraft;
      args.hot_pool_focus = state.settingsHotPoolDraft;
      args.rsync_threshold_mb = Math.max(1, Math.min(1024, Math.round(Number(state.settingsRsyncThresholdDraft || 16))));
    }

    const res = await app.callServerTool({
      name: "app_settings",
      arguments: args,
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("保存设置失败", "Failed to save settings"), "error");
    } else {
      if (!resetObserved && !clearHistory) {
        state.createHwDraft = state.settingsDefaultHwDraft || "CPU";
        state.showSettings = false;
      }
      applySnapshotFromResult(res);
      if (!state.showSettings) {
        maybeResumeTerminalPoll();
      }
    }
  } catch (err: any) {
    showToast(`${t("保存设置失败", "Save settings error")}: ${err?.message || err}`, "error");
  } finally {
    state.savingSettings = false;
    render();
  }
}

function getActiveFileSession(): string {
  if (state.consoleTarget.startsWith("session:")) {
    return state.consoleTarget.slice("session:".length);
  }
  const first = state.currentSnapshot?.cloud.assignments?.[0];
  return first ? first.name || first.endpoint : "";
}

async function handleLoadFiles(path?: string, sessionOverride?: string) {
  const targetSession = sessionOverride ?? getActiveFileSession();
  if (!targetSession) {
    state.filesEntries = [];
    state.filesSession = null;
    state.filesError = t("当前没有运行中的云端服务器", "No active cloud runtime");
    render();
    return;
  }
  const nextPath = path || state.filesPath || "/content";
  const myEpoch = ++state.filesLoadEpoch;
  state.filesLoading = true;
  state.filesError = null;
  state.confirmingDeleteFile = null;
  state.filesPath = nextPath;
  state.filesSession = targetSession;
  render();
  try {
    const res = await app.callServerTool({
      name: "colab_files",
      arguments: { action: "list", path: nextPath, session: targetSession },
    });
    if (myEpoch !== state.filesLoadEpoch) return;
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      state.filesError = sc?.error || t("读取云端文件列表失败", "Failed to list remote files");
      state.filesEntries = [];
    } else {
      state.filesPath = sc?.path || nextPath;
      state.filesEntries = Array.isArray(sc?.entries) ? sc.entries : [];
    }
  } catch (err: any) {
    if (myEpoch !== state.filesLoadEpoch) return;
    state.filesError = `${t("读取云端文件列表失败", "Failed to list files")}: ${err?.message || err}`;
    state.filesEntries = [];
  } finally {
    if (myEpoch === state.filesLoadEpoch) {
      state.filesLoading = false;
      render();
    }
  }
}

async function handleDeleteFile(remotePath: string) {
  if (state.deletingFile) return;
  const targetSession = state.filesSession || getActiveFileSession();
  if (!targetSession) return;
  state.deletingFile = remotePath;
  state.confirmingDeleteFile = null;
  render();
  try {
    const leaseAuth = resolveDashboardLeaseAuth(targetSession);
    const res = await app.callServerTool({
      name: "colab_files",
      arguments: {
        action: "delete",
        remote_path: remotePath,
        session: targetSession,
        ...leaseAuth,
      },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("删除云端文件失败", "Failed to delete remote file"), "error");
    } else {
      showToast(`${t("已删除", "Deleted")} ${remotePath}`, "success");
      state.deletingFile = null;
      await handleLoadFiles(state.filesPath, targetSession);
      return;
    }
  } catch (err: any) {
    showToast(`${t("删除云端文件失败", "Delete error")}: ${err?.message || err}`, "error");
  } finally {
    state.deletingFile = null;
    render();
  }
}

async function handleCheckUpdate() {
  if (state.checkingUpdate) return;
  state.checkingUpdate = true;
  render();
  try {
    const res = await app.callServerTool({
      name: "app_settings",
      arguments: { action: "check_update" },
    });
    if (res.isError) {
      showToast(t("检查更新失败，请稍后重试", "Update check failed. Please retry."), "error");
    } else {
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    showToast(`${t("检查更新失败", "Update check error")}: ${err?.message || err}`, "error");
  } finally {
    state.checkingUpdate = false;
    render();
  }
}

async function handleInstallUpdate() {
  if (state.installingUpdate) return;
  state.installingUpdate = true;
  render();
  try {
    const res = await app.callServerTool({
      name: "app_settings",
      arguments: { action: "install_update" },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("热更新失败", "Hot update failed"), "error");
    } else {
      applySnapshotFromResult(res);
      showToast(
        sc?.install?.message || t("热更新完成，请重载或重启 Antigravity 生效", "Update installed. Reload or restart Antigravity to apply."),
        "success"
      );
    }
  } catch (err: any) {
    showToast(`${t("热更新失败", "Hot update error")}: ${err?.message || err}`, "error");
  } finally {
    state.installingUpdate = false;
    render();
  }
}

async function handleDismissUpdate(version: string) {
  if (state.dismissingUpdate) return;
  state.dismissingUpdate = true;
  render();
  try {
    const res = await app.callServerTool({
      name: "app_settings",
      arguments: { action: "dismiss_update", dismiss_version: version },
    });
    if (!res.isError) {
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    showToast(`${t("操作失败", "Action failed")}: ${err?.message || err}`, "error");
  } finally {
    state.dismissingUpdate = false;
    render();
  }
}

async function handleKeepAlive(enabled: boolean | null, trigger: boolean) {
  if (state.keepAliveBusy) return;
  state.keepAliveBusy = true;
  render();
  try {
    const args: Record<string, unknown> = { action: "keepalive", trigger };
    if (enabled !== null) args.enabled = enabled;
    const res = await app.callServerTool({
      name: "colab_kernel",
      arguments: args,
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("保活操作失败", "Keep-alive action failed"), "error");
    } else {
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    showToast(`${t("保活操作失败", "Keep-alive error")}: ${err?.message || err}`, "error");
  } finally {
    state.keepAliveBusy = false;
    render();
  }
}

async function handleStartSniper() {
  if (state.sniperBusy) return;
  const iv = Math.max(15, Math.min(300, Math.round(Number(state.sniperIntervalDraft || 30))));
  state.sniperIntervalDraft = iv;
  state.sniperBusy = true;
  render();
  try {
    const isAllAccounts = state.sniperAccountDraft === "all";
    const args: Record<string, unknown> = {
      mode: "poll",
      action: "start",
      accelerator: state.sniperHwDraft,
      high_mem: state.sniperHighMemDraft,
      interval: iv,
      account: isAllAccounts ? "" : state.sniperAccountDraft,
      accounts: isAllAccounts ? "all" : "",
      fallback_accelerators: state.sniperFallbackDraft.trim(),
      min_vram_gb: Number(state.sniperMinVramDraft || 0),
      start_at: state.sniperStartAtDraft.trim(),
      off_peak_mode: state.sniperOffPeakModeDraft,
      init_script: state.sniperInitScriptDraft.trim(),
      init_auto_stop: Boolean(state.sniperInitAutoStopDraft),
      auto_mount_drive: Boolean(state.sniperAutoMountDriveDraft),
    };
    if (state.webSniperWdMaxMinDraft > 0) {
      args.max_runtime_minutes = Math.round(Number(state.webSniperWdMaxMinDraft));
    }
    if (state.webSniperWdIdleMinDraft > 0) {
      args.idle_stop_minutes = Math.round(Number(state.webSniperWdIdleMinDraft));
    }
    if (state.webSniperWdSpendCapDraft > 0) {
      args.spending_cap_cu = Number(state.webSniperWdSpendCapDraft);
    }
    if (state.webSniperKeepPathsDraft.trim()) {
      args.keep_paths = state.webSniperKeepPathsDraft.trim();
    }
    if (state.webSniperKeepLocalDraft.trim()) {
      args.keep_local_dir = state.webSniperKeepLocalDraft.trim();
    }
    if (state.sniperAutoMountDriveDraft) {
      args.drive_read_only = Boolean(state.sniperDriveReadOnlyDraft);
      if (state.sniperDriveAccountDraft.trim()) {
        args.drive_account = state.sniperDriveAccountDraft.trim();
      }
    }
    const res = await app.callServerTool({
      name: "colab_sniper",
      arguments: args,
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("启动抢卡失败", "Failed to start sniper"), "error");
    } else {
      applySnapshotFromResult(res);
      syncSniperPolling();
    }
  } catch (err: any) {
    showToast(`${t("启动抢卡失败", "Start sniper error")}: ${err?.message || err}`, "error");
  } finally {
    state.sniperBusy = false;
    render();
  }
}

async function handleWatchdogAction(
  action: "configure" | "extend" | "disable",
  session: string,
  endpoint: string
) {
  if (state.watchdogBusyEndpoint) return;
  state.watchdogBusyEndpoint = endpoint;
  render();
  try {
    const args: Record<string, unknown> = { action, session };
    if (action === "configure") {
      args.max_runtime_minutes = Math.max(0, Math.round(Number(state.watchdogMaxMinDraft || 0)));
      args.idle_stop_minutes = Math.max(0, Math.round(Number(state.watchdogIdleMinDraft || 0)));
      args.spending_cap_cu = Math.max(0, Number(state.watchdogSpendCapDraft || 0));
      args.keep_paths = state.watchdogKeepPathsDraft.trim();
      args.keep_local_dir = state.watchdogKeepLocalDraft.trim();
      Object.assign(args, resolveDashboardLeaseAuth(endpoint || session));
    } else if (action === "disable") {
      Object.assign(args, resolveDashboardLeaseAuth(endpoint || session));
    } else if (action === "extend") {
      args.extend_hours = 2;
    }
    const res = await app.callServerTool({ name: "colab_watchdog", arguments: args });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("看门狗操作失败", "Watchdog action failed"), "error");
    } else {
      if (action === "configure" || action === "disable") {
        state.watchdogEditEndpoint = null;
      }
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    showToast(`${t("看门狗操作失败", "Watchdog error")}: ${err?.message || err}`, "error");
  } finally {
    state.watchdogBusyEndpoint = null;
    render();
  }
}

async function handleStartDetachedJob() {
  if (state.detachedJobBusy) return;
  const raw = state.consoleCode.trim();
  if (!raw) {
    showToast(t("请先输入要在后台运行的代码或 Shell 命令", "Enter Python code or shell command first"), "error");
    return;
  }
  state.detachedJobBusy = true;
  render();
  try {
    const isSession = state.consoleTarget.startsWith("session:");
    const args: Record<string, unknown> = {
      auto_stop_on_complete: state.detachedAutoStopDraft,
    };
    // Detect %%bash / %%sh magic or all-`!cmd` lines and route to Bash `command` instead of Python `code`
    const lines = raw.split(/\r?\n/);
    if (/^%%(?:bash|sh)\b/i.test(lines[0].trim())) {
      args.command = lines.slice(1).join("\n").trim();
    } else if (
      lines.every((ln) => {
        const tr = ln.trim();
        return !tr || tr.startsWith("!");
      }) &&
      lines.some((ln) => ln.trim().startsWith("!"))
    ) {
      args.command = lines
        .map((ln) => (ln.trim().startsWith("!") ? ln.trim().slice(1).trim() : ""))
        .filter(Boolean)
        .join("\n");
    } else {
      args.code = raw;
    }
    if (isSession) {
      args.session = state.consoleTarget.slice("session:".length);
      args.auto_create = false;
    } else {
      args.accelerator = state.consoleTarget.slice("auto:".length) || "CPU";
      args.auto_create = true;
    }
    if (state.detachedAutoStopDraft) {
      Object.assign(
        args,
        resolveDashboardLeaseAuth(isSession ? String(args.session || "") : undefined)
      );
    }
    const res = await app.callServerTool({ name: "colab_job", arguments: { action: "start", ...args } });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("启动后台任务失败", "Failed to start detached job"), "error");
    } else {
      applySnapshotFromResult(res);
      if (sc?.job?.job_id) {
        state.selectedDetachedJobId = sc.job.job_id;
        state.detachedJobDetail = sc.job;
        state.detachedJobLogText = "";
        state.detachedJobLineOffset = 0;
      }
    }
  } catch (err: any) {
    showToast(`${t("启动后台任务失败", "Detached job error")}: ${err?.message || err}`, "error");
  } finally {
    state.detachedJobBusy = false;
    render();
  }
}

async function handlePollDetachedJob(jobId: string) {
  if (state.detachedJobBusy) return;
  state.selectedDetachedJobId = jobId;
  state.detachedJobBusy = true;
  state.detachedHighlightLine = null;
  render();
  try {
    const res = await app.callServerTool({
      name: "colab_job",
      arguments: { action: "logs", job_id: jobId, tail_lines: 200 },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("拉取任务日志失败", "Failed to fetch job logs"), "error");
    } else {
      state.detachedJobDetail = sc;
      state.detachedJobLogText = String(sc?.log_text || "");
      state.detachedJobLineOffset = Number(sc?.line_offset || 0);
      if (sc && state.currentSnapshot?.detached_jobs) {
        const idx = state.currentSnapshot.detached_jobs.findIndex(
          (j) => j.job_id === jobId
        );
        if (idx >= 0) {
          const prev = state.currentSnapshot.detached_jobs[idx];
          state.currentSnapshot.detached_jobs[idx] = {
            ...prev,
            status: sc.status ?? prev.status,
            exit_code: sc.exit_code !== undefined ? sc.exit_code : prev.exit_code,
            finished_at: sc.finished_at !== undefined ? sc.finished_at : prev.finished_at,
            total_bytes: sc.total_bytes !== undefined ? sc.total_bytes : prev.total_bytes,
            telemetry: sc.telemetry !== undefined ? sc.telemetry : prev.telemetry,
            pid: sc.pid !== undefined ? sc.pid : prev.pid,
          };
        }
      }
    }
  } catch (err: any) {
    showToast(`${t("拉取任务日志失败", "Fetch logs error")}: ${err?.message || err}`, "error");
  } finally {
    state.detachedJobBusy = false;
    render();
  }
}

async function handleStopDetachedJob(jobId: string) {
  if (state.detachedJobBusy) return;
  state.detachedJobBusy = true;
  render();
  try {
    const jobMeta = (state.currentSnapshot?.detached_jobs || []).find(
      (j) => j.job_id === jobId
    );
    const leaseAuth = resolveDashboardLeaseAuth(jobMeta?.endpoint || jobMeta?.session);
    const res = await app.callServerTool({
      name: "colab_job",
      arguments: { action: "stop", job_id: jobId, ...leaseAuth },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("终止任务失败", "Failed to stop job"), "error");
    } else {
      applySnapshotFromResult(res);
      if (sc?.job && state.selectedDetachedJobId === jobId) {
        state.detachedJobDetail = sc.job;
      }
    }
  } catch (err: any) {
    showToast(`${t("终止任务失败", "Stop job error")}: ${err?.message || err}`, "error");
  } finally {
    state.detachedJobBusy = false;
    render();
  }
}

async function handlePortForwardStart(
  session: string,
  endpoint: string,
  remotePort: number,
  localPort?: number,
  label = ""
) {
  if (state.sshBusyEndpoint) return;
  state.sshBusyEndpoint = endpoint;
  render();
  try {
    const args: Record<string, unknown> = {
      action: "forward_start",
      session,
      remote_port: remotePort,
      label,
    };
    if (localPort && localPort > 0) args.local_port = localPort;
    const res = await app.callServerTool({ name: "colab_ssh", arguments: args });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("开启端口转发失败", "Failed to start port forward"), "error");
    } else {
      state.sshCustomRemotePortDraft = "";
      state.sshCustomLocalPortDraft = "";
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    showToast(`${t("开启端口转发失败", "Port forward error")}: ${err?.message || err}`, "error");
  } finally {
    state.sshBusyEndpoint = null;
    render();
  }
}

async function handlePortForwardStop(localPort: number, endpoint: string) {
  if (state.sshBusyEndpoint) return;
  state.sshBusyEndpoint = endpoint;
  render();
  try {
    const res = await app.callServerTool({
      name: "colab_ssh",
      arguments: { action: "forward_stop", local_port: localPort, session: endpoint },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("关闭端口转发失败", "Failed to stop port forward"), "error");
    } else {
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    showToast(`${t("关闭端口转发失败", "Stop forward error")}: ${err?.message || err}`, "error");
  } finally {
    state.sshBusyEndpoint = null;
    render();
  }
}

async function handleGetSshConfig(session: string, endpoint: string, writeConfig: boolean) {
  if (state.sshBusyEndpoint) return;
  state.sshBusyEndpoint = endpoint;
  render();
  try {
    const res = await app.callServerTool({
      name: "colab_ssh",
      arguments: { action: "config", session, write_ssh_config: writeConfig },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("生成 SSH 配置失败", "Failed to generate SSH config"), "error");
    } else {
      state.sshConfigCache[endpoint] = sc;
      showToast(
        writeConfig
          ? t(`已写入 ~/.ssh/config，可直接运行：${sc.ssh_command}`, `Written to ~/.ssh/config. Run: ${sc.ssh_command}`)
          : t("已生成 SSH 命令（支持 ControlMaster 复用）", "SSH command generated (ControlMaster ready)"),
        "success"
      );
    }
  } catch (err: any) {
    showToast(`${t("SSH 配置失败", "SSH config error")}: ${err?.message || err}`, "error");
  } finally {
    state.sshBusyEndpoint = null;
    render();
  }
}

async function handleStopSniper() {
  if (state.sniperBusy) return;
  state.sniperBusy = true;
  render();
  try {
    const res = await app.callServerTool({
      name: "colab_sniper",
      arguments: { mode: "poll", action: "stop" },
    });
    if (!res.isError) {
      applySnapshotFromResult(res);
      syncSniperPolling();
    }
  } catch (err: any) {
    showToast(`${t("停止抢卡失败", "Stop sniper error")}: ${err?.message || err}`, "error");
  } finally {
    state.sniperBusy = false;
    render();
  }
}

async function loadSniperArchiveLogs(append = false, pageLimit = 200) {
  const myEpoch = ++state.sniperArchiveEpoch;
  state.sniperArchiveLoading = true;
  state.sniperArchiveError = null;
  if (!append) {
    state.sniperArchiveNextOffset = 0;
  }
  render();
  try {
    const res = await app.callServerTool({
      name: "colab_sniper",
      arguments: {
        action: "logs",
        mode: state.sniperArchiveMode,
        log_hardware: state.sniperArchiveHw,
        log_level: state.sniperArchiveLevel === "all" ? "" : state.sniperArchiveLevel,
        log_search: state.sniperArchiveSearch.trim(),
        log_limit: pageLimit,
        log_offset: append ? state.sniperArchiveNextOffset : 0,
      },
    });
    if (myEpoch !== state.sniperArchiveEpoch) return;
    const sc: any = res.structuredContent;
    if (res.isError || !sc || sc.ok === false) {
      state.sniperArchiveError = sc?.error || t("读取全量排队日志失败", "Failed to load archived logs");
    } else {
      const incoming = Array.isArray(sc.entries) ? sc.entries : [];
      state.sniperArchiveEntries = append
        ? [...state.sniperArchiveEntries, ...incoming]
        : incoming;
      state.sniperArchiveTotalMatched = Number(sc.total_matched || 0);
      state.sniperArchiveTotalArchived = Number(sc.total_archived || 0);
      state.sniperArchiveHasMore = Boolean(sc.has_more);
      state.sniperArchiveNextOffset = Number(sc.next_offset || state.sniperArchiveEntries.length);
      state.sniperArchiveFilePath = String(sc.file_path || "");
      state.sniperArchiveDir = String(sc.archive_dir || "");
      state.sniperArchiveByHw = sc.by_hardware || {};
      state.sniperArchiveLoadedOnce = true;
    }
  } catch (err: any) {
    if (myEpoch !== state.sniperArchiveEpoch) return;
    state.sniperArchiveError = `${t("读取归档日志失败", "Failed to load logs")}: ${err?.message || err}`;
  } finally {
    if (myEpoch === state.sniperArchiveEpoch) {
      state.sniperArchiveLoading = false;
      render();
    }
  }
}

async function exportSniperArchiveLogs() {
  if (state.sniperArchiveExporting) return;
  state.sniperArchiveExporting = true;
  render();
  try {
    const res = await app.callServerTool({
      name: "colab_sniper",
      arguments: {
        action: "export_logs",
        mode: state.sniperArchiveMode,
        log_hardware: state.sniperArchiveHw,
        log_level: state.sniperArchiveLevel === "all" ? "" : state.sniperArchiveLevel,
        log_search: state.sniperArchiveSearch.trim(),
      },
    });
    const sc: any = res.structuredContent;
    if (res.isError || !sc || sc.ok === false) {
      showToast(sc?.error || t("导出日志失败", "Failed to export logs"), "error");
    } else {
      state.sniperArchiveLastExportPath = String(sc.export_path || "");
      showToast(
        t(
          `已导出 ${sc.count || 0} 条 ${sc.hardware || "ALL"} 排队日志`,
          `Exported ${sc.count || 0} ${sc.hardware || "ALL"} queue log entries`
        ),
        "success"
      );
    }
  } catch (err: any) {
    showToast(`${t("导出日志失败", "Export failed")}: ${err?.message || err}`, "error");
  } finally {
    state.sniperArchiveExporting = false;
    render();
  }
}

async function handleWebSniperAction(
  action: "start" | "stop" | "adopt_now" | "resume" | "rotate_token" | "pair_extension"
) {
  if (state.webSniperBusy) return;
  state.webSniperBusy = true;
  render();
  try {
    if (action === "rotate_token") {
      await ensureWebBridgeSecrets(true);
      syncSniperPolling();
      return;
    }
    const args: Record<string, unknown> = { action };
    if (action === "start" || action === "adopt_now") {
      const acct = state.sniperAccountDraft === "all" ? "" : state.sniperAccountDraft;
      args.account = acct;
      args.min_vram_gb = Number(state.sniperMinVramDraft || 0);
      args.auto_reject_low_vram = Boolean(state.webSniperAutoRejectDraft);
      args.init_script = state.sniperInitScriptDraft.trim();
      args.init_auto_stop = Boolean(state.sniperInitAutoStopDraft);
      args.auto_mount_drive = Boolean(state.sniperAutoMountDriveDraft);
      if (state.sniperAutoMountDriveDraft) {
        args.drive_read_only = Boolean(state.sniperDriveReadOnlyDraft);
        if (state.sniperDriveAccountDraft.trim()) {
          args.drive_account = state.sniperDriveAccountDraft.trim();
        }
      }
      if (state.webSniperWdMaxMinDraft > 0) {
        args.max_runtime_minutes = Math.round(Number(state.webSniperWdMaxMinDraft));
      }
      if (state.webSniperWdIdleMinDraft > 0) {
        args.idle_stop_minutes = Math.round(Number(state.webSniperWdIdleMinDraft));
      }
      if (state.webSniperWdSpendCapDraft > 0) {
        args.spending_cap_cu = Number(state.webSniperWdSpendCapDraft);
      }
      if (state.webSniperKeepPathsDraft.trim()) {
        args.keep_paths = state.webSniperKeepPathsDraft.trim();
      }
      if (state.webSniperKeepLocalDraft.trim()) {
        args.keep_local_dir = state.webSniperKeepLocalDraft.trim();
      }
    }
    if (action === "start") {
      args.accelerator = state.sniperHwDraft;
      args.fallback_accelerators = state.sniperFallbackDraft.trim();
      args.high_mem = Boolean(state.sniperHighMemDraft);
      args.start_at = state.sniperStartAtDraft.trim();
      args.off_peak_mode = state.sniperOffPeakModeDraft;
      args.auto_launch_chrome = true;
    }
    const res = await app.callServerTool({
      name: "colab_sniper",
      arguments: { mode: "web", ...args },
    });
    const sc: any = res.structuredContent;
    if (sc?.snapshot) {
      applySnapshotFromResult(res);
      syncSniperPolling();
    }
    if (res.isError || sc?.ok === false) {
      const msg =
        sc?.error ||
        (res.content?.[0] && "text" in res.content[0] ? res.content[0].text : t("网页抢卡操作失败", "Web sniper action failed"));
      showToast(msg, "error");
    }
  } catch (err: any) {
    showToast(`${t("网页抢卡操作失败", "Web sniper error")}: ${err?.message || err}`, "error");
  } finally {
    state.webSniperBusy = false;
    render();
  }
}

async function handleSecretAction(
  action: "set" | "toggle" | "delete",
  opts: { name?: string; value?: string; enabled?: boolean; note?: string } = {}
) {
  if (state.secretsBusy) return;
  state.secretsBusy = true;
  render();
  try {
    const args: Record<string, unknown> = {
      action,
      name: opts.name ?? state.secretNameDraft.trim(),
    };
    // Only send secret value & note on "set" — never transmit unsaved draft value on toggle/delete
    if (action === "set") {
      args.value = opts.value ?? state.secretValueDraft;
      args.enabled = opts.enabled ?? true;
      args.note = opts.note ?? state.secretNoteDraft.trim();
    } else if (action === "toggle") {
      args.enabled = opts.enabled ?? true;
    }
    const res = await app.callServerTool({
      name: "app_secrets",
      arguments: args,
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("密钥操作失败", "Secret action failed"), "error");
    } else {
      if (action === "set") {
        state.secretNameDraft = "";
        state.secretValueDraft = "";
        state.secretNoteDraft = "";
      }
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    showToast(`${t("密钥操作失败", "Secret error")}: ${err?.message || err}`, "error");
  } finally {
    state.secretsBusy = false;
    render();
  }
}

async function handleDaemonAction(action: "start" | "stop" | "reload") {
  if (state.daemonBusy) return;
  state.daemonBusy = true;
  render();
  try {
    const daemonActionMap: Record<string, string> = {
      start: "daemon_start",
      stop: "daemon_stop",
      reload: "reload",
    };
    const res = await app.callServerTool({
      name: "colab_watchdog",
      arguments: { action: daemonActionMap[action] || "daemon_status" },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("守护进程操作失败", "Daemon action failed"), "error");
    } else {
      if (action === "reload") {
        showToast(sc?.message || t("已触发零重启热重载", "Zero-restart hot reload triggered"), "success");
      } else {
        applySnapshotFromResult(res);
      }
    }
  } catch (err: any) {
    showToast(`${t("守护进程操作失败", "Daemon error")}: ${err?.message || err}`, "error");
  } finally {
    state.daemonBusy = false;
    render();
  }
}

async function handleHealDrive(session: string, endpoint: string) {
  if (state.driveMountBusyEndpoint) return;
  state.driveMountBusyEndpoint = endpoint;
  render();
  try {
    const res = await app.callServerTool({
      name: "colab_drive",
      arguments: { action: "heal", session },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("Drive FUSE 自愈失败", "Drive FUSE heal failed"), "error");
    } else {
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    showToast(`${t("Drive FUSE 自愈失败", "Drive heal error")}: ${err?.message || err}`, "error");
  } finally {
    state.driveMountBusyEndpoint = null;
    render();
  }
}

async function handleUnmountDrive(session: string, endpoint: string) {
  if (state.driveMountBusyEndpoint) return;
  state.driveMountBusyEndpoint = endpoint;
  render();
  try {
    const res = await app.callServerTool({
      name: "colab_drive",
      arguments: { action: "unmount", session },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("卸载 Google Drive 失败", "Failed to unmount Google Drive"), "error");
    } else {
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    showToast(`${t("卸载 Google Drive 失败", "Unmount Drive error")}: ${err?.message || err}`, "error");
  } finally {
    state.driveMountBusyEndpoint = null;
    render();
  }
}

async function handleBeginDriveAuth() {
  if (state.driveAuthBusy) return;
  state.driveAuthBusy = true;
  state.driveAuthError = null;
  render();
  try {
    const res = await app.callServerTool({
      name: "app_auth",
      arguments: {
        action: "drive_begin",
        label: state.driveAuthLabelDraft.trim(),
      },
    });
    const sc: any = res.structuredContent;
    if (res.isError || !sc?.ok || !sc?.auth_url) {
      state.driveAuthError = sc?.error || t("生成 Drive 授权链接失败", "Failed to generate Drive OAuth link");
    } else {
      state.driveAuthUrl = String(sc.auth_url);
      void openExternalLink(state.driveAuthUrl, "drive_auth_url");
    }
  } catch (err: any) {
    state.driveAuthError = `${t("启动 Drive 授权失败", "Drive auth start error")}: ${err?.message || err}`;
  } finally {
    state.driveAuthBusy = false;
    render();
  }
}

async function handleCompleteDriveAuth() {
  const input = document.getElementById("drive-auth-code-input") as HTMLInputElement | null;
  const code = (input ? input.value : state.driveAuthCodeDraft).trim();
  if (!code) {
    state.driveAuthError = t("请先粘贴 Google 返回的授权码", "Paste the authorization code first");
    render();
    return;
  }
  if (state.driveAuthBusy) return;
  state.driveAuthBusy = true;
  state.driveAuthError = null;
  render();
  try {
    const res = await app.callServerTool({
      name: "app_auth",
      arguments: {
        action: "drive_complete",
        code,
        label: state.driveAuthLabelDraft.trim(),
      },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      state.driveAuthError = sc?.error || t("保存 Drive 授权失败", "Failed to save Drive credentials");
    } else {
      state.showDriveAuthForm = false;
      state.driveAuthUrl = null;
      state.driveAuthCodeDraft = "";
      state.driveAuthLabelDraft = "";
      state.driveAuthError = null;
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    state.driveAuthError = `${t("保存 Drive 授权失败", "Save Drive auth error")}: ${err?.message || err}`;
  } finally {
    state.driveAuthBusy = false;
    render();
  }
}

async function handleRemoveDriveAccount(driveAcct: string) {
  if (state.driveAuthBusy) return;
  state.driveAuthBusy = true;
  render();
  try {
    const res = await app.callServerTool({
      name: "app_auth",
      arguments: { action: "drive_remove", account: driveAcct },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("移除 Drive 授权失败", "Failed to remove Drive auth"), "error");
    } else {
      if (
        state.sniperDriveAccountDraft &&
        state.sniperDriveAccountDraft.trim().toLowerCase() === driveAcct.trim().toLowerCase()
      ) {
        state.sniperDriveAccountDraft = "";
      }
      resetBlankCleanupState({ keepPanelOpen: state.showBlankCleanupPanel });
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    showToast(`${t("移除 Drive 授权失败", "Remove Drive auth error")}: ${err?.message || err}`, "error");
  } finally {
    state.driveAuthBusy = false;
    render();
  }
}

async function handleSaveDriveDefaults(opts: { default_drive_account?: string; default_drive_readonly?: boolean }) {
  if (state.driveDefaultsBusy) return;
  state.driveDefaultsBusy = true;
  render();
  try {
    const args: Record<string, unknown> = { action: "drive_defaults" };
    if (opts.default_drive_account !== undefined) args.default_drive_account = opts.default_drive_account;
    if (opts.default_drive_readonly !== undefined) args.default_drive_readonly = opts.default_drive_readonly;
    const res = await app.callServerTool({ name: "app_auth", arguments: args });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("保存默认 Drive 配置失败", "Failed to save Drive defaults"), "error");
    } else {
      if (opts.default_drive_account !== undefined && !state.driveCleanupDriveAccount) {
        resetBlankCleanupState({ keepPanelOpen: state.showBlankCleanupPanel });
      }
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    showToast(`${t("保存默认 Drive 配置失败", "Drive defaults error")}: ${err?.message || err}`, "error");
  } finally {
    state.driveDefaultsBusy = false;
    render();
  }
}

function resetBlankCleanupState(
  opts: { keepPanelOpen?: boolean; keepDriveAccount?: boolean } = {}
) {
  state.driveCleanupEpoch++;
  state.driveCleanupScanning = false;
  state.driveCleanupTrashing = false;
  state.driveCleanupResult = null;
  state.driveCleanupSelectedIds = [];
  state.driveCleanupError = null;
  if (!opts.keepPanelOpen) state.showBlankCleanupPanel = false;
  if (!opts.keepDriveAccount) state.driveCleanupDriveAccount = "";
}

function getEffectiveCleanupDriveAccount(): string {
  return resolveEffectiveCleanupDriveAccount(
    state.currentSnapshot?.drive_auth,
    state.driveCleanupDriveAccount
  );
}

function extractToolErrorText(res: any, fallback: string): string {
  const sc = res?.structuredContent;
  if (sc?.error) return String(sc.error);
  const content = res?.content;
  if (Array.isArray(content)) {
    const txt = content
      .map((c: any) => (typeof c?.text === "string" ? c.text : ""))
      .filter(Boolean)
      .join(" ")
      .trim();
    if (txt) return txt;
  }
  return fallback;
}

async function handleScanBlankNotebooks() {
  if (state.driveCleanupScanning || state.driveCleanupTrashing) return;
  const epoch = ++state.driveCleanupEpoch;
  state.driveCleanupScanning = true;
  state.driveCleanupError = null;
  render();
  try {
    const driveAcct = getEffectiveCleanupDriveAccount();
    const res = await app.callServerTool({
      name: "colab_drive",
      arguments: {
        action: "cleanup_blank_notebooks",
        dry_run: true,
        drive_account: driveAcct,
      },
    });
    if (epoch !== state.driveCleanupEpoch) return;
    const sc: any = res.structuredContent;
    if (res.isError || !sc?.cleanup) {
      state.driveCleanupError = extractToolErrorText(
        res,
        t("扫描空白笔记本失败", "Failed to scan blank notebooks")
      );
    } else {
      const cleanup = sc.cleanup;
      state.driveCleanupResult = cleanup;
      state.driveCleanupSelectedIds = (cleanup.blank_files || [])
        .filter((f: any) => !f.trashed)
        .map((f: any) => String(f.id));
    }
  } catch (err: any) {
    if (epoch !== state.driveCleanupEpoch) return;
    state.driveCleanupError = `${t("扫描空白笔记本失败", "Scan error")}: ${err?.message || err}`;
  } finally {
    if (epoch === state.driveCleanupEpoch) {
      state.driveCleanupScanning = false;
      render();
    }
  }
}

async function handleTrashBlankNotebooks() {
  if (state.driveCleanupScanning || state.driveCleanupTrashing) return;
  const prev = state.driveCleanupResult;
  if (!prev) return;
  const selectedSet = new Set(state.driveCleanupSelectedIds);
  const targetIds = (prev.blank_files || [])
    .filter((f) => !f.trashed && selectedSet.has(f.id))
    .map((f) => f.id);
  if (targetIds.length === 0) {
    showToast(t("请至少勾选一个空白笔记本", "Select at least one blank notebook"), "info");
    return;
  }

  const epoch = ++state.driveCleanupEpoch;
  state.driveCleanupTrashing = true;
  state.driveCleanupError = null;
  render();
  try {
    const driveAcct = prev.drive_account || getEffectiveCleanupDriveAccount();
    const res = await app.callServerTool({
      name: "colab_drive",
      arguments: {
        action: "cleanup_blank_notebooks",
        dry_run: false,
        drive_account: driveAcct,
        file_ids: targetIds,
      },
    });
    if (epoch !== state.driveCleanupEpoch) return;
    const sc: any = res.structuredContent;
    if (!sc?.cleanup) {
      const msg = extractToolErrorText(
        res,
        t("移入回收站失败", "Failed to move blank notebooks to Trash")
      );
      state.driveCleanupError = msg;
      showToast(msg, "error");
    } else {
      const next = sc.cleanup;
      const targetIdSet = new Set(targetIds);
      const trashedIds = new Set(
        (next.blank_files || [])
          .filter((f: any) => f.trashed)
          .map((f: any) => String(f.id))
      );
      const skippedNewIds = new Set(
        (next.skipped_files || []).map((f: any) => String(f.id))
      );
      // Preserve any unchecked blank notebooks from the preview so users can still act on them
      const keptUntouched = (prev.blank_files || []).filter(
        (f) => !f.trashed && !targetIdSet.has(f.id)
      );
      const failedBlanks = (next.blank_files || []).filter(
        (f: any) => !f.trashed
      );
      const mergedBlanks = [...keptUntouched, ...failedBlanks];
      const mergedSkippedMap = new Map<string, any>();
      for (const sf of prev.skipped_files || []) {
        mergedSkippedMap.set(String(sf.id), sf);
      }
      for (const sf of next.skipped_files || []) {
        mergedSkippedMap.set(String(sf.id), sf);
      }

      state.driveCleanupResult = {
        ...next,
        drive_account: next.drive_account || prev.drive_account,
        scanned_count: prev.scanned_count,
        trashed_count: (prev.trashed_count || 0) + (next.trashed_count || 0),
        blank_files: mergedBlanks,
        blank_count: mergedBlanks.length,
        skipped_files: Array.from(mergedSkippedMap.values()),
        skipped_count: mergedSkippedMap.size,
      };
      // Keep explicitly unchecked items unchecked; only keep failed items selected for retry
      state.driveCleanupSelectedIds = failedBlanks
        .filter((f: any) => !trashedIds.has(f.id) && !skippedNewIds.has(f.id))
        .map((f: any) => f.id);

      if (next.trashed_count > 0 && next.failed_count === 0) {
        showToast(next.message, "success");
      } else if (next.failed_count > 0) {
        showToast(next.message, "error");
      } else {
        showToast(next.message, "info");
      }
    }
  } catch (err: any) {
    if (epoch !== state.driveCleanupEpoch) return;
    const msg = `${t("移入回收站失败", "Trash error")}: ${err?.message || err}`;
    state.driveCleanupError = msg;
    showToast(msg, "error");
  } finally {
    if (epoch === state.driveCleanupEpoch) {
      state.driveCleanupTrashing = false;
      render();
    }
  }
}

async function handleProxyDetect() {
  if (state.proxyDetecting) return;
  state.proxyDetecting = true;
  state.proxyTestMessage = null;
  render();
  try {
    const res = await app.callServerTool({
      name: "app_proxy",
      arguments: { action: "detect" },
    });
    const sc: any = res.structuredContent;
    const cands = Array.isArray(sc?.candidates) ? sc.candidates : [];
    state.proxyCandidates = cands;
    if (sc?.recommended?.url) {
      state.proxyUrlDraft = sc.recommended.url;
      state.proxyEnabledDraft = true;
      state.proxyTestOk = true;
      state.proxyTestMessage = t(
        `已自动推荐可用代理：${sc.recommended.url} (${sc.recommended.latency_ms}ms)，点击「保存代理」立即生效。`,
        `Recommended proxy: ${sc.recommended.url} (${sc.recommended.latency_ms}ms). Click Save Proxy to apply.`
      );
    } else if (cands.length > 0) {
      state.proxyTestOk = false;
      state.proxyTestMessage = t(
        `检测到 ${cands.length} 个本地代理端口，但需要认证或暂不可达 Google Colab。`,
        `Found ${cands.length} local proxy port(s), but auth is required or Google Colab is unreachable.`
      );
    } else {
      state.proxyTestOk = false;
      state.proxyTestMessage = t(
        "未探测到可用的系统代理或常见本地代理端口（7897/7890/10808/10809/1080/20171）。",
        "No working macOS system proxy or local proxy ports (7897/7890/10808/10809/1080/20171) found."
      );
    }
  } catch (err: any) {
    state.proxyTestOk = false;
    state.proxyTestMessage = `${t("探测失败：", "Detect error: ")}${err?.message || err}`;
  } finally {
    state.proxyDetecting = false;
    render();
  }
}

async function handleProxyTest() {
  if (state.proxyTesting) return;
  state.proxyTesting = true;
  state.proxyTestMessage = null;
  render();
  try {
    const res = await app.callServerTool({
      name: "app_proxy",
      arguments: { action: "test", proxy_url: state.proxyUrlDraft.trim() },
    });
    const sc: any = res.structuredContent;
    const routeTag = sc?.tested_route ? `[${sc.tested_route}] ` : "";
    if (sc?.ok) {
      state.proxyTestOk = true;
      state.proxyTestMessage = t(
        `${routeTag}连通测试成功 → ${sc.target || "colaboratory.googleapis.com:443"} · 延迟 ${sc.latency_ms} ms (HTTP ${sc.status})`,
        `${routeTag}Connected → ${sc.target || "colaboratory.googleapis.com:443"} · ${sc.latency_ms} ms (HTTP ${sc.status})`
      );
    } else {
      state.proxyTestOk = false;
      state.proxyTestMessage = t(
        `${routeTag}连通测试失败：${sc?.error || "无法连接目标主机"} (${sc?.latency_ms ?? 0} ms)`,
        `${routeTag}Connection failed: ${sc?.error || "host unreachable"} (${sc?.latency_ms ?? 0} ms)`
      );
    }
  } catch (err: any) {
    state.proxyTestOk = false;
    state.proxyTestMessage = `${t("连通测试失败：", "Test error: ")}${err?.message || err}`;
  } finally {
    state.proxyTesting = false;
    render();
  }
}

async function handleProxySave() {
  if (state.proxySaving) return;
  state.proxySaving = true;
  render();
  try {
    const res = await app.callServerTool({
      name: "app_proxy",
      arguments: {
        action: "save",
        proxy_enabled: state.proxyEnabledDraft,
        proxy_url: state.proxyUrlDraft.trim(),
        proxy_fallback_urls: state.proxyFallbackDraft.trim(),
        proxy_bypass: state.proxyBypassDraft.trim(),
        proxy_auto_discover: state.proxyAutoDiscoverDraft,
      },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("保存代理失败", "Failed to save proxy"), "error");
    } else {
      applySnapshotFromResult(res);
      state.proxyTestOk = true;
      state.proxyTestMessage = t(
        `已保存并即时生效：${sc?.proxy?.mode_label || "完成"}`,
        `Saved & active: ${sc?.proxy?.mode_label || "OK"}`
      );
    }
  } catch (err: any) {
    showToast(`${t("保存代理失败", "Save proxy error")}: ${err?.message || err}`, "error");
  } finally {
    state.proxySaving = false;
    render();
  }
}

function resetAccountTransientState() {
  stopConsolePolling();
  if (sniperLiveClockTimer !== null) {
    window.clearInterval(sniperLiveClockTimer);
    sniperLiveClockTimer = null;
  }
  // H-19: Close any active backend PTY, bump poll epoch, and reset all terminal/editor/ToS state
  const oldTermId = state.terminalId;
  terminalPollEpoch++;
  resetTerminalWriteQueue();
  state.showTerminal = false;
  state.terminalId = null;
  state.terminalSession = null;
  state.terminalOpening = false;
  state.terminalConnected = false;
  state.terminalError = null;
  if (oldTermId) {
    void app
      .callServerTool({
        name: "app_terminal",
        arguments: { action: "close", term_id: oldTermId },
      })
      .catch(() => {});
  }
  clearEditorState();
  state.publicApiTosUrl = null;
  state.confirmRestartEndpoint = null;

  state.refreshEpoch++;
  state.sniperPollEpoch++;
  state.filesLoadEpoch++;
  state.driveMountBusyEndpoint = null;
  state.driveMountJobs = {};
  state.consoleRunning = false;
  state.consoleJobId = null;
  state.consoleJobStatus = "idle";
  state.consoleInterrupting = false;
  state.consolePollErrorStreak = 0;
  state.lastExecResult = null;
  state.lastExecError = null;
  state.consoleTarget = "auto:CPU";
  state.selectedDetachedJobId = null;
  state.detachedJobDetail = null;
  state.detachedJobLogText = "";
  state.detachedJobLineOffset = 0;
  state.detachedHighlightLine = null;
  state.sshConfigCache = {};
  state.sshPanelEndpoint = null;
  state.watchdogEditEndpoint = null;
  state.filesEntries = [];
  state.filesSession = null;
  state.filesPath = "/content";
  state.filesError = null;
  state.confirmingStopEndpoint = null;
  state.confirmingDeleteFile = null;
  state.showCreateForm = false;
  state.showBillingEditor = false;
  state.showSettings = false;
  state.secretValueDraft = "";
  state.sniperAccountDraft = "";
  state.webBridgeSecrets = null;
  state.webSniperShowBridgeToken = false;
  resetBlankCleanupState();

  // Clear Usage & Billing (ledger history) state so previous account data/filters never bleed across accounts
  state.ledgerHistoryHw = "";
  state.ledgerHistoryAccount = "";
  state.ledgerHistoryReason = "";
  state.ledgerHistoryDateFrom = "";
  state.ledgerHistoryDateTo = "";
  state.ledgerHistorySearch = "";
  state.ledgerHistoryEntries = [];
  state.ledgerHistoryTotalMatched = 0;
  state.ledgerHistoryTotalArchived = 0;
  state.ledgerHistoryHasMore = false;
  state.ledgerHistoryNextOffset = 0;
  state.ledgerHistoryByHw = {};
  state.ledgerHistoryAccounts = [];
  state.ledgerHistoryTotals = null;
  state.ledgerHistoryError = null;
  state.ledgerHistoryLastExportPath = "";
  state.ledgerHistoryLoadedOnce = false;
  state.ledgerHistoryEpoch++;

  // Clear account-scoped / sensitive creation & sniper init drafts (e.g. tokens in env/startup code)
  state.createNameDraft = "";
  state.createWorkDirDraft = "/content";
  state.createPackagesDraft = "";
  state.createEnvDraft = "";
  state.createStartupCodeDraft = "";
  state.showAdvancedCreate = false;
  state.sniperInitScriptDraft = "";
}

async function handleBeginAuth(fromAddPanel = false) {
  if (state.authBusy) return;
  state.authBusy = true;
  state.authError = null;
  const label = fromAddPanel ? state.addAccountLabelDraft.trim() : "";
  render();
  try {
    const res = await app.callServerTool({
      name: "app_auth",
      arguments: { action: "begin", label },
    });
    const sc: any = res.structuredContent;
    if (res.isError || !sc?.ok || !sc?.auth_url) {
      state.authError = sc?.error || t("生成 Google 授权链接失败", "Failed to generate Google OAuth link");
    } else {
      state.authUrl = sc.auth_url;
      const caps = app.getHostCapabilities();
      if (caps?.openLinks && state.authUrl) {
        try {
          await app.openLink({ url: state.authUrl });
        } catch {
          // User can copy URL manually
        }
      }
    }
  } catch (err: any) {
    state.authError = `${t("启动授权失败", "Auth start error")}: ${err?.message || err}`;
  } finally {
    state.authBusy = false;
    render();
  }
}

async function handleCompleteAuth(fromAddPanel = false) {
  const inputId = fromAddPanel ? "add-auth-code-input" : "auth-code-input";
  const input = document.getElementById(inputId) as HTMLInputElement | null;
  const code = (
    input ? input.value : fromAddPanel ? state.addAccountCodeDraft : state.authCodeDraft
  ).trim();
  if (!code) {
    state.authError = t("请先粘贴浏览器中 Google 返回的授权码", "Paste the authorization code from Google first");
    render();
    return;
  }
  const label = fromAddPanel ? state.addAccountLabelDraft.trim() : "";
  state.authBusy = true;
  state.authError = null;
  render();
  try {
    const res = await app.callServerTool({
      name: "app_auth",
      arguments: { action: "complete", code, label },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      state.authError =
        sc?.error || t("授权码验证失败，请重新点击第一步生成链接", "Code verification failed. Regenerate the auth link in step 1.");
    } else {
      resetAccountTransientState();
      state.authUrl = null;
      state.authCodeDraft = "";
      state.authError = null;
      state.addAccountLabelDraft = "";
      state.addAccountCodeDraft = "";
      state.showAddAccountForm = false;
      state.showAccountDrawer = false;
      applySnapshotFromResult(res);
      if (state.activeTab === "history") {
        void handleLoadLedgerHistory({ append: false, limit: 50 });
      }
    }
  } catch (err: any) {
    state.authError = `${t("提交授权码失败", "Submit auth code error")}: ${err?.message || err}`;
  } finally {
    state.authBusy = false;
    render();
  }
}

async function handleSwitchAccount(accountId: string) {
  if (!accountId || state.switchingAccountId) return;
  state.switchingAccountId = accountId;
  render();
  try {
    const res = await app.callServerTool({
      name: "app_auth",
      arguments: { action: "switch", account: accountId },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("切换账号失败", "Failed to switch account"), "error");
    } else {
      resetAccountTransientState();
      state.showAccountDrawer = false;
      state.showAddAccountForm = false;
      state.renamingAccountId = null;
      state.confirmingRemoveAccountId = null;
      applySnapshotFromResult(res);
      if (state.activeTab === "history") {
        void handleLoadLedgerHistory({ append: false, limit: 50 });
      }
    }
  } catch (err: any) {
    showToast(`${t("切换账号失败", "Switch account error")}: ${err?.message || err}`, "error");
  } finally {
    state.switchingAccountId = null;
    render();
  }
}

async function handleRenameAccount(accountId: string) {
  const inp = document.getElementById("rename-account-input") as HTMLInputElement | null;
  const label = (inp ? inp.value : state.renameAccountDraft).trim();
  try {
    const res = await app.callServerTool({
      name: "app_auth",
      arguments: { action: "rename", account: accountId, label },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("更新备注失败", "Failed to rename account"), "error");
    } else {
      state.renamingAccountId = null;
      state.renameAccountDraft = "";
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    showToast(`${t("更新备注失败", "Rename error")}: ${err?.message || err}`, "error");
  } finally {
    render();
  }
}

async function handleSignOut(accountId = "") {
  if (accountId) state.removingAccountId = accountId;
  render();
  try {
    const res = await app.callServerTool({
      name: "app_auth",
      arguments: { action: "sign_out", account: accountId },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("退出失败", "Sign out failed"), "error");
    } else {
      resetAccountTransientState();
      state.confirmingRemoveAccountId = null;
      state.activeTab = "overview";
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    showToast(`${t("退出失败", "Sign out error")}: ${err?.message || err}`, "error");
  } finally {
    state.removingAccountId = null;
    render();
  }
}

async function handleCreateRuntime() {
  if (state.creatingRuntime) return;

  const hwToUse = state.createHwDraft || "CPU";
  const ref = getHardwareRef(state.currentSnapshot, hwToUse);
  const effectiveHighMem = ref.supports_high_mem ? state.createHighMemDraft : false;

  const envParsed = parseEnvDraft(state.createEnvDraft);
  if (envParsed.error) {
    showToast(envParsed.error, "error");
    return;
  }
  const pkgs = parsePackagesDraft(state.createPackagesDraft);

  state.creatingRuntime = true;
  render();
  try {
    const args: Record<string, unknown> = {
      accelerator: hwToUse,
      name: state.createNameDraft.trim(),
      high_mem: effectiveHighMem,
      init_kernel: state.createInitKernelDraft,
    };
    const wd = state.createWorkDirDraft.trim();
    if (wd && wd !== "/content") args.work_dir = wd;
    if (pkgs) args.packages = pkgs;
    if (envParsed.env) args.env = envParsed.env;
    if (state.createStartupCodeDraft.trim()) {
      args.startup_code = state.createStartupCodeDraft.trim();
    }

    const res = await app.callServerTool({
      name: "colab_runtime",
      arguments: { action: "create", ...args },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("创建服务器失败", "Failed to create runtime"), "error");
    } else {
      state.showCreateForm = false;
      state.createNameDraft = "";
      state.createPackagesDraft = "";
      state.createEnvDraft = "";
      state.createStartupCodeDraft = "";
      state.createWorkDirDraft = "/content";
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    showToast(`${t("创建服务器失败", "Create runtime error")}: ${err?.message || err}`, "error");
  } finally {
    state.creatingRuntime = false;
    render();
  }
}

async function handleInspectRuntime(endpointOrName: string) {
  if (state.probingEndpoint) return;
  state.probingEndpoint = endpointOrName;
  render();
  try {
    const res = await app.callServerTool({
      name: "colab_runtime",
      arguments: { action: "inspect", session: endpointOrName },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("检测硬件参数失败", "Hardware probe failed"), "error");
    } else {
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    showToast(`${t("检测硬件参数失败", "Probe error")}: ${err?.message || err}`, "error");
  } finally {
    state.probingEndpoint = null;
    render();
  }
}

async function handleStartDriveMount(
  sessionKey: string,
  endpoint: string,
  readOnlyOverride?: boolean
) {
  if (state.driveMountBusyEndpoint) return;
  state.driveMountBusyEndpoint = endpoint;
  render();
  try {
    const mountArgs: Record<string, unknown> = {
      action: "mount",
      session: sessionKey,
    };
    if (readOnlyOverride !== undefined) {
      mountArgs.read_only = readOnlyOverride;
    }
    const res = await app.callServerTool({
      name: "colab_drive",
      arguments: mountArgs,
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("启动 Google Drive 挂载失败", "Failed to start Google Drive mount"), "error");
    } else {
      const job = sc?.drive_job;
      if (job && !job.finished) {
        state.driveMountJobs[endpoint] = job;
        if (job.status === "awaiting_auth" && job.auth_url) {
          void openExternalLink(job.auth_url, `drive_auth:${endpoint}`);
          showToast(
            t("已打开 Google 授权页，点「Continue / 允许」后回面板点确认即可", "Google auth page opened. Click Continue / Allow, then Confirm in dashboard."),
            "info"
          );
        }
      } else {
        delete state.driveMountJobs[endpoint];
      }
      if (sc?.snapshot) {
        applySnapshotFromResult(res);
      }
    }
  } catch (err: any) {
    showToast(`${t("启动 Google Drive 挂载失败", "Drive mount error")}: ${err?.message || err}`, "error");
  } finally {
    state.driveMountBusyEndpoint = null;
    render();
  }
}

async function handleConfirmDriveMount(jobId: string, endpoint: string) {
  if (state.driveMountBusyEndpoint) return;
  state.driveMountBusyEndpoint = endpoint;
  render();
  try {
    const res = await app.callServerTool({
      name: "colab_drive",
      arguments: { action: "confirm", job_id: jobId },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      delete state.driveMountJobs[endpoint];
      showToast(sc?.error || t("Google Drive 挂载失败", "Google Drive mount failed"), "error");
    } else {
      delete state.driveMountJobs[endpoint];
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    delete state.driveMountJobs[endpoint];
    showToast(`${t("Google Drive 挂载失败", "Drive confirm error")}: ${err?.message || err}`, "error");
  } finally {
    state.driveMountBusyEndpoint = null;
    render();
  }
}

async function handleCancelDriveMount(jobId: string, endpoint: string) {
  if (state.driveMountBusyEndpoint) return;
  state.driveMountBusyEndpoint = endpoint;
  render();
  try {
    const res = await app.callServerTool({
      name: "colab_drive",
      arguments: { action: "cancel", job_id: jobId, session: endpoint },
    });
    delete state.driveMountJobs[endpoint];
    if (!res.isError && (res.structuredContent as any)?.snapshot) {
      applySnapshotFromResult(res);
    } else {
      showToast(t("已取消挂载 Google Drive", "Google Drive mount cancelled"), "info");
    }
  } catch (err: any) {
    delete state.driveMountJobs[endpoint];
    showToast(`${t("取消挂载失败", "Cancel mount error")}: ${err?.message || err}`, "error");
  } finally {
    state.driveMountBusyEndpoint = null;
    render();
  }
}

function findAssignmentByEndpointOrName(endpointOrName: string) {
  const assignments = state.currentSnapshot?.cloud.assignments || [];
  return (
    assignments.find(
      (a) => a.endpoint === endpointOrName || (a.name && a.name === endpointOrName)
    ) || null
  );
}

function resolveDashboardLeaseAuth(
  endpointOrSession?: string,
  allowForce = false
): { owner?: string; force?: boolean } {
  const assignment = endpointOrSession
    ? findAssignmentByEndpointOrName(endpointOrSession)
    : null;
  const ep = assignment?.endpoint || endpointOrSession || "";
  const lease =
    assignment?.lease ||
    (ep ? state.currentSnapshot?.gpu_leases?.[ep] : null) ||
    null;
  if (lease && lease.owner !== "dashboard-user") {
    return allowForce ? { force: true } : { owner: "dashboard-user" };
  }
  return { owner: "dashboard-user" };
}

async function handleStopAssignment(endpoint: string) {
  if (state.stoppingEndpoint) return;
  state.stoppingEndpoint = endpoint;
  state.confirmingStopEndpoint = null;
  state.confirmRestartEndpoint = null;
  render();
  try {
    // C-8: Inspect active GPU lease and pass owner="dashboard-user" or force=true
    const assignment = findAssignmentByEndpointOrName(endpoint);
    const lease =
      assignment?.lease || state.currentSnapshot?.gpu_leases?.[endpoint] || null;
    const args: Record<string, unknown> = { action: "stop", session: endpoint };
    if (lease) {
      if (lease.owner === "dashboard-user") {
        args.owner = "dashboard-user";
      } else {
        args.force = true;
      }
    }
    const res = await app.callServerTool({
      name: "colab_runtime",
      arguments: args,
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("停止实例失败", "Failed to stop runtime"), "error");
    } else {
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    showToast(`${t("停止实例失败", "Stop runtime error")}: ${err?.message || err}`, "error");
  } finally {
    state.stoppingEndpoint = null;
    render();
  }
}

async function handleRestartKernel(endpointOrName: string, confirmedForce = false) {
  if (state.restartingEndpoint) return;
  const assignment = findAssignmentByEndpointOrName(endpointOrName);
  const ep = assignment?.endpoint || endpointOrName;
  const lease =
    assignment?.lease || (ep ? state.currentSnapshot?.gpu_leases?.[ep] : null) || null;

  // C-8: If leased by another owner, require inline confirmation before passing force=true
  if (lease && lease.owner !== "dashboard-user" && !confirmedForce) {
    state.confirmRestartEndpoint = ep;
    state.confirmingStopEndpoint = null;
    render();
    return;
  }

  state.confirmRestartEndpoint = null;
  state.restartingEndpoint = endpointOrName;
  render();
  try {
    const args: Record<string, unknown> = { action: "restart", session: endpointOrName };
    if (lease) {
      if (lease.owner === "dashboard-user") {
        args.owner = "dashboard-user";
      } else {
        args.force = true;
      }
    }
    const res = await app.callServerTool({
      name: "colab_kernel",
      arguments: args,
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("重启内核失败", "Failed to restart kernel"), "error");
    } else {
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    showToast(`${t("重启内核失败", "Restart kernel error")}: ${err?.message || err}`, "error");
  } finally {
    state.restartingEndpoint = null;
    render();
  }
}

function stopConsolePolling() {
  if (state.consolePollTimer !== null) {
    window.clearTimeout(state.consolePollTimer);
    state.consolePollTimer = null;
  }
}

async function pollConsoleJob(jobId: string) {
  if (!state.consoleRunning || state.consoleJobId !== jobId) return;
  try {
    const res = await app.callServerTool({
      name: "app_console_job",
      arguments: { action: "poll", job_id: jobId },
    });
    if (state.consoleJobId !== jobId) return;
    const sc: any = res.structuredContent;
    if (res.isError || !sc) {
      state.consolePollErrorStreak += 1;
      if (state.consolePollErrorStreak < 3) {
        state.consolePollTimer = window.setTimeout(() => {
          void pollConsoleJob(jobId);
        }, 1200);
        return;
      }
      stopConsolePolling();
      state.consoleRunning = false;
      state.consoleInterrupting = false;
      state.consoleJobStatus = "error";
      state.lastExecError = sc?.error || t("获取执行进度失败", "Failed to poll execution progress");
      showToast(state.lastExecError, "error");
      render();
      return;
    }

    state.consolePollErrorStreak = 0;
    const prevStatus = state.consoleJobStatus;
    state.consoleJobStatus = sc.status || "running";
    state.consoleJobElapsed = Number(sc.elapsed_seconds ?? 0);
    if (sc.execution) {
      state.lastExecResult = sc.execution as ExecResult;
    }

    if (sc.finished) {
      stopConsolePolling();
      state.consoleRunning = false;
      state.consoleInterrupting = false;
      state.consoleJobId = null;
      const deferRender = isUserTyping() || isEditingInTerminalOrEditor();
      if (sc.error) {
        state.lastExecError = sc.error;
        showToast(sc.error, "error");
      }
      if (state.consoleJobStatus === "interrupted") {
        showToast(t("已中断当前执行（内核变量已保留）", "Execution interrupted (kernel state preserved)"), "info");
      } else if (state.lastExecResult?.auto_created) {
        showToast(
          t(
            `已自动创建并连接 ${state.lastExecResult.hardware} 实例 ${state.lastExecResult.session}`,
            `Auto-launched and connected ${state.lastExecResult.hardware} runtime ${state.lastExecResult.session}`
          ),
          "success"
        );
      }
      if (sc.snapshot) {
        if (state.lastExecResult?.session) {
          state.consoleTarget = `session:${state.lastExecResult.session}`;
        }
        applySnapshotFromResult({ structuredContent: { snapshot: sc.snapshot } }, deferRender);
        if (state.lastExecResult?.session) {
          state.consoleTarget = `session:${state.lastExecResult.session}`;
        }
      } else if (!deferRender) {
        render();
      }
      return;
    }

    // Update live pre + elapsed in-place if present so focus/selection isn't interrupted
    const preEl = document.getElementById("console-live-pre");
    const metaEl = document.getElementById("console-live-meta");
    if (preEl && metaEl && prevStatus === state.consoleJobStatus && state.lastExecResult) {
      const nextText = buildCombinedOutput(state.lastExecResult);
      const prevTop = preEl.scrollTop;
      preEl.textContent = nextText;
      if (state.consolePinBottom) {
        preEl.scrollTop = preEl.scrollHeight;
      } else {
        preEl.scrollTop = prevTop;
      }
      metaEl.textContent = `${state.lastExecResult.session || t("初始化中", "Initializing")} · ${state.consoleJobElapsed.toFixed(1)}s`;
    } else if (
      state.activeTab === "console" &&
      !state.showSettings &&
      !state.showAccountDrawer &&
      !isUserTyping()
    ) {
      render();
    }

    state.consolePollTimer = window.setTimeout(() => {
      void pollConsoleJob(jobId);
    }, 600);
  } catch (err: any) {
    state.consolePollErrorStreak += 1;
    if (state.consolePollErrorStreak < 3 && state.consoleJobId === jobId) {
      state.consolePollTimer = window.setTimeout(() => {
        void pollConsoleJob(jobId);
      }, 1200);
      return;
    }
    stopConsolePolling();
    state.consoleRunning = false;
    state.consoleInterrupting = false;
    state.consoleJobStatus = "error";
    state.lastExecError = `${t("轮询执行状态失败", "Execution poll error")}: ${err?.message || err}`;
    showToast(state.lastExecError, "error");
    render();
  }
}

async function handleRunConsoleCode() {
  if (state.consoleRunning) return;
  const textarea = document.getElementById(
    "console-code-input"
  ) as HTMLTextAreaElement | null;
  const targetSel = document.getElementById(
    "console-target-select"
  ) as HTMLSelectElement | null;
  if (textarea) state.consoleCode = textarea.value;
  if (targetSel) state.consoleTarget = targetSel.value;

  const trimmed = state.consoleCode.trim();
  if (!trimmed) {
    showToast(t("请先输入 Python 代码或 !shell 命令", "Enter Python code or !shell command first"), "error");
    return;
  }

  let sessionArg = "";
  let accelArg = "";
  if (state.consoleTarget.startsWith("session:")) {
    sessionArg = state.consoleTarget.slice("session:".length);
  } else if (state.consoleTarget.startsWith("auto:")) {
    accelArg = state.consoleTarget.slice("auto:".length);
  }

  stopConsolePolling();
  state.consoleRunning = true;
  state.consoleInterrupting = false;
  state.consolePollErrorStreak = 0;
  state.consoleJobStatus = "starting";
  state.consoleJobElapsed = 0;
  state.lastExecError = null;
  state.lastExecResult = null;
  state.consolePinBottom = true;
  state.consoleScrollTop = null;
  render();

  try {
    const res = await app.callServerTool({
      name: "app_console_job",
      arguments: {
        action: "start",
        code: trimmed,
        session: sessionArg,
        accelerator: accelArg,
        auto_create: true,
      },
    });
    const sc: any = res.structuredContent;
    if (res.isError || !sc?.job_id) {
      state.consoleRunning = false;
      state.consoleJobStatus = "error";
      state.lastExecError = sc?.error || t("启动执行失败", "Failed to start execution");
      showToast(state.lastExecError, "error");
      render();
      return;
    }
    state.consoleJobId = sc.job_id;
    state.consoleJobStatus = sc.status || "starting";
    if (sc.execution) {
      state.lastExecResult = sc.execution as ExecResult;
    }
    render();
    state.consolePollTimer = window.setTimeout(() => {
      void pollConsoleJob(sc.job_id);
    }, 350);
  } catch (err: any) {
    state.consoleRunning = false;
    state.consoleJobStatus = "error";
    state.lastExecError = `${t("执行失败", "Execution error")}: ${err?.message || err}`;
    showToast(state.lastExecError, "error");
    render();
  }
}

async function handleInterruptConsole() {
  if (!state.consoleRunning || !state.consoleJobId || state.consoleInterrupting) return;
  state.consoleInterrupting = true;
  render();
  try {
    const res = await app.callServerTool({
      name: "app_console_job",
      arguments: { action: "interrupt", job_id: state.consoleJobId },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      state.consoleInterrupting = false;
      showToast(sc?.error || t("中断请求发送失败", "Failed to send interrupt"), "error");
      render();
    } else {
      showToast(t("已发送中断信号 (KeyboardInterrupt)，等待内核响应…", "KeyboardInterrupt sent, waiting for kernel..."), "info");
    }
  } catch (err: any) {
    state.consoleInterrupting = false;
    showToast(`${t("中断失败", "Interrupt error")}: ${err?.message || err}`, "error");
    render();
  }
}

function arrayBufferToBase64(buffer: ArrayBuffer): string {
  const bytes = new Uint8Array(buffer);
  const chunkSize = 0x8000;
  const parts: string[] = [];
  for (let i = 0; i < bytes.length; i += chunkSize) {
    parts.push(String.fromCharCode(...bytes.subarray(i, i + chunkSize)));
  }
  return btoa(parts.join(""));
}

async function handleUploadPickedFile(file: File) {
  if (state.filesUploading) return;
  const targetSession = state.filesSession || getActiveFileSession();
  if (!targetSession) {
    showToast(t("当前没有运行中的云端服务器", "No active cloud runtime"), "error");
    return;
  }
  if (file.size > 20 * 1024 * 1024) {
    showToast(t("文件超过 20 MB，请点击「大文件/rsync」按本机路径上传", "File exceeds 20 MB; use Large / rsync path upload instead"), "error");
    state.filesShowPathUpload = true;
    render();
    return;
  }

  state.filesUploading = true;
  render();
  try {
    const buf = await file.arrayBuffer();
    const b64 = arrayBufferToBase64(buf);
    const res = await app.callServerTool({
      name: "app_upload_file",
      arguments: {
        filename: file.name,
        content_base64: b64,
        remote_dir: state.filesPath || "/content",
        session: targetSession,
      },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("上传文件失败", "Upload failed"), "error");
    } else {
      showToast(`${t("已上传至", "Uploaded to")} ${sc?.remote_path || file.name}`, "success");
      state.filesUploading = false;
      await handleLoadFiles(state.filesPath || "/content", targetSession);
      return;
    }
  } catch (err: any) {
    showToast(`${t("上传文件失败", "Upload error")}: ${err?.message || err}`, "error");
  } finally {
    state.filesUploading = false;
    render();
  }
}

async function handleUploadLocalPath() {
  if (state.filesUploading) return;
  const targetSession = state.filesSession || getActiveFileSession();
  const localPath = state.filesLocalUploadDraft.trim();
  if (!targetSession) {
    showToast(t("当前没有运行中的云端服务器", "No active cloud runtime"), "error");
    return;
  }
  if (!localPath) {
    showToast(t("请先输入本机文件或文件夹路径", "Enter a local file or directory path first"), "error");
    return;
  }
  const baseName = localPath.replace(/[\\/]+$/, "").split(/[\\/]/).pop() || "upload";
  const curDir = (state.filesPath || "/content").replace(/\/+$/, "");
  const remoteTarget = `${curDir}/${baseName}`;

  state.filesUploading = true;
  render();
  try {
    const leaseAuth = resolveDashboardLeaseAuth(targetSession);
    const res = await app.callServerTool({
      name: "colab_files",
      arguments: {
        action: "upload",
        local_path: localPath,
        remote_path: remoteTarget,
        session: targetSession,
        ...leaseAuth,
      },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("上传失败", "Upload failed"), "error");
    } else {
      state.filesLocalUploadDraft = "";
      showToast(`${t("已上传至", "Uploaded to")} ${sc?.remote_path || remoteTarget}`, "success");
      state.filesUploading = false;
      await handleLoadFiles(state.filesPath || "/content", targetSession);
      return;
    }
  } catch (err: any) {
    showToast(`${t("上传失败", "Upload error")}: ${err?.message || err}`, "error");
  } finally {
    state.filesUploading = false;
    render();
  }
}

async function handleDownloadRemoteFile(remotePath: string) {
  if (state.filesDownloadingPath) return;
  const targetSession = state.filesSession || getActiveFileSession();
  if (!targetSession) return;
  state.filesDownloadingPath = remotePath;
  render();
  try {
    const res = await app.callServerTool({
      name: "colab_files",
      arguments: {
        action: "download",
        remote_path: remotePath,
        local_path: state.filesDownloadDirDraft.trim(),
        session: targetSession,
      },
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("下载云端文件失败", "Download failed"), "error");
    } else {
      state.filesLastDownloaded = sc?.local_path || null;
      const trTag = sc?.transport === "rsync" ? " (SSH rsync)" : "";
      showToast(`${t("已下载到", "Downloaded to")} ${sc?.local_path || "Downloads"}${trTag}`, "success");
    }
  } catch (err: any) {
    showToast(`${t("下载失败", "Download error")}: ${err?.message || err}`, "error");
  } finally {
    state.filesDownloadingPath = null;
    render();
  }
}

async function handleSaveBillingDay(dayValue: number, monthlyGrant = 0) {
  if (state.savingBillingDay) return;
  state.savingBillingDay = true;
  render();
  try {
    const args: Record<string, unknown> = { action: "set_billing", day_of_month: dayValue };
    if (monthlyGrant > 0) args.monthly_grant_units = monthlyGrant;
    const res = await app.callServerTool({
      name: "colab_status",
      arguments: args,
    });
    const sc: any = res.structuredContent;
    if (res.isError || sc?.ok === false) {
      showToast(sc?.error || t("保存发放日失败", "Failed to save billing day"), "error");
    } else {
      state.showBillingEditor = false;
      applySnapshotFromResult(res);
    }
  } catch (err: any) {
    showToast(`${t("保存发放日失败", "Save billing day error")}: ${err?.message || err}`, "error");
  } finally {
    state.savingBillingDay = false;
    render();
  }
}

async function refreshPricingNow() {
  if (state.isRefreshingPricing) return;
  state.isRefreshingPricing = true;
  render();
  try {
    const res = await app.callServerTool({
      name: "colab_status",
      arguments: { action: "overview", refresh_pricing: true },
    });
    if (res.isError) {
      showToast(t("刷新机型与费率失败，请稍后重试", "Failed to sync pricing rates"), "error");
    } else {
      applySnapshotFromResult(res, false);
    }
  } catch (err: any) {
    showToast(`${t("刷新机型与费率失败", "Pricing sync error")}: ${err?.message || err}`, "error");
  } finally {
    state.isRefreshingPricing = false;
    render();
  }
}

function render() {
  const root = document.getElementById("app");
  if (!root) return;

  // H-19: Save xterm focus & scrollTop before replacing root.innerHTML
  const xtermMountBefore = document.getElementById("xterm-mount");
  const activeElBefore = document.activeElement;
  const xtermWasFocused = Boolean(
    xtermMountBefore && activeElBefore && xtermMountBefore.contains(activeElBefore)
  );
  const prevXtermViewport = xtermMountBefore?.querySelector(".xterm-viewport") as HTMLElement | null;
  const prevXtermScrollTop = prevXtermViewport ? prevXtermViewport.scrollTop : null;

  // Preserve console output scroll state across full re-renders
  const prevPre = document.getElementById("console-live-pre");
  const prevPreScrollTop = prevPre ? prevPre.scrollTop : state.consoleScrollTop;
  if (prevPre && !state.consolePinBottom) {
    state.consoleScrollTop = prevPre.scrollTop;
  }

  // Preserve sniper log box scroll position across full re-renders
  const prevSniperLogBox = root.querySelector(".sniper-log-box") as HTMLElement | null;
  const prevSniperLogScrollTop = prevSniperLogBox ? prevSniperLogBox.scrollTop : null;
  const prevSniperLogIsArchive = Boolean(
    prevSniperLogBox?.classList.contains("sniper-log-box-archive")
  );

  const snap = state.currentSnapshot;
  const auth = Boolean(snap?.cloud.authenticated);
  const rate = snap?.cloud.usage?.rate_hourly ?? 0;
  const activeCount = snap?.cloud.assignments.length ?? 0;
  const hasVisibleUpdate = Boolean(
    snap?.update?.has_update && !snap?.update?.dismissed
  );

  let headerStatusHtml = `<span class="pill pill-muted">${escapeHtml(t("连接中...", "Connecting..."))}</span>`;
  if (snap) {
    if (!auth) {
      headerStatusHtml = `<span class="pill pill-warn">${escapeHtml(t("未授权", "Signed Out"))}</span>`;
    } else if (rate > 0 || activeCount > 0) {
      headerStatusHtml = `<span class="pill pill-warn"><span class="pulse-dot pulse-warn"></span>${activeCount} ${escapeHtml(t("台运行", "active"))} · ${rate.toFixed(2)}/hr</span>`;
    } else {
      headerStatusHtml = `<span class="pill pill-ok"><span class="pulse-dot pulse-ok"></span>${escapeHtml(t("直连就绪", "Ready"))}</span>`;
    }
  }

  const archiveCount =
    snap?.ledger?.archive_total ?? snap?.ledger?.recent_sessions?.length ?? 0;

  const tabsHtml =
    auth && !state.showSettings
      ? `
      <nav class="tab-bar" role="tablist">
        <button
          id="tab-overview"
          role="tab"
          aria-selected="${state.activeTab === "overview"}"
          class="tab-btn ${state.activeTab === "overview" ? "tab-active" : ""}"
        >
          ${ICONS.server}
          <span>${escapeHtml(t("监控与实例", "Overview"))}</span>
          ${activeCount > 0 ? `<span class="tab-badge">${activeCount}</span>` : ""}
        </button>
        <button
          id="tab-sniper"
          role="tab"
          aria-selected="${state.activeTab === "sniper"}"
          class="tab-btn ${state.activeTab === "sniper" ? "tab-active" : ""}"
        >
          ${ICONS.chip}
          <span>${escapeHtml(t("排队抢卡", "GPU Sniper"))}</span>
          ${
            snap?.sniper?.running || snap?.web_sniper?.watching || snap?.web_sniper?.paused_human
              ? `<span class="pulse-dot pulse-warn"></span>`
              : ""
          }
        </button>
        <button
          id="tab-console"
          role="tab"
          aria-selected="${state.activeTab === "console"}"
          class="tab-btn ${state.activeTab === "console" ? "tab-active" : ""}"
        >
          ${ICONS.terminal}
          <span>${escapeHtml(t("控制台与终端", "Console & SSH"))}</span>
          ${state.consoleRunning || state.terminalConnected ? `<span class="pulse-dot pulse-warn"></span>` : ""}
        </button>
        <button
          id="tab-history"
          role="tab"
          aria-selected="${state.activeTab === "history"}"
          class="tab-btn ${state.activeTab === "history" ? "tab-active" : ""}"
        >
          ${ICONS.history}
          <span>${escapeHtml(t("使用记录与账单", "Usage & Billing"))}</span>
          ${archiveCount > 0 ? `<span class="tab-badge tab-badge-muted">${archiveCount}</span>` : ""}
        </button>
      </nav>
    `
      : "";

  let bodyHtml = `
    <div class="skeleton-shell" aria-busy="true" aria-label="${escapeHtml(t("正在加载 ColabHub...", "Loading ColabHub..."))}">
      <div class="skeleton-kpi-grid">
        <div class="card skeleton-kpi"><div class="skeleton-line skeleton-w-40"></div><div class="skeleton-line skeleton-lg skeleton-w-70"></div><div class="skeleton-line skeleton-w-55"></div></div>
        <div class="card skeleton-kpi"><div class="skeleton-line skeleton-w-40"></div><div class="skeleton-line skeleton-lg skeleton-w-55"></div><div class="skeleton-line skeleton-w-65"></div></div>
        <div class="card skeleton-kpi"><div class="skeleton-line skeleton-w-40"></div><div class="skeleton-line skeleton-lg skeleton-w-50"></div><div class="skeleton-line skeleton-w-60"></div></div>
      </div>
      <div class="card skeleton-block">
        <div class="skeleton-line skeleton-w-30"></div>
        <div class="skeleton-card-grid">
          <div class="skeleton-mini-card"></div>
          <div class="skeleton-mini-card"></div>
          <div class="skeleton-mini-card"></div>
        </div>
      </div>
    </div>`;
  if (snap) {
    if (state.showSettings) {
      bodyHtml = renderSettingsPanel(snap);
    } else if (!auth) {
      bodyHtml = renderOnboarding(snap);
    } else if (state.activeTab === "sniper") {
      bodyHtml = renderSniperTab(snap);
    } else if (state.activeTab === "console") {
      bodyHtml = renderConsoleTab(snap);
    } else if (state.activeTab === "history") {
      bodyHtml = renderHistoryTab(snap);
    } else {
      bodyHtml = renderOverviewTab(snap);
    }
  }

  const isSyncingLive = Boolean(snap?.syncing || state.isRefreshing);

  root.innerHTML = `
    <div class="shell">
      <header class="topbar">
        <div class="brand">
          ${ICONS.logo}
          <div>
            <div class="brand-row">
              <span class="brand-title">ColabHub</span>
              ${headerStatusHtml}
            </div>
            <div class="brand-sub">
              ${escapeHtml(t("同步于", "Synced"))} <span id="sync-time-label">${formatLocalTime(snap?.updated_at)}</span>
              ${isSyncingLive && snap ? `<span class="sync-badge">${escapeHtml(t("同步中...", "Syncing..."))}</span>` : ""}
            </div>
          </div>
        </div>
        <div class="controls">
          ${renderAccountTrigger(snap)}
          <button id="btn-toggle-locale" class="btn btn-secondary btn-sm locale-btn" title="${escapeHtml(t("切换界面语言 (中文 / EN)", "Switch UI Language (EN / 中文)"))}">
            ${state.uiLocale === "en" ? "中文" : "EN"}
          </button>
          <button id="btn-refresh" class="btn btn-secondary btn-sm ${isSyncingLive ? "is-spinning" : ""}" ${state.isRefreshing ? "disabled" : ""} title="${escapeHtml(t("立即刷新", "Refresh now"))}">
            ${ICONS.refresh}
          </button>
          <button id="btn-settings" class="btn btn-secondary btn-sm btn-icon-rel ${state.showSettings ? "btn-settings-active" : ""}" title="${escapeHtml(t("插件设置与更新检查", "Settings & updates"))}">
            ${ICONS.gear}
            ${hasVisibleUpdate ? `<span class="update-dot" aria-label="${escapeHtml(t("有新版本", "Update available"))}"></span>` : ""}
          </button>
        </div>
      </header>

      ${renderAccountDrawer(snap)}

      ${tabsHtml}

      <div id="global-pending-shutdowns">${renderPendingShutdownsBanner(snap)}</div>

      ${renderOtherAccountsBurnBanner(snap)}

      ${
        snap?.update?.needs_restart
          ? `<div class="alert-banner alert-warn restart-banner">
              <div class="alert-banner-text">
                ${ICONS.alert}
                <span>${t(
                  `<strong>插件已更新至 v${escapeHtml(snap.update.disk_version || snap.update.current_version)}</strong>（当前运行 v${escapeHtml(snap.update.running_version || "")}）：直接重启 Antigravity，或在「自定义」管理中<strong>禁用再重新启用</strong>该插件即可生效。`,
                  `<strong>Plugin updated to v${escapeHtml(snap.update.disk_version || snap.update.current_version)}</strong> (running v${escapeHtml(snap.update.running_version || "")}): restart Antigravity or toggle the plugin off and back on to apply.`
                )}</span>
              </div>
            </div>`
          : ""
      }

      ${
        state.toastMessage
          ? `<div class="toast toast-${state.toastType}">${escapeHtml(state.toastMessage)}</div>`
          : ""
      }

      ${bodyHtml}
    </div>
    ${renderUpdatePopup(snap)}
  `;

  // H-19: Programmatically sync inline editor textarea value so leading \n is never stripped by HTML5 parser
  const editorTa = document.getElementById("file-editor-textarea") as HTMLTextAreaElement | null;
  if (editorTa && editorTa.value !== state.editorContent) {
    editorTa.value = state.editorContent;
  }

  bindEvents();
  attachXtermToDom();

  // H-19: Restore xterm scrollTop & focus after DOM re-attach
  if (state.showTerminal && state.activeTab === "console" && !state.showSettings) {
    if (prevXtermScrollTop !== null) {
      const nextViewport = document.querySelector("#xterm-mount .xterm-viewport") as HTMLElement | null;
      if (nextViewport) {
        nextViewport.scrollTop = prevXtermScrollTop;
      }
    }
    if (xtermWasFocused && xtermInstance) {
      xtermInstance.focus();
    }
  }

  const nextPre = document.getElementById("console-live-pre");
  if (nextPre) {
    if (state.consolePinBottom) {
      nextPre.scrollTop = nextPre.scrollHeight;
      state.consoleScrollTop = nextPre.scrollTop;
    } else if (prevPreScrollTop !== null) {
      nextPre.scrollTop = prevPreScrollTop;
    }
  }

  if (prevSniperLogScrollTop !== null) {
    const nextSniperLogBox = root.querySelector(".sniper-log-box") as HTMLElement | null;
    const nextSniperLogIsArchive = Boolean(
      nextSniperLogBox?.classList.contains("sniper-log-box-archive")
    );
    if (nextSniperLogBox && prevSniperLogIsArchive === nextSniperLogIsArchive) {
      nextSniperLogBox.scrollTop = prevSniperLogScrollTop;
    }
  }
}

function bindEvents() {
  const root = document.getElementById("app");
  if (!root) return;

  document.getElementById("btn-toggle-locale")?.addEventListener("click", () => {
    void handleToggleLocale();
  });
  document.getElementById("btn-pubapi-init")?.addEventListener("click", () => {
    void handlePublicApiAction("init_quota_project");
  });
  document.getElementById("btn-pubapi-specs")?.addEventListener("click", () => {
    void handlePublicApiAction("check_specs");
  });
  document.getElementById("btn-open-gcp-tos")?.addEventListener("click", () => {
    if (state.publicApiTosUrl) void openExternalLink(state.publicApiTosUrl, "gcp_tos");
  });
  // M-20: Immediately persist API backend selection via colab_public_api(action="set_backend")
  document.getElementById("set-api-backend")?.addEventListener("change", (e) => {
    const v = (e.target as HTMLSelectElement).value;
    if (v === "auto" || v === "public" || v === "tunnel") {
      state.settingsApiBackendDraft = v;
      void handlePublicApiAction("set_backend");
    }
  });
  document.getElementById("set-quiet-enabled")?.addEventListener("change", (e) => {
    state.settingsQuietEnabledDraft = (e.target as HTMLInputElement).checked;
  });
  document.getElementById("set-quiet-start")?.addEventListener("input", (e) => {
    state.settingsQuietStartDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("set-quiet-end")?.addEventListener("input", (e) => {
    state.settingsQuietEndDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("set-hot-pool")?.addEventListener("change", (e) => {
    state.settingsHotPoolDraft = (e.target as HTMLInputElement).checked;
  });
  document.getElementById("set-rsync-mb")?.addEventListener("input", (e) => {
    state.settingsRsyncThresholdDraft = Number((e.target as HTMLInputElement).value || 16);
  });

  // 60s Pre-Shutdown Cancel Buffer (H-20)
  bindPendingShutdownEvents(root);

  // Multi-Agent GPU Leases
  root.querySelectorAll<HTMLButtonElement>("[data-lease-acquire]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const ep = btn.dataset.leaseAcquire;
      const sess = btn.dataset.leaseSession || ep || "";
      if (ep) void handleGpuLeaseAction("acquire", ep, sess);
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-lease-release]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const ep = btn.dataset.leaseRelease;
      if (ep) void handleGpuLeaseAction("release", ep);
    });
  });

  // Embedded xterm.js SSH Terminal (C-12, C-13, H-19)
  root.querySelectorAll<HTMLButtonElement>("[data-open-terminal]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.dataset.openTerminal;
      if (key) {
        state.consoleTarget = `session:${key}`;
        state.activeTab = "console";
        void handleOpenTerminal(key);
      }
    });
  });
  document.getElementById("btn-term-open")?.addEventListener("click", () => {
    void handleOpenTerminal();
  });
  document.getElementById("btn-term-close")?.addEventListener("click", () => {
    void handleCloseTerminal();
  });
  document.getElementById("btn-term-clear")?.addEventListener("click", () => {
    xtermInstance?.clear();
    xtermInstance?.focus();
  });
  document.getElementById("btn-term-ctrlc")?.addEventListener("click", () => {
    enqueueTerminalWrite("\x03", true);
    xtermInstance?.focus();
  });

  // Inline Remote Text File Viewer / Editor (H-19)
  root.querySelectorAll<HTMLButtonElement>("[data-edit-file]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const rp = btn.dataset.editFile;
      if (rp) void handleOpenFileEditor(rp);
    });
  });
  document.getElementById("file-editor-textarea")?.addEventListener("input", (e) => {
    state.editorContent = (e.target as HTMLTextAreaElement).value;
    const dirtyBadge = document.getElementById("editor-dirty-badge");
    if (dirtyBadge) {
      dirtyBadge.hidden = state.editorContent === state.editorOriginalContent;
    }
  });
  document.getElementById("btn-editor-reload")?.addEventListener("click", () => {
    if (state.editorPath) void handleOpenFileEditor(state.editorPath);
  });
  document.getElementById("btn-editor-save")?.addEventListener("click", () => {
    void handleSaveFileEditor(false);
  });
  document.getElementById("btn-editor-force-save")?.addEventListener("click", () => {
    void handleSaveFileEditor(true);
  });
  document.getElementById("btn-editor-close")?.addEventListener("click", () => {
    requestEditorDiscardOrRun(
      t(
        `文件 ${state.editorPath || ""} 有未保存修改，确认放弃并关闭？`,
        `Unsaved changes in ${state.editorPath || ""}. Discard edits and close?`
      ),
      () => {
        clearEditorState();
        render();
      }
    );
  });
  document.getElementById("btn-editor-discard-confirm")?.addEventListener("click", () => {
    const fn = pendingEditorDiscardAction;
    state.editorDiscardPrompt = null;
    pendingEditorDiscardAction = null;
    if (fn) fn();
    else render();
  });
  document.getElementById("btn-editor-discard-cancel")?.addEventListener("click", () => {
    state.editorDiscardPrompt = null;
    pendingEditorDiscardAction = null;
    render();
  });

  document.getElementById("btn-account-switcher")?.addEventListener("click", () => {
    state.showAccountDrawer = !state.showAccountDrawer;
    if (!state.showAccountDrawer) {
      state.showAddAccountForm = false;
      state.renamingAccountId = null;
      state.confirmingRemoveAccountId = null;
    }
    render();
  });
  document.getElementById("btn-close-account-drawer")?.addEventListener("click", () => {
    state.showAccountDrawer = false;
    state.showAddAccountForm = false;
    state.renamingAccountId = null;
    state.confirmingRemoveAccountId = null;
    render();
  });
  document.getElementById("btn-open-add-account")?.addEventListener("click", () => {
    state.showAddAccountForm = true;
    state.authUrl = null;
    state.authError = null;
    state.addAccountLabelDraft = "";
    state.addAccountCodeDraft = "";
    render();
  });
  document.getElementById("btn-cancel-add-account")?.addEventListener("click", () => {
    state.showAddAccountForm = false;
    state.authUrl = null;
    state.authError = null;
    state.addAccountCodeDraft = "";
    render();
  });
  document.getElementById("add-account-label-input")?.addEventListener("input", (e) => {
    state.addAccountLabelDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("add-auth-code-input")?.addEventListener("input", (e) => {
    state.addAccountCodeDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("btn-add-begin-auth")?.addEventListener("click", () => {
    void handleBeginAuth(true);
  });
  document.getElementById("btn-add-reopen-auth")?.addEventListener("click", () => {
    if (state.authUrl) void openExternalLink(state.authUrl, "auth_url");
  });
  document.getElementById("btn-add-complete-auth")?.addEventListener("click", () => {
    void handleCompleteAuth(true);
  });
  document.getElementById("add-auth-code-input")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") void handleCompleteAuth(true);
  });
  root.querySelectorAll<HTMLButtonElement>("[data-switch-account]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.switchAccount;
      if (target) void handleSwitchAccount(target);
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-start-rename]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.startRename;
      if (target) {
        state.renamingAccountId = target;
        state.renameAccountDraft = btn.dataset.currentLabel || "";
        state.confirmingRemoveAccountId = null;
        render();
        document.getElementById("rename-account-input")?.focus();
      }
    });
  });
  document.getElementById("rename-account-input")?.addEventListener("input", (e) => {
    state.renameAccountDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("rename-account-input")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && state.renamingAccountId) {
      void handleRenameAccount(state.renamingAccountId);
    }
  });
  root.querySelectorAll<HTMLButtonElement>("[data-save-rename]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.saveRename;
      if (target) void handleRenameAccount(target);
    });
  });
  document.getElementById("btn-cancel-rename-account")?.addEventListener("click", () => {
    state.renamingAccountId = null;
    state.renameAccountDraft = "";
    render();
  });
  root.querySelectorAll<HTMLButtonElement>("[data-ask-remove-account]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.confirmingRemoveAccountId = btn.dataset.askRemoveAccount || null;
      state.renamingAccountId = null;
      render();
    });
  });
  document.getElementById("btn-cancel-remove-account")?.addEventListener("click", () => {
    state.confirmingRemoveAccountId = null;
    render();
  });
  root.querySelectorAll<HTMLButtonElement>("[data-confirm-remove-account]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.confirmRemoveAccount;
      if (target) void handleSignOut(target);
    });
  });

  // Zero-browser DriveFS OAuth & shared-drive defaults inside Account Drawer
  document.getElementById("btn-open-drive-auth")?.addEventListener("click", () => {
    state.showDriveAuthForm = true;
    state.driveAuthUrl = null;
    state.driveAuthCodeDraft = "";
    state.driveAuthLabelDraft = "";
    state.driveAuthError = null;
    render();
  });
  document.getElementById("btn-cancel-drive-auth")?.addEventListener("click", () => {
    state.showDriveAuthForm = false;
    state.driveAuthUrl = null;
    state.driveAuthCodeDraft = "";
    state.driveAuthError = null;
    render();
  });
  document.getElementById("drive-auth-label-input")?.addEventListener("input", (e) => {
    state.driveAuthLabelDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("drive-auth-code-input")?.addEventListener("input", (e) => {
    state.driveAuthCodeDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("drive-auth-code-input")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") void handleCompleteDriveAuth();
  });
  document.getElementById("btn-drive-begin-auth")?.addEventListener("click", () => {
    void handleBeginDriveAuth();
  });
  document.getElementById("btn-drive-reopen-auth")?.addEventListener("click", () => {
    if (state.driveAuthUrl) void openExternalLink(state.driveAuthUrl, "drive_auth_url");
  });
  root.querySelectorAll<HTMLButtonElement>("[data-copy-drive-auth-url]").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (state.driveAuthUrl) void copyText(state.driveAuthUrl, "drive_auth_url");
    });
  });
  document.getElementById("btn-drive-complete-auth")?.addEventListener("click", () => {
    void handleCompleteDriveAuth();
  });
  root.querySelectorAll<HTMLButtonElement>("[data-remove-drive-account]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.removeDriveAccount;
      if (target) void handleRemoveDriveAccount(target);
    });
  });
  document.getElementById("drive-default-account-select")?.addEventListener("change", (e) => {
    const val = (e.target as HTMLSelectElement).value;
    void handleSaveDriveDefaults({ default_drive_account: val });
  });
  document.getElementById("drive-default-readonly-check")?.addEventListener("change", (e) => {
    const checked = (e.target as HTMLInputElement).checked;
    void handleSaveDriveDefaults({ default_drive_readonly: checked });
  });

  document.getElementById("btn-refresh")?.addEventListener("click", () => {
    void refreshNow(false);
  });
  document.getElementById("btn-settings")?.addEventListener("click", () => {
    if (state.showSettings) {
      closeSettingsDrawer();
    } else {
      openSettingsDrawer();
    }
  });
  document.getElementById("btn-close-settings")?.addEventListener("click", () => {
    closeSettingsDrawer();
  });
  document.getElementById("btn-cancel-settings")?.addEventListener("click", () => {
    closeSettingsDrawer();
  });
  document.getElementById("btn-save-settings")?.addEventListener("click", () => {
    void handleSaveSettings();
  });
  document.getElementById("btn-reset-observed")?.addEventListener("click", () => {
    void handleSaveSettings({ resetObserved: true });
  });
  document.getElementById("btn-clear-history-settings")?.addEventListener("click", () => {
    void handleSaveSettings({ clearHistory: true });
  });
  document.getElementById("btn-alert-settings")?.addEventListener("click", () => {
    openSettingsDrawer();
  });
  document.getElementById("btn-history-settings")?.addEventListener("click", () => {
    openSettingsDrawer();
  });
  document.getElementById("btn-check-update")?.addEventListener("click", () => {
    void handleCheckUpdate();
  });
  document.getElementById("btn-install-update")?.addEventListener("click", () => {
    void handleInstallUpdate();
  });
  document.getElementById("btn-popup-install")?.addEventListener("click", () => {
    void handleInstallUpdate();
  });
  document.getElementById("set-keepalive-check")?.addEventListener("change", (e) => {
    state.settingsKeepAliveDraft = (e.target as HTMLInputElement).checked;
  });
  document.getElementById("btn-settings-ping-keepalive")?.addEventListener("click", () => {
    void handleKeepAlive(null, true);
  });
  document.getElementById("btn-toggle-keepalive")?.addEventListener("click", () => {
    const cur = Boolean(state.currentSnapshot?.keepalive?.enabled ?? true);
    void handleKeepAlive(!cur, !cur);
  });
  document.getElementById("btn-ping-keepalive")?.addEventListener("click", () => {
    void handleKeepAlive(null, true);
  });
  document.getElementById("btn-strip-proxy")?.addEventListener("click", () => {
    openSettingsDrawer();
  });
  document.getElementById("btn-goto-sniper")?.addEventListener("click", () => {
    setActiveTab("sniper");
  });
  document.getElementById("btn-sniper-goto-overview")?.addEventListener("click", () => {
    setActiveTab("overview");
  });
  document.getElementById("tab-sniper")?.addEventListener("click", () => {
    setActiveTab("sniper");
  });
  root.querySelectorAll<HTMLButtonElement>("[data-sniper-hw]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const hw = btn.dataset.sniperHw;
      if (hw) {
        state.sniperHwDraft = hw;
        const ref = getHardwareRef(state.currentSnapshot, hw);
        if (!ref.supports_high_mem) state.sniperHighMemDraft = false;
        render();
      }
    });
  });
  document.getElementById("sniper-account-select")?.addEventListener("change", (e) => {
    state.sniperAccountDraft = (e.target as HTMLSelectElement).value;
  });
  document.getElementById("sniper-interval-input")?.addEventListener("input", (e) => {
    state.sniperIntervalDraft = Number((e.target as HTMLInputElement).value);
  });
  root.querySelectorAll<HTMLButtonElement>("[data-sniper-iv]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const val = Number(btn.dataset.sniperIv || 30);
      state.sniperIntervalDraft = val;
      const inp = document.getElementById("sniper-interval-input") as HTMLInputElement | null;
      if (inp) inp.value = String(val);
    });
  });
  document.getElementById("sniper-hm-check")?.addEventListener("change", (e) => {
    state.sniperHighMemDraft = (e.target as HTMLInputElement).checked;
    render();
  });
  document.getElementById("sniper-min-vram-select")?.addEventListener("change", (e) => {
    state.sniperMinVramDraft = Number((e.target as HTMLSelectElement).value || 0);
  });
  document.getElementById("sniper-fallback-input")?.addEventListener("input", (e) => {
    state.sniperFallbackDraft = (e.target as HTMLInputElement).value;
  });
  root.querySelectorAll<HTMLButtonElement>("[data-sniper-fb]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const val = btn.dataset.sniperFb || "";
      state.sniperFallbackDraft = val;
      const inp = document.getElementById("sniper-fallback-input") as HTMLInputElement | null;
      if (inp) inp.value = val;
    });
  });
  document.getElementById("sniper-start-at-input")?.addEventListener("input", (e) => {
    state.sniperStartAtDraft = (e.target as HTMLInputElement).value;
  });
  root.querySelectorAll<HTMLButtonElement>("[data-sniper-start]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.sniperStartAtDraft = btn.dataset.sniperStart || "";
      render();
    });
  });
  document.getElementById("sniper-off-peak-select")?.addEventListener("change", (e) => {
    const val = (e.target as HTMLSelectElement).value;
    state.sniperOffPeakModeDraft =
      val === "adaptive" || val === "offpeak_only" ? val : "off";
    render();
  });
  document.getElementById("btn-offpeak-quick-adaptive")?.addEventListener("click", () => {
    state.sniperOffPeakModeDraft = "adaptive";
    showToast(t("已切换为「智能错峰变频」策略，点击开始即可生效", "Switched to Adaptive Off-Peak strategy"), "info");
    render();
  });
  document.getElementById("btn-offpeak-quick-prime")?.addEventListener("click", (e) => {
    const hhmm = (e.currentTarget as HTMLButtonElement).dataset.primeHhmm || "07:00";
    state.sniperStartAtDraft = hhmm;
    state.sniperOffPeakModeDraft = "adaptive";
    showToast(
      t(`已设为预约黄金窗 ${hhmm} + 智能错峰变频，点击开始即可挂机等待`, `Preset scheduled for prime window ${hhmm} + Adaptive Off-Peak`),
      "info"
    );
    render();
  });
  document.getElementById("sniper-init-script-input")?.addEventListener("input", (e) => {
    state.sniperInitScriptDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("sniper-init-auto-stop")?.addEventListener("change", (e) => {
    state.sniperInitAutoStopDraft = (e.target as HTMLInputElement).checked;
  });
  document.getElementById("sniper-auto-mount-drive")?.addEventListener("change", (e) => {
    state.sniperAutoMountDriveDraft = (e.target as HTMLInputElement).checked;
    render();
  });
  document.getElementById("sniper-drive-readonly")?.addEventListener("change", (e) => {
    state.sniperDriveReadOnlyDraft = (e.target as HTMLInputElement).checked;
    render();
  });
  document.getElementById("sniper-drive-account-select")?.addEventListener("change", (e) => {
    state.sniperDriveAccountDraft = (e.target as HTMLSelectElement).value;
  });
  document.getElementById("btn-sniper-start")?.addEventListener("click", () => {
    void handleStartSniper();
  });
  document.getElementById("btn-sniper-stop")?.addEventListener("click", () => {
    void handleStopSniper();
  });

  // Full per-chip sniper log archive handlers
  document.getElementById("btn-sniper-log-tab-live")?.addEventListener("click", () => {
    state.sniperLogTab = "live";
    render();
  });
  document.getElementById("btn-sniper-log-tab-archive")?.addEventListener("click", () => {
    state.sniperLogTab = "archive";
    void loadSniperArchiveLogs(false, 200);
  });
  document.getElementById("btn-sniper-open-archive")?.addEventListener("click", () => {
    state.sniperLogTab = "archive";
    void loadSniperArchiveLogs(false, 200);
  });
  root.querySelectorAll<HTMLButtonElement>("[data-archive-hw]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.sniperArchiveHw = btn.dataset.archiveHw || "";
      state.sniperLogTab = "archive";
      void loadSniperArchiveLogs(false, 200);
    });
  });
  document.getElementById("sniper-archive-hw-select")?.addEventListener("change", (e) => {
    state.sniperArchiveHw = (e.target as HTMLSelectElement).value || "";
    state.sniperLogTab = "archive";
    void loadSniperArchiveLogs(false, 200);
  });
  document.getElementById("sniper-archive-mode-select")?.addEventListener("change", (e) => {
    const val = (e.target as HTMLSelectElement).value;
    state.sniperArchiveMode = val === "poll" || val === "web" ? val : "all";
    void loadSniperArchiveLogs(false, 200);
  });
  document.getElementById("sniper-archive-level-select")?.addEventListener("change", (e) => {
    const val = (e.target as HTMLSelectElement).value;
    state.sniperArchiveLevel =
      val === "info" || val === "warn" || val === "success" ? val : "all";
    void loadSniperArchiveLogs(false, 200);
  });
  document.getElementById("sniper-archive-search-input")?.addEventListener("input", (e) => {
    state.sniperArchiveSearch = (e.target as HTMLInputElement).value;
  });
  document.getElementById("sniper-archive-search-input")?.addEventListener("keydown", (e) => {
    if ((e as KeyboardEvent).key === "Enter") {
      e.preventDefault();
      void loadSniperArchiveLogs(false, 200);
    }
  });
  document.getElementById("btn-sniper-archive-refresh")?.addEventListener("click", () => {
    void loadSniperArchiveLogs(false, 200);
  });
  document.getElementById("btn-sniper-archive-more")?.addEventListener("click", () => {
    void loadSniperArchiveLogs(true, 200);
  });
  document.getElementById("btn-sniper-archive-more-1000")?.addEventListener("click", () => {
    void loadSniperArchiveLogs(true, 1000);
  });
  document.getElementById("btn-sniper-archive-export")?.addEventListener("click", () => {
    void exportSniperArchiveLogs();
  });
  document.getElementById("btn-sniper-copy-log-dir")?.addEventListener("click", () => {
    const dir =
      state.currentSnapshot?.sniper_log_archive?.dir ||
      state.currentSnapshot?.sniper?.log_archive?.dir ||
      state.sniperArchiveDir;
    if (dir) void copyText(dir, "sniper_log_dir");
  });
  document.getElementById("btn-sniper-archive-copy-path")?.addEventListener("click", () => {
    const fp = state.sniperArchiveFilePath;
    if (fp) void copyText(fp, "sniper_archive_file");
  });
  document.getElementById("btn-sniper-copy-export")?.addEventListener("click", () => {
    if (state.sniperArchiveLastExportPath) {
      void copyText(state.sniperArchiveLastExportPath, "sniper_export_path");
    }
  });

  // Web Sniper handlers
  document.getElementById("btn-sniper-mode-web")?.addEventListener("click", () => {
    state.sniperMode = "web";
    render();
  });
  document.getElementById("btn-sniper-mode-cli")?.addEventListener("click", () => {
    state.sniperMode = "cli";
    render();
  });
  document.getElementById("btn-sniper-init-public-api")?.addEventListener("click", () => {
    void handlePublicApiAction("init_quota_project");
  });
  document.getElementById("btn-sniper-open-tos")?.addEventListener("click", () => {
    if (state.publicApiTosUrl) {
      void openExternalLink(state.publicApiTosUrl, "gcp_tos");
    }
  });
  document.getElementById("btn-web-pair-chrome")?.addEventListener("click", () => {
    void handleWebSniperAction("pair_extension");
  });
  document.getElementById("btn-web-pair-chrome-banner")?.addEventListener("click", () => {
    void handleWebSniperAction("pair_extension");
  });
  document.getElementById("btn-web-switch-cli")?.addEventListener("click", () => {
    state.sniperMode = "cli";
    render();
  });
  document.getElementById("btn-web-open-colab")?.addEventListener("click", () => {
    void openExternalLink("https://colab.research.google.com/#create=true", "colab_web");
  });
  document.getElementById("btn-web-cleanup-blanks")?.addEventListener("click", () => {
    state.showBlankCleanupPanel = !state.showBlankCleanupPanel;
    if (state.showBlankCleanupPanel) {
      state.showAccountDrawer = false;
    }
    const hasCreds = (state.currentSnapshot?.drive_auth?.accounts || []).some(
      (a) => a.has_credentials
    );
    render();
    if (
      state.showBlankCleanupPanel &&
      hasCreds &&
      !state.driveCleanupResult &&
      !state.driveCleanupScanning
    ) {
      void handleScanBlankNotebooks();
    }
  });
  root.querySelectorAll<HTMLSelectElement>("[data-cleanup-drive-select]").forEach((sel) => {
    sel.addEventListener("change", () => {
      state.driveCleanupDriveAccount = sel.value;
      resetBlankCleanupState({ keepPanelOpen: state.showBlankCleanupPanel, keepDriveAccount: true });
      render();
    });
  });
  root.querySelectorAll<HTMLElement>("[data-cleanup-action]").forEach((el) => {
    const act = el.dataset.cleanupAction;
    if (act === "toggle-all") {
      el.addEventListener("change", () => {
        const checked = (el as HTMLInputElement).checked;
        const remaining = (state.driveCleanupResult?.blank_files || []).filter(
          (f) => !f.trashed
        );
        state.driveCleanupSelectedIds = checked ? remaining.map((f) => f.id) : [];
        render();
      });
      return;
    }
    el.addEventListener("click", () => {
      if (act === "scan") {
        void handleScanBlankNotebooks();
      } else if (act === "trash") {
        void handleTrashBlankNotebooks();
      } else if (act === "close") {
        state.showBlankCleanupPanel = false;
        render();
      } else if (act === "open-drive-auth") {
        state.showAccountDrawer = true;
        state.showDriveAuthForm = true;
        state.driveAuthError = null;
        render();
      }
    });
  });
  root.querySelectorAll<HTMLInputElement>("[data-cleanup-file-id]").forEach((chk) => {
    chk.addEventListener("change", () => {
      const fid = chk.dataset.cleanupFileId || "";
      if (!fid) return;
      const cur = new Set(state.driveCleanupSelectedIds);
      if (chk.checked) cur.add(fid);
      else cur.delete(fid);
      state.driveCleanupSelectedIds = Array.from(cur);
      render();
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-cleanup-open-url]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const url = btn.dataset.cleanupOpenUrl || "";
      if (url.startsWith("https://colab.research.google.com/drive/")) {
        void openExternalLink(url, "colab_cleanup_nb");
      }
    });
  });
  document.getElementById("btn-web-sniper-start")?.addEventListener("click", () => {
    void handleWebSniperAction("start");
  });
  document.getElementById("btn-web-sniper-stop")?.addEventListener("click", () => {
    void handleWebSniperAction("stop");
  });
  document.getElementById("btn-web-adopt-now")?.addEventListener("click", () => {
    void handleWebSniperAction("adopt_now");
  });
  document.getElementById("btn-web-sniper-resume")?.addEventListener("click", () => {
    void handleWebSniperAction("resume");
  });
  document.getElementById("btn-rotate-bridge-token")?.addEventListener("click", () => {
    void handleWebSniperAction("rotate_token");
  });
  document.getElementById("btn-toggle-bridge-token")?.addEventListener("click", async () => {
    if (!state.webSniperShowBridgeToken) {
      const creds = await ensureWebBridgeSecrets(false);
      if (!creds) return;
    }
    state.webSniperShowBridgeToken = !state.webSniperShowBridgeToken;
    render();
  });
  document.getElementById("btn-copy-webhook")?.addEventListener("click", async () => {
    const creds = await ensureWebBridgeSecrets(false);
    if (creds?.webhook_url) void copyText(creds.webhook_url, "web_webhook");
  });
  document.getElementById("btn-copy-ext-dir")?.addEventListener("click", () => {
    const dir = state.currentSnapshot?.web_sniper?.extension_dir;
    if (dir) void copyText(dir, "web_ext_dir");
  });
  document.getElementById("btn-copy-bridge-url")?.addEventListener("click", () => {
    const url = state.currentSnapshot?.web_sniper?.bridge_url;
    if (url) void copyText(url, "web_bridge_url");
  });
  document.getElementById("btn-copy-bridge-token")?.addEventListener("click", async () => {
    const creds = await ensureWebBridgeSecrets(false);
    if (creds?.bridge_token) void copyText(creds.bridge_token, "web_bridge_token");
  });
  document.getElementById("web-sniper-auto-reject")?.addEventListener("change", (e) => {
    state.webSniperAutoRejectDraft = (e.target as HTMLInputElement).checked;
  });
  document.getElementById("web-sniper-wd-max")?.addEventListener("input", (e) => {
    state.webSniperWdMaxMinDraft = Number((e.target as HTMLInputElement).value || 0);
  });
  document.getElementById("web-sniper-wd-idle")?.addEventListener("input", (e) => {
    state.webSniperWdIdleMinDraft = Number((e.target as HTMLInputElement).value || 0);
  });
  document.getElementById("web-sniper-wd-spend")?.addEventListener("input", (e) => {
    state.webSniperWdSpendCapDraft = Number((e.target as HTMLInputElement).value || 0);
  });
  document.getElementById("web-sniper-keep-paths")?.addEventListener("input", (e) => {
    state.webSniperKeepPathsDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("web-sniper-keep-local")?.addEventListener("input", (e) => {
    state.webSniperKeepLocalDraft = (e.target as HTMLInputElement).value;
  });

  // P0-1 Watchdog handlers
  root.querySelectorAll<HTMLButtonElement>("[data-wd-toggle]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const ep = btn.dataset.wdToggle || "";
      if (state.watchdogEditEndpoint === ep) {
        state.watchdogEditEndpoint = null;
      } else {
        state.watchdogEditEndpoint = ep;
        const a = (state.currentSnapshot?.cloud.assignments || []).find((x) => x.endpoint === ep);
        const wd = a?.watchdog;
        state.watchdogMaxMinDraft = wd?.max_runtime_minutes ?? 120;
        state.watchdogIdleMinDraft = wd?.idle_stop_minutes ?? 30;
        state.watchdogSpendCapDraft = wd?.spending_cap_cu ?? 0;
        state.watchdogKeepPathsDraft = (wd?.keep_paths || []).join(", ");
        state.watchdogKeepLocalDraft = wd?.keep_local_dir || "";
      }
      render();
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-wd-close]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.watchdogEditEndpoint = null;
      render();
    });
  });
  document.getElementById("wd-max-min-input")?.addEventListener("input", (e) => {
    state.watchdogMaxMinDraft = Number((e.target as HTMLInputElement).value || 0);
  });
  document.getElementById("wd-idle-min-input")?.addEventListener("input", (e) => {
    state.watchdogIdleMinDraft = Number((e.target as HTMLInputElement).value || 0);
  });
  document.getElementById("wd-spend-cap-input")?.addEventListener("input", (e) => {
    state.watchdogSpendCapDraft = Number((e.target as HTMLInputElement).value || 0);
  });
  document.getElementById("wd-keep-paths-input")?.addEventListener("input", (e) => {
    state.watchdogKeepPathsDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("wd-keep-local-input")?.addEventListener("input", (e) => {
    state.watchdogKeepLocalDraft = (e.target as HTMLInputElement).value;
  });
  root.querySelectorAll<HTMLButtonElement>("[data-wd-preset]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const val = Number(btn.dataset.wdPreset || 120);
      state.watchdogMaxMinDraft = val;
      const inp = document.getElementById("wd-max-min-input") as HTMLInputElement | null;
      if (inp) inp.value = String(val);
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-wd-save]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const sess = btn.dataset.wdSave || "";
      const ep = btn.dataset.wdEp || "";
      if (sess && ep) void handleWatchdogAction("configure", sess, ep);
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-wd-extend]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const sess = btn.dataset.wdExtend || "";
      const ep = btn.dataset.wdEp || "";
      if (sess && ep) void handleWatchdogAction("extend", sess, ep);
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-wd-disable]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const sess = btn.dataset.wdDisable || "";
      const ep = btn.dataset.wdEp || "";
      if (sess && ep) void handleWatchdogAction("disable", sess, ep);
    });
  });

  // P0-2 Detached jobs & Loss curve handlers
  document.getElementById("djob-autostop-check")?.addEventListener("change", (e) => {
    state.detachedAutoStopDraft = (e.target as HTMLInputElement).checked;
  });
  document.getElementById("btn-start-detached-job")?.addEventListener("click", () => {
    void handleStartDetachedJob();
  });
  root.querySelectorAll<HTMLButtonElement>("[data-djob-poll]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const jid = btn.dataset.djobPoll;
      if (jid) void handlePollDetachedJob(jid);
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-djob-stop]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const jid = btn.dataset.djobStop;
      if (jid) void handleStopDetachedJob(jid);
    });
  });
  document.getElementById("btn-djob-close-detail")?.addEventListener("click", () => {
    state.selectedDetachedJobId = null;
    state.detachedJobDetail = null;
    state.detachedJobLogText = "";
    render();
  });
  root.querySelectorAll<HTMLButtonElement>("[data-djob-jump-line]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const lno = Number(btn.dataset.djobJumpLine || 0);
      if (lno > 0) {
        state.detachedHighlightLine = lno;
        root.querySelectorAll(".djob-log-line.is-jump-target").forEach((prev) => {
          prev.classList.remove("is-jump-target");
        });
        const el = document.getElementById(`djob-ln-${lno}`);
        if (el) {
          el.scrollIntoView({ behavior: "smooth", block: "center" });
          el.classList.add("is-jump-target");
        }
      }
    });
  });

  // P0-4 SSH & Local Port Forwarding handlers
  root.querySelectorAll<HTMLButtonElement>("[data-ssh-toggle]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const ep = btn.dataset.sshToggle || "";
      state.sshPanelEndpoint = state.sshPanelEndpoint === ep ? null : ep;
      render();
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-ssh-close]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.sshPanelEndpoint = null;
      render();
    });
  });
  document.getElementById("ssh-custom-rport")?.addEventListener("input", (e) => {
    state.sshCustomRemotePortDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("ssh-custom-lport")?.addEventListener("input", (e) => {
    state.sshCustomLocalPortDraft = (e.target as HTMLInputElement).value;
  });
  root.querySelectorAll<HTMLButtonElement>("[data-fwd-preset-port]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const port = Number(btn.dataset.fwdPresetPort || 0);
      const label = btn.dataset.fwdPresetLabel || "";
      const sess = btn.dataset.fwdSession || "";
      const ep = btn.dataset.fwdEp || "";
      if (port > 0 && sess && ep) void handlePortForwardStart(sess, ep, port, port, label);
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-fwd-custom]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const sess = btn.dataset.fwdCustom || "";
      const ep = btn.dataset.fwdEp || "";
      const rport = Number(state.sshCustomRemotePortDraft || 0);
      const lport = Number(state.sshCustomLocalPortDraft || 0) || rport;
      if (!rport || rport < 1 || rport > 65535) {
        showToast(t("请输入有效的远端端口号 (1~65535)", "Enter a valid remote port (1–65535)"), "error");
        return;
      }
      if (sess && ep) void handlePortForwardStart(sess, ep, rport, lport);
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-fwd-stop-port]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const lport = Number(btn.dataset.fwdStopPort || 0);
      const ep = btn.dataset.fwdEp || "";
      if (lport > 0 && ep) void handlePortForwardStop(lport, ep);
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-ssh-get-cfg]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const sess = btn.dataset.sshGetCfg || "";
      const ep = btn.dataset.sshEp || "";
      if (sess && ep) void handleGetSshConfig(sess, ep, false);
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-ssh-write-cfg]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const sess = btn.dataset.sshWriteCfg || "";
      const ep = btn.dataset.sshEp || "";
      if (sess && ep) void handleGetSshConfig(sess, ep, true);
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-copy-ssh-cmd]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const ep = btn.dataset.copySshCmd || "";
      const cfg = state.sshConfigCache[ep];
      if (cfg?.ssh_command) void copyText(cfg.ssh_command, `ssh:${ep}`);
    });
  });
  document.getElementById("set-proxy-enabled")?.addEventListener("change", (e) => {
    state.proxyEnabledDraft = (e.target as HTMLInputElement).checked;
  });
  document.getElementById("set-proxy-auto-discover")?.addEventListener("change", (e) => {
    state.proxyAutoDiscoverDraft = (e.target as HTMLInputElement).checked;
  });
  document.getElementById("set-proxy-url")?.addEventListener("input", (e) => {
    state.proxyUrlDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("set-proxy-bypass")?.addEventListener("input", (e) => {
    state.proxyBypassDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("set-proxy-fallbacks")?.addEventListener("input", (e) => {
    state.proxyFallbackDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("secret-name-input")?.addEventListener("input", (e) => {
    state.secretNameDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("secret-value-input")?.addEventListener("input", (e) => {
    state.secretValueDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("secret-note-input")?.addEventListener("input", (e) => {
    state.secretNoteDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("btn-secret-add")?.addEventListener("click", () => {
    void handleSecretAction("set");
  });
  root.querySelectorAll<HTMLButtonElement>("[data-secret-toggle]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const nm = btn.dataset.secretToggle;
      const next = btn.dataset.secretNext === "1";
      if (nm) void handleSecretAction("toggle", { name: nm, enabled: next });
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-secret-delete]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const nm = btn.dataset.secretDelete;
      if (nm) void handleSecretAction("delete", { name: nm });
    });
  });
  document.getElementById("btn-daemon-start")?.addEventListener("click", () => {
    void handleDaemonAction("start");
  });
  document.getElementById("btn-daemon-stop")?.addEventListener("click", () => {
    void handleDaemonAction("stop");
  });
  document.getElementById("btn-supervisor-reload")?.addEventListener("click", () => {
    void handleDaemonAction("reload");
  });
  root.querySelectorAll<HTMLButtonElement>("[data-ledger-hw]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.ledgerHistoryHw = btn.dataset.ledgerHw || "";
      void handleLoadLedgerHistory({ append: false, limit: 50 });
    });
  });
  document.getElementById("ledger-filter-account")?.addEventListener("change", (e) => {
    state.ledgerHistoryAccount = (e.target as HTMLSelectElement).value;
    void handleLoadLedgerHistory({ append: false, limit: 50 });
  });
  document.getElementById("ledger-filter-reason")?.addEventListener("change", (e) => {
    state.ledgerHistoryReason = (e.target as HTMLSelectElement).value;
    void handleLoadLedgerHistory({ append: false, limit: 50 });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-ledger-date-preset]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const p = btn.dataset.ledgerDatePreset || "all";
      const fmtYmd = (d: Date) =>
        `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
      const today = new Date();
      if (p === "all") {
        state.ledgerHistoryDateFrom = "";
        state.ledgerHistoryDateTo = "";
      } else if (p === "today") {
        const s = fmtYmd(today);
        state.ledgerHistoryDateFrom = s;
        state.ledgerHistoryDateTo = s;
      } else if (p === "7d") {
        const d0 = new Date(today.getTime() - 6 * 86400 * 1000);
        state.ledgerHistoryDateFrom = fmtYmd(d0);
        state.ledgerHistoryDateTo = fmtYmd(today);
      } else if (p === "30d") {
        const d0 = new Date(today.getTime() - 29 * 86400 * 1000);
        state.ledgerHistoryDateFrom = fmtYmd(d0);
        state.ledgerHistoryDateTo = fmtYmd(today);
      }
      void handleLoadLedgerHistory({ append: false, limit: 50 });
    });
  });
  document.getElementById("ledger-date-from")?.addEventListener("change", (e) => {
    state.ledgerHistoryDateFrom = (e.target as HTMLInputElement).value;
    void handleLoadLedgerHistory({ append: false, limit: 50 });
  });
  document.getElementById("ledger-date-to")?.addEventListener("change", (e) => {
    state.ledgerHistoryDateTo = (e.target as HTMLInputElement).value;
    void handleLoadLedgerHistory({ append: false, limit: 50 });
  });
  document.getElementById("ledger-search-input")?.addEventListener("input", (e) => {
    state.ledgerHistorySearch = (e.target as HTMLInputElement).value;
  });
  document.getElementById("ledger-search-input")?.addEventListener("keydown", (e) => {
    if ((e as KeyboardEvent).key === "Enter") {
      e.preventDefault();
      void handleLoadLedgerHistory({ append: false, limit: 50 });
    }
  });
  document.getElementById("btn-ledger-refresh")?.addEventListener("click", () => {
    void handleLoadLedgerHistory({ append: false, limit: 50 });
  });
  document.getElementById("btn-ledger-apply")?.addEventListener("click", () => {
    void handleLoadLedgerHistory({ append: false, limit: 50 });
  });
  document.getElementById("btn-ledger-export-csv")?.addEventListener("click", () => {
    void handleExportLedgerHistory("csv");
  });
  document.getElementById("btn-ledger-export-json")?.addEventListener("click", () => {
    void handleExportLedgerHistory("json");
  });
  document.getElementById("btn-ledger-load-more")?.addEventListener("click", () => {
    void handleLoadLedgerHistory({ append: true, limit: 50 });
  });
  document.getElementById("btn-ledger-load-more-200")?.addEventListener("click", () => {
    void handleLoadLedgerHistory({ append: true, limit: 200 });
  });
  document.getElementById("btn-copy-ledger-export")?.addEventListener("click", () => {
    if (state.ledgerHistoryLastExportPath) {
      void copyText(state.ledgerHistoryLastExportPath, "ledger_export");
    }
  });
  document.getElementById("btn-copy-ledger-archive")?.addEventListener("click", () => {
    const p = state.ledgerHistoryFilePath || state.currentSnapshot?.ledger?.archive_file_path || "";
    if (p) void copyText(p, "ledger_archive");
  });
  root.querySelectorAll<HTMLButtonElement>("[data-heal-drive]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const sess = btn.dataset.healDrive || "";
      const ep = btn.dataset.driveEp || "";
      if (sess && ep) void handleHealDrive(sess, ep);
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-pick-proxy]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const u = btn.dataset.pickProxy;
      if (u) {
        state.proxyUrlDraft = u;
        state.proxyEnabledDraft = true;
        render();
      }
    });
  });
  document.getElementById("btn-proxy-detect")?.addEventListener("click", () => {
    void handleProxyDetect();
  });
  document.getElementById("btn-proxy-test")?.addEventListener("click", () => {
    void handleProxyTest();
  });
  document.getElementById("btn-proxy-save")?.addEventListener("click", () => {
    void handleProxySave();
  });
  document.getElementById("btn-settings-open-release")?.addEventListener("click", () => {
    const url = state.currentSnapshot?.update?.release_url;
    if (url) void openExternalLink(url, "release_url");
  });
  document.getElementById("set-poll-select")?.addEventListener("change", (e) => {
    state.settingsPollDraft = Number((e.target as HTMLSelectElement).value);
  });
  document.getElementById("set-hw-select")?.addEventListener("change", (e) => {
    state.settingsDefaultHwDraft = (e.target as HTMLSelectElement).value;
  });
  document.getElementById("set-billing-day")?.addEventListener("change", (e) => {
    state.settingsBillingDayDraft = Number((e.target as HTMLSelectElement).value);
  });
  document.getElementById("set-monthly-grant")?.addEventListener("input", (e) => {
    state.settingsMonthlyGrantDraft = Number((e.target as HTMLInputElement).value);
  });
  root.querySelectorAll<HTMLButtonElement>("[data-preset-grant]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const val = Number(btn.dataset.presetGrant || 0);
      if (val > 0) {
        state.settingsMonthlyGrantDraft = val;
        const inp = document.getElementById("set-monthly-grant") as HTMLInputElement | null;
        if (inp) inp.value = String(val);
      }
    });
  });
  document.getElementById("set-idle-alert")?.addEventListener("input", (e) => {
    state.settingsIdleAlertDraft = Number((e.target as HTMLInputElement).value);
  });
  document.getElementById("set-low-balance")?.addEventListener("input", (e) => {
    state.settingsLowBalanceDraft = Number((e.target as HTMLInputElement).value);
  });
  document.getElementById("set-balance-floor")?.addEventListener("input", (e) => {
    state.settingsBalanceFloorDraft = Number((e.target as HTMLInputElement).value);
  });
  document.getElementById("set-spending-cap")?.addEventListener("input", (e) => {
    state.settingsSpendingCapDraft = Number((e.target as HTMLInputElement).value);
  });
  document.getElementById("set-keep-paths")?.addEventListener("input", (e) => {
    state.settingsKeepPathsDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("set-keep-dest")?.addEventListener("input", (e) => {
    state.settingsKeepDestDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("set-keep-local")?.addEventListener("input", (e) => {
    state.settingsKeepLocalDirDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("set-history-limit")?.addEventListener("input", (e) => {
    state.settingsHistoryLimitDraft = Number((e.target as HTMLInputElement).value);
  });
  document.getElementById("set-pricing-url")?.addEventListener("input", (e) => {
    state.settingsPricingUrlDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("set-auto-update")?.addEventListener("change", (e) => {
    state.settingsAutoUpdateDraft = (e.target as HTMLInputElement).checked;
  });
  document.getElementById("btn-ask-sign-out")?.addEventListener("click", () => {
    state.confirmingSignOut = true;
    render();
  });
  document.getElementById("btn-cancel-sign-out")?.addEventListener("click", () => {
    state.confirmingSignOut = false;
    render();
  });
  document.getElementById("btn-confirm-sign-out")?.addEventListener("click", () => {
    state.confirmingSignOut = false;
    state.showSettings = false;
    void handleSignOut();
  });

  document.getElementById("btn-popup-open")?.addEventListener("click", (e) => {
    const url = (e.currentTarget as HTMLButtonElement).dataset.releaseUrl;
    if (url) void openExternalLink(url, "release_url");
  });
  document.getElementById("btn-popup-copy-cmd")?.addEventListener("click", () => {
    void copyText(getUpdateCommand(), "update_cmd");
  });
  document.querySelectorAll<HTMLButtonElement>("[data-dismiss-ver]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const ver = btn.dataset.dismissVer;
      if (ver) void handleDismissUpdate(ver);
    });
  });

  document.getElementById("btn-refresh-pricing")?.addEventListener("click", () => {
    void refreshPricingNow();
  });

  document.getElementById("tab-overview")?.addEventListener("click", () => {
    setActiveTab("overview");
  });
  document.getElementById("tab-console")?.addEventListener("click", () => {
    setActiveTab("console");
  });
  document.getElementById("tab-history")?.addEventListener("click", () => {
    setActiveTab("history");
  });
  document.getElementById("btn-goto-console-create")?.addEventListener("click", () => {
    state.showCreateForm = true;
    if (state.activeTab !== "console") {
      setActiveTab("console");
    } else {
      render();
    }
    document.getElementById("create-name-input")?.focus();
  });

  document.getElementById("btn-begin-auth")?.addEventListener("click", () => {
    void handleBeginAuth();
  });
  document.getElementById("btn-reopen-auth")?.addEventListener("click", () => {
    if (state.authUrl) void openExternalLink(state.authUrl, "auth_url");
  });
  root.querySelectorAll<HTMLButtonElement>("[data-copy-auth-url]").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (state.authUrl) void copyText(state.authUrl, "auth_url");
    });
  });
  document.getElementById("auth-code-input")?.addEventListener("input", (e) => {
    state.authCodeDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("btn-complete-auth")?.addEventListener("click", () => {
    void handleCompleteAuth();
  });
  document.getElementById("auth-code-input")?.addEventListener("keydown", (e) => {
    if ((e as KeyboardEvent).key === "Enter") {
      void handleCompleteAuth();
    }
  });

  document.getElementById("btn-toggle-create")?.addEventListener("click", () => {
    state.showCreateForm = !state.showCreateForm;
    render();
  });
  document.getElementById("btn-cancel-create")?.addEventListener("click", () => {
    state.showCreateForm = false;
    render();
  });
  document.getElementById("btn-submit-create")?.addEventListener("click", () => {
    void handleCreateRuntime();
  });
  document.getElementById("btn-toggle-advanced")?.addEventListener("click", () => {
    state.showAdvancedCreate = !state.showAdvancedCreate;
    render();
  });

  document.getElementById("create-name-input")?.addEventListener("input", (e) => {
    state.createNameDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("create-hm-check")?.addEventListener("change", (e) => {
    state.createHighMemDraft = (e.target as HTMLInputElement).checked;
    render();
  });
  document.getElementById("create-init-check")?.addEventListener("change", (e) => {
    state.createInitKernelDraft = (e.target as HTMLInputElement).checked;
  });
  document.getElementById("create-workdir-input")?.addEventListener("input", (e) => {
    state.createWorkDirDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("create-pkgs-input")?.addEventListener("input", (e) => {
    state.createPackagesDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("create-env-input")?.addEventListener("input", (e) => {
    state.createEnvDraft = (e.target as HTMLTextAreaElement).value;
  });
  document.getElementById("create-startup-input")?.addEventListener("input", (e) => {
    state.createStartupCodeDraft = (e.target as HTMLTextAreaElement).value;
  });

  root.querySelectorAll<HTMLButtonElement>("[data-pick-hw]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const hw = btn.dataset.pickHw;
      if (hw) {
        state.createHwDraft = hw;
        const ref = getHardwareRef(state.currentSnapshot, hw);
        if (!ref.supports_high_mem) state.createHighMemDraft = false;
        render();
      }
    });
  });

  root.querySelectorAll<HTMLButtonElement>("[data-pricing-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const f = btn.dataset.pricingFilter;
      if (f === "all" || f === "gpu" || f === "tpu" || f === "cpu") {
        state.pricingFilter = f;
        render();
      }
    });
  });

  root.querySelectorAll<HTMLButtonElement>("[data-quick-snipe-hw]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const hw = btn.dataset.quickSnipeHw;
      if (hw) {
        state.sniperHwDraft = hw;
        const ref = getHardwareRef(state.currentSnapshot, hw);
        if (!ref.supports_high_mem) state.sniperHighMemDraft = false;
        setActiveTab("sniper");
      }
    });
  });

  root.querySelectorAll<HTMLButtonElement>("[data-open-create-hw]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const hw = btn.dataset.openCreateHw;
      if (hw) {
        state.createHwDraft = hw;
        const ref = getHardwareRef(state.currentSnapshot, hw);
        if (!ref.supports_high_mem) state.createHighMemDraft = false;
        state.showCreateForm = true;
        if (state.activeTab !== "console") {
          setActiveTab("console");
        } else {
          render();
        }
        document.getElementById("create-name-input")?.focus();
      }
    });
  });

  document.getElementById("btn-open-billing")?.addEventListener("click", () => {
    void openExternalLink(
      "https://pay.google.com/gp/w/u/0/home/subscriptionsandservices",
      "google_billing"
    );
  });
  const openInlineBilling = () => {
    const ren = state.currentSnapshot?.cloud.renewal;
    state.billingDayDraft = ren?.billing_day || 1;
    state.billingGrantDraft = ren?.monthly_grant_units || 200;
    state.showBillingEditor = true;
    render();
  };
  document.getElementById("btn-edit-billing")?.addEventListener("click", openInlineBilling);
  document.getElementById("btn-inline-set-billing")?.addEventListener("click", openInlineBilling);
  document.getElementById("billing-day-select")?.addEventListener("change", (e) => {
    state.billingDayDraft = Number((e.target as HTMLSelectElement).value || 1);
  });
  document.getElementById("billing-grant-input")?.addEventListener("input", (e) => {
    state.billingGrantDraft = Number((e.target as HTMLInputElement).value || 0);
  });
  document.getElementById("btn-cancel-billing")?.addEventListener("click", () => {
    state.showBillingEditor = false;
    render();
  });
  document.getElementById("btn-save-billing")?.addEventListener("click", () => {
    const val = Math.round(Number(state.billingDayDraft || 0));
    const grantVal = Math.round(Number(state.billingGrantDraft || 0));
    if (!Number.isFinite(grantVal) || grantVal < 1 || grantVal > 100000) {
      showToast(t("每月发放额度需为 1 ~ 100000 之间的正整数", "Monthly grant must be between 1 and 100,000 CU"), "error");
      return;
    }
    if (val >= 1 && val <= 31) void handleSaveBillingDay(val, grantVal);
  });
  document.getElementById("btn-clear-billing")?.addEventListener("click", () => {
    void handleSaveBillingDay(0);
  });

  document.getElementById("console-target-select")?.addEventListener("change", (e) => {
    const nextTarget = (e.target as HTMLSelectElement).value;
    const nextSession = nextTarget.startsWith("session:") ? nextTarget.slice("session:".length) : "";
    const applySwitch = () => {
      if (state.editorPath && state.editorSession !== nextSession) {
        clearEditorState();
      }
      state.consoleTarget = nextTarget;
      state.filesSession = null;
      state.filesEntries = [];
      state.filesError = null;
      render();
      if (state.showFileBrowser && nextTarget.startsWith("session:")) {
        void handleLoadFiles("/content", nextSession);
      }
    };
    if (state.editorPath && state.editorSession !== nextSession && isEditorDirty()) {
      (e.target as HTMLSelectElement).value = state.consoleTarget;
      requestEditorDiscardOrRun(
        t(
          `文件 ${state.editorPath} (${state.editorSession || ""}) 有未保存修改，确认放弃并切换目标实例？`,
          `Unsaved changes in ${state.editorPath} (${state.editorSession || ""}). Discard edits and switch runtime?`
        ),
        applySwitch
      );
      return;
    }
    applySwitch();
  });
  document.getElementById("btn-toggle-history")?.addEventListener("click", () => {
    state.showConsoleHistory = !state.showConsoleHistory;
    render();
  });
  document.getElementById("btn-clear-history")?.addEventListener("click", () => {
    void handleSaveSettings({ clearHistory: true });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-load-history]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const idx = Number(btn.dataset.loadHistory ?? -1);
      const entry = state.currentSnapshot?.console_history?.[idx];
      if (entry) {
        state.consoleCode = entry.code;
        render();
        document.getElementById("console-code-input")?.focus();
      }
    });
  });

  document.getElementById("btn-toggle-files")?.addEventListener("click", () => {
    state.showFileBrowser = !state.showFileBrowser;
    if (state.showFileBrowser) {
      void handleLoadFiles(state.filesPath || "/content");
    } else {
      render();
    }
  });
  document.getElementById("btn-files-refresh")?.addEventListener("click", () => {
    void handleLoadFiles(state.filesPath || "/content");
  });
  document.getElementById("btn-files-pick-upload")?.addEventListener("click", () => {
    (document.getElementById("files-upload-input") as HTMLInputElement | null)?.click();
  });
  document.getElementById("files-upload-input")?.addEventListener("change", (e) => {
    const input = e.target as HTMLInputElement;
    const file = input.files?.[0];
    input.value = "";
    if (file) void handleUploadPickedFile(file);
  });
  document.getElementById("btn-files-toggle-path-upload")?.addEventListener("click", () => {
    state.filesShowPathUpload = !state.filesShowPathUpload;
    render();
  });
  document.getElementById("files-local-path-input")?.addEventListener("input", (e) => {
    state.filesLocalUploadDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("btn-files-submit-path-upload")?.addEventListener("click", () => {
    void handleUploadLocalPath();
  });
  document.getElementById("files-download-dir-input")?.addEventListener("input", (e) => {
    state.filesDownloadDirDraft = (e.target as HTMLInputElement).value;
  });
  document.getElementById("btn-copy-downloaded-path")?.addEventListener("click", () => {
    if (state.filesLastDownloaded) {
      void copyText(state.filesLastDownloaded, "dl_path");
    }
  });
  root.querySelectorAll<HTMLButtonElement>("[data-download-file]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const p = btn.dataset.downloadFile;
      if (p) void handleDownloadRemoteFile(p);
    });
  });
  document.getElementById("btn-files-root")?.addEventListener("click", () => {
    void handleLoadFiles("/content");
  });
  document.getElementById("btn-files-up")?.addEventListener("click", () => {
    const cur = (state.filesPath || "/content").replace(/\/+$/, "");
    const idx = cur.lastIndexOf("/");
    const parent = idx > 0 ? cur.slice(0, idx) : "/content";
    void handleLoadFiles(parent);
  });
  root.querySelectorAll<HTMLButtonElement>("[data-open-dir]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const dir = btn.dataset.openDir;
      if (dir) void handleLoadFiles(dir);
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-copy-path]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const p = btn.dataset.copyPath;
      if (p) void copyText(p, `path:${p}`);
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-ask-del-file]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.confirmingDeleteFile = btn.dataset.askDelFile || null;
      render();
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-cancel-del-file]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.confirmingDeleteFile = null;
      render();
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-confirm-del-file]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const p = btn.dataset.confirmDelFile;
      if (p) void handleDeleteFile(p);
    });
  });
  document.getElementById("console-code-input")?.addEventListener("input", (e) => {
    state.consoleCode = (e.target as HTMLTextAreaElement).value;
  });
  document.getElementById("console-code-input")?.addEventListener("keydown", (e) => {
    const ke = e as KeyboardEvent;
    if ((ke.ctrlKey || ke.metaKey) && ke.key === "Enter") {
      ke.preventDefault();
      void handleRunConsoleCode();
    }
  });
  document.getElementById("btn-clear-code")?.addEventListener("click", () => {
    state.consoleCode = "";
    render();
    document.getElementById("console-code-input")?.focus();
  });
  document.getElementById("btn-run-console")?.addEventListener("click", () => {
    void handleRunConsoleCode();
  });
  document.getElementById("btn-interrupt-console")?.addEventListener("click", () => {
    void handleInterruptConsole();
  });
  document.getElementById("btn-jump-bottom")?.addEventListener("click", () => {
    state.consolePinBottom = true;
    const preEl = document.getElementById("console-live-pre");
    if (preEl) {
      preEl.scrollTop = preEl.scrollHeight;
      state.consoleScrollTop = preEl.scrollTop;
    }
    syncJumpBottomButtonUI();
  });
  document.getElementById("console-live-pre")?.addEventListener("scroll", (e) => {
    const el = e.currentTarget as HTMLElement;
    const distFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    if (distFromBottom > 40) {
      state.consoleScrollTop = el.scrollTop;
      if (state.consolePinBottom) {
        state.consolePinBottom = false;
        syncJumpBottomButtonUI();
      }
    } else if (distFromBottom <= 24) {
      if (!state.consolePinBottom) {
        state.consolePinBottom = true;
        syncJumpBottomButtonUI();
      }
    }
  });
  document.getElementById("btn-clear-output")?.addEventListener("click", () => {
    state.lastExecResult = null;
    state.lastExecError = null;
    state.consolePinBottom = true;
    state.consoleScrollTop = null;
    render();
  });
  document.getElementById("btn-copy-output")?.addEventListener("click", () => {
    if (state.lastExecResult) {
      void copyText(buildCombinedOutput(state.lastExecResult), "console_out");
    }
  });

  root.querySelectorAll<HTMLButtonElement>("[data-preset]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const kind = btn.dataset.preset;
      if (kind === "gpu") {
        state.consoleCode = "!nvidia-smi";
      } else if (kind === "env") {
        state.consoleCode =
          "import sys, platform\nprint('Python:', sys.version.split()[0], '| OS:', platform.platform())\ntry:\n    import torch\n    print('PyTorch:', torch.__version__, '| CUDA:', torch.cuda.is_available(), torch.cuda.get_device_name(0) if torch.cuda.is_available() else '')\nexcept ImportError:\n    print('PyTorch not installed')";
      } else if (kind === "ls") {
        state.consoleCode = "!ls -lah /content";
      } else if (kind === "sys") {
        state.consoleCode = "!df -h /content && echo '---' && free -h";
      }
      render();
    });
  });

  root.querySelectorAll<HTMLButtonElement>("[data-copy-ep]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const ep = btn.dataset.copyEp;
      if (ep) void copyText(ep, ep);
    });
  });

  root.querySelectorAll<HTMLButtonElement>("[data-inspect-runtime]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.dataset.inspectRuntime;
      if (key) void handleInspectRuntime(key);
    });
  });

  root.querySelectorAll<HTMLButtonElement>("[data-use-console]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.dataset.useConsole;
      if (key) {
        state.consoleTarget = `session:${key}`;
        setActiveTab("console");
        document.getElementById("console-code-input")?.focus();
      }
    });
  });

  root.querySelectorAll<HTMLButtonElement>("[data-open-files]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.dataset.openFiles;
      if (key) {
        const openForVm = () => {
          if (state.editorPath && state.editorSession !== key) {
            clearEditorState();
          }
          state.consoleTarget = `session:${key}`;
          state.showFileBrowser = true;
          setActiveTab("console");
          void handleLoadFiles("/content", key);
        };
        if (state.editorPath && state.editorSession !== key && isEditorDirty()) {
          state.showFileBrowser = true;
          setActiveTab("console");
          requestEditorDiscardOrRun(
            t(
              `文件 ${state.editorPath} (${state.editorSession || ""}) 有未保存修改，确认放弃并打开 ${key} 的文件列表？`,
              `Unsaved changes in ${state.editorPath} (${state.editorSession || ""}). Discard edits and browse ${key}?`
            ),
            openForVm
          );
          return;
        }
        openForVm();
      }
    });
  });

  root.querySelectorAll<HTMLButtonElement>("[data-open-drive-files]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.dataset.openDriveFiles;
      const drivePath = btn.dataset.drivePath || "/content/drive/MyDrive";
      if (key) {
        const openDriveForVm = () => {
          if (state.editorPath && state.editorSession !== key) {
            clearEditorState();
          }
          state.consoleTarget = `session:${key}`;
          state.showFileBrowser = true;
          setActiveTab("console");
          void handleLoadFiles(drivePath, key);
        };
        if (state.editorPath && state.editorSession !== key && isEditorDirty()) {
          state.showFileBrowser = true;
          setActiveTab("console");
          requestEditorDiscardOrRun(
            t(
              `文件 ${state.editorPath} (${state.editorSession || ""}) 有未保存修改，确认放弃并打开 ${key} 的云盘？`,
              `Unsaved changes in ${state.editorPath} (${state.editorSession || ""}). Discard edits and open Drive on ${key}?`
            ),
            openDriveForVm
          );
          return;
        }
        openDriveForVm();
      }
    });
  });

  root.querySelectorAll<HTMLButtonElement>("[data-mount-drive]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.dataset.mountDrive;
      const ep = btn.dataset.driveEp || key;
      if (key && ep) void handleStartDriveMount(key, ep);
    });
  });

  root.querySelectorAll<HTMLButtonElement>("[data-mount-drive-ro]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.dataset.mountDriveRo;
      const ep = btn.dataset.driveEp || key;
      if (key && ep) void handleStartDriveMount(key, ep, true);
    });
  });

  root.querySelectorAll<HTMLButtonElement>("[data-unmount-drive]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.dataset.unmountDrive;
      const ep = btn.dataset.driveEp || key;
      if (key && ep) void handleUnmountDrive(key, ep);
    });
  });

  root.querySelectorAll<HTMLButtonElement>("[data-confirm-drive]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const jid = btn.dataset.confirmDrive;
      const ep = btn.dataset.driveEp || "";
      if (jid) void handleConfirmDriveMount(jid, ep);
    });
  });

  root.querySelectorAll<HTMLButtonElement>("[data-reopen-drive-auth]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const url = btn.dataset.reopenDriveAuth;
      if (url) void openExternalLink(url, "drive_auth");
    });
  });

  root.querySelectorAll<HTMLButtonElement>("[data-cancel-drive]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const jid = btn.dataset.cancelDrive || "";
      const ep = btn.dataset.driveEp || "";
      void handleCancelDriveMount(jid, ep);
    });
  });

  root.querySelectorAll<HTMLButtonElement>("[data-restart-kernel]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.dataset.restartKernel;
      if (key) void handleRestartKernel(key, false);
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-confirm-restart]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.dataset.confirmRestart;
      if (key) void handleRestartKernel(key, true);
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-cancel-restart]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.confirmRestartEndpoint = null;
      render();
    });
  });

  root.querySelectorAll<HTMLButtonElement>("[data-open-web]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const url = btn.dataset.openWeb;
      if (url) void openExternalLink(url);
    });
  });

  root.querySelectorAll<HTMLButtonElement>("[data-ask-stop]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.confirmingStopEndpoint = btn.dataset.askStop || null;
      state.confirmRestartEndpoint = null;
      render();
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-cancel-stop]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.confirmingStopEndpoint = null;
      render();
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-confirm-stop]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const ep = btn.dataset.confirmStop;
      if (ep) void handleStopAssignment(ep);
    });
  });
}

// Register handlers BEFORE connecting so no notification is missed.
app.ontoolinput = () => {
  if (!state.currentSnapshot && !isUserTyping()) render();
};

app.ontoolresult = (result) => {
  // H-19: Never clobber active #xterm-mount or #file-editor-textarea focus/undo on external tool results
  applySnapshotFromResult(result, isEditingInTerminalOrEditor());
};

app.onhostcontextchanged = (ctx) => {
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

app.onteardown = async () => {
  if (bootFallbackTimer !== null) {
    window.clearTimeout(bootFallbackTimer);
    bootFallbackTimer = null;
  }
  if (state.pollTimer !== null) {
    window.clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
  if (state.sniperPollTimer !== null) {
    window.clearInterval(state.sniperPollTimer);
    state.sniperPollTimer = null;
  }
  if (sniperLiveClockTimer !== null) {
    window.clearInterval(sniperLiveClockTimer);
    sniperLiveClockTimer = null;
  }
  if (pendingShutdownTimer !== null) {
    window.clearInterval(pendingShutdownTimer);
    pendingShutdownTimer = null;
  }
  stopConsolePolling();
  terminalPollEpoch++;
  resetTerminalWriteQueue();
  if (state.terminalId) {
    const tid = state.terminalId;
    state.terminalId = null;
    void app.callServerTool({ name: "app_terminal", arguments: { action: "close", term_id: tid } }).catch(() => {});
  }
  if (xtermResizeObserver) {
    xtermResizeObserver.disconnect();
    xtermResizeObserver = null;
  }
  if (state.toastTimer !== null) {
    window.clearTimeout(state.toastTimer);
    state.toastTimer = null;
  }
  if (state.copyTimer !== null) {
    window.clearTimeout(state.copyTimer);
    state.copyTimer = null;
  }
  return {};
};

async function init() {
  render();
  await app.connect();
  const ctx = app.getHostContext();
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  const savedLocale = state.currentSnapshot?.preferences?.ui_locale;
  if (ctx?.locale && savedLocale !== "zh" && savedLocale !== "en") {
    const det = setLocale(ctx.locale);
    if (det !== state.uiLocale) {
      state.uiLocale = det;
      render();
    }
  }
  if (!state.currentSnapshot) {
    bootFallbackTimer = window.setTimeout(() => {
      bootFallbackTimer = null;
      if (!state.currentSnapshot && !state.isRefreshing) {
        void refreshNow(false);
      }
    }, 1500);
  }
  syncPolling();
}

void init();
