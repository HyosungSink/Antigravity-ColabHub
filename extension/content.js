// Antigravity-ColabHub Route 1 Content Script (https://colab.research.google.com/*)
// Safety policy:
// - NEVER bypasses, clicks through, or solves CAPTCHAs / anti-bot challenges / login prompts.
// - Immediately pauses and notifies the user if any login or human verification dialog appears.
// - Operates only on Colab's standard runtime selection dialog and connect button on your logged-in tab.

(function () {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function isVisible(el) {
    if (!el) return false;
    const rect = el.getBoundingClientRect();
    if (rect.width === 0 || rect.height === 0) return false;
    const st = window.getComputedStyle(el);
    return st.display !== "none" && st.visibility !== "hidden" && st.opacity !== "0";
  }

  function queryAllDeep(selector, root = document) {
    const out = [];
    const visit = (node) => {
      if (!node || !node.querySelectorAll) return;
      try {
        out.push(...node.querySelectorAll(selector));
      } catch {}
      const elems = node.querySelectorAll("*");
      for (const el of elems) {
        if (el.shadowRoot) visit(el.shadowRoot);
      }
    };
    visit(root);
    return out;
  }

  function detectHumanGate() {
    if (location.hostname.includes("accounts.google.com")) {
      return { reason: "login_required", message: "Google 登录已过期，请在浏览器重新登录" };
    }
    const iframes = queryAllDeep("iframe");
    for (const f of iframes) {
      const src = String(f.getAttribute("src") || "").toLowerCase();
      if (
        (src.includes("recaptcha") || src.includes("challenge") || src.includes("captcha")) &&
        isVisible(f)
      ) {
        return { reason: "captcha_detected", message: "检测到 Google 人机验证（reCAPTCHA），已安全暂停" };
      }
    }
    const dialogs = queryAllDeep('mwc-dialog[open], md-dialog[open], [role="dialog"], [role="alertdialog"]');
    for (const dlg of dialogs) {
      if (!isVisible(dlg)) continue;
      const txt = (dlg.innerText || dlg.textContent || "").toLowerCase();
      if (
        txt.includes("recaptcha") ||
        txt.includes("captcha") ||
        txt.includes("verify you are human") ||
        txt.includes("not a robot") ||
        txt.includes("人机") ||
        txt.includes("机器人")
      ) {
        return { reason: "captcha_dialog", message: "弹窗要求进行人机验证，已立即暂停等待人工处理" };
      }
      if (txt.includes("sign in") && txt.includes("google")) {
        return { reason: "login_dialog", message: "Colab 提示需要登录 Google 账号，已暂停" };
      }
    }
    return null;
  }

  function detectBackendErrorDialog() {
    const dialogs = queryAllDeep('mwc-dialog[open], md-dialog[open], [role="dialog"], [role="alertdialog"]');
    for (const dlg of dialogs) {
      if (!isVisible(dlg)) continue;
      const txt = (dlg.innerText || dlg.textContent || "").toLowerCase();
      if (
        txt.includes("cannot connect to gpu backend") ||
        txt.includes("unable to connect") ||
        txt.includes("usage limit") ||
        txt.includes("无法连接到 gpu 后端") ||
        txt.includes("使用上限") ||
        txt.includes("currently unavailable") ||
        txt.includes("no backend")
      ) {
        return { dialog: dlg, text: txt.slice(0, 180) };
      }
    }
    return null;
  }

  function dismissInformationalDialog(dlg) {
    if (!dlg) return;
    const buttons = queryAllDeep("button, md-text-button, md-filled-button, mwc-button", dlg);
    for (const btn of buttons) {
      const t = (btn.innerText || btn.textContent || "").trim().toLowerCase();
      if (["ok", "close", "dismiss", "cancel", "关闭", "确定", "取消", "知道了"].includes(t)) {
        btn.click();
        return;
      }
    }
  }

  function getConnectWidgetText() {
    const host =
      document.querySelector("colab-connect-button") ||
      document.querySelector("#top-toolbar colab-connect-button");
    if (!host) return "";
    const parts = [host.innerText || ""];
    if (host.shadowRoot) {
      parts.push(host.shadowRoot.textContent || "");
    }
    return parts.join(" ").replace(/\s+/g, " ").trim();
  }

  function isRuntimeConnected() {
    const txt = getConnectWidgetText();
    if (!txt) return { connected: false, gpuHint: "" };
    const lower = txt.toLowerCase();
    const isBusy =
      lower.includes("connecting") ||
      lower.includes("initializing") ||
      lower.includes("allocating") ||
      lower.includes("正在连接") ||
      lower.includes("正在初始化") ||
      lower.includes("正在分配");
    if (isBusy) return { connected: false, connecting: true, gpuHint: "" };

    const hasMeters =
      (lower.includes("ram") && lower.includes("disk")) ||
      (txt.includes("内存") && txt.includes("磁盘")) ||
      lower.includes("vram") ||
      lower.includes("gpu ram");
    if (hasMeters) {
      const m = txt.match(/\b(H100|G4|A100|L4|T4|V5e|V6e|TPU)\b/i);
      return { connected: true, gpuHint: m ? m[1].toUpperCase() : "GPU" };
    }
    return { connected: false, gpuHint: "" };
  }

  async function openChangeRuntimeDialog() {
    // 1. Language-agnostic native Colab Runtime menu (#runtime-menu-button)
    const runtimeMenu = document.querySelector("#runtime-menu-button");
    if (runtimeMenu && isVisible(runtimeMenu)) {
      runtimeMenu.click();
      await sleep(350);
      const menuItems = queryAllDeep('[role="menuitem"], .goog-menuitem');
      for (const item of menuItems) {
        if (!isVisible(item)) continue;
        const txt = (item.innerText || item.textContent || "").toLowerCase();
        if (
          txt.includes("change runtime type") ||
          txt.includes("更改运行时类型") ||
          txt.includes("變更執行階段類型") ||
          txt.includes("ランタイムのタイプを変更")
        ) {
          item.click();
          await sleep(450);
          return true;
        }
      }
      // Close stray menu
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    }
    return false;
  }

  function findActiveRuntimeDialog() {
    const dialogs = queryAllDeep('mwc-dialog[open], md-dialog[open], [role="dialog"]');
    for (const dlg of dialogs) {
      if (!isVisible(dlg)) continue;
      const txt = (dlg.innerText || dlg.textContent || "").toLowerCase();
      if (
        txt.includes("hardware accelerator") ||
        txt.includes("硬件加速器") ||
        txt.includes("硬體加速器") ||
        txt.includes("runtime type") ||
        txt.includes("运行时类型")
      ) {
        return dlg;
      }
    }
    return null;
  }

  async function selectHardwareInDialog(dlg, targetHw, highMem) {
    const targetUpper = String(targetHw || "A100").toUpperCase();
    const matchers = {
      H100: /\bh100\b/i,
      G4: /\bg4\b/i,
      A100: /\ba100\b/i,
      L4: /\bl4\b/i,
      T4: /\bt4\b/i,
      V5E1: /\bv5e\b|\bv5e-?1\b/i,
      V6E1: /\bv6e\b|\bv6e-?1\b/i,
      CPU: /\bcpu\b/i,
    };
    const re = matchers[targetUpper] || new RegExp(`\\b${targetUpper}\\b`, "i");

    // Strictly isolated inside the open runtime dialog subtree
    const labels = queryAllDeep("label, .hardware-option, md-radio, mwc-radio", dlg);
    let selected = false;
    for (const el of labels) {
      if (!isVisible(el)) continue;
      const container = el.closest("label") || el.parentElement || el;
      const txt = (container.innerText || container.textContent || "").trim();
      if (!re.test(txt)) continue;
      const radio =
        container.querySelector('md-radio, mwc-radio, input[type="radio"]') ||
        (el.tagName.toLowerCase().includes("radio") ? el : null);
      if (radio) {
        if (radio.disabled || radio.getAttribute("aria-disabled") === "true") {
          return { ok: false, reason: `目标规格 ${targetUpper} 当前在网页弹窗中不可选` };
        }
        radio.click();
        await sleep(220);
        const isChecked =
          radio.checked === true ||
          radio.getAttribute("aria-checked") === "true" ||
          radio.hasAttribute("checked");
        if (!isChecked) {
          container.click();
          await sleep(200);
        }
        selected = true;
        break;
      }
    }

    if (!selected) {
      return { ok: false, reason: `未在弹窗中找到 ${targetUpper} 单选项` };
    }

    if (highMem) {
      const switches = queryAllDeep('md-switch, mwc-switch, input[type="checkbox"]', dlg);
      for (const sw of switches) {
        const ctx = (sw.parentElement?.innerText || "").toLowerCase();
        if (ctx.includes("high-ram") || ctx.includes("高 ram") || ctx.includes("高内存")) {
          const on = sw.selected === true || sw.checked === true || sw.getAttribute("aria-checked") === "true";
          if (!on && !sw.disabled) {
            sw.click();
            await sleep(150);
          }
          break;
        }
      }
    }

    // Click Save button inside the dialog
    const buttons = queryAllDeep("button, md-filled-button, md-text-button, mwc-button", dlg);
    for (const btn of buttons) {
      if (!isVisible(btn)) continue;
      const txt = (btn.innerText || btn.textContent || "").trim().toLowerCase();
      if (["save", "保存", "儲存", "保存する"].includes(txt)) {
        btn.click();
        await sleep(400);
        return { ok: true };
      }
    }
    return { ok: false, reason: "未找到保存按钮" };
  }

  async function triggerConnectButton() {
    const host = document.querySelector("colab-connect-button");
    if (!host) return false;
    const candidates = queryAllDeep("button, colab-toolbar-button", host);
    for (const btn of candidates) {
      if (!isVisible(btn)) continue;
      const txt = (btn.innerText || btn.textContent || "").trim().toLowerCase();
      if (
        txt.includes("connect") ||
        txt.includes("reconnect") ||
        txt.includes("连接") ||
        txt.includes("重新连接") ||
        txt.includes("連線")
      ) {
        btn.click();
        return true;
      }
    }
    return false;
  }

  async function runAttempt(targetHw, highMem) {
    // 1. Strict Human Safety Gate first (NEVER touch login/CAPTCHA)
    const gate = detectHumanGate();
    if (gate) return { status: "paused_human", ...gate };

    // 2. Check if already connected
    const conn = isRuntimeConnected();
    if (conn.connected) {
      return {
        status: "connected",
        gpuHint: conn.gpuHint || targetHw,
        message: `检测到 Colab 网页端已连上 ${conn.gpuHint || targetHw}`,
      };
    }
    if (conn.connecting) {
      return { status: "waiting", message: "Colab 网页端正在分配/连接中，等待结果" };
    }

    // 3. Dismiss any stale "Cannot connect to GPU backend" notice from previous round
    const staleErr = detectBackendErrorDialog();
    if (staleErr) {
      dismissInformationalDialog(staleErr.dialog);
      await sleep(300);
    }

    // 4. Open Change Runtime Type dialog & select target hardware
    const opened = await openChangeRuntimeDialog();
    if (opened) {
      const dlg = findActiveRuntimeDialog();
      if (dlg) {
        const sel = await selectHardwareInDialog(dlg, targetHw, highMem);
        if (!sel.ok) {
          dismissInformationalDialog(dlg);
          return { status: "retry", message: sel.reason };
        }
      }
    }

    // 5. Re-check Human Gate before clicking Connect
    const gate2 = detectHumanGate();
    if (gate2) return { status: "paused_human", ...gate2 };

    const clicked = await triggerConnectButton();
    if (!clicked) {
      return { status: "retry", message: "未找到 Connect 按钮（可能正在连接或页面未完全加载）" };
    }

    // 6. Wait briefly to catch instant connection, backend error, or human challenge
    await sleep(3500);

    const gate3 = detectHumanGate();
    if (gate3) return { status: "paused_human", ...gate3 };

    const afterConn = isRuntimeConnected();
    if (afterConn.connected) {
      return {
        status: "connected",
        gpuHint: afterConn.gpuHint || targetHw,
        message: `已成功连上 ${afterConn.gpuHint || targetHw}`,
      };
    }

    const errDlg = detectBackendErrorDialog();
    if (errDlg) {
      const isQuota =
        errDlg.text.includes("usage limit") || errDlg.text.includes("使用上限");
      dismissInformationalDialog(errDlg.dialog);
      return {
        status: "retry",
        backoffSec: isQuota ? 180 : 45,
        message: isQuota
          ? "触发网页端配额冷却提示，自动延长退避等待"
          : `网页端暂无 ${targetHw} 库存，下轮顺位重试`,
      };
    }

    return {
      status: "attempting",
      message: `已向 Colab Web 发起 ${targetHw} 连接请求，等待分配结果`,
    };
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg && msg.type === "COLABHUB_RUN_ATTEMPT") {
      runAttempt(msg.target, Boolean(msg.highMem))
        .then((res) => sendResponse(res))
        .catch((err) => sendResponse({ status: "error", message: err?.message || String(err) }));
      return true;
    }
    return false;
  });
})();
