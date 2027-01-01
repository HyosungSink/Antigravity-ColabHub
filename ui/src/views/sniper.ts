import { ICONS } from "../constants.js";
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

export function renderSniperTab(snap: Snapshot): string {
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
    ? `<span class="pill pill-warn"><span class="pulse-dot pulse-warn"></span>排队中 · 第 ${sniper?.attempts || 0} 次</span>`
    : sniper?.acquired_runtime
    ? `<span class="pill pill-ok">已抢到 ${escapeHtml(sniper.acquired_runtime.hardware)}</span>`
    : `<span class="pill pill-muted">空闲</span>`;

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
      : `<div class="tiny-label">暂无排队日志。启动后即使关闭面板，MCP 服务端仍会在后台持续低频排队并在抢到后自动预热内核与发出 macOS 通知。</div>`;

  return `
    <section class="card">
      <div class="card-head">
        <div class="item-top">
          ${ICONS.chip}
          <span class="card-title">后台排队抢算力（Sniper）</span>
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
              ? `<span class="tiny-label">下次轮询：${escapeHtml(formatLocalTime(sniper.next_attempt_at))}</span>`
              : ""
          }
        </div>
        <div class="tiny-label">后台独立运行 · 关窗不中断 · 遇 429 自动退避</div>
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
              <button type="button" class="preset-chip" data-sniper-iv="120" ${isRunning ? "disabled" : ""}>120s</button>
            </div>
          </div>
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

      <div class="create-row create-footer">
        <span class="tiny-label">
          ${sniper?.last_error ? `最近返回：${escapeHtml(sniper.last_error)}` : "抢到后自动预热内核、探测显存/机房并停止排队"}
        </span>
        ${
          isRunning
            ? `<button id="btn-sniper-stop" class="btn btn-danger btn-sm" ${state.sniperBusy ? "disabled" : ""}>
                ${ICONS.stop}<span>${state.sniperBusy ? "停止中..." : "停止抢卡"}</span>
              </button>`
            : `<button id="btn-sniper-start" class="btn btn-primary btn-sm" ${state.sniperBusy ? "disabled" : ""}>
                <span>${state.sniperBusy ? "启动中..." : `开始排队抢 ${escapeHtml(state.sniperHwDraft)}`}</span>
              </button>`
        }
      </div>
    </section>

    <section class="card">
      <div class="card-head">
        <span class="card-title">排队实时日志</span>
        <span class="tiny-label">已尝试 ${sniper?.attempts || 0} 次 · 保留最近 40 条</span>
      </div>
      <div class="sniper-log-box">${logsHtml}</div>
    </section>
  `;
}
