"""Regression tests for v1.7.8 Chrome extension, Frontend UI, CI workflows, and Docs audit fixes.

Covers:
  - P0-2:  background.js onMessage allows COLABHUB_USAGE_EVENT from colab.research.google.com while rejecting all other content-script messages
  - P0-3:  background.js ensureNotebookColabTab checks autoOpenedTabId first & findColabTab avoids stealing active working tabs;
           content.js never deletes pre-existing non-target working tabs without explicit downgrade toast or sniper ownership
  - P1-17: background.js persists passiveUsageTabs in chrome.storage.session, deduplicates pagehide vs tabs.onRemoved, handles hardware_update;
           content.js emits hardware_update on GPU/TPU -> concrete chip resolution and tags pagehide with reason="pagehide_reload"
  - P1-29: styles.css replaces undefined --bg-subtle / --border with --bg-tertiary / --card-border
  - P1-30: app.ts SWR Syncing... badge / spinning icon cleared on silent-render skip, refresh error, and bootFallbackTimer race
  - P1-31: app.ts resetAccountTransientState clears ledgerHistory* & sensitive create/sniper drafts; switch/complete-auth reloads history tab
  - P1-32: background.js detects HTTP 401 token invalidation in runIdleHeartbeat & syncAndRunTick and stops sniping immediately
  - P1-33: content.js getDeepText traverses Shadow DOM <slot>.assignedNodes({ flatten: true }) without duplication;
           all 7 dialog button queries include md-outlined-button & md-filled-tonal-button
  - P1-34: background.js isNotebookColabUrl rejects landing page ?authuser=1
  - P2-21: release.yml checks git diff ui/dist/dashboard.html; ci.yml checks node --check ui/build.mjs and adds build-docs job
  - P2-22: app.ts fixes inverted !state.toastMessage in shouldSkipSilentRender; styles.css narrow-pane overflow fixes
  - P2-23: dead UI symbols removed; background.js SAVE_CONFIG clears ALARM_HEARTBEAT when bridgeToken is cleared
  - P2-24: docs synced across index.md, dashboard.md, gpu-sniper.md, watchdog-and-cost.md, mcp-tools.md, configuration.md
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SERVER_DIR.parent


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


def test_p0_2_background_onmessage_allows_colab_usage_only():
    """P0-2: COLABHUB_USAGE_EVENT from colab.research.google.com is accepted; other origins/types from tabs are rejected."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync("extension/background.js", "utf8");

let onMessageHandler = null;
const bridgeCalls = [];
const storage = { config: { bridgeUrl: "http://127.0.0.1:19731", bridgeToken: "tok-123", enabled: false, intervalSec: 30 }, runtime: {} };
const sessionStore = {};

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
  Map,
  fetch: async (url, opts = {}) => {
    const path = url.replace("http://127.0.0.1:19731", "");
    bridgeCalls.push({ method: opts.method || "GET", path, body: opts.body ? JSON.parse(opts.body) : null });
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  },
  chrome: {
    runtime: {
      id: "ext-colabhub",
      onStartup: { addListener: () => {} },
      onInstalled: { addListener: () => {} },
      onMessage: { addListener: (fn) => { onMessageHandler = fn; } },
    },
    storage: {
      local: {
        get: async (keys) => Object.fromEntries(keys.map((k) => [k, storage[k]])),
        set: async (obj) => Object.assign(storage, obj),
      },
      session: {
        get: async (keys) => Object.fromEntries(keys.map((k) => [k, sessionStore[k]])),
        set: async (obj) => Object.assign(sessionStore, obj),
      },
    },
    alarms: { create: async () => {}, clear: async () => {}, onAlarm: { addListener: () => {} } },
    notifications: { create: () => {} },
    scripting: { executeScript: async () => {} },
    tabs: {
      query: async () => [],
      create: async () => null,
      get: async () => null,
      sendMessage: async () => null,
      remove: async () => {},
      onRemoved: { addListener: () => {} },
    },
  },
};
vm.runInNewContext(src, sandbox);

function dispatch(msg, sender) {
  return new Promise((resolve) => {
    onMessageHandler(msg, sender, (resp) => resolve(resp));
  });
}

(async () => {
  const validUsage = await dispatch(
    { type: "COLABHUB_USAGE_EVENT", event: "connected", hardware: "L4", is_cpu: false, title: "train.ipynb", tab_url: "https://colab.research.google.com/drive/abc", ts: 1700000000000 },
    { id: "ext-colabhub", tab: { id: 42, url: "https://colab.research.google.com/drive/abc" } }
  );
  const evilOriginUsage = await dispatch(
    { type: "COLABHUB_USAGE_EVENT", event: "connected", hardware: "L4" },
    { id: "ext-colabhub", tab: { id: 43, url: "https://colab.research.google.com.evil.com/drive/abc" } }
  );
  const wrongExtUsage = await dispatch(
    { type: "COLABHUB_USAGE_EVENT", event: "connected", hardware: "L4" },
    { id: "other-ext", tab: { id: 44, url: "https://colab.research.google.com/drive/abc" } }
  );
  const colabStartSniper = await dispatch(
    { type: "START_SNIPER" },
    { id: "ext-colabhub", tab: { id: 42, url: "https://colab.research.google.com/drive/abc" } }
  );
  const colabGetPopup = await dispatch(
    { type: "GET_POPUP_STATE" },
    { id: "ext-colabhub", tab: { id: 42, url: "https://colab.research.google.com/drive/abc" } }
  );
  const popupGetState = await dispatch(
    { type: "GET_POPUP_STATE" },
    { id: "ext-colabhub" }
  );
  // Allow fire-and-forget forwardPassiveUsageEvent microtasks to settle
  await new Promise((r) => setTimeout(r, 20));
  console.log(JSON.stringify({
    validUsage,
    evilOriginUsage,
    wrongExtUsage,
    colabStartSniper,
    colabGetPopup,
    popupGetStateOk: Boolean(popupGetState && popupGetState.ok),
    usageBridgeCalls: bridgeCalls.filter((c) => c.path === "/api/usage-event"),
  }));
})();
"""
    res = _run_node(script)
    assert res["validUsage"]["ok"] is True
    assert res["evilOriginUsage"] == {"ok": False, "error": "Unauthorized sender"}
    assert res["wrongExtUsage"] == {"ok": False, "error": "Unauthorized sender"}
    assert res["colabStartSniper"] == {"ok": False, "error": "Unauthorized sender"}
    assert res["colabGetPopup"] == {"ok": False, "error": "Unauthorized sender"}
    assert res["popupGetStateOk"] is True
    assert len(res["usageBridgeCalls"]) == 1
    assert res["usageBridgeCalls"][0]["body"]["event"] == "connected"
    assert res["usageBridgeCalls"][0]["body"]["hardware"] == "L4"
    assert res["usageBridgeCalls"][0]["body"]["tab_id"] == "42"


def test_p0_3_and_p1_34_background_tab_isolation_and_landing_url():
    """P0-3 & P1-34: Dedicated sniper tab is reused first, active working notebooks are not hijacked, and ?authuser=1 is not a notebook."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
