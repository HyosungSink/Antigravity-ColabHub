import { ICONS } from "../constants.js";
import { t } from "../i18n.js";
import {
  buildHardwareOptions,
  escapeHtml,
  formatLocalTime,
  formatModelRate,
  getHardwareRef,
  hardwareBadgeClass,
  state,
} from "../store.js";
import type { Snapshot } from "../types.js";

function renderWebSniper(snap: Snapshot): string {
  const ws = snap.web_sniper;
  const isWatching = Boolean(ws?.watching);
  const extConnected = Boolean(ws?.extension_connected);
  const hwOpts = buildHardwareOptions(snap);
  if (!hwOpts.some((o) => o.value === state.sniperHwDraft)) {
    state.sniperHwDraft = hwOpts.find((o) => o.value === "A100")?.value || hwOpts[0]?.value || "L4";
  }

  const ref = getHardwareRef(snap, state.sniperHwDraft);
  const effectiveHm = ref.supports_high_mem && state.sniperHighMemDraft;
  const rateInfo = formatModelRate(ref, effectiveHm);
  const accounts = snap.accounts?.items || [];

  const statusPill = ws?.paused_human
    ? `<span class="pill pill-warn"><span class="pulse-dot pulse-warn"></span>等待人工验证</span>`
    : isWatching
    ? `<span class="pill pill-warn"><span class="pulse-dot pulse-warn"></span>网页接管监听中 · 第 ${ws?.checks || 0} 次巡检</span>`
    : ws?.adopted_runtime
    ? `<span class="pill pill-ok">已接管 ${escapeHtml(ws.adopted_runtime.hardware)}</span>`
    : `<span class="pill pill-muted">待命</span>`;

  const extPill = extConnected
    ? `<span class="tag tag-ok">Chrome 扩展已连接 · ${escapeHtml(ws?.extension_state || "online")}</span>`
    : `<span class="tag">独立 Webhook / 手动接管模式</span>`;

  const humanBanner = ws?.paused_human
    ? `
      <div class="alert-banner alert-warn">
        <div class="alert-banner-text">
          ${ICONS.alert}
          <span>Colab 网页端触发登录确认或人机验证（${escapeHtml(ws.paused_reason || "human_check")}），已安全暂停自动操作。请在 Chrome 中手动完成后点击恢复。</span>
        </div>
        <button id="btn-web-sniper-resume" class="btn btn-primary btn-sm" ${state.webSniperBusy ? "disabled" : ""}>我已完成验证，继续</button>
      </div>
    `
    : "";

  const adopted = ws?.adopted_runtime;
  const adoptedHtml = adopted
    ? `
      <div class="sniper-acquired-card">
        <div class="item-top">
          <span class="hw-badge ${hardwareBadgeClass(adopted.hardware)}">${escapeHtml(adopted.hardware)}</span>
          <strong>已无缝接管网页端算力：${escapeHtml(adopted.session)}</strong>
          <span class="tag">${escapeHtml(adopted.shape)}</span>
          ${adopted.vram_gb ? `<span class="tag">${adopted.vram_gb} GB VRAM</span>` : ""}
          ${adopted.watchdog_applied ? `<span class="tag tag-ok">已挂看门狗</span>` : ""}
        </div>
        <div class="tiny-label">
          Endpoint: <code>${escapeHtml(adopted.endpoint)}</code>
          ${adopted.region ? ` · 机房 ${escapeHtml(adopted.region)}` : ""}
          · 接管于 ${escapeHtml(formatLocalTime(adopted.acquired_at))}
          ${adopted.vram_warning ? ` · ${escapeHtml(adopted.vram_warning)}` : ""}
        </div>
        <div class="controls">
          <button class="btn btn-primary btn-sm" data-use-console="${escapeHtml(adopted.session)}">${ICONS.terminal}<span>进入直连控制台</span></button>
          <button class="btn btn-secondary btn-sm" id="btn-sniper-goto-overview">回概览查看显存与 SSH</button>
        </div>
      </div>
    `
    : "";

  const bridgeRunning = Boolean(ws?.bridge_running);
  const rawWebhook = state.webBridgeSecrets?.webhook_url || "";
  const rawToken = state.webBridgeSecrets?.bridge_token || "";
  const maskedWebhook = ws?.webhook_url || (ws?.bridge_url && ws?.bridge_token_masked ? `${ws.bridge_url}/webhook/${ws.bridge_token_masked}` : "");
  const webhookDisplay = maskedWebhook
    ? state.webSniperShowBridgeToken && rawWebhook
      ? rawWebhook
      : maskedWebhook
    : "启动监听或刷新后自动就绪";
  const tokenDisplay = ws?.bridge_token_masked
    ? state.webSniperShowBridgeToken && rawToken
      ? rawToken
      : ws.bridge_token_masked
    : "—";

  const logs = ws?.logs || [];
  const logsHtml =
    logs.length > 0
      ? logs
          .map(
            (l) => `
          <div class="sniper-log-row sniper-log-${escapeHtml(l.level)}">
            <span class="sniper-log-time">${escapeHtml(l.time)}</span>
            <span class="sniper-log-msg">${escapeHtml(l.message)}</span>
          </div>`
          )
          .join("")
      : `<div class="tiny-label">暂无网页接管日志。打开浏览器访问 colab.research.google.com 手动点连、接入 colab-gpu-grabber Webhook 或加载内置 Chrome 扩展即可使用浏览器原生分配通道。</div>`;

  return `
    <section class="card">
      <div class="card-head">
        <div class="item-top">
          ${ICONS.chip}
          <span class="card-title">网页端抢卡与自动接管（推荐）</span>
        </div>
        ${statusPill}
      </div>

      ${humanBanner}
      ${adoptedHtml}

      <div class="sniper-status-bar">
        <div class="sniper-status-main">
          <strong>${escapeHtml(ws?.status_text || "就绪：等待浏览器抢卡或 Webhook 触发")}</strong>
          ${extPill}
        </div>
        <div class="tiny-label">
          走浏览器 Colab Web 原生分配通道（规避旧 CLI 30s 503 截断），抢到后由 ColabHub 自动接管并完成显存验收、密钥内存注入、挂看门狗与初始化。
          ${ws?.webhook_hits ? ` · 已收到 Webhook ${ws.webhook_hits} 次` : ""}
        </div>
      </div>

      <div class="web-bridge-box">
        <div class="web-bridge-head">
          <strong>本地回环桥接（127.0.0.1 · 零 Cookie 权限）</strong>
          <div class="controls">
            <button type="button" id="btn-web-open-colab" class="btn btn-secondary btn-sm">打开 Colab 网页端</button>
            <button type="button" id="btn-web-adopt-now" class="btn btn-secondary btn-sm" ${state.webSniperBusy ? "disabled" : ""}>
              ${state.webSniperBusy ? "扫描中..." : "立即接管当前网页实例"}
            </button>
          </div>
        </div>

        <div class="web-bridge-row">
          <span class="web-bridge-label">Webhook URL</span>
          <code class="web-bridge-code" title="可直接填入 colab-gpu-grabber 自定义 Webhook 推送地址">${escapeHtml(webhookDisplay)}</code>
          <div class="controls">
            <button type="button" id="btn-copy-webhook" class="btn btn-secondary btn-xs" ${!bridgeRunning ? "disabled" : ""}>
              ${state.copiedKey === "web_webhook" ? "已复制" : "复制 Webhook"}
            </button>
            <button type="button" id="btn-toggle-bridge-token" class="btn btn-secondary btn-xs" ${!bridgeRunning ? "disabled" : ""}>
              ${state.webSniperShowBridgeToken ? "隐藏" : "明文"}
            </button>
            <button type="button" id="btn-rotate-bridge-token" class="btn btn-secondary btn-xs" ${state.webSniperBusy ? "disabled" : ""}>
              轮换 Token
            </button>
          </div>
        </div>

        <div class="web-bridge-row">
          <span class="web-bridge-label">Chrome 伴生扩展</span>
          <code class="web-bridge-code" title="Chrome -> chrome://extensions -> 开发者模式 -> 加载已解压的扩展程序">${escapeHtml(ws?.extension_dir || "~/.gemini/config/plugins/colabhub/extension")}</code>
          <div class="controls">
            <button type="button" id="btn-copy-ext-dir" class="btn btn-secondary btn-xs">
              ${state.copiedKey === "web_ext_dir" ? "已复制" : "复制路径"}
            </button>
            <button type="button" id="btn-copy-bridge-url" class="btn btn-secondary btn-xs" ${!ws?.bridge_url ? "disabled" : ""}>
              ${state.copiedKey === "web_bridge_url" ? "已复制" : "复制地址"}
            </button>
            <button type="button" id="btn-copy-bridge-token" class="btn btn-secondary btn-xs" ${!bridgeRunning ? "disabled" : ""}>
              ${state.copiedKey === "web_bridge_token" ? "已复制" : `Token: ${escapeHtml(tokenDisplay)}`}
            </button>
          </div>
        </div>
      </div>

      <div class="hw-picker">
        ${hwOpts
          .map((o) => {
            const selected = state.sniperHwDraft === o.value;
            const itemRef = getHardwareRef(snap, o.value);
            const itemRate = formatModelRate(itemRef, false);
            return `
              <button
                type="button"
                class="hw-chip ${selected ? "hw-chip-selected" : ""}"
                data-sniper-hw="${escapeHtml(o.value)}"
                ${isWatching || state.webSniperBusy ? "disabled" : ""}
              >
                <span class="hw-chip-dot ${hardwareBadgeClass(o.value)}"></span>
                <span class="hw-chip-name">${escapeHtml(o.label)}</span>
                <span class="hw-chip-vram">${escapeHtml(itemRef.vram)}${itemRate.rate !== null ? ` · ${itemRate.isLive ? "" : "~"}${itemRate.rate.toFixed(2)}/hr` : ""}</span>
              </button>
            `;
          })
          .join("")}
      </div>

      <div class="settings-grid settings-grid-3 sniper-form-grid">
        <div class="field-col">
          <label class="field-label" for="sniper-account-select">接管账号（需与浏览器一致）</label>
          <select id="sniper-account-select" class="select-input" ${isWatching || state.webSniperBusy ? "disabled" : ""}>
            <option value="" ${!state.sniperAccountDraft ? "selected" : ""}>当前激活账号</option>
            ${accounts
              .map(
                (a) =>
                  `<option value="${escapeHtml(a.id)}" ${state.sniperAccountDraft === a.id ? "selected" : ""}>${escapeHtml(a.label ? `${a.label} (${a.email})` : a.email)}</option>`
              )
              .join("")}
          </select>
        </div>

        <div class="field-col">
          <label class="field-label" for="sniper-fallback-input">伴生扩展顺位回退队列（可选）</label>
          <div class="input-with-presets">
            <input
              id="sniper-fallback-input"
              class="code-input"
              type="text"
              placeholder="如 G4,A100,L4"
              value="${escapeHtml(state.sniperFallbackDraft)}"
              ${isWatching || state.webSniperBusy ? "disabled" : ""}
            />
            <div class="preset-mini-row">
              <button type="button" class="preset-chip" data-sniper-fb="G4,A100" ${isWatching ? "disabled" : ""}>→G4→A100</button>
              <button type="button" class="preset-chip" data-sniper-fb="A100,L4" ${isWatching ? "disabled" : ""}>→A100→L4</button>
            </div>
          </div>
        </div>

        <div class="field-col">
          <label class="field-label" for="sniper-min-vram-select">最低显存验收</label>
          <select id="sniper-min-vram-select" class="select-input" ${isWatching || state.webSniperBusy ? "disabled" : ""}>
            <option value="0" ${state.sniperMinVramDraft === 0 ? "selected" : ""}>不限（直接保留）</option>
            <option value="16" ${state.sniperMinVramDraft === 16 ? "selected" : ""}>≥ 16 GB</option>
            <option value="24" ${state.sniperMinVramDraft === 24 ? "selected" : ""}>≥ 24 GB (L4/A100+)</option>
            <option value="40" ${state.sniperMinVramDraft === 40 ? "selected" : ""}>≥ 40 GB (A100+)</option>
            <option value="80" ${state.sniperMinVramDraft === 80 ? "selected" : ""}>≥ 80 GB (防 A100 40G 降级)</option>
          </select>
        </div>
      </div>

      <div class="settings-grid settings-grid-3 sniper-form-grid">
        <div class="field-col">
          <label class="field-label" for="web-sniper-wd-max">接管后定时自停 (分钟，0=不限)</label>
          <input
            id="web-sniper-wd-max"
            class="code-input"
            type="number"
            min="0"
            max="1440"
            step="30"
            value="${state.webSniperWdMaxMinDraft}"
            ${isWatching || state.webSniperBusy ? "disabled" : ""}
          />
        </div>
        <div class="field-col">
          <label class="field-label" for="web-sniper-wd-idle">接管后闲置自停 (分钟，0=不限)</label>
          <input
            id="web-sniper-wd-idle"
            class="code-input"
            type="number"
            min="0"
            max="720"
            step="10"
            value="${state.webSniperWdIdleMinDraft}"
            ${isWatching || state.webSniperBusy ? "disabled" : ""}
          />
        </div>
        <div class="field-col">
          <label class="field-label">显存拒收与内存选项</label>
          <label class="checkbox-label">
            <input
              id="web-sniper-auto-reject"
              type="checkbox"
              ${state.webSniperAutoRejectDraft ? "checked" : ""}
              ${isWatching || state.webSniperBusy ? "disabled" : ""}
            />
            <span>显存不达标自动释放重抽</span>
          </label>
          <label class="checkbox-label ${!ref.supports_high_mem ? "label-disabled" : ""}">
            <input
              id="sniper-hm-check"
              type="checkbox"
              ${effectiveHm ? "checked" : ""}
              ${isWatching || state.webSniperBusy || !ref.supports_high_mem ? "disabled" : ""}
            />
            <span>High-RAM (${escapeHtml(rateInfo.text)})</span>
          </label>
        </div>
      </div>

      <div class="settings-grid settings-grid-3 sniper-form-grid">
        <div class="field-col">
          <label class="field-label" for="web-sniper-wd-spend">接管后消费上限 (CU，0=不限)</label>
          <input
            id="web-sniper-wd-spend"
            class="code-input"
            type="number"
            min="0"
            max="100000"
            step="5"
            value="${state.webSniperWdSpendCapDraft}"
            ${isWatching || state.webSniperBusy ? "disabled" : ""}
          />
        </div>
        <div class="field-col">
          <label class="field-label" for="web-sniper-keep-paths">停前备份路径（逗号分隔，可选）</label>
          <input
            id="web-sniper-keep-paths"
            class="code-input"
            type="text"
            placeholder="如 /content/checkpoints"
            value="${escapeHtml(state.webSniperKeepPathsDraft)}"
            ${isWatching || state.webSniperBusy ? "disabled" : ""}
          />
        </div>
        <div class="field-col">
          <label class="field-label" for="web-sniper-keep-local">停前拉回本机目录（可选）</label>
          <input
            id="web-sniper-keep-local"
            class="code-input"
            type="text"
            placeholder="如 ~/Downloads/colabhub_keep"
            value="${escapeHtml(state.webSniperKeepLocalDraft)}"
            ${isWatching || state.webSniperBusy ? "disabled" : ""}
          />
        </div>
      </div>

      <div class="field-col sniper-init-col">
        <label class="field-label" for="sniper-init-script-input">接管并验收通过后自动执行初始化脚本（可选，后台运行）</label>
        <input
          id="sniper-init-script-input"
          class="code-input"
          type="text"
          placeholder="如 pip install -q vllm && nvidia-smi"
          value="${escapeHtml(state.sniperInitScriptDraft)}"
          ${isWatching || state.webSniperBusy ? "disabled" : ""}
        />
      </div>

      <div class="create-row create-footer">
        <span class="tiny-label">
          ${ws?.last_error ? `最近提示：${escapeHtml(ws.last_error)}` : "Webhook 触发 <100ms 瞬时响应 + 8s 兜底巡检，即使不装扩展手动在浏览器点连也能自动接管"}
        </span>
        ${
          isWatching
            ? `<button id="btn-web-sniper-stop" class="btn btn-danger btn-sm" ${state.webSniperBusy ? "disabled" : ""}>
                ${ICONS.stop}<span>${state.webSniperBusy ? "停止中..." : "停止网页监听"}</span>
              </button>`
            : `<button id="btn-web-sniper-start" class="btn btn-primary btn-sm" ${state.webSniperBusy ? "disabled" : ""}>
                <span>${state.webSniperBusy ? "启动中..." : `开启网页接管监听 (${escapeHtml(state.sniperHwDraft)})`}</span>
              </button>`
        }
      </div>
    </section>

    <section class="card">
      <div class="card-head">
        <span class="card-title">网页抢卡与自动接管日志</span>
        <span class="tiny-label">巡检 ${ws?.checks || 0} 次 · Webhook ${ws?.webhook_hits || 0} 次</span>
      </div>
      <div class="sniper-log-box">${logsHtml}</div>
    </section>
  `;
}

