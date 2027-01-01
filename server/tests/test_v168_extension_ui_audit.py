"""Regression tests for v1.6.8 Chrome extension & Frontend MCP App UI audit fixes.

Covers:
  - P0-9:  content.js reuse open runtime dialog & handle disabled Save button on Round 2+
  - P0-10: content.js resolveBackendHwHint strictly uses newHardwares/downgradedHardwares while watching
  - P0-11: content.js confirmTerminateSessionDialog shadow-ancestor & Manage Sessions exclusions
  - P1-17a: content.js V2-8 TPU regex/normalization & generic "TPU" wait-for-backend parity with "GPU"
  - P1-17b: content.js handleTooManySessions & Step 2b baseline-target protection via backendHints
  - P1-17c: background.js autoOpenedTabId login-redirect guard (immediate paused_human, no infinite tab loop)
  - P1-17d: background.js runIdleHeartbeat tickInFlight/adopting/connectedAt guards & fresh re-read
  - P2-9a: content.js dismissInformationalDialog visibility check + Traditional Chinese buttons
  - P2-10c: extension/README.md one-click /pair workflow documentation
  - P1-18:  ui/src/app.ts resolveDashboardLeaseAuth on all 6 lease-enforced dashboard calls
  - P1-19a: ui/src/app.ts pollConsoleJob render guards & single render on sc.finished
  - P1-19b: ui/src/app.ts handlePollDetachedJob merges updated fields into detached_jobs & console.ts
  - P2-9b:  ui/src/app.ts pollSniperStatus modal guards & .sniper-log-box scrollTop preservation
  - P2-9d:  ui/src/app.ts & ui/src/views/sniper.ts stale account/drive draft clearing & live validation
  - P2-9e:  ui/src/views/sniper.ts & ui/src/styles.css var(--warn)/var(--ok) theme-adaptive contrast
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

SERVER_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SERVER_DIR.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import gpu_leases
import settings


def _run_node(script: str) -> dict:
    proc = subprocess.run(
        ["node", "-e", script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"Node script failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    assert lines, "Node script produced no output"
    return json.loads(lines[-1])


def test_extension_js_syntax_check():
    """Verify node --check passes on extension/content.js and extension/background.js."""
    for rel in ("extension/content.js", "extension/background.js"):
        proc = subprocess.run(
            ["node", "--check", str(REPO_ROOT / rel)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, f"node --check failed for {rel}: {proc.stderr}"


def test_content_js_p0_10_resolve_backend_hw_hint_and_p1_17a_tpu():
    """Behavioral Node.js test for P0-10 (resolveBackendHwHint) and P1-17a (V2-8 & generic TPU)."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
let src = fs.readFileSync("extension/content.js", "utf8");
// Expose internal helpers at end of IIFE before closing `})();`
src = src.replace(
  /\n\}\)\(\);\s*$/,
  `\nwindow.__test = {
    normalizeHwName,
    resolveBackendHwHint,
    matchesSingleTarget,
    findMatchedAllowedTarget,
    isHardwareAllowed,
    classifySessionRowForCleanup,
    canAdoptManageSessionsTarget,
    SPECIFIC_ACCEL_TARGETS,
  };\n})();\n`
);

const sandbox = {
  console,
  setTimeout,
  clearTimeout,
  RegExp,
  Set,
  Array,
  Object,
  String,
  Number,
  Boolean,
  Date,
  Promise,
  Node: { TEXT_NODE: 3, ELEMENT_NODE: 1 },
  ShadowRoot: class ShadowRoot {},
  KeyboardEvent: class KeyboardEvent { constructor(t, o) { this.type = t; Object.assign(this, o); } },
  MouseEvent: class MouseEvent { constructor(t, o) { this.type = t; Object.assign(this, o); } },
  CSS: { escape: (s) => String(s) },
  location: { hostname: "colab.research.google.com" },
  document: { title: "Untitled0.ipynb - Colab", querySelector: () => null, querySelectorAll: () => [], dispatchEvent: () => {} },
  chrome: { runtime: { onMessage: { addListener: () => {} } } },
};
sandbox.window = sandbox;
sandbox.window.getComputedStyle = () => ({ display: "block", visibility: "visible", opacity: "1" });
vm.runInNewContext(src, sandbox);
const T = sandbox.__test;

