// Antigravity-ColabHub Companion Extension (MV3 Service Worker)
// Strictly loopback-only communication with http://127.0.0.1:<port> using Bearer token.
// Zero cookie access. Zero external network calls.

const EXT_VERSION = "1.7.10";
const DEFAULT_BRIDGE_URL = "http://127.0.0.1:19731";
const ALARM_TICK = "colabhub_web_sniper_tick";
const ALARM_HEARTBEAT = "colabhub_web_sniper_heartbeat";
const LOCAL_BRIDGE_RE = /^http:\/\/127\.0\.0\.1(?::\d{1,5})?$/i;
const MIN_INTERVAL_SEC = 30; // Chrome MV3 alarms minimum is 0.5 minutes (30s)

const DEFAULT_CONFIG = {
  bridgeUrl: DEFAULT_BRIDGE_URL,
  bridgeToken: "",
  enabled: false,
  localTargets: "A100,L4",
  intervalSec: 30,
};

const DEFAULT_RUNTIME = {
  connectedToBridge: false,
  remoteWatching: false,
  remoteControlled: false,
  userStoppedManually: false,
  autoOpenedAt: 0,
  autoOpenedTabId: null,
  connectedAt: 0,
  remoteTargets: [],
  pausedHuman: false,
  pausedReason: "",
  awaitingResume: false,
  state: "idle",
  attempt: 0,
  pendingAttempt: null,
  tooManySessionsStreak: 0,
  currentTarget: "",
  tabUrl: "",
  lastMessage: "等待一键配对本地 Bridge（在 ColabHub 面板点击开始网页抢卡即可自动配对）",
  lastUpdatedAt: "",
  logs: [],
};

let tickInFlight = false;
let runGeneration = 0;
let pendingImmediateTick = false;
const PASSIVE_TABS_SESSION_KEY = "passiveUsageTabs";
const RECENT_CLOSED_TABS_SESSION_KEY = "recentClosedUsageTabs";
const TAB_CLOSED_DEDUP_WINDOW_MS = 10000;
const passiveUsageTabs = new Map();
const recentClosedUsageTabs = new Map();
let passiveTabsQueue = Promise.resolve();

function withPassiveTabsLock(fn) {
  const next = passiveTabsQueue.then(fn, fn);
  passiveTabsQueue = next.then(
    () => {},
    () => {}
  );
  return next;
}

function hasSessionStorage() {
  return Boolean(
    typeof chrome !== "undefined" &&
      chrome.storage &&
      chrome.storage.session &&
      typeof chrome.storage.session.get === "function" &&
      typeof chrome.storage.session.set === "function"
  );
}

async function _loadPassiveUsageTabsUnlocked() {
  if (hasSessionStorage()) {
    try {
      const data = await chrome.storage.session.get([PASSIVE_TABS_SESSION_KEY]);
      const obj = data && data[PASSIVE_TABS_SESSION_KEY];
      if (obj && typeof obj === "object") {
        passiveUsageTabs.clear();
        for (const [k, v] of Object.entries(obj)) {
          if (v && typeof v === "object") {
            const numKey = Number(k);
            passiveUsageTabs.set(Number.isFinite(numKey) && String(numKey) === k ? numKey : k, v);
          }
        }
      }
    } catch {}
  }
  return passiveUsageTabs;
}

async function _savePassiveUsageTabsUnlocked() {
  if (!hasSessionStorage()) return;
  try {
    const obj = {};
    for (const [k, v] of passiveUsageTabs.entries()) {
      obj[String(k)] = v;
    }
    await chrome.storage.session.set({ [PASSIVE_TABS_SESSION_KEY]: obj });
  } catch {}
}

async function loadPassiveUsageTabs() {
  return withPassiveTabsLock(() => _loadPassiveUsageTabsUnlocked());
}

async function savePassiveUsageTabs() {
  return withPassiveTabsLock(() => _savePassiveUsageTabsUnlocked());
}

async function setPassiveUsageTab(tabId, entry) {
  return withPassiveTabsLock(async () => {
    await _loadPassiveUsageTabsUnlocked();
    passiveUsageTabs.set(tabId, entry);
    await _savePassiveUsageTabsUnlocked();
  });
}

async function getPassiveUsageTab(tabId) {
  return withPassiveTabsLock(async () => {
    await _loadPassiveUsageTabsUnlocked();
    return passiveUsageTabs.get(tabId) || null;
  });
}

async function updatePassiveUsageTab(tabId, updater) {
  return withPassiveTabsLock(async () => {
    await _loadPassiveUsageTabsUnlocked();
    const prev = passiveUsageTabs.get(tabId) || null;
    const next = updater(prev);
    if (next) {
      passiveUsageTabs.set(tabId, next);
      await _savePassiveUsageTabsUnlocked();
    }
    return { prev, next };
  });
}

async function deletePassiveUsageTab(tabId) {
  return withPassiveTabsLock(async () => {
    await _loadPassiveUsageTabsUnlocked();
    const prev = passiveUsageTabs.get(tabId) || null;
    if (prev) {
      passiveUsageTabs.delete(tabId);
      await _savePassiveUsageTabsUnlocked();
    }
    return prev;
  });
}

async function getPassiveUsageTabsSnapshot() {
  return withPassiveTabsLock(async () => {
    await _loadPassiveUsageTabsUnlocked();
    return new Map(passiveUsageTabs);
  });
}

async function clearRecentClosedTab(tabKey) {
  const key = String(tabKey);
  recentClosedUsageTabs.delete(key);
  if (hasSessionStorage()) {
    try {
      const data = await chrome.storage.session.get([RECENT_CLOSED_TABS_SESSION_KEY]);
      const obj = data && data[RECENT_CLOSED_TABS_SESSION_KEY];
      if (obj && typeof obj === "object" && key in obj) {
        const nextObj = { ...obj };
        delete nextObj[key];
        await chrome.storage.session.set({ [RECENT_CLOSED_TABS_SESSION_KEY]: nextObj });
      }
    } catch {}
  }
}

async function claimTabClosedEvent(tabKey) {
  const key = String(tabKey);
  const nowMs = Date.now();
  // Synchronous in-memory claim FIRST (using local SW clock) so concurrent pagehide + tabs.onRemoved never race.
  const memPrev = recentClosedUsageTabs.get(key) || 0;
  if (memPrev > 0 && nowMs - memPrev < TAB_CLOSED_DEDUP_WINDOW_MS) {
    return false;
  }
  recentClosedUsageTabs.set(key, nowMs);
  if (hasSessionStorage()) {
    try {
      const data = await chrome.storage.session.get([RECENT_CLOSED_TABS_SESSION_KEY]);
      const obj = data && data[RECENT_CLOSED_TABS_SESSION_KEY];
      if (obj && typeof obj === "object") {
        const storedTs = Number(obj[key] || 0);
        if (storedTs > 0 && storedTs !== nowMs && nowMs - storedTs < TAB_CLOSED_DEDUP_WINDOW_MS) {
          recentClosedUsageTabs.set(key, storedTs);
          return false;
        }
      }
      const nextObj = {};
      for (const [k, ts] of recentClosedUsageTabs.entries()) {
        if (nowMs - ts < TAB_CLOSED_DEDUP_WINDOW_MS) {
          nextObj[k] = ts;
        } else {
          recentClosedUsageTabs.delete(k);
        }
      }
      await chrome.storage.session.set({ [RECENT_CLOSED_TABS_SESSION_KEY]: nextObj });
    } catch {}
  }
  return true;
}

async function forwardPassiveUsageEvent(payload) {
  try {
    const cfg = await getConfig();
    if (!String(cfg.bridgeToken || "").trim()) return;
    await callBridge("/api/usage-event", "POST", payload);
  } catch {}
}

