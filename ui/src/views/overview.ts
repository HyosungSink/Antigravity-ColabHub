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
          `<option value="${d}" ${state.billingDayDraft === d ? "selected" : ""}>每月 ${d} 日</option>`
      )
      .join("");
    return `
      <div class="renewal-bar">
        <div class="renewal-edit">
          <span class="tiny-label">自然月同号：</span>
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
            <span class="tiny-label">CU/月</span>
          </div>
          <button id="btn-save-billing" class="btn btn-primary btn-sm" ${state.savingBillingDay ? "disabled" : ""}>保存</button>
          ${
            r.billing_day
              ? `<button id="btn-clear-billing" class="btn btn-ghost btn-sm" ${state.savingBillingDay ? "disabled" : ""}>清除</button>`
              : ""
          }
          <button id="btn-cancel-billing" class="btn btn-ghost btn-sm">取消</button>
        </div>
      </div>
    `;
  }

  const sourceHint =
    r.billing_day_source === "auto"
      ? "自动记录"
      : r.billing_day_source === "manual"
      ? "手动"
      : "";

  return `
    <div class="renewal-bar">
      <div class="renewal-text">
        ${ICONS.calendar}
        <span>
          ${
            r.next_renewal_date
              ? `下次发放 <strong>${escapeHtml(r.next_renewal_date)}</strong>（<strong>${r.days_until_renewal} 天后</strong>${sourceHint ? ` · ${sourceHint}` : ""}）· 每月 +${monthlyUnits} CU`
              : `每月 <strong>+${monthlyUnits} CU</strong>（每批 90 天有效）· 下次到账将自动记录发放日`
          }
        </span>
      </div>
      <div class="controls">
        <button id="btn-open-billing" class="link-btn">账单</button>
        <button id="btn-edit-billing" class="link-btn">
          ${r.billing_day ? `每月 ${r.billing_day} 日` : "设置日期"}
        </button>
      </div>
    </div>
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
    <div class="spec-tile">
      <div class="spec-tile-head">
        <span class="spec-label">${escapeHtml(label)}</span>
        <span class="spec-val">${escapeHtml(valueText)}</span>
      </div>
      ${
        safePct !== null
          ? `<div class="progress-track"><div class="progress-fill ${tone}" style="width:${safePct.toFixed(1)}%"></div></div>`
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
          <span class="tiny-label">参考配置：</span>
          <span class="mini-chip">显存 ${escapeHtml(est.vram)}</span>
          <span class="mini-chip">内存 ${escapeHtml(estRam)}</span>
        </div>
        <button class="link-btn" data-inspect-runtime="${escapeHtml(targetKey)}" ${isProbing ? "disabled" : ""}>
          ${isProbing ? "正在检测..." : "检测实时显存 / 内存"}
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
    if (sp.gpu_util_pct != null) extras.push(`利用率 ${sp.gpu_util_pct}%`);
    if (sp.gpu_temp_c != null) extras.push(`${sp.gpu_temp_c}°C`);
    tiles.push(
      renderSpecMeter(
        "GPU 显存",
        `${used.toFixed(1)} / ${total.toFixed(1)} GB`,
        pct,
        extras.join(" · ")
      )
    );
  } else {
    tiles.push(
      renderSpecMeter(
        "计算核心",
        sp.cpu_count ? `${sp.cpu_count} vCPU` : "CPU 模式",
        null,
        a.hardware === "CPU" ? "无独立 GPU" : `${a.hardware} 加速器`
      )
    );
  }

  if (sp.ram_total_gb != null) {
    const used = sp.ram_used_gb ?? 0;
    const total = sp.ram_total_gb;
    const pct = total > 0 ? (used / total) * 100 : 0;
    const cpuHint =
      sp.gpu_name && sp.cpu_count ? `${sp.cpu_count} vCPU` : `${pct.toFixed(0)}% 已用`;
    tiles.push(
      renderSpecMeter(
        "系统内存",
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
        "磁盘 (/content)",
        `${used.toFixed(1)} / ${total.toFixed(1)} GB`,
        pct,
        `剩余 ${Math.max(0, total - used).toFixed(1)} GB`
      )
    );
  }

  const envTags: string[] = [];
  if (sp.location_label || sp.zone || sp.region) {
    envTags.push(`机房 ${sp.location_label || sp.zone || sp.region}`);
  }
  if (sp.python_version) envTags.push(`Python ${sp.python_version}`);
  if (sp.cuda_version) envTags.push(`CUDA ${sp.cuda_version}`);
  if (sp.torch_version) envTags.push(`PyTorch ${sp.torch_version}`);
  if (sp.cwd && sp.cwd !== "/content") envTags.push(`CWD ${sp.cwd}`);

  return `
    <div class="specs-panel">
      <div class="specs-grid">${tiles.join("")}</div>
      <div class="specs-env-row">
        <div class="specs-env-tags">
          ${envTags.map((t) => `<span class="mini-chip">${escapeHtml(t)}</span>`).join("")}
        </div>
        <span class="tiny-label">检测于 ${escapeHtml(formatLocalTime(sp.probed_at))}</span>
      </div>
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
    summaryBits.push(`定时自停剩余 ${h > 0 ? `${h}h${m}m` : `${m}m`}`);
  }
  if (wd && wd.idle_stop_minutes > 0) {
    summaryBits.push(`闲置 ${wd.idle_stop_minutes}m 自停`);
  }
  if (wd && wd.spending_cap_cu > 0) {
    summaryBits.push(
      `消费上限 ${wd.spending_cap_cu} CU (已耗 ${(wd.session_spent_cu ?? 0).toFixed(2)})`
    );
  }
  if (wd?.keep_paths && wd.keep_paths.length > 0) {
    summaryBits.push(`停前备份 ${wd.keep_paths.length} 项`);
  }

  const drawerHtml = isEditing
    ? `
      <div class="p0-drawer">
        <div class="settings-grid settings-grid-3">
          <div class="field-col">
            <label class="field-label">定时关机 (分钟 · 0=不限)</label>
            <input id="wd-max-min-input" class="code-input" type="number" min="0" max="1440" step="30" value="${state.watchdogMaxMinDraft}" ${isBusy ? "disabled" : ""} />
          </div>
          <div class="field-col">
            <label class="field-label">闲置自停 (分钟 · 0=关闭)</label>
            <input id="wd-idle-min-input" class="code-input" type="number" min="0" max="720" step="10" value="${state.watchdogIdleMinDraft}" ${isBusy ? "disabled" : ""} />
          </div>
          <div class="field-col">
            <label class="field-label">单次消费上限 (CU · 0=不限)</label>
            <input id="wd-spend-cap-input" class="code-input" type="number" min="0" max="100000" step="5" value="${state.watchdogSpendCapDraft}" ${isBusy ? "disabled" : ""} />
          </div>
        </div>
        <div class="settings-grid">
          <div class="field-col">
            <label class="field-label">停机前同步路径（逗号分隔）</label>
            <input id="wd-keep-paths-input" class="code-input" type="text" placeholder="如 /content/checkpoints, /content/outputs" value="${escapeHtml(state.watchdogKeepPathsDraft)}" ${isBusy ? "disabled" : ""} />
          </div>
          <div class="field-col">
            <label class="field-label">拉回本机目录（免挂 Drive，可选）</label>
            <input id="wd-keep-local-input" class="code-input" type="text" placeholder="如 ~/Downloads/colabhub_keep" value="${escapeHtml(state.watchdogKeepLocalDraft)}" ${isBusy ? "disabled" : ""} />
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
                ? `<button type="button" class="btn btn-ghost btn-sm" data-wd-disable="${escapeHtml(targetKey)}" data-wd-ep="${escapeHtml(a.endpoint)}" ${isBusy ? "disabled" : ""}>关闭看门狗</button>`
                : ""
            }
            <button type="button" class="btn btn-ghost btn-sm" data-wd-close="1">取消</button>
            <button type="button" class="btn btn-primary btn-sm" data-wd-save="${escapeHtml(targetKey)}" data-wd-ep="${escapeHtml(a.endpoint)}" ${isBusy ? "disabled" : ""}>
              ${isBusy ? "部署中..." : "部署到云端 VM"}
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
          <strong>云端看门狗：</strong>${
            summaryBits.length > 0 ? escapeHtml(summaryBits.join(" · ")) : "未启用（部署后关软件/合盖仍自动停机）"
          }
        </span>
        <div class="controls">
          ${
            wd && wd.max_runtime_minutes > 0
              ? `<button type="button" class="btn btn-secondary btn-sm" data-wd-extend="${escapeHtml(targetKey)}" data-wd-ep="${escapeHtml(a.endpoint)}" ${isBusy ? "disabled" : ""} title="将云端定时关机截止时间顺延 +2 小时">
                  ${isBusy ? "续期中..." : "+2h 续期"}
                </button>`
              : ""
          }
          <button type="button" class="link-btn" data-wd-toggle="${escapeHtml(a.endpoint)}">
            ${isEditing ? "收起" : "调整策略"}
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
    { label: "TensorBoard", port: 6006, desc: "训练可视化" },
    { label: "Gradio", port: 7860, desc: "Web UI" },
    { label: "vLLM", port: 8000, desc: "OpenAI API" },
    { label: "ComfyUI", port: 8188, desc: "工作流" },
  ];
  const cachedCfg = state.sshConfigCache[a.endpoint];

  if (!isOpen && forwards.length === 0) {
    return "";
  }

  const activeForwardsHtml =
    forwards.length > 0
      ? `
        <div class="fwd-chip-row">
          <span class="tiny-label">活跃端口转发：</span>
          ${forwards
            .map(
              (f) => `
              <span class="fwd-chip">
                <button type="button" data-open-web="${escapeHtml(f.local_url)}" title="在浏览器打开 ${escapeHtml(f.local_url)}">
                  ${escapeHtml(f.label)} :${f.local_port}→${f.remote_port}
                </button>
                <button type="button" data-fwd-stop-port="${f.local_port}" data-fwd-ep="${escapeHtml(a.endpoint)}" title="关闭此转发">×</button>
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
          <span class="tiny-label">一键转发常用端口（单条 ControlMaster 复用，不互踢）：</span>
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
          <input id="ssh-custom-rport" class="code-input" type="number" min="1" max="65535" placeholder="远端端口 (如 8080)" value="${escapeHtml(state.sshCustomRemotePortDraft)}" ${isBusy ? "disabled" : ""} />
          <input id="ssh-custom-lport" class="code-input" type="number" min="1" max="65535" placeholder="本机端口 (留空同远端)" value="${escapeHtml(state.sshCustomLocalPortDraft)}" ${isBusy ? "disabled" : ""} />
          <button type="button" class="btn btn-primary btn-sm" data-fwd-custom="${escapeHtml(targetKey)}" data-fwd-ep="${escapeHtml(a.endpoint)}" ${isBusy ? "disabled" : ""}>
            ${isBusy ? "建连中..." : "开启转发"}
          </button>
        </div>
        <div class="p0-strip-row">
          <span class="tiny-label">OpenSSH 直连 & Remote-SSH（自动使用 Ed25519 + 免 TUN 代理）：</span>
          <div class="controls">
            <button type="button" class="btn btn-secondary btn-sm" data-ssh-get-cfg="${escapeHtml(targetKey)}" data-ssh-ep="${escapeHtml(a.endpoint)}" ${isBusy ? "disabled" : ""}>生成 SSH 命令</button>
            <button type="button" class="btn btn-secondary btn-sm" data-ssh-write-cfg="${escapeHtml(targetKey)}" data-ssh-ep="${escapeHtml(a.endpoint)}" ${isBusy ? "disabled" : ""}>写入 ~/.ssh/config</button>
            <button type="button" class="btn btn-ghost btn-sm" data-ssh-close="1">收起</button>
          </div>
        </div>
        ${
          cachedCfg
            ? `
              <div class="field-col">
                <div class="p0-strip-row">
                  <span class="tiny-label">Host 别名: <code>${escapeHtml(cachedCfg.host_alias)}</code> · 密钥: <code>${escapeHtml(cachedCfg.key_type)}</code>${cachedCfg.written_ssh_config_path ? ` · 已写入 ~/.ssh/config` : ""}</span>
                  <button type="button" class="link-btn" data-copy-ssh-cmd="${escapeHtml(a.endpoint)}">${state.copiedKey === `ssh:${a.endpoint}` ? "已复制" : "复制命令"}</button>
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
      : `${ref.ram_standard}${ref.supports_high_mem ? " (Standard)" : " (固定规格)"}`;
  const rateInfo = formatModelRate(ref, effectiveHm);
  const balance = snap.cloud.usage?.balance ?? null;
  const estHours =
    balance !== null && rateInfo.rate !== null && rateInfo.rate > 0
      ? `按当前余额约可用 ${(balance / rateInfo.rate).toFixed(1)}h`
      : "";

  return `
    <div class="create-box">
      <div class="create-head">
        <span class="create-section-label">配置新建云端服务器</span>
        <span class="tiny-label">确认参数后再分配计费资源</span>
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
          <span><strong>显存：</strong>${escapeHtml(ref.vram)}</span>
          <span><strong>内存：</strong>${escapeHtml(ramPreview)}</span>
          <span>
            <strong>计费：</strong>${escapeHtml(rateInfo.text)}
            <span class="rate-src-tag ${rateInfo.isLive ? "rate-src-live" : ""}">${rateInfo.isLive ? "实测" : "参考"}</span>
          </span>
        </div>
        <div class="tiny-label">${escapeHtml(ref.note)}${estHours ? ` · ${escapeHtml(estHours)}` : ""}</div>
      </div>

      <div class="create-fields">
        <div class="field-row">
          <label class="field-label" for="create-name-input">会话名称</label>
          <input
            id="create-name-input"
            class="code-input"
            type="text"
            placeholder="可选，如 train_l4（留空自动生成）"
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
              高内存 (High-RAM)
              ${!ref.supports_high_mem ? `<em class="tiny-label"> · 该机型固定单一高内存</em>` : ""}
            </span>
          </label>

          <label class="checkbox-label">
            <input
              id="create-init-check"
              type="checkbox"
              ${state.createInitKernelDraft ? "checked" : ""}
              ${state.creatingRuntime ? "disabled" : ""}
            />
            <span>创建后立即预热内核并自动检测真实显存 / 内存</span>
          </label>
        </div>

        <button
          type="button"
          id="btn-toggle-advanced"
          class="advanced-toggle"
          ${state.creatingRuntime ? "disabled" : ""}
        >
          ${ICONS.sliders}
          <span>${state.showAdvancedCreate ? "收起高级启动配置" : "高级启动配置（工作目录 / 预装依赖 / 环境变量 / 初始化命令）"}</span>
        </button>

        ${
          state.showAdvancedCreate
            ? `
          <div class="advanced-box">
            <div class="field-row">
              <label class="field-label" for="create-workdir-input">工作目录</label>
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
              <label class="field-label" for="create-pkgs-input">预装依赖</label>
              <input
                id="create-pkgs-input"
                class="code-input"
                type="text"
                placeholder="空格或逗号分隔，如 transformers accelerate"
                value="${escapeHtml(state.createPackagesDraft)}"
                ${state.creatingRuntime ? "disabled" : ""}
              />
            </div>

            <div class="field-col">
              <label class="field-label" for="create-env-input">环境变量（每行 KEY=VALUE）</label>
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
              <label class="field-label" for="create-startup-input">启动后自动执行（Python 或 !shell）</label>
              <textarea
                id="create-startup-input"
                class="mini-textarea"
                rows="2"
                spellcheck="false"
                placeholder="例如：!git clone https://github.com/..."
                ${state.creatingRuntime ? "disabled" : ""}
              >${escapeHtml(state.createStartupCodeDraft)}</textarea>
            </div>
          </div>
        `
            : ""
        }
      </div>

      <div class="create-row create-footer">
        <button id="btn-cancel-create" class="btn btn-ghost btn-sm" ${state.creatingRuntime ? "disabled" : ""}>取消</button>
        <button id="btn-submit-create" class="btn btn-primary btn-sm" ${state.creatingRuntime ? "disabled" : ""}>
          ${
            state.creatingRuntime
              ? "正在申请实例并检测硬件..."
              : `确认创建 ${escapeHtml(state.createHwDraft)}${ref.supports_high_mem && state.createHighMemDraft ? " · High-RAM" : ""}`
          }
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
      : "按需自动创建";

  const createFormHtml = state.showCreateForm ? renderCreateDrawer(snap, hwOpts) : "";

  const quickChips = hwOpts.slice(0, 5);
  const runtimesHtml =
    cloud.assignments.length === 0
      ? state.showCreateForm
        ? ""
        : `
        <div class="empty-card">
          <div class="empty-title">当前没有运行中的云端服务器（零消耗）</div>
          <div class="empty-desc">
            选择下方任意机型将<strong>打开配置面板</strong>（可预览显存、选择高内存与预装依赖，确认后再创建）；也可前往「直连控制台」自动按需建机：
          </div>
          <div class="quick-launch-row">
            ${quickChips
              .map((o) => {
                const ref = getHardwareRef(snap, o.value);
                return `<button class="btn btn-secondary btn-sm" data-open-create-hw="${escapeHtml(o.value)}" ${state.creatingRuntime ? "disabled" : ""}>配置 ${escapeHtml(o.label)} <span class="btn-sub-tag">${escapeHtml(ref.vram)}</span></button>`;
              })
              .join("")}
            <button id="btn-goto-console" class="btn btn-ghost btn-sm">去控制台 →</button>
          </div>
        </div>
      `
      : `<div class="list">
          ${cloud.assignments
            .map((a) => {
              const isConfirming = state.confirmingStopEndpoint === a.endpoint;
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
                ? `已空闲 ${idleMins} 分钟 · 建议停机`
                : kStatus === "busy"
                ? `执行中${a.running_task ? ` · ${a.running_task}` : ""}`
                : kStatus === "idle"
                ? `内核空闲${idleSuffix}`
                : `已分配${idleSuffix}`;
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
              const driveMountedPath = a.drive_mounted || null;

              return `
                <div class="runtime-card ${hardwareAccentClass(a.hardware)} ${isIdleAlert ? "runtime-card-idle-alert" : ""}">
                  <div class="runtime-head">
                    <div class="item-top">
                      <span class="hw-badge ${hardwareBadgeClass(a.hardware)}">${escapeHtml(a.hardware)}</span>
                      <span class="item-title">${escapeHtml(a.name || a.endpoint)}</span>
                      <span class="tag">${escapeHtml(a.shape)}</span>
                      ${rtRate ? `<span class="tag">${escapeHtml(rtRate)}</span>` : ""}
                      ${regionText ? `<span class="tag tag-region" title="云端机房地区">${escapeHtml(regionText)}</span>` : ""}
                      ${driveMountedPath ? `<span class="tag tag-drive-mounted" title="Google Drive 已挂载到 ${escapeHtml(driveMountedPath)}/MyDrive">Drive 已挂载</span>` : ""}
                    </div>
                    <span class="pill ${kPillClass}">${escapeHtml(kLabel)}</span>
                  </div>

                  ${
                    isAwaitingDriveAuth && driveJob
                      ? `
                    <div class="drive-mount-bar">
                      <div class="drive-mount-text">
                        <strong>等待 Google Drive 授权确认</strong>
                        <span>已打开官方授权页，请选择 <code>${escapeHtml(driveJob.account_email || cloud.email || "当前账号")}</code> 点击「Continue / 允许」（无需复制代码），完成后点右侧按钮：</span>
                      </div>
                      <div class="controls">
                        <button type="button" class="btn btn-primary btn-sm" data-confirm-drive="${escapeHtml(driveJob.job_id)}" data-drive-ep="${escapeHtml(a.endpoint)}" ${isDriveBusy ? "disabled" : ""}>
                          ${isDriveBusy ? "正在挂载..." : "我已允许，完成挂载"}
                        </button>
                        ${
                          driveJob.auth_url
                            ? `<button type="button" class="btn btn-secondary btn-sm" data-reopen-drive-auth="${escapeHtml(driveJob.auth_url)}">重新打开授权页</button>`
                            : ""
                        }
                        <button type="button" class="btn btn-ghost btn-sm" data-cancel-drive="${escapeHtml(driveJob.job_id)}" data-drive-ep="${escapeHtml(a.endpoint)}" ${isDriveBusy ? "disabled" : ""}>取消</button>
                      </div>
                    </div>
                  `
                      : isDriveMounting && driveJob
                      ? `
                    <div class="drive-mount-bar">
                      <div class="drive-mount-text">
                        <strong>正在挂载 Google Drive…</strong>
                        <span>${escapeHtml(driveJob.message || `目标路径 ${driveJob.mount_path}`)}</span>
                      </div>
                      <button type="button" class="btn btn-ghost btn-sm" data-cancel-drive="${escapeHtml(driveJob.job_id)}" data-drive-ep="${escapeHtml(a.endpoint)}" ${isDriveBusy ? "disabled" : ""}>取消</button>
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
                      a.lease
                        ? `<span class="lease-chip" title="${escapeHtml(a.lease.note || "Multi-Agent GPU Lease")}">
                            ${escapeHtml(t("租约", "Lease"))}: ${escapeHtml(a.lease.owner)}${a.lease.shard_total > 1 ? ` [${a.lease.shard_index}/${a.lease.shard_total}]` : ""}${a.lease.remaining_minutes != null ? ` · ${a.lease.remaining_minutes}m` : ""}
                          </span>`
                        : ""
                    }
                    <span class="meta-chip">TTL ${escapeHtml(formatTtl(a.token_expires_in_seconds))}</span>
                    ${
                      countdownMins !== null
                        ? `<span class="meta-chip ${keepAliveOn ? "meta-chip-ka" : countdownMins <= 25 ? "meta-chip-warn" : ""}" title="Colab 约 90 分钟无活动会自动回收实例">${keepAliveOn ? "4m 保活守护 · " : ""}闲置倒计时 ${countdownMins}m / 90m</span>`
                        : ""
                    }
                    ${
                      a.last_execution
                        ? `<span class="meta-chip">最近: ${escapeHtml(a.last_execution)}</span>`
                        : ""
                    }
                  </div>

                  ${renderRuntimeWatchdogPanel(a)}
                  ${renderRuntimeSshPanel(snap, a)}

                  <div class="runtime-actions">
                    ${
                      isStopping
                        ? `<span class="muted small">正在停止并释放云端实例...</span>`
                        : isConfirming
                        ? `
                          <span class="tiny-label confirm-hint">确认释放该实例？（未保存的本地磁盘文件将丢失）</span>
                          <div class="controls">
                            <button class="btn btn-danger btn-sm" data-confirm-stop="${escapeHtml(a.endpoint)}">确认停止</button>
                            <button class="btn btn-ghost btn-sm" data-cancel-stop="1">取消</button>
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
                              a.lease
                                ? `<button class="btn btn-ghost btn-sm" data-lease-release="${escapeHtml(a.endpoint)}" ${state.leaseBusyEndpoint === a.endpoint ? "disabled" : ""} title="${escapeHtml(t("释放多 Agent GPU 租约锁", "Release multi-agent GPU lease"))}">
                                    <span>${escapeHtml(t("释放租约", "Unlease"))}</span>
                                  </button>`
                                : `<button class="btn btn-ghost btn-sm" data-lease-acquire="${escapeHtml(a.endpoint)}" data-lease-session="${escapeHtml(targetKey)}" ${state.leaseBusyEndpoint === a.endpoint ? "disabled" : ""} title="${escapeHtml(t("为当前实例加多 Agent 租约锁（防止并发子 Agent 误停）", "Acquire GPU lease lock"))}">
                                    <span>${escapeHtml(t("加租约锁", "Lease"))}</span>
                                  </button>`
                            }
                            ${
                              driveMountedPath
                                ? `<button class="btn btn-ghost btn-sm" data-open-drive-files="${escapeHtml(targetKey)}" data-drive-path="${escapeHtml(`${driveMountedPath}/MyDrive`)}" title="在文件浏览器打开 Google Drive (${escapeHtml(driveMountedPath)}/MyDrive)">
                                    ${ICONS.drive}<span>云盘</span>
                                  </button>
                                  <button class="btn btn-ghost btn-sm" data-heal-drive="${escapeHtml(targetKey)}" data-drive-ep="${escapeHtml(a.endpoint)}" ${isDriveBusy ? "disabled" : ""} title="检测 Google Drive FUSE 是否假死并原地自愈重挂（无需重启 GPU）">
                                    <span>修复 FUSE</span>
                                  </button>`
                                : `<button class="btn btn-ghost btn-sm" data-mount-drive="${escapeHtml(targetKey)}" data-drive-ep="${escapeHtml(a.endpoint)}" ${isDriveBusy || isAwaitingDriveAuth || isDriveMounting ? "disabled" : ""} title="使用 Colab 官方协议一键挂载 Google Drive 到 /content/drive">
                                    ${ICONS.drive}<span>${isDriveBusy || isDriveMounting ? "挂载中..." : isAwaitingDriveAuth ? "待授权" : "挂载 Drive"}</span>
                                  </button>`
                            }
                            <button class="btn btn-ghost btn-sm" data-wd-toggle="${escapeHtml(a.endpoint)}" title="配置云端自动停机看门狗 / 定时关机 / 消费上限（关软件仍生效）">
                              <span>看门狗</span>
                            </button>
                            <button class="btn btn-ghost btn-sm" data-ssh-toggle="${escapeHtml(a.endpoint)}" title="OpenSSH ControlMaster 直连与本地端口转发 (TensorBoard / Gradio / vLLM / ComfyUI)">
                              <span>SSH/转发</span>
                            </button>
                            <button class="btn btn-ghost btn-sm" data-inspect-runtime="${escapeHtml(targetKey)}" ${isProbing ? "disabled" : ""} title="检测实时显存 / 内存 / 磁盘占用">
                              ${ICONS.chip}<span>${isProbing ? "检测中..." : "刷新硬件"}</span>
                            </button>
                            <button class="btn btn-ghost btn-sm" data-restart-kernel="${escapeHtml(targetKey)}" ${isRestarting ? "disabled" : ""} title="重启远程 Python 内核">
                              ${isRestarting ? "重启中..." : "重启内核"}
                            </button>
                            ${
                              a.web_url
                                ? `<button class="btn btn-ghost btn-sm" data-open-web="${escapeHtml(a.web_url)}" title="在浏览器挂载打开同一实例">${ICONS.external}<span>网页</span></button>`
                                : ""
                            }
                          </div>
                          <button class="btn btn-outline-danger btn-sm" data-ask-stop="${escapeHtml(a.endpoint)}">
                            ${ICONS.stop}<span>停止</span>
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
  const pricingSourceLabel = pm?.source === "remote" ? "远端同步" : "内置参考";
  const observedNote =
    pm?.observed_count && pm.observed_count > 0
      ? ` · ${pm.observed_count} 项实测`
      : "";
  const syncedLabel = pm?.models_synced_at
    ? formatLocalTime(pm.models_synced_at)
    : formatLocalTime(snap.updated_at);

  const ineligibleHtml =
    cloud.ineligible_gpus && cloud.ineligible_gpus.length > 0
      ? `<div class="ineligible-row tiny-label">当前套餐暂不可用：${cloud.ineligible_gpus
          .map((g) => {
            const r = getHardwareRef(snap, g);
            const rt = formatModelRate(r, false);
            return `${escapeHtml(g)}${rt.rate !== null ? ` (${rt.text})` : ""}`;
          })
          .join(" · ")}</div>`
      : "";

  const pricingSection = `
    <div class="pricing-section">
      <div class="pricing-head">
        <div class="item-top">
          <span class="pricing-title">可用机型与计费</span>
          <span class="tiny-label">${escapeHtml(pricingSourceLabel)}${escapeHtml(observedNote)} · 自动刷新 (${pm?.auto_refresh_hours ?? 12}h) · ${escapeHtml(syncedLabel)}</span>
        </div>
        <button id="btn-refresh-pricing" class="btn btn-ghost btn-sm ${state.isRefreshingPricing ? "is-spinning" : ""}" ${state.isRefreshingPricing ? "disabled" : ""} title="立即从 Colab 与远端同步最新机型及计费速率">
          ${ICONS.refresh}<span>${state.isRefreshingPricing ? "刷新中..." : "刷新机型与费率"}</span>
        </button>
      </div>
      <div class="pricing-grid">
        ${hwOpts
          .map((o) => {
            const ref = getHardwareRef(snap, o.value);
            const stdInfo = formatModelRate(ref, false);
            const hmInfo = formatModelRate(ref, true);
            const hasDistinctHm =
              ref.supports_high_mem &&
              ref.rate_high_mem != null &&
              ref.rate_standard != null &&
              Math.abs(ref.rate_high_mem - ref.rate_standard) >= 0.01;
            const mainRateHtml =
              stdInfo.rate === null
                ? `<div class="pricing-rate">待实测</div>`
                : hasDistinctHm
                ? `<div class="pricing-rate"><span class="rate-tier-lbl">标准</span> ${escapeHtml(stdInfo.text)}</div>
                   <div class="pricing-rate-hm"><span class="rate-tier-lbl">高内存</span> ${escapeHtml(hmInfo.text)}</div>`
                : `<div class="pricing-rate">${escapeHtml(stdInfo.text)}</div>`;
            const estH =
              balance !== null && stdInfo.rate !== null && stdInfo.rate > 0
                ? `约 ${(balance / stdInfo.rate).toFixed(0)}h`
                : "";
            const isAnyLive =
              ref.rate_standard_source === "live" || ref.rate_high_mem_source === "live";
            const srcTip = isAnyLive
              ? "已按本账号实际运行记录校准"
              : "~ 表示参考估算值，实际运行该机型后会自动校准为实测费率";
            return `
              <button type="button" class="pricing-tile" data-open-create-hw="${escapeHtml(o.value)}" title="${escapeHtml(`${o.label}: ${ref.note}；${srcTip}（点击打开新建配置）`)}">
                <div class="pricing-tile-top">
                  <span class="hw-badge ${hardwareBadgeClass(o.value)}">${escapeHtml(o.label)}</span>
                  <span class="rate-src-tag ${isAnyLive ? "rate-src-live" : ""}">${isAnyLive ? "实测" : "参考"}</span>
                </div>
                <div class="pricing-rates">${mainRateHtml}</div>
                <div class="pricing-sub">${escapeHtml(ref.vram)}${estH ? ` · ${escapeHtml(estH)}` : ""}</div>
              </button>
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
    const srcWord = nextExp.source === "recorded" ? "实录" : "90天推算";
    const tip = `该批次于 ${nextExp.granted_at} 发放，90 天后（${nextExp.expires_at}）过期；Colab 按先进先出（FIFO）优先消耗较早批次（${srcWord}）`;
    expiryInlineHtml = `
      <span class="expiry-inline ${expTone}" title="${escapeHtml(tip)}">
        最近过期 ${nextExp.units.toFixed(2)} CU · ${escapeHtml(shortDate)} (${nextExp.days_until_expiry}天后${nextExp.source === "estimated" ? "·推算" : ""})
      </span>
    `;
  } else if (balance !== null && balance > 0) {
    expiryInlineHtml = `<button id="btn-inline-set-billing" class="expiry-inline expiry-link">设置发放日以估算过期</button>`;
  }

  const alerts = snap.alerts;
  const alertItems: string[] = [];
  const pendingShutdowns = snap.watchdog?.pending_shutdowns || [];
  for (const ps of pendingShutdowns) {
    alertItems.push(`
      <div class="pending-shutdown-banner" role="alert">
        <div class="pending-shutdown-text">
          ${ICONS.alert}
          <span>
            <strong>${escapeHtml(t("关机前 60 秒预警", "60s Pre-Shutdown Warning"))}</strong> ·
            <code>${escapeHtml(ps.session)}</code> (${escapeHtml(ps.hardware)}) —
            ${escapeHtml(ps.reason)} (${ps.remaining_sec}s)
          </span>
        </div>
        <button
          type="button"
          class="btn btn-danger btn-sm"
          data-cancel-shutdown="${escapeHtml(ps.session || ps.endpoint)}"
          data-cancel-ep="${escapeHtml(ps.endpoint)}"
          ${state.watchdogBusyEndpoint === ps.endpoint ? "disabled" : ""}
        >${escapeHtml(t("取消本次关机 (+30m)", "Cancel Shutdown (+30m)"))}</button>
      </div>
    `);
  }
  if (alerts?.low_balance?.active && alerts.low_balance.balance !== null) {
    alertItems.push(`
      <div class="alert-banner alert-danger">
        <div class="alert-banner-text">
          ${ICONS.alert}
          <span><strong>余额预警：</strong>当前仅剩 <strong>${alerts.low_balance.balance.toFixed(2)} CU</strong>（≤ 预警阈值 ${alerts.low_balance.threshold} CU）</span>
        </div>
        <button id="btn-alert-settings" class="link-btn">调整阈值</button>
      </div>
    `);
  }
  for (const idleItem of alerts?.idle_runtimes || []) {
    const lbl = idleItem.name || idleItem.endpoint;
    const rateNote =
      idleItem.rate_hourly != null && idleItem.rate_hourly > 0
        ? `（约 ${idleItem.rate_hourly.toFixed(2)} CU/hr 计费中）`
        : "";
    alertItems.push(`
      <div class="alert-banner alert-warn">
        <div class="alert-banner-text">
          ${ICONS.alert}
          <span><strong>闲置提醒：</strong><code>${escapeHtml(lbl)}</code> (${escapeHtml(idleItem.hardware)}) 已空闲 <strong>${idleItem.idle_minutes} 分钟</strong>${escapeHtml(rateNote)}</span>
        </div>
        <button class="btn btn-outline-danger btn-sm" data-ask-stop="${escapeHtml(idleItem.endpoint)}">停止实例</button>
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
            <div class="card-title">算力配额概览</div>
            <div class="tiny-label">${escapeHtml(cloud.account_label ? `${cloud.account_label} · ${email}` : email)}</div>
          </div>
        </div>
        <span class="tiny-label">${state.pollIntervalSeconds > 0 ? `自动 ${state.pollIntervalSeconds}s` : "手动刷新"}</span>
      </div>

      ${cloud.error ? `<div class="inline-error">${escapeHtml(cloud.error)}</div>` : ""}
      ${alertsHtml}

      <div class="kpi-grid kpi-grid-hero">
        <div class="kpi kpi-balance-hero">
          <div class="kpi-label-row">
            <span class="kpi-label">${escapeHtml(t("可用余额", "Balance"))}</span>
            <span class="kpi-sub">${est !== null && est !== undefined ? t(`按当前速率约可用 ${est} 小时`, `~${est}h left at current rate`) : t("无持续扣费 · 90 天有效期", "No active burn · 90d validity")}</span>
          </div>
          <div class="kpi-balance-main">
            <div class="kpi-value ${balanceTone}">
              ${balance !== null ? `${balance.toFixed(2)}<span class="kpi-unit"> CU</span>` : "--"}
            </div>
            ${expiryInlineHtml}
          </div>
          <div class="progress-track" aria-hidden="true">
            <div class="progress-fill ${balanceTone}" style="width: ${balancePct.toFixed(1)}%"></div>
          </div>
        </div>

        <div class="kpi ${rate && rate > 0 ? "kpi-burning" : ""}">
          <div class="kpi-label">${escapeHtml(t("消耗速率", "Burn Rate"))}</div>
          <div class="kpi-value ${rateTone}">
            ${rate !== null ? `${rate.toFixed(2)}<span class="kpi-unit"> /hr</span>` : "--"}
          </div>
          <div class="kpi-sub">${rate && rate > 0 ? t("闲置期间也会按时计费", "Bills continuously while active") : t("零消耗待机", "Idle · 0 burn")}</div>
        </div>

        <div class="kpi">
          <div class="kpi-label">${escapeHtml(t("活跃实例", "Runtimes"))}</div>
          <div class="kpi-value">${count}</div>
          <div class="kpi-sub">${escapeHtml(activeHwSummary)}</div>
        </div>
      </div>

      ${renderRenewalBar(snap)}

      <div class="hub-status-strip">
        <div class="hub-strip-left">
          <button id="btn-toggle-keepalive" class="ka-capsule ${snap.keepalive?.enabled ? "ka-on" : "ka-off"}" ${state.keepAliveBusy ? "disabled" : ""} title="关窗后仍每 4 分钟跨账号静默发送 WebSocket 心跳防 90m 断连">
            <span class="pulse-dot ${snap.keepalive?.enabled ? "pulse-ok" : ""}"></span>
            <span>${snap.keepalive?.enabled ? t("4m 后台保活已开", "4m Keep-Alive ON") : t("4m 后台保活已关", "4m Keep-Alive OFF")}</span>
          </button>
          <button id="btn-ping-keepalive" class="btn btn-ghost btn-sm" ${state.keepAliveBusy ? "disabled" : ""}>
            ${state.keepAliveBusy ? t("心跳中...", "Pinging...") : t("立即保活", "Ping Now")}
          </button>
          <span class="tiny-label">
            ${t(`累计 ${snap.keepalive?.runs ?? 0} 次`, `Runs: ${snap.keepalive?.runs ?? 0}`)}${snap.keepalive?.last_ok_at ? ` · ${t("最近", "Last")} ${escapeHtml(formatLocalTime(snap.keepalive.last_ok_at))}` : ""}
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
                : t("排队抢卡 →", "GPU Sniper →")
            }
          </button>
        </div>
      </div>

      ${pricingSection}
    </section>

    <section class="card">
      <div class="card-head">
        <div class="item-top">
          <span class="card-title">云端服务器</span>
          <span class="count-badge">${cloud.assignments.length}</span>
        </div>
        <button id="btn-toggle-create" class="btn btn-primary btn-sm" ${state.creatingRuntime ? "disabled" : ""}>
          ${state.showCreateForm ? "收起配置" : `${ICONS.plus}<span>新建服务器</span>`}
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
  const W = 420;
  const H = 82;
  const padX = 6;
  const barW = trend.length > 0 ? Math.max(6, (W - padX * 2) / trend.length - 4) : 16;

  const barsSvg = trend
    .map((d, idx) => {
      const slot = (W - padX * 2) / Math.max(1, trend.length);
      const x = padX + idx * slot + (slot - barW) / 2;
      const actH = Math.max(0, ((d.active_cu || 0) / maxCu) * (H - 18));
      const idlH = Math.max(0, ((d.idle_cu || 0) / maxCu) * (H - 18));
      const totalH = actH + idlH;
      const yIdl = H - 14 - totalH;
      const yAct = H - 14 - actH;
      const showLbl = idx === 0 || idx === trend.length - 1 || idx % 3 === 0;
      return `
        <g>
          <title>${escapeHtml(d.date)}: 总计 ${d.cu.toFixed(2)} CU (活跃 ${d.active_cu.toFixed(2)} / 闲置 ${d.idle_cu.toFixed(2)}, ${d.sessions} 会话)</title>
          ${idlH > 0.4 ? `<rect x="${x.toFixed(1)}" y="${yIdl.toFixed(1)}" width="${barW.toFixed(1)}" height="${idlH.toFixed(1)}" rx="2" fill="#f59e0b" opacity="0.85" />` : ""}
          ${actH > 0.4 ? `<rect x="${x.toFixed(1)}" y="${yAct.toFixed(1)}" width="${barW.toFixed(1)}" height="${actH.toFixed(1)}" rx="2" fill="#3b82f6" />` : ""}
          ${totalH <= 0.4 ? `<rect x="${x.toFixed(1)}" y="${(H - 16).toFixed(1)}" width="${barW.toFixed(1)}" height="2" rx="1" fill="currentColor" opacity="0.16" />` : ""}
          ${showLbl ? `<text x="${(x + barW / 2).toFixed(1)}" y="${(H - 2).toFixed(1)}" text-anchor="middle" font-size="9" fill="currentColor" opacity="0.55">${escapeHtml(d.label)}</text>` : ""}
        </g>
      `;
    })
    .join("");

  const stopLabels: Record<string, string> = {
    running: "运行中",
    manual: "手动停止",
    cost_breaker: "成本熔断",
    spending_cap: "消费上限",
    balance_floor: "余额底线",
    watchdog_deadline: "定时关机",
    watchdog_idle: "闲置自停",
    auto_stop: "任务自停",
    reclaimed_or_external: "外部/回收",
  };

  const sessions = ledger.recent_sessions || [];
  const historyHtml =
    state.showLedgerHistory
      ? sessions.length === 0
        ? `<div class="tiny-label">暂无历史计费流水，运行并释放云端实例后会自动入账。</div>`
        : `<div class="ledger-table">
            ${sessions
              .slice(0, 12)
              .map((s) => {
                const mins = Math.max(1, Math.round((s.duration_seconds || 0) / 60));
                const durStr = mins >= 60 ? `${Math.floor(mins / 60)}h${mins % 60}m` : `${mins}m`;
                return `
                  <div class="ledger-row">
                    <div class="item-top">
                      <span class="hw-badge ${hardwareBadgeClass(s.hardware)}">${escapeHtml(s.hardware)}</span>
                      <strong>${escapeHtml(s.session)}</strong>
                      <span class="tag">${escapeHtml(stopLabels[s.stop_reason] || s.stop_reason)}</span>
                    </div>
                    <div class="tiny-label">
                      ${escapeHtml(durStr)} · <strong>${s.spent_cu.toFixed(2)} CU</strong>
                      (活跃 ${s.active_cu.toFixed(2)} / 闲置 ${s.idle_cu.toFixed(2)}) · ${escapeHtml(formatLocalTime(s.ended_at))}
                    </div>
                  </div>
                `;
              })
              .join("")}
          </div>`
      : "";

  return `
    <section class="card">
      <div class="card-head">
        <div class="item-top">
          ${ICONS.history}
          <span class="card-title">历史消费账单（CU Ledger · 14 天趋势）</span>
        </div>
        <button id="btn-toggle-ledger" type="button" class="link-btn">
          ${state.showLedgerHistory ? "收起明细" : `查看流水 (${sessions.length})`}
        </button>
      </div>
      <div class="ledger-kpi-row">
        <div class="ledger-kpi-tile">
          <div class="tiny-label">今日实耗</div>
          <div class="ledger-kpi-val">${ledger.today_cu.toFixed(2)} <span class="tiny-label">CU</span></div>
        </div>
        <div class="ledger-kpi-tile">
          <div class="tiny-label">近 7 天</div>
          <div class="ledger-kpi-val">${ledger.days_7_cu.toFixed(2)} <span class="tiny-label">CU</span></div>
        </div>
        <div class="ledger-kpi-tile">
          <div class="tiny-label">近 30 天</div>
          <div class="ledger-kpi-val">${ledger.days_30_cu.toFixed(2)} <span class="tiny-label">CU</span></div>
        </div>
        <div class="ledger-kpi-tile">
          <div class="tiny-label">闲置耗费占比</div>
          <div class="ledger-kpi-val ${ledger.idle_pct >= 30 ? "tone-warn" : ""}">${ledger.idle_pct.toFixed(1)}%</div>
        </div>
      </div>
      <div class="ledger-chart-box">
        <div class="p0-strip-row">
          <span class="tiny-label">近 14 天每日 CU 消耗</span>
          <span class="tiny-label"><span style="color:#3b82f6">■ 活跃计算</span> · <span style="color:#f59e0b">■ 闲置待机</span></span>
        </div>
        <svg class="ledger-chart-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">${barsSvg}</svg>
      </div>
      ${historyHtml}
    </section>
  `;
}