// P0-10: watching=true must strictly use newHardwares & downgradedHardwares (ignore baseline activeHardwares)
const baseOnlyMatched = T.resolveBackendHwHint(
  { watching: true, activeCount: 1, activeHardwares: ["A100"], newHardwares: [], downgradedHardwares: [] },
  "A100",
  ["A100"]
);
const baseOnlyDowngraded = T.resolveBackendHwHint(
  { watching: true, activeCount: 1, activeHardwares: ["T4"], newHardwares: [], downgradedHardwares: [] },
  "H100",
  ["H100"]
);
const newMatch = T.resolveBackendHwHint(
  { watching: true, activeCount: 2, activeHardwares: ["T4", "H100"], newHardwares: ["H100"], downgradedHardwares: [] },
  "H100",
  ["H100"]
);
const newDowngrade = T.resolveBackendHwHint(
  { watching: true, activeCount: 2, activeHardwares: ["A100", "L4"], newHardwares: [], downgradedHardwares: ["L4"] },
  "H100",
  ["H100", "A100"]
);
const notWatchingFallback = T.resolveBackendHwHint(
  { watching: false, activeCount: 1, activeHardwares: ["A100"], newHardwares: [], downgradedHardwares: [] },
  "A100",
  ["A100"]
);
const notWatchingDown = T.resolveBackendHwHint(
  { watching: false, activeCount: 1, activeHardwares: ["T4"], newHardwares: [], downgradedHardwares: [] },
  "H100",
  ["H100"]
);

// P1-17a: V2-8 normalization, SPECIFIC_ACCEL_TARGETS, generic TPU matching, cleanup row protection
const normV28 = [T.normalizeHwName("v28"), T.normalizeHwName("V2-8"), T.normalizeHwName("v2-8")];
const hasV28Specific = T.SPECIFIC_ACCEL_TARGETS.has("V2-8");
const genericTpuMatchesV6e = T.matchesSingleTarget("TPU", false, "V6E1");
const genericTpuMatchesV28 = T.matchesSingleTarget("TPU", false, "V2-8");
const v28MatchesV28 = T.matchesSingleTarget("V2-8", false, "V2-8");
const rowProtectV28 = T.classifySessionRowForCleanup("train.ipynb V2-8 TPU RAM 12GB", "V2-8", ["V2-8"]);

// P1-17b: canAdoptManageSessionsTarget
const adoptBaselineBlocked = T.canAdoptManageSessionsTarget("H100", {
  watching: true,
  hasNewGpu: false,
  newHardwares: [],
});
const adoptNewAllowed = T.canAdoptManageSessionsTarget("H100", {
  watching: true,
  hasNewGpu: false,
  newHardwares: ["H100"],
});
const adoptHasNewGpu = T.canAdoptManageSessionsTarget("H100", {
  watching: true,
  hasNewGpu: true,
  newHardwares: [],
});
const adoptNotWatching = T.canAdoptManageSessionsTarget("H100", {
  watching: false,
  hasNewGpu: false,
  newHardwares: [],
});

console.log(JSON.stringify({
  baseOnlyMatched,
  baseOnlyDowngraded,
  newMatch,
  newDowngrade,
  notWatchingFallback,
  notWatchingDown,
  normV28,
  hasV28Specific,
  genericTpuMatchesV6e,
  genericTpuMatchesV28,
  v28MatchesV28,
  rowProtectV28,
  adoptBaselineBlocked,
  adoptNewAllowed,
  adoptHasNewGpu,
  adoptNotWatching,
}));
"""
    res = _run_node(script)

    # P0-10 assertions
    assert res["baseOnlyMatched"]["matchedAllowed"] == ""
    assert res["baseOnlyMatched"]["downgradedHw"] == ""
    assert res["baseOnlyDowngraded"]["matchedAllowed"] == ""
    assert res["baseOnlyDowngraded"]["downgradedHw"] == ""
    assert res["newMatch"]["matchedAllowed"] == "H100"
    assert res["newMatch"]["downgradedHw"] == ""
    assert res["newDowngrade"]["matchedAllowed"] == ""
    assert res["newDowngrade"]["downgradedHw"] == "L4"
    assert res["notWatchingFallback"]["matchedAllowed"] == "A100"
    assert res["notWatchingDown"]["downgradedHw"] == "T4"

    # P1-17a assertions
    assert res["normV28"] == ["V2-8", "V2-8", "V2-8"]
    assert res["hasV28Specific"] is True
    assert res["genericTpuMatchesV6e"] is False
    assert res["genericTpuMatchesV28"] is False
    assert res["v28MatchesV28"] is True
    assert res["rowProtectV28"]["safeToTerminate"] is False
    assert res["rowProtectV28"]["reason"] == "target_V2-8"

    # P1-17b assertions
    assert res["adoptBaselineBlocked"] is False
    assert res["adoptNewAllowed"] is True
    assert res["adoptHasNewGpu"] is True
    assert res["adoptNotWatching"] is True


def test_content_js_p0_9_p0_11_p1_17a_p2_9a_dom_behaviors():
    """Behavioral Node.js test with lightweight Shadow DOM mock for P0-9, P0-11, P1-17a generic TPU, and P2-9a."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
let src = fs.readFileSync("extension/content.js", "utf8");
// Speed up sleeps in deterministic unit test
src = src.replace("const sleep = (ms) => new Promise((r) => setTimeout(r, ms));", "const sleep = () => Promise.resolve();");
src = src.replace(
  /\n\}\)\(\);\s*$/,
  `\nwindow.__test = {
    dismissInformationalDialog,
    selectHardwareInDialog,
    confirmTerminateSessionDialog,
    runAttempt,
  };\n})();\n`
);

