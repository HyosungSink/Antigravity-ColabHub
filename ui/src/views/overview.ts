import { ICONS } from "../constants.js";
import { t } from "../i18n.js";
import {
  buildHardwareOptions,
  escapeHtml,
  formatLocalTime,
  formatModelRate,
  formatTtl,
  getHardwareRef,
  hardwareAccentClass,
  hardwareBadgeClass,
  pctTone,
  state,
} from "../store.js";
import type { AssignmentItem, HardwareOption, Snapshot } from "../types.js";

function renderRenewalBar(snap: Snapshot): string {
  const r = snap.cloud.renewal || {
    billing_day: null,
    billing_day_source: null,
    monthly_grant_units: 200,
    next_renewal_date: null,
    days_until_renewal: null,
    last_grant_detected_at: null,
    last_grant_delta: null,
  };
  const monthlyUnits = r.monthly_grant_units || 200;

  if (state.showBillingEditor) {
    const dayOpts = Array.from({ length: 31 }, (_, i) => i + 1)
      .map(
        (d) =>
          `<option value="${d}" ${state.billingDayDraft === d ? "selected" : ""}>${escapeHtml(t(`每月 ${d} 日`, `Day ${d} / mo`))}</option>`
      )
      .join("");
    return `
      <div class="renewal-bar">
        <div class="renewal-edit">
          <span class="tiny-label">${escapeHtml(t("自然月同号：", "Monthly grant day:"))}</span>
          <select id="billing-day-select" class="select-input">
            ${dayOpts}
          </select>
          <div class="inline-num-wrap">
            <span class="tiny-label">+</span>
            <input
              id="billing-grant-input"
              class="code-input num-input-sm"
              type="number"
              min="1"
              max="100000"
              step="10"
              list="billing-grant-presets"
              value="${state.billingGrantDraft}"
              ${state.savingBillingDay ? "disabled" : ""}
            />
            <datalist id="billing-grant-presets">
              <option value="100"></option>
              <option value="200"></option>
              <option value="500"></option>
            </datalist>
            <span class="tiny-label">${escapeHtml(t("CU/月", "CU/mo"))}</span>
          </div>
          <button id="btn-save-billing" class="btn btn-primary btn-sm" ${state.savingBillingDay ? "disabled" : ""}>${escapeHtml(t("保存", "Save"))}</button>
          ${
            r.billing_day
              ? `<button id="btn-clear-billing" class="btn btn-ghost btn-sm" ${state.savingBillingDay ? "disabled" : ""}>${escapeHtml(t("清除", "Clear"))}</button>`
              : ""
          }
          <button id="btn-cancel-billing" class="btn btn-ghost btn-sm">${escapeHtml(t("取消", "Cancel"))}</button>
        </div>
      </div>
    `;
  }

  const sourceHint =
    r.billing_day_source === "auto"
      ? t("自动记录", "auto")
      : r.billing_day_source === "manual"
      ? t("手动", "manual")
      : "";

  return `
    <div class="renewal-bar">
      <div class="renewal-text">
        ${ICONS.calendar}
        <span>
          ${
            r.next_renewal_date
              ? t(
                  `下次发放 <strong>${escapeHtml(r.next_renewal_date)}</strong>（<strong>${r.days_until_renewal} 天后</strong>${sourceHint ? ` · ${escapeHtml(sourceHint)}` : ""}）· 每月 +${monthlyUnits} CU`,
                  `Next grant <strong>${escapeHtml(r.next_renewal_date)}</strong> (in <strong>${r.days_until_renewal}d</strong>${sourceHint ? ` · ${escapeHtml(sourceHint)}` : ""}) · +${monthlyUnits} CU/mo`
                )
              : t(
                  `每月 <strong>+${monthlyUnits} CU</strong>（每批 90 天有效）· 下次到账将自动记录发放日`,
                  `<strong>+${monthlyUnits} CU/mo</strong> (90d batch expiry) · Grant day auto-recorded on next refill`
                )
          }
        </span>
      </div>
      <div class="controls">
        <button id="btn-open-billing" class="link-btn">${escapeHtml(t("账单", "Billing"))}</button>
        <button id="btn-edit-billing" class="link-btn">
          ${escapeHtml(r.billing_day ? t(`每月 ${r.billing_day} 日`, `Day ${r.billing_day}`) : t("设置日期", "Set Day"))}
        </button>
      </div>
    </div>
  `;
}

function getHardwareArchMeta(hw: string): { arch: string; vramShort: string; category: "gpu" | "tpu" | "cpu" } {
  const key = (hw || "CPU").toUpperCase();
  switch (key) {
    case "H100":
      return { arch: "Hopper", vramShort: "80 GB VRAM", category: "gpu" };
    case "G4":
      return { arch: "RTX PRO 6000", vramShort: "96 GB VRAM", category: "gpu" };
    case "A100":
      return { arch: "Ampere", vramShort: "40 / 80 GB VRAM", category: "gpu" };
    case "L4":
      return { arch: "Ada Lovelace", vramShort: "22.5 GB VRAM", category: "gpu" };
    case "T4":
      return { arch: "Turing", vramShort: "15 GB VRAM", category: "gpu" };
    case "V6E1":
      return { arch: "TPU v6e", vramShort: "32 GB HBM", category: "tpu" };
    case "V5E1":
      return { arch: "TPU v5e", vramShort: "16 GB HBM", category: "tpu" };
    case "V2-8":
      return { arch: "TPU v2-8", vramShort: "64 GB HBM", category: "tpu" };
    case "CPU":
      return { arch: "x86 CPU", vramShort: t("无独立 GPU", "No GPU"), category: "cpu" };
    default:
      if (key.startsWith("V")) {
        return { arch: "Cloud TPU", vramShort: "HBM", category: "tpu" };
      }
      return { arch: "NVIDIA GPU", vramShort: "", category: "gpu" };
  }
}

