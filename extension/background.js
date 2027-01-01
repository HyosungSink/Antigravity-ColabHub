// Antigravity-ColabHub Companion Extension (MV3 Service Worker)
// Strictly loopback-only communication with http://127.0.0.1:<port> using Bearer token.
// Zero cookie access. Zero external network calls.

const EXT_VERSION = "1.3.0";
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
  remoteTargets: [],
  pausedHuman: false,
  pausedReason: "",
  awaitingResume: false,
  state: "idle",
  attempt: 0,
  lastMessage: "等待配置本地 Bridge 地址与 Token",
  lastUpdatedAt: "",
  logs: [],
};

let tickInFlight = false;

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
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    return data;
  } finally {
    clearTimeout(timer);
  }
}

function isNotebookColabUrl(url) {
  const u = String(url || "");
  if (!u.startsWith("https://colab.research.google.com/")) return false;
  return (
    u.includes("/drive/") ||
    u.includes("/github/") ||
    u.includes("/gist/") ||
    u.includes("/notebooks/") ||
    u.includes("#fileId=") ||
    u.includes("#scrollTo=") ||
    u.includes("?authuser=")
  );
}

async function findColabTab() {
  const tabs = await chrome.tabs.query({ url: "https://colab.research.google.com/*" });
  if (!tabs || tabs.length === 0) return null;
  const liveTabs = tabs.filter((t) => !t.discarded && typeof t.id === "number");
  const pool = liveTabs.length > 0 ? liveTabs : tabs;
  const nbTabs = pool.filter((t) => isNotebookColabUrl(t.url));
  const preferred = nbTabs.length > 0 ? nbTabs : pool;
  return preferred.find((t) => t.active) || preferred[0] || null;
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
  const cfg = await getConfig();
  if (!cfg.bridgeToken) return;
  const rt = await getRuntime();
  try {
    const remoteState = await callBridge("/api/state", "GET");
    await updateRuntime({
      connectedToBridge: true,
      remoteWatching: Boolean(remoteState.watching),
      remoteTargets: Array.isArray(remoteState.targets) ? remoteState.targets : [],
      pausedHuman: Boolean(remoteState.paused_human),
      pausedReason: remoteState.paused_reason || "",
    });
    // If paused awaiting human verification and user clicked "Resume" in Antigravity, auto-resume!
    if (rt.awaitingResume && !remoteState.paused_human && remoteState.watching) {
      await setConfig({ enabled: true });
      await updateRuntime(
        { awaitingResume: false, pausedHuman: false, state: "sniping", lastMessage: "已收到 Antigravity 恢复信号，继续网页抢卡" },
        "收到 Antigravity 验证完成信号，自动恢复抢卡"
      );
      void syncAndRunTick(true);
      return;
    }
    await callBridge("/api/heartbeat", "POST", {
      state: cfg.enabled ? "sniping" : (rt.pausedHuman ? "paused_human" : "idle"),
      attempt: rt.attempt || 0,
      extension_version: EXT_VERSION,
      message: rt.lastMessage || (cfg.enabled ? "运行中" : "已连接（待机）"),
    });
  } catch {
    await updateRuntime({ connectedToBridge: false });
  }
}

