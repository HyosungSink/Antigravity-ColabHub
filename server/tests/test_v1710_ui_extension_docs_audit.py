"""Regression tests for v1.7.10 Track 4 (Dashboard UI, Blank Cleanup UI, Chrome MV3 Extension & Docs).

Covers all 14 verified Track 4 findings:
  - P0-1:   background.js pendingAttempt records tabId; allowPreexistingDelete requires tabId match;
            chrome.tabs.onRemoved & tabs.get catch clear autoOpenedTabId/autoOpenedAt/pendingAttempt;
            ensureNotebookColabTab never falls back to a busy existing user tab
  - P0-2:   ui/src/app.ts handleTrashBlankNotebooks keeps unchecked items unchecked, preserves scanned_count,
            and accumulates trashed_count across partial trash runs
  - P0-3:   background.js syncAndRunTick guards remoteState.adopting before ensureNotebookColabTab
  - P1-25:  ui/src/views/drive_cleanup.ts & ui/src/app.ts validate effective/default drive account against
            has_credentials accounts and fall back to driveAccounts[0] whenever >=1 account exists
  - P1-26:  ui/src/app.ts handleSaveDriveDefaults resets blank cleanup cache when default drive changes;
            handleTrashBlankNotebooks targets prev.drive_account
  - P1-27:  ui/src/app.ts shouldSkipSilentRender & pollSniperStatus skip re-render while showBlankCleanupPanel is open
  - P1-28:  ui/src/types.ts, store.ts, app.ts editorEpoch guards clearEditorState, handleOpenFileEditor & handleSaveFileEditor
  - P1-29:  ui/src/app.ts handleOpenTerminal captures openEpoch and closes orphan PTY if epoch changed mid-open
  - P1-30a: background.js runIdleHeartbeat guards stale runGeneration and rotated bridgeToken in both try & catch
  - P1-30b: background.js serializes passiveUsageTabs storage access through a Promise mutex queue
  - P2-18:  ui/src/views/console.ts renders #btn-term-close whenever state.showTerminal is true
  - P2-19:  extension/content.js detectDowngradeToast parses only after "connected to"/"已连接到"/"已連線至",
            maps Python 3 / Compute Engine to CPU, and lets definitive conn.isCpu take precedence
  - P2-20:  skills/colabhub/SKILL.md & docs/reference/mcp-tools.md document owner="" and force=False on install_colab_packages
  - P2-21:  docs/architecture/overview.md adds drive_cleanup.py; docs/guide/dashboard.md documents Blank Notebook Cleaner
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

SERVER_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SERVER_DIR.parent
HAS_ESBUILD = (REPO_ROOT / "ui" / "node_modules" / "esbuild").exists()


def _run_node(script: str) -> dict:
    proc = subprocess.run(
        ["node", "-e", script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, (
        f"Node script failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    assert lines, "Node script produced no output"
    return json.loads(lines[-1])


# ---------------------------------------------------------------------------
# Syntax check
# ---------------------------------------------------------------------------


def test_extension_js_syntax_check() -> None:
    """Verify node --check passes on extension/background.js and extension/content.js."""
    for rel in ("extension/background.js", "extension/content.js"):
        proc = subprocess.run(
            ["node", "--check", str(REPO_ROOT / rel)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, f"node --check failed for {rel}: {proc.stderr}"


# ---------------------------------------------------------------------------
# P0-1: Extension tab isolation, pendingAttempt.tabId, onRemoved & busy fallback
# ---------------------------------------------------------------------------


def test_p0_1_pending_tabid_onremoved_and_no_busy_fallback() -> None:
    """P0-1: Closed sniper tab never causes fallback to busy user tab or allowPreexistingDelete on another tab."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
let src = fs.readFileSync("extension/background.js", "utf8");
src = src.replace(/new Promise\(\(r\) => setTimeout\(r, \d+\)\)/g, "Promise.resolve()");
src += `\nthis.__bg = {
  getConfig,
  setConfig,
  getRuntime,
  updateRuntime,
  setPassiveUsageTab,
  ensureNotebookColabTab,
  syncAndRunTick,
};\n`;

const storage = {
  config: { bridgeUrl: "http://127.0.0.1:19731", bridgeToken: "tok-p01", enabled: true, intervalSec: 30, localTargets: "H100" },
  runtime: {},
};
const sessionStore = {};
let openTabs = [];
let onRemovedHandler = null;
let createBehavior = "ok"; // "ok" | "null" | "throw"
let nextTabId = 200;
const sentMessages = [];
let nextReply = { status: "attempting", message: "try" };