function renderPricingSparkline(snap: Snapshot, hw: string): string {
  const hm = snap.heatmap || snap.sniper?.heatmap;
  const cells = hm?.matrix?.[hw.toUpperCase()] || [];
  const hasRealData = cells.some((c) => (c?.attempts || 0) > 0);
  const W = 220;
  const H = 26;
  if (!hasRealData) {
    return `
      <svg class="pricing-sparkline pricing-sparkline-idle" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true">
        <line x1="0" y1="${H - 6}" x2="${W}" y2="${H - 6}" stroke="currentColor" stroke-width="1.2" stroke-dasharray="3 3" opacity="0.28" />
      </svg>
    `;
  }
  const pts: Array<[number, number]> = [];
  for (let hr = 0; hr < 24; hr++) {
    const c = cells[hr];
    const rate = c && c.attempts > 0 ? Math.max(0, Math.min(1, c.rate || 0)) : 0;
    const x = (hr / 23) * W;
    // Slight baseline lift when attempted so user sees real probe curve clearly
    const norm = c && c.attempts > 0 ? Math.max(0.12, rate) : 0.04;
    const y = H - 3 - norm * (H - 7);
    pts.push([x, y]);
  }
  const lineD = pts.map(([x, y], i) => `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  const areaD = `${lineD} L${W},${H} L0,${H} Z`;
  const gid = `sp_${hw.replace(/[^a-zA-Z0-9]/g, "")}`;
  return `
    <svg class="pricing-sparkline" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true">
      <defs>
        <linearGradient id="${gid}" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="var(--accent-strong)" stop-opacity="0.24" />
          <stop offset="100%" stop-color="var(--accent-strong)" stop-opacity="0.01" />
        </linearGradient>
      </defs>
      <path d="${areaD}" fill="url(#${gid})" />
      <path d="${lineD}" fill="none" stroke="var(--accent-strong)" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" />
    </svg>
  `;
}

function renderSpecMeter(
  label: string,
  valueText: string,
  pct: number | null,
  subText = ""
): string {
  const safePct = pct !== null ? Math.max(0, Math.min(100, pct)) : null;
  const tone = safePct !== null ? pctTone(safePct) : "";
  return `
    <div class="spec-tile komodo-meter-card">
      <div class="spec-tile-head">
        <span class="spec-label">${escapeHtml(label)}</span>
        <span class="spec-val">${escapeHtml(valueText)}</span>
      </div>
      ${
        safePct !== null
          ? `<div class="progress-track progress-track-komodo"><div class="progress-fill progress-fill-komodo ${tone}" style="width:${safePct.toFixed(1)}%"></div></div>`
          : ""
      }
      ${subText ? `<div class="spec-sub">${escapeHtml(subText)}</div>` : ""}
    </div>
  `;
}

function renderRuntimeSpecsPanel(a: AssignmentItem, isProbing: boolean): string {
  const sp = a.specs;
  const targetKey = a.name || a.endpoint;

  if (!sp) {
    const est = a.estimated_specs || getHardwareRef(state.currentSnapshot, a.hardware);
    const estRam =
      a.shape === "High-RAM" && est.ram_high_mem ? est.ram_high_mem : est.ram_standard;
    return `
      <div class="specs-fallback">
        <div class="specs-fallback-info">
          <span class="tiny-label">${escapeHtml(t("参考配置：", "Est. specs:"))}</span>
          <span class="mini-chip">${escapeHtml(t("显存", "VRAM"))} ${escapeHtml(est.vram)}</span>
          <span class="mini-chip">${escapeHtml(t("内存", "RAM"))} ${escapeHtml(estRam)}</span>
        </div>
        <button class="link-btn" data-inspect-runtime="${escapeHtml(targetKey)}" ${isProbing ? "disabled" : ""}>
          ${escapeHtml(isProbing ? t("正在检测...", "Probing...") : t("检测实时显存 / 内存", "Probe Live VRAM / RAM"))}
        </button>
      </div>
    `;
  }

  const tiles: string[] = [];

  if (sp.gpu_name && sp.gpu_vram_total_gb != null) {
    const used = sp.gpu_vram_used_gb ?? 0;
    const total = sp.gpu_vram_total_gb;
    const pct = total > 0 ? (used / total) * 100 : 0;
    const extras: string[] = [sp.gpu_name];
    if (sp.gpu_util_pct != null) extras.push(t(`利用率 ${sp.gpu_util_pct}%`, `Util ${sp.gpu_util_pct}%`));
    if (sp.gpu_temp_c != null) extras.push(`${sp.gpu_temp_c}°C`);
    tiles.push(
      renderSpecMeter(
        t("GPU 显存", "GPU VRAM"),
        `${used.toFixed(1)} / ${total.toFixed(1)} GB`,
        pct,
        extras.join(" · ")
      )
    );
  } else {
    tiles.push(
      renderSpecMeter(
        t("计算核心", "Compute"),
        sp.cpu_count ? `${sp.cpu_count} vCPU` : t("CPU 模式", "CPU Mode"),
        null,
        a.hardware === "CPU" ? t("无独立 GPU", "No dedicated GPU") : t(`${a.hardware} 加速器`, `${a.hardware} Accelerator`)
      )
    );
  }

  if (sp.ram_total_gb != null) {
    const used = sp.ram_used_gb ?? 0;
    const total = sp.ram_total_gb;
    const pct = total > 0 ? (used / total) * 100 : 0;
    const cpuHint =
      sp.gpu_name && sp.cpu_count ? `${sp.cpu_count} vCPU` : t(`${pct.toFixed(0)}% 已用`, `${pct.toFixed(0)}% used`);
    tiles.push(
      renderSpecMeter(
        t("系统内存", "System RAM"),
        `${used.toFixed(1)} / ${total.toFixed(1)} GB`,
        pct,
        cpuHint
      )
    );
  }

  if (sp.disk_total_gb != null) {
    const used = sp.disk_used_gb ?? 0;
    const total = sp.disk_total_gb;
    const pct = total > 0 ? (used / total) * 100 : 0;
    tiles.push(
      renderSpecMeter(
        t("磁盘 (/content)", "Disk (/content)"),
        `${used.toFixed(1)} / ${total.toFixed(1)} GB`,
        pct,
        t(`剩余 ${Math.max(0, total - used).toFixed(1)} GB`, `${Math.max(0, total - used).toFixed(1)} GB free`)
      )
    );
  }

  const envCells: Array<{ k: string; v: string }> = [];
  if (sp.location_label || sp.zone || sp.region) {
    envCells.push({ k: t("机房", "Region"), v: sp.location_label || sp.zone || sp.region || "" });
  }
  if (sp.python_version) envCells.push({ k: "Python", v: sp.python_version });
  if (sp.cuda_version) envCells.push({ k: "CUDA", v: sp.cuda_version });
  if (sp.torch_version) envCells.push({ k: "PyTorch", v: sp.torch_version });
  if (sp.cwd && sp.cwd !== "/content") envCells.push({ k: "CWD", v: sp.cwd });
  envCells.push({ k: t("检测时间", "Probed"), v: formatLocalTime(sp.probed_at) });

  return `
    <div class="specs-panel">
      ${
        envCells.length > 0
          ? `<div class="komodo-info-bar">
              ${envCells
                .map(
                  (cell) => `
                  <div class="komodo-info-cell">
                    <span class="komodo-info-k">${escapeHtml(cell.k)}</span>
                    <span class="komodo-info-v">${escapeHtml(cell.v)}</span>
                  </div>`
                )
                .join("")}
            </div>`
          : ""
      }
      <div class="specs-grid">${tiles.join("")}</div>
    </div>
  `;
}

function renderRuntimeWatchdogPanel(a: AssignmentItem): string {
  const targetKey = a.name || a.endpoint;
  const wd = a.watchdog;
  const isEditing = state.watchdogEditEndpoint === a.endpoint;
  const isBusy = state.watchdogBusyEndpoint === a.endpoint;
  const hasPolicy = Boolean(
    wd && (wd.max_runtime_minutes > 0 || wd.idle_stop_minutes > 0 || wd.spending_cap_cu > 0)
  );

  const summaryBits: string[] = [];
  if (wd?.remaining_minutes != null && wd.max_runtime_minutes > 0) {
    const h = Math.floor(wd.remaining_minutes / 60);
    const m = wd.remaining_minutes % 60;
    const remStr = h > 0 ? `${h}h${m}m` : `${m}m`;
    summaryBits.push(t(`定时自停剩余 ${remStr}`, `Auto-stop in ${remStr}`));
  }
  if (wd && wd.idle_stop_minutes > 0) {
    summaryBits.push(t(`闲置 ${wd.idle_stop_minutes}m 自停`, `Idle stop ${wd.idle_stop_minutes}m`));
  }
  if (wd && wd.spending_cap_cu > 0) {
    summaryBits.push(
      t(
        `消费上限 ${wd.spending_cap_cu} CU (已耗 ${(wd.session_spent_cu ?? 0).toFixed(2)})`,
        `Cap ${wd.spending_cap_cu} CU (used ${(wd.session_spent_cu ?? 0).toFixed(2)})`
      )
    );
  }
  if (wd?.keep_paths && wd.keep_paths.length > 0) {
    summaryBits.push(t(`停前备份 ${wd.keep_paths.length} 项`, `Keep ${wd.keep_paths.length} path(s)`));
  }

  const drawerHtml = isEditing
    ? `
      <div class="p0-drawer">
        <div class="settings-grid settings-grid-3">
          <div class="field-col">
            <label class="field-label">${escapeHtml(t("定时关机 (分钟 · 0=不限)", "Max Runtime (min · 0=off)"))}</label>
            <input id="wd-max-min-input" class="code-input" type="number" min="0" max="1440" step="30" value="${state.watchdogMaxMinDraft}" ${isBusy ? "disabled" : ""} />
          </div>
          <div class="field-col">
            <label class="field-label">${escapeHtml(t("闲置自停 (分钟 · 0=关闭)", "Idle Auto-Stop (min · 0=off)"))}</label>
            <input id="wd-idle-min-input" class="code-input" type="number" min="0" max="720" step="10" value="${state.watchdogIdleMinDraft}" ${isBusy ? "disabled" : ""} />
          </div>
          <div class="field-col">
            <label class="field-label">${escapeHtml(t("单次消费上限 (CU · 0=不限)", "Spend Cap (CU · 0=unlimited)"))}</label>
            <input id="wd-spend-cap-input" class="code-input" type="number" min="0" max="100000" step="5" value="${state.watchdogSpendCapDraft}" ${isBusy ? "disabled" : ""} />
          </div>
        </div>
        <div class="settings-grid">
          <div class="field-col">
            <label class="field-label">${escapeHtml(t("停机前同步路径（逗号分隔）", "Keep Paths Before Stop (comma-separated)"))}</label>
            <input id="wd-keep-paths-input" class="code-input" type="text" placeholder="${escapeHtml(t("如 /content/checkpoints, /content/outputs", "e.g. /content/checkpoints, /content/outputs"))}" value="${escapeHtml(state.watchdogKeepPathsDraft)}" ${isBusy ? "disabled" : ""} />
          </div>
          <div class="field-col">
            <label class="field-label">${escapeHtml(t("拉回本机目录（免挂 Drive，可选）", "Local Mac Keep Dir (Optional, no Drive needed)"))}</label>
            <input id="wd-keep-local-input" class="code-input" type="text" placeholder="${escapeHtml(t("如 ~/Downloads/colabhub_keep", "e.g. ~/Downloads/colabhub_keep"))}" value="${escapeHtml(state.watchdogKeepLocalDraft)}" ${isBusy ? "disabled" : ""} />
          </div>
        </div>
        <div class="p0-strip-row">
          <div class="preset-mini-row">
            <button type="button" class="preset-chip" data-wd-preset="120" ${isBusy ? "disabled" : ""}>2h</button>
            <button type="button" class="preset-chip" data-wd-preset="240" ${isBusy ? "disabled" : ""}>4h</button>
            <button type="button" class="preset-chip" data-wd-preset="480" ${isBusy ? "disabled" : ""}>8h</button>
          </div>
          <div class="controls">
            ${
              hasPolicy
                ? `<button type="button" class="btn btn-ghost btn-sm" data-wd-disable="${escapeHtml(targetKey)}" data-wd-ep="${escapeHtml(a.endpoint)}" ${isBusy ? "disabled" : ""}>${escapeHtml(t("关闭看门狗", "Disable Watchdog"))}</button>`
                : ""
            }
            <button type="button" class="btn btn-ghost btn-sm" data-wd-close="1">${escapeHtml(t("取消", "Cancel"))}</button>
            <button type="button" class="btn btn-primary btn-sm" data-wd-save="${escapeHtml(targetKey)}" data-wd-ep="${escapeHtml(a.endpoint)}" ${isBusy ? "disabled" : ""}>
              ${escapeHtml(isBusy ? t("部署中...", "Deploying...") : t("部署到云端 VM", "Deploy to VM"))}
            </button>
          </div>
        </div>
      </div>
    `
    : "";

  if (!hasPolicy && !isEditing) {
    return "";
  }

  return `
    <div class="p0-strip">
      <div class="p0-strip-row">
        <span class="tiny-label">
          <strong>${escapeHtml(t("云端看门狗：", "Cloud Watchdog:"))}</strong> ${
            summaryBits.length > 0
              ? escapeHtml(summaryBits.join(" · "))
              : escapeHtml(t("未启用（部署后关软件/合盖仍自动停机）", "Inactive (runs on VM even when Mac sleeps)"))
          }
        </span>
        <div class="controls">
          ${
            wd && wd.max_runtime_minutes > 0
              ? `<button type="button" class="btn btn-secondary btn-sm" data-wd-extend="${escapeHtml(targetKey)}" data-wd-ep="${escapeHtml(a.endpoint)}" ${isBusy ? "disabled" : ""} title="${escapeHtml(t("将云端定时关机截止时间顺延 +2 小时", "Extend cloud auto-stop deadline by +2 hours"))}">
                  ${escapeHtml(isBusy ? t("续期中...", "Extending...") : t("+2h 续期", "+2h Extend"))}
                </button>`
              : ""
          }
          <button type="button" class="link-btn" data-wd-toggle="${escapeHtml(a.endpoint)}">
            ${escapeHtml(isEditing ? t("收起", "Collapse") : t("调整策略", "Configure"))}
          </button>
        </div>
      </div>
      ${drawerHtml}
    </div>
  `;
}

function renderRuntimeSshPanel(snap: Snapshot, a: AssignmentItem): string {
  const targetKey = a.name || a.endpoint;
  const isOpen = state.sshPanelEndpoint === a.endpoint;
  const isBusy = state.sshBusyEndpoint === a.endpoint;
  const activeAcct = (snap.cloud.account_id || "").toLowerCase();
  const forwards = (snap.ssh?.forwards || []).filter(
    (f) =>
      (f.endpoint === a.endpoint || f.session === a.name) &&
      (!f.account_id || !activeAcct || f.account_id.toLowerCase() === activeAcct)
  );
  const presets = snap.ssh?.presets || [
    { label: "TensorBoard", port: 6006, desc: "Training visualization" },
    { label: "Gradio", port: 7860, desc: "Web UI" },
    { label: "vLLM", port: 8000, desc: "OpenAI API" },
    { label: "ComfyUI", port: 8188, desc: "Workflow UI" },
  ];
  const cachedCfg = state.sshConfigCache[a.endpoint];

  if (!isOpen && forwards.length === 0) {
    return "";
  }

  const activeForwardsHtml =
    forwards.length > 0
      ? `
        <div class="fwd-chip-row">
          <span class="tiny-label">${escapeHtml(t("活跃端口转发：", "Active forwards:"))}</span>
          ${forwards
            .map(
              (f) => `
              <span class="fwd-chip">
                <button type="button" data-open-web="${escapeHtml(f.local_url)}" title="${escapeHtml(t(`在浏览器打开 ${f.local_url}`, `Open ${f.local_url} in browser`))}">
                  ${escapeHtml(f.label)} :${f.local_port}→${f.remote_port}
                </button>
                <button type="button" data-fwd-stop-port="${f.local_port}" data-fwd-ep="${escapeHtml(a.endpoint)}" title="${escapeHtml(t("关闭此转发", "Close forward"))}">×</button>
              </span>
            `
            )
            .join("")}
        </div>
      `
      : "";

  const drawerHtml = isOpen
    ? `
      <div class="p0-drawer">
        <div class="p0-strip-row">
          <span class="tiny-label">${escapeHtml(t("一键转发常用端口（单条 ControlMaster 复用，不互踢）：", "Quick port forward (multiplexed via single ControlMaster):"))}</span>
          <div class="preset-mini-row">
            ${presets
              .map(
                (p) => `
                <button
                  type="button"
                  class="preset-chip"
                  data-fwd-preset-port="${p.port}"
                  data-fwd-preset-label="${escapeHtml(p.label)}"
                  data-fwd-session="${escapeHtml(targetKey)}"
                  data-fwd-ep="${escapeHtml(a.endpoint)}"
                  ${isBusy ? "disabled" : ""}
                >${escapeHtml(p.label)} :${p.port}</button>
              `
              )
              .join("")}
          </div>
        </div>
        <div class="auth-row">
          <input id="ssh-custom-rport" class="code-input" type="number" min="1" max="65535" placeholder="${escapeHtml(t("远端端口 (如 8080)", "Remote port (e.g. 8080)"))}" value="${escapeHtml(state.sshCustomRemotePortDraft)}" ${isBusy ? "disabled" : ""} />
          <input id="ssh-custom-lport" class="code-input" type="number" min="1" max="65535" placeholder="${escapeHtml(t("本机端口 (留空同远端)", "Local port (blank = same)"))}" value="${escapeHtml(state.sshCustomLocalPortDraft)}" ${isBusy ? "disabled" : ""} />
          <button type="button" class="btn btn-primary btn-sm" data-fwd-custom="${escapeHtml(targetKey)}" data-fwd-ep="${escapeHtml(a.endpoint)}" ${isBusy ? "disabled" : ""}>
            ${escapeHtml(isBusy ? t("建连中...", "Connecting...") : t("开启转发", "Forward"))}
          </button>
        </div>
        <div class="p0-strip-row">
          <span class="tiny-label">${escapeHtml(t("OpenSSH 直连 & Remote-SSH（自动使用 Ed25519 + 免 TUN 代理）：", "OpenSSH & Remote-SSH (auto Ed25519 + no-TUN proxy):"))}</span>
          <div class="controls">
            <button type="button" class="btn btn-secondary btn-sm" data-ssh-get-cfg="${escapeHtml(targetKey)}" data-ssh-ep="${escapeHtml(a.endpoint)}" ${isBusy ? "disabled" : ""}>${escapeHtml(t("生成 SSH 命令", "SSH Command"))}</button>
            <button type="button" class="btn btn-secondary btn-sm" data-ssh-write-cfg="${escapeHtml(targetKey)}" data-ssh-ep="${escapeHtml(a.endpoint)}" ${isBusy ? "disabled" : ""}>${escapeHtml(t("写入 ~/.ssh/config", "Write ~/.ssh/config"))}</button>
            <button type="button" class="btn btn-ghost btn-sm" data-ssh-close="1">${escapeHtml(t("收起", "Close"))}</button>
          </div>
        </div>
        ${
          cachedCfg
            ? `
              <div class="field-col">
                <div class="p0-strip-row">
                  <span class="tiny-label">${escapeHtml(t("Host 别名", "Host alias"))}: <code>${escapeHtml(cachedCfg.host_alias)}</code> · ${escapeHtml(t("密钥", "Key"))}: <code>${escapeHtml(cachedCfg.key_type)}</code>${cachedCfg.written_ssh_config_path ? ` · ${escapeHtml(t("已写入 ~/.ssh/config", "Written to ~/.ssh/config"))}` : ""}</span>
                  <button type="button" class="link-btn" data-copy-ssh-cmd="${escapeHtml(a.endpoint)}">${escapeHtml(state.copiedKey === `ssh:${a.endpoint}` ? t("已复制", "Copied") : t("复制命令", "Copy Cmd"))}</button>
                </div>
                <pre class="ssh-cmd-pre">${escapeHtml(cachedCfg.ssh_command)}</pre>
              </div>
            `
            : ""
        }
      </div>
    `
    : "";

  return `
    <div class="p0-strip">
      ${activeForwardsHtml}
      ${drawerHtml}
    </div>
  `;
}

function renderCreateDrawer(snap: Snapshot, hwOpts: HardwareOption[]): string {
  const ref = getHardwareRef(snap, state.createHwDraft);
  const effectiveHm = ref.supports_high_mem && state.createHighMemDraft;
  const ramPreview =
    effectiveHm && ref.ram_high_mem
      ? `${ref.ram_high_mem} (High-RAM)`
      : `${ref.ram_standard}${ref.supports_high_mem ? " (Standard)" : t(" (固定规格)", " (Fixed)")}`;
  const rateInfo = formatModelRate(ref, effectiveHm);
  const balance = snap.cloud.usage?.balance ?? null;
  const estHours =
    balance !== null && rateInfo.rate !== null && rateInfo.rate > 0
      ? t(`按当前余额约可用 ${(balance / rateInfo.rate).toFixed(1)}h`, `~${(balance / rateInfo.rate).toFixed(1)}h with current balance`)
      : "";

  return `
    <div class="create-box">
      <div class="create-head">
        <span class="create-section-label">${escapeHtml(t("配置新建云端服务器", "Configure New Cloud Runtime"))}</span>
        <span class="tiny-label">${escapeHtml(t("确认参数后再分配计费资源", "Review hardware & billing before provisioning"))}</span>
      </div>

      <div class="hw-picker">
        ${hwOpts
          .map((o) => {
            const selected = state.createHwDraft === o.value;
            const tierCls = hardwareBadgeClass(o.value);
            const itemRef = getHardwareRef(snap, o.value);
            const itemRate = formatModelRate(itemRef, false);
            return `
              <button
                type="button"
                class="hw-chip ${selected ? "hw-chip-selected" : ""}"
                data-pick-hw="${escapeHtml(o.value)}"
                ${state.creatingRuntime ? "disabled" : ""}
              >
                <span class="hw-chip-dot ${tierCls}"></span>
                <span class="hw-chip-name">${escapeHtml(o.label)}</span>
                <span class="hw-chip-vram">${escapeHtml(itemRef.vram)}${itemRate.rate !== null ? ` · ${itemRate.isLive ? "" : "~"}${itemRate.rate.toFixed(2)}/hr` : ""}</span>
              </button>
            `;
          })
          .join("")}
      </div>

      <div class="spec-preview-bar">
        <div class="spec-preview-metrics">
          <span><strong>${escapeHtml(t("显存：", "VRAM:"))}</strong> ${escapeHtml(ref.vram)}</span>
          <span><strong>${escapeHtml(t("内存：", "RAM:"))}</strong> ${escapeHtml(ramPreview)}</span>
          <span>
            <strong>${escapeHtml(t("计费：", "Rate:"))}</strong> ${escapeHtml(rateInfo.text)}
            <span class="rate-src-tag ${rateInfo.isLive ? "rate-src-live" : ""}">${escapeHtml(rateInfo.isLive ? t("实测", "Live") : t("参考", "Est."))}</span>
          </span>
        </div>
        <div class="tiny-label">${escapeHtml(ref.note)}${estHours ? ` · ${escapeHtml(estHours)}` : ""}</div>
      </div>

      <div class="create-fields">
        <div class="field-row">
          <label class="field-label" for="create-name-input">${escapeHtml(t("会话名称", "Session Name"))}</label>
          <input
            id="create-name-input"
            class="code-input"
            type="text"
            placeholder="${escapeHtml(t("可选，如 train_l4（留空自动生成）", "Optional, e.g. train_l4 (auto-generated if blank)"))}"
            value="${escapeHtml(state.createNameDraft)}"
            ${state.creatingRuntime ? "disabled" : ""}
          />
        </div>

        <div class="toggle-grid">
          <label class="checkbox-label ${!ref.supports_high_mem ? "label-disabled" : ""}">
            <input
              id="create-hm-check"
              type="checkbox"
              ${ref.supports_high_mem && state.createHighMemDraft ? "checked" : ""}
              ${state.creatingRuntime || !ref.supports_high_mem ? "disabled" : ""}
            />
            <span>
              ${escapeHtml(t("高内存 (High-RAM)", "High-RAM"))}
              ${!ref.supports_high_mem ? `<em class="tiny-label">${escapeHtml(t(" · 该机型固定单一高内存", " · fixed High-RAM tier"))}</em>` : ""}
            </span>
          </label>

          <label class="checkbox-label">
            <input
              id="create-init-check"
              type="checkbox"
              ${state.createInitKernelDraft ? "checked" : ""}
              ${state.creatingRuntime ? "disabled" : ""}
            />
            <span>${escapeHtml(t("创建后立即预热内核并自动检测真实显存 / 内存", "Warm up kernel and probe live VRAM / RAM on launch"))}</span>
          </label>
        </div>

        <button
          type="button"
          id="btn-toggle-advanced"
          class="advanced-toggle"
          ${state.creatingRuntime ? "disabled" : ""}
        >
          ${ICONS.sliders}
          <span>${escapeHtml(
            state.showAdvancedCreate
              ? t("收起高级启动配置", "Hide Advanced Startup Options")
              : t(
                  "高级启动配置（工作目录 / 预装依赖 / 环境变量 / 初始化命令）",
                  "Advanced Startup (workdir / packages / env / init code)"
                )
          )}</span>
        </button>

        ${
          state.showAdvancedCreate
            ? `
          <div class="advanced-box">
            <div class="field-row">
              <label class="field-label" for="create-workdir-input">${escapeHtml(t("工作目录", "Workdir"))}</label>
              <input
                id="create-workdir-input"
                class="code-input"
                type="text"
                placeholder="/content"
                value="${escapeHtml(state.createWorkDirDraft)}"
                ${state.creatingRuntime ? "disabled" : ""}
              />
            </div>

            <div class="field-row">
              <label class="field-label" for="create-pkgs-input">${escapeHtml(t("预装依赖", "Packages"))}</label>
              <input
                id="create-pkgs-input"
                class="code-input"
                type="text"
                placeholder="${escapeHtml(t("空格或逗号分隔，如 transformers accelerate", "Space or comma separated, e.g. transformers accelerate"))}"
                value="${escapeHtml(state.createPackagesDraft)}"
                ${state.creatingRuntime ? "disabled" : ""}
              />
            </div>

            <div class="field-col">
              <label class="field-label" for="create-env-input">${escapeHtml(t("环境变量（每行 KEY=VALUE）", "Environment Variables (KEY=VALUE per line)"))}</label>
              <textarea
                id="create-env-input"
                class="mini-textarea"
                rows="2"
                spellcheck="false"
                placeholder="HF_ENDPOINT=https://hf-mirror.com&#10;WANDB_MODE=disabled"
                ${state.creatingRuntime ? "disabled" : ""}
              >${escapeHtml(state.createEnvDraft)}</textarea>
            </div>

            <div class="field-col">
              <label class="field-label" for="create-startup-input">${escapeHtml(t("启动后自动执行（Python 或 !shell）", "Startup Code (Python or !shell)"))}</label>
              <textarea
                id="create-startup-input"
                class="mini-textarea"
                rows="2"
                spellcheck="false"
                placeholder="${escapeHtml(t("例如：!git clone https://github.com/...", "e.g. !git clone https://github.com/..."))}"
                ${state.creatingRuntime ? "disabled" : ""}
              >${escapeHtml(state.createStartupCodeDraft)}</textarea>
            </div>
          </div>
        `
            : ""
        }
      </div>

      <div class="create-row create-footer">
        <button id="btn-cancel-create" class="btn btn-ghost btn-sm" ${state.creatingRuntime ? "disabled" : ""}>${escapeHtml(t("取消", "Cancel"))}</button>
        <button id="btn-submit-create" class="btn btn-primary btn-sm" ${state.creatingRuntime ? "disabled" : ""}>
          ${escapeHtml(
            state.creatingRuntime
              ? t("正在申请实例并检测硬件...", "Provisioning & probing...")
              : t(
                  `确认创建 ${state.createHwDraft}${ref.supports_high_mem && state.createHighMemDraft ? " · High-RAM" : ""}`,
                  `Launch ${state.createHwDraft}${ref.supports_high_mem && state.createHighMemDraft ? " · High-RAM" : ""}`
                )
          )}
        </button>
      </div>
    </div>
  `;
}

export function renderOverviewTab(snap: Snapshot): string {
  const { cloud } = snap;
  const usage = cloud.usage;
  const balance = usage ? usage.balance : null;
  const rate = usage ? usage.rate_hourly : null;
  const count = usage ? usage.assignments_count : cloud.assignments.length;
  const est = usage?.estimated_hours_remaining;
  const monthlyGrant = cloud.renewal?.monthly_grant_units || 200;
  const balancePct =
    balance !== null ? Math.max(0, Math.min(100, (balance / monthlyGrant) * 100)) : 0;

  const balanceTone =
    balance === null
      ? ""
      : balance < 5
      ? "tone-danger"
      : balance < 25
      ? "tone-warn"
      : "tone-ok";
  const rateTone = rate !== null && rate > 0 ? "tone-warn" : "tone-ok";

  const hwOpts = buildHardwareOptions(snap);
  if (!hwOpts.some((o) => o.value === state.createHwDraft)) {
    state.createHwDraft = hwOpts[0]?.value || "CPU";
  }

  const email = cloud.email || "Google Colab";
  const avatarLetter = email.slice(0, 1).toUpperCase();

  const activeHwSummary =
    cloud.assignments.length > 0
      ? cloud.assignments.map((a) => a.hardware).join(" / ")
      : t("按需自动创建", "On-demand");

  const createFormHtml = state.showCreateForm ? renderCreateDrawer(snap, hwOpts) : "";

  const quickChips = hwOpts.slice(0, 5);
  const runtimesHtml =
    cloud.assignments.length === 0
      ? state.showCreateForm
        ? ""
        : `
        <div class="empty-card">
          <div class="empty-title">${escapeHtml(t("当前没有运行中的云端服务器（零消耗）", "No active cloud runtimes (0 CU burn)"))}</div>
          <div class="empty-desc">
            ${t(
              "选择下方任意机型将<strong>打开配置面板</strong>（可预览显存、选择高内存与预装依赖，确认后再创建）；也可前往「直连控制台」自动按需建机：",
              "Pick a hardware tier below to <strong>open the launch configurator</strong> (preview VRAM, High-RAM, and packages before provisioning), or head to Console for auto-launch:"
            )}
          </div>
          <div class="quick-launch-row">
            ${quickChips
              .map((o) => {
                const ref = getHardwareRef(snap, o.value);
                return `<button class="btn btn-secondary btn-sm" data-open-create-hw="${escapeHtml(o.value)}" ${state.creatingRuntime ? "disabled" : ""}>${escapeHtml(t("配置", "Configure"))} ${escapeHtml(o.label)} <span class="btn-sub-tag">${escapeHtml(ref.vram)}</span></button>`;
              })
              .join("")}
            <button id="btn-goto-console" class="btn btn-ghost btn-sm">${escapeHtml(t("去控制台 →", "Console →"))}</button>
          </div>
        </div>
      `
      : `<div class="list">
          ${cloud.assignments
            .map((a) => {
              const isConfirming = state.confirmingStopEndpoint === a.endpoint;
              const isConfirmingRestart = state.confirmRestartEndpoint === a.endpoint;
              const isStopping = state.stoppingEndpoint === a.endpoint;
              const isRestarting =
                state.restartingEndpoint === a.endpoint ||
                (a.name && state.restartingEndpoint === a.name);
              const isProbing =
                state.probingEndpoint === a.endpoint ||
                (a.name && state.probingEndpoint === a.name);
              const kStatus = a.kernel_status || "ready";
              const idleMins = a.idle_minutes ?? 0;
              const isIdleAlert = Boolean(a.is_idle_alert);
              const kPillClass = isIdleAlert
                ? "pill-danger"
                : kStatus === "busy"
                ? "pill-warn"
                : kStatus === "idle"
                ? "pill-ok"
                : "pill-muted";
              const idleSuffix =
                kStatus !== "busy" && idleMins >= 1 ? ` · ${idleMins}m` : "";
              const kLabel = isIdleAlert
                ? t(`已空闲 ${idleMins} 分钟 · 建议停机`, `Idle ${idleMins}m · Consider stopping`)
                : kStatus === "busy"
                ? t(`执行中${a.running_task ? ` · ${a.running_task}` : ""}`, `Busy${a.running_task ? ` · ${a.running_task}` : ""}`)
                : kStatus === "idle"
                ? t(`内核空闲${idleSuffix}`, `Kernel Idle${idleSuffix}`)
                : t(`已分配${idleSuffix}`, `Assigned${idleSuffix}`);
              const targetKey = a.name || a.endpoint;
              const isCopied = state.copiedKey === a.endpoint;

              const rtRate =
                a.rate_hourly !== null && a.rate_hourly !== undefined
                  ? `${a.rate_source === "live" ? "" : "~"}${a.rate_hourly.toFixed(2)} CU/hr`
                  : null;
              const regionText =
                a.specs?.location_label || a.specs?.zone || a.specs?.region || null;
              const countdownMins = a.idle_countdown_minutes ?? null;
              const keepAliveOn = Boolean(snap.keepalive?.enabled ?? snap.preferences?.keep_alive_enabled ?? true);
              const driveJob = a.drive_mount_job || state.driveMountJobs[a.endpoint] || null;
              const isDriveBusy = state.driveMountBusyEndpoint === a.endpoint;
              const isAwaitingDriveAuth =
                driveJob && !driveJob.finished && driveJob.status === "awaiting_auth";
              const isDriveMounting =
                driveJob &&
                !driveJob.finished &&
                (driveJob.status === "starting" || driveJob.status === "mounting");
              const driveMountedPath = a.drive_mounted || a.drive_info?.mount_path || null;
              const driveInfo = a.drive_info || null;
              const driveDfsReady = Boolean(snap.drive_auth?.ready);
              const driveTagText = driveMountedPath
                ? `${t("Drive 已挂载", "Drive Mounted")}${driveInfo?.read_only ? " (RO)" : ""}${
                    driveInfo?.drive_account &&
                    cloud.account_id &&
                    driveInfo.drive_account !== cloud.account_id
                      ? ` · ${driveInfo.drive_account.split("@")[0]}`
                      : ""
                  }`
                : "";

              const lease = a.lease || null;
              const leaseShard =
                lease && lease.shard_total > 1 ? ` [${lease.shard_index}/${lease.shard_total}]` : "";
              const leaseDesc = lease ? `${lease.owner}${leaseShard}` : "";

              return `
                <div class="runtime-card ${hardwareAccentClass(a.hardware)} ${isIdleAlert ? "runtime-card-idle-alert" : ""}">
                  <div class="runtime-head">
                    <div class="item-top">
                      <span class="hw-badge ${hardwareBadgeClass(a.hardware)}">${escapeHtml(a.hardware)}</span>
                      <span class="item-title">${escapeHtml(a.name || a.endpoint)}</span>
                      <span class="tag">${escapeHtml(a.shape)}</span>
                      ${rtRate ? `<span class="tag">${escapeHtml(rtRate)}</span>` : ""}
                      ${regionText ? `<span class="tag tag-region" title="${escapeHtml(t("云端机房地区", "Datacenter region"))}">${escapeHtml(regionText)}</span>` : ""}
                      ${driveMountedPath ? `<span class="tag tag-drive-mounted" title="${escapeHtml(t(`Google Drive 已挂载到 ${driveMountedPath}/MyDrive${driveInfo?.read_only ? "（只读）" : ""}`, `Google Drive mounted at ${driveMountedPath}/MyDrive${driveInfo?.read_only ? " (Read-Only)" : ""}`))}">${escapeHtml(driveTagText)}</span>` : ""}
                    </div>
                    <span class="pill ${kPillClass}">${escapeHtml(kLabel)}</span>
                  </div>

                  ${
                    isAwaitingDriveAuth && driveJob
                      ? `
                    <div class="drive-mount-bar">
                      <div class="drive-mount-text">
                        <strong>${escapeHtml(t("等待 Google Drive 授权确认", "Awaiting Google Drive Authorization"))}</strong>
                        <span>${t(
                          `已打开官方授权页，请选择 <code>${escapeHtml(driveJob.account_email || cloud.email || "当前账号")}</code> 点击「Continue / 允许」（无需复制代码），完成后点右侧按钮：`,
                          `Official auth page opened. Select <code>${escapeHtml(driveJob.account_email || cloud.email || "active account")}</code>, click Continue / Allow (no code to copy), then click Confirm:`
                        )}</span>
                      </div>
                      <div class="controls">
                        <button type="button" class="btn btn-primary btn-sm" data-confirm-drive="${escapeHtml(driveJob.job_id)}" data-drive-ep="${escapeHtml(a.endpoint)}" ${isDriveBusy ? "disabled" : ""}>
                          ${escapeHtml(isDriveBusy ? t("正在挂载...", "Mounting...") : t("我已允许，完成挂载", "I Allowed, Finish Mount"))}
                        </button>
                        ${
                          driveJob.auth_url
                            ? `<button type="button" class="btn btn-secondary btn-sm" data-reopen-drive-auth="${escapeHtml(driveJob.auth_url)}">${escapeHtml(t("重新打开授权页", "Reopen Auth"))}</button>`
                            : ""
                        }
                        <button type="button" class="btn btn-ghost btn-sm" data-cancel-drive="${escapeHtml(driveJob.job_id)}" data-drive-ep="${escapeHtml(a.endpoint)}" ${isDriveBusy ? "disabled" : ""}>${escapeHtml(t("取消", "Cancel"))}</button>
                      </div>
                    </div>
                  `
                      : isDriveMounting && driveJob
                      ? `
                    <div class="drive-mount-bar">
                      <div class="drive-mount-text">
                        <strong>${escapeHtml(t("正在挂载 Google Drive…", "Mounting Google Drive..."))}</strong>
                        <span>${escapeHtml(driveJob.message || t(`目标路径 ${driveJob.mount_path}`, `Mount path ${driveJob.mount_path}`))}</span>
                      </div>
                      <button type="button" class="btn btn-ghost btn-sm" data-cancel-drive="${escapeHtml(driveJob.job_id)}" data-drive-ep="${escapeHtml(a.endpoint)}" ${isDriveBusy ? "disabled" : ""}>${escapeHtml(t("取消", "Cancel"))}</button>
                    </div>
                  `
                      : ""
                  }

                  ${renderRuntimeSpecsPanel(a, Boolean(isProbing))}

                  <div class="runtime-meta">
                    <span class="meta-chip" title="Endpoint ID">
                      <code>${escapeHtml(a.endpoint)}</code>
                      <button class="icon-inline-btn" data-copy-ep="${escapeHtml(a.endpoint)}" title="${escapeHtml(t("复制 Endpoint", "Copy Endpoint"))}">
                        ${isCopied ? ICONS.check : ICONS.copy}
                      </button>
                    </span>
                    ${
                      a.runtime_name
                        ? `<span class="meta-chip" title="Public API v1beta runtime_name"><code>${escapeHtml(a.runtime_name)}</code></span>`
                        : ""
                    }
                    ${
                      lease
                        ? `<span class="lease-chip" title="${escapeHtml(lease.note || "Multi-Agent GPU Lease")}">
                            ${escapeHtml(t("租约", "Lease"))}: ${escapeHtml(leaseDesc)}${lease.remaining_minutes != null ? ` · ${lease.remaining_minutes}m` : ""}
                          </span>`
                        : ""
                    }
                    <span class="meta-chip">TTL ${escapeHtml(formatTtl(a.token_expires_in_seconds))}</span>
                    ${
                      countdownMins !== null
                        ? `<span class="meta-chip ${keepAliveOn ? "meta-chip-ka" : countdownMins <= 25 ? "meta-chip-warn" : ""}" title="${escapeHtml(t("Colab 约 90 分钟无活动会自动回收实例", "Colab reclaims idle VMs after ~90 minutes"))}">${escapeHtml(keepAliveOn ? t("4m 保活守护 · ", "4m Keep-Alive · ") : "")}${escapeHtml(t(`闲置倒计时 ${countdownMins}m / 90m`, `Idle ${countdownMins}m / 90m`))}</span>`
                        : ""
                    }
                    ${
                      a.last_execution
                        ? `<span class="meta-chip">${escapeHtml(t("最近", "Last"))}: ${escapeHtml(a.last_execution)}</span>`
                        : ""
                    }
                  </div>

                  ${renderRuntimeWatchdogPanel(a)}
                  ${renderRuntimeSshPanel(snap, a)}

                  <div class="runtime-actions">
                    ${
                      isStopping
                        ? `<span class="muted small">${escapeHtml(t("正在停止并释放云端实例...", "Stopping and releasing runtime..."))}</span>`
                        : isConfirming
                        ? `
                          <span class="tiny-label confirm-hint">${escapeHtml(
                            lease
                              ? t(
                                  `该实例正由 ${leaseDesc} 持有租约锁，确认强制停止并释放？（未保存的本地磁盘文件将丢失）`,
                                  `Leased by ${leaseDesc}. Force stop and release? (Unsaved disk files will be lost)`
                                )
                              : t(
                                  "确认释放该实例？（未保存的本地磁盘文件将丢失）",
                                  "Confirm stopping this runtime? (Unsaved local disk files will be lost)"
                                )
                          )}</span>
                          <div class="controls">
                            <button class="btn btn-danger btn-sm" data-confirm-stop="${escapeHtml(a.endpoint)}">${escapeHtml(
                              lease ? t("强制停止", "Force Stop") : t("确认停止", "Confirm Stop")
                            )}</button>
                            <button class="btn btn-ghost btn-sm" data-cancel-stop="1">${escapeHtml(t("取消", "Cancel"))}</button>
                          </div>
                        `
                        : isConfirmingRestart
                        ? `
                          <span class="tiny-label confirm-hint">${escapeHtml(
                            lease
                              ? t(
                                  `该实例正由 ${leaseDesc} 持有租约锁，确认强制重启内核？（将清空内存与显存变量）`,
                                  `Leased by ${leaseDesc}. Force restart kernel? (Clears RAM and VRAM state)`
                                )
                              : t("确认重启远程 Python 内核？", "Confirm restarting remote Python kernel?")
                          )}</span>
                          <div class="controls">
                            <button class="btn btn-danger btn-sm" data-confirm-restart="${escapeHtml(targetKey)}">${escapeHtml(t("强制重启", "Force Restart"))}</button>
                            <button class="btn btn-ghost btn-sm" data-cancel-restart="1">${escapeHtml(t("取消", "Cancel"))}</button>
                          </div>
                        `
                        : `
                          <div class="controls">
                            <button class="btn btn-secondary btn-sm" data-use-console="${escapeHtml(targetKey)}" title="${escapeHtml(t("在直连控制台运行代码", "Run code in console"))}">
                              ${ICONS.terminal}<span>${escapeHtml(t("控制台", "Console"))}</span>
                            </button>
                            <button class="btn btn-secondary btn-sm" data-open-terminal="${escapeHtml(targetKey)}" title="${escapeHtml(t("打开内嵌 xterm.js 交互式 SSH 终端 (nvtop/htop/tmux/vim)", "Open embedded xterm.js SSH terminal"))}">
                              <span>${escapeHtml(t("SSH 终端", "Terminal"))}</span>
                            </button>
                            <button class="btn btn-ghost btn-sm" data-open-files="${escapeHtml(targetKey)}" title="${escapeHtml(t("查看与编辑服务器文件", "Browse & edit remote files"))}">
                              ${ICONS.folder}<span>${escapeHtml(t("文件", "Files"))}</span>
                            </button>
                            ${
                              lease
                                ? `<button class="btn btn-ghost btn-sm" data-lease-release="${escapeHtml(a.endpoint)}" ${state.leaseBusyEndpoint === a.endpoint ? "disabled" : ""} title="${escapeHtml(t("释放多 Agent GPU 租约锁", "Release multi-agent GPU lease"))}">
                                    <span>${escapeHtml(t("释放租约", "Unlease"))}</span>
                                  </button>`
                                : `<button class="btn btn-ghost btn-sm" data-lease-acquire="${escapeHtml(a.endpoint)}" data-lease-session="${escapeHtml(targetKey)}" ${state.leaseBusyEndpoint === a.endpoint ? "disabled" : ""} title="${escapeHtml(t("为当前实例加多 Agent 租约锁（防止并发子 Agent 误停）", "Acquire GPU lease lock"))}">
                                    <span>${escapeHtml(t("加租约锁", "Lease"))}</span>
                                  </button>`
                            }
                            ${
                              driveMountedPath
                                ? `<button class="btn btn-ghost btn-sm" data-open-drive-files="${escapeHtml(targetKey)}" data-drive-path="${escapeHtml(`${driveMountedPath}/MyDrive`)}" title="${escapeHtml(t(`在文件浏览器打开 Google Drive (${driveMountedPath}/MyDrive)`, `Open Google Drive (${driveMountedPath}/MyDrive) in file browser`))}">
                                    ${ICONS.drive}<span>${escapeHtml(t("云盘", "Drive"))}</span>
                                  </button>
                                  <button class="btn btn-ghost btn-sm" data-heal-drive="${escapeHtml(targetKey)}" data-drive-ep="${escapeHtml(a.endpoint)}" ${isDriveBusy ? "disabled" : ""} title="${escapeHtml(t("检测 Google Drive FUSE 是否假死并原地自愈重挂（无需重启 GPU）", "Detect stalled Google Drive FUSE and remount in-place without restarting GPU"))}">
                                    <span>${escapeHtml(t("修复 FUSE", "Heal FUSE"))}</span>
                                  </button>
                                  <button class="btn btn-ghost btn-sm" data-unmount-drive="${escapeHtml(targetKey)}" data-drive-ep="${escapeHtml(a.endpoint)}" ${isDriveBusy ? "disabled" : ""} title="${escapeHtml(t("安全卸载 Google Drive 并关闭本地 Metadata 通道", "Safely unmount Google Drive"))}">
                                    <span>${escapeHtml(t("卸载 Drive", "Unmount"))}</span>
                                  </button>`
                                : `<button class="btn btn-ghost btn-sm" data-mount-drive="${escapeHtml(targetKey)}" data-drive-ep="${escapeHtml(a.endpoint)}" ${isDriveBusy || isAwaitingDriveAuth || isDriveMounting ? "disabled" : ""} title="${escapeHtml(driveDfsReady ? t("免浏览器秒挂 Google Drive 到 /content/drive", "Zero-browser mount Google Drive to /content/drive") : t("挂载 Google Drive 到 /content/drive", "Mount Google Drive to /content/drive"))}">
                                    ${ICONS.drive}<span>${escapeHtml(isDriveBusy || isDriveMounting ? t("挂载中...", "Mounting...") : isAwaitingDriveAuth ? t("待授权", "Auth Pending") : driveDfsReady ? t("秒挂 Drive", "Mount Drive") : t("挂载 Drive", "Mount Drive"))}</span>
                                  </button>
                                  ${
                                    driveDfsReady
                                      ? `<button class="btn btn-ghost btn-sm" data-mount-drive-ro="${escapeHtml(targetKey)}" data-drive-ep="${escapeHtml(a.endpoint)}" ${isDriveBusy || isAwaitingDriveAuth || isDriveMounting ? "disabled" : ""} title="${escapeHtml(t("以原生只读模式挂载 Google Drive（防止训练脚本或 Agent 误删数据）", "Mount Google Drive read-only (FUSE RO guard)"))}">
                                          <span>${escapeHtml(t("只读挂盘", "Mount RO"))}</span>
                                        </button>`
                                      : ""
                                  }`
                            }
                            <button class="btn btn-ghost btn-sm" data-wd-toggle="${escapeHtml(a.endpoint)}" title="${escapeHtml(t("配置云端自动停机看门狗 / 定时关机 / 消费上限（关软件仍生效）", "Configure cloud auto-stop watchdog / timer / spend cap"))}">
                              <span>${escapeHtml(t("看门狗", "Watchdog"))}</span>
                            </button>
                            <button class="btn btn-ghost btn-sm" data-ssh-toggle="${escapeHtml(a.endpoint)}" title="${escapeHtml(t("OpenSSH ControlMaster 直连与本地端口转发 (TensorBoard / Gradio / vLLM / ComfyUI)", "OpenSSH ControlMaster & local port forwarding"))}">
                              <span>${escapeHtml(t("SSH/转发", "SSH/Ports"))}</span>
                            </button>
                            <button class="btn btn-ghost btn-sm" data-inspect-runtime="${escapeHtml(targetKey)}" ${isProbing ? "disabled" : ""} title="${escapeHtml(t("检测实时显存 / 内存 / 磁盘占用", "Probe live VRAM / RAM / Disk"))}">
                              ${ICONS.chip}<span>${escapeHtml(isProbing ? t("检测中...", "Probing...") : t("刷新硬件", "Probe"))}</span>
                            </button>
                            <button class="btn btn-ghost btn-sm" data-restart-kernel="${escapeHtml(targetKey)}" ${isRestarting ? "disabled" : ""} title="${escapeHtml(t("重启远程 Python 内核", "Restart remote Python kernel"))}">
                              ${escapeHtml(isRestarting ? t("重启中...", "Restarting...") : t("重启内核", "Restart"))}
                            </button>
                            ${
                              a.web_url
                                ? `<button class="btn btn-ghost btn-sm" data-open-web="${escapeHtml(a.web_url)}" title="${escapeHtml(t("在浏览器挂载打开同一实例", "Attach Colab Web UI to this VM"))}">${ICONS.external}<span>${escapeHtml(t("网页", "Web"))}</span></button>`
                                : ""
                            }
                          </div>
                          <button class="btn btn-outline-danger btn-sm" data-ask-stop="${escapeHtml(a.endpoint)}">
                            ${ICONS.stop}<span>${escapeHtml(t("停止", "Stop"))}</span>
                          </button>
                        `
                    }
                  </div>
                </div>
              `;
            })
            .join("")}
        </div>`;

  const pm = cloud.pricing_meta;
  const pricingSourceLabel = pm?.source === "remote" ? t("远端同步", "Remote") : t("内置参考", "Bundled");
  const observedNote =
    pm?.observed_count && pm.observed_count > 0
      ? t(` · ${pm.observed_count} 项实测`, ` · ${pm.observed_count} live`)
      : "";
  const syncedLabel = pm?.models_synced_at
    ? formatLocalTime(pm.models_synced_at)
    : formatLocalTime(snap.updated_at);

  const ineligibleHtml =
    cloud.ineligible_gpus && cloud.ineligible_gpus.length > 0
      ? `<div class="ineligible-row tiny-label">${escapeHtml(t("当前套餐暂不可用：", "Ineligible on current plan: "))}${cloud.ineligible_gpus
          .map((g) => {
            const r = getHardwareRef(snap, g);
            const rt = formatModelRate(r, false);
            return `${escapeHtml(g)}${rt.rate !== null ? ` (${rt.text})` : ""}`;
          })
          .join(" · ")}</div>`
      : "";

  const gpuCount = hwOpts.filter((o) => o.group === "gpu").length;
  const tpuCount = hwOpts.filter((o) => o.group === "tpu").length;
  const cpuCount = hwOpts.filter((o) => o.group === "cpu").length;
  const filteredHwOpts =
    state.pricingFilter === "all"
      ? hwOpts
      : hwOpts.filter((o) => o.group === state.pricingFilter);

  const pricingSection = `
    <div class="pricing-section">
      <div class="pricing-head">
        <div class="item-top">
          <span class="pricing-title">${escapeHtml(t("可用机型与计费", "Hardware & Pricing"))}</span>
          <span class="count-badge">${filteredHwOpts.length}</span>
          <span class="tiny-label">${escapeHtml(pricingSourceLabel)}${escapeHtml(observedNote)} · ${escapeHtml(t(`自动刷新 (${pm?.auto_refresh_hours ?? 12}h)`, `Auto-sync (${pm?.auto_refresh_hours ?? 12}h)`))} · ${escapeHtml(syncedLabel)}</span>
        </div>
        <div class="controls">
          <div class="segmented-mini" role="tablist" aria-label="${escapeHtml(t("按类型筛选机型", "Filter hardware"))}">
            <button type="button" class="seg-mini-btn ${state.pricingFilter === "all" ? "seg-mini-active" : ""}" data-pricing-filter="all">${escapeHtml(t("全部", "All"))}</button>
            ${gpuCount > 0 ? `<button type="button" class="seg-mini-btn ${state.pricingFilter === "gpu" ? "seg-mini-active" : ""}" data-pricing-filter="gpu">GPU (${gpuCount})</button>` : ""}
            ${tpuCount > 0 ? `<button type="button" class="seg-mini-btn ${state.pricingFilter === "tpu" ? "seg-mini-active" : ""}" data-pricing-filter="tpu">TPU (${tpuCount})</button>` : ""}
            ${cpuCount > 0 ? `<button type="button" class="seg-mini-btn ${state.pricingFilter === "cpu" ? "seg-mini-active" : ""}" data-pricing-filter="cpu">CPU</button>` : ""}
          </div>
          <button id="btn-refresh-pricing" class="btn btn-ghost btn-sm ${state.isRefreshingPricing ? "is-spinning" : ""}" ${state.isRefreshingPricing ? "disabled" : ""} title="${escapeHtml(t("立即从 Colab 与远端同步最新机型及计费速率", "Sync latest hardware specs and rates"))}">
            ${ICONS.refresh}<span>${escapeHtml(state.isRefreshingPricing ? t("刷新中...", "Syncing...") : t("同步费率", "Sync"))}</span>
          </button>
        </div>
      </div>
      <div class="pricing-grid-v2">
        ${filteredHwOpts
          .map((o) => {
            const ref = getHardwareRef(snap, o.value);
            const archMeta = getHardwareArchMeta(o.value);
            const stdInfo = formatModelRate(ref, false);
            const hmInfo = formatModelRate(ref, true);
            const hasDistinctHm =
              ref.supports_high_mem &&
              ref.rate_high_mem != null &&
              ref.rate_standard != null &&
              Math.abs(ref.rate_high_mem - ref.rate_standard) >= 0.01;
            const estH =
              balance !== null && stdInfo.rate !== null && stdInfo.rate > 0
                ? t(`约 ${(balance / stdInfo.rate).toFixed(0)}h`, `~${(balance / stdInfo.rate).toFixed(0)}h`)
                : "";
            const isAnyLive =
              ref.rate_standard_source === "live" || ref.rate_high_mem_source === "live";
            const srcTip = isAnyLive
              ? t("已按本账号实际运行记录校准", "Calibrated from live account billing")
              : t("~ 表示参考估算值，实际运行该机型后会自动校准为实测费率", "~ indicates reference rate; auto-calibrated once run");

            const heroPriceHtml =
              stdInfo.rate === null
                ? `<span class="pc-price-num">${escapeHtml(t("待实测", "TBD"))}</span>`
                : `<span class="pc-price-num">${stdInfo.isLive ? "" : "<span class=\"pc-tilde\">~</span>"}${stdInfo.rate.toFixed(2)}</span><span class="pc-price-unit"> CU/hr</span>`;

            const subMetaLine = hasDistinctHm
              ? `${t("高内存", "Hi-RAM")} ${hmInfo.isLive ? "" : "~"}${hmInfo.rate !== null ? `${hmInfo.rate.toFixed(2)}/hr` : "--"}${estH ? ` · ${estH}` : ""}`
              : `${estH ? `${estH}${t(" 可用", " left")}` : ref.ram_standard}${ref.ram_standard && estH && ref.ram_standard !== t("固定高内存", "Fixed High-RAM") && ref.ram_standard !== "Fixed High-RAM" ? ` · ${ref.ram_standard} RAM` : ""}`;

            const vramDisp = archMeta.vramShort || ref.vram;
            const canSnipe = o.group !== "cpu";

            return `
              <div class="pricing-card-v2" title="${escapeHtml(`${o.label} · ${ref.note}; ${srcTip}`)}">
                <div class="pc-head">
                  <div class="pc-title-wrap">
                    <span class="pc-model">${escapeHtml(o.label)}</span>
                    <span class="pc-arch-pill">${escapeHtml(archMeta.arch)}</span>
                  </div>
                  <span class="pc-src-pill ${isAnyLive ? "pc-src-live" : ""}">
                    ${isAnyLive ? `<span class="pc-live-dot"></span>` : ""}
                    ${escapeHtml(isAnyLive ? t("实测", "Live") : t("参考", "Est."))}
                  </span>
                </div>

                <div class="pc-spec-line">
                  <span class="pc-vram">${escapeHtml(vramDisp)}</span>
                  <span class="pc-ram-hint">${escapeHtml(ref.supports_high_mem ? t("标准 / 高内存", "Std / Hi-RAM") : ref.ram_standard)}</span>
                </div>

                <div class="pc-spark-wrap">
                  ${renderPricingSparkline(snap, o.value)}
                </div>

                <div class="pc-foot">
                  <div class="pc-price-col">
                    <div class="pc-price-main">${heroPriceHtml}</div>
                    <div class="pc-price-sub">${escapeHtml(subMetaLine)}</div>
                  </div>
                  <div class="pc-actions">
                    ${
                      canSnipe
                        ? `<button type="button" class="btn btn-ghost btn-xs pc-btn-snipe" data-quick-snipe-hw="${escapeHtml(o.value)}" title="${escapeHtml(t(`前往排队抢 ${o.label}`, `Queue sniper for ${o.label}`))}">${escapeHtml(t("抢卡", "Snipe"))}</button>`
                        : ""
                    }
                    <button type="button" class="btn btn-card-launch btn-xs" data-open-create-hw="${escapeHtml(o.value)}">${escapeHtml(t("启动", "Launch"))}</button>
                  </div>
                </div>
              </div>
            `;
          })
          .join("")}
      </div>
      ${ineligibleHtml}
    </div>
  `;

  const nextExp = cloud.renewal?.next_expiring || null;
  let expiryInlineHtml = "";
  if (nextExp && nextExp.units > 0) {
    const expTone =
      nextExp.days_until_expiry <= 7
        ? "expiry-danger"
        : nextExp.days_until_expiry <= 14
        ? "expiry-warn"
        : "expiry-normal";
    const shortDate = nextExp.expires_at.slice(5);
    const srcWord = nextExp.source === "recorded" ? t("实录", "recorded") : t("90天推算", "90d est.");
    const tip = t(
      `该批次于 ${nextExp.granted_at} 发放，90 天后（${nextExp.expires_at}）过期；Colab 按先进先出（FIFO）优先消耗较早批次（${srcWord}）`,
      `Granted ${nextExp.granted_at}, expires in 90d (${nextExp.expires_at}); Colab consumes oldest batches first (FIFO, ${srcWord})`
    );
    expiryInlineHtml = `
      <span class="expiry-inline ${expTone}" title="${escapeHtml(tip)}">
        ${escapeHtml(
          t(
            `${nextExp.units.toFixed(1)} CU · ${nextExp.days_until_expiry}天后过期${nextExp.source === "estimated" ? "(估)" : ""}`,
            `${nextExp.units.toFixed(1)} CU · exp ${nextExp.days_until_expiry}d${nextExp.source === "estimated" ? " est" : ""}`
          )
        )}
      </span>
    `;
  } else if (balance !== null && balance > 0) {
    expiryInlineHtml = `<button id="btn-inline-set-billing" class="expiry-inline expiry-link">${escapeHtml(t("设置发放日以估算过期", "Set grant day for expiry"))}</button>`;
  }

  const alerts = snap.alerts;
  const alertItems: string[] = [];
  if (alerts?.low_balance?.active && alerts.low_balance.balance !== null) {
    alertItems.push(`
      <div class="alert-banner alert-danger">
        <div class="alert-banner-text">
          ${ICONS.alert}
          <span>${t(
            `<strong>余额预警：</strong>当前仅剩 <strong>${alerts.low_balance.balance.toFixed(2)} CU</strong>（≤ 预警阈值 ${alerts.low_balance.threshold} CU）`,
            `<strong>Low Balance:</strong> Only <strong>${alerts.low_balance.balance.toFixed(2)} CU</strong> remaining (≤ ${alerts.low_balance.threshold} CU threshold)`
          )}</span>
        </div>
        <button id="btn-alert-settings" class="link-btn">${escapeHtml(t("调整阈值", "Threshold"))}</button>
      </div>
    `);
  }
  for (const idleItem of alerts?.idle_runtimes || []) {
    const lbl = idleItem.name || idleItem.endpoint;
    const rateNote =
      idleItem.rate_hourly != null && idleItem.rate_hourly > 0
        ? t(`（约 ${idleItem.rate_hourly.toFixed(2)} CU/hr 计费中）`, ` (~${idleItem.rate_hourly.toFixed(2)} CU/hr billing)`)
        : "";
    alertItems.push(`
      <div class="alert-banner alert-warn">
        <div class="alert-banner-text">
          ${ICONS.alert}
          <span>${t(
            `<strong>闲置提醒：</strong><code>${escapeHtml(lbl)}</code> (${escapeHtml(idleItem.hardware)}) 已空闲 <strong>${idleItem.idle_minutes} 分钟</strong>${escapeHtml(rateNote)}`,
            `<strong>Idle Alert:</strong> <code>${escapeHtml(lbl)}</code> (${escapeHtml(idleItem.hardware)}) idle for <strong>${idleItem.idle_minutes}m</strong>${escapeHtml(rateNote)}`
          )}</span>
        </div>
        <button class="btn btn-outline-danger btn-sm" data-ask-stop="${escapeHtml(idleItem.endpoint)}">${escapeHtml(t("停止实例", "Stop"))}</button>
      </div>
    `);
  }
  const alertsHtml =
    alertItems.length > 0
      ? `<div class="alerts-stack">${alertItems.join("")}</div>`
      : "";

  return `
    <section class="card">
      <div class="card-head">
        <div class="account-chip">
          <span class="avatar">${escapeHtml(avatarLetter)}</span>
          <div>
            <div class="card-title">${escapeHtml(t("算力配额概览", "Compute Quota Overview"))}</div>
            <div class="tiny-label">${escapeHtml(cloud.account_label ? `${cloud.account_label} · ${email}` : email)}</div>
          </div>
        </div>
        <span class="tiny-label">${escapeHtml(state.pollIntervalSeconds > 0 ? t(`自动 ${state.pollIntervalSeconds}s`, `Auto ${state.pollIntervalSeconds}s`) : t("手动刷新", "Manual"))}</span>
      </div>

      ${cloud.error ? `<div class="inline-error">${escapeHtml(cloud.error)}</div>` : ""}
      ${alertsHtml}

      <div class="kpi-grid kpi-grid-komodo">
        <div class="kpi kpi-komodo">
          <div class="kpi-label-row">
            <span class="kpi-label">${escapeHtml(t("可用余额", "Available Balance"))}</span>
            ${expiryInlineHtml || `<span class="tiny-label">${escapeHtml(t("90天有效", "90d batch"))}</span>`}
          </div>
          <div class="kpi-balance-main">
            <div class="kpi-value ${balanceTone}">
              ${balance !== null ? `${balance.toFixed(2)}<span class="kpi-unit"> CU</span>` : "--"}
            </div>
            <span class="kpi-pct-tag">${balance !== null ? `${Math.min(100, Math.round(balancePct))}%` : "--"}</span>
          </div>
          <div class="progress-track progress-track-komodo" aria-hidden="true">
            <div class="progress-fill progress-fill-komodo ${balance !== null && balance < 5 ? "tone-danger" : balance !== null && balance < 25 ? "tone-warn" : ""}" style="width: ${balancePct.toFixed(1)}%"></div>
          </div>
          <div class="kpi-sub">${escapeHtml(est !== null && est !== undefined ? t(`按当前速率约可用 ${est} 小时`, `~${est}h left at current rate`) : t("无持续扣费 · 按需计费", "No active burn · pay as you go"))}</div>
        </div>

        <div class="kpi kpi-komodo ${rate && rate > 0 ? "kpi-burning" : ""}">
          <div class="kpi-label-row">
            <span class="kpi-label">${escapeHtml(t("当前消耗速率", "Burn Rate"))}</span>
            <span class="kpi-dot-state ${rate && rate > 0 ? "dot-warn" : "dot-ok"}">${escapeHtml(rate && rate > 0 ? t("计费中", "Billing") : t("待机", "Idle"))}</span>
          </div>
          <div class="kpi-value ${rateTone}">
            ${rate !== null ? `${rate.toFixed(2)}<span class="kpi-unit"> CU/hr</span>` : "--"}
          </div>
          ${
            rate && rate > 0
              ? `<div class="kpi-inline-metric">
                  <span class="kpi-slot-chip kpi-slot-warn">${escapeHtml(t(`预计 24h 约 ${(rate * 24).toFixed(1)} CU`, `Est. ${(rate * 24).toFixed(1)} CU / 24h`))}</span>
                </div>`
              : `<div class="kpi-inline-metric">
                  <span class="kpi-slot-chip kpi-slot-neutral">${escapeHtml(
                    t(
                      `今日 ${(snap.ledger?.today_cu ?? 0).toFixed(2)} CU · 7天 ${(snap.ledger?.days_7_cu ?? 0).toFixed(2)} CU`,
                      `Today ${(snap.ledger?.today_cu ?? 0).toFixed(2)} · 7d ${(snap.ledger?.days_7_cu ?? 0).toFixed(2)} CU`
                    )
                  )}</span>
                </div>`
          }
          <div class="kpi-sub">${escapeHtml(rate && rate > 0 ? t("闲置期间也会按时计费", "Bills continuously while active") : t("零消耗待机中", "0 CU/hr standby"))}</div>
        </div>

        <div class="kpi kpi-komodo">
          <div class="kpi-label-row">
            <span class="kpi-label">${escapeHtml(t("活跃云端实例", "Active Runtimes"))}</span>
            <span class="tiny-label">${escapeHtml(activeHwSummary)}</span>
          </div>
          <div class="kpi-value">${count}<span class="kpi-unit"> ${escapeHtml(t("台", "active"))}</span></div>
          <div class="kpi-runtime-slots">
            ${
              cloud.assignments.length === 0
                ? `<span class="kpi-slot-chip kpi-slot-neutral"><span class="kpi-slot-dot"></span>${escapeHtml(t("暂无运行实例 · 可从下方启动", "No active VMs · launch below"))}</span>`
                : `${cloud.assignments
                    .slice(0, 3)
                    .map((a) => {
                      const rHr = typeof a.rate_hourly === "number" && a.rate_hourly > 0 ? ` · ${a.rate_hourly.toFixed(2)}/hr` : "";
                      return `<span class="kpi-slot-chip kpi-slot-live"><span class="kpi-slot-dot kpi-slot-dot-live"></span><strong>${escapeHtml(a.hardware)}</strong>${escapeHtml(rHr)}</span>`;
                    })
                    .join("")}${
                    cloud.assignments.length > 3
                      ? `<span class="kpi-slot-chip kpi-slot-neutral">+${cloud.assignments.length - 3}</span>`
                      : ""
                  }`
            }
          </div>
          <div class="kpi-sub">${escapeHtml(snap.keepalive?.enabled ? t("4m 后台静默保活已开启", "4m background keep-alive ON") : t("后台保活已关闭", "Keep-alive OFF"))}</div>
        </div>
      </div>

      ${renderRenewalBar(snap)}

      <div class="hub-status-strip">
        <div class="hub-strip-left">
          <button id="btn-toggle-keepalive" class="ka-capsule ${snap.keepalive?.enabled ? "ka-on" : "ka-off"}" ${state.keepAliveBusy ? "disabled" : ""} title="${escapeHtml(t("关窗后仍每 4 分钟跨账号静默发送 WebSocket 心跳防 90m 断连", "Sends silent 4-min WebSocket heartbeats across accounts to prevent 90m timeout"))}">
            <span class="pulse-dot ${snap.keepalive?.enabled ? "pulse-ok" : ""}"></span>
            <span>${escapeHtml(snap.keepalive?.enabled ? t("4m 后台保活已开", "4m Keep-Alive ON") : t("4m 后台保活已关", "4m Keep-Alive OFF"))}</span>
          </button>
          <button id="btn-ping-keepalive" class="btn btn-ghost btn-sm" ${state.keepAliveBusy ? "disabled" : ""}>
            ${escapeHtml(state.keepAliveBusy ? t("心跳中...", "Pinging...") : t("立即保活", "Ping Now"))}
          </button>
          <span class="tiny-label">
            ${escapeHtml(t(`累计 ${snap.keepalive?.runs ?? 0} 次`, `Runs: ${snap.keepalive?.runs ?? 0}`))}${snap.keepalive?.last_ok_at ? ` · ${escapeHtml(t("最近", "Last"))} ${escapeHtml(formatLocalTime(snap.keepalive.last_ok_at))}` : ""}
          </span>
        </div>
        <div class="hub-strip-right">
          ${
            snap.public_api?.ready
              ? `<span class="meta-chip" title="Colab Public API v1beta (${escapeHtml(snap.public_api.quota_project_id)})">API: v1beta</span>`
              : ""
          }
          ${
            snap.watchdog?.quiet_hours?.enabled
              ? `<span class="meta-chip ${snap.watchdog.quiet_hours.active_now ? "meta-chip-warn" : ""}" title="${escapeHtml(t("静默时段自动清场", "Quiet Hours Auto-Sweep"))}">${escapeHtml(t("静默", "Quiet"))} ${escapeHtml(snap.watchdog.quiet_hours.start)}–${escapeHtml(snap.watchdog.quiet_hours.end)}</span>`
              : ""
          }
          <button id="btn-strip-proxy" class="meta-chip meta-chip-btn" title="${escapeHtml(t("点击查看或配置代理路由", "Configure proxy routing"))}">
            ${escapeHtml(t("路由", "Proxy"))}: ${escapeHtml(
              snap.proxy?.effective_mode === "direct" && snap.proxy?.tun_detected && snap.proxy?.tun_interface
                ? `TUN (${snap.proxy.tun_interface})`
                : snap.proxy?.effective_mode === "auto_local"
                ? t("自动免 TUN", "Auto Local")
                : snap.proxy?.effective_mode || "direct"
            )}${snap.proxy?.effective_display_url ? ` (${escapeHtml(snap.proxy.effective_display_url)})` : ""}
          </button>
          <button id="btn-goto-sniper" class="btn btn-secondary btn-sm">
            ${
              snap.web_sniper?.paused_human
                ? `<span class="pulse-dot pulse-warn"></span>${escapeHtml(t("需人工验证", "Action Needed"))}`
                : snap.web_sniper?.watching
                ? `<span class="pulse-dot pulse-warn"></span>${escapeHtml(t(`网页监听中 (${snap.web_sniper.checks})`, `Web Watch (${snap.web_sniper.checks})`))}`
                : snap.sniper?.running
                ? `<span class="pulse-dot pulse-warn"></span>${escapeHtml(t(`抢卡中 (${snap.sniper.attempts})`, `Sniping (${snap.sniper.attempts})`))}`
                : escapeHtml(t("排队抢卡 →", "GPU Sniper →"))
            }
          </button>
        </div>
      </div>

      ${pricingSection}
    </section>

    <section class="card">
      <div class="card-head">
        <div class="item-top">
          <span class="card-title">${escapeHtml(t("云端服务器", "Cloud Runtimes"))}</span>
          <span class="count-badge">${cloud.assignments.length}</span>
        </div>
        <button id="btn-toggle-create" class="btn btn-primary btn-sm" ${state.creatingRuntime ? "disabled" : ""}>
          ${state.showCreateForm ? escapeHtml(t("收起配置", "Close Form")) : `${ICONS.plus}<span>${escapeHtml(t("新建服务器", "New Runtime"))}</span>`}
        </button>
      </div>
      ${createFormHtml}
      ${runtimesHtml}
    </section>

    ${renderCuLedgerCard(snap)}
  `;
}

function renderCuLedgerCard(snap: Snapshot): string {
  const ledger = snap.ledger;
  if (!ledger) return "";

  const trend = ledger.daily_trend || [];
  const maxCu = Math.max(1, ...trend.map((d) => d.cu || 0));
  const W = 760;
  const H = 116;
  const padL = 34;
  const padR = 10;
  const padT = 8;
  const padB = 18;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const barW = trend.length > 0 ? Math.max(12, Math.min(34, plotW / trend.length - 12)) : 22;

  const gridLines = [0, 0.5, 1].map((frac) => {
    const y = padT + plotH * (1 - frac);
    const val = (maxCu * frac).toFixed(maxCu >= 10 ? 0 : 1);
    return `
      <line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="currentColor" stroke-opacity="0.09" stroke-dasharray="${frac === 0 ? "" : "3 3"}" />
      <text x="${padL - 5}" y="${(y + 3).toFixed(1)}" text-anchor="end" font-size="9" font-family="ui-monospace,monospace" fill="currentColor" opacity="0.45">${val}</text>
    `;
  }).join("");

  const barsSvg = trend
    .map((d, idx) => {
      const slot = plotW / Math.max(1, trend.length);
      const x = padL + idx * slot + (slot - barW) / 2;
      const actH = Math.max(0, ((d.active_cu || 0) / maxCu) * plotH);
      const idlH = Math.max(0, ((d.idle_cu || 0) / maxCu) * plotH);
      const totalH = actH + idlH;
      const yIdl = padT + plotH - totalH;
      const yAct = padT + plotH - actH;
      const showLbl = idx === 0 || idx === trend.length - 1 || idx % 3 === 0;
      const tipText = t(
        `${d.date}: 总计 ${d.cu.toFixed(2)} CU (活跃 ${d.active_cu.toFixed(2)} / 闲置 ${d.idle_cu.toFixed(2)}, ${d.sessions} 会话)`,
        `${d.date}: Total ${d.cu.toFixed(2)} CU (Active ${d.active_cu.toFixed(2)} / Idle ${d.idle_cu.toFixed(2)}, ${d.sessions} session(s))`
      );
      return `
        <g>
          <title>${escapeHtml(tipText)}</title>
          ${idlH > 0.4 ? `<rect x="${x.toFixed(1)}" y="${yIdl.toFixed(1)}" width="${barW.toFixed(1)}" height="${idlH.toFixed(1)}" rx="2.5" fill="#a1a1aa" opacity="0.7" />` : ""}
          ${actH > 0.4 ? `<rect x="${x.toFixed(1)}" y="${yAct.toFixed(1)}" width="${barW.toFixed(1)}" height="${actH.toFixed(1)}" rx="2.5" fill="#e37400" />` : ""}
          ${totalH <= 0.4 ? `<rect x="${x.toFixed(1)}" y="${(padT + plotH - 2).toFixed(1)}" width="${barW.toFixed(1)}" height="2" rx="1" fill="currentColor" opacity="0.14" />` : ""}
          ${showLbl ? `<text x="${(x + barW / 2).toFixed(1)}" y="${(H - 4).toFixed(1)}" text-anchor="middle" font-size="9" font-family="ui-monospace,monospace" fill="currentColor" opacity="0.5">${escapeHtml(d.label)}</text>` : ""}
        </g>
      `;
    })
    .join("");

  const stopLabels: Record<string, string> = {
    running: t("运行中", "Running"),
    manual: t("手动停止", "Manual Stop"),
    web_disconnect: t("网页断开", "Web Disconnect"),
    cost_breaker: t("成本熔断", "Cost Breaker"),
    spending_cap: t("消费上限", "Spend Cap"),
    balance_floor: t("余额底线", "Balance Floor"),
    watchdog_deadline: t("定时关机", "Watchdog Timer"),
    watchdog_idle: t("闲置自停", "Idle Auto-Stop"),
    quiet_hours: t("静默时段", "Quiet Hours"),
    auto_stop: t("任务自停", "Auto-Stop"),
    reclaimed_or_external: t("外部/回收", "External / Reclaimed"),
  };

  const precisionLabels: Record<string, string> = {
    exact_colabhub: t("ColabHub 精确", "Exact"),
    exact_web: t("Web 精确", "Web Exact"),
    exact_jupyter: t("Jupyter 精确", "Jupyter Exact"),
  };

  const formatDur = (secRaw: number) => {
    const sec = Math.max(0, Math.round(secRaw || 0));
    if (sec < 60) return `${sec}s`;
    const mins = Math.floor(sec / 60);
    const remS = sec % 60;
    if (mins < 60) return remS > 0 && mins < 10 ? `${mins}m ${remS}s` : `${mins}m`;
    const h = Math.floor(mins / 60);
    const remM = mins % 60;
    return `${h}h ${remM}m`;
  };

  const formatRangeTs = (startIso: string, endIso: string) => {
    const fmtOne = (iso: string, withDate: boolean) => {
      if (!iso) return "—";
      const d = new Date(iso);
      if (Number.isNaN(d.getTime())) return iso.slice(0, 19);
      const pad = (n: number) => String(n).padStart(2, "0");
      const hhmmss = `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
      return withDate ? `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hhmmss}` : hhmmss;
    };
    const sameDay =
      Boolean(startIso && endIso) &&
      new Date(startIso).toDateString() === new Date(endIso).toDateString();
    return `${fmtOne(startIso, true)} → ${fmtOne(endIso, !sameDay)}`;
  };

  const sessions = ledger.recent_sessions || [];
  const totalCount =
    ledger.archive_total != null ? ledger.archive_total : sessions.length;

  let historyHtml = "";
  if (state.showLedgerHistory) {
    const rows = state.ledgerHistoryLoadedOnce ? state.ledgerHistoryEntries : sessions;
    const byHw = state.ledgerHistoryLoadedOnce
      ? state.ledgerHistoryByHw
      : ledger.archive_by_hardware || {};
    const hwList = Object.keys(byHw);
    const accts = state.ledgerHistoryAccounts || [];
    const tot = state.ledgerHistoryTotals;
    const totalArch = state.ledgerHistoryLoadedOnce
      ? state.ledgerHistoryTotalArchived
      : totalCount;
    const totalMatch = state.ledgerHistoryLoadedOnce
      ? state.ledgerHistoryTotalMatched
      : rows.length;
    const archPath = state.ledgerHistoryFilePath || ledger.archive_file_path || "";

    const hwChipsHtml = `
      <div class="sniper-archive-chips">
        <button
          type="button"
          class="preset-chip ${!state.ledgerHistoryHw ? "sniper-chip-active" : ""}"
          data-ledger-hw=""
        >${escapeHtml(t(`全部机型 (${totalArch})`, `All (${totalArch})`))}</button>
        ${hwList
          .map(
            (chip) => `
          <button
            type="button"
            class="preset-chip ${state.ledgerHistoryHw === chip ? "sniper-chip-active" : ""}"
            data-ledger-hw="${escapeHtml(chip)}"
          >${escapeHtml(`${chip} (${byHw[chip] || 0})`)}</button>`
          )
          .join("")}
      </div>
    `;

    const filterBarHtml = `
      <div class="usage-filter-bar">
        ${
          accts.length > 1
            ? `<select id="ledger-filter-account" class="select-input select-xs" aria-label="${escapeHtml(t("按账号筛选", "Filter by account"))}">
                <option value="" ${!state.ledgerHistoryAccount ? "selected" : ""}>${escapeHtml(t("全部账号", "All accounts"))}</option>
                ${accts
                  .map(
                    (a) =>
                      `<option value="${escapeHtml(a)}" ${state.ledgerHistoryAccount === a ? "selected" : ""}>${escapeHtml(a)}</option>`
                  )
                  .join("")}
              </select>`
            : ""
        }
        <select id="ledger-filter-reason" class="select-input select-xs" aria-label="${escapeHtml(t("按停机原因筛选", "Filter by stop reason"))}">
          <option value="" ${!state.ledgerHistoryReason ? "selected" : ""}>${escapeHtml(t("全部停机原因", "All stop reasons"))}</option>
          ${Object.entries(stopLabels)
            .map(
              ([k, lbl]) =>
                `<option value="${escapeHtml(k)}" ${state.ledgerHistoryReason === k ? "selected" : ""}>${escapeHtml(lbl)}</option>`
            )
            .join("")}
        </select>
        <div class="usage-date-presets">
          <button type="button" class="preset-chip ${!state.ledgerHistoryDateFrom && !state.ledgerHistoryDateTo ? "sniper-chip-active" : ""}" data-ledger-date-preset="all">${escapeHtml(t("全部", "All"))}</button>
          <button type="button" class="preset-chip" data-ledger-date-preset="today">${escapeHtml(t("今天", "Today"))}</button>
          <button type="button" class="preset-chip" data-ledger-date-preset="7d">${escapeHtml(t("近7天", "7d"))}</button>
          <button type="button" class="preset-chip" data-ledger-date-preset="30d">${escapeHtml(t("近30天", "30d"))}</button>
        </div>
        <input id="ledger-date-from" type="date" class="text-input input-xs usage-date-input" value="${escapeHtml(state.ledgerHistoryDateFrom)}" title="${escapeHtml(t("起始日期", "From date"))}" />
        <span class="tiny-label">–</span>
        <input id="ledger-date-to" type="date" class="text-input input-xs usage-date-input" value="${escapeHtml(state.ledgerHistoryDateTo)}" title="${escapeHtml(t("结束日期", "To date"))}" />
        <input id="ledger-search-input" type="text" class="text-input input-xs usage-search-input" value="${escapeHtml(state.ledgerHistorySearch)}" placeholder="${escapeHtml(t("搜会话 / GPU型号 / 地区...", "Search session / GPU / region..."))}" />
        <button id="btn-ledger-apply" type="button" class="btn btn-secondary btn-xs" ${state.ledgerHistoryLoading ? "disabled" : ""}>${escapeHtml(state.ledgerHistoryLoading ? t("查询中...", "Loading...") : t("查询", "Filter"))}</button>
        <button id="btn-ledger-export-csv" type="button" class="btn btn-secondary btn-xs" ${state.ledgerHistoryExporting ? "disabled" : ""}>${escapeHtml(t("导出 CSV", "Export CSV"))}</button>
        <button id="btn-ledger-export-json" type="button" class="btn btn-secondary btn-xs" ${state.ledgerHistoryExporting ? "disabled" : ""}>${escapeHtml(t("导出 JSON", "Export JSON"))}</button>
      </div>
    `;

    const totalsStripHtml = `
      <div class="usage-totals-strip">
        <span class="tiny-label">
          ${
            tot
              ? escapeHtml(
                  t(
                    `匹配 ${totalMatch} / 全量 ${totalArch} 条 · 累计 ${formatDur(tot.duration_seconds)} · 实耗 ${tot.spent_cu.toFixed(2)} CU (活跃 ${tot.active_cu.toFixed(2)} / 闲置 ${tot.idle_cu.toFixed(2)})`,
                    `Matched ${totalMatch} / ${totalArch} · Total ${formatDur(tot.duration_seconds)} · ${tot.spent_cu.toFixed(2)} CU (Active ${tot.active_cu.toFixed(2)} / Idle ${tot.idle_cu.toFixed(2)})`
                  )
                )
              : escapeHtml(t(`全量归档 ${totalArch} 条（永不截断）`, `Full archive: ${totalArch} session(s) (unlimited)`))
          }
        </span>
        <div class="item-top">
          ${
            state.ledgerHistoryLastExportPath
              ? `<button id="btn-copy-ledger-export" type="button" class="link-btn">${escapeHtml(
                  state.copiedKey === "ledger_export"
                    ? t("已复制导出路径", "Export path copied")
                    : t("复制导出文件路径", "Copy export path")
                )}</button>`
              : ""
          }
          ${
            archPath
              ? `<button id="btn-copy-ledger-archive" type="button" class="link-btn">${escapeHtml(
                  state.copiedKey === "ledger_archive"
                    ? t("已复制归档路径", "Archive path copied")
                    : t("复制归档路径", "Copy JSONL path")
                )}</button>`
              : ""
          }
        </div>
      </div>
    `;

    const rowsHtml =
      state.ledgerHistoryError
        ? `<div class="tiny-label tone-danger">${escapeHtml(state.ledgerHistoryError)}</div>`
        : rows.length === 0
        ? `<div class="tiny-label">${escapeHtml(
            state.ledgerHistoryLoading
              ? t("正在加载机器使用记录...", "Loading machine usage history...")
              : t("暂无匹配的机器使用记录。", "No matching machine usage records.")
          )}</div>`
        : `<div class="ledger-table">
            ${rows
              .map((s) => {
                const durStr = formatDur(s.duration_seconds || 0);
                const regionText = s.location_label || s.zone || s.region || "";
                const precLbl = s.start_precision ? precisionLabels[s.start_precision] || "" : "";

                const telemParts: string[] = [];
                if (s.gpu_name) {
                  telemParts.push(
                    s.gpu_vram_total_gb
                      ? `${s.gpu_name} (${s.gpu_vram_total_gb} GB)`
                      : s.gpu_name
                  );
                } else if (s.gpu_vram_total_gb) {
                  telemParts.push(`VRAM ${s.gpu_vram_total_gb} GB`);
                }
                if (s.peak_vram_used_gb != null) {
                  telemParts.push(
                    s.gpu_vram_total_gb
                      ? t(
                          `峰值显存 ${s.peak_vram_used_gb}/${s.gpu_vram_total_gb} GB`,
                          `Peak VRAM ${s.peak_vram_used_gb}/${s.gpu_vram_total_gb} GB`
                        )
                      : t(`峰值显存 ${s.peak_vram_used_gb} GB`, `Peak VRAM ${s.peak_vram_used_gb} GB`)
                  );
                }
                if (s.peak_gpu_util_pct != null) {
                  telemParts.push(
                    s.avg_gpu_util_pct != null
                      ? t(
                          `GPU 利用率 峰值 ${s.peak_gpu_util_pct}% / 均值 ${s.avg_gpu_util_pct}%`,
                          `GPU Util Peak ${s.peak_gpu_util_pct}% / Avg ${s.avg_gpu_util_pct}%`
                        )
                      : t(`GPU 峰值 ${s.peak_gpu_util_pct}%`, `GPU Peak ${s.peak_gpu_util_pct}%`)
                  );
                }
                if (s.peak_gpu_temp_c != null) {
                  telemParts.push(t(`峰值温度 ${s.peak_gpu_temp_c}°C`, `Peak ${s.peak_gpu_temp_c}°C`));
                }
                if (s.peak_ram_used_gb != null) {
                  telemParts.push(
                    s.ram_total_gb
                      ? t(
                          `峰值 RAM ${s.peak_ram_used_gb}/${s.ram_total_gb} GB`,
                          `Peak RAM ${s.peak_ram_used_gb}/${s.ram_total_gb} GB`
                        )
                      : t(`峰值 RAM ${s.peak_ram_used_gb} GB`, `Peak RAM ${s.peak_ram_used_gb} GB`)
                  );
                }

                const actualNote =
                  s.actual_drop_cu != null && s.actual_drop_cu > 0
                    ? ` · ${t(`实测扣减 ${s.actual_drop_cu.toFixed(2)}`, `Actual drop ${s.actual_drop_cu.toFixed(2)}`)}`
                    : "";

                return `
                  <div class="ledger-row usage-row">
                    <div class="item-top usage-row-head">
                      <span class="hw-badge ${hardwareBadgeClass(s.hardware)}">${escapeHtml(s.hardware)}</span>
                      <strong>${escapeHtml(s.session)}</strong>
                      ${s.shape && s.shape !== "Standard" ? `<span class="tag">${escapeHtml(s.shape)}</span>` : ""}
                      <span class="tag">${escapeHtml(stopLabels[s.stop_reason] || s.stop_reason)}</span>
                      ${regionText ? `<span class="tag usage-region-tag">${escapeHtml(regionText)}</span>` : ""}
                      ${precLbl ? `<span class="tag usage-source-tag">${escapeHtml(precLbl)}</span>` : ""}
                    </div>
                    ${
                      telemParts.length > 0
                        ? `<div class="usage-telemetry-strip">${escapeHtml(telemParts.join(" · "))}</div>`
                        : ""
                    }
                    <div class="tiny-label usage-row-meta">
                      <span>${escapeHtml(formatRangeTs(s.started_at, s.ended_at))}</span>
                      <span>· ${escapeHtml(durStr)}</span>
                      <span>· <strong>${s.spent_cu.toFixed(2)} CU</strong> (${escapeHtml(
                        t(
                          `活跃 ${s.active_cu.toFixed(2)} / 闲置 ${s.idle_cu.toFixed(2)}`,
                          `Active ${s.active_cu.toFixed(2)} / Idle ${s.idle_cu.toFixed(2)}`
                        )
                      )}${escapeHtml(actualNote)})</span>
                      ${accts.length > 1 && s.account_id ? `<span>· ${escapeHtml(s.account_id)}</span>` : ""}
                    </div>
                  </div>
                `;
              })
              .join("")}
          </div>`;

    const pagerHtml = state.ledgerHistoryHasMore
      ? `<div class="usage-pager-row">
          <button id="btn-ledger-load-more" type="button" class="btn btn-secondary btn-xs" ${state.ledgerHistoryLoading ? "disabled" : ""}>${escapeHtml(t("加载更多 (+50)", "Load more (+50)"))}</button>
          <button id="btn-ledger-load-more-200" type="button" class="btn btn-secondary btn-xs" ${state.ledgerHistoryLoading ? "disabled" : ""}>${escapeHtml(t("加载 +200", "Load +200"))}</button>
        </div>`
      : "";

    historyHtml = `
      <div class="usage-history-panel">
        ${hwChipsHtml}
        ${filterBarHtml}
        ${totalsStripHtml}
        ${rowsHtml}
        ${pagerHtml}
      </div>
    `;
  }

  return `
    <section class="card">
      <div class="card-head">
        <div class="item-top">
          ${ICONS.history}
          <span class="card-title">${escapeHtml(t("历史消费账单与机器使用记录（14 天趋势）", "CU Billing Ledger & Machine Usage History (14d)"))}</span>
        </div>
        <button id="btn-toggle-ledger" type="button" class="link-btn">
          ${escapeHtml(
            state.showLedgerHistory
              ? t("收起记录", "Hide History")
              : t(`机器使用记录 (${totalCount})`, `Usage History (${totalCount})`)
          )}
        </button>
      </div>
      <div class="ledger-kpi-row">
        <div class="ledger-kpi-tile">
          <div class="tiny-label">${escapeHtml(t("今日实耗", "Today"))}</div>
          <div class="ledger-kpi-val">${ledger.today_cu.toFixed(2)} <span class="tiny-label">CU</span></div>
        </div>
        <div class="ledger-kpi-tile">
          <div class="tiny-label">${escapeHtml(t("近 7 天", "7 Days"))}</div>
          <div class="ledger-kpi-val">${ledger.days_7_cu.toFixed(2)} <span class="tiny-label">CU</span></div>
        </div>
        <div class="ledger-kpi-tile">
          <div class="tiny-label">${escapeHtml(t("近 30 天", "30 Days"))}</div>
          <div class="ledger-kpi-val">${ledger.days_30_cu.toFixed(2)} <span class="tiny-label">CU</span></div>
        </div>
        <div class="ledger-kpi-tile">
          <div class="tiny-label">${escapeHtml(t("闲置耗费占比", "Idle Waste"))}</div>
          <div class="ledger-kpi-val ${ledger.idle_pct >= 30 ? "tone-warn" : ""}">${ledger.idle_pct.toFixed(1)}%</div>
        </div>
      </div>
      <div class="ledger-chart-box">
        <div class="p0-strip-row">
          <span class="tiny-label">${escapeHtml(t("近 14 天每日 CU 消耗", "Daily CU Spend (14d)"))}</span>
          <span class="tiny-label"><span class="legend-dot legend-dot-active"></span>${escapeHtml(t("活跃计算", "Active"))} &nbsp; <span class="legend-dot legend-dot-idle"></span>${escapeHtml(t("闲置待机", "Idle"))}</span>
        </div>
        <svg class="ledger-chart-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">${gridLines}${barsSvg}</svg>
      </div>
      ${historyHtml}
    </section>
  `;
}
