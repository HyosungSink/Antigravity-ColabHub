const $ = (id) => document.getElementById(id);

let latestConfig = {};
let latestRuntime = {};
let actionBusy = false;

function setInputIfNotFocused(id, value) {
  const el = $(id);
  if (!el || document.activeElement === el) return;
  el.value = value;
}

function render(config, runtime) {
  latestConfig = config || {};
  latestRuntime = runtime || {};

  setInputIfNotFocused("bridge-url", latestConfig.bridgeUrl || "http://127.0.0.1:19731");
  setInputIfNotFocused("bridge-token", latestConfig.bridgeToken || "");
  setInputIfNotFocused("local-targets", latestConfig.localTargets || "A100,L4");
  setInputIfNotFocused("interval-sec", String(latestConfig.intervalSec || 30));

  const badge = $("conn-badge");
  if (latestRuntime.connectedToBridge) {
    badge.textContent = latestRuntime.remoteWatching ? "已联动监听" : "已连接";
    badge.className = "badge badge-ok";
  } else {
    badge.textContent = "未连接";
    badge.className = "badge badge-muted";
  }

  $("human-alert").classList.toggle("hidden", !latestRuntime.pausedHuman);
  $("status-text").textContent = latestRuntime.lastMessage || latestRuntime.state || "空闲";

  if (latestRuntime.remoteTargets && latestRuntime.remoteTargets.length > 0) {
    $("remote-sync").textContent = `已同步 ColabHub 目标顺位：${latestRuntime.remoteTargets.join(" -> ")}`;
  } else {
    $("remote-sync").textContent = "未开启远程监听时将使用上方「兜底目标顺位」";
  }

  $("btn-start").classList.toggle("hidden", Boolean(latestConfig.enabled));
  $("btn-stop").classList.toggle("hidden", !latestConfig.enabled);

  const logs = Array.isArray(latestRuntime.logs) ? latestRuntime.logs : [];
  $("log-box").textContent = logs.length > 0 ? logs.join("\n") : "暂无日志";
}

function setBusy(flag) {
  actionBusy = flag;
  for (const id of ["btn-save", "btn-start", "btn-stop", "btn-adopt"]) {
    const btn = $(id);
    if (btn) btn.disabled = flag;
  }
}

function send(msg) {
  return new Promise((resolve) => {
    try {
      chrome.runtime.sendMessage(msg, (resp) => {
        if (chrome.runtime.lastError) {
          resolve({ ok: false, error: chrome.runtime.lastError.message || "扩展后台未响应" });
          return;
        }
        resolve(resp || { ok: false, error: "未收到扩展响应" });
      });
    } catch (err) {
      resolve({ ok: false, error: err?.message || String(err) });
    }
  });
}

async function load() {
  const res = await send({ type: "GET_POPUP_STATE" });
  if (res && res.ok) render(res.config, res.runtime);
}

// Live sync popup UI whenever background updates storage (without clobbering focused inputs)
chrome.storage.onChanged.addListener((changes, areaName) => {
  if (areaName !== "local") return;
  const nextCfg = changes.config ? changes.config.newValue : latestConfig;
  const nextRt = changes.runtime ? changes.runtime.newValue : latestRuntime;
  render(nextCfg, nextRt);
});

$("btn-save").addEventListener("click", async () => {
  if (actionBusy) return;
  setBusy(true);
  $("status-text").textContent = "正在连接本地 Bridge...";
  try {
    const res = await send({
      type: "SAVE_CONFIG",
      bridgeUrl: $("bridge-url").value.trim(),
      bridgeToken: $("bridge-token").value.trim(),
      localTargets: $("local-targets").value.trim(),
      intervalSec: Math.max(30, Number($("interval-sec").value || 30)),
    });
    if (res && res.config && res.runtime) {
      render(res.config, res.runtime);
    }
    if (!res || !res.ok) {
      $("status-text").textContent = `连接失败：${res?.error || "未知错误"}`;
    }
  } finally {
    setBusy(false);
  }
});

$("btn-start").addEventListener("click", async () => {
  if (actionBusy) return;
  setBusy(true);
  try {
    const res = await send({ type: "START_SNIPER" });
    if (res && res.ok) render(res.config, res.runtime);
    else $("status-text").textContent = `启动失败：${res?.error || "未知错误"}`;
  } finally {
    setBusy(false);
  }
});

$("btn-stop").addEventListener("click", async () => {
  if (actionBusy) return;
  setBusy(true);
  try {
    const res = await send({ type: "STOP_SNIPER" });
    if (res && res.ok) render(res.config, res.runtime);
  } finally {
    setBusy(false);
  }
});

$("btn-adopt").addEventListener("click", async () => {
  if (actionBusy) return;
  setBusy(true);
  $("status-text").textContent = "正在通知 ColabHub 接管...";
  try {
    const res = await send({ type: "NOTIFY_ACQUIRED_NOW" });
    if (res && res.ok) {
      $("status-text").textContent = "已通知 ColabHub，请在 Antigravity 查看接管状态";
      void load();
    } else {
      $("status-text").textContent = `通知失败：${res?.error || "请先保存连接"}`;
    }
  } finally {
    setBusy(false);
  }
});

void load();