let src = fs.readFileSync("extension/background.js", "utf8");
src = src.replace(/new Promise\(\(r\) => setTimeout\(r, \d+\)\)/g, "Promise.resolve()");
src += `\nthis.__bg = {
  isNotebookColabUrl,
  findColabTab,
  ensureNotebookColabTab,
  updateRuntime,
  setPassiveUsageTab,
};\n`;

const storage = { config: { bridgeUrl: "http://127.0.0.1:19731", bridgeToken: "tok", enabled: true, intervalSec: 30 }, runtime: {} };
const sessionStore = {};
let openTabs = [];
let createdTabs = [];
let nextId = 500;

const sandbox = {
  console, setTimeout, clearTimeout, AbortController, Date, Math, Number, String, Boolean, Array, Object, Promise, RegExp, Map,
  fetch: async () => ({ ok: true, status: 200, json: async () => ({ ok: true }) }),
  chrome: {
    runtime: { id: "ext-id", onStartup: { addListener: () => {} }, onInstalled: { addListener: () => {} }, onMessage: { addListener: () => {} } },
    storage: {
      local: {
        get: async (keys) => Object.fromEntries(keys.map((k) => [k, storage[k]])),
        set: async (obj) => Object.assign(storage, obj),
      },
      session: {
        get: async (keys) => Object.fromEntries(keys.map((k) => [k, sessionStore[k]])),
        set: async (obj) => Object.assign(sessionStore, obj),
      },
    },
    alarms: { create: async () => {}, clear: async () => {}, onAlarm: { addListener: () => {} } },
    notifications: { create: () => {} },
    scripting: { executeScript: async () => {} },
    tabs: {
      query: async () => openTabs,
      get: async (id) => {
        const found = openTabs.find((t) => t.id === id);
        if (!found) throw new Error("No tab");
        return found;
      },
      create: async (opts) => {
        const tab = { id: ++nextId, status: "complete", active: false, url: "https://colab.research.google.com/drive/new-sniper-tab", title: "Untitled9.ipynb - Colab" };
        createdTabs.push(opts);
        openTabs.push(tab);
        return tab;
      },
      sendMessage: async () => ({ status: "attempting" }),
      remove: async () => {},
      onRemoved: { addListener: () => {} },
    },
  },
};
vm.runInNewContext(src, sandbox);
const B = sandbox.__bg;

(async () => {
  // P1-34: Landing page ?authuser=1 must NOT match as notebook
  const urlLandingAuthuser = B.isNotebookColabUrl("https://colab.research.google.com/?authuser=1");
  const urlLandingPlain = B.isNotebookColabUrl("https://colab.research.google.com/");
  const urlDriveAuthuser = B.isNotebookColabUrl("https://colab.research.google.com/drive/1abc?authuser=1");
  const urlGithub = B.isNotebookColabUrl("https://colab.research.google.com/github/foo/bar/blob/main/nb.ipynb");

  // P0-3a: User focuses working tab 202 (active: true), while sniper owns tab 101 (active: false)
  // ensureNotebookColabTab MUST pick tab 101 (sniperOwned: true), NOT tab 202!
  openTabs = [
    { id: 202, active: true, status: "complete", url: "https://colab.research.google.com/drive/user-work", title: "train_lora.ipynb - Colab" },
    { id: 101, active: false, status: "complete", url: "https://colab.research.google.com/drive/sniper-scratch", title: "Untitled0.ipynb - Colab" },
  ];
  await B.updateRuntime({ autoOpenedTabId: 101 });
  const pickedOwned = await B.ensureNotebookColabTab();

  // P0-3b: When no autoOpenedTabId, findColabTab prefers idle tab 302 over busy active tab 301
  await B.updateRuntime({ autoOpenedTabId: null, autoOpenedAt: 0 });
  openTabs = [
    { id: 301, active: true, status: "complete", url: "https://colab.research.google.com/drive/work-l4", title: "exp.ipynb - Colab" },
    { id: 302, active: false, status: "complete", url: "https://colab.research.google.com/drive/idle-nb", title: "Untitled2.ipynb - Colab" },
  ];
  await B.setPassiveUsageTab(301, { hardware: "L4", is_cpu: false, connected_ts: Date.now() });
  const foundPreferIdle = await B.findColabTab();

  // P0-3c: When ONLY a busy working tab 301 exists and no autoOpenedTabId, ensureNotebookColabTab opens a dedicated new tab!
  openTabs = [
    { id: 301, active: true, status: "complete", url: "https://colab.research.google.com/drive/work-l4", title: "exp.ipynb - Colab" },
  ];
  const spawnedDedicated = await B.ensureNotebookColabTab();

  console.log(JSON.stringify({
    urlLandingAuthuser,
    urlLandingPlain,
    urlDriveAuthuser,
    urlGithub,
    pickedOwnedId: pickedOwned?.id,
    pickedOwnedFlag: Boolean(pickedOwned?.sniperOwned),
    foundPreferIdleId: foundPreferIdle?.id,
    spawnedDedicatedId: spawnedDedicated?.id,
    spawnedDedicatedFlag: Boolean(spawnedDedicated?.sniperOwned),
    createdTabsCount: createdTabs.length,
  }));
})();
"""
    res = _run_node(script)
    assert res["urlLandingAuthuser"] is False
    assert res["urlLandingPlain"] is False
    assert res["urlDriveAuthuser"] is True
    assert res["urlGithub"] is True
    assert res["pickedOwnedId"] == 101
    assert res["pickedOwnedFlag"] is True
    assert res["foundPreferIdleId"] == 302
    assert res["spawnedDedicatedId"] == 501
    assert res["spawnedDedicatedFlag"] is True
    assert res["createdTabsCount"] == 1


def test_p0_3_content_js_protects_preexisting_user_tab_but_releases_confirmed_downgrades():
    """P0-3: content.js NEVER deletes a pre-existing user L4/CPU tab on first arrival, but still releases confirmed downgrades."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