async function syncAndRunTick(forceAttempt = false) {
  if (tickInFlight) return;
  tickInFlight = true;
  try {
    let cfg = await getConfig();
    let remoteState = null;
    try {
      remoteState = await callBridge("/api/state", "GET");
      await updateRuntime({
        connectedToBridge: true,
        remoteWatching: Boolean(remoteState.watching),
        remoteTargets: Array.isArray(remoteState.targets) ? remoteState.targets : [],
        pausedHuman: Boolean(remoteState.paused_human),
        pausedReason: remoteState.paused_reason || "",
      });
    } catch (err) {
      await updateRuntime(
        { connectedToBridge: false, lastMessage: `未连接 ColabHub: ${err.message}` },
        forceAttempt ? `连接 ColabHub 失败: ${err.message}` : ""
      );
      if (!cfg.enabled) return;
    }

    // Re-check enabled flag in case STOP_SNIPER arrived during bridge fetch
    cfg = await getConfig();
    if (!cfg.enabled) {
      await chrome.alarms.clear(ALARM_TICK);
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
      await scheduleNextAlarm(30);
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
        await scheduleNextAlarm(Math.min(300, Math.max(MIN_INTERVAL_SEC, remSec)));
        return;
      }
    }

    if (remoteState && remoteState.acquired) {
      await setConfig({ enabled: false });
      await chrome.alarms.clear(ALARM_TICK);
      await updateRuntime(
        { state: "connected", awaitingResume: false, lastMessage: "ColabHub 已完成实例接管，自动停止抢卡" },
        "ColabHub 已接管目标算力，停止后续轮询"
      );
      return;
    }

    const tab = await findColabTab();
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
      await scheduleNextAlarm(cfg.intervalSec);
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
    const attempt = (curRt.attempt || 0) + 1;
    const targetHw = targets[(attempt - 1) % Math.max(1, targets.length)] || "A100";
    const highMem = Boolean(remoteState && remoteState.high_mem);

    // Background-tab WebSocket false-disconnect guard:
    // Chrome aggressively throttles/detaches WebSockets on background tabs so the toolbar says
    // "Reconnect" even though a paid GPU runtime is ALREADY alive & billing on Google's backend.
    if (remoteState && remoteState.backend_has_new_gpu) {
      let pageProbe = null;
      try {
        pageProbe = await sendAttemptWithInjectFallback(tab.id, { type: "COLABHUB_PROBE_STATE" });
      } catch {}
      const backendHws = Array.isArray(remoteState.backend_active_hardwares)
        ? remoteState.backend_active_hardwares
        : [];
      const liveGpu = backendHws.find((h) => h && h !== "CPU") || targetHw;
      if (pageProbe && !pageProbe.connected && (pageProbe.pageHidden || !tab.active || pageProbe.looksDisconnected)) {
        await setConfig({ enabled: false });
        await chrome.alarms.clear(ALARM_TICK);
        await updateRuntime(
          {
            state: "connected",
            awaitingResume: false,
            attempt,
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
      const reply = await sendAttemptWithInjectFallback(tab.id, {
        type: "COLABHUB_RUN_ATTEMPT",
        target: targetHw,
        highMem,
        attempt,
      });

      // Re-check enabled flag after async content-script work so STOP_SNIPER is never resurrected
      const latestCfg = await getConfig();
      if (!latestCfg.enabled) {
        await chrome.alarms.clear(ALARM_TICK);
        return;
      }

      if (!reply || !reply.status) {
        throw new Error("页面脚本未返回状态，请刷新 Colab 标签页后重试");
      }

      if (reply.status === "paused_human") {
        await setConfig({ enabled: false });
        await chrome.alarms.clear(ALARM_TICK);
        await updateRuntime(
          {
            state: "paused_human",
            pausedHuman: true,
            awaitingResume: true,
            pausedReason: reply.reason || "captcha_or_login",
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
        await chrome.alarms.clear(ALARM_TICK);
        await updateRuntime(
          {
            state: "connected",
            awaitingResume: false,
            attempt,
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
      const nextSec = reply.backoffSec ? Math.max(interval, reply.backoffSec) : interval;
      await updateRuntime(
        {
          state: "sniping",
          awaitingResume: false,
          attempt,
          lastMessage: reply.message || `第 ${attempt} 轮尝试 ${targetHw}`,
        },
        `第 ${attempt} 轮 (${targetHw}): ${reply.message || reply.status}`
      );
      try {
        await callBridge("/api/heartbeat", "POST", {
          state: "sniping",
          attempt,
          current_target: targetHw,
          tab_url: tab.url || "",
          extension_version: EXT_VERSION,
          message: reply.message || `第 ${attempt} 轮尝试 ${targetHw}`,
        });
      } catch {}
      await scheduleNextAlarm(nextSec);
    } catch (err) {
      const latestCfg = await getConfig();
      await updateRuntime(
        { state: "error", attempt, lastMessage: `页面通信失败: ${err.message}` },
        `页面通信失败: ${err.message}`
      );
      if (latestCfg.enabled) {
        await scheduleNextAlarm(latestCfg.intervalSec);
      }
    }
  } finally {
    tickInFlight = false;
  }
}

chrome.runtime.onStartup.addListener(() => {
  void ensureIdleHeartbeatAlarm();
});

chrome.runtime.onInstalled.addListener(() => {
  void ensureIdleHeartbeatAlarm();
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === ALARM_TICK) {
    void syncAndRunTick(false);
  } else if (alarm.name === ALARM_HEARTBEAT) {
    void runIdleHeartbeat();
  }
});

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  // Strictly allow messages only from this extension's own popup/pages (never content scripts or external senders)
  if (!sender || sender.id !== chrome.runtime.id || sender.tab) {
    sendResponse({ ok: false, error: "Unauthorized sender" });
    return false;
  }
  (async () => {
    try {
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
        try {
          const remote = await callBridge("/api/state", "GET");
          await callBridge("/api/heartbeat", "POST", {
            state: cfg.enabled ? "sniping" : "idle",
            extension_version: EXT_VERSION,
            message: "扩展已连接 ColabHub 本地桥接",
          });
          await ensureIdleHeartbeatAlarm();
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
        const cfg = await setConfig({ enabled: true });
        // Clear any paused_human state on the server so starting from Chrome never deadlocks
        try {
          await callBridge("/api/resume", "POST", {});
        } catch {}
        await ensureIdleHeartbeatAlarm();
        await updateRuntime(
          {
            state: "sniping",
            attempt: 0,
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
        const cfg = await setConfig({ enabled: false });
        await chrome.alarms.clear(ALARM_TICK);
        const rt = await updateRuntime(
          { state: "idle", awaitingResume: false, lastMessage: "已手动停止网页抢卡" },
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
      if (msg.type === "NOTIFY_ACQUIRED_NOW") {
        const tab = await findColabTab();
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