if (chrome.tabs && chrome.tabs.onRemoved && typeof chrome.tabs.onRemoved.addListener === "function") {
  chrome.tabs.onRemoved.addListener((tabId) => {
    void (async () => {
      try {
        const rt = await getRuntime();
        const isOwnedRemoved =
          typeof rt.autoOpenedTabId === "number" && rt.autoOpenedTabId === tabId;
        const isPendingRemoved = Boolean(
          rt.pendingAttempt &&
            (rt.pendingAttempt.tabId === tabId ||
              (isOwnedRemoved && rt.pendingAttempt.tabId == null))
        );
        if (isOwnedRemoved || isPendingRemoved) {
          const patch = {};
          if (isOwnedRemoved) {
            patch.autoOpenedTabId = null;
            patch.autoOpenedAt = 0;
          }
          if (isPendingRemoved) {
            patch.pendingAttempt = null;
          }
          await updateRuntime(patch);
        }
      } catch {}
    })();

    const tabKey = String(tabId);
    const nowMs = Date.now();
    const memPrev = recentClosedUsageTabs.get(tabKey) || 0;
    if (memPrev > 0 && nowMs - memPrev < TAB_CLOSED_DEDUP_WINDOW_MS) {
      return;
    }
    void (async () => {
      const prev = await getPassiveUsageTab(tabId);
      if (!prev) return;
      const claimed = await claimTabClosedEvent(tabKey);
      if (!claimed) return;
      await deletePassiveUsageTab(tabId);
      await forwardPassiveUsageEvent({
        event: "tab_closed",
        reason: "tab_removed",
        tab_id: tabKey,
        hardware: prev.hardware || "GPU",
        is_cpu: Boolean(prev.is_cpu),
        title: prev.title || "",
        tab_url: prev.tab_url || "",
        connected_ts: prev.connected_ts || nowMs,
        ts: nowMs,
      });
    })();
  });
}

async function getConfig() {
  const data = await chrome.storage.local.get(["config"]);
  return { ...DEFAULT_CONFIG, ...(data.config || {}) };
}

async function setConfig(patch) {
  const next = { ...(await getConfig()), ...patch };
  await chrome.storage.local.set({ config: next });
  return next;
}

async function getRuntime() {
  const data = await chrome.storage.local.get(["runtime"]);
  return { ...DEFAULT_RUNTIME, ...(data.runtime || {}) };
}

async function updateRuntime(patch, logLine = "") {
  const cur = await getRuntime();
  const logs = Array.isArray(cur.logs) ? [...cur.logs] : [];
  if (logLine) {
    const ts = new Date().toLocaleTimeString([], { hour12: false });
    logs.unshift(`[${ts}] ${logLine}`);
    if (logs.length > 40) logs.length = 40;
  }
  const next = {
    ...cur,
    ...patch,
    lastUpdatedAt: new Date().toISOString(),
    logs,
  };
  await chrome.storage.local.set({ runtime: next });
  return next;
}

function normalizeBridgeUrl(raw) {
  const cleaned = String(raw || DEFAULT_BRIDGE_URL).trim().replace(/\/+$/, "");
  if (!LOCAL_BRIDGE_RE.test(cleaned)) {
    throw new Error("Bridge 地址仅允许 http://127.0.0.1:<端口>");
  }
  return cleaned;
}

async function callBridge(path, method = "GET", body = null) {
  const cfg = await getConfig();
  const baseUrl = normalizeBridgeUrl(cfg.bridgeUrl);
  const token = String(cfg.bridgeToken || "").trim();
  if (!token && path !== "/health") {
    throw new Error("请先填入 ColabHub 面板提供的 Bridge Token");
  }
  const headers = { "Content-Type": "application/json" };
  if (token) headers["Authorization"] = `Bearer ${token}`;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 5000);
  try {
    const res = await fetch(`${baseUrl}${path}`, {
      method,
      headers,
      body: body ? JSON.stringify(body) : undefined,
      signal: controller.signal,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(data.error || `HTTP ${res.status}`);
      err.status = res.status;
      throw err;
    }
    return data;
  } finally {
    clearTimeout(timer);
  }
}

function isBridgeAuthError(err) {
  if (!err) return false;
  if (Number(err.status) === 401) return true;
  const msg = String(err.message || err || "");
  return /\b401\b|unauthorized|invalid\s+token/i.test(msg);
}

function isNotebookColabUrl(url) {
  const u = String(url || "");
  if (!u.startsWith("https://colab.research.google.com/")) return false;
  return (
    u.includes("/drive/") ||
    u.includes("/github/") ||
    u.includes("/gist/") ||
    u.includes("/notebooks/") ||
    u.includes("/notebook") ||
    u.includes("#fileId=") ||
    u.includes("#scrollTo=")
  );
}

async function findColabTab(preferredTabId = null, opts = {}) {
  const tabs = await chrome.tabs.query({ url: "https://colab.research.google.com/*" });
  if (!tabs || tabs.length === 0) return null;
  const liveTabs = tabs.filter((t) => !t.discarded && typeof t.id === "number");
  const pool = liveTabs.length > 0 ? liveTabs : tabs;
  const nbTabs = pool.filter((t) => isNotebookColabUrl(t.url));
  const preferred = nbTabs.length > 0 ? nbTabs : pool;
  if (opts && opts.preferActive) {
    return preferred.find((t) => t.active) || preferred[0] || null;
  }
  if (typeof preferredTabId === "number") {
    const owned = preferred.find((t) => t.id === preferredTabId);
    if (owned) return owned;
  }
  // Prefer an idle/disconnected tab (especially scratch Untitled notebooks) over stealing a user's active working tab
  const passiveMap = await getPassiveUsageTabsSnapshot();
  const isIdle = (t) => typeof t.id !== "number" || !passiveMap.has(t.id);
  const isScratch = (t) =>
    /^(?:copy\s+of\s+)?(?:untitled|未命名|无标题|無標題)\d*(?:\.ipynb)?\b/i.test(
      String(t.title || "").trim()
    );
  const idleScratch = preferred.find((t) => isIdle(t) && isScratch(t));
  if (idleScratch) return idleScratch;
  const idleBackground = preferred.find((t) => isIdle(t) && !t.active);
  if (idleBackground) return idleBackground;
  const idleAny = preferred.find((t) => isIdle(t));
  if (idleAny) return idleAny;
  return preferred.find((t) => !t.active) || preferred[0] || null;
}

function isColabOriginUrl(url) {
  return String(url || "").startsWith("https://colab.research.google.com/");
}

function isTabLoadingColab(tab) {
  return Boolean(
    tab &&
      tab.status === "loading" &&
      (isColabOriginUrl(tab.url) || isColabOriginUrl(tab.pendingUrl))
  );
}

async function waitForTabComplete(tabId, timeoutMs = 12000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const t = await chrome.tabs.get(tabId);
      if (t && t.status === "complete" && isNotebookColabUrl(t.url)) {
        await new Promise((r) => setTimeout(r, 1500));
        return t;
      }
      if (t && t.status === "complete" && !isColabOriginUrl(t.url)) {
        // Brief grace period in case a fast redirect back to Colab is still firing
        await new Promise((r) => setTimeout(r, 800));
        const t2 = await chrome.tabs.get(tabId);
        if (t2 && t2.status === "complete" && !isColabOriginUrl(t2.url)) {
          return t2;
        }
      }
    } catch {
      return null;
    }
    await new Promise((r) => setTimeout(r, 400));
  }
  try {
    return await chrome.tabs.get(tabId);
  } catch {
    return null;
  }
}