function renderCliSniper(snap: Snapshot): string {
  const sniper = snap.sniper;
  const isRunning = Boolean(sniper?.running);
  const hwOpts = buildHardwareOptions(snap);
  if (!hwOpts.some((o) => o.value === state.sniperHwDraft)) {
    state.sniperHwDraft = hwOpts.find((o) => o.value === "L4")?.value || hwOpts[0]?.value || "CPU";
  }

  const ref = getHardwareRef(snap, state.sniperHwDraft);
  const effectiveHm = ref.supports_high_mem && state.sniperHighMemDraft;
  const rateInfo = formatModelRate(ref, effectiveHm);
  const accounts = snap.accounts?.items || [];

  const statusPill = isRunning
    ? `<span class="pill pill-warn"><span class="pulse-dot pulse-warn"></span>${
        sniper?.scheduled_start_at ? "预约等待中" : `排队中 · 第 ${sniper?.attempts || 0} 轮`
      }</span>`
    : sniper?.acquired_runtime
    ? `<span class="pill pill-ok">已抢到 ${escapeHtml(sniper.acquired_runtime.hardware)}</span>`
    : `<span class="pill pill-muted">空闲</span>`;

  const guardBadges: string[] = [];
  if (sniper?.targets_queue && sniper.targets_queue.length > 1) {
    guardBadges.push(
      `回退队列: ${sniper.targets_queue.map((t) => t.accelerator).join(" → ")}`
    );
  }
  if (sniper?.min_vram_gb && sniper.min_vram_gb > 0) {
    guardBadges.push(
      `显存验收 ≥${sniper.min_vram_gb}GB${
        sniper.vram_rejections ? `（已拦截降级 ${sniper.vram_rejections} 次）` : ""
      }`
    );
  }
  if (sniper?.anti_dup_recoveries && sniper.anti_dup_recoveries > 0) {
    guardBadges.push(`防重复开卡接管 ${sniper.anti_dup_recoveries} 次`);
  }
  if (sniper?.accounts_count && sniper.accounts_count > 1) {
    guardBadges.push(`${sniper.accounts_count} 账号轮询`);
  }

  const backoffHtml =
    isRunning && sniper && sniper.backoff_seconds > 0
      ? `<div class="alert-banner alert-warn">
          <div class="alert-banner-text">
            ${ICONS.alert}
            <span>已触发 HTTP 429 自动退避（当前冷却 <strong>${sniper.backoff_seconds}s</strong>，下次尝试：${escapeHtml(formatLocalTime(sniper.next_attempt_at))}）</span>
          </div>
        </div>`
      : "";

  const acquiredHtml = sniper?.acquired_runtime
    ? `
      <div class="sniper-acquired-card">
        <div class="item-top">
          <span class="hw-badge ${hardwareBadgeClass(sniper.acquired_runtime.hardware)}">${escapeHtml(sniper.acquired_runtime.hardware)}</span>
          <strong>已成功抢到云端算力：${escapeHtml(sniper.acquired_runtime.session)}</strong>
          <span class="tag">${escapeHtml(sniper.acquired_runtime.shape)}</span>
        </div>
        <div class="tiny-label">Endpoint: <code>${escapeHtml(sniper.acquired_runtime.endpoint)}</code> · 分配于 ${escapeHtml(formatLocalTime(sniper.acquired_runtime.acquired_at))}</div>
        <div class="controls">
          <button class="btn btn-primary btn-sm" data-use-console="${escapeHtml(sniper.acquired_runtime.session)}">${ICONS.terminal}<span>进入直连控制台</span></button>
          <button class="btn btn-secondary btn-sm" id="btn-sniper-goto-overview">回概览查看显存与机房</button>
        </div>
      </div>
    `
    : "";

  const logs = sniper?.logs || [];
  const logsHtml =
    logs.length > 0
      ? logs
          .map(
            (l) => `
          <div class="sniper-log-row sniper-log-${escapeHtml(l.level)}">
            <span class="sniper-log-time">${escapeHtml(l.time)}</span>
            <span class="sniper-log-msg">${escapeHtml(l.message)}</span>
          </div>`
          )
          .join("")
      : `<div class="tiny-label">暂无排队日志。后台无浏览器纯 CLI 模式，支持多账号轮询、显存验收与预约定时。</div>`;

  return `
    <section class="card">
      <div class="card-head">
        <div class="item-top">
          ${ICONS.chip}
          <span class="card-title">后台 CLI 抢算力（无浏览器模式）</span>
        </div>
        ${statusPill}
      </div>

      ${backoffHtml}
      ${acquiredHtml}

      <div class="sniper-status-bar">
        <div class="sniper-status-main">
          <strong>${escapeHtml(sniper?.status_text || "空闲")}</strong>
          ${
            isRunning && sniper?.next_attempt_at
              ? `<span class="tiny-label">${
                  sniper.scheduled_start_at ? "预约开抢：" : "下次轮询："
                }${escapeHtml(formatLocalTime(sniper.next_attempt_at))}</span>`
              : ""
          }
        </div>
        <div class="tiny-label">${
          guardBadges.length > 0
            ? escapeHtml(guardBadges.join(" · "))
            : "内置防重复开卡对账 · 遇 429 自动退避 · 关窗不中断（高峰期稀缺卡建议切换「网页抢卡」）"
        }</div>
      </div>

      <div class="hw-picker">
        ${hwOpts
          .map((o) => {
            const selected = state.sniperHwDraft === o.value;
            const itemRef = getHardwareRef(snap, o.value);
            const itemRate = formatModelRate(itemRef, false);
            return `
              <button
                type="button"
                class="hw-chip ${selected ? "hw-chip-selected" : ""}"
                data-sniper-hw="${escapeHtml(o.value)}"
                ${isRunning || state.sniperBusy ? "disabled" : ""}
              >
                <span class="hw-chip-dot ${hardwareBadgeClass(o.value)}"></span>
                <span class="hw-chip-name">${escapeHtml(o.label)}</span>
                <span class="hw-chip-vram">${escapeHtml(itemRef.vram)}${itemRate.rate !== null ? ` · ${itemRate.isLive ? "" : "~"}${itemRate.rate.toFixed(2)}/hr` : ""}</span>
              </button>
            `;
          })
          .join("")}
      </div>

      <div class="settings-grid settings-grid-3 sniper-form-grid">
        <div class="field-col">
          <label class="field-label" for="sniper-account-select">目标账号</label>
          <select id="sniper-account-select" class="select-input" ${isRunning || state.sniperBusy ? "disabled" : ""}>
            <option value="" ${!state.sniperAccountDraft ? "selected" : ""}>当前激活账号</option>
            ${
              accounts.length > 1
                ? `<option value="all" ${state.sniperAccountDraft === "all" ? "selected" : ""}>全部 ${accounts.length} 个已登录账号轮询</option>`
                : ""
            }
            ${accounts
              .map(
                (a) =>
                  `<option value="${escapeHtml(a.id)}" ${state.sniperAccountDraft === a.id ? "selected" : ""}>${escapeHtml(a.label ? `${a.label} (${a.email})` : a.email)}</option>`
              )
              .join("")}
          </select>
        </div>

        <div class="field-col">
          <label class="field-label" for="sniper-interval-input">轮询间隔 (15~300 秒)</label>
          <div class="input-with-presets">
            <input
              id="sniper-interval-input"
              class="code-input"
              type="number"
              min="15"
              max="300"
              step="5"
              value="${state.sniperIntervalDraft}"
              ${isRunning || state.sniperBusy ? "disabled" : ""}
            />
            <div class="preset-mini-row">
              <button type="button" class="preset-chip" data-sniper-iv="15" ${isRunning ? "disabled" : ""}>15s</button>
              <button type="button" class="preset-chip" data-sniper-iv="30" ${isRunning ? "disabled" : ""}>30s</button>
              <button type="button" class="preset-chip" data-sniper-iv="60" ${isRunning ? "disabled" : ""}>60s</button>
            </div>
          </div>
        </div>

        <div class="field-col">
          <label class="field-label" for="sniper-min-vram-select">最低显存验收 (防降级)</label>
          <select id="sniper-min-vram-select" class="select-input" ${isRunning || state.sniperBusy ? "disabled" : ""}>
            <option value="0" ${state.sniperMinVramDraft === 0 ? "selected" : ""}>不限（直接保留）</option>
            <option value="16" ${state.sniperMinVramDraft === 16 ? "selected" : ""}>≥ 16 GB</option>
            <option value="24" ${state.sniperMinVramDraft === 24 ? "selected" : ""}>≥ 24 GB (L4/A100+)</option>
            <option value="40" ${state.sniperMinVramDraft === 40 ? "selected" : ""}>≥ 40 GB (A100+)</option>
            <option value="80" ${state.sniperMinVramDraft === 80 ? "selected" : ""}>≥ 80 GB (防 A100 40G 降级)</option>
          </select>
        </div>
      </div>

      <div class="settings-grid settings-grid-3 sniper-form-grid">
        <div class="field-col">
          <label class="field-label" for="sniper-fallback-input">优先级回退队列（可选）</label>
          <div class="input-with-presets">
            <input
              id="sniper-fallback-input"
              class="code-input"
              type="text"
              placeholder="如 A100,L4,T4"
              value="${escapeHtml(state.sniperFallbackDraft)}"
              ${isRunning || state.sniperBusy ? "disabled" : ""}
            />
            <div class="preset-mini-row">
              <button type="button" class="preset-chip" data-sniper-fb="A100,L4" ${isRunning ? "disabled" : ""}>→A100→L4</button>
              <button type="button" class="preset-chip" data-sniper-fb="L4,T4" ${isRunning ? "disabled" : ""}>→L4→T4</button>
            </div>
          </div>
        </div>

        <div class="field-col">
          <label class="field-label" for="sniper-start-at-input">预约开抢时间（可选）</label>
          <input
            id="sniper-start-at-input"
            class="code-input"
            type="text"
            placeholder="留空立即开抢，或填 02:30"
            value="${escapeHtml(state.sniperStartAtDraft)}"
            ${isRunning || state.sniperBusy ? "disabled" : ""}
          />
        </div>

        <div class="field-col">
          <label class="field-label">内存规格与参考费率</label>
          <label class="checkbox-label ${!ref.supports_high_mem ? "label-disabled" : ""}">
            <input
              id="sniper-hm-check"
              type="checkbox"
              ${effectiveHm ? "checked" : ""}
              ${isRunning || state.sniperBusy || !ref.supports_high_mem ? "disabled" : ""}
            />
            <span>High-RAM (${escapeHtml(rateInfo.text)})</span>
          </label>
        </div>
      </div>

      <div class="field-col sniper-init-col">
        <label class="field-label" for="sniper-init-script-input">抢到并验收通过后自动执行初始化脚本（可选，后台脱钩运行）</label>
        <input
          id="sniper-init-script-input"
          class="code-input"
          type="text"
          placeholder="如 pip install -q vllm && nvidia-smi"
          value="${escapeHtml(state.sniperInitScriptDraft)}"
          ${isRunning || state.sniperBusy ? "disabled" : ""}
        />
      </div>

      <div class="create-row create-footer">
        <span class="tiny-label">
          ${sniper?.last_error ? `最近返回：${escapeHtml(sniper.last_error)}` : "抢到后自动探测显存/机房，不达标自动释放重抽，超时自动对账防重复开卡"}
        </span>
        ${
          isRunning
            ? `<button id="btn-sniper-stop" class="btn btn-danger btn-sm" ${state.sniperBusy ? "disabled" : ""}>
                ${ICONS.stop}<span>${state.sniperBusy ? "停止中..." : "停止抢卡"}</span>
              </button>`
            : `<button id="btn-sniper-start" class="btn btn-primary btn-sm" ${state.sniperBusy ? "disabled" : ""}>
                <span>${state.sniperBusy ? "启动中..." : `开始抢 ${escapeHtml(state.sniperHwDraft)}${state.sniperFallbackDraft.trim() ? ` (含回退)` : ""}`}</span>
              </button>`
        }
      </div>
    </section>

    <section class="card">
      <div class="card-head">
        <span class="card-title">排队实时日志</span>
        <span class="tiny-label">已尝试 ${sniper?.attempts || 0} 轮 · 保留最近 60 条</span>
      </div>
      <div class="sniper-log-box">${logsHtml}</div>
    </section>
  `;
}

