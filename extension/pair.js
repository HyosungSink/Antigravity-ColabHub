// Antigravity-ColabHub Loopback Auto-Pair Bridge Script (strictly http://127.0.0.1:<port>/pair)
(() => {
  if (window.location.hostname !== "127.0.0.1" || window.location.pathname !== "/pair") {
    return;
  }

  const statusEl = document.getElementById("colabhub-pair-status");
  const setStatus = (msg, ok = false) => {
    if (!statusEl) return;
    statusEl.textContent = msg;
    if (ok) {
      statusEl.dataset.paired = "1";
      statusEl.classList.add("ok");
    }
  };

  const hashRaw = String(window.location.hash || "").replace(/^#/, "");
  const params = new URLSearchParams(hashRaw);
  const nonce = String(params.get("nonce") || "").trim();
  const autostart = params.get("autostart") !== "0";

  if (!nonce) {
    setStatus("检测到扩展已安装，但配对凭证为空：请返回 ColabHub 面板重新点击「一键配对 Chrome」或「开始网页抢卡」。");
    return;
  }

  setStatus("已检测到 ColabHub Chrome 扩展，正在自动同步本地桥接与 Token...", true);
  try {
    window.history.replaceState(null, "", "/pair");
  } catch {}

  chrome.runtime.sendMessage(
    {
      type: "AUTO_PAIR",
      bridgeUrl: window.location.origin,
      nonce,
      autostart,
    },
    (resp) => {
      if (chrome.runtime.lastError) {
        setStatus(`自动配对通信失败：${chrome.runtime.lastError.message}`);
        return;
      }
      if (resp && resp.ok) {
        setStatus(
          resp.started
            ? "自动配对成功，正在自动打开/接管 Colab 笔记本并开始抢卡..."
            : "自动配对成功！本页将自动关闭。",
          true
        );
      } else {
        setStatus(`自动配对失败：${(resp && resp.error) || "凭证可能已过期，请在 ColabHub 面板重新点击一键连接"}`);
      }
    }
  );
})();
