// Antigravity-ColabHub Route 1 Companion Extension (MV3 Service Worker)
// Strictly loopback-only communication with http://127.0.0.1:<port> using Bearer token.
// Zero cookie access. Zero external network calls.

const EXT_VERSION = "1.2.0";
const DEFAULT_BRIDGE_URL = "http://127.0.0.1:19731";
const ALARM_TICK = "colabhub_web_sniper_tick";
const LOCAL_BRIDGE_RE = /^http:\/\/127\.0\.0\.1(?::\d{1,5})?$/i;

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
  state: "idle",
  attempt: 0,
  lastMessage: "等待配置本地 Bridge 地址与 Token",
  lastUpdatedAt: "",
  logs: [],
};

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

async function findColabTab() {
  const tabs = await chrome.tabs.query({ url: "https://colab.research.google.com/*" });
  if (!tabs || tabs.length === 0) return null;
  return tabs.find((t) => t.active) || tabs[0];
}

async function scheduleNextAlarm(seconds) {
  const clamped = Math.max(20, Math.min(300, Number(seconds) || 30));
  const jitter = clamped * (0.88 + Math.random() * 0.24);
  await chrome.alarms.create(ALARM_TICK, { delayInMinutes: jitter / 60 });
}

async function syncAndRunTick(forceAttempt = false) {
  const cfg = await getConfig();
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

  if (!cfg.enabled) {
    await chrome.alarms.clear(ALARM_TICK);
    return;
  }

  if (remoteState && remoteState.paused_human) {
    await updateRuntime(
      { state: "paused_human", lastMessage: "等待人工在 Chrome 完成登录或验证" },
      "检测到人工验证暂停状态，跳过本轮操作"
    );
    return;
  }

  if (remoteState && remoteState.acquired) {
    await setConfig({ enabled: false });
    await chrome.alarms.clear(ALARM_TICK);
    await updateRuntime(
      { state: "connected", lastMessage: "ColabHub 已完成实例接管，自动停止抢卡" },
      "ColabHub 已接管目标算力，停止后续轮询"
    );
    return;
  }

  const tab = await findColabTab();
  if (!tab || typeof tab.id !== "number") {
    await updateRuntime(
      { state: "waiting_tab", lastMessage: "未找到已打开的 colab.research.google.com 标签页" },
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

  try {
    const reply = await chrome.tabs.sendMessage(tab.id, {
      type: "COLABHUB_RUN_ATTEMPT",
      target: targetHw,
      highMem,
      attempt,
    });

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
      chrome.notifications.create({
        type: "basic",
        iconUrl: "data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'><rect width='64' height='64' rx='12' fill='%23F9AB00'/></svg>",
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

    // Attempting / failed / backoff
    const interval = Number(remoteState?.interval_seconds || cfg.intervalSec || 30);
    const nextSec = reply.backoffSec ? Math.max(interval, reply.backoffSec) : interval;
    await updateRuntime(
      {
        state: "sniping",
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
    await updateRuntime(
      { state: "error", attempt, lastMessage: `页面通信失败: ${err.message}` },
      `页面通信失败: ${err.message}`
    );
    await scheduleNextAlarm(cfg.intervalSec);
  }
}

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === ALARM_TICK) {
    void syncAndRunTick(false);
  }
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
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
          intervalSec: Math.max(20, Math.min(300, Number(msg.intervalSec) || 30)),
        });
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
        return;
      }
      if (msg.type === "START_SNIPER") {
        const cfg = await setConfig({ enabled: true });
        await updateRuntime(
          { state: "sniping", pausedHuman: false, pausedReason: "", lastMessage: "已启动网页抢卡" },
          "启动路线 1 网页抢卡"
        );
        void syncAndRunTick(true);
        sendResponse({ ok: true, config: cfg, runtime: await getRuntime() });
        return;
      }
      if (msg.type === "STOP_SNIPER") {
        const cfg = await setConfig({ enabled: false });
        await chrome.alarms.clear(ALARM_TICK);
        const rt = await updateRuntime(
          { state: "idle", lastMessage: "已手动停止网页抢卡" },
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