function renderStockHeatmapCard(snap: Snapshot): string {
  const hm = snap.heatmap || snap.sniper?.heatmap;
  const hws = hm?.hardwares || [];
  const throttled = snap.sniper?.throttled_cards || [];
  const hotPoolOn = snap.preferences?.hot_pool_focus !== false;

  const axisHours = Array.from({ length: 24 }, (_, h) =>
    h % 4 === 0 ? `<span>${String(h).padStart(2, "0")}</span>` : `<span></span>`
  ).join("");

  const rowsHtml =
    hws.length === 0
      ? `<div class="tiny-label">${escapeHtml(t("暂无近 7 天抢卡放货样本。启动网页或后台抢卡后，将自动统计各卡型在 0–23 时的放货命中热力图。", "No 7-day sniping samples yet. Attempts and hits will automatically build the Hardware × 24h release heatmap."))}</div>`
      : `
        <div class="heatmap-wrap">
          <div class="heatmap-hours-axis"><span></span>${axisHours}</div>
          ${hws
            .map((hw) => {
              const cells = hm?.matrix?.[hw] || [];
              const cellsHtml = Array.from({ length: 24 }, (_, hr) => {
                const c = cells[hr] || { hour: hr, attempts: 0, hits: 0, rate: 0 };
                let cls = "";
                if (c.hits > 0 && c.rate >= 0.35) cls = "hm-lv3";
                else if (c.hits > 0) cls = "hm-lv2";
                else if (c.attempts > 0) cls = "hm-lv1";
                const tip = `${hw} ${String(hr).padStart(2, "0")}:00 · ${c.hits}/${c.attempts} (${Math.round(c.rate * 100)}%)`;
                return `<div class="heatmap-cell ${cls}" title="${escapeHtml(tip)}"></div>`;
              }).join("");
              return `<div class="heatmap-row"><span class="heatmap-hw">${escapeHtml(hw)}</span>${cellsHtml}</div>`;
            })
            .join("")}
        </div>
      `;

  const bestWindows = hm?.best_windows || [];
  const bestHtml =
    bestWindows.length > 0
      ? `<div class="preset-mini-row" style="margin-top:8px">
          <span class="tiny-label">${escapeHtml(t("高命中窗口：", "Peak windows:"))}</span>
          ${bestWindows
            .slice(0, 4)
            .map(
              (w) =>
                `<span class="tag">${escapeHtml(w.hardware)} ${escapeHtml(w.hour_label)} (${Math.round(w.rate * 100)}%)</span>`
            )
            .join("")}
        </div>`
      : "";

  return `
    <section class="card">
      <div class="card-head">
        <div class="item-top">
          <span class="card-title">${escapeHtml(t("近 7 天放货热力统计（卡型 × 24h）", "7-Day Stock Release Heatmap (GPU × 24h)"))}</span>
          <span class="pill ${hotPoolOn ? "pill-ok" : "pill-muted"}">${escapeHtml(hotPoolOn ? t("动态热池已开", "Hot-Pool ON") : t("热池已关", "Hot-Pool OFF"))}</span>
        </div>
        <span class="tiny-label">${hm?.total_hits ?? 0}/${hm?.total_attempts ?? 0} (${Math.round((hm?.overall_hit_rate ?? 0) * 100)}%)</span>
      </div>
      ${
        throttled.length > 0
          ? `<div class="tiny-label" style="margin-bottom:6px">${escapeHtml(t(`冷卡自动降频（每 3 轮探测 1 次）：${throttled.join(", ")}`, `Cold cards throttled (1/3 rounds): ${throttled.join(", ")}`))}</div>`
          : ""
      }
      ${rowsHtml}
      ${bestHtml}
    </section>
  `;
}