class FakeShadowRoot {
  constructor(host) {
    this.host = host;
    this.childNodes = [];
  }
  appendChild(el) {
    el.parentNode = this;
    el._rootNode = this;
    this.childNodes.push(el);
    return el;
  }
  querySelectorAll(sel) { return matchSelectorDeep(this, sel); }
  querySelector(sel) { return matchSelectorDeep(this, sel)[0] || null; }
}

class FakeElement {
  constructor(tag, opts = {}) {
    this.nodeType = 1;
    this.tagName = tag.toUpperCase();
    this.id = opts.id || "";
    this.className = opts.className || "";
    this.attrs = { ...(opts.attrs || {}) };
    this.disabled = Boolean(opts.disabled);
    this.checked = Boolean(opts.checked);
    this.value = opts.value || "";
    this.visible = opts.visible !== false;
    this.childNodes = [];
    this.parentNode = null;
    this.parentElement = null;
    this.shadowRoot = null;
    this._onClick = opts.onClick || null;
    this.clicked = 0;
    if (opts.text) {
      this.childNodes.push({ nodeType: 3, nodeValue: opts.text, parentNode: this });
    }
  }
  attachShadow() {
    this.shadowRoot = new FakeShadowRoot(this);
    return this.shadowRoot;
  }
  appendChild(el) {
    el.parentNode = this;
    if (el.nodeType === 1) el.parentElement = this;
    this.childNodes.push(el);
    return el;
  }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  hasAttribute(k) { return k in this.attrs; }
  getBoundingClientRect() { return this.visible ? { left: 10, top: 10, width: 100, height: 30 } : { left: 0, top: 0, width: 0, height: 0 }; }
  getRootNode() {
    let cur = this;
    while (cur.parentNode) cur = cur.parentNode;
    return cur;
  }
  closest() { return null; }
  click() {
    this.clicked += 1;
    if (this._onClick) this._onClick(this);
  }
  dispatchEvent() {}
  querySelectorAll(sel) { return matchSelectorDeep(this, sel); }
  querySelector(sel) { return matchSelectorDeep(this, sel)[0] || null; }
}

function matchesSingle(el, part) {
  if (!el || el.nodeType !== 1) return false;
  part = part.trim();
  if (part === "*") return true;
  const tag = el.tagName.toLowerCase();
  if (part === 'mwc-dialog[open]') return tag === "mwc-dialog" && el.hasAttribute("open");
  if (part === 'md-dialog[open]') return tag === "md-dialog" && el.hasAttribute("open");
  if (part === 'dialog[open]') return tag === "dialog" && el.hasAttribute("open");
  if (part === '[role="dialog"]' || part === "[role='dialog']") return el.getAttribute("role") === "dialog";
  if (part === '[role="alertdialog"]') return el.getAttribute("role") === "alertdialog";
  if (part === 'input[type="radio"]') return tag === "input" && el.getAttribute("type") === "radio";
  if (part === '[role="radio"]') return el.getAttribute("role") === "radio";
  if (part === 'colab-toolbar-button#connect') return tag === "colab-toolbar-button" && el.id === "connect";
  if (part.startsWith("#")) return el.id === part.slice(1);
  if (part.startsWith(".")) return String(el.className || "").split(/\s+/).includes(part.slice(1));
  if (/^[a-z0-9-]+$/.test(part)) return tag === part;
  return false;
}

function matchSelectorDeep(root, sel) {
  const parts = sel.split(",").map((s) => s.trim());
  const out = [];
  const walk = (node) => {
    for (const c of node.childNodes || []) {
      if (c.nodeType === 1) {
        if (parts.some((p) => matchesSingle(c, p))) out.push(c);
        walk(c);
      }
    }
  };
  walk(root);
  return out;
}

