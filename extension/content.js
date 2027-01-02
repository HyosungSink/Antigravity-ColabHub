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
    const seenRoots = new Set();
    const visit = (node) => {
      if (!node || seenRoots.has(node)) return;
      seenRoots.add(node);
      if (node.shadowRoot) visit(node.shadowRoot);
      if (!node.querySelectorAll) return;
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

  function dispatchClosureClick(el) {
    if (!el) return;
    const r = el.getBoundingClientRect();
    const base = {
      bubbles: true,
      cancelable: true,
      composed: true,
      view: window,
      button: 0,
      clientX: r.left + r.width / 2,
      clientY: r.top + r.height / 2,
    };
    el.dispatchEvent(new MouseEvent("mouseover", { ...base, buttons: 0 }));
    el.dispatchEvent(new MouseEvent("mousedown", { ...base, buttons: 1 }));
    el.dispatchEvent(new MouseEvent("mouseup", { ...base, buttons: 0 }));
    const cls = typeof el.className === "string" ? el.className : "";
    if (!cls.includes("goog-menu-button") && !cls.includes("goog-menuitem")) {
      el.click();
    }
  }

  // Extract visible human text recursively across Shadow DOM & <slot> projections
  // while ignoring <style>/<script>/<template> and avoiding duplicate slotted nodes.
  function getDeepText(node) {
    const seen = new Set();
    const walk = (n) => {
      if (!n || seen.has(n)) return "";
      seen.add(n);
      if (n.nodeType === Node.TEXT_NODE) {
        return n.nodeValue || "";
      }
      if (n.nodeType === Node.ELEMENT_NODE) {
        const tag = String(n.tagName || "").toUpperCase();
        if (tag === "STYLE" || tag === "SCRIPT" || tag === "TEMPLATE" || tag === "NOSCRIPT") {
          return "";
        }
        try {
          const st = window.getComputedStyle(n);
          if (st.display === "none" || st.visibility === "hidden") return "";
        } catch {}
      }
      const parts = [];
      if (n.shadowRoot) {
        parts.push(walk(n.shadowRoot));
      }
      if (
        n.nodeType === Node.ELEMENT_NODE &&
        (String(n.tagName || "").toUpperCase() === "SLOT" || typeof n.assignedNodes === "function") &&
        typeof n.assignedNodes === "function"
      ) {
        let assigned = [];
        try {
          assigned = n.assignedNodes({ flatten: true }) || [];
        } catch {
          try {
            assigned = n.assignedNodes() || [];
          } catch {}
        }
        if (assigned.length > 0) {
          for (const a of assigned) {
            parts.push(walk(a));
          }
          return parts.join(" ");
        }
      }
      for (const child of n.childNodes || []) {
        parts.push(walk(child));
      }
      return parts.join(" ");
    };
    return walk(node).replace(/\s+/g, " ").trim();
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

  function detectTooManySessionsDialog() {
    for (const dlg of getOpenDialogs()) {
      const txt = getDeepText(dlg).toLowerCase();
      if (
        txt.includes("会话太多") ||
        txt.includes("打开的会话太多") ||
        txt.includes("终止一个现有的会话") ||
        txt.includes("工作階段過多") ||
        txt.includes("開啟的工作階段過多") ||
        txt.includes("終止現有的工作階段") ||
        txt.includes("too many sessions") ||
        txt.includes("too many active sessions") ||
        txt.includes("terminate other sessions") ||
        txt.includes("terminate an existing session") ||
        txt.includes("セッションが多すぎます") ||
        txt.includes("세션이 너무 많습니다")
      ) {
        return { dialog: dlg, text: txt.slice(0, 200) };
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

  function normalizeHwName(raw) {
    const u = String(raw || "").trim().toUpperCase().replace(/[^A-Z0-9-]/g, "");
    if (!u) return "";
    if (u === "V28" || u === "V2-8") return "V2-8";
    if (u === "V5E" || u === "V5E-1" || u === "V5E1") return "V5E1";
    if (u === "V6E" || u === "V6E-1" || u === "V6E1") return "V6E1";
    return u;
  }

  function detectDowngradeToast() {
    const candidates = queryAllDeep(
      'colab-snackbar, mwc-snackbar, md-snackbar, paper-toast, [role="status"], [role="alert"], .snackbar, .colab-snackbar'
    );
    for (const el of candidates) {
      if (!isVisible(el)) continue;
      const rawTxt = getDeepText(el);
      if (!rawTxt || rawTxt.length > 320) continue;
      const lower = rawTxt.toLowerCase();
      const isDowngrade =
        lower.includes("所选的 gpu 类型不可用") ||
        lower.includes("所选的加速器不可用") ||
        lower.includes("所選的 gpu 類型無法使用") ||
        lower.includes("selected gpu type is unavailable") ||
        lower.includes("selected accelerator is unavailable") ||
        ((lower.includes("您现在已连接到") ||
          lower.includes("您目前已連線至") ||
          lower.includes("you are now connected to")) &&
          (lower.includes("不可用") ||
            lower.includes("無法使用") ||
            lower.includes("unavailable")));
      if (!isDowngrade) continue;
      let hardware = "";
      const clauseMatch = rawTxt.match(/(?:已连接到|已連線至|connected\s+to)\s*([\s\S]*)/i);
      if (clauseMatch && clauseMatch[1]) {
        const afterClause = clauseMatch[1];
        const hwMatch = afterClause.match(
          /\b(H100|G4|A100|L4|T4|V6e-?1|V5e-?1|V2-?8|V6e|V5e|TPU|CPU)\b/i
        );
        if (hwMatch) {
          hardware = normalizeHwName(hwMatch[1]);
        } else if (/\b(?:python\s*3|compute\s+engine)\b/i.test(afterClause)) {
          hardware = "CPU";
        }
      }
      return {
        element: el,
        hardware,
        text: rawTxt.slice(0, 180),
      };
    }
    return null;
  }

  function dismissDowngradeToast(el) {
    if (!el) return;
    const buttons = queryAllDeep("button, md-icon-button, mwc-icon-button, colab-toolbar-button", el);
    for (const btn of buttons) {
      if (!isVisible(btn)) continue;
      const meta = getControlMeta(btn);
      const comb = `${meta.label} ${meta.text}`.trim().toLowerCase();
      if (
        comb === "×" ||
        comb === "x" ||
        comb.includes("close") ||
        comb.includes("dismiss") ||
        comb.includes("关闭") ||
        comb.includes("關閉")
      ) {
        btn.click();
        return;
      }
    }
  }

  function dismissInformationalDialog(dlg) {
    if (!dlg) return false;
    const buttons = queryAllDeep(
      "button, md-text-button, md-filled-button, md-outlined-button, md-filled-tonal-button, mwc-button",
      dlg
    );
    for (const btn of buttons) {
      if (!isVisible(btn)) continue;
      const t = getDeepText(btn).trim().toLowerCase();
      if (["ok", "close", "dismiss", "cancel", "关闭", "關閉", "确定", "確定", "取消", "知道了"].includes(t)) {
        btn.click();
        return true;
      }
    }
    return false;
  }

  function getDeepAttributesText(root) {
    if (!root) return "";
    const parts = [];
    const seen = new Set();
    const visit = (node) => {
      if (!node || seen.has(node)) return;
      seen.add(node);
      if (node.nodeType === Node.ELEMENT_NODE) {
        for (const attr of ["aria-label", "title", "data-tooltip", "tooltip"]) {
          const val = node.getAttribute(attr);
          if (val && val.trim()) parts.push(val.trim());
        }
      }
      if (node.shadowRoot) visit(node.shadowRoot);
      for (const child of node.childNodes || []) {
        if (child.nodeType === Node.ELEMENT_NODE) visit(child);
      }
    };
    visit(root);
    return parts.join(" ").replace(/\s+/g, " ").trim();
  }

  function getConnectWidgetText() {
    const host =
      document.querySelector("colab-connect-button") ||
      document.querySelector("#top-toolbar colab-connect-button");
    if (!host) return "";
    return getDeepText(host);
  }

  function getConnectWidgetMeta() {
    const host =
      document.querySelector("colab-connect-button") ||
      document.querySelector("#top-toolbar colab-connect-button");
    if (!host) return { text: "", attrs: "", combined: "" };
    const text = getDeepText(host);
    const attrs = getDeepAttributesText(host);
    const combined = `${text} ${attrs}`.replace(/\s+/g, " ").trim();
    return { text, attrs, combined };
  }

  function isRuntimeConnected() {
    const meta = getConnectWidgetMeta();
    const txt = meta.text;
    const combined = meta.combined;
    if (!combined) return { connected: false, isCpu: false, gpuHint: "" };
    const lower = txt.toLowerCase();
    const combinedLower = combined.toLowerCase();
    const isBusy =
      lower.includes("connecting") ||
      lower.includes("initializing") ||
      lower.includes("allocating") ||
      lower.includes("正在连接") ||
      lower.includes("正在初始化") ||
      lower.includes("正在分配");
    if (isBusy) return { connected: false, connecting: true, isCpu: false, gpuHint: "" };

    const hasSystemMeters =
      (combinedLower.includes("ram") && (combinedLower.includes("disk") || combined.includes("磁盘"))) ||
      (combined.includes("内存") && combined.includes("磁盘")) ||
      combinedLower.includes("connected to") ||
      combined.includes("已连接到");
    const hasAccelMeters =
      combinedLower.includes("vram") ||
      combinedLower.includes("gpu ram") ||
      combined.includes("gpu 内存") ||
      combined.includes("显存") ||
      combinedLower.includes("tpu");

    if (hasSystemMeters || hasAccelMeters) {
      // Check BOTH visible text and aria-label/title attributes (Colab often puts "(L4)" / "(A100)" / "(T4)" in tooltip/aria-label!)
      const m = combined.match(/\b(H100|G4|A100|L4|T4|V6e-?1|V5e-?1|V2-?8|V6e|V5e|TPU)\b/i);
      if (m) {
        return { connected: true, isCpu: false, gpuHint: normalizeHwName(m[1]) };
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
    const menuBtns = queryAllDeep(
      "colab-menu-button, .goog-menu-button, [role='menubar'] button, [role='menubar'] [role='button'], [role='menubar'] [role='menuitem']"
    );
    for (const btn of menuBtns) {
      if (!isVisible(btn)) continue;
      const txt = getDeepText(btn).trim();
      if (/^(代码执行程序|程式碼執行階段|執行階段|Runtime|运行时|ランタイム|런타임)$/i.test(txt)) {
        return btn;
      }
    }
    return null;
  }

  function isShadowAncestor(ancestor, node) {
    let cur = node;
    while (cur) {
      if (cur === ancestor) return true;
      cur = cur.parentNode || (cur instanceof ShadowRoot ? cur.host : null);
    }
    return false;
  }

  function getControlMeta(el) {
    const root = el.getRootNode ? el.getRootNode() : null;
    const host = root instanceof ShadowRoot ? root.host : null;
    const attrs = (node) =>
      node
        ? [
            node.getAttribute("aria-label") || "",
            node.getAttribute("title") || "",
            node.id || "",
            typeof node.className === "string" ? node.className : "",
          ]
        : [];
    const label = [...attrs(el), ...attrs(host)].join(" ").replace(/\s+/g, " ").trim();
    const text = getDeepText(el).trim();
    const hasPopup =
      el.getAttribute("aria-haspopup") ||
      (host ? host.getAttribute("aria-haspopup") : "") ||
      "";
    return { label, text, hasPopup: String(hasPopup).toLowerCase() };
  }

  async function tryExpandCollapsedHeader() {
    // Never collapse an already-visible menu bar or header
    if (findRuntimeMenuButton()) return true;
    const menuBar = document.querySelector(
      "#top-toolbar [role='menubar'], #header [role='menubar'], .colab-menubar, colab-menubar, [role='menubar']"
    );
    if (menuBar && isVisible(menuBar) && menuBar.getBoundingClientRect().height > 0) {
      return false;
    }
    const toggles = queryAllDeep(
      "#toggle-header-button, [id*='toggle-header'], [aria-label*='Toggle header' i], [aria-label*='切换标题'], [aria-label*='切換標題'], [title*='Toggle header' i]"
    );
    const toggle = toggles.find((el) => isVisible(el));
    if (!toggle) return false;
    const ariaExpanded = toggle.getAttribute("aria-expanded");
    if (ariaExpanded === "true") {
      return false;
    }
    const headerEl =
      document.querySelector("#header, colab-header, #top-menubar") || menuBar;
    const headerCollapsed =
      ariaExpanded === "false" ||
      !headerEl ||
      !isVisible(headerEl) ||
      headerEl.getBoundingClientRect().height === 0;
    if (!headerCollapsed) {
      return false;
    }
    toggle.click();
    await sleep(450);
    return Boolean(findRuntimeMenuButton());
  }

  function findConnectDropdownButton() {
    const host =
      document.querySelector("colab-connect-button") ||
      document.querySelector("#top-toolbar colab-connect-button");
    if (!host) return null;
    const rawCandidates = queryAllDeep(
      "button, colab-toolbar-button, md-icon-button, [role='button']",
      host
    ).filter((el) => isVisible(el));

    // Deduplicate Shadow DOM host vs inner <button> elements by keeping innermost controls
    const leafCandidates = rawCandidates.filter(
      (el) => !rawCandidates.some((other) => other !== el && isShadowAncestor(el, other))
    );

    const forbiddenRe = /disconnect|manage|terminate|断开|中斷|管理|终止|終止/i;
    const safeCandidates = leafCandidates.filter((el) => {
      const meta = getControlMeta(el);
      const combined = `${meta.label} ${meta.text}`;
      return !forbiddenRe.test(combined);
    });

    const explicitDropdownRe =
      /connect-dropdown|additional\s+connection|more\s+options|more\s+actions|dropdown|arrow|chevron|caret|menu|其他连接选项|其他連線選項|更多选项|更多選項|その他の接続オプション|추가\s*연결\s*옵션|下拉/i;
    const byExplicit = safeCandidates.find((el) => {
      const meta = getControlMeta(el);
      if (["menu", "true", "listbox"].includes(meta.hasPopup)) {
        return true;
      }
      return explicitDropdownRe.test(meta.label);
    });
    if (byExplicit) return byExplicit;

    // Right-side split-button caret only when >=2 horizontally distinct buttons exist
    // and the rightmost button is a narrow icon-only caret (never the main Connect button).
    const withRects = safeCandidates
      .map((el) => ({ el, rect: el.getBoundingClientRect(), meta: getControlMeta(el) }))
      .filter((x) => x.rect.width > 0 && x.rect.height > 0)
      .sort((a, b) => a.rect.left - b.rect.left);

    const distinctCols = [];
    for (const item of withRects) {
      if (distinctCols.length === 0 || item.rect.left - distinctCols[distinctCols.length - 1].rect.left >= 12) {
        distinctCols.push(item);
      }
    }
    if (distinctCols.length >= 2) {
      const rightmost = distinctCols[distinctCols.length - 1];
      const txtLower = rightmost.meta.text.toLowerCase();
      const isMainConnectLabel =
        /^(connect|reconnect|连接|重新连接|連線|重新連線)\b/i.test(txtLower) ||
        txtLower.includes("ram") ||
        txtLower.includes("disk");
      if (!isMainConnectLabel && rightmost.rect.width <= 44 && txtLower.length <= 2) {
        return rightmost.el;
      }
    }
    return null;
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
        dispatchClosureClick(item);
        await sleep(500);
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
      dispatchClosureClick(runtimeMenu);
      await sleep(380);
      if (await clickChangeRuntimeMenuItem()) {
        return true;
      }
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      await sleep(180);
    }

    // Path 2: Collapsed top-bar fallback -> top-right colab-connect-button dropdown arrow
    const dropdownBtn = findConnectDropdownButton();
    if (dropdownBtn && isVisible(dropdownBtn)) {
      dispatchClosureClick(dropdownBtn);
      await sleep(380);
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
    const targetUpper = normalizeHwName(targetHw || "A100") || "A100";
    const matchers = {
      H100: /\bh100\b/i,
      G4: /\bg4\b/i,
      A100: /\ba100\b/i,
      L4: /\bl4\b/i,
      T4: /\bt4\b/i,
      "V2-8": /\bv2-?8\b/i,
      V5E1: /\bv5e-?1\b|\bv5e\b/i,
      V6E1: /\bv6e-?1\b|\bv6e\b/i,
      CPU: /\bcpu\b/i,
    };
    const re = matchers[targetUpper] || new RegExp(`\\b${escapeRe(targetUpper)}\\b`, "i");

    // Inspect each individual radio control directly so we never click a group container's first radio (CPU).
    // Material Web (mwc-radio / md-radio) sets opacity: 0 on its native <input> while the host holds value="GPU,H100"
    // and the inner <input> holds aria-label="H100 GPU".
    const radios = queryAllDeep('mwc-radio, md-radio, input[type="radio"], [role="radio"]', dlg);
    let selected = false;
    for (const radio of radios) {
      const rootNode = radio.getRootNode ? radio.getRootNode() : null;
      const shadowHost = rootNode instanceof ShadowRoot ? rootNode.host : null;
      const visTarget = radio.tagName === "INPUT" && shadowHost ? shadowHost : radio;
      if (!isVisible(visTarget)) continue;

      const innerInput = radio.shadowRoot ? radio.shadowRoot.querySelector('input[type="radio"]') : null;
      const rawVal = String(
        radio.value || radio.getAttribute("value") || (innerInput ? innerInput.value : "") || ""
      ).trim();
      const valText = rawVal.replace(/[,_/]+/g, " ");
      const ariaLbl = String(
        radio.getAttribute("aria-label") ||
          (innerInput ? innerInput.getAttribute("aria-label") : "") ||
          (shadowHost ? shadowHost.getAttribute("aria-label") : "") ||
          ""
      ).trim();
      const radioId = radio.getAttribute("id") || "";
      let labelEl = radio.closest("label");
      if (!labelEl && radioId && rootNode && rootNode.querySelector) {
        labelEl = rootNode.querySelector(`label[for="${CSS.escape(radioId)}"]`);
      }
      // Only inspect parent container if it contains a single radio button (avoid radio-group container)
      const parent = radio.parentElement;
      const singleParent =
        parent && queryAllDeep('md-radio, mwc-radio, input[type="radio"], [role="radio"]', parent).length === 1
          ? parent
          : null;
      const candidateText = [
        valText,
        ariaLbl,
        labelEl ? getDeepText(labelEl) : "",
        singleParent ? getDeepText(singleParent) : "",
      ]
        .filter(Boolean)
        .join(" ")
        .trim();

      if (!candidateText || !re.test(candidateText)) continue;

      const isDisabled = Boolean(
        radio.disabled ||
          radio.getAttribute("aria-disabled") === "true" ||
          (innerInput && innerInput.disabled) ||
          (shadowHost && (shadowHost.disabled || shadowHost.getAttribute("aria-disabled") === "true"))
      );
      if (isDisabled) {
        return { ok: false, unavailable: true, reason: `目标规格 ${targetUpper} 当前在网页弹窗中不可选` };
      }
      const clickEl = innerInput || radio;
      clickEl.click();
      await sleep(220);
      const isChecked =
        radio.checked === true ||
        (innerInput && innerInput.checked === true) ||
        radio.getAttribute("aria-checked") === "true" ||
        radio.hasAttribute("checked");
      if (!isChecked && radio !== clickEl) {
        radio.click();
        await sleep(200);
      } else if (!isChecked && (labelEl || singleParent)) {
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
    const switches = queryAllDeep('md-switch, mwc-switch, input[type="checkbox"], [role="switch"]', dlg);
    for (const sw of switches) {
      const innerSw = sw.shadowRoot ? sw.shadowRoot.querySelector('input, [role="switch"]') : null;
      const ctx = [
        sw.getAttribute("aria-label") || "",
        innerSw ? innerSw.getAttribute("aria-label") || "" : "",
        getDeepText(sw.closest("label") || sw.parentElement),
      ]
        .join(" ")
        .toLowerCase();
      if (ctx.includes("high-ram") || ctx.includes("高 ram") || ctx.includes("高内存")) {
        const isOn =
          sw.selected === true ||
          sw.checked === true ||
          (innerSw && innerSw.checked === true) ||
          sw.getAttribute("aria-checked") === "true";
        if (Boolean(highMem) !== isOn && !sw.disabled && sw.getAttribute("aria-disabled") !== "true") {
          sw.click();
          await sleep(150);
        }
        break;
      }
    }

    const buttons = queryAllDeep(
      "button, md-filled-button, md-text-button, md-outlined-button, md-filled-tonal-button, mwc-button",
      dlg
    );
    for (const btn of buttons) {
      if (!isVisible(btn)) continue;
      const txt = getDeepText(btn).trim().toLowerCase();
      if (["save", "保存", "儲存", "保存する"].includes(txt)) {
        const innerBtn = btn.shadowRoot ? btn.shadowRoot.querySelector("button") : null;
        const btnRoot = btn.getRootNode ? btn.getRootNode() : null;
        const btnHost = btnRoot instanceof ShadowRoot ? btnRoot.host : null;
        const saveDisabled = Boolean(
          btn.disabled ||
            btn.getAttribute("aria-disabled") === "true" ||
            (innerBtn && (innerBtn.disabled || innerBtn.getAttribute("aria-disabled") === "true")) ||
            (btnHost && (btnHost.disabled || btnHost.getAttribute("aria-disabled") === "true"))
        );
        if (saveDisabled) {
          // Target hardware + High-RAM are already selected (Round 2+): close cleanly instead of clicking disabled Save
          const dismissed = dismissInformationalDialog(dlg);
          if (!dismissed) {
            document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
          }
          await sleep(250);
          if (findActiveRuntimeDialog()) {
            document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
            await sleep(250);
          }
          if (findActiveRuntimeDialog()) {
            return { ok: false, reason: "运行时弹窗关闭失败（保存按钮为禁用态）" };
          }
          return { ok: true, unchanged: true };
        }
        btn.click();
        await sleep(450);
        await confirmRuntimeChangeDialog();
        if (findActiveRuntimeDialog() && !detectBackendErrorDialog() && !detectTooManySessionsDialog()) {
          document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
          await sleep(250);
        }
        return { ok: true };
      }
    }
    return { ok: false, reason: "未找到保存按钮" };
  }

  async function confirmRuntimeChangeDialog() {
    for (const dlg of getOpenDialogs()) {
      const txt = getDeepText(dlg).toLowerCase();
      if (
        txt.includes("captcha") ||
        txt.includes("sign in") ||
        txt.includes("登录") ||
        txt.includes("会话太多") ||
        txt.includes("too many sessions") ||
        txt.includes("manage sessions") ||
        txt.includes("管理会话") ||
        txt.includes("hardware accelerator") ||
        txt.includes("硬件加速器") ||
        txt.includes("硬體加速器")
      ) {
        continue;
      }
      const isChangeConfirm =
        txt.includes("terminate your current session") ||
        txt.includes("will terminate") ||
        txt.includes("终止您当前的会话") ||
        txt.includes("终止当前会话") ||
        txt.includes("終止您目前的工作階段") ||
        txt.includes("change runtime type");
      if (!isChangeConfirm) continue;
      const buttons = queryAllDeep(
        "button, md-filled-button, md-text-button, md-outlined-button, md-filled-tonal-button, mwc-button",
        dlg
      );
      for (const btn of buttons) {
        if (!isVisible(btn)) continue;
        const bt = getDeepText(btn).trim().toLowerCase();
        if (["ok", "yes", "confirm", "continue", "save", "确定", "確定", "是", "继续", "繼續"].includes(bt)) {
          btn.click();
          await sleep(400);
          return true;
        }
      }
    }
    return false;
  }

  async function triggerConnectButton() {
    const host = document.querySelector("colab-connect-button");
    if (!host) return false;
    const candidates = queryAllDeep("colab-toolbar-button#connect, md-text-button, colab-toolbar-button, button", host);
    for (const btn of candidates) {
      if (!isVisible(btn)) continue;
      const meta = getControlMeta(btn);
      const txt = meta.text.trim().toLowerCase();
      const combined = `${meta.label} ${txt}`.toLowerCase();
      if (!combined.trim()) continue;
      // Never click Disconnect / Manage sessions / Additional connection options dropdown
      if (
        combined.includes("disconnect") ||
        combined.includes("断开") ||
        combined.includes("中斷") ||
        combined.includes("manage") ||
        combined.includes("管理会话") ||
        combined.includes("terminate") ||
        combined.includes("connect-dropdown") ||
        combined.includes("additional connection") ||
        combined.includes("其他连接选项") ||
        combined.includes("其他連線選項")
      ) {
        continue;
      }
      if (
        btn.id === "connect" ||
        txt === "connect" ||
        txt === "reconnect" ||
        txt.startsWith("connect ") ||
        txt.startsWith("reconnect ") ||
        txt === "连接" ||
        txt.startsWith("连接") ||
        txt === "重新连接" ||
        txt.startsWith("重新连接") ||
        txt === "連線" ||
        txt.startsWith("連線") ||
        txt === "重新連線" ||
        txt.startsWith("重新連線")
      ) {
        btn.click();
        return true;
      }
    }
    return false;
  }

  async function clickDisconnectAndDeleteMenuItem() {
    const menuItems = queryAllDeep('[role="menuitem"], .goog-menuitem, md-menu-item, mwc-list-item');
    let fallbackItem = null;
    for (const item of menuItems) {
      if (!isVisible(item)) continue;
      const txt = getDeepText(item).toLowerCase();
      if (txt.includes("manage") || txt.includes("管理会话") || txt.includes("管理工作階段")) {
        continue;
      }
      if (
        txt.includes("disconnect and delete runtime") ||
        txt.includes("断开连接并删除运行时") ||
        txt.includes("中斷連線並刪除執行階段") ||
        txt.includes("ランタイムを接続解除して削除") ||
        txt.includes("런타임 연결 해제 및 삭제")
      ) {
        dispatchClosureClick(item);
        await sleep(450);
        return true;
      }
      if (
        !fallbackItem &&
        (txt.includes("disconnect runtime") ||
          txt.includes("断开运行时") ||
          txt.includes("中斷執行階段"))
      ) {
        fallbackItem = item;
      }
    }
    if (fallbackItem) {
      dispatchClosureClick(fallbackItem);
      await sleep(450);
      return true;
    }
    return false;
  }

  async function confirmDisconnectDialog() {
    for (const dlg of getOpenDialogs()) {
      const txt = getDeepText(dlg).toLowerCase();
      // Never click inside login, CAPTCHA, or Manage Sessions dialogs
      if (
        txt.includes("captcha") ||
        txt.includes("sign in") ||
        txt.includes("登录") ||
        txt.includes("manage sessions") ||
        txt.includes("管理会话") ||
        txt.includes("会话太多") ||
        txt.includes("too many sessions")
      ) {
        continue;
      }
      const isDisconnectConfirm =
        txt.includes("disconnect and delete") ||
        txt.includes("断开连接并删除") ||
        txt.includes("中斷連線並刪除") ||
        txt.includes("terminate") ||
        txt.includes("删除运行时") ||
        txt.includes("刪除執行階段") ||
        txt.includes("are you sure") ||
        txt.includes("确定要") ||
        txt.includes("確定要");
      if (!isDisconnectConfirm) continue;
      const buttons = queryAllDeep(
        "button, md-filled-button, md-text-button, md-outlined-button, md-filled-tonal-button, mwc-button",
        dlg
      );
      for (const btn of buttons) {
        if (!isVisible(btn)) continue;
        const bt = getDeepText(btn).trim().toLowerCase();
        if (
          ["yes", "ok", "confirm", "disconnect", "disconnect and delete", "是", "确定", "確定", "确认", "刪除", "删除", "断开连接并删除"].includes(
            bt
          )
        ) {
          btn.click();
          await sleep(450);
          return true;
        }
      }
    }
    return false;
  }

  async function disconnectAndDeleteCurrentRuntime() {
    let clicked = false;
    let runtimeMenu = findRuntimeMenuButton();
    if (!runtimeMenu) {
      await tryExpandCollapsedHeader();
      runtimeMenu = findRuntimeMenuButton();
    }
    if (runtimeMenu && isVisible(runtimeMenu)) {
      dispatchClosureClick(runtimeMenu);
      await sleep(380);
      clicked = await clickDisconnectAndDeleteMenuItem();
      if (!clicked) {
        document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
        await sleep(180);
      }
    }
    if (!clicked) {
      const dropdownBtn = findConnectDropdownButton();
      if (dropdownBtn && isVisible(dropdownBtn)) {
        dispatchClosureClick(dropdownBtn);
        await sleep(380);
        clicked = await clickDisconnectAndDeleteMenuItem();
        if (!clicked) {
          document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
          await sleep(180);
        }
      }
    }
    if (!clicked) {
      return { ok: false, disconnected: false };
    }
    await confirmDisconnectDialog();
    const deadline = Date.now() + 4500;
    while (Date.now() < deadline) {
      await sleep(300);
      const st = isRuntimeConnected();
      if (!st.connected && !st.connecting) {
        return { ok: true, disconnected: true };
      }
    }
    const finalSt = isRuntimeConnected();
    return { ok: true, disconnected: !finalSt.connected };
  }

  const SPECIFIC_ACCEL_TARGETS = new Set(["H100", "G4", "A100", "L4", "T4", "V2-8", "V5E1", "V6E1"]);

  function isGenericAccelHint(hwUpper) {
    return hwUpper === "GPU" || hwUpper === "TPU";
  }

  function matchesSingleTarget(hwUpper, isCpu, targetHw) {
    const targetUpper = normalizeHwName(targetHw || "A100") || "A100";
    if (targetUpper === "CPU") return true;
    if (isCpu || hwUpper === "CPU") return false;
    if (SPECIFIC_ACCEL_TARGETS.has(targetUpper)) {
      if (!hwUpper || isGenericAccelHint(hwUpper)) return false;
      return hwUpper === targetUpper || targetUpper.startsWith(hwUpper);
    }
    if (hwUpper && !isGenericAccelHint(hwUpper)) {
      return hwUpper === targetUpper || targetUpper.startsWith(hwUpper);
    }
    return Boolean(hwUpper);
  }

  function matchesTarget(conn, targetHw) {
    if (!conn.connected) return false;
    const hintUpper = normalizeHwName(conn.gpuHint || "");
    return matchesSingleTarget(hintUpper, Boolean(conn.isCpu), targetHw);
  }

  function normalizeAllowedTargets(targetHw, allowedTargets) {
    const list = Array.isArray(allowedTargets) && allowedTargets.length > 0 ? allowedTargets : [targetHw];
    const out = [];
    for (const item of list) {
      const norm = normalizeHwName(item);
      if (norm && !out.includes(norm)) out.push(norm);
    }
    const primary = normalizeHwName(targetHw);
    if (primary && !out.includes(primary)) out.unshift(primary);
    return out.length > 0 ? out : ["A100"];
  }

  function findMatchedAllowedTarget(conn, targetHw, allowedTargets) {
    if (!conn.connected) return "";
    const hintUpper = normalizeHwName(conn.gpuHint || "");
    const allowed = normalizeAllowedTargets(targetHw, allowedTargets);
    for (const candidate of allowed) {
      if (matchesSingleTarget(hintUpper, Boolean(conn.isCpu), candidate)) {
        return hintUpper && !isGenericAccelHint(hintUpper) ? hintUpper : candidate;
      }
    }
    return "";
  }

  function isHardwareAllowed(hwName, targetHw, allowedTargets) {
    const hwUpper = normalizeHwName(hwName);
    if (!hwUpper) return false;
    const allowed = normalizeAllowedTargets(targetHw, allowedTargets);
    return allowed.some((cand) => matchesSingleTarget(hwUpper, hwUpper === "CPU", cand));
  }

  async function handleUnwantedDowngrade(targetHw, actualHw, downgradeToast, withPrev) {
    if (downgradeToast && downgradeToast.element) {
      dismissDowngradeToast(downgradeToast.element);
      await sleep(150);
    }
    const disc = await disconnectAndDeleteCurrentRuntime();
    const actualLabel = actualHw || "非目标规格";
    const releaseNote = disc.disconnected
      ? "已自动断开并删除该降级运行时"
      : "已通知后端接管侧自动释放该降级运行时";
    return withPrev({
      status: "downgraded",
      outcome: "miss",
      downgradedTo: actualLabel,
      released: Boolean(disc.disconnected),
      backoffSec: 35,
      message: `Colab 网页端将 ${targetHw} 静默降级为 ${actualLabel}，${releaseNote}`,
    });
  }

  function detectManageSessionsDialog() {
    for (const dlg of getOpenDialogs()) {
      const txt = getDeepText(dlg).toLowerCase();
      if (
        txt.includes("会话太多") ||
        txt.includes("too many sessions") ||
        txt.includes("captcha") ||
        txt.includes("sign in")
      ) {
        continue;
      }
      const hasManageHeading =
        txt.includes("活跃会话") ||
        txt.includes("活动会话") ||
        txt.includes("管理会话") ||
        txt.includes("使用中的工作階段") ||
        txt.includes("active sessions") ||
        txt.includes("manage sessions") ||
        txt.includes("アクティブなセッション");
      const hasTerminateWord =
        txt.includes("终止") || txt.includes("終止") || txt.includes("terminate") || txt.includes("終了") || txt.includes("종료");
      if (hasManageHeading && (hasTerminateWord || txt.includes("ram") || txt.includes("内存") || txt.includes(".ipynb"))) {
        return dlg;
      }
    }
    return null;
  }

  function findTerminateButtonsInDialog(dlg) {
    if (!dlg) return [];
    const raw = queryAllDeep(
      'button, md-text-button, md-filled-button, md-outlined-button, md-filled-tonal-button, mwc-button, colab-toolbar-button, [role="button"]',
      dlg
    ).filter((el) => isVisible(el));
    const leaf = raw.filter(
      (el) => !raw.some((other) => other !== el && isShadowAncestor(el, other))
    );
    const out = [];
    for (const btn of leaf) {
      const isDisabled = Boolean(
        btn.disabled || btn.getAttribute("aria-disabled") === "true"
      );
      if (isDisabled) continue;
      const meta = getControlMeta(btn);
      const t = meta.text.trim().toLowerCase();
      const lbl = meta.label.toLowerCase();
      if (
        t === "终止" ||
        t === "終止" ||
        t === "terminate" ||
        t === "終了" ||
        t === "종료" ||
        lbl.includes("terminate session") ||
        lbl.includes("终止会话")
      ) {
        out.push(btn);
      }
    }
    return out;
  }

  function findSessionRowForButton(btn, dlg) {
    if (!btn || !dlg) return null;
    const semantic = btn.closest
      ? btn.closest('tr, [role="row"], li, [role="listitem"], .session-row, .session, colab-session-row')
      : null;
    if (semantic && semantic !== dlg && findTerminateButtonsInDialog(semantic).length === 1) {
      return semantic;
    }
    let cur = btn.parentNode || (btn.getRootNode && btn.getRootNode() instanceof ShadowRoot ? btn.getRootNode().host : null);
    let best = null;
    let steps = 0;
    while (cur && cur !== dlg && steps < 10) {
      steps++;
      if (cur.nodeType === Node.ELEMENT_NODE) {
        const termCount = findTerminateButtonsInDialog(cur).length;
        if (termCount === 1) {
          best = cur;
          const txt = getDeepText(cur).toLowerCase();
          if (txt.includes(".ipynb") || txt.includes("ram") || txt.includes("内存") || txt.includes("gpu") || txt.includes("磁盘")) {
            return cur;
          }
        } else if (termCount > 1) {
          break;
        }
      }
      const nextParent = cur.parentNode;
      if (nextParent) {
        cur = nextParent;
      } else {
        const root = cur.getRootNode ? cur.getRootNode() : null;
        cur = root instanceof ShadowRoot ? root.host : null;
      }
    }
    return best || btn.parentElement || null;
  }

  function classifySessionRowForCleanup(rowText, targetHw, allowedTargets) {
    const raw = String(rowText || "").trim();
    const lower = raw.toLowerCase();
    const hwMatches = raw.match(/\b(H100|G4|A100|L4|T4|V6e-?1|V5e-?1|V2-?8|V6e|V5e|TPU|CPU)\b/gi) || [];
    const uniqueHws = [];
    for (const m of hwMatches) {
      const n = normalizeHwName(m);
      if (n && !uniqueHws.includes(n)) uniqueHws.push(n);
    }

    // NEVER terminate a session explicitly running an allowed target hardware (e.g. H100)
    const matchedAllowed = uniqueHws.find((h) => isHardwareAllowed(h, targetHw, allowedTargets));
    if (matchedAllowed) {
      return { safeToTerminate: false, reason: `target_${matchedAllowed}`, label: matchedAllowed };
    }

    // Extract notebook name if visible (e.g. Untitled4.ipynb)
    const nbMatch = raw.match(/([^\s/\\]+\.ipynb)/i);
    const nbName = nbMatch ? nbMatch[1] : "";
    const isScratchNotebook =
      /^(?:copy\s+of\s+)?(?:untitled|未命名|无标题|無標題)\d*\.ipynb$/i.test(nbName) ||
      /\b(?:untitled|未命名|无标题|無標題)\d*\.ipynb\b/i.test(raw);
    const docTitleBase = String(document.title || "")
      .replace(/\s*[-–—]\s*(?:Google\s+)?Colab.*$/i, "")
      .trim()
      .toLowerCase();
    const isCurrentTabSession =
      lower.includes("当前会话") ||
      lower.includes("目前的工作階段") ||
      lower.includes("current session") ||
      lower.includes("this session") ||
      Boolean(docTitleBase && nbName && nbName.toLowerCase() === docTitleBase);

    const downgradedHw = uniqueHws.find((h) => !isHardwareAllowed(h, targetHw, allowedTargets)) || "";
    const compactLabel = [nbName || (isCurrentTabSession ? "当前页" : "会话"), downgradedHw]
      .filter(Boolean)
      .join("/");

    // 1. Current sniping tab's own non-target session -> always safe to terminate
    if (isCurrentTabSession) {
      return { safeToTerminate: true, reason: downgradedHw ? "current_tab_downgraded" : "current_tab", label: compactLabel || "当前会话" };
    }
    // 2. Auto-created scratch notebook (Untitled*.ipynb) -> always safe to terminate
    if (isScratchNotebook) {
      return { safeToTerminate: true, reason: downgradedHw ? "scratch_downgraded" : "scratch_notebook", label: compactLabel || nbName };
    }
    // 3. Unnamed row showing a downgraded non-target GPU/CPU -> safe to terminate
    if (!nbName && downgradedHw) {
      return { safeToTerminate: true, reason: "unnamed_downgraded_hw", label: compactLabel || downgradedHw };
    }
    // 4. Different custom-named user notebook (e.g. train_lora.ipynb) -> preserve safely!
    return { safeToTerminate: false, reason: "protected_named_notebook", label: nbName || "用户会话" };
  }

  async function confirmTerminateSessionDialog(excludeDlg) {
    for (const dlg of getOpenDialogs()) {
      if (
        dlg === excludeDlg ||
        (excludeDlg && (isShadowAncestor(excludeDlg, dlg) || isShadowAncestor(dlg, excludeDlg)))
      ) {
        continue;
      }
      const txt = getDeepText(dlg).toLowerCase();
      if (
        txt.includes("captcha") ||
        txt.includes("sign in") ||
        txt.includes("登录") ||
        txt.includes("管理会话") ||
        txt.includes("活跃会话") ||
        txt.includes("活动会话") ||
        txt.includes("会话太多") ||
        txt.includes("manage sessions") ||
        txt.includes("active sessions") ||
        txt.includes("too many sessions") ||
        txt.includes("使用中的工作階段") ||
        txt.includes("工作階段過多")
      ) {
        continue;
      }
      if (
        txt.includes("terminate") ||
        txt.includes("终止") ||
        txt.includes("終止") ||
        txt.includes("are you sure") ||
        txt.includes("确定") ||
        txt.includes("確定")
      ) {
        const buttons = queryAllDeep(
          "button, md-filled-button, md-text-button, md-outlined-button, md-filled-tonal-button, mwc-button",
          dlg
        );
        for (const btn of buttons) {
          if (!isVisible(btn)) continue;
          const bt = getDeepText(btn).trim().toLowerCase();
          if (["ok", "yes", "terminate", "confirm", "确定", "確定", "是", "终止", "終止"].includes(bt)) {
            btn.click();
            await sleep(400);
            return true;
          }
        }
      }
    }
    return false;
  }

  async function closeManageSessionsDialog(dlg) {
    if (!dlg) return;
    const buttons = queryAllDeep(
      "button, md-text-button, md-filled-button, md-outlined-button, md-filled-tonal-button, md-icon-button, mwc-button",
      dlg
    );
    for (const btn of buttons) {
      if (!isVisible(btn)) continue;
      const meta = getControlMeta(btn);
      const t = meta.text.trim().toLowerCase();
      const lbl = meta.label.toLowerCase();
      if (
        ["close", "done", "ok", "cancel", "关闭", "關閉", "完成", "确定", "取消", "×", "x"].includes(t) ||
        lbl.includes("close") ||
        lbl.includes("关闭")
      ) {
        btn.click();
        await sleep(300);
        return;
      }
    }
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    await sleep(250);
  }

  async function autoCleanManageSessionsDialog(manageDlg, targetHw, allowedTargets) {
    const terminatedLabels = [];
    const skippedProtected = [];
    let foundAllowedTarget = "";
    const maxKills = 6;

    for (let step = 0; step < maxKills; step++) {
      const dlgNow = detectManageSessionsDialog() || manageDlg;
      if (!dlgNow || !isVisible(dlgNow)) break;
      const buttons = findTerminateButtonsInDialog(dlgNow);
      if (buttons.length === 0) break;

      let clickedThisPass = false;
      for (const btn of buttons) {
        const row = findSessionRowForButton(btn, dlgNow);
        const rowText = row ? `${getDeepText(row)} ${getDeepAttributesText(row)}` : "";
        const verdict = classifySessionRowForCleanup(rowText, targetHw, allowedTargets);
        if (verdict.reason.startsWith("target_")) {
          foundAllowedTarget = verdict.label;
          continue;
        }
        if (!verdict.safeToTerminate) {
          if (verdict.label && !skippedProtected.includes(verdict.label)) {
            skippedProtected.push(verdict.label);
          }
          continue;
        }
        btn.click();
        await sleep(350);
        await confirmTerminateSessionDialog(dlgNow);
        await sleep(550);
        terminatedLabels.push(verdict.label || "降级会话");
        clickedThisPass = true;
        break;
      }
      if (!clickedThisPass) break;
    }

    await closeManageSessionsDialog(detectManageSessionsDialog() || manageDlg);
    return {
      terminatedCount: terminatedLabels.length,
      terminatedLabels,
      skippedProtected,
      foundAllowedTarget,
    };
  }

  function canAdoptManageSessionsTarget(foundHw, backendHints) {
    if (!foundHw) return false;
    if (!backendHints || !backendHints.watching) return true;
    if (backendHints.hasNewGpu) return true;
    const normFound = normalizeHwName(foundHw);
    return (
      Array.isArray(backendHints.newHardwares) &&
      backendHints.newHardwares.some((h) => normalizeHwName(h) === normFound)
    );
  }

  async function handleTooManySessions(tooManyDlg, targetHw, allowedTargets, withPrev, backendHints) {
    const downgradeToast = detectDowngradeToast();
    const downgradedTo = downgradeToast ? downgradeToast.hardware : "";
    if (downgradeToast && downgradeToast.element) {
      dismissDowngradeToast(downgradeToast.element);
    }

    // 1. Try clicking "管理会话 / Manage sessions" to auto-terminate downgraded & Untitled scratch sessions!
    let autoCleanedSessions = 0;
    let terminatedLabels = [];
    let skippedProtected = [];
    let openedManage = false;

    const dlgButtons = queryAllDeep(
      "button, md-filled-button, md-text-button, md-outlined-button, md-filled-tonal-button, mwc-button",
      tooManyDlg.dialog
    );
    for (const btn of dlgButtons) {
      if (!isVisible(btn)) continue;
      const bt = getDeepText(btn).trim().toLowerCase();
      if (
        bt.includes("管理会话") ||
        bt.includes("管理工作階段") ||
        bt.includes("manage sessions") ||
        bt.includes("セッションを管理") ||
        bt.includes("세션 관리")
      ) {
        btn.click();
        openedManage = true;
        break;
      }
    }

    if (openedManage) {
      let manageDlg = null;
      const deadline = Date.now() + 4500;
      while (Date.now() < deadline) {
        await sleep(300);
        const found = detectManageSessionsDialog();
        if (found) {
          manageDlg = found;
          if (findTerminateButtonsInDialog(found).length > 0) {
            await sleep(250);
            break;
          }
        }
      }
      if (manageDlg) {
        const cleanRes = await autoCleanManageSessionsDialog(manageDlg, targetHw, allowedTargets);
        autoCleanedSessions = cleanRes.terminatedCount;
        terminatedLabels = cleanRes.terminatedLabels;
        skippedProtected = cleanRes.skippedProtected;
        if (cleanRes.foundAllowedTarget) {
          if (canAdoptManageSessionsTarget(cleanRes.foundAllowedTarget, backendHints)) {
            return withPrev({
              status: "connected",
              gpuHint: cleanRes.foundAllowedTarget,
              message: `在「管理会话」中检测到目标规格 ${cleanRes.foundAllowedTarget} 已在运行，通知后端接管`,
            });
          }
          if (!skippedProtected.includes(cleanRes.foundAllowedTarget)) {
            skippedProtected.push(cleanRes.foundAllowedTarget);
          }
        }
      }
    }

    // Dismiss "会话太多" via Cancel / 取消 if it is still open
    const stillTooMany = detectTooManySessionsDialog();
    if (stillTooMany) {
      dismissInformationalDialog(stillTooMany.dialog);
      await sleep(350);
    }

    // If THIS sniping tab itself is still attached to an unwanted downgraded runtime, disconnect & delete it
    let releasedCurrentTab = false;
    const connAfter = isRuntimeConnected();
    if (connAfter.connected && !findMatchedAllowedTarget(connAfter, targetHw, allowedTargets)) {
      const disc = await disconnectAndDeleteCurrentRuntime();
      releasedCurrentTab = Boolean(disc.disconnected);
    }

    const downNote = downgradedTo ? `（同时检测到降级为 ${downgradedTo}）` : "";
    let actionNote = "，已关闭弹窗并通知后端检查清理降级会话";
    if (autoCleanedSessions > 0) {
      const summary = terminatedLabels.slice(0, 3).join("、");
      actionNote = `，已在「管理会话」自动终止 ${autoCleanedSessions} 个降级/临时会话（${summary}）`;
    } else if (releasedCurrentTab) {
      actionNote = "，已自动断开当前页降级运行时并通知后端清理";
    } else if (skippedProtected.length > 0) {
      actionNote = `，检测到用户命名会话（${skippedProtected.slice(0, 2).join("、")}）已安全保留，通知后端检查降级实例`;
    }

    return withPrev({
      status: "too_many_sessions",
      outcome: "miss",
      downgradedTo,
      autoCleanedSessions,
      terminatedSummary: terminatedLabels.slice(0, 4).join(", "),
      releasedCurrentTab,
      backoffSec: autoCleanedSessions > 0 || releasedCurrentTab ? 20 : 35,
      message: `Colab 弹出「会话太多」${downNote}${actionNote}`,
    });
  }

  function resolveBackendHwHint(backendHints, targetHw, allowedTargets) {
    if (!backendHints || typeof backendHints !== "object") {
      return { hasInfo: false, matchedAllowed: "", downgradedHw: "", emptyOnBackend: false };
    }
    const watching = Boolean(backendHints.watching);
    const active = Array.isArray(backendHints.activeHardwares)
      ? backendHints.activeHardwares.map(normalizeHwName).filter(Boolean)
      : [];
    const newHws = Array.isArray(backendHints.newHardwares)
      ? backendHints.newHardwares.map(normalizeHwName).filter(Boolean)
      : [];
    const downgraded = Array.isArray(backendHints.downgradedHardwares)
      ? backendHints.downgradedHardwares.map(normalizeHwName).filter(Boolean)
      : [];
    const matchedAllowed = watching
      ? newHws.find((h) => isHardwareAllowed(h, targetHw, allowedTargets)) || ""
      : active.find((h) => isHardwareAllowed(h, targetHw, allowedTargets)) || "";
    const downgradedHw = watching
      ? downgraded[0] || ""
      : downgraded[0] ||
        (!matchedAllowed ? active.find((h) => !isHardwareAllowed(h, targetHw, allowedTargets)) || "" : "");
    const emptyOnBackend = Boolean(watching && Number(backendHints.activeCount) === 0 && active.length === 0);
    return {
      hasInfo: Boolean(watching || active.length > 0 || newHws.length > 0 || downgraded.length > 0),
      matchedAllowed,
      downgradedHw,
      emptyOnBackend,
    };
  }

  let _sniperAllocatedInTab = false;

  async function runAttempt(targetHw, highMem, allowedTargets, backendHints, options = {}) {
    // 1. Strict Human Safety Gate first (NEVER touch login/CAPTCHA)
    const gate = detectHumanGate();
    if (gate) return { status: "paused_human", ...gate };

    // 2. Check blocking "Too many sessions" / "会话太多" modal BEFORE isRuntimeConnected()
    //    (Colab keeps showing "正在连接" in the top-right behind this modal!)
    const tooManyFirst = detectTooManySessionsDialog();
    if (tooManyFirst) {
      return await handleTooManySessions(tooManyFirst, targetHw, allowedTargets, (x) => x, backendHints);
    }

    // 2b. If an open "管理会话 / Active sessions" dialog is already on screen, auto-clean and close it
    const existingManageDlg = detectManageSessionsDialog();
    if (existingManageDlg) {
      const cleanRes = await autoCleanManageSessionsDialog(existingManageDlg, targetHw, allowedTargets);
      if (cleanRes.foundAllowedTarget && canAdoptManageSessionsTarget(cleanRes.foundAllowedTarget, backendHints)) {
        return {
          status: "connected",
          gpuHint: cleanRes.foundAllowedTarget,
          message: `在「管理会话」中检测到目标规格 ${cleanRes.foundAllowedTarget} 已在运行，通知后端接管`,
        };
      }
      if (cleanRes.terminatedCount > 0) {
        return {
          status: "too_many_sessions",
          outcome: "miss",
          autoCleanedSessions: cleanRes.terminatedCount,
          terminatedSummary: cleanRes.terminatedLabels.slice(0, 4).join(", "),
          backoffSec: 20,
          message: `已在「管理会话」自动终止 ${cleanRes.terminatedCount} 个降级/临时会话（${cleanRes.terminatedLabels.slice(0, 3).join("、")}），即将重新抢卡`,
        };
      }
      if (cleanRes.foundAllowedTarget) {
        return {
          status: "too_many_sessions",
          outcome: "miss",
          autoCleanedSessions: 0,
          backoffSec: 35,
          message: `「管理会话」中已有基线目标会话 ${cleanRes.foundAllowedTarget}（已受保护跳过），暂不误判接管`,
        };
      }
    }

    // 3. Detect & dismiss any stale "Cannot connect to GPU backend" notice BEFORE conn.connecting,
    //    preserving the failure reason so background.js reports the previous round as a miss.
    let previousMiss = null;
    const staleErr = detectBackendErrorDialog();
    if (staleErr) {
      const isQuota =
        staleErr.text.includes("usage limit") || staleErr.text.includes("使用上限");
      const compactReason = staleErr.text.replace(/\s+/g, " ").trim().slice(0, 140);
      previousMiss = {
        detected: true,
        isQuota,
        reason: isQuota
          ? "触发网页端配额冷却提示"
          : compactReason || `网页端暂无 ${targetHw} 库存`,
      };
      dismissInformationalDialog(staleErr.dialog);
      await sleep(300);
    }

    const withPrev = (res) => {
      if (!previousMiss) return res;
      const out = { ...res, previousMiss };
      if (previousMiss.isQuota && !out.backoffSec) {
        out.backoffSec = 180;
      }
      return out;
    };

    // 4. Inspect current connection, downgrade toast, AND backend hardware hints
    const downgradeToast = detectDowngradeToast();
    const conn = isRuntimeConnected();
    const matchedHw = findMatchedAllowedTarget(conn, targetHw, allowedTargets);
    if (matchedHw) {
      if (downgradeToast && downgradeToast.element) {
        dismissDowngradeToast(downgradeToast.element);
      }
      return {
        status: "connected",
        gpuHint: matchedHw,
        message: `检测到 Colab 网页端已连上 ${matchedHw}`,
      };
    }

    const bh = resolveBackendHwHint(backendHints, targetHw, allowedTargets);

    // Detect silent downgrade from toast, toolbar tooltip/text, OR backend active hardware telemetry
    const opts = options && typeof options === "object" ? options : {};
    const allowPreexistingDelete = Boolean(
      opts.allowPreexistingDelete || opts.sniperOwnedTab || _sniperAllocatedInTab
    );
    const connHintNorm = normalizeHwName(conn.gpuHint || "");
    const toastHw = (downgradeToast && downgradeToast.hardware) || "";
    const effectiveToastHw =
      conn.connected && conn.isCpu && toastHw && isHardwareAllowed(toastHw, targetHw, allowedTargets)
        ? "CPU"
        : toastHw;
    const observedDowngradeHw =
      effectiveToastHw ||
      (conn.connected && conn.isCpu
        ? "CPU"
        : conn.connected && connHintNorm && !isGenericAccelHint(connHintNorm)
        ? connHintNorm
        : "") ||
      (conn.connected ? bh.downgradedHw : "");
    const hasDowngradeToast = Boolean(
      downgradeToast && (!observedDowngradeHw || !isHardwareAllowed(observedDowngradeHw, targetHw, allowedTargets))
    );
    const hasNonTargetConnected = Boolean(
      conn.connected &&
        observedDowngradeHw &&
        !isHardwareAllowed(observedDowngradeHw, targetHw, allowedTargets)
    );
    const isUnwantedDowngrade = Boolean(
      hasDowngradeToast || (hasNonTargetConnected && allowPreexistingDelete)
    );
    if (isUnwantedDowngrade) {
      return await handleUnwantedDowngrade(targetHw, observedDowngradeHw, downgradeToast, withPrev);
    }

    // P0-3 SAFETY GUARD: Never disconnect/delete a pre-existing user working tab (CPU/T4/L4) on first arrival
    // when neither an explicit downgrade toast nor sniper-owned/initiated allocation is present.
    if (hasNonTargetConnected && !allowPreexistingDelete) {
      return withPrev({
        status: "foreign_busy_tab",
        hardware: observedDowngradeHw,
        message: `检测到当前标签页正在运行 ${observedDowngradeHw}（非抢卡专用页，已保护未断开），请改用专用抢卡标签页`,
      });
    }

    // CRITICAL ANTI-MISCLICK GUARD:
    // If the tab is ALREADY connected to a generic "GPU" / "TPU" meter (without visible model text after toast faded),
    // NEVER fall through to openChangeRuntimeDialog() and click wildly on top of a live runtime!
    if (conn.connected) {
      if (bh.matchedAllowed) {
        return withPrev({
          status: "connected",
          gpuHint: bh.matchedAllowed,
          message: `后端已核验网页端连上目标规格 ${bh.matchedAllowed}`,
        });
      }
      if (bh.emptyOnBackend && allowPreexistingDelete) {
        // Backend already released the downgraded GPU via API, leaving stale connected meters on this tab -> disconnect cleanly
        return await handleUnwantedDowngrade(targetHw, "已释放降级卡", downgradeToast, withPrev);
      }
      return withPrev({
        status: "waiting",
        message: `网页端已连上 ${connHintNorm || "GPU"}（型号核验中），等待 ColabHub 后端确认是否为 ${targetHw}（跳过盲点重选）`,
      });
    }

    if (conn.connecting) {
      return withPrev({ status: "waiting", message: "Colab 网页端正在分配/连接中，等待结果" });
    }

    // 5. Open Change Runtime Type dialog & select target hardware (ONLY when cleanly disconnected!)
    let dlg = findActiveRuntimeDialog();
    if (!dlg) {
      const opened = await openChangeRuntimeDialog();
      dlg = opened ? findActiveRuntimeDialog() : null;
    }
    if (!dlg) {
      return withPrev({
        status: "retry",
        message: "未能打开「更改运行时类型」弹窗（请确认 Colab 笔记本已加载完成），跳过盲点连接",
      });
    }
    const sel = await selectHardwareInDialog(dlg, targetHw, highMem);
    if (!sel.ok) {
      dismissInformationalDialog(dlg);
      if (sel.unavailable) {
        return withPrev({ status: "unavailable", outcome: "miss", message: sel.reason });
      }
      return withPrev({ status: "retry", message: sel.reason });
    }
    _sniperAllocatedInTab = true;

    // 6. Re-check Human Gate and Too Many Sessions before clicking Connect
    const gate2 = detectHumanGate();
    if (gate2) return withPrev({ status: "paused_human", ...gate2 });
    const tooManyMid = detectTooManySessionsDialog();
    if (tooManyMid) {
      return await handleTooManySessions(tooManyMid, targetHw, allowedTargets, withPrev, backendHints);
    }

    // Saving a new runtime type may already trigger auto-connect; click Connect only if not already connecting/connected
    const midConn = isRuntimeConnected();
    if (!midConn.connecting && !midConn.connected) {
      const clicked = await triggerConnectButton();
      if (!clicked && !isRuntimeConnected().connecting) {
        return withPrev({ status: "retry", message: "未找到 Connect 按钮（可能正在连接或页面未完全加载）" });
      }
    }

    // 7. Wait briefly to catch instant connection, silent downgrade, too many sessions, backend error, or human challenge
    await sleep(3500);

    const gate3 = detectHumanGate();
    if (gate3) return withPrev({ status: "paused_human", ...gate3 });

    const tooManyAfter = detectTooManySessionsDialog();
    if (tooManyAfter) {
      return await handleTooManySessions(tooManyAfter, targetHw, allowedTargets, withPrev, backendHints);
    }

    const afterToast = detectDowngradeToast();
    const afterConn = isRuntimeConnected();
    const afterMatched = findMatchedAllowedTarget(afterConn, targetHw, allowedTargets);
    if (afterMatched) {
      if (afterToast && afterToast.element) dismissDowngradeToast(afterToast.element);
      return withPrev({
        status: "connected",
        gpuHint: afterMatched,
        message: `已成功连上 ${afterMatched}`,
      });
    }

    const afterHintNorm = normalizeHwName(afterConn.gpuHint || "");
    const afterToastHw = (afterToast && afterToast.hardware) || "";
    const effectiveAfterToastHw =
      afterConn.connected &&
      afterConn.isCpu &&
      afterToastHw &&
      isHardwareAllowed(afterToastHw, targetHw, allowedTargets)
        ? "CPU"
        : afterToastHw;
    const afterDownHw =
      effectiveAfterToastHw ||
      (afterConn.connected && afterConn.isCpu
        ? "CPU"
        : afterConn.connected && afterHintNorm && !isGenericAccelHint(afterHintNorm)
        ? afterHintNorm
        : "");
    if (
      (afterToast && (!afterDownHw || !isHardwareAllowed(afterDownHw, targetHw, allowedTargets))) ||
      (afterConn.connected && afterDownHw && !isHardwareAllowed(afterDownHw, targetHw, allowedTargets))
    ) {
      return await handleUnwantedDowngrade(targetHw, afterDownHw, afterToast, withPrev);
    }

    if (
      afterConn.connected &&
      !afterConn.isCpu &&
      (!afterHintNorm || isGenericAccelHint(afterHintNorm))
    ) {
      return withPrev({
        status: "waiting",
        message: `网页端已连上 ${afterHintNorm || "GPU"}（型号待确认），等待 ColabHub 后端核验是否为 ${targetHw}`,
      });
    }

    const errDlg = detectBackendErrorDialog();
    if (errDlg) {
      const isQuota =
        errDlg.text.includes("usage limit") || errDlg.text.includes("使用上限");
      dismissInformationalDialog(errDlg.dialog);
      return withPrev({
        status: "unavailable",
        outcome: "miss",
        backoffSec: isQuota ? 180 : 45,
        message: isQuota
          ? "触发网页端配额冷却提示，自动延长退避等待"
          : `网页端暂无 ${targetHw} 库存，下轮顺位重试`,
      });
    }

    return withPrev({
      status: "attempting",
      message: `已向 Colab Web 发起 ${targetHw} 连接请求，等待分配结果`,
    });
  }

  function probePageState(attempt = 0) {
    const conn = isRuntimeConnected();
    const txt = getConnectWidgetText().toLowerCase();
    const pageHidden = document.visibilityState === "hidden";
    // Plain "Connect" / "连接" on a brand-new unconnected tab must NOT be treated as a false disconnect.
    const explicitDisconnect =
      txt.includes("reconnect") ||
      txt.includes("重新连接") ||
      txt.includes("重新連線") ||
      txt.includes("disconnected") ||
      txt.includes("已断开") ||
      txt.includes("已中斷") ||
      txt.includes("runtime disconnected");
    const looksDisconnected =
      !conn.connected &&
      !conn.connecting &&
      (explicitDisconnect || (pageHidden && Number(attempt) > 0));
    return {
      connected: conn.connected,
      connecting: Boolean(conn.connecting),
      isCpu: Boolean(conn.isCpu),
      gpuHint: conn.gpuHint || "",
      pageHidden,
      explicitDisconnect,
      looksDisconnected,
    };
  }

  // Passive Colab Web machine usage monitor (read-only DOM observer, zero clicks).
  // Reports connect/disconnect transitions to background.js -> /api/usage-event so even
  // short (<45s) web-only sessions are captured with exact start/end timestamps.
  let _lastPassiveConnected = false;
  let _lastPassiveHw = "";

  function _readNotebookTitle() {
    try {
      const t = String(document.title || "")
        .replace(/\s*[-–—]\s*Colab\s*$/i, "")
        .replace(/\s*[-–—]\s*Google\s+Colab\s*$/i, "")
        .trim();
      return t.slice(0, 80);
    } catch {
      return "";
    }
  }

  function _emitPassiveUsageEvent(event, hardware, isCpu, extra = null) {
    try {
      const payload = {
        type: "COLABHUB_USAGE_EVENT",
        event,
        hardware: hardware || (isCpu ? "CPU" : "GPU"),
        is_cpu: Boolean(isCpu),
        title: _readNotebookTitle(),
        tab_url: String(location.href || ""),
        ts: Date.now(),
        ...(extra && typeof extra === "object" ? extra : {}),
      };
      chrome.runtime.sendMessage(payload, () => {
        void chrome.runtime.lastError;
      });
    } catch {}
  }

  function _pollPassiveUsageState() {
    try {
      const conn = isRuntimeConnected();
      const connected = Boolean(conn.connected);
      const hw = connected
        ? conn.isCpu
          ? "CPU"
          : String(conn.gpuHint || "").trim().toUpperCase() || "GPU"
        : "";
      if (connected && !_lastPassiveConnected) {
        _lastPassiveConnected = true;
        _lastPassiveHw = hw;
        _emitPassiveUsageEvent("connected", hw, conn.isCpu);
      } else if (!connected && _lastPassiveConnected) {
        const prevHw = _lastPassiveHw;
        _lastPassiveConnected = false;
        _lastPassiveHw = "";
        _emitPassiveUsageEvent("disconnected", prevHw, prevHw === "CPU");
      } else if (connected && _lastPassiveConnected && hw && _lastPassiveHw && hw !== _lastPassiveHw) {
        // Hardware changed in-place (e.g. generic GPU/TPU label resolved to H100/L4/A100, or runtime switched)
        if (_lastPassiveHw === "GPU" || _lastPassiveHw === "TPU") {
          _lastPassiveHw = hw;
          if (hw !== "GPU" && hw !== "TPU") {
            _emitPassiveUsageEvent("hardware_update", hw, conn.isCpu);
          }
        } else {
          const prevHw = _lastPassiveHw;
          _lastPassiveHw = hw;
          _emitPassiveUsageEvent("disconnected", prevHw, prevHw === "CPU");
          _emitPassiveUsageEvent("connected", hw, conn.isCpu);
        }
      }
    } catch {}
  }

  if (
    typeof window !== "undefined" &&
    typeof window.setInterval === "function" &&
    typeof window.setTimeout === "function" &&
    !window.__colabhubPassiveUsageTimer
  ) {
    window.__colabhubPassiveUsageTimer = window.setInterval(_pollPassiveUsageState, 5000);
    window.setTimeout(_pollPassiveUsageState, 2000);
    if (typeof window.addEventListener === "function") {
      window.addEventListener("pagehide", () => {
        if (_lastPassiveConnected) {
          const prevHw = _lastPassiveHw;
          _lastPassiveConnected = false;
          _lastPassiveHw = "";
          _emitPassiveUsageEvent("tab_closed", prevHw, prevHw === "CPU", {
            reason: "pagehide_reload",
          });
        }
      });
    }
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg && msg.type === "COLABHUB_PROBE_STATE") {
      try {
        sendResponse({ ok: true, ...probePageState(msg.attempt || 0) });
      } catch (err) {
        sendResponse({ ok: false, error: err?.message || String(err) });
      }
      return false;
    }
    if (msg && msg.type === "COLABHUB_RUN_ATTEMPT") {
      runAttempt(msg.target, Boolean(msg.highMem), msg.allowedTargets, msg.backendHints, {
        sniperOwnedTab: Boolean(msg.sniperOwnedTab),
        allowPreexistingDelete: Boolean(msg.allowPreexistingDelete),
      })
        .then((res) => sendResponse(res))
        .catch((err) => sendResponse({ status: "error", message: err?.message || String(err) }));
      return true;
    }
    return false;
  });
})();