let src = fs.readFileSync("extension/content.js", "utf8");
src = src.replace("const sleep = (ms) => new Promise((r) => setTimeout(r, ms));", "const sleep = () => Promise.resolve();");
src = src.replace(
  /\n\}\)\(\);\s*$/,
  `\nwindow.__test = { runAttempt };\n})();\n`
);

class FakeElement {
  constructor(tag, opts = {}) {
    this.nodeType = 1;
    this.tagName = tag.toUpperCase();
    this.id = opts.id || "";
    this.className = opts.className || "";
    this.attrs = { ...(opts.attrs || {}) };
    this.visible = opts.visible !== false;
    this.childNodes = [];
    this.parentNode = null;
    this.parentElement = null;
    this.shadowRoot = null;
    this._onClick = opts.onClick || null;
    this.clicked = 0;
    if (opts.text) this.childNodes.push({ nodeType: 3, nodeValue: opts.text, parentNode: this });
  }
  appendChild(el) { el.parentNode = this; el.parentElement = this; this.childNodes.push(el); return el; }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  hasAttribute(k) { return k in this.attrs; }
  getBoundingClientRect() { return this.visible ? { left: 10, top: 10, width: 100, height: 30 } : { left: 0, top: 0, width: 0, height: 0 }; }
  getRootNode() { let c = this; while (c.parentNode) c = c.parentNode; return c; }
  closest() { return null; }
  click() { this.clicked += 1; if (this._onClick) this._onClick(this); }
  dispatchEvent() {}
  querySelectorAll(sel) { return matchSelectorDeep(this, sel); }
  querySelector(sel) { return matchSelectorDeep(this, sel)[0] || null; }
}