const sandbox = {
  console, setTimeout, clearTimeout, AbortController, Date, Math, Number, String, Boolean, Array, Object, Promise, RegExp, Map,
  fetch: async (url) => {
    if (url.endsWith("/api/state")) {
      return { ok: true, status: 200, json: async () => ({ watching: true, acquired: false, adopting: false, targets: ["H100"], interval_seconds: 30 }) };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  },
  chrome: {
    runtime: {
      id: "ext-p01",
      onStartup: { addListener: () => {} },
      onInstalled: { addListener: () => {} },
      onMessage: { addListener: () => {} },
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
      query: async () => openTabs,
      get: async (id) => {
        const found = openTabs.find((t) => t.id === id);
        if (!found) throw new Error("No tab with id " + id);
        return found;
      },
      create: async () => {
        if (createBehavior === "throw") throw new Error("Chrome create error");
        if (createBehavior === "null") return null;
        const tab = {
          id: ++nextTabId,
          active: false,
          status: "complete",
          url: "https://colab.research.google.com/drive/fresh-sniper-" + nextTabId,
          title: "Untitled" + nextTabId + ".ipynb - Colab",
        };
        openTabs.push(tab);
        return tab;
      },
      sendMessage: async (tabId, payload) => {
        sentMessages.push({ tabId, payload });
        return nextReply;
      },
      remove: async () => {},
      onRemoved: { addListener: (fn) => { onRemovedHandler = fn; } },
    },
  },
};
vm.runInNewContext(src, sandbox);
const B = sandbox.__bg;

(async () => {
  const busyTab1 = { id: 1, active: true, status: "complete", url: "https://colab.research.google.com/drive/user-training", title: "train.ipynb - Colab" };
  const sniperTab2 = { id: 2, active: false, status: "complete", url: "https://colab.research.google.com/drive/sniper-scratch", title: "Untitled0.ipynb - Colab" };
  const idleTab3 = { id: 3, active: false, status: "complete", url: "https://colab.research.google.com/drive/idle-scratch", title: "Untitled1.ipynb - Colab" };

  // 1. Mark Tab 1 busy in passiveUsageTabs; run attempt on sniper Tab 2 -> pendingAttempt stores tabId: 2
  await B.setPassiveUsageTab(1, { hardware: "T4", is_cpu: false, connected_ts: Date.now() });
  openTabs = [busyTab1, sniperTab2];
  await B.updateRuntime({ autoOpenedTabId: 2, autoOpenedAt: Date.now(), pendingAttempt: null, attempt: 0 });
  nextReply = { status: "attempting", message: "attempting H100" };
  await B.syncAndRunTick(true);
  const rtAfterAttempt = await B.getRuntime();
  const pendingHasTab2 = rtAfterAttempt.pendingAttempt && rtAfterAttempt.pendingAttempt.tabId === 2;

  // 2. Unrelated tab removal (999) does NOT clear autoOpenedTabId=2 or pendingAttempt
  onRemovedHandler(999);
  await new Promise((r) => setTimeout(r, 20));
  const rtAfterUnrelatedRemove = await B.getRuntime();

  // 3. Removing Tab 2 clears autoOpenedTabId, autoOpenedAt, AND pendingAttempt
  openTabs = [busyTab1];
  onRemovedHandler(2);
  await new Promise((r) => setTimeout(r, 20));
  const rtAfterTab2Remove = await B.getRuntime();

  // 4. Busy existing tab MUST NEVER be returned on <90s throttle, !created, or create catch!
  await B.updateRuntime({ autoOpenedTabId: null, autoOpenedAt: Date.now() - 5000 });
  const resThrottleBusy = await B.ensureNotebookColabTab();

  await B.updateRuntime({ autoOpenedTabId: null, autoOpenedAt: 0 });
  createBehavior = "null";
  const resNullCreateBusy = await B.ensureNotebookColabTab();

  await B.updateRuntime({ autoOpenedTabId: null, autoOpenedAt: 0 });
  createBehavior = "throw";
  const resThrowCreateBusy = await B.ensureNotebookColabTab();

  // 5. Dead autoOpenedTabId in tabs.get catch clears autoOpenedTabId, autoOpenedAt, pendingAttempt AND opens new tab (not busyTab1)
  createBehavior = "ok";
  await B.updateRuntime({
    autoOpenedTabId: 77,
    autoOpenedAt: Date.now() - 1000,
    pendingAttempt: { attempt: 4, target: "H100", tabId: 77 },
  });
  const resAfterDeadOwned = await B.ensureNotebookColabTab();
  const rtAfterDeadOwned = await B.getRuntime();

  // 6. allowPreexistingDelete requires pendingPrev.tabId === tab.id:
  //    Stale pendingAttempt from tabId=2 arriving on non-owned idleTab3 MUST pass allowPreexistingDelete=false!
  sentMessages.length = 0;
  openTabs = [busyTab1, idleTab3];
  await B.updateRuntime({
    autoOpenedTabId: null,
    autoOpenedAt: 0,
    pendingAttempt: { attempt: 5, target: "H100", tabId: 2 },
  });
  nextReply = { status: "waiting", message: "waiting" };
  await B.syncAndRunTick(true);
  const msgMismatchTab = sentMessages.find((m) => m.tabId === 3);
  const rtAfterWaitingTab3 = await B.getRuntime();

  // Now pendingAttempt has tabId=3 -> next tick on tab 3 gets allowPreexistingDelete=true!
  sentMessages.length = 0;
  nextReply = { status: "attempting", message: "retrying" };
  await B.syncAndRunTick(true);
  const msgMatchedTab = sentMessages.find((m) => m.tabId === 3);

  // 7. End-to-end: ONLY busyTab1 exists, create fails -> syncAndRunTick waits safely without sending any message to busyTab1
  sentMessages.length = 0;
  openTabs = [busyTab1];
  createBehavior = "throw";
  await B.updateRuntime({ autoOpenedTabId: null, autoOpenedAt: Date.now() - 1000 });
  await B.syncAndRunTick(true);
  const busyTabMessages = sentMessages.filter((m) => m.tabId === 1);
  const rtWaitingTab = await B.getRuntime();

  console.log(JSON.stringify({
    pendingHasTab2,
    unrelatedKeptTab2: rtAfterUnrelatedRemove.autoOpenedTabId === 2 && rtAfterUnrelatedRemove.pendingAttempt?.tabId === 2,
    rtAfterTab2Remove: {
      autoOpenedTabId: rtAfterTab2Remove.autoOpenedTabId,
      autoOpenedAt: rtAfterTab2Remove.autoOpenedAt,
      pendingAttempt: rtAfterTab2Remove.pendingAttempt,
    },
    resThrottleBusy,
    resNullCreateBusy,
    resThrowCreateBusy,
    resAfterDeadOwnedId: resAfterDeadOwned?.id,
    resAfterDeadOwnedFlag: Boolean(resAfterDeadOwned?.sniperOwned),
    rtAfterDeadOwnedPending: rtAfterDeadOwned.pendingAttempt,
    allowDeleteOnMismatch: msgMismatchTab?.payload?.allowPreexistingDelete,
    waitingStoredTab3: rtAfterWaitingTab3.pendingAttempt?.tabId,
    allowDeleteOnMatch: msgMatchedTab?.payload?.allowPreexistingDelete,
    busyTabMessagesCount: busyTabMessages.length,
    rtWaitingTabState: rtWaitingTab.state,
  }));
})();
"""
    res = _run_node(script)
    assert res["pendingHasTab2"] is True
    assert res["unrelatedKeptTab2"] is True
    assert res["rtAfterTab2Remove"] == {
        "autoOpenedTabId": None,
        "autoOpenedAt": 0,
        "pendingAttempt": None,
    }
    assert res["resThrottleBusy"] is None
    assert res["resNullCreateBusy"] is None
    assert res["resThrowCreateBusy"] is None
    assert res["resAfterDeadOwnedId"] == 201
    assert res["resAfterDeadOwnedFlag"] is True
    assert res["rtAfterDeadOwnedPending"] is None
    assert res["allowDeleteOnMismatch"] is False
    assert res["waitingStoredTab3"] == 3
    assert res["allowDeleteOnMatch"] is True
    assert res["busyTabMessagesCount"] == 0
    assert res["rtWaitingTabState"] == "waiting_tab"


# ---------------------------------------------------------------------------
# P0-3: syncAndRunTick respects remoteState.adopting
# ---------------------------------------------------------------------------


def test_p0_3_sync_and_run_tick_adopting_guard() -> None:
    """P0-3: syncAndRunTick must not click Connect or open tabs while remoteState.adopting is true."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync("extension/background.js", "utf8") +
  `\nthis.__bg = { getConfig, getRuntime, syncAndRunTick };\n`;

const storage = {
  config: { bridgeUrl: "http://127.0.0.1:19731", bridgeToken: "tok-p03", enabled: true, intervalSec: 30, localTargets: "H100" },
  runtime: { remoteControlled: true, state: "sniping" },
};
const createdAlarms = [];
let tabQueryCount = 0;
let tabCreateCount = 0;
let tabSendCount = 0;

const sandbox = {
  console, setTimeout, clearTimeout, AbortController, Date, Math, Number, String, Boolean, Array, Object, Promise, RegExp, Map,
  fetch: async () => ({
    ok: true,
    status: 200,
    json: async () => ({ watching: true, acquired: false, adopting: true, targets: ["H100"], interval_seconds: 30 }),
  }),
  chrome: {
    runtime: { id: "ext-p03", onStartup: { addListener: () => {} }, onInstalled: { addListener: () => {} }, onMessage: { addListener: () => {} } },
    storage: {
      local: {
        get: async (keys) => Object.fromEntries(keys.map((k) => [k, storage[k]])),
        set: async (obj) => Object.assign(storage, obj),
      },
    },
    alarms: {
      create: async (name, info) => { createdAlarms.push({ name, info }); },
      clear: async () => {},
      onAlarm: { addListener: () => {} },
    },
    notifications: { create: () => {} },
    scripting: { executeScript: async () => {} },
    tabs: {
      query: async () => { tabQueryCount += 1; return [{ id: 1, active: false, status: "complete", url: "https://colab.research.google.com/drive/nb" }]; },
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
  await B.syncAndRunTick(true);
  const cfg = await B.getConfig();
  const rt = await B.getRuntime();
  console.log(JSON.stringify({
    enabled: cfg.enabled,
    state: rt.state,
    lastMessage: rt.lastMessage,
    tabQueryCount,
    tabCreateCount,
    tabSendCount,
    createdAlarms,
  }));
})();
"""
    res = _run_node(script)
    assert res["enabled"] is True
    assert res["state"] == "adopting"
    assert res["lastMessage"] == "正在接管新实例，等待确认..."
    assert res["tabQueryCount"] == 0
    assert res["tabCreateCount"] == 0
    assert res["tabSendCount"] == 0
    assert len(res["createdAlarms"]) == 1
    assert res["createdAlarms"][0]["name"] == "colabhub_web_sniper_tick"
    delay_sec = res["createdAlarms"][0]["info"]["delayInMinutes"] * 60
    assert 5 <= delay_sec <= 10


# ---------------------------------------------------------------------------
# P1-30a: runIdleHeartbeat runGeneration & bridgeToken stale guards
# ---------------------------------------------------------------------------


def test_p1_30a_run_idle_heartbeat_stale_guards() -> None:
    """P1-30a: Stale heartbeat 401 never kills freshly paired sniper; stale watching:true never resurrects manually stopped sniper."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync("extension/background.js", "utf8") +
  `\nthis.__bg = { getConfig, setConfig, getRuntime, updateRuntime, runIdleHeartbeat };\n`;

const storage = {
  config: { bridgeUrl: "http://127.0.0.1:19731", bridgeToken: "old-token", enabled: true, intervalSec: 30 },
  runtime: { state: "sniping", remoteControlled: true, userStoppedManually: false },
};
let onMessageHandler = null;
const clearedAlarms = [];
const pendingFetches = [];

function createDeferredFetch(url, opts) {
  return new Promise((resolve, reject) => {
    pendingFetches.push({ url, opts, resolve, reject });
  });
}

const sandbox = {
  console, setTimeout, clearTimeout, AbortController, Date, Math, Number, String, Boolean, Array, Object, Promise, RegExp, Map,
  fetch: (url, opts = {}) => {
    if (url.endsWith("/api/pair")) {
      return Promise.resolve({
        ok: true,
        status: 200,
        json: async () => ({ ok: true, bridge_url: "http://127.0.0.1:19731", bridge_token: "fresh-token", autostart: true, state: { watching: true, targets: ["H100"], interval_seconds: 30 } }),
      });
    }
    if (url.endsWith("/api/resume") || url.endsWith("/api/heartbeat")) {
      return Promise.resolve({ ok: true, status: 200, json: async () => ({ ok: true }) });
    }
    return createDeferredFetch(url, opts);
  },
  chrome: {
    runtime: {
      id: "ext-30a",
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
      create: async () => {},
      clear: async (name) => { clearedAlarms.push(name); },
      onAlarm: { addListener: () => {} },
    },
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
const B = sandbox.__bg;

function dispatch(msg, sender) {
  return new Promise((resolve) => onMessageHandler(msg, sender, resolve));
}

(async () => {
  // Case 1: Heartbeat starts with "old-token". While /api/state is in flight, AUTO_PAIR installs "fresh-token" & enables sniping.
  // Then stale /api/state returns HTTP 401 -> MUST NOT disable freshly paired sniper!
  const hb1 = B.runIdleHeartbeat();
  await new Promise((r) => setTimeout(r, 10));
  const staleStateFetch1 = pendingFetches.shift();

  // Trigger AUTO_PAIR while hb1 is waiting on staleStateFetch1
  const pairResp = await dispatch(
    { type: "AUTO_PAIR", bridgeUrl: "http://127.0.0.1:19731", nonce: "n-1", autostart: true },
    { id: "ext-30a", tab: { id: 55, url: "http://127.0.0.1:19731/pair?nonce=n-1" } }
  );
  // Resolve syncAndRunTick's /api/state cleanly so tickInFlight returns false
  await new Promise((r) => setTimeout(r, 10));
  while (pendingFetches.length > 0) {
    const f = pendingFetches.shift();
    f.resolve({ ok: true, status: 200, json: async () => ({ watching: true, acquired: false, adopting: true, targets: ["H100"] }) });
  }
  await new Promise((r) => setTimeout(r, 15));
  clearedAlarms.length = 0;

  // Now stale hb1 receives 401 from old token!
  staleStateFetch1.resolve({ ok: false, status: 401, json: async () => ({ error: "Unauthorized" }) });
  await hb1;

  const cfgAfterStale401 = await B.getConfig();
  const rtAfterStale401 = await B.getRuntime();
  const clearedAfterStale401 = [...clearedAlarms];

  // Case 2: Heartbeat starts when enabled=false, userStoppedManually=false.
  // While /api/state is in flight, user sends STOP_SNIPER (runGeneration++, userStoppedManually=true).
  // Old /api/state returns watching: true -> MUST NOT resurrect sniper!
  await B.setConfig({ enabled: false, bridgeToken: "fresh-token" });
  await B.updateRuntime({ state: "idle", userStoppedManually: false, connectedAt: 0 });
  const hb2 = B.runIdleHeartbeat();
  await new Promise((r) => setTimeout(r, 10));
  const staleStateFetch2 = pendingFetches.shift();

  await dispatch({ type: "STOP_SNIPER" }, { id: "ext-30a" });
  staleStateFetch2.resolve({ ok: true, status: 200, json: async () => ({ watching: true, acquired: false, adopting: false, paused_human: false, targets: ["A100"] }) });
  await hb2;

  const cfgAfterStaleStart = await B.getConfig();
  const rtAfterStaleStart = await B.getRuntime();

  console.log(JSON.stringify({
    pairOk: Boolean(pairResp && pairResp.ok),
    cfgAfterStale401: { enabled: cfgAfterStale401.enabled, bridgeToken: cfgAfterStale401.bridgeToken },
    rtAfterStale401State: rtAfterStale401.state,
    clearedAfterStale401,
    cfgAfterStaleStartEnabled: cfgAfterStaleStart.enabled,
    rtAfterStaleStart: { state: rtAfterStaleStart.state, userStoppedManually: rtAfterStaleStart.userStoppedManually },
  }));
})();
"""
    res = _run_node(script)
    assert res["pairOk"] is True
    assert res["cfgAfterStale401"] == {"enabled": True, "bridgeToken": "fresh-token"}
    assert res["rtAfterStale401State"] != "idle"
    assert res["clearedAfterStale401"] == []
    assert res["cfgAfterStaleStartEnabled"] is False
    assert res["rtAfterStaleStart"] == {"state": "idle", "userStoppedManually": True}


# ---------------------------------------------------------------------------
# P1-30b: passiveUsageTabs Promise mutex queue serialization
# ---------------------------------------------------------------------------


def test_p1_30b_passive_usage_tabs_mutex_serialization() -> None:
    """P1-30b: Concurrent set/delete/update on passiveUsageTabs never clobber chrome.storage.session."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync("extension/background.js", "utf8") +
  `\nthis.__bg = { setPassiveUsageTab, deletePassiveUsageTab, getPassiveUsageTabsSnapshot, updatePassiveUsageTab };\n`;

const sessionStore = {};
let tickDelay = 0;
function asyncYield() {
  tickDelay = (tickDelay + 3) % 11;
  return new Promise((r) => setTimeout(r, tickDelay + 1));
}

const sandbox = {
  console, setTimeout, clearTimeout, AbortController, Date, Math, Number, String, Boolean, Array, Object, Promise, RegExp, Map,
  fetch: async () => ({ ok: true, status: 200, json: async () => ({ ok: true }) }),
  chrome: {
    runtime: { id: "ext-30b", onStartup: { addListener: () => {} }, onInstalled: { addListener: () => {} }, onMessage: { addListener: () => {} } },
    storage: {
      local: { get: async () => ({}), set: async () => {} },
      session: {
        get: async (keys) => {
          await asyncYield();
          const out = {};
          for (const k of keys) {
            out[k] = sessionStore[k] ? JSON.parse(JSON.stringify(sessionStore[k])) : undefined;
          }
          return out;
        },
        set: async (obj) => {
          await asyncYield();
          for (const [k, v] of Object.entries(obj)) {
            sessionStore[k] = JSON.parse(JSON.stringify(v));
          }
        },
      },
    },
    alarms: { create: async () => {}, clear: async () => {}, onAlarm: { addListener: () => {} } },
    notifications: { create: () => {} },
    scripting: { executeScript: async () => {} },
    tabs: { query: async () => [], create: async () => null, get: async () => null, sendMessage: async () => null, remove: async () => {}, onRemoved: { addListener: () => {} } },
  },
};
vm.runInNewContext(src, sandbox);
const B = sandbox.__bg;

(async () => {
  // 1. Concurrent sets for tabs 101, 102, 103 -> ALL 3 must persist
  await Promise.all([
    B.setPassiveUsageTab(101, { hardware: "T4", connected_ts: 1 }),
    B.setPassiveUsageTab(102, { hardware: "L4", connected_ts: 2 }),
    B.setPassiveUsageTab(103, { hardware: "A100", connected_ts: 3 }),
  ]);
  const afterSets = Object.keys(sessionStore.passiveUsageTabs || {}).sort();

  // 2. Concurrent deletes for 101 & 102 while 103 stays live -> ONLY 103 remains
  await Promise.all([
    B.deletePassiveUsageTab(101),
    B.deletePassiveUsageTab(102),
  ]);
  const afterDeletes = Object.keys(sessionStore.passiveUsageTabs || {}).sort();

  // 3. Mixed concurrent set(104) + update(103 -> H100) + delete(103)
  await Promise.all([
    B.setPassiveUsageTab(104, { hardware: "G4", connected_ts: 4 }),
    B.updatePassiveUsageTab(103, (cur) => cur ? { ...cur, hardware: "H100" } : null),
    B.deletePassiveUsageTab(103),
  ]);
  const snap = await B.getPassiveUsageTabsSnapshot();
  const finalKeys = Array.from(snap.keys()).sort((a, b) => Number(a) - Number(b));
  const finalStoredKeys = Object.keys(sessionStore.passiveUsageTabs || {}).sort();

  console.log(JSON.stringify({
    afterSets,
    afterDeletes,
    finalKeys,
    finalStoredKeys,
    tab104Hw: snap.get(104)?.hardware,
  }));
})();
"""
    res = _run_node(script)
    assert res["afterSets"] == ["101", "102", "103"]
    assert res["afterDeletes"] == ["103"]
    assert res["finalKeys"] == [104]
    assert res["finalStoredKeys"] == ["104"]
    assert res["tab104Hw"] == "G4"


# ---------------------------------------------------------------------------
# P2-19: detectDowngradeToast after-clause parsing & definitive conn.isCpu
# ---------------------------------------------------------------------------


def test_p2_19_downgrade_toast_after_clause_and_cpu_precedence() -> None:
    """P2-19: detectDowngradeToast parses only after connected-to clause, recognizes Python 3/Compute Engine as CPU, and conn.isCpu wins."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
let src = fs.readFileSync("extension/content.js", "utf8");
src = src.replace("const sleep = (ms) => new Promise((r) => setTimeout(r, ms));", "const sleep = () => Promise.resolve();");
src = src.replace(
  /\n\}\)\(\);\s*$/,
  `\nwindow.__test = { detectDowngradeToast, runAttempt };\n})();\n`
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

function setupDom({ toastText = "", connectText = "RAM 12 GB Disk 50 GB" } = {}) {
  docRoot = new FakeElement("body");
  disconnectClicks = 0;
  connectWidget = new FakeElement("colab-connect-button", { text: connectText });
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
  if (toastText) {
    docRoot.appendChild(new FakeElement("colab-snackbar", { attrs: { role: "status" }, text: toastText }));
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
    title: "Untitled0.ipynb - Colab",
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
  const cases = [
    ["en_py3_ce", "Unable to connect to H100. Selected GPU type is unavailable. You are now connected to a Python 3 Google Compute Engine backend."],
    ["zh_py3_ce", "无法连接到 H100，所选的 GPU 类型不可用。您现在已连接到 Python 3 Google Compute Engine 后端。"],
    ["no_after_clause", "Selected GPU type is unavailable (H100)."],
    ["en_t4", "Selected GPU type is unavailable. You are now connected to a T4 GPU."],
    ["tw_l4", "所選的 GPU 類型無法使用。您目前已連線至 L4"],
    ["py3_with_t4", "Unable to connect to H100. Selected GPU type is unavailable. You are now connected to a Python 3 Google Compute Engine backend (T4)."],
  ];
  const parsed = {};
  for (const [key, txt] of cases) {
    setupDom({ toastText: txt });
    const dt = T.detectDowngradeToast();
    parsed[key] = dt ? dt.hardware : null;
  }

  // Full runAttempt: CPU runtime + H100 unavailable / Python 3 Compute Engine toast -> MUST release!
  setupDom({
    toastText: "Unable to connect to H100. Selected GPU type is unavailable. You are now connected to a Python 3 Google Compute Engine backend.",
    connectText: "RAM 12 GB Disk 50 GB",
  });
  const runPy3 = await T.runAttempt("H100", false, ["H100"], null, { sniperOwnedTab: true, allowPreexistingDelete: true });
  const discPy3 = disconnectClicks;

  // Full runAttempt: CPU runtime + misleading toast mentioning H100 after connected to -> definitive conn.isCpu takes precedence!
  setupDom({
    toastText: "Selected GPU type is unavailable. You are now connected to H100 fallback",
    connectText: "RAM 12 GB Disk 50 GB",
  });
  const runCpuWins = await T.runAttempt("H100", false, ["H100"], null, { sniperOwnedTab: true, allowPreexistingDelete: true });
  const discCpuWins = disconnectClicks;

  console.log(JSON.stringify({
    parsed,
    runPy3: { status: runPy3.status, downgradedTo: runPy3.downgradedTo, released: runPy3.released, disc: discPy3 },
    runCpuWins: { status: runCpuWins.status, downgradedTo: runCpuWins.downgradedTo, released: runCpuWins.released, disc: discCpuWins },
  }));
})();
"""
    res = _run_node(script)
    assert res["parsed"] == {
        "en_py3_ce": "CPU",
        "zh_py3_ce": "CPU",
        "no_after_clause": "",
        "en_t4": "T4",
        "tw_l4": "L4",
        "py3_with_t4": "T4",
    }
    assert res["runPy3"] == {"status": "downgraded", "downgradedTo": "CPU", "released": True, "disc": 1}
    assert res["runCpuWins"] == {"status": "downgraded", "downgradedTo": "CPU", "released": True, "disc": 1}


# ---------------------------------------------------------------------------
# P0-2, P1-25, P1-26, P1-27, P1-28, P1-29, P2-18: UI structural + behavioral tests
# ---------------------------------------------------------------------------


def test_ui_structural_invariants_p0_2_p1_25_to_29_p2_18() -> None:
    """CI-safe (zero node_modules dependency) verification of all UI TypeScript audit fixes."""
    types_ts = (REPO_ROOT / "ui" / "src" / "types.ts").read_text(encoding="utf-8")
    store_ts = (REPO_ROOT / "ui" / "src" / "store.ts").read_text(encoding="utf-8")
    cleanup_ts = (REPO_ROOT / "ui" / "src" / "views" / "drive_cleanup.ts").read_text(encoding="utf-8")
    console_ts = (REPO_ROOT / "ui" / "src" / "views" / "console.ts").read_text(encoding="utf-8")
    app_ts = (REPO_ROOT / "ui" / "src" / "app.ts").read_text(encoding="utf-8")

    # P0-2: handleTrashBlankNotebooks keeps unchecked items unchecked, preserves scanned_count, accumulates trashed_count
    trash_fn = app_ts.split("async function handleTrashBlankNotebooks()", 1)[1].split("async function handleProxyDetect()", 1)[0]
    assert "scanned_count: prev.scanned_count" in trash_fn
    assert "trashed_count: (prev.trashed_count || 0) + (next.trashed_count || 0)" in trash_fn
    assert "state.driveCleanupSelectedIds = failedBlanks" in trash_fn
    assert "state.driveCleanupSelectedIds = mergedBlanks" not in trash_fn

    # P1-25: Shared validated Drive account resolver falls back to driveAccounts[0]?.id || ""
    assert "export function resolveEffectiveCleanupDriveAccount(" in cleanup_ts
    assert "driveAccounts[0]?.id || \"\"" in cleanup_ts
    assert "driveAccounts.length === 1" not in cleanup_ts
    assert "resolveEffectiveCleanupDriveAccount(" in app_ts
    eff_fn = app_ts.split("function getEffectiveCleanupDriveAccount()", 1)[1].split("function extractToolErrorText(", 1)[0]
    assert "resolveEffectiveCleanupDriveAccount(" in eff_fn
    assert "accounts.length === 1" not in eff_fn

    # P1-26: handleSaveDriveDefaults resets blank cleanup cache; handleTrashBlankNotebooks uses prev.drive_account
    save_def_fn = app_ts.split("async function handleSaveDriveDefaults(", 1)[1].split("function resetBlankCleanupState(", 1)[0]
    assert "opts.default_drive_account !== undefined && !state.driveCleanupDriveAccount" in save_def_fn
    assert "resetBlankCleanupState({ keepPanelOpen: state.showBlankCleanupPanel })" in save_def_fn
    assert "const driveAcct = prev.drive_account || getEffectiveCleanupDriveAccount();" in trash_fn

    # P1-27: shouldSkipSilentRender & pollSniperStatus guard showBlankCleanupPanel
    skip_fn = app_ts.split("function shouldSkipSilentRender()", 1)[1].split("function updateSyncTimeLabel()", 1)[0]
    assert '(state.activeTab === "sniper" && state.showBlankCleanupPanel)' in skip_fn
    poll_sniper_fn = app_ts.split("async function pollSniperStatus()", 1)[1].split("function syncPreferencesFromSnapshot(", 1)[0]
    assert "!state.showBlankCleanupPanel" in poll_sniper_fn

    # P1-28: editorEpoch in types.ts, store.ts, clearEditorState, handleOpenFileEditor, handleSaveFileEditor
    assert "editorEpoch: number;" in types_ts
    assert "editorEpoch: 0," in store_ts
    clear_ed_fn = app_ts.split("function clearEditorState()", 1)[1].split("function requestEditorDiscardOrRun(", 1)[0]
    assert "state.editorEpoch++;" in clear_ed_fn
    open_ed_fn = app_ts.split("async function handleOpenFileEditor(", 1)[1].split("async function handleSaveFileEditor(", 1)[0]
    save_ed_fn = app_ts.split("async function handleSaveFileEditor(", 1)[1].split("function showToast(", 1)[0]
    assert "const epoch = ++state.editorEpoch;" in open_ed_fn
    assert "if (epoch !== state.editorEpoch) return;" in open_ed_fn
    assert "if (epoch === state.editorEpoch)" in open_ed_fn
    assert "const epoch = ++state.editorEpoch;" in save_ed_fn
    assert "if (epoch !== state.editorEpoch) return;" in save_ed_fn
    assert "if (epoch === state.editorEpoch)" in save_ed_fn

    # P1-29: handleOpenTerminal captures openEpoch and closes orphan PTY if epoch changed mid-open
    open_term_fn = app_ts.split("async function handleOpenTerminal(", 1)[1].split("async function handleCloseTerminal()", 1)[0]
    assert "const openEpoch = ++terminalPollEpoch;" in open_term_fn
    assert "if (openEpoch !== terminalPollEpoch)" in open_term_fn
    assert 'action: "close", term_id: String(sc.term_id)' in open_term_fn
    assert "if (openEpoch === terminalPollEpoch)" in open_term_fn
    close_term_fn = app_ts.split("async function handleCloseTerminal()", 1)[1].split("async function handleToggleLocale()", 1)[0]
    assert "state.terminalOpening = false;" in close_term_fn

    # P2-18: renderInteractiveTerminalCard renders #btn-term-close whenever state.showTerminal is true
    term_card_fn = console_ts.split("function renderInteractiveTerminalCard(", 1)[1].split("function renderCreateDrawer(", 1)[0]
    assert "state.showTerminal && state.terminalConnected" not in term_card_fn
    assert 'id="btn-term-close"' in term_card_fn


@pytest.mark.skipif(not HAS_ESBUILD, reason="ui/node_modules/esbuild not installed in this environment")
def test_ui_behavioral_drive_cleanup_and_console_terminal_via_esbuild() -> None:
    """Behavioral test executing real transpiled TypeScript modules (drive_cleanup.ts & console.ts) in Node."""
    script = r"""
const esbuild = require("./ui/node_modules/esbuild");
const vm = require("vm");

async function loadTsModule(entryPoint, extraCode = "") {
  const res = await esbuild.build({
    stdin: {
      contents: extraCode,
      resolveDir: process.cwd() + "/ui/src",
      loader: "ts",
    },
    bundle: true,
    format: "cjs",
    target: "es2022",
    write: false,
  });
  const mod = { exports: {} };
  const fn = new Function("exports", "require", "module", res.outputFiles[0].text);
  fn(mod.exports, require, mod);
  return mod.exports;
}

(async () => {
  // 1. Test real resolveEffectiveCleanupDriveAccount & renderBlankNotebookCleanupPanel (P1-25)
  const cleanupMod = await loadTsModule(null, `
    export { resolveEffectiveCleanupDriveAccount, renderBlankNotebookCleanupPanel } from "./views/drive_cleanup.ts";
    export { state } from "./store.ts";
  `);
  const { resolveEffectiveCleanupDriveAccount, renderBlankNotebookCleanupPanel, state } = cleanupMod;

  // >=2 authorized accounts, no effective/default -> MUST pick first authorized account (not "")
  const twoAcctsNoDefault = resolveEffectiveCleanupDriveAccount({
    account_id: "comp@a.com",
    ready: true,
    effective_drive_account: "",
    default_drive_account: "",
    default_drive_readonly: false,
    accounts: [
      { id: "d1@gmail.com", email: "d1@gmail.com", label: "Drive1", flavor: "dfs", authorized_at: "", has_credentials: true },
      { id: "d2@gmail.com", email: "d2@gmail.com", label: "Drive2", flavor: "dfs", authorized_at: "", has_credentials: true },
    ],
  });

  // default/effective points to account with has_credentials: false -> MUST fall back to first valid authorized account!
  const invalidDefaultFallback = resolveEffectiveCleanupDriveAccount({
    account_id: "comp@a.com",
    ready: true,
    effective_drive_account: "revoked@gmail.com",
    default_drive_account: "revoked@gmail.com",
    default_drive_readonly: false,
    accounts: [
      { id: "revoked@gmail.com", email: "revoked@gmail.com", label: "Revoked", flavor: "dfs", authorized_at: "", has_credentials: false },
      { id: "valid1@gmail.com", email: "valid1@gmail.com", label: "Valid1", flavor: "dfs", authorized_at: "", has_credentials: true },
      { id: "valid2@gmail.com", email: "valid2@gmail.com", label: "Valid2", flavor: "dfs", authorized_at: "", has_credentials: true },
    ],
  });

  // explicit selection honored if valid, ignored if invalid
  const explicitValid = resolveEffectiveCleanupDriveAccount(
    {
      account_id: "comp@a.com",
      ready: true,
      effective_drive_account: "d1@gmail.com",
      default_drive_account: "d1@gmail.com",
      default_drive_readonly: false,
      accounts: [
        { id: "d1@gmail.com", email: "d1@gmail.com", label: "D1", flavor: "dfs", authorized_at: "", has_credentials: true },
        { id: "d2@gmail.com", email: "d2@gmail.com", label: "D2", flavor: "dfs", authorized_at: "", has_credentials: true },
      ],
    },
    "d2@gmail.com"
  );

  // Zero authorized accounts -> ""
  const zeroAuthorized = resolveEffectiveCleanupDriveAccount({
    account_id: "comp@a.com",
    ready: false,
    effective_drive_account: "ghost@gmail.com",
    default_drive_account: "ghost@gmail.com",
    default_drive_readonly: false,
    accounts: [
      { id: "ghost@gmail.com", email: "ghost@gmail.com", label: "Ghost", flavor: "dfs", authorized_at: "", has_credentials: false },
    ],
  });

  // Rendered select has d1@gmail.com selected when >=2 accounts and no default
  state.driveCleanupDriveAccount = "";
  const panelHtml = renderBlankNotebookCleanupPanel(
    {
      updated_at: "",
      cloud: { authenticated: true, assignments: [] },
      drive_auth: {
        account_id: "comp@a.com",
        ready: true,
        effective_drive_account: "",
        default_drive_account: "",
        default_drive_readonly: false,
        accounts: [
          { id: "d1@gmail.com", email: "d1@gmail.com", label: "Drive1", flavor: "dfs", authorized_at: "", has_credentials: true },
          { id: "d2@gmail.com", email: "d2@gmail.com", label: "Drive2", flavor: "dfs", authorized_at: "", has_credentials: true },
        ],
      },
    },
    "sniper"
  );

  // 2. Test real renderConsoleTab -> #btn-term-close rendered whenever state.showTerminal is true (P2-18)
  const consoleMod = await loadTsModule(null, `
    export { renderConsoleTab } from "./views/console.ts";
    export { state } from "./store.ts";
  `);
  const cs = consoleMod.state;
  const mockSnap = {
    updated_at: "",
    cloud: {
      authenticated: true,
      assignments: [
        { endpoint: "ep-1", name: "gpu-1", hardware: "L4", variant: "GPU", shape: "STANDARD", proxy_url: "", token_expires_in_seconds: 300 },
      ],
    },
  };
  cs.consoleTarget = "session:gpu-1";

  // State A: showTerminal = false -> no #btn-term-close
  cs.showTerminal = false;
  cs.terminalConnected = false;
  cs.terminalOpening = false;
  cs.terminalError = null;
  const htmlClosed = consoleMod.renderConsoleTab(mockSnap);

  // State B: showTerminal = true, terminalConnected = false, terminalError set (open error / disconnected) -> HAS #btn-term-close AND #btn-term-open!
  cs.showTerminal = true;
  cs.terminalConnected = false;
  cs.terminalOpening = false;
  cs.terminalError = "SSH timeout";
  const htmlErrored = consoleMod.renderConsoleTab(mockSnap);

  // State C: showTerminal = true, terminalConnected = false, no active assignments left -> STILL HAS #btn-term-close!
  const htmlNoSession = consoleMod.renderConsoleTab({ updated_at: "", cloud: { authenticated: true, assignments: [] } });

  // State D: showTerminal = true, terminalConnected = true -> HAS #btn-term-close, #btn-term-ctrlc, #btn-term-clear
  cs.terminalConnected = true;
  cs.terminalError = null;
  const htmlConnected = consoleMod.renderConsoleTab(mockSnap);

  console.log(JSON.stringify({
    twoAcctsNoDefault,
    invalidDefaultFallback,
    explicitValid,
    zeroAuthorized,
    panelSelectsD1: panelHtml.includes('value="d1@gmail.com" selected'),
    closedHasCloseBtn: htmlClosed.includes('id="btn-term-close"'),
    erroredHasCloseBtn: htmlErrored.includes('id="btn-term-close"'),
    erroredHasReconnectBtn: htmlErrored.includes('id="btn-term-open"'),
    noSessionHasCloseBtn: htmlNoSession.includes('id="btn-term-close"'),
    connectedHasCloseBtn: htmlConnected.includes('id="btn-term-close"'),
    connectedHasCtrlC: htmlConnected.includes('id="btn-term-ctrlc"'),
  }));
})();
"""
    res = _run_node(script)
    assert res["twoAcctsNoDefault"] == "d1@gmail.com"
    assert res["invalidDefaultFallback"] == "valid1@gmail.com"
    assert res["explicitValid"] == "d2@gmail.com"
    assert res["zeroAuthorized"] == ""
    assert res["panelSelectsD1"] is True
    assert res["closedHasCloseBtn"] is False
    assert res["erroredHasCloseBtn"] is True
    assert res["erroredHasReconnectBtn"] is True
    assert res["noSessionHasCloseBtn"] is True
    assert res["connectedHasCloseBtn"] is True
    assert res["connectedHasCtrlC"] is True


@pytest.mark.skipif(not HAS_ESBUILD, reason="ui/node_modules/esbuild not installed in this environment")
def test_ui_behavioral_app_ts_cleanup_editor_terminal_races_via_esbuild() -> None:
    """Behavioral end-to-end test of real ui/src/app.ts handlers for P0-2, P1-26, P1-27, P1-28, P1-29."""
    script = r"""
const esbuild = require("./ui/node_modules/esbuild");
const fs = require("fs");

(async () => {
  const appSrc = fs.readFileSync("ui/src/app.ts", "utf8") + `
export const __test = {
  state,
  handleTrashBlankNotebooks,
  handleSaveDriveDefaults,
  handleOpenFileEditor,
  handleSaveFileEditor,
  clearEditorState,
  handleOpenTerminal,
  handleCloseTerminal,
  resetAccountTransientState,
  shouldSkipSilentRender,
  getEffectiveCleanupDriveAccount,
  setTerminalMock: (fn) => { (globalThis).__toolMock = fn; },
};
`;

  const stubPlugin = {
    name: "stub-deps",
    setup(build) {
      build.onResolve({ filter: /^@modelcontextprotocol\/ext-apps$/ }, () => ({ path: "stub-mcp", namespace: "stub" }));
      build.onResolve({ filter: /^@xterm\/xterm$/ }, () => ({ path: "stub-xterm", namespace: "stub" }));
      build.onResolve({ filter: /^@xterm\/addon-fit$/ }, () => ({ path: "stub-fit", namespace: "stub" }));
      build.onLoad({ filter: /^stub-mcp$/, namespace: "stub" }, () => ({
        contents: `
          export class App {
            connect() { return Promise.resolve(); }
            getHostContext() { return {}; }
            getHostCapabilities() { return { openLinks: false }; }
            callServerTool(req) { return globalThis.__toolMock(req); }
          }
          export function applyDocumentTheme() {}
          export function applyHostStyleVariables() {}
        `,
        loader: "js",
      }));
      build.onLoad({ filter: /^stub-xterm$/, namespace: "stub" }, () => ({
        contents: `
          export class Terminal {
            constructor() { this.cols = 100; this.rows = 26; }
            loadAddon() {}
            open() {}
            onData() {}
            onResize() {}
            reset() {}
            write() {}
            focus() {}
            clear() {}
          }
        `,
        loader: "js",
      }));
      build.onLoad({ filter: /^stub-fit$/, namespace: "stub" }, () => ({
        contents: `export class FitAddon { fit() {} }`,
        loader: "js",
      }));
    },
  };

  // Minimal DOM/window globals so app.ts init() runs cleanly
  globalThis.window = globalThis;
  globalThis.document = {
    activeElement: null,
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: () => ({ style: {}, className: "", textContent: "", appendChild: () => {}, remove: () => {} }),
  };

  const built = await esbuild.build({
    stdin: { contents: appSrc, resolveDir: process.cwd() + "/ui/src", loader: "ts" },
    bundle: true,
    format: "cjs",
    target: "es2022",
    plugins: [stubPlugin],
    write: false,
  });

  const toolCalls = [];
  let toolResponder = async () => ({ isError: false, structuredContent: { ok: true } });
  globalThis.__toolMock = (req) => {
    toolCalls.push(req);
    return toolResponder(req);
  };

  const mod = { exports: {} };
  new Function("exports", "require", "module", built.outputFiles[0].text)(mod.exports, require, mod);
  const { __test: T } = mod.exports;
  // Clear bootFallbackTimer created by init()
  await new Promise((r) => setTimeout(r, 10));

  // --- P0-2 & P1-26: Partial trash keeps unchecked items unchecked, preserves scanned_count, accumulates trashed_count, uses prev.drive_account ---
  T.state.currentSnapshot = {
    updated_at: "",
    cloud: { authenticated: true, assignments: [{ endpoint: "ep-1", name: "vm1", hardware: "L4", variant: "GPU", shape: "STANDARD", proxy_url: "", token_expires_in_seconds: 300 }] },
    drive_auth: {
      account_id: "comp@a.com",
      ready: true,
      effective_drive_account: "driveB@gmail.com",
      default_drive_account: "driveB@gmail.com",
      default_drive_readonly: false,
      accounts: [
        { id: "driveA@gmail.com", email: "driveA@gmail.com", label: "A", flavor: "dfs", authorized_at: "", has_credentials: true },
        { id: "driveB@gmail.com", email: "driveB@gmail.com", label: "B", flavor: "dfs", authorized_at: "", has_credentials: true },
      ],
    },
  };
  T.state.driveCleanupResult = {
    ok: true,
    dry_run: true,
    drive_account: "driveA@gmail.com",
    folder_found: true,
    folder_ids: ["f1"],
    scanned_count: 5,
    blank_count: 3,
    skipped_count: 2,
    trashed_count: 0,
    failed_count: 0,
    truncated: false,
    blank_files: [
      { id: "A", name: "Untitled0.ipynb", size: 200, modified_time: "", trashed: false },
      { id: "B", name: "Untitled1.ipynb", size: 200, modified_time: "", trashed: false },
      { id: "C", name: "Untitled2.ipynb", size: 200, modified_time: "", trashed: false },
    ],
    skipped_files: [
      { id: "S1", name: "Untitled3.ipynb", size: 500, modified_time: "" },
      { id: "S2", name: "Untitled4.ipynb", size: 500, modified_time: "" },
    ],
    failed_files: [],
    message: "preview",
  };
  // User explicitly unchecked B and C, leaving only A selected!
  T.state.driveCleanupSelectedIds = ["A"];
  toolCalls.length = 0;
  toolResponder = async () => ({
    isError: false,
    structuredContent: {
      cleanup: {
        ok: true,
        dry_run: false,
        drive_account: "driveA@gmail.com",
        folder_found: true,
        folder_ids: ["f1"],
        scanned_count: 1,
        blank_count: 1,
        skipped_count: 0,
        trashed_count: 1,
        failed_count: 0,
        truncated: false,
        blank_files: [{ id: "A", name: "Untitled0.ipynb", size: 200, modified_time: "", trashed: true }],
        skipped_files: [],
        failed_files: [],
        message: "已移入回收站 1 个",
      },
    },
  });
  await T.handleTrashBlankNotebooks();
  const trashCall1 = toolCalls[0];
  const afterPartial1 = {
    sentDriveAccount: trashCall1.arguments.drive_account,
    selectedIds: [...T.state.driveCleanupSelectedIds],
    scannedCount: T.state.driveCleanupResult.scanned_count,
    trashedCount: T.state.driveCleanupResult.trashed_count,
    remainingIds: T.state.driveCleanupResult.blank_files.map((f) => f.id),
    skippedCount: T.state.driveCleanupResult.skipped_count,
  };

  // Second partial trash: user selects B & C, B succeeds, C fails -> only C stays selected, trashed_count accumulates to 2, scanned_count stays 5!
  T.state.driveCleanupSelectedIds = ["B", "C"];
  toolResponder = async () => ({
    isError: false,
    structuredContent: {
      cleanup: {
        ok: false,
        dry_run: false,
        drive_account: "driveA@gmail.com",
        folder_found: true,
        folder_ids: ["f1"],
        scanned_count: 2,
        blank_count: 2,
        skipped_count: 0,
        trashed_count: 1,
        failed_count: 1,
        truncated: false,
        blank_files: [
          { id: "B", name: "Untitled1.ipynb", size: 200, modified_time: "", trashed: true },
          { id: "C", name: "Untitled2.ipynb", size: 200, modified_time: "", trashed: false },
        ],
        skipped_files: [],
        failed_files: [{ id: "C", name: "Untitled2.ipynb", error: "500" }],
        message: "1 ok, 1 failed",
      },
    },
  });
  await T.handleTrashBlankNotebooks();
  const afterPartial2 = {
    selectedIds: [...T.state.driveCleanupSelectedIds],
    scannedCount: T.state.driveCleanupResult.scanned_count,
    trashedCount: T.state.driveCleanupResult.trashed_count,
    remainingIds: T.state.driveCleanupResult.blank_files.map((f) => f.id),
  };

  // --- P1-26: handleSaveDriveDefaults resets cached cleanup result when driveCleanupDriveAccount is empty ---
  T.state.showBlankCleanupPanel = true;
  T.state.driveCleanupDriveAccount = "";
  toolResponder = async () => ({ isError: false, structuredContent: { ok: true, snapshot: T.state.currentSnapshot } });
  await T.handleSaveDriveDefaults({ default_drive_account: "driveB@gmail.com" });
  const afterDefaultChange = {
    resultCleared: T.state.driveCleanupResult === null,
    selectedCleared: T.state.driveCleanupSelectedIds.length === 0,
    panelKeptOpen: T.state.showBlankCleanupPanel === true,
  };

  // --- P1-27: shouldSkipSilentRender returns true when activeTab === "sniper" && showBlankCleanupPanel ---
  T.state.activeTab = "sniper";
  T.state.sniperLogTab = "live";
  T.state.showSettings = false;
  T.state.showAccountDrawer = false;
  T.state.showBillingEditor = false;
  T.state.showBlankCleanupPanel = true;
  const skipWhenPanelOpen = T.shouldSkipSilentRender();
  T.state.showBlankCleanupPanel = false;
  const skipWhenPanelClosed = T.shouldSkipSilentRender();

  // --- P1-28: Stale handleOpenFileEditor response discarded when newer file opens or editor closes ---
  T.state.filesSession = "vm1";
  let resolveReadA;
  let resolveReadB;
  toolResponder = (req) => new Promise((resolve) => {
    if (req.arguments.remote_path === "/content/a.py") resolveReadA = resolve;
    else if (req.arguments.remote_path === "/content/b.py") resolveReadB = resolve;
    else resolve({ isError: false, structuredContent: { ok: true } });
  });
  const pReadA = T.handleOpenFileEditor("/content/a.py");
  const pReadB = T.handleOpenFileEditor("/content/b.py");
  resolveReadB({ isError: false, structuredContent: { ok: true, content: "CONTENT_B", sha256: "sha-b" } });
  await pReadB;
  // Now slow read A arrives AFTER B finished! MUST be discarded!
  resolveReadA({ isError: false, structuredContent: { ok: true, content: "CONTENT_A_STALE", sha256: "sha-a" } });
  await pReadA;
  const editorAfterRace = {
    path: T.state.editorPath,
    content: T.state.editorContent,
    sha256: T.state.editorSha256,
    loading: T.state.editorLoading,
  };

  // Also test stale handleSaveFileEditor discarded after clearEditorState()
  let resolveSaveB;
  toolResponder = () => new Promise((resolve) => { resolveSaveB = resolve; });
  T.state.editorContent = "EDITED_B";
  const pSaveB = T.handleSaveFileEditor(false);
  T.clearEditorState();
  resolveSaveB({ isError: false, structuredContent: { ok: true, sha256: "sha-b2" } });
  await pSaveB;
  const editorAfterClearDuringSave = {
    path: T.state.editorPath,
    content: T.state.editorContent,
    sha256: T.state.editorSha256,
    saving: T.state.editorSaving,
  };

  // --- P1-29: Stale handleOpenTerminal immediately closes orphan PTY & does not mutate state ---
  toolCalls.length = 0;
  let resolveTermOpen;
  toolResponder = (req) => {
    if (req.arguments.action === "open") {
      return new Promise((resolve) => { resolveTermOpen = resolve; });
    }
    return Promise.resolve({ isError: false, structuredContent: { ok: true } });
  };
  const pOpenTerm = T.handleOpenTerminal("vm1");
  // Simulate account switch while app_terminal(open) is in flight!
  T.resetAccountTransientState();
  // Now stale open resolves with orphan term_id="pty-orphan-99"
  resolveTermOpen({ isError: false, structuredContent: { ok: true, term_id: "pty-orphan-99", session: "vm1" } });
  await pOpenTerm;
  await new Promise((r) => setTimeout(r, 10));
  const orphanCloseCall = toolCalls.find((c) => c.name === "app_terminal" && c.arguments.action === "close" && c.arguments.term_id === "pty-orphan-99");
  const termAfterStaleOpen = {
    showTerminal: T.state.showTerminal,
    terminalId: T.state.terminalId,
    terminalConnected: T.state.terminalConnected,
    terminalOpening: T.state.terminalOpening,
    closedOrphan: Boolean(orphanCloseCall),
  };

  console.log(JSON.stringify({
    afterPartial1,
    afterPartial2,
    afterDefaultChange,
    skipWhenPanelOpen,
    skipWhenPanelClosed,
    editorAfterRace,
    editorAfterClearDuringSave,
    termAfterStaleOpen,
  }));
  process.exit(0);
})();
"""
    res = _run_node(script)

    # P0-2 + P1-26 assertions
    assert res["afterPartial1"] == {
        "sentDriveAccount": "driveA@gmail.com",
        "selectedIds": [],
        "scannedCount": 5,
        "trashedCount": 1,
        "remainingIds": ["B", "C"],
        "skippedCount": 2,
    }
    assert res["afterPartial2"] == {
        "selectedIds": ["C"],
        "scannedCount": 5,
        "trashedCount": 2,
        "remainingIds": ["C"],
    }
    assert res["afterDefaultChange"] == {
        "resultCleared": True,
        "selectedCleared": True,
        "panelKeptOpen": True,
    }

    # P1-27 assertions
    assert res["skipWhenPanelOpen"] is True
    assert res["skipWhenPanelClosed"] is False

    # P1-28 assertions
    assert res["editorAfterRace"] == {
        "path": "/content/b.py",
        "content": "CONTENT_B",
        "sha256": "sha-b",
        "loading": False,
    }
    assert res["editorAfterClearDuringSave"] == {
        "path": None,
        "content": "",
        "sha256": "",
        "saving": False,
    }

    # P1-29 assertions
    assert res["termAfterStaleOpen"] == {
        "showTerminal": False,
        "terminalId": None,
        "terminalConnected": False,
        "terminalOpening": False,
        "closedOrphan": True,
    }


# ---------------------------------------------------------------------------
# P2-20 & P2-21: Documentation accuracy checks
# ---------------------------------------------------------------------------


def test_p2_20_and_p2_21_docs_sync() -> None:
    """P2-20 & P2-21: SKILL.md, mcp-tools.md, overview.md, and dashboard.md are in sync."""
    skill_md = (REPO_ROOT / "skills" / "colabhub" / "SKILL.md").read_text(encoding="utf-8")
    mcp_md = (REPO_ROOT / "docs" / "reference" / "mcp-tools.md").read_text(encoding="utf-8")
    overview_md = (REPO_ROOT / "docs" / "architecture" / "overview.md").read_text(encoding="utf-8")
    dashboard_md = (REPO_ROOT / "docs" / "guide" / "dashboard.md").read_text(encoding="utf-8")

    # P2-20: install_colab_packages documents owner="" and force=False in both files
    expected_sig = 'install_colab_packages(packages=None, requirements_file="", session="", timeout=300, account="", owner="", force=False)'
    assert expected_sig in skill_md, "SKILL.md missing owner/force on install_colab_packages"
    assert expected_sig in mcp_md, "docs/reference/mcp-tools.md missing owner/force on install_colab_packages"

    # P2-21: drive_cleanup.py in overview.md
    assert "drive_cleanup.py" in overview_md

    # P2-21: Blank Notebook Cleaner documented in BOTH 排队抢卡 and 账号抽屉 sections of dashboard.md
    sniper_section = dashboard_md.split("## 排队抢卡", 1)[1].split("## 控制台与终端", 1)[0]
    account_section = dashboard_md.split("## 账号抽屉与零浏览器 Drive 授权", 1)[1].split("## 设置抽屉", 1)[0]
    assert "清理空白笔记本" in sniper_section
    assert "Untitled*.ipynb" in sniper_section
    assert "清理空白笔记本" in account_section
    assert "Untitled*.ipynb" in account_section