let docRoot = new FakeElement("body");
let escapeCount = 0;
let connectWidget = null;
const sandbox = {
  console,
  setTimeout,
  clearTimeout,
  RegExp,
  Set,
  Array,
  Object,
  String,
  Number,
  Boolean,
  Date,
  Promise,
  Node: { TEXT_NODE: 3, ELEMENT_NODE: 1 },
  ShadowRoot: FakeShadowRoot,
  KeyboardEvent: class KeyboardEvent { constructor(t, o) { this.type = t; Object.assign(this, o); } },
  MouseEvent: class MouseEvent { constructor(t, o) { this.type = t; Object.assign(this, o); } },
  CSS: { escape: (s) => String(s) },
  location: { hostname: "colab.research.google.com" },
  document: {
    title: "Untitled0.ipynb - Colab",
    visibilityState: "visible",
    get childNodes() { return docRoot.childNodes; },
    querySelector: (sel) => {
      if (sel.includes("colab-connect-button")) return connectWidget;
      return docRoot.querySelector(sel);
    },
    querySelectorAll: (sel) => docRoot.querySelectorAll(sel),
    dispatchEvent: (ev) => {
      if (ev && ev.key === "Escape") {
        escapeCount += 1;
        // Close open dialogs on Escape
        for (const c of docRoot.childNodes) {
          if (c.attrs && "open" in c.attrs) delete c.attrs.open;
        }
      }
    },
  },
  chrome: { runtime: { onMessage: { addListener: () => {} } } },
};
sandbox.window = sandbox;
sandbox.window.getComputedStyle = (el) => ({
  display: el.visible === false ? "none" : "block",
  visibility: el.visible === false ? "hidden" : "visible",
  opacity: el.visible === false ? "0" : "1",
});
vm.runInNewContext(src, sandbox);
const T = sandbox.__test;