function matchesSingle(el, part) {
  part = part.trim();
  if (part === "*") return true;
  const tag = el.tagName.toLowerCase();
  if (part.startsWith("#")) return el.id === part.slice(1);
  if (part.startsWith(".")) return String(el.className || "").split(/\s+/).includes(part.slice(1));
  if (part === '[role="menuitem"]') return el.getAttribute("role") === "menuitem";
  if (part === '[role="status"]') return el.getAttribute("role") === "status";
  if (part === "[id='runtime-menu-button']") return el.id === "runtime-menu-button";
  if (/^[a-z0-9-]+$/.test(part)) return tag === part;
  return false;
}
function matchSelectorDeep(root, sel) {
  const parts = sel.split(",").map((s) => s.trim());
  const out = [];
  const walk = (n) => {
    for (const c of n.childNodes || []) {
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
let connectWidget = null;
let disconnectClicks = 0;

function setupDom({ connectedHw = "L4", withToast = false } = {}) {
  docRoot = new FakeElement("body");
  disconnectClicks = 0;
  connectWidget = new FakeElement("colab-connect-button", {
    text: connectedHw === "CPU" ? "RAM 12 GB Disk 50 GB" : `RAM 12 GB GPU RAM 2 GB Disk 50 GB (${connectedHw})`,
  });
  const runtimeMenu = new FakeElement("button", {
    id: "runtime-menu-button",
    text: "Runtime",
    onClick: () => {
      const discItem = new FakeElement("div", {
        attrs: { role: "menuitem" },
        text: "Disconnect and delete runtime",
        onClick: () => {
          disconnectClicks += 1;
          connectWidget = new FakeElement("colab-connect-button", { text: "Connect" });
        },
      });
      docRoot.appendChild(discItem);
    },
  });
  docRoot.appendChild(runtimeMenu);
  if (withToast) {
    const toast = new FakeElement("colab-snackbar", {
      attrs: { role: "status" },
      text: `Selected GPU type is unavailable. You are now connected to ${connectedHw}`,
    });
    docRoot.appendChild(toast);
  }
}

const sandbox = {
  console, setTimeout, clearTimeout, RegExp, Set, Array, Object, String, Number, Boolean, Date, Promise,
  Node: { TEXT_NODE: 3, ELEMENT_NODE: 1 },
  ShadowRoot: class ShadowRoot {},
  KeyboardEvent: class KeyboardEvent { constructor(t, o) { this.type = t; Object.assign(this, o); } },
  MouseEvent: class MouseEvent { constructor(t, o) { this.type = t; Object.assign(this, o); } },
  CSS: { escape: (s) => String(s) },
  location: { hostname: "colab.research.google.com", href: "https://colab.research.google.com/drive/work" },
  document: {
    title: "train_lora.ipynb - Colab",
    visibilityState: "visible",
    get childNodes() { return docRoot.childNodes; },
    querySelector: (sel) => (sel.includes("colab-connect-button") ? connectWidget : docRoot.querySelector(sel)),
    querySelectorAll: (sel) => docRoot.querySelectorAll(sel),
    dispatchEvent: () => {},
  },
  chrome: { runtime: { onMessage: { addListener: () => {} }, sendMessage: () => {} } },
};
sandbox.window = sandbox;
sandbox.window.getComputedStyle = (el) => ({ display: el.visible === false ? "none" : "block", visibility: "visible", opacity: "1" });
vm.runInNewContext(src, sandbox);
const T = sandbox.__test;

(async () => {
  // Case 1: Pre-existing working L4 tab, no toast, allowPreexistingDelete=false -> PROTECTED! Zero disconnect clicks!
  setupDom({ connectedHw: "L4", withToast: false });
  const r1 = await T.runAttempt("H100", false, ["H100"], null, { sniperOwnedTab: false, allowPreexistingDelete: false });
  const disc1 = disconnectClicks;

  // Case 2: Pre-existing working CPU tab, no toast, allowPreexistingDelete=false -> PROTECTED! Zero disconnect clicks!
  setupDom({ connectedHw: "CPU", withToast: false });
  const r2 = await T.runAttempt("H100", false, ["H100"], null, { sniperOwnedTab: false, allowPreexistingDelete: false });
  const disc2 = disconnectClicks;

  // Case 3: Explicit downgrade toast present -> MUST release even when sniperOwnedTab=false!
  setupDom({ connectedHw: "T4", withToast: true });
  const r3 = await T.runAttempt("H100", false, ["H100"], null, { sniperOwnedTab: false, allowPreexistingDelete: false });
  const disc3 = disconnectClicks;

  // Case 4: Dedicated sniper-owned tab -> MUST release silent downgrade even without toast!
  setupDom({ connectedHw: "L4", withToast: false });
  const r4 = await T.runAttempt("H100", false, ["H100"], null, { sniperOwnedTab: true, allowPreexistingDelete: true });
  const disc4 = disconnectClicks;

  console.log(JSON.stringify({ r1, disc1, r2, disc2, r3, disc3, r4, disc4 }));
})();
"""
    res = _run_node(script)
    assert res["r1"]["status"] == "foreign_busy_tab"
    assert res["r1"]["hardware"] == "L4"
    assert res["disc1"] == 0

    assert res["r2"]["status"] == "foreign_busy_tab"
    assert res["r2"]["hardware"] == "CPU"
    assert res["disc2"] == 0

    assert res["r3"]["status"] == "downgraded"
    assert res["r3"]["released"] is True
    assert res["disc3"] == 1

    assert res["r4"]["status"] == "downgraded"
    assert res["r4"]["released"] is True
    assert res["disc4"] == 1


def test_p1_17_session_persistence_tab_closed_dedup_and_hardware_update():
    """P1-17: passiveUsageTabs survives SW restart, pagehide+onRemoved deduplicate to 1 event, hardware_update upgrades GPU->H100."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
const bgSrc = fs.readFileSync("extension/background.js", "utf8");
let contentSrc = fs.readFileSync("extension/content.js", "utf8");
contentSrc = contentSrc.replace(
  /\n\}\)\(\);\s*$/,
  `\nwindow.__test = { _pollPassiveUsageState };\n})();\n`
);

// Shared persistent chrome.storage.local + chrome.storage.session across simulated MV3 SW restart
const localStore = { config: { bridgeUrl: "http://127.0.0.1:19731", bridgeToken: "tok-17", enabled: false, intervalSec: 30 }, runtime: {} };
const sessionStore = {};
const allBridgeCalls = [];

function bootBackgroundWorker({ withSessionStorage = true } = {}) {
  let onMessage = null;
  let onRemoved = null;
  const storageApi = {
    local: {
      get: async (keys) => Object.fromEntries(keys.map((k) => [k, localStore[k]])),
      set: async (obj) => Object.assign(localStore, obj),
    },
  };
  if (withSessionStorage) {
    storageApi.session = {
      get: async (keys) => Object.fromEntries(keys.map((k) => [k, sessionStore[k]])),
      set: async (obj) => Object.assign(sessionStore, obj),
    };
  }
  const sb = {
    console, setTimeout, clearTimeout, AbortController, Date, Math, Number, String, Boolean, Array, Object, Promise, RegExp, Map,
    fetch: async (url, opts = {}) => {
      const path = url.replace("http://127.0.0.1:19731", "");
      allBridgeCalls.push({ method: opts.method || "GET", path, body: opts.body ? JSON.parse(opts.body) : null });
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    },
    chrome: {
      runtime: {
        id: "ext-17",
        onStartup: { addListener: () => {} },
        onInstalled: { addListener: () => {} },
        onMessage: { addListener: (fn) => { onMessage = fn; } },
      },
      storage: storageApi,
      alarms: { create: async () => {}, clear: async () => {}, onAlarm: { addListener: () => {} } },
      notifications: { create: () => {} },
      scripting: { executeScript: async () => {} },
      tabs: {
        query: async () => [],
        create: async () => null,
        get: async () => null,
        sendMessage: async () => null,
        remove: async () => {},
        onRemoved: { addListener: (fn) => { onRemoved = fn; } },
      },
    },
  };
  vm.runInNewContext(bgSrc, sb);
  return {
    sendUsage: (msg, tabId) =>
      new Promise((resolve) =>
        onMessage(
          { type: "COLABHUB_USAGE_EVENT", ...msg },
          { id: "ext-17", tab: { id: tabId, url: "https://colab.research.google.com/drive/nb1" } },
          resolve
        )
      ),
    removeTab: (tabId) => onRemoved(tabId),
  };
}

(async () => {
  // 1. SW boot #1: tab 10 connects as generic GPU, then resolves via hardware_update to H100
  const sw1 = bootBackgroundWorker({ withSessionStorage: true });
  await sw1.sendUsage({ event: "connected", hardware: "GPU", is_cpu: false, title: "train.ipynb", ts: 1700000001000 }, 10);
  await sw1.sendUsage({ event: "hardware_update", hardware: "H100", is_cpu: false, title: "train.ipynb", ts: 1700000006000 }, 10);
  await new Promise((r) => setTimeout(r, 20));

  // 2. Simulate MV3 SW suspension & cold restart (brand-new VM, empty in-memory Map, sessionStorage preserved!)
  const sw2 = bootBackgroundWorker({ withSessionStorage: true });
  sw2.removeTab(10);
  await new Promise((r) => setTimeout(r, 30));

  // 3. Deduplication test: pagehide + tabs.onRemoved firing concurrently for tab 20 -> ONLY ONE tab_closed forwarded!
  await sw2.sendUsage({ event: "connected", hardware: "L4", is_cpu: false, title: "eval.ipynb", ts: 1700000020000 }, 20);
  await new Promise((r) => setTimeout(r, 20));
  const beforeDedupCount = allBridgeCalls.length;
  const pHide = sw2.sendUsage({ event: "tab_closed", reason: "pagehide_reload", hardware: "L4", is_cpu: false, ts: 1700000030000 }, 20);
  sw2.removeTab(20); // Fires immediately while pagehide is in flight!
  await pHide;
  await new Promise((r) => setTimeout(r, 30));
  const dedupBatch = allBridgeCalls.slice(beforeDedupCount);

  // 4. Reverse order dedup test: tabs.onRemoved then pagehide for tab 30 -> ONLY ONE tab_closed forwarded!
  await sw2.sendUsage({ event: "connected", hardware: "A100", is_cpu: false, title: "ft.ipynb", ts: 1700000040000 }, 30);
  await new Promise((r) => setTimeout(r, 20));
  const beforeRevCount = allBridgeCalls.length;
  sw2.removeTab(30);
  await new Promise((r) => setTimeout(r, 20));
  const revPagehideResp = await sw2.sendUsage({ event: "tab_closed", reason: "pagehide_reload", hardware: "A100", is_cpu: false, ts: 1700000050000 }, 30);
  await new Promise((r) => setTimeout(r, 20));
  const revDedupBatch = allBridgeCalls.slice(beforeRevCount);

  // 5. Fallback when chrome.storage.session is unavailable (Node VM without session storage)
  const swNoSession = bootBackgroundWorker({ withSessionStorage: false });
  const beforeFallbackCount = allBridgeCalls.length;
  await swNoSession.sendUsage({ event: "connected", hardware: "T4", is_cpu: false, title: "nb.ipynb", ts: 1700000060000 }, 40);
  await new Promise((r) => setTimeout(r, 15));
  swNoSession.removeTab(40);
  await new Promise((r) => setTimeout(r, 20));
  const fallbackBatch = allBridgeCalls.slice(beforeFallbackCount);

  // 6. content.js passive monitor: generic GPU -> concrete H100 emits hardware_update; pagehide emits reason="pagehide_reload"
  const emittedFromContent = [];
  let widgetText = "RAM 12 GB GPU RAM 1 GB Disk 50 GB";
  let pagehideHandler = null;
  const fakeWidget = {
    nodeType: 1, tagName: "COLAB-CONNECT-BUTTON",
    getAttribute: () => null,
    get childNodes() { return [{ nodeType: 3, nodeValue: widgetText }]; },
  };
  const csb = {
    console, setTimeout: () => 1, clearTimeout: () => {}, setInterval: () => 1,
    RegExp, Set, Array, Object, String, Number, Boolean, Date, Promise,
    Node: { TEXT_NODE: 3, ELEMENT_NODE: 1 },
    ShadowRoot: class ShadowRoot {},
    location: { hostname: "colab.research.google.com", href: "https://colab.research.google.com/drive/c1" },
    document: { title: "demo.ipynb - Colab", querySelector: () => fakeWidget, querySelectorAll: () => [] },
    chrome: {
      runtime: {
        lastError: null,
        onMessage: { addListener: () => {} },
        sendMessage: (payload, cb) => { emittedFromContent.push(payload); if (cb) cb(); },
      },
    },
    addEventListener: (ev, fn) => { if (ev === "pagehide") pagehideHandler = fn; },
    getComputedStyle: () => ({ display: "block", visibility: "visible", opacity: "1" }),
  };
  csb.window = csb;
  vm.runInNewContext(contentSrc, csb);

  csb.__test._pollPassiveUsageState(); // -> connected (GPU)
  widgetText = "RAM 12 GB GPU RAM 2 GB Disk 50 GB (H100)";
  csb.__test._pollPassiveUsageState(); // -> hardware_update (H100)
  pagehideHandler(); // -> tab_closed (H100, reason: "pagehide_reload")

  console.log(JSON.stringify({
    sw1And2Calls: allBridgeCalls.slice(0, 3).map((c) => c.body),
    dedupBatch: dedupBatch.map((c) => c.body),
    revDedupBatch: revDedupBatch.map((c) => c.body),
    revPagehideResp,
    fallbackBatch: fallbackBatch.map((c) => c.body),
    emittedFromContent,
  }));
})();
"""
    res = _run_node(script)

    # 1 & 2: SW1 connected GPU -> hardware_update H100 -> SW2 cold restart tabs.onRemoved emits H100 with original connected_ts!
    assert [e["event"] for e in res["sw1And2Calls"]] == ["connected", "hardware_update", "tab_closed"]
    assert res["sw1And2Calls"][1]["hardware"] == "H100"
    assert res["sw1And2Calls"][1]["connected_ts"] == 1700000001000
    assert res["sw1And2Calls"][2]["hardware"] == "H100"
    assert res["sw1And2Calls"][2]["reason"] == "tab_removed"
    assert res["sw1And2Calls"][2]["connected_ts"] == 1700000001000

    # 3: pagehide + onRemoved -> deduplicated to 1 event with reason="pagehide_reload"
    assert len(res["dedupBatch"]) == 1
    assert res["dedupBatch"][0]["event"] == "tab_closed"
    assert res["dedupBatch"][0]["reason"] == "pagehide_reload"
    assert res["dedupBatch"][0]["connected_ts"] == 1700000020000

    # 4: reverse order onRemoved + pagehide -> deduplicated to 1 event with reason="tab_removed"
    assert len(res["revDedupBatch"]) == 1
    assert res["revDedupBatch"][0]["event"] == "tab_closed"
    assert res["revDedupBatch"][0]["reason"] == "tab_removed"
    assert res["revPagehideResp"]["deduplicated"] is True

    # 5: no session storage fallback still works cleanly
    assert [e["event"] for e in res["fallbackBatch"]] == ["connected", "tab_closed"]
    assert res["fallbackBatch"][1]["hardware"] == "T4"

    # 6: content.js emits connected -> hardware_update -> tab_closed(reason=pagehide_reload)
    assert [e["event"] for e in res["emittedFromContent"]] == ["connected", "hardware_update", "tab_closed"]
    assert res["emittedFromContent"][0]["hardware"] == "GPU"
    assert res["emittedFromContent"][1]["hardware"] == "H100"
    assert res["emittedFromContent"][2]["hardware"] == "H100"
    assert res["emittedFromContent"][2]["reason"] == "pagehide_reload"


def test_p1_32_and_p2_23_background_401_stops_sniper_and_save_config_clears_alarm():
    """P1-32 & P2-23: HTTP 401 stops sniping immediately without clicking Colab; SAVE_CONFIG with empty token clears ALARM_HEARTBEAT."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync("extension/background.js", "utf8") +
  `\nthis.__bg = { getConfig, setConfig, getRuntime, syncAndRunTick, runIdleHeartbeat };\n`;

const storage = { config: { bridgeUrl: "http://127.0.0.1:19731", bridgeToken: "stale-tok", enabled: true, intervalSec: 30 }, runtime: {} };
const clearedAlarms = [];
const createdAlarms = [];
let tabSendCount = 0;
let tabCreateCount = 0;
let onMessageHandler = null;
let mockStatus = 401;

const sandbox = {
  console, setTimeout, clearTimeout, AbortController, Date, Math, Number, String, Boolean, Array, Object, Promise, RegExp, Map,
  fetch: async () => ({
    ok: mockStatus >= 200 && mockStatus < 300,
    status: mockStatus,
    json: async () => (mockStatus === 401 ? { error: "Unauthorized" } : { ok: true }),
  }),
  chrome: {
    runtime: {
      id: "ext-32",
      onStartup: { addListener: () => {} },
      onInstalled: { addListener: () => {} },
      onMessage: { addListener: (fn) => { onMessageHandler = fn; } },
    },
    storage: {
      local: {
        get: async (keys) => Object.fromEntries(keys.map((k) => [k, storage[k]])),
        set: async (obj) => Object.assign(storage, obj),
      },
    },
    alarms: {
      create: async (name) => { createdAlarms.push(name); },
      clear: async (name) => { clearedAlarms.push(name); },
      onAlarm: { addListener: () => {} },
    },
    notifications: { create: () => {} },
    scripting: { executeScript: async () => {} },
    tabs: {
      query: async () => [{ id: 1, active: false, status: "complete", url: "https://colab.research.google.com/drive/nb" }],
      create: async () => { tabCreateCount += 1; return { id: 2, status: "complete", url: "https://colab.research.google.com/drive/nb2" }; },
      get: async () => null,
      sendMessage: async () => { tabSendCount += 1; return { status: "attempting" }; },
      remove: async () => {},
      onRemoved: { addListener: () => {} },
    },
  },
};
vm.runInNewContext(src, sandbox);
const B = sandbox.__bg;

(async () => {
  // 1. P1-32: syncAndRunTick on HTTP 401 immediately pauses enabled=false, clears ALARM_TICK, never clicks Colab
  await B.syncAndRunTick(true);
  const cfgAfterTick401 = await B.getConfig();
  const rtAfterTick401 = await B.getRuntime();

  // 2. P1-32: runIdleHeartbeat on HTTP 401 sets connectedToBridge=false & re-pair message & pauses enabled
  await B.setConfig({ enabled: true });
  await B.runIdleHeartbeat();
  const cfgAfterHb401 = await B.getConfig();
  const rtAfterHb401 = await B.getRuntime();

  // 3. P2-23: SAVE_CONFIG clearing bridgeToken clears ALARM_HEARTBEAT even though callBridge throws
  clearedAlarms.length = 0;
  const saveResp = await new Promise((resolve) =>
    onMessageHandler(
      { type: "SAVE_CONFIG", bridgeUrl: "http://127.0.0.1:19731", bridgeToken: "", localTargets: "A100", intervalSec: 30 },
      { id: "ext-32" },
      resolve
    )
  );

  console.log(JSON.stringify({
    tabSendCount,
    tabCreateCount,
    cfgAfterTick401Enabled: cfgAfterTick401.enabled,
    rtAfterTick401Connected: rtAfterTick401.connectedToBridge,
    rtAfterTick401Msg: rtAfterTick401.lastMessage,
    cfgAfterHb401Enabled: cfgAfterHb401.enabled,
    rtAfterHb401Connected: rtAfterHb401.connectedToBridge,
    rtAfterHb401Msg: rtAfterHb401.lastMessage,
    saveRespOk: saveResp.ok,
    clearedAlarmsAfterEmptyToken: clearedAlarms,
  }));
})();
"""
    res = _run_node(script)
    assert res["tabSendCount"] == 0
    assert res["tabCreateCount"] == 0
    assert res["cfgAfterTick401Enabled"] is False
    assert res["rtAfterTick401Connected"] is False
    assert "重新配对" in res["rtAfterTick401Msg"]
    assert res["cfgAfterHb401Enabled"] is False
    assert res["rtAfterHb401Connected"] is False
    assert "重新配对" in res["rtAfterHb401Msg"]
    assert res["saveRespOk"] is False
    assert "colabhub_web_sniper_heartbeat" in res["clearedAlarmsAfterEmptyToken"]


def test_p1_33_shadow_slot_text_and_md3_outlined_tonal_buttons():
    """P1-33: getDeepText traverses <slot>.assignedNodes({ flatten: true }) without dupes; all 7 dialog button queries include md-outlined-button & md-filled-tonal-button."""
    content_js = (REPO_ROOT / "extension" / "content.js").read_text(encoding="utf-8")

    # Verify all dialog button queryAllDeep calls include both md-outlined-button and md-filled-tonal-button
    dialog_btn_queries = re.findall(r'queryAllDeep\(\s*["\']([^"\']*mwc-button[^"\']*)["\']', content_js)
    assert len(dialog_btn_queries) >= 8, f"Expected >=8 mwc-button dialog queries, got {len(dialog_btn_queries)}"
    for q in dialog_btn_queries:
        assert "md-outlined-button" in q, f"Missing md-outlined-button in selector: {q}"
        assert "md-filled-tonal-button" in q, f"Missing md-filled-tonal-button in selector: {q}"

    # Behavioral Node VM test for <slot> text extraction & md-outlined-button / md-filled-tonal-button clicks
    script = r"""
const fs = require("fs");
const vm = require("vm");
let src = fs.readFileSync("extension/content.js", "utf8");
src = src.replace("const sleep = (ms) => new Promise((r) => setTimeout(r, ms));", "const sleep = () => Promise.resolve();");
src = src.replace(
  /\n\}\)\(\);\s*$/,
  `\nwindow.__test = { getDeepText, dismissInformationalDialog, closeManageSessionsDialog };\n})();\n`
);