async function ensureNotebookColabTab() {
  const rt = await getRuntime();
  // 1. ALWAYS check our dedicated sniper-owned tab FIRST so Web Sniper reuses its own tab
  //    instead of hijacking whichever Colab notebook tab the user just focused!
  if (typeof rt.autoOpenedTabId === "number") {
    try {
      const tracked = await chrome.tabs.get(rt.autoOpenedTabId);
      if (tracked && typeof tracked.id === "number") {
        if (!isColabOriginUrl(tracked.url)) {
          if (isTabLoadingColab(tracked)) {
            const settled = (await waitForTabComplete(tracked.id, 6000)) || tracked;
            if (!isColabOriginUrl(settled.url) && !isTabLoadingColab(settled)) {
              return { loginRedirected: true, tab: settled };
            }
            if (isColabOriginUrl(settled.url)) {
              return { ...settled, sniperOwned: true };
            }
          } else {
            return { loginRedirected: true, tab: tracked };
          }
        } else if (isNotebookColabUrl(tracked.url)) {
          return { ...tracked, sniperOwned: true };
        } else if (
          tracked.status === "loading" ||
          String(tracked.url || "").includes("#create=true")
        ) {
          const done = (await waitForTabComplete(tracked.id, 10000)) || tracked;
          if (done && !isColabOriginUrl(done.url) && !isTabLoadingColab(done)) {
            return { loginRedirected: true, tab: done };
          }
          if (done && isNotebookColabUrl(done.url)) {
            return { ...done, sniperOwned: true };
          }
        }
      }
    } catch {
      const deadTabId = rt.autoOpenedTabId;
      const clearPatch = { autoOpenedTabId: null, autoOpenedAt: 0 };
      if (
        rt.pendingAttempt &&
        (rt.pendingAttempt.tabId === deadTabId || rt.pendingAttempt.tabId == null)
      ) {
        clearPatch.pendingAttempt = null;
      }
      await updateRuntime(clearPatch);
      rt.autoOpenedTabId = null;
      rt.autoOpenedAt = 0;
      if ("pendingAttempt" in clearPatch) rt.pendingAttempt = null;
    }
  }

  // 2. Fall back to existing Colab tabs, preferring idle/disconnected tabs over active working notebooks
  const existing = await findColabTab(rt.autoOpenedTabId);
  let existingBusy = false;
  if (existing && typeof existing.id === "number") {
    if (isNotebookColabUrl(existing.url)) {
      const passiveMap = await getPassiveUsageTabsSnapshot();
      existingBusy = passiveMap.has(existing.id);
      if (!existingBusy) {
        return { ...existing, sniperOwned: existing.id === rt.autoOpenedTabId };
      }
      // Existing notebook is actively running another workload; fall through to open a fresh dedicated sniper tab
    } else if (existing.status === "loading" || String(existing.url || "").includes("#create=true")) {
      // Never spawn duplicate Untitled*.ipynb tabs while an existing Colab tab is still redirecting/loading
      const done = (await waitForTabComplete(existing.id, 10000)) || existing;
      if (done && !isColabOriginUrl(done.url) && !isTabLoadingColab(done)) {
        return { loginRedirected: true, tab: done };
      }
      return done;
    }
  }

  const fallbackExisting = existingBusy ? null : existing;
  const now = Date.now();
  // Avoid spawning multiple tabs if we just auto-opened one within the last 90 seconds
  if (rt.autoOpenedAt && now - Number(rt.autoOpenedAt) < 90000) {
    return fallbackExisting;
  }
  try {
    await updateRuntime(
      { autoOpenedAt: now, state: "opening_tab", lastMessage: "正在 Chrome 自动打开新的 Colab 笔记本页..." },
      "未检测到可用的空闲 Colab 笔记本页，自动新建专用抢卡标签页"
    );
    const created = await chrome.tabs.create({
      url: "https://colab.research.google.com/#create=true",
      active: false,
    });
    if (!created || typeof created.id !== "number") {
      return fallbackExisting;
    }
    await updateRuntime({ autoOpenedTabId: created.id });
    const settled = (await waitForTabComplete(created.id, 12000)) || created;
    if (settled && !isColabOriginUrl(settled.url) && !isTabLoadingColab(settled)) {
      return { loginRedirected: true, tab: settled };
    }
    return settled ? { ...settled, sniperOwned: true } : fallbackExisting;
  } catch {
    return fallbackExisting;
  }
}

async function sendAttemptWithInjectFallback(tabId, payload) {
  try {
    return await chrome.tabs.sendMessage(tabId, payload);
  } catch (err) {
    const msg = String(err?.message || err || "");
    if (msg.includes("Receiving end does not exist") || msg.includes("Could not establish connection")) {
      await chrome.scripting.executeScript({
        target: { tabId },
        files: ["content.js"],
      });
      await new Promise((r) => setTimeout(r, 250));
      return await chrome.tabs.sendMessage(tabId, payload);
    }
    throw err;
  }
}

async function scheduleNextAlarm(seconds) {
  const clamped = Math.max(MIN_INTERVAL_SEC, Math.min(300, Number(seconds) || 30));
  const jitter = clamped * (0.95 + Math.random() * 0.15);
  await chrome.alarms.create(ALARM_TICK, {
    delayInMinutes: Math.max(0.5, jitter / 60),
  });
}

async function ensureIdleHeartbeatAlarm() {
  const cfg = await getConfig();
  if (cfg.bridgeToken) {
    await chrome.alarms.create(ALARM_HEARTBEAT, { periodInMinutes: 1 });
  } else {
    await chrome.alarms.clear(ALARM_HEARTBEAT);
  }
}

