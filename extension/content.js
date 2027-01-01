// Antigravity-ColabHub Content Script (https://colab.research.google.com/*)
// Safety policy:
// - NEVER bypasses, clicks through, or solves CAPTCHAs / anti-bot challenges / login prompts.
// - Immediately pauses and notifies the user if any login or human verification dialog appears.
// - Operates only on Colab's standard runtime selection dialog and connect button on your logged-in tab.

(function () {
  if (window.__colabhubContentLoaded) return;
  window.__colabhubContentLoaded = true;

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const escapeRe = (s) => String(s).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

  function isVisible(el) {
    if (!el) return false;
    const st = window.getComputedStyle(el);
    if (st.display === "none" || st.visibility === "hidden" || st.opacity === "0") {
      return false;
    }
    const rect = el.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) return true;
    // Lit / Material Web 3 dialog hosts (md-dialog[open], mwc-dialog[open]) often report 0x0 on the host
    // while their shadowRoot <dialog> / .surface carries the real geometry.
    if (el.shadowRoot) {
      const inner = el.shadowRoot.querySelector(
        "dialog[open], .mdc-dialog--open, .container, .surface, [role='dialog']"
      );
      if (inner) {
        const ir = inner.getBoundingClientRect();
        if (ir.width > 0 && ir.height > 0) return true;
      }
    }
    return false;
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

  // Extract visible human text recursively across Shadow DOM while ignoring <style>/<script>/<template>
  function getDeepText(node) {
    if (!node) return "";
    if (node.nodeType === Node.TEXT_NODE) {
      return node.nodeValue || "";
    }
    if (node.nodeType === Node.ELEMENT_NODE) {
      const tag = node.tagName.toUpperCase();
      if (tag === "STYLE" || tag === "SCRIPT" || tag === "TEMPLATE" || tag === "NOSCRIPT") {
        return "";
      }
      try {
        const st = window.getComputedStyle(node);
        if (st.display === "none" || st.visibility === "hidden") return "";
      } catch {}
    }
    const parts = [];
    if (node.shadowRoot) {
      parts.push(getDeepText(node.shadowRoot));
    }
    for (const child of node.childNodes || []) {
      parts.push(getDeepText(child));
    }
    return parts.join(" ").replace(/\s+/g, " ").trim();
  }

  function getOpenDialogs() {
    const dialogs = queryAllDeep(
      'mwc-dialog[open], md-dialog[open], dialog[open], [role="dialog"], [role="alertdialog"]'
    );
    return dialogs.filter((dlg) => isVisible(dlg));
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
    for (const dlg of getOpenDialogs()) {
      const txt = getDeepText(dlg).toLowerCase();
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
      const hasLoginWord =
        txt.includes("sign in") || txt.includes("登录") || txt.includes("登入");
      const hasAcctContext =
        txt.includes("google") || txt.includes("colab") || txt.includes("账号") || txt.includes("账户");
      if (hasLoginWord && hasAcctContext) {
        return { reason: "login_dialog", message: "Colab 提示需要登录 Google 账号，已暂停" };
      }
    }
    return null;
  }

  function detectBackendErrorDialog() {
    for (const dlg of getOpenDialogs()) {
      const txt = getDeepText(dlg).toLowerCase();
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
      const t = getDeepText(btn).trim().toLowerCase();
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
    return getDeepText(host);
  }

  function isRuntimeConnected() {
    const txt = getConnectWidgetText();
    if (!txt) return { connected: false, isCpu: false, gpuHint: "" };
    const lower = txt.toLowerCase();
    const isBusy =
      lower.includes("connecting") ||
      lower.includes("initializing") ||
      lower.includes("allocating") ||
      lower.includes("正在连接") ||
      lower.includes("正在初始化") ||
      lower.includes("正在分配");
    if (isBusy) return { connected: false, connecting: true, isCpu: false, gpuHint: "" };

    const hasSystemMeters =
      (lower.includes("ram") && (lower.includes("disk") || txt.includes("磁盘"))) ||
      (txt.includes("内存") && txt.includes("磁盘"));
    const hasAccelMeters =
      lower.includes("vram") ||
      lower.includes("gpu ram") ||
      txt.includes("gpu 内存") ||
      txt.includes("显存") ||
      lower.includes("tpu");

    if (hasSystemMeters || hasAccelMeters) {
      const m = txt.match(/\b(H100|G4|A100|L4|T4|V5e|V6e|TPU)\b/i);
      if (m) {
        return { connected: true, isCpu: false, gpuHint: m[1].toUpperCase() };
      }
      if (hasAccelMeters) {
        return { connected: true, isCpu: false, gpuHint: "GPU" };
      }
      // Only system RAM + Disk without any GPU/TPU indicator => plain CPU runtime
      return { connected: true, isCpu: true, gpuHint: "CPU" };
    }
    return { connected: false, isCpu: false, gpuHint: "" };
  }

  function findRuntimeMenuButton() {
    const byId = queryAllDeep("#runtime-menu-button, [id='runtime-menu-button'], colab-menu-button[id*='runtime']").find(
      (el) => isVisible(el)
    );
    if (byId) return byId;
    const menuBtns = queryAllDeep("colab-menu-button, .goog-menu-button, [role='menubar'] [role='menuitem']");
    for (const btn of menuBtns) {
      if (!isVisible(btn)) continue;
      const txt = getDeepText(btn).trim();
      if (/^(代码执行程序|程式碼執行階段|執行階段|Runtime|运行时|ランタイム|런타임)$/i.test(txt)) {
        return btn;
      }
    }
    return null;
  }

  async function tryExpandCollapsedHeader() {
    const toggles = queryAllDeep(
      "#toggle-header-button, [id*='toggle-header'], [aria-label*='Toggle header' i], [aria-label*='切换标题'], [aria-label*='切換標題'], [title*='Toggle header' i]"
    );
    const toggle = toggles.find((el) => isVisible(el));
    if (!toggle) return false;
    toggle.click();
    await sleep(450);
    return Boolean(findRuntimeMenuButton());
  }

  function findConnectDropdownButton() {
    const host =
      document.querySelector("colab-connect-button") ||
      document.querySelector("#top-toolbar colab-connect-button");
    if (!host) return null;
    const candidates = queryAllDeep(
      "button, colab-toolbar-button, md-icon-button, [role='button']",
      host
    ).filter((el) => isVisible(el));
    const byAria = candidates.find((el) => {
      const label = [
        el.getAttribute("aria-label") || "",
        el.getAttribute("title") || "",
        el.id || "",
      ]
        .join(" ")
        .trim();
      return (
        /connect-dropdown|additional\s+connection|其他连接选项|其他連線選項|その他の接続オプション|추가\s*연결\s*옵션|dropdown|下拉/i.test(
          label
        ) || el.getAttribute("aria-haspopup") === "menu"
      );
    });
    if (byAria) return byAria;
    // Rightmost button inside colab-connect-button is normally the dropdown arrow when >=2 buttons exist.
    return candidates.length >= 2 ? candidates[candidates.length - 1] : null;
  }

  async function clickChangeRuntimeMenuItem() {
    const menuItems = queryAllDeep('[role="menuitem"], .goog-menuitem, md-menu-item, mwc-list-item');
    for (const item of menuItems) {
      if (!isVisible(item)) continue;
      const txt = getDeepText(item).toLowerCase();
      if (
        txt.includes("change runtime type") ||
        txt.includes("更改运行时类型") ||
        txt.includes("變更執行階段類型") ||
        txt.includes("ランタイムのタイプを変更") ||
        txt.includes("런타임 유형 변경")
      ) {
        item.click();
        await sleep(450);
        return true;
      }
    }
    return false;
  }

  async function openChangeRuntimeDialog() {
    // Path 1: Standard top menu bar #runtime-menu-button (auto-expands collapsed header if hidden)
    let runtimeMenu = findRuntimeMenuButton();
    if (!runtimeMenu) {
      await tryExpandCollapsedHeader();
      runtimeMenu = findRuntimeMenuButton();
    }
    if (runtimeMenu && isVisible(runtimeMenu)) {
      runtimeMenu.click();
      await sleep(350);
      if (await clickChangeRuntimeMenuItem()) {
        return true;
      }
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      await sleep(180);
    }

    // Path 2: Collapsed top-bar fallback -> top-right colab-connect-button dropdown arrow
    const dropdownBtn = findConnectDropdownButton();
    if (dropdownBtn && isVisible(dropdownBtn)) {
      dropdownBtn.click();
      await sleep(350);
      if (await clickChangeRuntimeMenuItem()) {
        return true;
      }
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    }
    return false;
  }

  function findActiveRuntimeDialog() {
    for (const dlg of getOpenDialogs()) {
      const txt = getDeepText(dlg).toLowerCase();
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
    const re = matchers[targetUpper] || new RegExp(`\\b${escapeRe(targetUpper)}\\b`, "i");

    // Inspect each individual radio control directly so we never click a group container's first radio (CPU)
    const radios = queryAllDeep('md-radio, mwc-radio, input[type="radio"], [role="radio"]', dlg);
    let selected = false;
    for (const radio of radios) {
      if (!isVisible(radio)) continue;
      const ariaLbl = String(radio.getAttribute("aria-label") || "").trim();
      const radioId = radio.getAttribute("id") || "";
      let labelEl = radio.closest("label");
      if (!labelEl && radioId) {
        const rootNode = radio.getRootNode();
        if (rootNode && rootNode.querySelector) {
          labelEl = rootNode.querySelector(`label[for="${CSS.escape(radioId)}"]`);
        }
      }
      // Only inspect parent container if it contains a single radio button (avoid radio-group container)
      const parent = radio.parentElement;
      const singleParent =
        parent && queryAllDeep('md-radio, mwc-radio, input[type="radio"], [role="radio"]', parent).length === 1
          ? parent
          : null;
      const candidateText = [
        ariaLbl,
        labelEl ? getDeepText(labelEl) : "",
        singleParent ? getDeepText(singleParent) : "",
      ]
        .filter(Boolean)
        .join(" ")
        .trim();

      if (!candidateText || !re.test(candidateText)) continue;

      if (radio.disabled || radio.getAttribute("aria-disabled") === "true") {
        return { ok: false, reason: `目标规格 ${targetUpper} 当前在网页弹窗中不可选` };
      }
      radio.click();
      await sleep(220);
      const isChecked =
        radio.checked === true ||
        radio.getAttribute("aria-checked") === "true" ||
        radio.hasAttribute("checked");
      if (!isChecked && (labelEl || singleParent)) {
        (labelEl || singleParent).click();
        await sleep(200);
      }
      selected = true;
      break;
    }

    if (!selected) {
      return { ok: false, reason: `未在弹窗中找到 ${targetUpper} 单选项` };
    }

    // Sync High-RAM toggle cleanly (turn ON when highMem=true, turn OFF when highMem=false)
    const switches = queryAllDeep('md-switch, mwc-switch, input[type="checkbox"]', dlg);
    for (const sw of switches) {
      const ctx = getDeepText(sw.closest("label") || sw.parentElement).toLowerCase();
      if (ctx.includes("high-ram") || ctx.includes("高 ram") || ctx.includes("高内存")) {
        const isOn =
          sw.selected === true || sw.checked === true || sw.getAttribute("aria-checked") === "true";
        if (Boolean(highMem) !== isOn && !sw.disabled && sw.getAttribute("aria-disabled") !== "true") {
          sw.click();
          await sleep(150);
        }
        break;
      }
    }

    const buttons = queryAllDeep("button, md-filled-button, md-text-button, mwc-button", dlg);
    for (const btn of buttons) {
      if (!isVisible(btn)) continue;
      const txt = getDeepText(btn).trim().toLowerCase();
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
      const txt = getDeepText(btn).trim().toLowerCase();
      if (!txt) continue;
      // Never click Disconnect / Manage sessions buttons
      if (
        txt.includes("disconnect") ||
        txt.includes("断开") ||
        txt.includes("中斷") ||
        txt.includes("manage") ||
        txt.includes("管理会话") ||
        txt.includes("terminate")
      ) {
        continue;
      }
      if (
        txt === "connect" ||
        txt === "reconnect" ||
        txt.startsWith("connect ") ||
        txt.startsWith("reconnect ") ||
        txt === "连接" ||
        txt === "重新连接" ||
        txt === "連線" ||
        txt === "重新連線"
      ) {
        btn.click();
        return true;
      }
    }
    return false;
  }

  function matchesTarget(conn, targetHw) {
    if (!conn.connected) return false;
    const targetUpper = String(targetHw || "A100").toUpperCase();
    if (targetUpper === "CPU") return true;
    // Never classify a plain CPU runtime as a successfully acquired GPU/TPU
    if (conn.isCpu) return false;
    if (conn.gpuHint && conn.gpuHint !== "GPU") {
      return conn.gpuHint.toUpperCase() === targetUpper || targetUpper.startsWith(conn.gpuHint.toUpperCase());
    }
    return true;
  }

  async function runAttempt(targetHw, highMem) {
    // 1. Strict Human Safety Gate first (NEVER touch login/CAPTCHA)
    const gate = detectHumanGate();
    if (gate) return { status: "paused_human", ...gate };

    // 2. Check if already connected to target hardware
    const conn = isRuntimeConnected();
    if (matchesTarget(conn, targetHw)) {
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

    // 4. Open Change Runtime Type dialog & select target hardware (do NOT blind-connect if dialog fails)
    const opened = await openChangeRuntimeDialog();
    const dlg = opened ? findActiveRuntimeDialog() : null;
    if (!opened || !dlg) {
      return {
        status: "retry",
        message: "未能打开「更改运行时类型」弹窗（请确认 Colab 笔记本已加载完成），跳过盲点连接",
      };
    }
    const sel = await selectHardwareInDialog(dlg, targetHw, highMem);
    if (!sel.ok) {
      dismissInformationalDialog(dlg);
      return { status: "retry", message: sel.reason };
    }

    // 5. Re-check Human Gate before clicking Connect
    const gate2 = detectHumanGate();
    if (gate2) return { status: "paused_human", ...gate2 };

    // Saving a new runtime type may already trigger auto-connect; click Connect only if not already connecting/connected
    const midConn = isRuntimeConnected();
    if (!midConn.connecting && !matchesTarget(midConn, targetHw)) {
      const clicked = await triggerConnectButton();
      if (!clicked && !isRuntimeConnected().connecting) {
        return { status: "retry", message: "未找到 Connect 按钮（可能正在连接或页面未完全加载）" };
      }
    }

    // 6. Wait briefly to catch instant connection, backend error, or human challenge
    await sleep(3500);

    const gate3 = detectHumanGate();
    if (gate3) return { status: "paused_human", ...gate3 };

    const afterConn = isRuntimeConnected();
    if (matchesTarget(afterConn, targetHw)) {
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

  function probePageState() {
    const conn = isRuntimeConnected();
    const txt = getConnectWidgetText().toLowerCase();
    const looksDisconnected =
      !conn.connected &&
      !conn.connecting &&
      (txt.includes("reconnect") || txt.includes("重新连接") || txt.includes("重新連線") || txt.includes("connect") || txt.includes("连接"));
    return {
      connected: conn.connected,
      connecting: Boolean(conn.connecting),
      isCpu: Boolean(conn.isCpu),
      gpuHint: conn.gpuHint || "",
      pageHidden: document.visibilityState === "hidden",
      looksDisconnected,
    };
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg && msg.type === "COLABHUB_PROBE_STATE") {
      try {
        sendResponse({ ok: true, ...probePageState() });
      } catch (err) {
        sendResponse({ ok: false, error: err?.message || String(err) });
      }
      return false;
    }
    if (msg && msg.type === "COLABHUB_RUN_ATTEMPT") {
      runAttempt(msg.target, Boolean(msg.highMem))
        .then((res) => sendResponse(res))
        .catch((err) => sendResponse({ status: "error", message: err?.message || String(err) }));
      return true;
    }
    return false;
  });
})();