export function renderSniperTab(snap: Snapshot): string {
  const webActive = Boolean(snap.web_sniper?.watching);
  const webPaused = Boolean(snap.web_sniper?.paused_human);
  const cliActive = Boolean(snap.sniper?.running);
  const mode = state.sniperMode;

  const modeBar = `
    <div class="sniper-mode-bar" role="tablist">
      <button
        type="button"
        id="btn-sniper-mode-web"
        class="sniper-mode-btn ${mode === "web" ? "sniper-mode-active" : ""}"
      >
        <span>${escapeHtml(t("网页抢卡（推荐）", "Web Sniper (Recommended)"))}</span>
        ${webActive || webPaused ? `<span class="pulse-dot pulse-warn"></span>` : ""}
      </button>
      <button
        type="button"
        id="btn-sniper-mode-cli"
        class="sniper-mode-btn ${mode === "cli" ? "sniper-mode-active" : ""}"
      >
        <span>${escapeHtml(t("后台 API 抢卡", "Headless API Sniper"))}</span>
        ${cliActive ? `<span class="pulse-dot pulse-warn"></span>` : ""}
      </button>
    </div>
  `;

  return `${modeBar}${mode === "web" ? renderWebSniper(snap) : renderCliSniper(snap)}${renderStockHeatmapCard(snap)}`;
}