async function runIdleHeartbeat() {
  if (tickInFlight) return;
  const cfg = await getConfig();
  const startToken = String(cfg.bridgeToken || "").trim();
  if (!startToken) return;
  const myGen = runGeneration;
  const checkNotStale = async () => {
    if (myGen !== runGeneration) return null;
    const latestCfg = await getConfig();
    if (myGen !== runGeneration) return null;
    if (String(latestCfg.bridgeToken || "").trim() !== startToken) return null;
    return latestCfg;
  };
  try {
    const remoteState = await callBridge("/api/state", "GET");
    if (tickInFlight) return;
    const curCfg = await checkNotStale();
    if (!curCfg || tickInFlight) return;
    const curRt = await getRuntime();
    if (myGen !== runGeneration || tickInFlight) return;
    await updateRuntime({
      connectedToBridge: true,
      remoteWatching: Boolean(remoteState.watching),
      remoteTargets: Array.isArray(remoteState.targets) ? remoteState.targets : [],
      pausedHuman: Boolean(remoteState.paused_human),
      pausedReason: remoteState.paused_reason || "",
    });
    // Remote stop from Antigravity dashboard
    if (curCfg.enabled && curRt.remoteControlled && !remoteState.watching) {
      runGeneration += 1;
      pendingImmediateTick = false;
      await setConfig({ enabled: false });
      await chrome.alarms.clear(ALARM_TICK);
      await updateRuntime(
        {
          remoteControlled: false,
          state: "idle",
          pendingAttempt: null,
          currentTarget: "",
          tabUrl: "",
          lastMessage: "ColabHub 面板已停止监听，扩展已同步停止",
        },
        "收到 ColabHub 面板停止信号，自动停止网页抢卡"
      );
      return;
    }
    // Remote auto-start from Antigravity dashboard when user clicked Start there
    const recentlyConnected =
      curRt.state === "connected" && Date.now() - Number(curRt.connectedAt || 0) < 90000;
    if (
      remoteState.watching &&
      !curCfg.enabled &&
      !remoteState.paused_human &&
      !remoteState.acquired &&
      !remoteState.adopting &&
      !recentlyConnected &&
      !curRt.userStoppedManually
    ) {
      runGeneration += 1;
      await setConfig({ enabled: true });
      await scheduleNextAlarm(remoteState.interval_seconds || curCfg.intervalSec);
      await updateRuntime(
        {
          remoteControlled: true,
          awaitingResume: false,
          pausedHuman: false,
          state: "sniping",
          connectedAt: 0,
          attempt: 0,
          pendingAttempt: null,
          autoOpenedAt: 0,
          lastMessage: "收到 ColabHub 面板开抢信号，自动启动网页抢卡",
        },
        "检测到 ColabHub 面板启动监听，自动开始网页抢卡"
      );
      void syncAndRunTick(true);
      return;
    }
    if (!remoteState.watching && curRt.userStoppedManually) {
      await updateRuntime({ userStoppedManually: false });
    }
    // If paused awaiting human verification and user clicked "Resume" in Antigravity, auto-resume!
    if (curRt.awaitingResume && !remoteState.paused_human && remoteState.watching) {
      runGeneration += 1;
      await setConfig({ enabled: true });
      await scheduleNextAlarm(curCfg.intervalSec);
      await updateRuntime(
        { awaitingResume: false, pausedHuman: false, remoteControlled: true, state: "sniping", connectedAt: 0, lastMessage: "已收到 Antigravity 恢复信号，继续网页抢卡" },
        "收到 Antigravity 验证完成信号，自动恢复抢卡"
      );
      void syncAndRunTick(true);
      return;
    }
    if (tickInFlight) return;
    const freshCfg = await checkNotStale();
    if (!freshCfg || tickInFlight) return;
    const freshRt = await getRuntime();
    if (myGen !== runGeneration || tickInFlight) return;
    const hbState = freshCfg.enabled
      ? "sniping"
      : freshRt.pausedHuman
      ? "paused_human"
      : freshRt.state === "connected"
      ? "connected"
      : "idle";
    const hbPayload = {
      state: hbState,
      attempt: freshRt.attempt || 0,
      heartbeat_only: true,
      extension_version: EXT_VERSION,
      message: freshRt.lastMessage || (freshCfg.enabled ? "运行中" : "已连接（待机）"),
    };
    if (freshCfg.enabled) {
      if (freshRt.currentTarget) hbPayload.current_target = freshRt.currentTarget;
      if (freshRt.tabUrl) hbPayload.tab_url = freshRt.tabUrl;
    }
    await callBridge("/api/heartbeat", "POST", hbPayload);
  } catch (err) {
    const curCfg = await checkNotStale();
    if (!curCfg) return;
    if (isBridgeAuthError(err)) {
      const authMsg = "桥接 Token 已失效或轮换，请在 ColabHub 面板重新配对";
      if (curCfg.enabled) {
        runGeneration += 1;
        pendingImmediateTick = false;
        await setConfig({ enabled: false });
        await chrome.alarms.clear(ALARM_TICK);
      }
      await updateRuntime(
        {
          connectedToBridge: false,
          remoteWatching: false,
          remoteControlled: false,
          state: "idle",
          pendingAttempt: null,
          lastMessage: authMsg,
        },
        authMsg
      );
      return;
    }
    await updateRuntime({ connectedToBridge: false });
  }
}