(async () => {
  // 1. P2-9a: dismissInformationalDialog skips hidden button and clicks visible Traditional Chinese "確定"
  const infoDlg = new FakeElement("mwc-dialog", { attrs: { open: "" }, text: "Info" });
  const hiddenOk = new FakeElement("button", { text: "OK", visible: false });
  const visibleTwOk = new FakeElement("button", { text: "確定", visible: true });
  infoDlg.appendChild(hiddenOk);
  infoDlg.appendChild(visibleTwOk);
  const dismissedTw = T.dismissInformationalDialog(infoDlg);

  // 2. P0-11: confirmTerminateSessionDialog skips shadow descendant of excludeDlg AND any Manage Sessions dialog
  docRoot = new FakeElement("body");
  const manageHost = new FakeElement("mwc-dialog", { attrs: { open: "" }, text: "管理会话 活跃会话" });
  const manageShadow = manageHost.attachShadow();
  const manageInnerDlg = new FakeElement("dialog", { attrs: { open: "" }, text: "管理会话 活跃会话" });
  const protectedRowTermBtn = new FakeElement("button", { text: "终止" });
  manageInnerDlg.appendChild(protectedRowTermBtn);
  manageShadow.appendChild(manageInnerDlg);
  docRoot.appendChild(manageHost);

  const misclickedInner = await T.confirmTerminateSessionDialog(manageHost);
  const misclickedUnrelatedExclude = await T.confirmTerminateSessionDialog(null);

  // Now add a real separate confirmation dialog -> should be clicked!
  const confirmDlg = new FakeElement("md-dialog", { attrs: { open: "" }, text: "Are you sure you want to terminate this session?" });
  const confirmBtn = new FakeElement("button", { text: "Terminate" });
  confirmDlg.appendChild(confirmBtn);
  docRoot.appendChild(confirmDlg);
  const confirmedReal = await T.confirmTerminateSessionDialog(manageHost);

  // 3. P0-9: Round 2+ disabled Save button (shadow inner button disabled) closes dialog via Cancel & returns { ok: true, unchanged: true }
  docRoot = new FakeElement("body");
  const rtDlg = new FakeElement("md-dialog", { attrs: { open: "" }, text: "Change runtime type Hardware accelerator" });
  const a100Radio = new FakeElement("md-radio", { value: "GPU,A100", checked: true, attrs: { "aria-label": "A100 GPU" } });
  const saveHost = new FakeElement("md-filled-button", { text: "Save" });
  const saveShadow = saveHost.attachShadow();
  const saveInner = new FakeElement("button", { disabled: true, text: "Save" });
  saveShadow.appendChild(saveInner);
  const cancelBtn = new FakeElement("md-text-button", {
    text: "Cancel",
    onClick: () => { delete rtDlg.attrs.open; },
  });
  rtDlg.appendChild(a100Radio);
  rtDlg.appendChild(saveHost);
  rtDlg.appendChild(cancelBtn);
  docRoot.appendChild(rtDlg);

  const selRes = await T.selectHardwareInDialog(rtDlg, "A100", false);
  const dialogStillOpen = "open" in rtDlg.attrs;

  // 3b. P0-9: Already-open runtime dialog is reused directly by runAttempt() without needing runtime menu, and enabled Save escapes lingering dialog
  docRoot = new FakeElement("body");
  escapeCount = 0;
  let connectClicks = 0;
  connectWidget = new FakeElement("colab-connect-button", { text: "Connect" });
  const connectBtn = new FakeElement("colab-toolbar-button", {
    id: "connect",
    text: "Connect",
    onClick: () => { connectClicks += 1; },
  });
  connectWidget.appendChild(connectBtn);
  const lingeringDlg = new FakeElement("md-dialog", { attrs: { open: "" }, text: "Change runtime type Hardware accelerator" });
  const v28Radio = new FakeElement("md-radio", { value: "TPU,V2-8", checked: false, attrs: { "aria-label": "v2-8 TPU" } });
  const enabledSave = new FakeElement("md-filled-button", { text: "Save" }); // Intentionally leaves dlg open to test Escape cleanup!
  lingeringDlg.appendChild(v28Radio);
  lingeringDlg.appendChild(enabledSave);
  docRoot.appendChild(lingeringDlg);
  const reuseRunRes = await T.runAttempt("V2-8", false, ["V2-8"], null);
  const lingeringClosedByEsc = !("open" in lingeringDlg.attrs) && escapeCount >= 1;

  // 3c. P1-17b: Step 2b existing Manage Sessions dialog with baseline H100 returns too_many_sessions (NOT connected) when watching & not in newHardwares
  docRoot = new FakeElement("body");
  connectWidget = new FakeElement("colab-connect-button", { text: "Connect" });
  const openManageDlg = new FakeElement("mwc-dialog", { attrs: { open: "" }, text: "活跃会话 管理会话" });
  const rowEl = new FakeElement("div", { className: "session-row", text: "train.ipynb H100 RAM 40GB" });
  const rowTermBtn = new FakeElement("button", { text: "终止" });
  rowEl.appendChild(rowTermBtn);
  const closeManageBtn = new FakeElement("button", {
    text: "关闭",
    onClick: () => { delete openManageDlg.attrs.open; },
  });
  openManageDlg.appendChild(rowEl);
  openManageDlg.appendChild(closeManageBtn);
  docRoot.appendChild(openManageDlg);
  const step2bBaselineRes = await T.runAttempt("H100", false, ["H100"], {
    watching: true,
    hasNewGpu: false,
    activeHardwares: ["H100"],
    newHardwares: [],
    downgradedHardwares: [],
  });

  // 4. P1-17a: Generic "TPU" connected toolbar waits for backend verification (does NOT disconnect as downgrade!)
  docRoot = new FakeElement("body");
  connectWidget = new FakeElement("colab-connect-button", { text: "RAM 12 GB Disk 50 GB TPU" });
  const tpuWaitRes = await T.runAttempt("V6E1", false, ["V6E1"], {
    watching: true,
    activeCount: 1,
    activeHardwares: [],
    newHardwares: [],
    downgradedHardwares: [],
  });
  const tpuConfirmedRes = await T.runAttempt("V6E1", false, ["V6E1"], {
    watching: true,
    activeCount: 1,
    activeHardwares: ["V6E1"],
    newHardwares: ["V6E1"],
    downgradedHardwares: [],
  });

  console.log(JSON.stringify({
    dismissedTw,
    hiddenOkClicks: hiddenOk.clicked,
    visibleTwOkClicks: visibleTwOk.clicked,
    misclickedInner,
    misclickedUnrelatedExclude,
    protectedTermClicks: protectedRowTermBtn.clicked,
    confirmedReal,
    confirmBtnClicks: confirmBtn.clicked,
    selRes,
    saveHostClicks: saveHost.clicked,
    cancelBtnClicks: cancelBtn.clicked,
    dialogStillOpen,
    reuseRunStatus: reuseRunRes.status,
    enabledSaveClicks: enabledSave.clicked,
    connectClicks,
    lingeringClosedByEsc,
    step2bBaselineStatus: step2bBaselineRes.status,
    tpuWaitRes,
    tpuConfirmedRes,
  }));
})();
"""
    res = _run_node(script)

    # P2-9a
    assert res["dismissedTw"] is True
    assert res["hiddenOkClicks"] == 0
    assert res["visibleTwOkClicks"] == 1

    # P0-11
    assert res["misclickedInner"] is False
    assert res["misclickedUnrelatedExclude"] is False
    assert res["protectedTermClicks"] == 0
    assert res["confirmedReal"] is True
    assert res["confirmBtnClicks"] == 1

    # P0-9
    assert res["selRes"] == {"ok": True, "unchanged": True}
    assert res["saveHostClicks"] == 0
    assert res["cancelBtnClicks"] == 1
    assert res["dialogStillOpen"] is False
    assert res["reuseRunStatus"] == "attempting"
    assert res["enabledSaveClicks"] == 1
    assert res["connectClicks"] == 1
    assert res["lingeringClosedByEsc"] is True

    # P1-17b Step 2b baseline protection
    assert res["step2bBaselineStatus"] == "too_many_sessions"

    # P1-17a generic TPU
    assert res["tpuWaitRes"]["status"] == "waiting"
    assert res["tpuConfirmedRes"]["status"] == "connected"
    assert res["tpuConfirmedRes"]["gpuHint"] == "V6E1"


def test_background_js_p1_17c_login_redirect_and_p1_17d_heartbeat_guards():
    """Behavioral Node.js test for P1-17c (autoOpenedTabId login redirect) and P1-17d (runIdleHeartbeat guards)."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