class FakeShadowRoot {
  constructor(host) { this.host = host; this.childNodes = []; }
  appendChild(el) { el.parentNode = this; this.childNodes.push(el); return el; }
  querySelectorAll(sel) { return matchDeep(this, sel); }
}
class FakeEl {
  constructor(tag, opts = {}) {
    this.nodeType = 1;
    this.tagName = tag.toUpperCase();
    this.attrs = { ...(opts.attrs || {}) };
    this.childNodes = [];
    this.parentNode = null;
    this.shadowRoot = null;
    this._assigned = opts.assigned || null;
    this.clicked = 0;
    if (opts.text) this.childNodes.push({ nodeType: 3, nodeValue: opts.text, parentNode: this });
  }
  attachShadow() { this.shadowRoot = new FakeShadowRoot(this); return this.shadowRoot; }
  appendChild(el) { el.parentNode = this; this.childNodes.push(el); return el; }
  assignedNodes() { return this._assigned || []; }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  getBoundingClientRect() { return { left: 10, top: 10, width: 80, height: 28 }; }
  getRootNode() { let c = this; while (c.parentNode) c = c.parentNode; return c; }
  click() { this.clicked += 1; }
  querySelectorAll(sel) { return matchDeep(this, sel); }
}
function matchDeep(root, sel) {
  const parts = sel.split(",").map((s) => s.trim());
  const out = [];
  const walk = (n) => {
    for (const c of n.childNodes || []) {
      if (c.nodeType === 1) {
        if (parts.includes("*") || parts.includes(c.tagName.toLowerCase())) out.push(c);
        walk(c);
      }
    }
  };
  walk(root);
  return out;
}