async function syncAndRunTick(forceAttempt = false) {
  if (tickInFlight) {
    if (forceAttempt) pendingImmediateTick = true;
    return;
  }
  tickInFlight = true;
  const myGen = runGeneration;
  const isStale = () => myGen !== runGeneration;
  try {
    let cfg = await getConfig();
    let remoteState = null;
    try {
      remoteState = await callBridge("/api/state", "GET");
      if (isStale()) return;
      await updateRuntime({
        connectedToBridge: true,
        remoteWatching: Boolean(remoteState.watching),
        remoteTargets: Array.isArray(remoteState.targets) ? remoteState.targets : [],
        pausedHuman: Boolean(remoteState.paused_human),
        pausedReason: remoteState.paused_reason || "",
      });
    } catch (err) {
      if (isStale()) return;
      if (isBridgeAuthError(err)) {
        const authMsg = "桥接 Token 已失效或轮换，请在 ColabHub 面板重新配对";
        await setConfig({ enabled: false });
        if (myGen === runGeneration) {
          await chrome.alarms.clear(ALARM_TICK);
        }
        await updateRuntime(
          {
            connectedToBridge: false,
            remoteWatching: false,
            remoteControlled: false,
            state: "idle",
            pendingAttempt: null,
            currentTarget: "",
            tabUrl: "",
            lastMessage: authMsg,
          },
          `鉴权失败（HTTP 401），已自动停止抢卡：${authMsg}`
        );
        return;
      }
      await updateRuntime(
        { connectedToBridge: false, lastMessage: `未连接 ColabHub: ${err.message}` },
        forceAttempt ? `连接 ColabHub 失败: ${err.message}` : ""
      );
      if (!cfg.enabled) return;
    }

    if (isStale()) return;
    // Re-check enabled flag in case STOP_SNIPER arrived during bridge fetch
    cfg = await getConfig();
    if (!cfg.enabled) {
      if (myGen === runGeneration) {
        await chrome.alarms.clear(ALARM_TICK);
      }
      return;
    }

    if (remoteState && remoteState.paused_human) {
      await updateRuntime(
        {
          state: "paused_human",
          pausedHuman: true,
          awaitingResume: true,
          lastMessage: "等待人工在 Chrome 完成登录或验证（完成后可在任一端继续）",
        },
        "检测到人工验证暂停状态，等待验证完成"
      );
      // Keep polling every 30s so resuming from Antigravity wakes the extension automatically
      if (!isStale()) await scheduleNextAlarm(30);
      return;
    }

    // Honor scheduled_start_at from Antigravity panel
    if (remoteState && remoteState.scheduled_start_at) {
      const schedMs = Date.parse(remoteState.scheduled_start_at);
      if (Number.isFinite(schedMs) && schedMs > Date.now() + 2000) {
        const remSec = Math.ceil((schedMs - Date.now()) / 1000);
        await updateRuntime({
          state: "scheduled",
          lastMessage: `等待预约开抢时间（约 ${remSec}s 后开始）`,
        });
        if (!isStale()) {
          await scheduleNextAlarm(Math.min(300, Math.max(MIN_INTERVAL_SEC, remSec)));
        }
        return;
      }
    }

    if (remoteState && remoteState.acquired) {
      if (isStale()) return;
      await setConfig({ enabled: false });
      if (myGen === runGeneration) {
        await chrome.alarms.clear(ALARM_TICK);
      }
      await updateRuntime(
        {
          remoteControlled: false,
          state: "connected",
          connectedAt: Date.now(),
          pendingAttempt: null,
          currentTarget: "",
          tabUrl: "",
          awaitingResume: false,
          lastMessage: "ColabHub 已完成实例接管，自动停止抢卡",
        },
        "ColabHub 已接管目标算力，停止后续轮询"
      );
      return;
    }

    if (remoteState && remoteState.adopting) {
      if (isStale()) return;
      await updateRuntime({
        state: "adopting",
        lastMessage: "正在接管新实例，等待确认...",
      });
      if (!isStale()) {
        await chrome.alarms.create(ALARM_TICK, {
          delayInMinutes: 8 / 60,
        });
      }
      return;
    }

    // If started remotely from ColabHub dashboard and the user clicked Stop there, stop synchronously!
    const rtNow = await getRuntime();
    if (remoteState && !remoteState.watching && rtNow.remoteControlled) {
      if (isStale()) return;
      await setConfig({ enabled: false });
      if (myGen === runGeneration) {
        await chrome.alarms.clear(ALARM_TICK);
      }
      await updateRuntime(
        {
          remoteControlled: false,
          state: "idle",
          pendingAttempt: null,
          currentTarget: "",
          tabUrl: "",
          lastMessage: "ColabHub 面板已停止监听，扩展已同步停止",
        },
        "收到 ColabHub 面板停止信号，停止抢卡"
      );
      return;
    }

    const tabResult = await ensureNotebookColabTab();
    if (isStale()) return;
    const isLoginRedirected = Boolean(
      (tabResult && tabResult.loginRedirected) ||
        (tabResult &&
          typeof tabResult.id === "number" &&
          !isColabOriginUrl(tabResult.url) &&
          !isTabLoadingColab(tabResult))
    );
    if (isLoginRedirected) {
      const redirectedTab = tabResult.loginRedirected ? tabResult.tab : tabResult;
      const loginMsg =
        "自动打开的 Colab 标签页已重定向至 Google 登录页（Chrome 未登录 Google 账号），已安全暂停等待您完成登录";
      await setConfig({ enabled: false });
      if (myGen === runGeneration) {
        await chrome.alarms.clear(ALARM_TICK);
      }
      await updateRuntime(
        {
          state: "paused_human",
          pendingAttempt: null,
          pausedHuman: true,
          awaitingResume: true,
          pausedReason: "login_required",
          tabUrl: redirectedTab?.url || "",
          lastMessage: loginMsg,
        },
        `安全暂停（需要登录）：${loginMsg}`
      );
      try {
        await callBridge("/api/pause_human", "POST", {
          reason: "login_required",
          message: loginMsg,
          tab_url: redirectedTab?.url || "",
        });
      } catch {}
      await ensureIdleHeartbeatAlarm();
      chrome.notifications.create({
        type: "basic",
        iconUrl: "icons/icon128.png",
        title: "ColabHub 需要登录 Google 账号",
        message: loginMsg,
      });
      return;
    }
    const tab = tabResult;
    if (!tab || typeof tab.id !== "number") {
      // Check if user's active tab is stuck on Google login page
      let loginHint = "未找到已打开的 colab.research.google.com 笔记本标签页";
      try {
        const activeTabs = await chrome.tabs.query({ active: true, currentWindow: true });
        if (activeTabs?.[0]?.url && activeTabs[0].url.includes("accounts.google.com")) {
          loginHint = "检测到当前位于 Google 登录页，请完成登录后打开 Colab 笔记本";
        }
      } catch {}
      await updateRuntime(
        { state: "waiting_tab", lastMessage: loginHint },
        "请先在 Chrome 打开一个已登录的 Colab 笔记本页面"
      );
      if (!isStale()) await scheduleNextAlarm(cfg.intervalSec);
      return;
    }

    const targets =
      remoteState && Array.isArray(remoteState.targets) && remoteState.targets.length > 0
        ? remoteState.targets
        : String(cfg.localTargets || "A100")
            .split(/[,;\s>]+/)
            .map((s) => s.trim())
            .filter(Boolean);

    const curRt = await getRuntime();
    const prevAttempt = curRt.attempt || 0;
    const pendingPrev =
      curRt.pendingAttempt && Number(curRt.pendingAttempt.attempt) > 0
        ? {
            attempt: Number(curRt.pendingAttempt.attempt),
            target: String(curRt.pendingAttempt.target || ""),
            tabId:
              typeof curRt.pendingAttempt.tabId === "number"
                ? curRt.pendingAttempt.tabId
                : null,
          }
        : null;
    const nextAttempt = prevAttempt + 1;
    const targetHw = targets[(nextAttempt - 1) % Math.max(1, targets.length)] || "A100";
    const highMem = Boolean(remoteState && remoteState.high_mem);

    // Background-tab WebSocket false-disconnect guard:
    // Only trigger when the bridge is actively watching and confirmed a newly allocated matching GPU.
    if (remoteState && remoteState.watching && remoteState.backend_has_new_gpu) {
      let pageProbe = null;
      try {
        pageProbe = await sendAttemptWithInjectFallback(tab.id, {
          type: "COLABHUB_PROBE_STATE",
          attempt: prevAttempt,
        });
      } catch {}
      if (isStale()) return;
      const newHws = Array.isArray(remoteState.backend_new_hardwares)
        ? remoteState.backend_new_hardwares
        : [];
      const backendHws = Array.isArray(remoteState.backend_active_hardwares)
        ? remoteState.backend_active_hardwares
        : [];
      const liveGpu =
        newHws.find((h) => h && h !== "CPU") ||
        backendHws.find((h) => h && h !== "CPU") ||
        targetHw;
      const isFalseDisconnect = Boolean(
        pageProbe &&
          !pageProbe.connected &&
          !pageProbe.connecting &&
          (pageProbe.looksDisconnected || ((pageProbe.pageHidden || !tab.active) && prevAttempt > 0))
      );
      if (isFalseDisconnect) {
        await setConfig({ enabled: false });
        if (myGen === runGeneration) {
          await chrome.alarms.clear(ALARM_TICK);
        }
        await updateRuntime(
          {
            state: "connected",
            connectedAt: Date.now(),
            pendingAttempt: null,
            currentTarget: "",
            tabUrl: "",
            awaitingResume: false,
            attempt: nextAttempt,
            lastMessage: `检测到后台标签页 WebSocket 假断连，后端云端 ${liveGpu} 已在运行，直接通知接管`,
          },
          `识别后台假断连：云端 ${liveGpu} 已存活计费，跳过重复抢卡并通知 ColabHub 接管`
        );
        try {
          await callBridge("/api/acquired", "POST", {
            gpu_hint: liveGpu,
            ws_detached: true,
            tab_url: tab.url || "",
            message: `Background tab WebSocket false-disconnect detected; backend ${liveGpu} is alive`,
          });
        } catch {}
        return;
      }
    }

    try {
      const backendHints = remoteState
        ? {
            watching: Boolean(remoteState.watching),
            activeCount: Number(remoteState.backend_active_count || 0),
            activeHardwares: Array.isArray(remoteState.backend_active_hardwares)
              ? remoteState.backend_active_hardwares
              : [],
            newHardwares: Array.isArray(remoteState.backend_new_hardwares)
              ? remoteState.backend_new_hardwares
              : [],
            downgradedHardwares: Array.isArray(remoteState.backend_downgraded_hardwares)
              ? remoteState.backend_downgraded_hardwares
              : [],
            hasNewGpu: Boolean(remoteState.backend_has_new_gpu),
          }
        : null;
      const isSniperOwnedTab = Boolean(
        tab.sniperOwned ||
          (typeof curRt.autoOpenedTabId === "number" && tab.id === curRt.autoOpenedTabId)
      );
      const allowPreexistingDelete = Boolean(
        isSniperOwnedTab || (pendingPrev && pendingPrev.tabId === tab.id)
      );
      const reply = await sendAttemptWithInjectFallback(tab.id, {
        type: "COLABHUB_RUN_ATTEMPT",
        target: targetHw,
        highMem,
        allowedTargets: targets,
        backendHints,
        attempt: nextAttempt,
        sniperOwnedTab: isSniperOwnedTab,
        allowPreexistingDelete,
      });

      if (isStale()) return;
      // Re-check enabled flag after async content-script work so STOP_SNIPER is never resurrected
      const latestCfg = await getConfig();
      if (!latestCfg.enabled) {
        if (myGen === runGeneration) {
          await chrome.alarms.clear(ALARM_TICK);
        }
        return;
      }

      if (!reply || !reply.status) {
        throw new Error("页面脚本未返回状态，请刷新 Colab 标签页后重试");
      }

      if (reply.status === "foreign_busy_tab") {
        // Protect user's pre-existing working tab: mark it busy so future ticks skip it and spawn a dedicated sniper tab
        await setPassiveUsageTab(tab.id, {
          hardware: String(reply.hardware || "GPU"),
          is_cpu: String(reply.hardware || "").toUpperCase() === "CPU",
          title: String(tab.title || ""),
          tab_url: String(tab.url || ""),
          connected_ts: Date.now(),
        });
        await updateRuntime(
          {
            autoOpenedAt: 0,
            state: "sniping",
            lastMessage:
              reply.message || "检测到当前标签页正在运行其他实例，已保护未断开，下轮将改用专用标签页",
          },
          reply.message || "保护用户工作标签页，下轮自动改用专用抢卡标签页"
        );
        if (!isStale()) await scheduleNextAlarm(MIN_INTERVAL_SEC);
        return;
      }

      if (reply.status === "paused_human") {
        await setConfig({ enabled: false });
        if (myGen === runGeneration) {
          await chrome.alarms.clear(ALARM_TICK);
        }
        await updateRuntime(
          {
            state: "paused_human",
            pendingAttempt: null,
            pausedHuman: true,
            awaitingResume: true,
            pausedReason: reply.reason || "captcha_or_login",
            currentTarget: targetHw,
            tabUrl: tab.url || "",
            lastMessage: reply.message || "检测到登录或人机验证，已自动暂停",
          },
          `安全暂停：${reply.message || reply.reason}`
        );
        try {
          await callBridge("/api/pause_human", "POST", {
            reason: reply.reason || "captcha_or_login",
            message: reply.message || "Colab 网页端需要人工处理登录或验证",
            tab_url: tab.url || "",
          });
        } catch {}
        await ensureIdleHeartbeatAlarm();
        chrome.notifications.create({
          type: "basic",
          iconUrl: "icons/icon128.png",
          title: "ColabHub 需要人工验证",
          message: reply.message || "请在 Chrome 的 Colab 标签页手动完成登录或验证。",
        });
        return;
      }

      if (reply.status === "connected") {
        await setConfig({ enabled: false });
        if (myGen === runGeneration) {
          await chrome.alarms.clear(ALARM_TICK);
        }
        await updateRuntime(
          {
            state: "connected",
            connectedAt: Date.now(),
            pendingAttempt: null,
            tooManySessionsStreak: 0,
            currentTarget: "",
            tabUrl: "",
            awaitingResume: false,
            attempt: nextAttempt,
            lastMessage: reply.message || "网页端已连上算力，已通知 ColabHub 自动接管",
          },
          `网页端已连上算力（${reply.gpuHint || targetHw}），已通知 ColabHub 接管`
        );
        try {
          await callBridge("/api/acquired", "POST", {
            gpu_hint: reply.gpuHint || targetHw,
            tab_url: tab.url || "",
            message: reply.message || "Colab Web runtime connected",
          });
        } catch (err) {
          await updateRuntime({}, `通知 ColabHub 失败（可点击面板立即接管）: ${err.message}`);
        }
        return;
      }

      const interval = Number(remoteState?.interval_seconds || latestCfg.intervalSec || 30);
      const replyStatusLower = String(reply.status || "").toLowerCase();
      const isWaiting = replyStatusLower === "waiting";
      const isDowngraded = replyStatusLower === "downgraded";
      const isTooMany = replyStatusLower === "too_many_sessions";
      // Downgrade / too-many-sessions resolving an in-flight previous attempt should reuse its attempt number
      // instead of double-counting a miss for both round N and round N+1.
      const resolvesPending = (isDowngraded || isTooMany) && Boolean(pendingPrev);
      const effAttempt =
        isWaiting || resolvesPending ? (pendingPrev ? pendingPrev.attempt : Math.max(1, prevAttempt)) : nextAttempt;
      const effTarget =
        isWaiting || resolvesPending
          ? (pendingPrev && pendingPrev.target) || curRt.currentTarget || targetHw
          : targetHw;
      const isExplicitMiss =
        reply.outcome === "miss" ||
        ["no_gpu", "failed", "unavailable", "miss", "downgraded", "too_many_sessions"].includes(
          replyStatusLower
        );

      // If previous round was waiting for async Colab allocation and did not connect
      // (either a stale backend error dialog appeared or Colab quietly returned to disconnected),
      // emit `previous_miss` so heatmap & full per-chip archive accurately record that miss.
      let prevMissPayload = null;
      if (!isWaiting && !resolvesPending && (reply.previousMiss || pendingPrev)) {
        const pmAttempt = pendingPrev ? pendingPrev.attempt : Math.max(1, effAttempt - 1);
        const pmTarget = (pendingPrev && pendingPrev.target) || effTarget;
        if (pmAttempt > 0 && pmTarget) {
          prevMissPayload = {
            attempt: pmAttempt,
            target: pmTarget,
            reason:
              (reply.previousMiss && reply.previousMiss.reason) ||
              "上一轮分配未成功（Colab 已回到未连接状态）",
            is_quota: Boolean(reply.previousMiss && reply.previousMiss.isQuota),
          };
        }
      }

      const nextPending = isWaiting
        ? pendingPrev && pendingPrev.tabId === tab.id
          ? pendingPrev
          : { attempt: effAttempt, target: effTarget, tabId: tab.id }
        : replyStatusLower === "attempting"
        ? { attempt: effAttempt, target: effTarget, tabId: tab.id }
        : null;

      if (prevMissPayload) {
        await updateRuntime(
          {},
          `第 ${prevMissPayload.attempt} 轮 (${prevMissPayload.target}) 未获分配: ${prevMissPayload.reason}`
        );
      }

      let hbResp = null;
      try {
        const hbBody = {
          state: "sniping",
          reply_status: replyStatusLower || "attempting",
          attempt: effAttempt,
          current_target: effTarget,
          tab_url: tab.url || "",
          extension_version: EXT_VERSION,
          message: reply.message || `第 ${effAttempt} 轮尝试 ${effTarget}`,
        };
        if (isExplicitMiss) {
          hbBody.outcome = "miss";
        }
        if (isDowngraded || isTooMany) {
          hbBody.cleanup_downgraded = true;
          if (reply.downgradedTo) hbBody.downgraded_to = String(reply.downgradedTo);
          if (reply.released || reply.releasedCurrentTab) hbBody.released_in_browser = true;
          if (Number(reply.autoCleanedSessions || 0) > 0) {
            hbBody.auto_cleaned_sessions = Number(reply.autoCleanedSessions);
          }
          if (isTooMany) hbBody.too_many_sessions = true;
        }
        if (prevMissPayload) {
          hbBody.previous_miss = prevMissPayload;
        }
        hbResp = await callBridge("/api/heartbeat", "POST", hbBody);
      } catch {}

      if (isStale()) return;

      // Smart auto-recovery vs. safe pause for Colab "会话太多 / Too many sessions":
      if (isTooMany) {
        const browserCleaned = Number(reply.autoCleanedSessions || 0);
        const backendRecovered = Number(hbResp?.recovered_downgraded || 0);
        const recoveredAny =
          browserCleaned > 0 || backendRecovered > 0 || Boolean(reply.releasedCurrentTab);
        const prevStreak = Number(curRt.tooManySessionsStreak || 0);
        const nextStreak = recoveredAny ? 0 : prevStreak + 1;

        if (!recoveredAny && nextStreak >= 2) {
          const pauseMsg =
            "Colab 持续提示「会话太多」，且未发现可自动清理的降级或临时会话（仅剩您自定义的命名会话），请在 Chrome 点击「管理会话」确认清理后继续";
          await setConfig({ enabled: false });
          if (myGen === runGeneration) {
            await chrome.alarms.clear(ALARM_TICK);
          }
          await updateRuntime(
            {
              state: "paused_human",
              pendingAttempt: null,
              tooManySessionsStreak: nextStreak,
              pausedHuman: true,
              awaitingResume: true,
              pausedReason: "too_many_sessions",
              attempt: effAttempt,
              currentTarget: effTarget,
              tabUrl: tab.url || "",
              lastMessage: pauseMsg,
            },
            `安全暂停（会话上限）：${pauseMsg}`
          );
          try {
            await callBridge("/api/pause_human", "POST", {
              reason: "too_many_sessions",
              message: pauseMsg,
              tab_url: tab.url || "",
            });
          } catch {}
          await ensureIdleHeartbeatAlarm();
          chrome.notifications.create({
            type: "basic",
            iconUrl: "icons/icon128.png",
            title: "ColabHub 暂停：Colab 会话数量达到上限",
            message: pauseMsg,
          });
          return;
        }

        const waitSec = recoveredAny
          ? Math.max(20, Math.min(interval, Number(reply.backoffSec || 25)))
          : Math.max(interval, 45);
        const totalCleaned = browserCleaned + backendRecovered;
        const cleanDetail = reply.terminatedSummary ? `（${reply.terminatedSummary}）` : "";
        const recMsg = recoveredAny
          ? `已自动清理${totalCleaned > 0 ? ` ${totalCleaned} 个` : ""}降级/临时会话${cleanDetail}腾出名额，${waitSec}s 后继续抢 ${effTarget}`
          : `Colab 提示「会话太多」，已关闭弹窗并等待 ${waitSec}s 让会话释放后自动重试（第 ${nextStreak}/2 次）`;
        await updateRuntime(
          {
            state: "sniping",
            awaitingResume: false,
            attempt: effAttempt,
            pendingAttempt: null,
            tooManySessionsStreak: nextStreak,
            currentTarget: effTarget,
            tabUrl: tab.url || "",
            lastMessage: recMsg,
          },
          `第 ${effAttempt} 轮 (${effTarget}): ${recMsg}`
        );
        if (!isStale()) await scheduleNextAlarm(waitSec);
        return;
      }

      const nextSec = reply.backoffSec ? Math.max(interval, reply.backoffSec) : interval;
      await updateRuntime(
        {
          state: "sniping",
          awaitingResume: false,
          attempt: effAttempt,
          pendingAttempt: nextPending,
          tooManySessionsStreak: 0,
          currentTarget: effTarget,
          tabUrl: tab.url || "",
          lastMessage: reply.message || `第 ${effAttempt} 轮尝试 ${effTarget}`,
        },
        `第 ${effAttempt} 轮 (${effTarget}): ${reply.message || reply.status}`
      );
      if (!isStale()) await scheduleNextAlarm(nextSec);
    } catch (err) {
      if (isStale()) return;
      const latestCfg = await getConfig();
      await updateRuntime(
        {
          state: "error",
          attempt: nextAttempt,
          currentTarget: targetHw,
          tabUrl: tab.url || "",
          lastMessage: `页面通信失败: ${err.message}`,
        },
        `页面通信失败: ${err.message}`
      );
      if (latestCfg.enabled && !isStale()) {
        await scheduleNextAlarm(latestCfg.intervalSec);
      }
    }
  } finally {
    tickInFlight = false;
    if (pendingImmediateTick) {
      pendingImmediateTick = false;
      void syncAndRunTick(true);
    }
  }
}