let src = fs.readFileSync("extension/background.js", "utf8");
// Eliminate wait sleeps inside waitForTabComplete so test runs instantaneously
src = src.replace(/new Promise\(\(r\) => setTimeout\(r, \d+\)\)/g, "Promise.resolve()");
src += `\nthis.__bg = {
  DEFAULT_RUNTIME,
  getConfig, setConfig, getRuntime, updateRuntime,
  ensureNotebookColabTab, runIdleHeartbeat, syncAndRunTick,
  setTickInFlight: (v) => { tickInFlight = v; },
};\n`;

const storage = { config: { bridgeUrl: "http://127.0.0.1:19731", bridgeToken: "tok", enabled: true, intervalSec: 30 }, runtime: {} };
let createdTabs = [];
let tabsById = {};
let nextTabId = 100;
let sentMessages = [];
let executedScripts = [];
let notifications = [];
let bridgeCalls = [];
let remoteStateMock = { watching: true, paused_human: false, acquired: false, adopting: false, targets: ["A100"] };

const sandbox = {
  console,
  setTimeout,
  clearTimeout,
  AbortController,
  Date,
  Math,
  Number,
  String,
  Boolean,
  Array,
  Object,
  Promise,
  RegExp,
  fetch: async (url, opts = {}) => {
    const path = url.replace("http://127.0.0.1:19731", "");
    const body = opts.body ? JSON.parse(opts.body) : null;
    bridgeCalls.push({ method: opts.method || "GET", path, body });
    if (path === "/api/state") {
      return { ok: true, status: 200, json: async () => ({ ...remoteStateMock }) };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  },
  chrome: {
    runtime: {
      id: "ext-id",
      onStartup: { addListener: () => {} },
      onInstalled: { addListener: () => {} },
      onMessage: { addListener: () => {} },
    },
    storage: {
      local: {
        get: async (keys) => {
          const out = {};
          for (const k of keys) out[k] = storage[k];
          return out;
        },
        set: async (obj) => { Object.assign(storage, obj); },
      },
    },
    alarms: {
      create: async () => {},
      clear: async () => {},
      onAlarm: { addListener: () => {} },
    },
    notifications: {
      create: (n) => { notifications.push(n); },
    },
    scripting: {
      executeScript: async (args) => { executedScripts.push(args); },
    },
    tabs: {
      query: async () => [],
      create: async (opts) => {
        const id = ++nextTabId;
        createdTabs.push({ id, ...opts });
        // Simulate Chrome redirecting logged-out #create=true to accounts.google.com (url redacted!)
        tabsById[id] = { id, status: "complete" };
        return { id, status: "loading", pendingUrl: opts.url };
      },
      get: async (id) => {
        if (!(id in tabsById)) throw new Error("No tab");
        return tabsById[id];
      },
      sendMessage: async (tabId, payload) => {
        sentMessages.push({ tabId, payload });
        return { status: "attempting" };
      },
      remove: async () => {},
    },
  },
};
vm.runInNewContext(src, sandbox);
const B = sandbox.__bg;

(async () => {
  // 1. P1-17c: First syncAndRunTick spawns #create=true, detects login redirect, pauses immediately without script injection
  await B.syncAndRunTick(true);
  const rtAfterFirst = await B.getRuntime();
  const cfgAfterFirst = await B.getConfig();
  const pauseCalls1 = bridgeCalls.filter((c) => c.path === "/api/pause_human");

  // 2. P1-17c: Even after >90s, calling ensureNotebookColabTab detects autoOpenedTabId still redirected -> NO second tab created!
  await B.updateRuntime({ autoOpenedAt: Date.now() - 120000 });
  const secondTabRes = await B.ensureNotebookColabTab();
  const totalCreatedTabs = createdTabs.length;

  // 3. P1-17d: runIdleHeartbeat returns immediately when tickInFlight=true
  bridgeCalls = [];
  B.setTickInFlight(true);
  await B.runIdleHeartbeat();
  const callsWhileTickInFlight = bridgeCalls.length;
  B.setTickInFlight(false);

  // 4. P1-17d: runIdleHeartbeat does NOT auto-start when remoteState.adopting=true
  bridgeCalls = [];
  await B.setConfig({ enabled: false });
  await B.updateRuntime({ state: "idle", pausedHuman: false, awaitingResume: false, userStoppedManually: false });
  remoteStateMock = { watching: true, paused_human: false, acquired: false, adopting: true, targets: ["A100"] };
  await B.runIdleHeartbeat();
  const enabledWhenAdopting = (await B.getConfig()).enabled;

  // 5. P1-17d: runIdleHeartbeat does NOT auto-start when recently connected (<90s) and preserves state="connected" in heartbeat
  bridgeCalls = [];
  await B.setConfig({ enabled: false });
  await B.updateRuntime({ state: "connected", connectedAt: Date.now(), pausedHuman: false, awaitingResume: false, userStoppedManually: false });
  remoteStateMock = { watching: true, paused_human: false, acquired: false, adopting: false, targets: ["A100"] };
  await B.runIdleHeartbeat();
  const enabledWhenRecentlyConnected = (await B.getConfig()).enabled;
  const hbWhenConnected = bridgeCalls.find((c) => c.path === "/api/heartbeat");

  console.log(JSON.stringify({
    rtAfterFirstState: rtAfterFirst.state,
    rtAfterFirstPausedReason: rtAfterFirst.pausedReason,
    rtAfterFirstAutoOpenedTabId: rtAfterFirst.autoOpenedTabId,
    cfgEnabledAfterFirst: cfgAfterFirst.enabled,
    pauseReasonSent: pauseCalls1[0]?.body?.reason || "",
    notificationsCount: notifications.length,
    sentMessagesCount: sentMessages.length,
    executedScriptsCount: executedScripts.length,
    secondTabLoginRedirected: Boolean(secondTabRes && secondTabRes.loginRedirected),
    totalCreatedTabs,
    callsWhileTickInFlight,
    enabledWhenAdopting,
    enabledWhenRecentlyConnected,
    hbStateWhenConnected: hbWhenConnected?.body?.state || "",
  }));
})();
"""
    res = _run_node(script)

    # P1-17c assertions
    assert res["rtAfterFirstState"] == "paused_human"
    assert res["rtAfterFirstPausedReason"] == "login_required"
    assert res["rtAfterFirstAutoOpenedTabId"] == 101
    assert res["cfgEnabledAfterFirst"] is False
    assert res["pauseReasonSent"] == "login_required"
    assert res["notificationsCount"] == 1
    assert res["sentMessagesCount"] == 0
    assert res["executedScriptsCount"] == 0
    assert res["secondTabLoginRedirected"] is True
    assert res["totalCreatedTabs"] == 1

    # P1-17d assertions
    assert res["callsWhileTickInFlight"] == 0
    assert res["enabledWhenAdopting"] is False
    assert res["enabledWhenRecentlyConnected"] is False
    assert res["hbStateWhenConnected"] == "connected"


def test_extension_readme_p2_10c_auto_pair_documented():
    """Verify extension/README.md highlights one-click /pair auto-pairing with manual fallback."""
    readme = (REPO_ROOT / "extension" / "README.md").read_text(encoding="utf-8")
    assert "/pair" in readme
    assert "一键自动配对" in readme
    assert "Bridge Token" in readme


def test_ui_p1_18_dashboard_lease_auth_helper_and_server_integration(tmp_path: Path):
    """Verify P1-18: resolveDashboardLeaseAuth attached on all 6 lease-enforced dashboard calls & server lease behavior."""
    app_ts = (REPO_ROOT / "ui" / "src" / "app.ts").read_text(encoding="utf-8")

    assert "function resolveDashboardLeaseAuth(" in app_ts
    # Check each of the 5 handler functions (covering 6 lease-enforced actions)
    for fn_name in (
        "async function handleDeleteFile(",
        "async function handleWatchdogAction(",
        "async function handleStartDetachedJob(",
        "async function handleStopDetachedJob(",
        "async function handleUploadLocalPath(",
    ):
        idx = app_ts.index(fn_name)
        body = app_ts[idx : idx + 2200]
        assert "resolveDashboardLeaseAuth(" in body, f"{fn_name} missing resolveDashboardLeaseAuth()"

    # Verify handleWatchdogAction covers both configure & disable
    wd_idx = app_ts.index("async function handleWatchdogAction(")
    wd_body = app_ts[wd_idx : wd_idx + 1200]
    assert 'action === "configure"' in wd_body
    assert 'action === "disable"' in wd_body
    assert wd_body.count("resolveDashboardLeaseAuth(") >= 2

    # Integration check with real GpuLeaseManager:
    # "dashboard-user" lease allows owner="dashboard-user" and blocks other agents;
    # another agent's lease still blocks owner="dashboard-user" (unless force=True).
    settings.set_data_dir(tmp_path)
    lm = gpu_leases.GpuLeaseManager()
    lm.acquire_lease("ep-dash", owner="dashboard-user", session="gpu-dash", hardware="A100")
    lm.acquire_lease("ep-agent", owner="agent-worker-1", session="gpu-agent", hardware="H100")

    # Own dashboard lease succeeds with owner="dashboard-user"
    lm.check_mutation_allowed("ep-dash", caller_owner="dashboard-user", force=False)

    # Another agent's lease is still protected when caller_owner="dashboard-user" and force=False
    with pytest.raises(RuntimeError, match="agent-worker-1"):
        lm.check_mutation_allowed("ep-agent", caller_owner="dashboard-user", force=False)


def test_ui_p1_19a_p1_19b_p2_9b_p2_9d_p2_9e_guards_and_styles():
    """Verify P1-19a, P1-19b, P2-9b, P2-9d, and P2-9e across app.ts, console.ts, sniper.ts, and styles.css."""
    app_ts = (REPO_ROOT / "ui" / "src" / "app.ts").read_text(encoding="utf-8")
    console_ts = (REPO_ROOT / "ui" / "src" / "views" / "console.ts").read_text(encoding="utf-8")
    sniper_ts = (REPO_ROOT / "ui" / "src" / "views" / "sniper.ts").read_text(encoding="utf-8")
    styles_css = (REPO_ROOT / "ui" / "src" / "styles.css").read_text(encoding="utf-8")

    # P1-19a: pollConsoleJob render guards & single render on sc.finished
    poll_console_body = app_ts.split("async function pollConsoleJob(", 1)[1].split("async function handleRunConsoleCode(", 1)[0]
    assert "isUserTyping() || isEditingInTerminalOrEditor()" in poll_console_body
    assert "applySnapshotFromResult({ structuredContent: { snapshot: sc.snapshot } }, deferRender)" in poll_console_body
    assert 'state.activeTab === "console"' in poll_console_body
    assert "!state.showSettings" in poll_console_body
    assert "!state.showAccountDrawer" in poll_console_body
    # No unconditional `render()` right after `if (sc.snapshot)` in sc.finished
    finished_block = poll_console_body.split("if (sc.finished) {", 1)[1].split("return;", 1)[0]
    assert "else if (!deferRender)" in finished_block

    # P1-19b: handlePollDetachedJob merges updated fields into detached_jobs
    poll_djob_body = app_ts.split("async function handlePollDetachedJob(", 1)[1].split("async function handleStopDetachedJob(", 1)[0]
    assert "state.currentSnapshot?.detached_jobs" in poll_djob_body
    for field in ("status:", "exit_code:", "finished_at:", "total_bytes:", "telemetry:", "pid:"):
        assert field in poll_djob_body, f"handlePollDetachedJob missing merged field {field}"
    assert "j.exit_code" in console_ts

    # P2-9b: pollSniperStatus modal guards & .sniper-log-box scrollTop save/restore in render()
    poll_sniper_body = app_ts.split("async function pollSniperStatus()", 1)[1].split("function syncPreferencesFromSnapshot(", 1)[0]
    assert "!state.showSettings" in poll_sniper_body
    assert "!state.showAccountDrawer" in poll_sniper_body

    render_body = app_ts.split("function render() {", 1)[1].split("function bindEvents() {", 1)[0]
    idx_save = render_body.index('.sniper-log-box')
    idx_inner_html = render_body.index("root.innerHTML =")
    idx_restore = render_body.rindex("nextSniperLogBox.scrollTop = prevSniperLogScrollTop")
    assert idx_save < idx_inner_html < idx_restore

    # P2-9d: stale sniperAccountDraft & sniperDriveAccountDraft clearing & validation
    reset_body = app_ts.split("function resetAccountTransientState() {", 1)[1].split("async function handleBeginAuth(", 1)[0]
    assert 'state.sniperAccountDraft = ""' in reset_body
    rm_drive_body = app_ts.split("async function handleRemoveDriveAccount(", 1)[1].split("async function handleSaveDriveDefaults(", 1)[0]
    assert 'state.sniperDriveAccountDraft = ""' in rm_drive_body
    assert "!driveAccounts.some((da) => da.id === state.sniperDriveAccountDraft)" in sniper_ts
    assert "!accounts.some((a) => a.id === state.sniperAccountDraft)" in sniper_ts

    # P2-9e: no undefined var(--warn-fg) in sniper.ts, and no hardcoded low-contrast colors on target CSS selectors
    assert "--warn-fg" not in sniper_ts
    assert "color:var(--warn);" in sniper_ts

    for selector, expected_var in (
        (r"\.tag-drive-mounted\s*\{[^}]*\}", "var(--ok)"),
        (r"\.ka-capsule\.ka-on\s*\{[^}]*\}", "var(--ok)"),
        (r"\.meta-chip-ka\s*\{[^}]*\}", "var(--ok)"),
        (r"\.meta-chip-warn\s*\{[^}]*\}", "var(--warn)"),
        (r"\.sniper-log-success\s+\.sniper-log-msg\s*\{[^}]*\}", "var(--ok)"),
        (r"\.sniper-log-warn\s+\.sniper-log-msg\s*\{[^}]*\}", "var(--warn)"),
        (r"\.proxy-cand-chip\.cand-verified\s*\{[^}]*\}", "var(--ok)"),
        (r"\.tag-ok\s*\{[^}]*\}", "var(--ok)"),
    ):
        m = re.search(selector, styles_css)
        assert m, f"CSS selector not found: {selector}"
        block = m.group(0)
        assert expected_var in block, f"Expected {expected_var} in {block}"
        for bad_hex in ("#22c55e", "#f59e0b", "#188038", "#16a34a"):
            assert bad_hex not in block, f"Hardcoded {bad_hex} still present in {block}"