const sb = {
  console, setTimeout, clearTimeout, RegExp, Set, Array, Object, String, Number, Boolean, Date, Promise,
  Node: { TEXT_NODE: 3, ELEMENT_NODE: 1 },
  ShadowRoot: FakeShadowRoot,
  KeyboardEvent: class KeyboardEvent { constructor(t, o) { this.type = t; Object.assign(this, o); } },
  location: { hostname: "colab.research.google.com" },
  document: { title: "t", querySelector: () => null, querySelectorAll: () => [], dispatchEvent: () => {} },
  chrome: { runtime: { onMessage: { addListener: () => {} } } },
  getComputedStyle: () => ({ display: "block", visibility: "visible", opacity: "1" }),
};
sb.window = sb;
vm.runInNewContext(src, sb);
const T = sb.__test;

// 1. Inner shadow <dialog> with <slot> projecting outer host's light DOM text
const host = new FakeEl("md-dialog");
const lightText = new FakeEl("span", { text: "Save" });
host.appendChild(lightText);
const sr = host.attachShadow();
const innerDialog = new FakeEl("dialog");
const slotEl = new FakeEl("slot", { assigned: [lightText] });
innerDialog.appendChild(slotEl);
sr.appendChild(innerDialog);

const innerText = T.getDeepText(innerDialog);
const hostText = T.getDeepText(host); // Must NOT duplicate "Save Save"!