async function restoreAlarmsOnWake() {
  await ensureIdleHeartbeatAlarm();
  const cfg = await getConfig();
  if (cfg.enabled) {
    await scheduleNextAlarm(cfg.intervalSec);
  }
}

chrome.runtime.onStartup.addListener(() => {
  void restoreAlarmsOnWake();
});

chrome.runtime.onInstalled.addListener(() => {
  void restoreAlarmsOnWake();
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === ALARM_TICK) {
    void syncAndRunTick(false);
  } else if (alarm.name === ALARM_HEARTBEAT) {
    void runIdleHeartbeat();
  }
});

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  const isPairContentScript = Boolean(
    msg &&
      msg.type === "AUTO_PAIR" &&
      sender &&
      sender.id === chrome.runtime.id &&
      sender.tab &&
      /^http:\/\/127\.0\.0\.1(?::\d{1,5})?\/pair(?:$|[?#])/.test(String(sender.tab.url || ""))
  );
  const isColabUsageContentScript = Boolean(
    msg &&
      msg.type === "COLABHUB_USAGE_EVENT" &&
      sender &&
      sender.id === chrome.runtime.id &&
      sender.tab &&
      /^https:\/\/colab\.research\.google\.com\//.test(String(sender.tab.url || ""))
  );
  // Strictly allow messages only from this extension's own popup/pages
  // (plus loopback /pair content script for AUTO_PAIR, and colab.research.google.com content script for COLABHUB_USAGE_EVENT)
  if (
    !isPairContentScript &&
    !isColabUsageContentScript &&
    (!sender || sender.id !== chrome.runtime.id || sender.tab)
  ) {
    sendResponse({ ok: false, error: "Unauthorized sender" });
    return false;
  }
  (async () => {
    try {
      if (isPairContentScript) {
        const cleanedUrl = normalizeBridgeUrl(msg.bridgeUrl);
        const nonce = String(msg.nonce || "").trim();
        if (!nonce) {
          sendResponse({ ok: false, error: "Missing pairing nonce" });
          return;
        }
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 5000);
        let pairRes;
        try {
          const r = await fetch(`${cleanedUrl}/api/pair`, {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              "X-ColabHub-Extension": "1",
            },
            body: JSON.stringify({ nonce, extension_version: EXT_VERSION }),
            signal: controller.signal,
          });
          pairRes = await r.json().catch(() => ({}));
          if (!r.ok || !pairRes.ok || !pairRes.bridge_token) {
            throw new Error(pairRes.error || `HTTP ${r.status}`);
          }
        } finally {
          clearTimeout(timer);
        }

        const shouldStart = Boolean(
          msg.autostart || pairRes.autostart || (pairRes.state && pairRes.state.watching)
        );
        const cfg = await setConfig({
          bridgeUrl: normalizeBridgeUrl(pairRes.bridge_url || cleanedUrl),
          bridgeToken: String(pairRes.bridge_token || "").trim(),
          enabled: shouldStart ? true : (await getConfig()).enabled,
        });
        await ensureIdleHeartbeatAlarm();
        try {
          await callBridge("/api/heartbeat", "POST", {
            state: shouldStart ? "sniping" : "idle",
            extension_version: EXT_VERSION,
            message: shouldStart ? "自动配对成功，正在启动网页抢卡" : "自动配对成功（待机）",
          });
        } catch {}

        if (shouldStart) {
          runGeneration += 1;
          try {
            await callBridge("/api/resume", "POST", {});
          } catch {}
          await scheduleNextAlarm(pairRes.state?.interval_seconds || cfg.intervalSec);
          await updateRuntime(
            {
              connectedToBridge: true,
              remoteWatching: Boolean(pairRes.state?.watching ?? true),
              remoteControlled: true,
              userStoppedManually: false,
              remoteTargets: Array.isArray(pairRes.state?.targets) ? pairRes.state.targets : [],
              state: "sniping",
              connectedAt: 0,
              attempt: 0,
              pendingAttempt: null,
              tooManySessionsStreak: 0,
              autoOpenedAt: 0,
              pausedHuman: false,
              pausedReason: "",
              awaitingResume: false,
              lastMessage: "自动配对成功，正在自动打开 Colab 笔记本并开始抢卡",
            },
            `一键自动配对成功（${cfg.bridgeUrl}），立即启动网页抢卡`
          );
          void syncAndRunTick(true);
        } else {
          await updateRuntime(
            {
              connectedToBridge: true,
              remoteWatching: Boolean(pairRes.state?.watching),
              remoteTargets: Array.isArray(pairRes.state?.targets) ? pairRes.state.targets : [],
              lastMessage: "自动配对成功，已连接 ColabHub 本地桥接",
            },
            `一键自动配对成功（${cfg.bridgeUrl}）`
          );
        }

        // Auto-close the temporary 127.0.0.1/pair handoff tab cleanly
        if (sender.tab && typeof sender.tab.id === "number") {
          setTimeout(() => {
            chrome.tabs.remove(sender.tab.id).catch(() => {});
          }, 250);
        }
        sendResponse({ ok: true, started: shouldStart });
        return;
      }
      if (msg.type === "GET_POPUP_STATE") {
        const [config, runtime] = await Promise.all([getConfig(), getRuntime()]);
        sendResponse({ ok: true, config, runtime });
        return;
      }
      if (msg.type === "SAVE_CONFIG") {
        const cleanedUrl = normalizeBridgeUrl(msg.bridgeUrl);
        const cfg = await setConfig({
          bridgeUrl: cleanedUrl,
          bridgeToken: String(msg.bridgeToken || "").trim(),
          localTargets: String(msg.localTargets || "A100,L4").trim(),
          intervalSec: Math.max(MIN_INTERVAL_SEC, Math.min(300, Number(msg.intervalSec) || 30)),
        });
        // Always update/clear ALARM_HEARTBEAT even when bridgeToken is cleared and callBridge throws
        await ensureIdleHeartbeatAlarm();
        try {
          const remote = await callBridge("/api/state", "GET");
          await callBridge("/api/heartbeat", "POST", {
            state: cfg.enabled ? "sniping" : "idle",
            extension_version: EXT_VERSION,
            message: "扩展已连接 ColabHub 本地桥接",
          });
          const rt = await updateRuntime(
            {
              connectedToBridge: true,
              remoteWatching: Boolean(remote.watching),
              remoteTargets: Array.isArray(remote.targets) ? remote.targets : [],
              pausedHuman: Boolean(remote.paused_human),
              lastMessage: "已连接 ColabHub 本地桥接",
            },
            `连接成功：${cleanedUrl}`
          );
          sendResponse({ ok: true, config: cfg, runtime: rt });
        } catch (connErr) {
          const rt = await updateRuntime(
            {
              connectedToBridge: false,
              remoteWatching: false,
              lastMessage: `连接失败：${connErr.message}`,
            },
            `连接失败：${connErr.message}`
          );
          sendResponse({ ok: false, error: connErr.message, config: cfg, runtime: rt });
        }
        return;
      }
      if (msg.type === "START_SNIPER") {
        runGeneration += 1;
        const cfg = await setConfig({ enabled: true });
        // Clear any paused_human state on the server so starting from Chrome never deadlocks
        try {
          await callBridge("/api/resume", "POST", {});
        } catch {}
        await ensureIdleHeartbeatAlarm();
        // Always arm ALARM_TICK even if a prior tick is still unwinding
        await scheduleNextAlarm(cfg.intervalSec);
        await updateRuntime(
          {
            state: "sniping",
            connectedAt: 0,
            remoteControlled: false,
            userStoppedManually: false,
            attempt: 0,
            pendingAttempt: null,
            tooManySessionsStreak: 0,
            autoOpenedAt: 0,
            currentTarget: "",
            tabUrl: "",
            pausedHuman: false,
            pausedReason: "",
            awaitingResume: false,
            lastMessage: "已启动网页抢卡",
          },
          "启动网页抢卡"
        );
        void syncAndRunTick(true);
        sendResponse({ ok: true, config: cfg, runtime: await getRuntime() });
        return;
      }
      if (msg.type === "STOP_SNIPER") {
        runGeneration += 1;
        pendingImmediateTick = false;
        const cfg = await setConfig({ enabled: false });
        await chrome.alarms.clear(ALARM_TICK);
        const rt = await updateRuntime(
          {
            state: "idle",
            remoteControlled: false,
            userStoppedManually: true,
            pendingAttempt: null,
            tooManySessionsStreak: 0,
            currentTarget: "",
            tabUrl: "",
            awaitingResume: false,
            lastMessage: "已手动停止网页抢卡",
          },
          "已停止网页抢卡"
        );
        try {
          await callBridge("/api/heartbeat", "POST", {
            state: "idle",
            extension_version: EXT_VERSION,
            message: "用户已在扩展中暂停",
          });
        } catch {}
        sendResponse({ ok: true, config: cfg, runtime: rt });
        return;
      }
      if (msg.type === "COLABHUB_USAGE_EVENT") {
        const tid = typeof sender?.tab?.id === "number" ? sender.tab.id : null;
        const tabKey = tid !== null ? String(tid) : String(msg.tab_url || "web");
        const ev = String(msg.event || "").toLowerCase();
        const nowMs = Number(msg.ts) || Date.now();
        let connectedTs = 0;
        let hw = String(msg.hardware || "GPU");
        let isCpu = Boolean(msg.is_cpu);
        let title = String(msg.title || "");
        let tabUrl = String(msg.tab_url || sender?.tab?.url || "");
        if (ev === "connected") {
          await clearRecentClosedTab(tabKey);
          const entry = {
            hardware: hw,
            is_cpu: isCpu,
            title,
            tab_url: tabUrl,
            connected_ts: nowMs,
          };
          if (tid !== null) await setPassiveUsageTab(tid, entry);
          connectedTs = nowMs;
        } else if (ev === "hardware_update") {
          if (tid !== null) {
            const { prev } = await updatePassiveUsageTab(tid, (cur) => {
              const baseTs = Number(cur?.connected_ts || nowMs);
              return {
                hardware: hw,
                is_cpu: isCpu,
                title: title || String(cur?.title || ""),
                tab_url: tabUrl || String(cur?.tab_url || ""),
                connected_ts: baseTs,
              };
            });
            connectedTs = Number(prev?.connected_ts || nowMs);
            if (!title && prev?.title) title = String(prev.title);
            if (!tabUrl && prev?.tab_url) tabUrl = String(prev.tab_url);
          } else {
            connectedTs = nowMs;
          }
        } else if (ev === "tab_closed") {
          const claimed = await claimTabClosedEvent(tabKey);
          if (!claimed) {
            sendResponse({ ok: true, deduplicated: true });
            return;
          }
          const prev = tid !== null ? await deletePassiveUsageTab(tid) : null;
          connectedTs = Number(prev?.connected_ts || 0);
          if (!msg.hardware && prev?.hardware) hw = prev.hardware;
          if (!title && prev?.title) title = prev.title;
          if (!tabUrl && prev?.tab_url) tabUrl = prev.tab_url;
        } else if (ev === "disconnected") {
          const prev = tid !== null ? await deletePassiveUsageTab(tid) : null;
          connectedTs = Number(prev?.connected_ts || 0);
          if (!msg.hardware && prev?.hardware) hw = prev.hardware;
          if (!title && prev?.title) title = prev.title;
          if (!tabUrl && prev?.tab_url) tabUrl = prev.tab_url;
        }
        const payload = {
          event: ev,
          tab_id: tabKey,
          hardware: hw,
          is_cpu: isCpu,
          title,
          tab_url: tabUrl,
          connected_ts: connectedTs || undefined,
          ts: nowMs,
        };
        if (msg.reason) {
          payload.reason = String(msg.reason);
        }
        void forwardPassiveUsageEvent(payload);
        sendResponse({ ok: true });
        return;
      }
      if (msg.type === "NOTIFY_ACQUIRED_NOW") {
        const tab = await findColabTab(null, { preferActive: true });
        const res = await callBridge("/api/acquired", "POST", {
          gpu_hint: "manual_trigger",
          tab_url: tab?.url || "",
          message: "用户手动触发 ColabHub 接管当前网页实例",
        });
        const rt = await updateRuntime({}, "已通知 ColabHub 立即接管当前网页实例");
        sendResponse({ ok: true, bridgeResult: res, runtime: rt });
        return;
      }
      sendResponse({ ok: false, error: "Unknown message type" });
    } catch (err) {
      sendResponse({ ok: false, error: err?.message || String(err) });
    }
  })();
  return true;
});
