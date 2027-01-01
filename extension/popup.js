const $ = (id) => document.getElementById(id);

function render(config, runtime) {
  $("bridge-url").value = config.bridgeUrl || "http://127.0.0.1:19731";
  $("bridge-token").value = config.bridgeToken || "";
  $("local-targets").value = config.localTargets || "A100,L4";
  $("interval-sec").value = String(config.intervalSec || 30);

  const badge = $("conn-badge");
  if (runtime.connectedToBridge) {
    badge.textContent = runtime.remoteWatching ? "已联动监听" : "已连接";
    badge.className = "badge badge-ok";
  } else {
    badge.textContent = "未连接";
    badge.className = "badge badge-muted";
  }

  $("human-alert").classList.toggle("hidden", !runtime.pausedHuman);
  $("status-text").textContent = runtime.lastMessage || runtime.state || "空闲";

  if (runtime.remoteTargets && runtime.remoteTargets.length > 0) {
    $("remote-sync").textContent = `已同步 ColabHub 目标顺位：${runtime.remoteTargets.join(" -> ")}`;
  } else {
    $("remote-sync").textContent = "未开启远程监听时将使用上方「兜底目标顺位」";
  }

  $("btn-start").classList.toggle("hidden", Boolean(config.enabled));
  $("btn-stop").classList.toggle("hidden", !config.enabled);

  const logs = Array.isArray(runtime.logs) ? runtime.logs : [];
  $("log-box").textContent = logs.length > 0 ? logs.join("\n") : "暂无日志";
}

function send(msg) {
  return new Promise((resolve) => chrome.runtime.sendMessage(msg, resolve));
}

async function load() {
  const res = await send({ type: "GET_POPUP_STATE" });
  if (res && res.ok) render(res.config, res.runtime);
}

$("btn-save").addEventListener("click", async () => {
  $("status-text").textContent = "正在连接本地 Bridge...";
  const res = await send({
    type: "SAVE_CONFIG",
    bridgeUrl: $("bridge-url").value.trim(),
    bridgeToken: $("bridge-token").value.trim(),
    localTargets: $("local-targets").value.trim(),
    intervalSec: Number($("interval-sec").value || 30),
  });
  if (res && res.ok) {
    render(res.config, res.runtime);
  } else {
    $("status-text").textContent = `连接失败：${res?.error || "未知错误"}`;
  }
});

$("btn-start").addEventListener("click", async () => {
  const res = await send({ type: "START_SNIPER" });
  if (res && res.ok) render(res.config, res.runtime);
});

$("btn-stop").addEventListener("click", async () => {
  const res = await send({ type: "STOP_SNIPER" });
  if (res && res.ok) render(res.config, res.runtime);
});

$("btn-adopt").addEventListener("click", async () => {
  $("status-text").textContent = "正在通知 ColabHub 接管...";
  const res = await send({ type: "NOTIFY_ACQUIRED_NOW" });
  if (res && res.ok) {
    $("status-text").textContent = "已通知 ColabHub，请在 Antigravity 查看接管状态";
    void load();
  } else {
    $("status-text").textContent = `通知失败：${res?.error || "请先保存连接"}`;
  }
});

void load();