// 2. Fallback text inside unassigned <slot>
const fallbackSlot = new FakeEl("slot", { text: "Fallback Label", assigned: [] });
const fallbackText = T.getDeepText(fallbackSlot);

// 3. dismissInformationalDialog clicks md-outlined-button; closeManageSessionsDialog clicks md-filled-tonal-button
const infoDlg = new FakeEl("md-dialog");
const outlinedClose = new FakeEl("md-outlined-button", { text: "Close" });
infoDlg.appendChild(outlinedClose);
const dismissedOutlined = T.dismissInformationalDialog(infoDlg);

const manageDlg = new FakeEl("md-dialog");
const tonalDone = new FakeEl("md-filled-tonal-button", { text: "完成" });
manageDlg.appendChild(tonalDone);

(async () => {
  await T.closeManageSessionsDialog(manageDlg);
  console.log(JSON.stringify({
    innerText,
    hostText,
    fallbackText,
    dismissedOutlined,
    outlinedClicks: outlinedClose.clicked,
    tonalClicks: tonalDone.clicked,
  }));
})();
"""
    res = _run_node(script)
    assert res["innerText"] == "Save"
    assert res["hostText"] == "Save"
    assert res["fallbackText"] == "Fallback Label"
    assert res["dismissedOutlined"] is True
    assert res["outlinedClicks"] == 1
    assert res["tonalClicks"] == 1


def test_p1_29_p1_30_p1_31_p2_22_p2_23_ui_fixes():
    """Verify UI CSS tokens (P1-29), SWR syncing guards (P1-30), account switch cleanup (P1-31), silent render & overflow (P2-22), and dead code removal (P2-23)."""
    styles_css = (REPO_ROOT / "ui" / "src" / "styles.css").read_text(encoding="utf-8")
    app_ts = (REPO_ROOT / "ui" / "src" / "app.ts").read_text(encoding="utf-8")
    store_ts = (REPO_ROOT / "ui" / "src" / "store.ts").read_text(encoding="utf-8")
    types_ts = (REPO_ROOT / "ui" / "src" / "types.ts").read_text(encoding="utf-8")

    # P1-29: No undefined --bg-subtle or --border tokens remain
    assert "var(--bg-subtle)" not in styles_css
    assert "var(--border)" not in styles_css
    sync_badge_block = styles_css.split(".sync-badge {", 1)[1].split("}", 1)[0]
    assert "var(--bg-tertiary)" in sync_badge_block
    assert "var(--card-border)" in sync_badge_block
    skel_block = styles_css.split(".skeleton-line,\n.skeleton-mini-card {", 1)[1].split("}", 1)[0]
    assert "var(--bg-tertiary)" in skel_block

    # P1-30: updateSyncTimeLabel clears .sync-badge & toggles #btn-refresh.is-spinning
    upd_fn = app_ts.split("function updateSyncTimeLabel()", 1)[1].split("function syncJumpBottomButtonUI()", 1)[0]
    assert ".sync-badge" in upd_fn
    assert "is-spinning" in upd_fn
    assert "btn-refresh" in upd_fn

    # P1-30: refreshNow clears syncing on both res.isError and catch
    ref_fn = app_ts.split("async function refreshNow(", 1)[1].split("async function handleLoadLedgerHistory(", 1)[0]
    assert ref_fn.count("syncing: false") >= 2

    # P1-30: applySnapshotFromResult protects in-flight live refresh when incoming syncing snapshot arrives
    apply_fn = app_ts.split("function applySnapshotFromResult(", 1)[1].split("function normalizeTimeHHMM(", 1)[0]
    assert "incomingSyncing && state.isRefreshing" in apply_fn

    # P1-31: resetAccountTransientState resets all ledgerHistory* and sensitive create/sniper drafts
    reset_fn = app_ts.split("function resetAccountTransientState()", 1)[1].split("async function handleBeginAuth(", 1)[0]
    for expected in (
        'state.ledgerHistoryHw = ""',
        'state.ledgerHistoryAccount = ""',
        'state.ledgerHistoryReason = ""',
        'state.ledgerHistoryDateFrom = ""',
        'state.ledgerHistoryDateTo = ""',
        'state.ledgerHistorySearch = ""',
        "state.ledgerHistoryEntries = []",
        "state.ledgerHistoryTotalMatched = 0",
        "state.ledgerHistoryTotalArchived = 0",
        "state.ledgerHistoryHasMore = false",
        "state.ledgerHistoryNextOffset = 0",
        "state.ledgerHistoryByHw = {}",
        "state.ledgerHistoryAccounts = []",
        "state.ledgerHistoryTotals = null",
        "state.ledgerHistoryError = null",
        'state.ledgerHistoryLastExportPath = ""',
        "state.ledgerHistoryLoadedOnce = false",
        "state.ledgerHistoryEpoch++",
        'state.createNameDraft = ""',
        'state.createWorkDirDraft = "/content"',
        'state.createPackagesDraft = ""',
        'state.createEnvDraft = ""',
        'state.createStartupCodeDraft = ""',
        "state.showAdvancedCreate = false",
        'state.sniperInitScriptDraft = ""',
    ):
        assert expected in reset_fn, f"Missing reset in resetAccountTransientState: {expected}"

    # P1-31: handleCompleteAuth and handleSwitchAccount reload history when activeTab === "history"
    complete_fn = app_ts.split("async function handleCompleteAuth(", 1)[1].split("async function handleSwitchAccount(", 1)[0]
    switch_fn = app_ts.split("async function handleSwitchAccount(", 1)[1].split("async function handleRenameAccount(", 1)[0]
    assert 'state.activeTab === "history"' in complete_fn
    assert "handleLoadLedgerHistory" in complete_fn
    assert 'state.activeTab === "history"' in switch_fn
    assert "handleLoadLedgerHistory" in switch_fn

    # P2-22: shouldSkipSilentRender skips history & console without !state.toastMessage
    skip_fn = app_ts.split("function shouldSkipSilentRender()", 1)[1].split("function updateSyncTimeLabel()", 1)[0]
    assert "!state.toastMessage" not in skip_fn
    assert 'state.activeTab === "history"' in skip_fn
    assert 'state.activeTab === "console"' in skip_fn

    # P2-22: Narrow-pane overflow protections in styles.css
    assert "max-width: min(480px, 100%);" in styles_css.split(".console-create-summary {", 1)[1].split("}", 1)[0]
    assert "min-width: 0;" in styles_css.split(".item-top {", 1)[1].split("}", 1)[0]
    assert "min-width: 0;" in styles_css.split(".field-col {", 1)[1].split("}", 1)[0]
    assert "max-width: 100%;" in styles_css.split("\n.select-input {", 1)[1].split("}", 1)[0]

    # P2-23: Dead UI symbols removed
    assert "btn-toggle-ledger" not in app_ts
    assert '"btn-goto-console"' not in app_ts
    assert "showLedgerHistory" not in app_ts
    assert "showLedgerHistory" not in store_ts
    assert "showLedgerHistory" not in types_ts
    assert ".hub-status-strip" not in styles_css
    assert ".ledger-table" not in styles_css
    assert ".ledger-row" not in styles_css


def test_p2_21_ci_and_release_workflows():
    """P2-21: release.yml verifies ui/dist/dashboard.html diff; ci.yml checks ui/build.mjs and adds build-docs job."""
    ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    release_yml = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")

    assert "git diff --exit-code ui/dist/dashboard.html" in release_yml
    assert "node --check ui/build.mjs" in ci_yml
    assert "build-docs:" in ci_yml
    assert "npm run docs:build" in ci_yml
    assert "npx tsc" not in ci_yml
    assert "npx tsc" not in release_yml


def test_p2_24_docs_synced_with_v177_v178():
    """P2-24: All 6 updated docs reflect exact MCP tool actions, 4-tab UI, 1800s cooldown, /api/usage-event, and unlimited archive."""
    index_md = (REPO_ROOT / "docs" / "index.md").read_text(encoding="utf-8")
    dashboard_md = (REPO_ROOT / "docs" / "guide" / "dashboard.md").read_text(encoding="utf-8")
    sniper_md = (REPO_ROOT / "docs" / "features" / "gpu-sniper.md").read_text(encoding="utf-8")
    wd_md = (REPO_ROOT / "docs" / "features" / "watchdog-and-cost.md").read_text(encoding="utf-8")
    mcp_md = (REPO_ROOT / "docs" / "reference" / "mcp-tools.md").read_text(encoding="utf-8")
    cfg_md = (REPO_ROOT / "docs" / "reference" / "configuration.md").read_text(encoding="utf-8")

    # docs/index.md fixed 3 wrong action names
    for stale in ("`api_specs`", "`api_backend`", "`billing_day`", "`keepalive_on`"):
        assert stale not in index_md, f"Stale action name still in docs/index.md: {stale}"
    for expected in ("`check_specs`", "`set_backend`", "`ledger_history`", "`ledger_export`", "`set_billing`", "`colab_kernel` (`keepalive`)"):
        assert expected in index_md, f"Missing accurate action in docs/index.md: {expected}"

    # docs/guide/dashboard.md 4-tab layout & key panels
    for expected in ("监控与实例", "排队抢卡", "控制台与终端", "使用记录与账单", "4×2", "新建服务器", "6 列"):
        assert expected in dashboard_md, f"Missing expected content in dashboard.md: {expected}"

    # docs/features/gpu-sniper.md cooldowns, reload persistence, 12s grace, /api/usage-event
    for expected in ("POST /api/usage-event", "1800", "FAILED_PRECONDITION", "Retry-After", "12 秒", "sniper_state.json"):
        assert expected in sniper_md, f"Missing expected content in gpu-sniper.md: {expected}"

    # docs/features/watchdog-and-cost.md full archive & all stop reasons
    for expected in (
        "logs/usage/sessions.jsonl",
        "logs/usage/index.json",
        "exports/",
        "ledger_history",
        "ledger_export",
        "web_disconnect",
        "spending_cap",
        "balance_floor",
        "watchdog_deadline",
        "watchdog_idle",
        "quiet_hours",
        "auto_stop",
    ):
        assert expected in wd_md, f"Missing expected content in watchdog-and-cost.md: {expected}"

    # docs/reference/mcp-tools.md colab_status ledger_history/ledger_export + 8 filter params
    for expected in (
        "ledger_history",
        "ledger_export",
        "`hardware`",
        "`stop_reason`",
        "`date_from`",
        "`date_to`",
        "`search`",
        "`limit`",
        "`offset`",
        "`export_format`",
    ):
        assert expected in mcp_md, f"Missing expected param/action in mcp-tools.md: {expected}"

    # docs/reference/configuration.md data files
    for expected in ("dashboard_cache.json", "logs/usage/sessions.jsonl", "logs/usage/index.json", "exports/"):
        assert expected in cfg_md, f"Missing expected data path in configuration.md: {expected}"
