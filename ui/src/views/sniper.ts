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
import { renderBlankNotebookCleanupPanel } from "./drive_cleanup.js";

function formatCountdownHuman(sec: number): string {
  const s = Math.max(0, Math.floor(sec));
  if (s < 120) return `${s}s`;
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (h > 0) return m > 0 ? `${h}h ${m}m` : `${h}h`;
  return `${m}m`;
}

function renderOffPeakBanner(snap: Snapshot, locked: boolean): string {
  const op = snap.sniper?.off_peak_window || snap.web_sniper?.off_peak_window;
  if (!op) return "";
  const isZh = state.uiLocale !== "en";
  const pillClass = op.is_prime ? "pill-ok" : op.is_peak ? "pill-warn" : "pill-ok";
  const label = isZh ? op.label_zh : op.label_en;
  const advice = isZh ? op.advice_zh : op.advice_en;
  const primeRange = op.windows_local?.prime || "07:00–10:00";
  const offpeakRange = op.windows_local?.offpeak || "04:00–16:00";
  const primeStart = op.windows_local?.prime_start_hhmm || "07:00";

  return `
    <div class="web-bridge-box" style="margin-bottom:12px">
      <div class="web-bridge-head">
        <div class="item-top">
          <strong>${escapeHtml(t("全球算力潮汐（错峰参考）", "Global GPU Supply Tide (Off-Peak)"))}</strong>
          <span class="pill ${pillClass}">${escapeHtml(label)}</span>
          ${op.heatmap_boosted ? `<span class="tag tag-ok">${escapeHtml(t("热力图实测加成", "Heatmap Boosted"))}</span>` : ""}
        </div>
        ${
          !locked && op.is_peak
            ? `<div class="controls">
                <button type="button" id="btn-offpeak-quick-adaptive" class="btn btn-secondary btn-xs">${escapeHtml(t("设为智能错峰变频", "Use Adaptive Off-Peak"))}</button>
                <button type="button" id="btn-offpeak-quick-prime" class="btn btn-primary btn-xs" data-prime-hhmm="${escapeHtml(primeStart)}">${escapeHtml(t(`预约黄金窗 (${primeStart})`, `Schedule Prime (${primeStart})`))}</button>
              </div>`
            : `<span class="tiny-label">${escapeHtml(t(`黄金窗 ${primeRange} & 周末 · 低谷 ${offpeakRange}`, `Prime ${primeRange} & Weekends · Off-Peak ${offpeakRange}`))}</span>`
        }
      </div>
      <div class="tiny-label">${escapeHtml(advice)}</div>
      ${
        op.is_peak
          ? `<div class="tiny-label" style="margin-top:4px">${escapeHtml(
              t(
                `本机时区参考：黄金错峰 ${primeRange} & 全周末 · 错峰低谷 ${offpeakRange} · 下个低谷 ${op.next_offpeak_local} · 下个黄金窗 ${op.next_prime_local}`,
                `Local windows: Prime ${primeRange} & Weekends · Off-Peak ${offpeakRange} · Next off-peak ${op.next_offpeak_local} · Next prime ${op.next_prime_local}`
              )
            )}</div>`
          : ""
      }
    </div>
  `;
}

function renderOffPeakControls(snap: Snapshot, disabled: boolean, includeStartAt: boolean): string {
  const op = snap.sniper?.off_peak_window || snap.web_sniper?.off_peak_window;
  const primeStart = op?.windows_local?.prime_start_hhmm || "07:00";
  const offPeakSelect = `
    <div class="field-col">
      <label class="field-label" for="sniper-off-peak-select">${escapeHtml(t("错峰抢卡策略", "Off-Peak Strategy"))}</label>
      <select id="sniper-off-peak-select" class="select-input" ${disabled ? "disabled" : ""}>
        <option value="off" ${state.sniperOffPeakModeDraft === "off" ? "selected" : ""}>${escapeHtml(t("关闭（固定间隔）", "Off (Fixed Interval)"))}</option>
        <option value="adaptive" ${state.sniperOffPeakModeDraft === "adaptive" ? "selected" : ""}>${escapeHtml(t("智能错峰变频（高峰降频 90s+ · 黄金窗提速）", "Adaptive (Slow 90s+ Peak · Fast Prime)"))}</option>
        <option value="offpeak_only" ${state.sniperOffPeakModeDraft === "offpeak_only" ? "selected" : ""}>${escapeHtml(t("仅错峰窗口抢（欧美高峰自动休眠等放货）", "Off-Peak Only (Sleep During EU/US Peak)"))}</option>
      </select>
    </div>
  `;
  if (!includeStartAt) return offPeakSelect;
  return `
    <div class="settings-grid sniper-form-grid">
      ${offPeakSelect}
      <div class="field-col">
        <label class="field-label" for="sniper-start-at-input">${escapeHtml(t("预约开抢时间（可选）", "Scheduled Start (Optional)"))}</label>
        <div class="input-with-presets">
          <input
            id="sniper-start-at-input"
            class="code-input"
            type="text"
            placeholder="${escapeHtml(t("留空立即开抢，或填 07:00 / next_offpeak", "Blank=now, or HH:MM / next_offpeak"))}"
            value="${escapeHtml(state.sniperStartAtDraft)}"
            ${disabled ? "disabled" : ""}
          />
          <div class="preset-mini-row">
            <button type="button" class="preset-chip" data-sniper-start="06:00" ${disabled ? "disabled" : ""}>06:00</button>
            <button type="button" class="preset-chip" data-sniper-start="${escapeHtml(primeStart)}" ${disabled ? "disabled" : ""}>${escapeHtml(t(`黄金窗 ${primeStart}`, `Prime ${primeStart}`))}</button>
            <button type="button" class="preset-chip" data-sniper-start="next_offpeak" ${disabled ? "disabled" : ""}>${escapeHtml(t("下个错峰", "Next Off-Peak"))}</button>
            ${state.sniperStartAtDraft ? `<button type="button" class="preset-chip" data-sniper-start="" ${disabled ? "disabled" : ""}>${escapeHtml(t("清空", "Clear"))}</button>` : ""}
          </div>
        </div>
      </div>
    </div>
  `;
}

function renderSniperDrivePresetRow(snap: Snapshot, disabled: boolean): string {
  const driveAccounts = snap.drive_auth?.accounts || [];
  if (
    state.sniperDriveAccountDraft &&
    !driveAccounts.some((da) => da.id === state.sniperDriveAccountDraft)
  ) {
    state.sniperDriveAccountDraft = "";
  }
  const hasDriveReady = Boolean(snap.drive_auth?.ready);
  const roConflictWarn =
    state.sniperAutoMountDriveDraft &&
    state.sniperDriveReadOnlyDraft &&
    Boolean(state.webSniperKeepPathsDraft.trim()) &&
    !state.webSniperKeepLocalDraft.trim();

  return `
    <div class="settings-grid settings-grid-3 sniper-form-grid">
      <div class="field-col">
        <label class="field-label">${escapeHtml(t("抢到后自动挂载 Drive", "Auto-Mount Drive on Acquire"))}</label>
        <label class="checkbox-label">
          <input
            id="sniper-auto-mount-drive"
            type="checkbox"
            ${state.sniperAutoMountDriveDraft ? "checked" : ""}
            ${disabled ? "disabled" : ""}
          />
          <span>${escapeHtml(
            hasDriveReady
              ? t("抢到后自动零浏览器挂载 Drive", "Auto-mount Drive (zero-browser)")
              : t("抢到后自动挂载 Drive（需先在账号抽屉授权）", "Auto-mount Drive (authorize in Accounts first)")
          )}</span>
        </label>
      </div>
      <div class="field-col">
        <label class="field-label">${escapeHtml(t("挂载权限模式", "Mount Mode"))}</label>
        <label class="checkbox-label ${!state.sniperAutoMountDriveDraft ? "label-disabled" : ""}">
          <input
            id="sniper-drive-readonly"
            type="checkbox"
            ${state.sniperDriveReadOnlyDraft ? "checked" : ""}
            ${disabled || !state.sniperAutoMountDriveDraft ? "disabled" : ""}
          />
          <span>${escapeHtml(t("只读挂载 (RO，防误删数据盘)", "Read-Only (RO, protect dataset)"))}</span>
        </label>
      </div>
      <div class="field-col">
        <label class="field-label" for="sniper-drive-account-select">${escapeHtml(t("目标 Drive 账号（支持跨账号共享盘）", "Drive Account (Cross-Account)"))}</label>
        <select
          id="sniper-drive-account-select"
          class="select-input"
          ${disabled || !state.sniperAutoMountDriveDraft ? "disabled" : ""}
        >
          <option value="" ${!state.sniperDriveAccountDraft ? "selected" : ""}>${escapeHtml(
            snap.drive_auth?.default_drive_account
              ? t(`默认共享盘 (${snap.drive_auth.default_drive_account})`, `Default (${snap.drive_auth.default_drive_account})`)
              : t("沿用当前算力账号", "Same as compute account")
          )}</option>
          ${driveAccounts
            .map(
              (da) =>
                `<option value="${escapeHtml(da.id)}" ${state.sniperDriveAccountDraft === da.id ? "selected" : ""}>${escapeHtml(
                  da.label ? `${da.label} (${da.email})` : da.email
                )}</option>`
            )
            .join("")}
        </select>
      </div>
    </div>
    ${
      roConflictWarn
        ? `<div class="tiny-label" style="color:var(--warn);margin-top:-4px;margin-bottom:8px">${escapeHtml(
            t(
              "提示：当前已勾选只读 (RO) 挂载 Drive，停前 Keep Plan 无法写入 /content/drive；请同时填写「停前拉回本机目录」以防产物丢失。",
              "Warning: Read-Only Drive cannot receive Keep Plan writes under /content/drive. Set a Local Keep Dir to preserve artifacts."
            )
          )}</div>`
        : ""
    }
  `;
}

function renderSniperLogsCard(snap: Snapshot, viewMode: "web" | "cli"): string {
  const ws = snap.web_sniper;
  const sniper = snap.sniper;
  const archiveMeta =
    snap.sniper_log_archive || sniper?.log_archive || ws?.log_archive || null;
  const byHw = archiveMeta?.by_hardware || state.sniperArchiveByHw || {};
  const totalArchived = archiveMeta?.total_entries ?? state.sniperArchiveTotalArchived ?? 0;
  const archiveDir = archiveMeta?.dir || state.sniperArchiveDir || "";
  const liveLogs = viewMode === "web" ? ws?.logs || [] : sniper?.logs || [];

  const knownChips = ["H100", "G4", "A100", "L4", "T4", "V6E1", "V5E1", "V2-8", "CPU"];
  const extraChips = Object.keys(byHw).filter((c) => !knownChips.includes(c));
  const chipsWithCounts = [...knownChips.filter((c) => (byHw[c] || 0) > 0), ...extraChips];
  const allChipOptions = Array.from(new Set([...knownChips, ...extraChips]));

  const isArchive = state.sniperLogTab === "archive";
  const headerStats =
    viewMode === "web"
      ? t(
          `巡检 ${ws?.checks || 0} 次 · Webhook ${ws?.webhook_hits || 0} 次 · 已全量保存 ${totalArchived} 条`,
          `Checks: ${ws?.checks || 0} · Webhooks: ${ws?.webhook_hits || 0} · Archived: ${totalArchived}`
        )
      : t(
          `已尝试 ${sniper?.attempts || 0} 轮 · 已全量保存 ${totalArchived} 条`,
          `Attempts: ${sniper?.attempts || 0} · Archived: ${totalArchived}`
        );

  const chipQuickBar = `
    <div class="sniper-archive-chips">
      <button
        type="button"
        class="preset-chip ${isArchive && !state.sniperArchiveHw ? "sniper-chip-active" : ""}"
        data-archive-hw=""
      >${escapeHtml(t(`全部芯片 (${totalArchived})`, `All Chips (${totalArchived})`))}</button>
      ${chipsWithCounts
        .map(
          (chip) => `
          <button
            type="button"
            class="preset-chip ${isArchive && state.sniperArchiveHw === chip ? "sniper-chip-active" : ""}"
            data-archive-hw="${escapeHtml(chip)}"
          >${escapeHtml(`${chip} (${byHw[chip] || 0})`)}</button>`
        )
        .join("")}
      <select id="sniper-archive-hw-select" class="select-input select-xs" aria-label="${escapeHtml(t("按芯片筛选日志", "Filter logs by chip"))}">
        <option value="" ${!state.sniperArchiveHw ? "selected" : ""}>${escapeHtml(t("切换芯片型号...", "All chips..."))}</option>
        ${allChipOptions
          .map(
            (chip) =>
              `<option value="${escapeHtml(chip)}" ${state.sniperArchiveHw === chip ? "selected" : ""}>${escapeHtml(
                `${chip} (${byHw[chip] || 0})`
              )}</option>`
          )
          .join("")}
      </select>
    </div>
  `;

  let bodyHtml = "";
  if (!isArchive) {
    const emptyMsg =
      viewMode === "web"
        ? t(
            "暂无网页接管日志。打开浏览器访问 colab.research.google.com 手动点连、接入 colab-gpu-grabber Webhook 或加载内置 Chrome 扩展即可使用浏览器原生分配通道。",
            "No web handoff logs yet. Connect in Chrome at colab.research.google.com, configure a colab-gpu-grabber Webhook, or load the bundled Chrome extension."
          )
        : t(
            "暂无排队日志。后台无浏览器纯 API 模式，支持多账号轮询、显存验收与预约定时。",
            "No queue logs yet. Headless API mode supports multi-account rotation, Min-VRAM checks, and scheduled starts."
          );
    const liveRows =
      liveLogs.length > 0
        ? liveLogs
            .map(
              (l) => `
            <div class="sniper-log-row sniper-log-${escapeHtml(l.level)}">
              <span class="sniper-log-time">${escapeHtml(l.time)}</span>
              ${l.hardware ? `<span class="sniper-log-chip">${escapeHtml(l.hardware)}</span>` : ""}
              <span class="sniper-log-msg">${escapeHtml(l.message)}</span>
            </div>`
            )
            .join("")
        : `<div class="tiny-label">${escapeHtml(emptyMsg)}</div>`;

    bodyHtml = `
      <div class="sniper-log-box">${liveRows}</div>
      <div class="sniper-archive-footer">
        <span class="tiny-label">
          ${escapeHtml(
            t(
              `实时视图展示最近 ${liveLogs.length} 条；所有型号芯片日志均已永久全量归档（重启/切卡不丢）`,
              `Live feed shows latest ${liveLogs.length}; full per-chip logs are archived permanently across reloads`
            )
          )}
          ${archiveDir ? ` · <code>${escapeHtml(archiveDir)}</code>` : ""}
        </span>
        <div class="controls">
          ${
            archiveDir
              ? `<button type="button" id="btn-sniper-copy-log-dir" class="btn btn-secondary btn-xs">${escapeHtml(
                  state.copiedKey === "sniper_log_dir" ? t("已复制目录", "Copied Dir") : t("复制日志目录", "Copy Log Dir")
                )}</button>`
              : ""
          }
          <button type="button" id="btn-sniper-open-archive" class="btn btn-secondary btn-xs">${escapeHtml(
            t(`查阅全量归档 (${totalArchived})`, `Browse Full Archive (${totalArchived})`)
          )}</button>
        </div>
      </div>
    `;
  } else {
    const entries = state.sniperArchiveEntries || [];
    const archiveRows = state.sniperArchiveLoading && entries.length === 0
      ? `<div class="tiny-label">${escapeHtml(t("正在加载全量归档日志...", "Loading archived queue logs..."))}</div>`
      : entries.length > 0
      ? entries
          .map((e) => {
            const stamp = e.date ? `${e.date} ${e.time}` : e.time;
            const modeTag = e.mode === "web" ? "Web" : "API";
            return `
              <div class="sniper-log-row sniper-log-${escapeHtml(e.level)}">
                <span class="sniper-log-time">${escapeHtml(stamp)}</span>
                <span class="sniper-log-chip">${escapeHtml(e.hardware || "GENERAL")}</span>
                <span class="sniper-log-mode">${modeTag}</span>
                <span class="sniper-log-msg">${escapeHtml(e.message)}</span>
              </div>`;
          })
          .join("")
      : `<div class="tiny-label">${escapeHtml(
          t(
            state.sniperArchiveHw
              ? `暂无 ${state.sniperArchiveHw} 芯片的匹配归档日志。`
              : "暂无匹配的归档日志。",
            state.sniperArchiveHw
              ? `No archived queue logs matched for ${state.sniperArchiveHw}.`
              : "No archived queue logs matched."
          )
        )}</div>`;

    const displayPath =
      state.sniperArchiveFilePath ||
      (archiveDir
        ? `${archiveDir}/${state.sniperArchiveHw || "all"}.jsonl`
        : "");

    bodyHtml = `
      <div class="sniper-archive-filters">
        <select id="sniper-archive-mode-select" class="select-input select-xs">
          <option value="all" ${state.sniperArchiveMode === "all" ? "selected" : ""}>${escapeHtml(t("全部通道 (API+网页)", "All Modes (API+Web)"))}</option>
          <option value="poll" ${state.sniperArchiveMode === "poll" ? "selected" : ""}>${escapeHtml(t("仅后台 API", "Headless API Only"))}</option>
          <option value="web" ${state.sniperArchiveMode === "web" ? "selected" : ""}>${escapeHtml(t("仅网页抢卡", "Web Sniper Only"))}</option>
        </select>
        <select id="sniper-archive-level-select" class="select-input select-xs">
          <option value="all" ${state.sniperArchiveLevel === "all" ? "selected" : ""}>${escapeHtml(t("全部级别", "All Levels"))}</option>
          <option value="success" ${state.sniperArchiveLevel === "success" ? "selected" : ""}>${escapeHtml(t("仅成功抢到", "Success Only"))}</option>
          <option value="warn" ${state.sniperArchiveLevel === "warn" ? "selected" : ""}>${escapeHtml(t("仅告警/429", "Warnings / 429"))}</option>
          <option value="info" ${state.sniperArchiveLevel === "info" ? "selected" : ""}>${escapeHtml(t("仅常规轮次", "Info Only"))}</option>
        </select>
        <input
          id="sniper-archive-search-input"
          class="code-input sniper-archive-search"
          type="text"
          placeholder="${escapeHtml(t("搜索关键字、账号或轮次（回车筛选）", "Search keyword, account, or round (Enter)"))}"
          value="${escapeHtml(state.sniperArchiveSearch)}"
        />
        <button type="button" id="btn-sniper-archive-refresh" class="btn btn-secondary btn-xs" ${state.sniperArchiveLoading ? "disabled" : ""}>${escapeHtml(
          state.sniperArchiveLoading ? t("加载中...", "Loading...") : t("筛选/刷新", "Refresh")
        )}</button>
        <button type="button" id="btn-sniper-archive-export" class="btn btn-secondary btn-xs" ${state.sniperArchiveExporting ? "disabled" : ""}>${escapeHtml(
          state.sniperArchiveExporting ? t("导出中...", "Exporting...") : t("导出 .log", "Export .log")
        )}</button>
        ${
          displayPath
            ? `<button type="button" id="btn-sniper-archive-copy-path" class="btn btn-secondary btn-xs">${escapeHtml(
                state.copiedKey === "sniper_archive_file" ? t("已复制路径", "Copied") : t("复制文件路径", "Copy File")
              )}</button>`
            : ""
        }
      </div>
      ${
        state.sniperArchiveError
          ? `<div class="tiny-label" style="color:var(--danger, #ef4444);margin-bottom:6px">${escapeHtml(state.sniperArchiveError)}</div>`
          : ""
      }
      <div class="sniper-log-box sniper-log-box-archive">${archiveRows}</div>
      <div class="sniper-archive-footer">
        <span class="tiny-label">
          ${escapeHtml(
            t(
              `已显示 ${entries.length} / ${state.sniperArchiveTotalMatched} 条匹配（总归档 ${state.sniperArchiveTotalArchived || totalArchived} 条）`,
              `Showing ${entries.length} of ${state.sniperArchiveTotalMatched} matched (${state.sniperArchiveTotalArchived || totalArchived} total)`
            )
          )}
          ${displayPath ? ` · <code>${escapeHtml(displayPath)}</code>` : ""}
        </span>
        <div class="controls">
          ${
            state.sniperArchiveHasMore
              ? `<button type="button" id="btn-sniper-archive-more" class="btn btn-primary btn-xs" ${state.sniperArchiveLoading ? "disabled" : ""}>${escapeHtml(
                  state.sniperArchiveLoading ? t("加载中...", "Loading...") : t("加载更早 200 条", "Load Older 200")
                )}</button>
                <button type="button" id="btn-sniper-archive-more-1000" class="btn btn-secondary btn-xs" ${state.sniperArchiveLoading ? "disabled" : ""}>${escapeHtml(
                  t("加载更早 1000 条", "Load Older 1000")
                )}</button>`
              : ""
          }
        </div>
      </div>
      ${
        state.sniperArchiveLastExportPath
          ? `<div class="tiny-label" style="margin-top:6px;display:flex;align-items:center;gap:8px;flex-wrap:wrap">
              <span>${escapeHtml(t("已导出可读日志文件：", "Exported readable log:"))} <code>${escapeHtml(state.sniperArchiveLastExportPath)}</code></span>
              <button type="button" id="btn-sniper-copy-export" class="btn btn-secondary btn-xs">${escapeHtml(
                state.copiedKey === "sniper_export_path" ? t("已复制", "Copied") : t("复制导出路径", "Copy Path")
              )}</button>
            </div>`
          : ""
      }
    `;
  }

  return `
    <section class="card">
      <div class="card-head">
        <div class="item-top">
          <span class="card-title">${escapeHtml(t("排队日志（全量保存）", "Queue Logs (Full Archive)"))}</span>
          <div class="sniper-log-tabs">
            <button type="button" id="btn-sniper-log-tab-live" class="preset-chip ${!isArchive ? "sniper-chip-active" : ""}">${escapeHtml(
              t(`实时流 (${liveLogs.length})`, `Live (${liveLogs.length})`)
            )}</button>
            <button type="button" id="btn-sniper-log-tab-archive" class="preset-chip ${isArchive ? "sniper-chip-active" : ""}">${escapeHtml(
              t(`全量归档 (${totalArchived})`, `Full Archive (${totalArchived})`)
            )}</button>
          </div>
        </div>
        <span class="tiny-label">${escapeHtml(headerStats)}</span>
      </div>
      ${chipQuickBar}
      ${bodyHtml}
    </section>
  `;
}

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
  if (
    state.sniperAccountDraft &&
    state.sniperAccountDraft !== "all" &&
    !accounts.some((a) => a.id === state.sniperAccountDraft)
  ) {
    state.sniperAccountDraft = "";
  }

  const statusPill = ws?.paused_human
    ? `<span class="pill pill-warn"><span class="pulse-dot pulse-warn"></span>${escapeHtml(t("等待人工验证", "Human Check Needed"))}</span>`
    : isWatching
    ? `<span class="pill pill-warn"><span class="pulse-dot pulse-warn"></span>${escapeHtml(t(`网页接管监听中 · 第 ${ws?.checks || 0} 次巡检`, `Watching Web · Check #${ws?.checks || 0}`))}</span>`
    : ws?.adopted_runtime
    ? `<span class="pill pill-ok">${escapeHtml(t(`已接管 ${ws.adopted_runtime.hardware}`, `Adopted ${ws.adopted_runtime.hardware}`))}</span>`
    : `<span class="pill pill-muted">${escapeHtml(t("待命", "Standby"))}</span>`;

  const extPill = extConnected
    ? `<span class="tag tag-ok">${escapeHtml(t(`Chrome 扩展已连接 · ${ws?.extension_state || "online"}`, `Chrome Extension Connected · ${ws?.extension_state || "online"}`))}</span>`
    : `<span class="tag">${escapeHtml(t("独立 Webhook / 手动接管模式", "Standalone Webhook / Manual Adopt"))}</span>`;

  const humanBanner = ws?.paused_human
    ? `
      <div class="alert-banner alert-warn">
        <div class="alert-banner-text">
          ${ICONS.alert}
          <span>${escapeHtml(
            t(
              `Colab 网页端触发登录确认或人机验证（${ws.paused_reason || "human_check"}），已安全暂停自动操作。请在 Chrome 中手动完成后点击恢复。`,
              `Colab Web requires sign-in or human verification (${ws.paused_reason || "human_check"}). Automation is paused. Complete it in Chrome, then click Resume.`
            )
          )}</span>
        </div>
        <button id="btn-web-sniper-resume" class="btn btn-primary btn-sm" ${state.webSniperBusy ? "disabled" : ""}>${escapeHtml(t("我已完成验证，继续", "Verification Done, Resume"))}</button>
      </div>
    `
    : "";

  const extGuideBanner =
    isWatching && !extConnected && !ws?.paused_human
      ? `
      <div class="alert-banner alert-warn">
        <div class="alert-banner-text">
          ${ICONS.alert}
          <span>${escapeHtml(
            t(
              "当前尚未检测到 Chrome 伴生扩展在线（监听本身不会主动点连）。如 Chrome 已打开配对页，请花 10 秒首次加载扩展后刷新该页即自动开抢；或直接切换「后台抢卡」无需浏览器。",
              "Chrome companion extension is not online yet (watching alone waits for Chrome to connect). Complete the 10-second first-time Load Unpacked on the Chrome pairing page and refresh, or switch to Background Sniper."
            )
          )}</span>
        </div>
        <div class="controls">
          <button type="button" id="btn-web-pair-chrome-banner" class="btn btn-primary btn-sm" ${state.webSniperBusy ? "disabled" : ""}>${escapeHtml(t("一键配对 Chrome", "Auto-Pair Chrome"))}</button>
          <button type="button" id="btn-web-switch-cli" class="btn btn-secondary btn-sm">${escapeHtml(t("改用后台抢卡", "Use Background Sniper"))}</button>
        </div>
      </div>
    `
      : "";

  const adopted = ws?.adopted_runtime;
  const adoptedHtml = adopted
    ? `
      <div class="sniper-acquired-card">
        <div class="item-top">
          <span class="hw-badge ${hardwareBadgeClass(adopted.hardware)}">${escapeHtml(adopted.hardware)}</span>
          <strong>${escapeHtml(t(`已无缝接管网页端算力：${adopted.session}`, `Adopted Web Runtime: ${adopted.session}`))}</strong>
          <span class="tag">${escapeHtml(adopted.shape)}</span>
          ${adopted.vram_gb ? `<span class="tag">${adopted.vram_gb} GB VRAM</span>` : ""}
          ${adopted.watchdog_applied ? `<span class="tag tag-ok">${escapeHtml(t("已挂看门狗", "Watchdog Armed"))}</span>` : ""}
          ${adopted.drive_mounted ? `<span class="tag tag-ok">${escapeHtml(adopted.drive_read_only ? t("已挂 Drive (RO)", "Drive (RO)") : t("已挂 Drive", "Drive Mounted"))}</span>` : ""}
          ${adopted.init_job_id ? `<span class="tag">${escapeHtml(adopted.init_auto_stop ? t("后台任务(完结自停)", "Job (Auto-Stop)") : t("后台任务运行中", "Job Running"))}</span>` : ""}
        </div>
        <div class="tiny-label">
          Endpoint: <code>${escapeHtml(adopted.endpoint)}</code>
          ${adopted.region ? ` · ${escapeHtml(t("机房", "Region"))} ${escapeHtml(adopted.region)}` : ""}
          · ${escapeHtml(t("接管于", "Adopted at"))} ${escapeHtml(formatLocalTime(adopted.acquired_at))}
          ${adopted.vram_warning ? ` · ${escapeHtml(adopted.vram_warning)}` : ""}
        </div>
        <div class="controls">
          <button class="btn btn-primary btn-sm" data-use-console="${escapeHtml(adopted.session)}">${ICONS.terminal}<span>${escapeHtml(t("进入直连控制台", "Open Console"))}</span></button>
          <button class="btn btn-secondary btn-sm" id="btn-sniper-goto-overview">${escapeHtml(t("回概览查看显存与 SSH", "View VRAM & SSH in Overview"))}</button>
        </div>
      </div>
    `
    : "";

  const bridgeRunning = Boolean(ws?.bridge_running);
  const rawWebhook = state.webBridgeSecrets?.webhook_url || "";
  const rawToken = state.webBridgeSecrets?.bridge_token || "";
  const maskedWebhook =
    ws?.webhook_url ||
    (ws?.bridge_url && ws?.bridge_token_masked ? `${ws.bridge_url}/webhook/${ws.bridge_token_masked}` : "");
  const webhookDisplay = maskedWebhook
    ? state.webSniperShowBridgeToken && rawWebhook
      ? rawWebhook
      : maskedWebhook
    : t("启动监听或刷新后自动就绪", "Ready after starting watch or refreshing");
  const tokenDisplay = ws?.bridge_token_masked
    ? state.webSniperShowBridgeToken && rawToken
      ? rawToken
      : ws.bridge_token_masked
    : "—";

  return `
    <section class="card">
      <div class="card-head">
        <div class="item-top">
          ${ICONS.chip}
          <span class="card-title">${escapeHtml(t("网页端抢卡与自动接管（推荐）", "Web Sniper & Auto-Handoff (Recommended)"))}</span>
        </div>
        ${statusPill}
      </div>

      ${humanBanner}
      ${extGuideBanner}
      ${adoptedHtml}

      <div class="sniper-status-bar">
        <div class="sniper-status-main">
          <strong>${escapeHtml(ws?.status_text || t("就绪：等待浏览器抢卡或 Webhook 触发", "Ready: waiting for browser connect or Webhook"))}</strong>
          ${extPill}
        </div>
        <div class="tiny-label">
          ${escapeHtml(
            t(
              "走浏览器 Colab Web 原生分配通道（规避旧 CLI 30s 503 截断），抢到后由 ColabHub 自动接管并完成显存验收、密钥内存注入、挂看门狗与初始化。",
              "Uses Colab Web native allocation (avoiding legacy 30s 503 timeouts), then automatically hands off to ColabHub for VRAM verification, Keychain secret injection, watchdog deployment, and init script."
            )
          )}
          ${ws?.webhook_hits ? ` · ${escapeHtml(t(`已收到 Webhook ${ws.webhook_hits} 次`, `Webhook hits: ${ws.webhook_hits}`))}` : ""}
        </div>
      </div>

      <div class="web-bridge-box">
        <div class="web-bridge-head">
          <strong>${escapeHtml(t("本地回环桥接（127.0.0.1 · 零 Cookie 权限）", "Local Loopback Bridge (127.0.0.1 · Zero Cookie Permissions)"))}</strong>
          <div class="controls">
            <button type="button" id="btn-web-pair-chrome" class="btn ${extConnected ? "btn-secondary" : "btn-primary"} btn-sm" ${state.webSniperBusy ? "disabled" : ""}>${escapeHtml(extConnected ? t("重新唤醒 Chrome", "Wake Chrome") : t("一键配对 Chrome", "Auto-Pair Chrome"))}</button>
            <button type="button" id="btn-web-open-colab" class="btn btn-secondary btn-sm">${escapeHtml(t("打开 Colab 网页端", "Open Colab Web"))}</button>
            <button type="button" id="btn-web-cleanup-blanks" class="btn btn-secondary btn-sm ${state.showBlankCleanupPanel ? "btn-active-soft" : ""}" title="${escapeHtml(t("扫描并安全移入回收站：My Drive/Colab Notebooks/ 下的空白 Untitled*.ipynb", "Scan and safely move blank Untitled*.ipynb notebooks to Drive Trash"))}">${ICONS.trash}<span>${escapeHtml(t("清理空白笔记本", "Clean Blanks"))}</span></button>
            <button type="button" id="btn-web-adopt-now" class="btn btn-secondary btn-sm" ${state.webSniperBusy ? "disabled" : ""}>
              ${escapeHtml(state.webSniperBusy ? t("扫描中...", "Scanning...") : t("立即接管当前网页实例", "Adopt Active Web Runtime"))}
            </button>
          </div>
        </div>

        <div class="web-bridge-row">
          <span class="web-bridge-label">Webhook URL</span>
          <code class="web-bridge-code" title="${escapeHtml(t("可直接填入 colab-gpu-grabber 自定义 Webhook 推送地址", "Paste into colab-gpu-grabber custom Webhook URL"))}">${escapeHtml(webhookDisplay)}</code>
          <div class="controls">
            <button type="button" id="btn-copy-webhook" class="btn btn-secondary btn-xs" ${!bridgeRunning ? "disabled" : ""}>
              ${escapeHtml(state.copiedKey === "web_webhook" ? t("已复制", "Copied") : t("复制 Webhook", "Copy Webhook"))}
            </button>
            <button type="button" id="btn-toggle-bridge-token" class="btn btn-secondary btn-xs" ${!bridgeRunning ? "disabled" : ""}>
              ${escapeHtml(state.webSniperShowBridgeToken ? t("隐藏", "Hide") : t("明文", "Reveal"))}
            </button>
            <button type="button" id="btn-rotate-bridge-token" class="btn btn-secondary btn-xs" ${state.webSniperBusy ? "disabled" : ""}>
              ${escapeHtml(t("轮换 Token", "Rotate Token"))}
            </button>
          </div>
        </div>

        <div class="web-bridge-row">
          <span class="web-bridge-label">${escapeHtml(t("Chrome 伴生扩展", "Chrome Extension"))}</span>
          <code class="web-bridge-code" title="${escapeHtml(t("Chrome -> chrome://extensions -> 开发者模式 -> 加载已解压的扩展程序", "Chrome -> chrome://extensions -> Developer mode -> Load unpacked"))}">${escapeHtml(ws?.extension_dir || "~/.gemini/config/plugins/colabhub/extension")}</code>
          <div class="controls">
            <button type="button" id="btn-copy-ext-dir" class="btn btn-secondary btn-xs">
              ${escapeHtml(state.copiedKey === "web_ext_dir" ? t("已复制", "Copied") : t("复制路径", "Copy Path"))}
            </button>
            <button type="button" id="btn-copy-bridge-url" class="btn btn-secondary btn-xs" ${!ws?.bridge_url ? "disabled" : ""}>
              ${escapeHtml(state.copiedKey === "web_bridge_url" ? t("已复制", "Copied") : t("复制地址", "Copy URL"))}
            </button>
            <button type="button" id="btn-copy-bridge-token" class="btn btn-secondary btn-xs" ${!bridgeRunning ? "disabled" : ""}>
              ${escapeHtml(state.copiedKey === "web_bridge_token" ? t("已复制", "Copied") : `Token: ${tokenDisplay}`)}
            </button>
          </div>
        </div>
      </div>

      ${state.showBlankCleanupPanel && !state.showAccountDrawer ? renderBlankNotebookCleanupPanel(snap, "sniper") : ""}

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
          <label class="field-label" for="sniper-account-select">${escapeHtml(t("接管账号（需与浏览器一致）", "Target Account (match browser)"))}</label>
          <select id="sniper-account-select" class="select-input" ${isWatching || state.webSniperBusy ? "disabled" : ""}>
            <option value="" ${!state.sniperAccountDraft || state.sniperAccountDraft === "all" ? "selected" : ""}>${escapeHtml(t("当前激活账号", "Current Active Account"))}</option>
            ${accounts
              .map(
                (a) =>
                  `<option value="${escapeHtml(a.id)}" ${state.sniperAccountDraft === a.id ? "selected" : ""}>${escapeHtml(a.label ? `${a.label} (${a.email})` : a.email)}</option>`
              )
              .join("")}
          </select>
        </div>

        <div class="field-col">
          <label class="field-label" for="sniper-fallback-input">${escapeHtml(t("备选显卡（可选）", "Fallback GPUs (Optional)"))}</label>
          <div class="input-with-presets">
            <input
              id="sniper-fallback-input"
              class="code-input"
              type="text"
              placeholder="${escapeHtml(t("留空只抢目标卡，可填如 G4,A100", "Blank = target only, e.g. G4,A100"))}"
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
          <label class="field-label" for="sniper-min-vram-select">${escapeHtml(t("最低显存验收", "Min VRAM Guard"))}</label>
          <select id="sniper-min-vram-select" class="select-input" ${isWatching || state.webSniperBusy ? "disabled" : ""}>
            <option value="0" ${state.sniperMinVramDraft === 0 ? "selected" : ""}>${escapeHtml(t("不限（直接保留）", "No minimum (keep any)"))}</option>
            <option value="16" ${state.sniperMinVramDraft === 16 ? "selected" : ""}>≥ 16 GB</option>
            <option value="24" ${state.sniperMinVramDraft === 24 ? "selected" : ""}>≥ 24 GB (L4/A100+)</option>
            <option value="40" ${state.sniperMinVramDraft === 40 ? "selected" : ""}>≥ 40 GB (A100+)</option>
            <option value="80" ${state.sniperMinVramDraft === 80 ? "selected" : ""}>${escapeHtml(t("≥ 80 GB (防 A100 40G 降级)", "≥ 80 GB (reject A100 40GB)"))}</option>
          </select>
        </div>
      </div>

      <div class="settings-grid settings-grid-3 sniper-form-grid">
        <div class="field-col">
          <label class="field-label" for="web-sniper-wd-max">${escapeHtml(t("接管后定时自停 (分钟，0=不限)", "Auto-Stop After (min, 0=off)"))}</label>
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
          <label class="field-label" for="web-sniper-wd-idle">${escapeHtml(t("接管后闲置自停 (分钟，0=不限)", "Idle Auto-Stop (min, 0=off)"))}</label>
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
          <label class="field-label">${escapeHtml(t("显存拒收与内存选项", "VRAM Guard & Memory"))}</label>
          <label class="checkbox-label">
            <input
              id="web-sniper-auto-reject"
              type="checkbox"
              ${state.webSniperAutoRejectDraft ? "checked" : ""}
              ${isWatching || state.webSniperBusy ? "disabled" : ""}
            />
            <span>${escapeHtml(t("显存不达标自动释放重抽", "Auto-release if below Min VRAM"))}</span>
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
          <label class="field-label" for="web-sniper-wd-spend">${escapeHtml(t("接管后消费上限 (CU，0=不限)", "Spend Cap (CU, 0=unlimited)"))}</label>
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
          <label class="field-label" for="web-sniper-keep-paths">${escapeHtml(t("停前备份路径（逗号分隔，可选）", "Keep Paths Before Stop (Optional)"))}</label>
          <input
            id="web-sniper-keep-paths"
            class="code-input"
            type="text"
            placeholder="${escapeHtml(t("如 /content/checkpoints", "e.g. /content/checkpoints"))}"
            value="${escapeHtml(state.webSniperKeepPathsDraft)}"
            ${isWatching || state.webSniperBusy ? "disabled" : ""}
          />
        </div>
        <div class="field-col">
          <label class="field-label" for="web-sniper-keep-local">${escapeHtml(t("停前拉回本机目录（可选）", "Local Keep Dir (Optional)"))}</label>
          <input
            id="web-sniper-keep-local"
            class="code-input"
            type="text"
            placeholder="${escapeHtml(t("如 ~/Downloads/colabhub_keep", "e.g. ~/Downloads/colabhub_keep"))}"
            value="${escapeHtml(state.webSniperKeepLocalDraft)}"
            ${isWatching || state.webSniperBusy ? "disabled" : ""}
          />
        </div>
      </div>

      ${renderOffPeakControls(snap, isWatching || state.webSniperBusy, true)}

      ${renderSniperDrivePresetRow(snap, isWatching || state.webSniperBusy)}

      <div class="field-col sniper-init-col">
        <div class="card-head" style="margin-bottom:4px">
          <label class="field-label" for="sniper-init-script-input" style="margin-bottom:0">${escapeHtml(t("接管并验收通过后自动执行初始化脚本（可选，后台运行）", "Post-Adopt Init Script (Optional, Detached)"))}</label>
          <label class="checkbox-label" style="margin:0">
            <input
              id="sniper-init-auto-stop"
              type="checkbox"
              ${state.sniperInitAutoStopDraft ? "checked" : ""}
              ${isWatching || state.webSniperBusy ? "disabled" : ""}
            />
            <span>${escapeHtml(t("脚本跑完自动停机", "Auto-stop VM on finish"))}</span>
          </label>
        </div>
        <input
          id="sniper-init-script-input"
          class="code-input"
          type="text"
          placeholder="${escapeHtml(t("如 pip install -q vllm && nvidia-smi", "e.g. pip install -q vllm && nvidia-smi"))}"
          value="${escapeHtml(state.sniperInitScriptDraft)}"
          ${isWatching || state.webSniperBusy ? "disabled" : ""}
        />
      </div>

      <div class="create-row create-footer">
        <span class="tiny-label">
          ${escapeHtml(
            ws?.last_error
              ? t(`最近提示：${ws.last_error}`, `Last notice: ${ws.last_error}`)
              : t(
                  "点击启动将自动唤醒并免复制配对 Chrome 扩展、自动新开 Colab 笔记页开抢；未装扩展时会自动弹出 10 秒首次加载引导页",
                  "Starting automatically wakes and pairs the Chrome extension, opens a Colab notebook tab if needed, and begins sniping; shows a 10s setup guide if not yet loaded"
                )
          )}
        </span>
        ${
          isWatching
            ? `<button id="btn-web-sniper-stop" class="btn btn-danger btn-sm" ${state.webSniperBusy ? "disabled" : ""}>
                ${ICONS.stop}<span>${escapeHtml(state.webSniperBusy ? t("停止中...", "Stopping...") : t("停止网页抢卡", "Stop Web Snipe"))}</span>
              </button>`
            : `<button id="btn-web-sniper-start" class="btn btn-primary btn-sm" ${state.webSniperBusy ? "disabled" : ""}>
                <span>${escapeHtml(state.webSniperBusy ? t("启动中...", "Starting...") : t(`一键网页抢卡 (${state.sniperHwDraft})`, `One-Click Web Snipe (${state.sniperHwDraft})`))}</span>
              </button>`
        }
      </div>
    </section>

    ${renderSniperLogsCard(snap, "web")}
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
  if (
    state.sniperAccountDraft &&
    !(state.sniperAccountDraft === "all" && accounts.length > 1) &&
    !accounts.some((a) => a.id === state.sniperAccountDraft)
  ) {
    state.sniperAccountDraft = "";
  }

  const statusPill = isRunning
    ? `<span class="pill pill-warn"><span class="pulse-dot pulse-warn"></span>${escapeHtml(
        sniper?.off_peak_sleeping
          ? t("错峰休眠待机", "Off-Peak Sleep")
          : sniper?.scheduled_start_at
          ? t("预约等待中", "Scheduled")
          : t(`排队中 · 第 ${sniper?.attempts || 0} 轮`, `Queued · Attempt #${sniper?.attempts || 0}`)
      )}</span>`
    : sniper?.acquired_runtime
    ? `<span class="pill pill-ok">${escapeHtml(t(`已抢到 ${sniper.acquired_runtime.hardware}`, `Acquired ${sniper.acquired_runtime.hardware}`))}</span>`
    : `<span class="pill pill-muted">${escapeHtml(t("空闲", "Idle"))}</span>`;

  const guardBadges: string[] = [];
  if (sniper?.targets_queue && sniper.targets_queue.length > 1) {
    guardBadges.push(
      `${t("备选顺序", "Fallback")}: ${sniper.targets_queue.map((x) => x.accelerator).join(" → ")}`
    );
  }
  if (sniper?.min_vram_gb && sniper.min_vram_gb > 0) {
    guardBadges.push(
      `${t("显存验收", "Min VRAM")} ≥${sniper.min_vram_gb}GB${
        sniper.vram_rejections
          ? t(`（已拦截降级 ${sniper.vram_rejections} 次）`, ` (${sniper.vram_rejections} rejected)`)
          : ""
      }`
    );
  }
  if (sniper?.anti_dup_recoveries && sniper.anti_dup_recoveries > 0) {
    guardBadges.push(t(`防重复开卡接管 ${sniper.anti_dup_recoveries} 次`, `Anti-dup recoveries: ${sniper.anti_dup_recoveries}`));
  }
  if (sniper?.accounts_count && sniper.accounts_count > 1) {
    guardBadges.push(t(`${sniper.accounts_count} 账号轮询`, `${sniper.accounts_count} accounts rotation`));
  }
  if (sniper?.off_peak_mode === "adaptive") {
    guardBadges.push(
      t(
        `智能错峰变频（当前 ${sniper.off_peak_window?.effective_interval || sniper.interval}s）`,
        `Adaptive Off-Peak (${sniper.off_peak_window?.effective_interval || sniper.interval}s)`
      )
    );
  } else if (sniper?.off_peak_mode === "offpeak_only") {
    guardBadges.push(t("仅错峰窗口抢", "Off-Peak Only"));
  }
  const wdPreset = (sniper?.watchdog_preset || {}) as Record<string, unknown>;
  if (Object.keys(wdPreset).length > 0) {
    const bits: string[] = [];
    if (wdPreset.max_runtime_minutes) bits.push(`${wdPreset.max_runtime_minutes}m`);
    if (wdPreset.idle_stop_minutes) bits.push(`${t("闲置", "idle ")}${wdPreset.idle_stop_minutes}m`);
    if (wdPreset.spending_cap_cu) bits.push(`${wdPreset.spending_cap_cu} CU`);
    guardBadges.push(`${t("抢后看门狗", "Post-Watchdog")}${bits.length ? `(${bits.join("/")})` : ""}`);
  }
  const drvPreset = (sniper?.drive_preset || {}) as Record<string, unknown>;
  if (drvPreset.enabled) {
    guardBadges.push(
      drvPreset.read_only
        ? t("抢后自动挂 Drive (RO)", "Auto-Drive (RO)")
        : t("抢后自动挂 Drive", "Auto-Drive")
    );
  }
  if (sniper?.has_init_script) {
    guardBadges.push(
      sniper.init_auto_stop
        ? t("抢后脱钩脚本(完结自停)", "Post-Job (Auto-Stop)")
        : t("抢后脱钩脚本", "Post-Job")
    );
  }
  if (isRunning && snap.daemon?.running) {
    guardBadges.push(t("独立守护进程就绪（关软件不中断）", "Daemon handoff ready"));
  }

  const fmtCooldownLabel = (sec: number): string =>
    sec >= 120 && sec % 60 === 0
      ? t(`${sec}s（${sec / 60} 分钟）`, `${sec}s (${sec / 60}m)`)
      : `${sec}s`;

  const isPrecondCooldown =
    Boolean(sniper) &&
    (sniper?.consecutive_429 || 0) === 0 &&
    (sniper?.consecutive_zero_precondition || 0) >= 2;

  const backoffHtml =
    isRunning && sniper && sniper.backoff_seconds > 0
      ? `<div class="alert-banner alert-warn">
          <div class="alert-banner-text">
            ${ICONS.alert}
            <span>${
              isPrecondCooldown
                ? t(
                    `触发 Google 前置条件拦截（412 FAILED_PRECONDITION · 连续 ${sniper.consecutive_zero_precondition} 轮），已延长冷却至 <strong>${fmtCooldownLabel(sniper.backoff_seconds)}</strong> 以免续期动态限流（下次尝试：${escapeHtml(formatLocalTime(sniper.next_attempt_at))}）`,
                    `Google FAILED_PRECONDITION (412) cooldown active (${sniper.consecutive_zero_precondition} consecutive rounds): backing off to <strong>${fmtCooldownLabel(sniper.backoff_seconds)}</strong> (next retry: ${escapeHtml(formatLocalTime(sniper.next_attempt_at))})`
                  )
                : t(
                    `已触发 HTTP 429 自动退避（当前冷却 <strong>${fmtCooldownLabel(sniper.backoff_seconds)}</strong>，下次尝试：${escapeHtml(formatLocalTime(sniper.next_attempt_at))}）`,
                    `HTTP 429 backoff active (cooldown <strong>${fmtCooldownLabel(sniper.backoff_seconds)}</strong>, next retry: ${escapeHtml(formatLocalTime(sniper.next_attempt_at))})`
                  )
            }</span>
          </div>
        </div>`
      : "";

  const acquiredHtml = sniper?.acquired_runtime
    ? `
      <div class="sniper-acquired-card">
        <div class="item-top">
          <span class="hw-badge ${hardwareBadgeClass(sniper.acquired_runtime.hardware)}">${escapeHtml(sniper.acquired_runtime.hardware)}</span>
          <strong>${escapeHtml(t(`已成功抢到云端算力：${sniper.acquired_runtime.session}`, `Acquired Cloud Runtime: ${sniper.acquired_runtime.session}`))}</strong>
          <span class="tag">${escapeHtml(sniper.acquired_runtime.shape)}</span>
          ${sniper.acquired_runtime.vram_gb ? `<span class="tag">${sniper.acquired_runtime.vram_gb} GB VRAM</span>` : ""}
          ${sniper.acquired_runtime.watchdog_applied ? `<span class="tag tag-ok">${escapeHtml(t("已挂看门狗", "Watchdog Armed"))}</span>` : ""}
          ${sniper.acquired_runtime.drive_mounted ? `<span class="tag tag-ok">${escapeHtml(sniper.acquired_runtime.drive_read_only ? t("已挂 Drive (RO)", "Drive (RO)") : t("已挂 Drive", "Drive Mounted"))}</span>` : ""}
          ${sniper.acquired_runtime.init_job_id ? `<span class="tag">${escapeHtml(sniper.acquired_runtime.init_auto_stop ? t("后台任务(完结自停)", "Job (Auto-Stop)") : t("后台任务运行中", "Job Running"))}</span>` : ""}
        </div>
        <div class="tiny-label">Endpoint: <code>${escapeHtml(sniper.acquired_runtime.endpoint)}</code> · ${escapeHtml(t("分配于", "Allocated at"))} ${escapeHtml(formatLocalTime(sniper.acquired_runtime.acquired_at))}</div>
        <div class="controls">
          <button class="btn btn-primary btn-sm" data-use-console="${escapeHtml(sniper.acquired_runtime.session)}">${ICONS.terminal}<span>${escapeHtml(t("进入直连控制台", "Open Console"))}</span></button>
          <button class="btn btn-secondary btn-sm" id="btn-sniper-goto-overview">${escapeHtml(t("回概览查看显存与机房", "View VRAM & Region in Overview"))}</button>
        </div>
      </div>
    `
    : "";

  const pubReady = Boolean(snap.public_api?.ready);
  const forcedTunnel = snap.public_api?.api_backend === "tunnel";
  const pubActive = pubReady && !forcedTunnel;
  const pubBannerHtml =
    !pubReady && !forcedTunnel
      ? `<div class="alert-banner alert-warn">
        <div class="alert-banner-text">
          ${ICONS.alert}
          <span>${escapeHtml(
            t(
              "当前账号尚未初始化免费 GCP 配额项目，后台抢卡会回退到旧接口 (/tun/m/assign，稀缺卡易遇 30s 503 超时)。建议一键初始化以启用官方 Public API (v1beta) 异步长轮询。",
              "Free GCP Quota Project is not initialized yet; headless sniping falls back to legacy /tun/m/assign (prone to 30s 503 timeouts). Click to enable official Public API (v1beta) async long-polling."
            )
          )}</span>
        </div>
        <div class="controls">
          <button type="button" id="btn-sniper-init-public-api" class="btn btn-primary btn-sm" ${state.publicApiBusy ? "disabled" : ""}>
            ${escapeHtml(state.publicApiBusy ? t("初始化中...", "Initializing...") : t("一键初始化 Public API", "Init Public API"))}
          </button>
          ${
            state.publicApiTosUrl
              ? `<button type="button" id="btn-sniper-open-tos" class="btn btn-secondary btn-sm">${escapeHtml(t("同意免费 GCP 条款", "Accept Free GCP ToS"))}</button>`
              : ""
          }
        </div>
      </div>`
    : "";

  const liveClockText = (() => {
    if (!isRunning || !sniper) return "";
    if (sniper.attempt_started_at) {
      const startedMs = Date.parse(sniper.attempt_started_at);
      const sec = Number.isFinite(startedMs)
        ? Math.max(0, Math.floor((Date.now() - startedMs) / 1000))
        : Math.max(0, Math.floor(Number(sniper.attempt_elapsed_sec || 0)));
      return t(`本轮已等待 ${sec}s`, `Elapsed ${sec}s`);
    }
    if (sniper.next_attempt_at) {
      const nextMs = Date.parse(sniper.next_attempt_at);
      if (Number.isFinite(nextMs)) {
        const rem = Math.max(0, Math.ceil((nextMs - Date.now()) / 1000));
        const remHuman = formatCountdownHuman(rem);
        return sniper.off_peak_sleeping
          ? t(`错峰唤醒倒计时 ${remHuman}`, `Off-peak wake in ${remHuman}`)
          : sniper.scheduled_start_at
          ? t(`预约倒计时 ${remHuman}`, `Starts in ${remHuman}`)
          : t(`距离下轮还有 ${remHuman}`, `Next attempt in ${remHuman}`);
      }
    }
    return "";
  })();

  return `
    <section class="card">
      <div class="card-head">
        <div class="item-top">
          ${ICONS.chip}
          <span class="card-title">${escapeHtml(t("后台 API 抢算力（无浏览器模式）", "Headless API Sniper (No Browser)"))}</span>
          <span class="tag ${pubActive ? "tag-ok" : ""}">${escapeHtml(
            pubActive
              ? t("Public API v1beta 就绪", "Public API v1beta Ready")
              : t("旧通道 /tun/m/assign", "Legacy /tun/m/assign")
          )}</span>
        </div>
        ${statusPill}
      </div>

      ${pubBannerHtml}
      ${backoffHtml}
      ${acquiredHtml}

      <div class="sniper-status-bar">
        <div class="sniper-status-main">
          <strong>${escapeHtml(sniper?.status_text || t("空闲", "Idle"))}</strong>
          ${
            liveClockText
              ? `<span id="sniper-live-timer" class="tag">${escapeHtml(liveClockText)}</span>`
              : isRunning && sniper?.next_attempt_at
              ? `<span id="sniper-live-timer" class="tiny-label">${escapeHtml(
                  sniper.scheduled_start_at ? t("预约开抢：", "Starts at: ") : t("下次轮询：", "Next poll: ")
                )}${escapeHtml(formatLocalTime(sniper.next_attempt_at))}</span>`
              : ""
          }
        </div>
        <div class="tiny-label">${escapeHtml(
          guardBadges.length > 0
            ? guardBadges.join(" · ")
            : t(
                "内置防重复开卡对账 · 遇 429 自动退避 · 关窗不中断（高峰期稀缺卡建议切换「网页抢卡」）",
                "Anti-duplicate check · auto 429 backoff · runs in background (Web Sniper recommended for peak hours)"
              )
        )}</div>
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
          <label class="field-label" for="sniper-account-select">${escapeHtml(t("目标账号", "Target Account"))}</label>
          <select id="sniper-account-select" class="select-input" ${isRunning || state.sniperBusy ? "disabled" : ""}>
            <option value="" ${!state.sniperAccountDraft ? "selected" : ""}>${escapeHtml(t("当前激活账号", "Current Active Account"))}</option>
            ${
              accounts.length > 1
                ? `<option value="all" ${state.sniperAccountDraft === "all" ? "selected" : ""}>${escapeHtml(t(`全部 ${accounts.length} 个已登录账号轮询`, `Rotate all ${accounts.length} accounts`))}</option>`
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
          <label class="field-label" for="sniper-interval-input">${escapeHtml(t("轮询间隔 (15~300 秒)", "Poll Interval (15–300s)"))}</label>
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
          <label class="field-label" for="sniper-min-vram-select">${escapeHtml(t("最低显存验收 (防降级)", "Min VRAM Guard"))}</label>
          <select id="sniper-min-vram-select" class="select-input" ${isRunning || state.sniperBusy ? "disabled" : ""}>
            <option value="0" ${state.sniperMinVramDraft === 0 ? "selected" : ""}>${escapeHtml(t("不限（直接保留）", "No minimum (keep any)"))}</option>
            <option value="16" ${state.sniperMinVramDraft === 16 ? "selected" : ""}>≥ 16 GB</option>
            <option value="24" ${state.sniperMinVramDraft === 24 ? "selected" : ""}>≥ 24 GB (L4/A100+)</option>
            <option value="40" ${state.sniperMinVramDraft === 40 ? "selected" : ""}>≥ 40 GB (A100+)</option>
            <option value="80" ${state.sniperMinVramDraft === 80 ? "selected" : ""}>${escapeHtml(t("≥ 80 GB (防 A100 40G 降级)", "≥ 80 GB (reject A100 40GB)"))}</option>
          </select>
        </div>
      </div>

      <div class="settings-grid settings-grid-3 sniper-form-grid">
        <div class="field-col">
          <label class="field-label" for="sniper-fallback-input">${escapeHtml(t("备选显卡（可选）", "Fallback GPUs (Optional)"))}</label>
          <div class="input-with-presets">
            <input
              id="sniper-fallback-input"
              class="code-input"
              type="text"
              placeholder="${escapeHtml(t("留空只抢目标卡，可填如 A100,L4", "Blank = target only, e.g. A100,L4"))}"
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
          <label class="field-label" for="sniper-start-at-input">${escapeHtml(t("预约开抢时间（可选）", "Scheduled Start (Optional)"))}</label>
          <div class="input-with-presets">
            <input
              id="sniper-start-at-input"
              class="code-input"
              type="text"
              placeholder="${escapeHtml(t("留空立即开抢，或填 07:00 / next_offpeak", "Blank=now, or HH:MM / next_offpeak"))}"
              value="${escapeHtml(state.sniperStartAtDraft)}"
              ${isRunning || state.sniperBusy ? "disabled" : ""}
            />
            <div class="preset-mini-row">
              <button type="button" class="preset-chip" data-sniper-start="06:00" ${isRunning ? "disabled" : ""}>06:00</button>
              <button type="button" class="preset-chip" data-sniper-start="${escapeHtml(sniper?.off_peak_window?.windows_local?.prime_start_hhmm || "07:00")}" ${isRunning ? "disabled" : ""}>${escapeHtml(t(`黄金窗 ${sniper?.off_peak_window?.windows_local?.prime_start_hhmm || "07:00"}`, `Prime ${sniper?.off_peak_window?.windows_local?.prime_start_hhmm || "07:00"}`))}</button>
              <button type="button" class="preset-chip" data-sniper-start="next_offpeak" ${isRunning ? "disabled" : ""}>${escapeHtml(t("下个错峰", "Next Off-Peak"))}</button>
              ${state.sniperStartAtDraft ? `<button type="button" class="preset-chip" data-sniper-start="" ${isRunning ? "disabled" : ""}>${escapeHtml(t("清空", "Clear"))}</button>` : ""}
            </div>
          </div>
        </div>

        <div class="field-col">
          <label class="field-label">${escapeHtml(t("内存规格与参考费率", "Memory & Rate"))}</label>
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

      <div class="settings-grid sniper-form-grid">
        ${renderOffPeakControls(snap, isRunning || state.sniperBusy, false)}
        <div class="field-col">
          <span class="field-label">${escapeHtml(t("错峰效果预览", "Off-Peak Preview"))}</span>
          <div class="tiny-label" style="padding-top:6px">
            ${escapeHtml(
              state.sniperOffPeakModeDraft === "adaptive"
                ? t(
                    `黄金窗提速至 ${Math.max(15, Math.min(state.sniperIntervalDraft, Math.floor(state.sniperIntervalDraft / 2)))}s · 欧美高峰自动降频至 ${Math.min(300, Math.max(state.sniperIntervalDraft * 3, 90))}s 省配额`,
                    `Prime boosts to ${Math.max(15, Math.min(state.sniperIntervalDraft, Math.floor(state.sniperIntervalDraft / 2)))}s · Peak slows to ${Math.min(300, Math.max(state.sniperIntervalDraft * 3, 90))}s`
                  )
                : state.sniperOffPeakModeDraft === "offpeak_only"
                ? t(
                    `欧美高峰期 (${sniper?.off_peak_window?.windows_local?.peak || "16:00–04:00"}) 自动休眠不消耗配额，错峰窗口自动唤醒开抢`,
                    `Sleeps during EU/US peak (${sniper?.off_peak_window?.windows_local?.peak || "16:00–04:00"}) and wakes automatically off-peak`
                  )
                : t(
                    `全天候按固定 ${state.sniperIntervalDraft}s 间隔轮询（无视欧美高峰）`,
                    `Polls every ${state.sniperIntervalDraft}s regardless of peak hours`
                  )
            )}
          </div>
        </div>
      </div>

      <div class="settings-grid settings-grid-3 sniper-form-grid">
        <div class="field-col">
          <label class="field-label" for="web-sniper-wd-max">${escapeHtml(t("抢到后定时自停 (分钟，0=不限)", "Auto-Stop After (min, 0=off)"))}</label>
          <input
            id="web-sniper-wd-max"
            class="code-input"
            type="number"
            min="0"
            max="1440"
            step="30"
            value="${state.webSniperWdMaxMinDraft}"
            ${isRunning || state.sniperBusy ? "disabled" : ""}
          />
        </div>
        <div class="field-col">
          <label class="field-label" for="web-sniper-wd-idle">${escapeHtml(t("抢到后闲置自停 (分钟，0=不限)", "Idle Auto-Stop (min, 0=off)"))}</label>
          <input
            id="web-sniper-wd-idle"
            class="code-input"
            type="number"
            min="0"
            max="720"
            step="10"
            value="${state.webSniperWdIdleMinDraft}"
            ${isRunning || state.sniperBusy ? "disabled" : ""}
          />
        </div>
        <div class="field-col">
          <label class="field-label" for="web-sniper-wd-spend">${escapeHtml(t("抢到后消费上限 (CU，0=不限)", "Spend Cap (CU, 0=unlimited)"))}</label>
          <input
            id="web-sniper-wd-spend"
            class="code-input"
            type="number"
            min="0"
            max="100000"
            step="5"
            value="${state.webSniperWdSpendCapDraft}"
            ${isRunning || state.sniperBusy ? "disabled" : ""}
          />
        </div>
      </div>

      <div class="settings-grid sniper-form-grid">
        <div class="field-col">
          <label class="field-label" for="web-sniper-keep-paths">${escapeHtml(t("停前备份路径（逗号分隔，可选）", "Keep Paths Before Stop (Optional)"))}</label>
          <input
            id="web-sniper-keep-paths"
            class="code-input"
            type="text"
            placeholder="${escapeHtml(t("如 /content/checkpoints", "e.g. /content/checkpoints"))}"
            value="${escapeHtml(state.webSniperKeepPathsDraft)}"
            ${isRunning || state.sniperBusy ? "disabled" : ""}
          />
        </div>
        <div class="field-col">
          <label class="field-label" for="web-sniper-keep-local">${escapeHtml(t("停前拉回本机目录（可选）", "Local Keep Dir (Optional)"))}</label>
          <input
            id="web-sniper-keep-local"
            class="code-input"
            type="text"
            placeholder="${escapeHtml(t("如 ~/Downloads/colabhub_keep", "e.g. ~/Downloads/colabhub_keep"))}"
            value="${escapeHtml(state.webSniperKeepLocalDraft)}"
            ${isRunning || state.sniperBusy ? "disabled" : ""}
          />
        </div>
      </div>

      ${renderSniperDrivePresetRow(snap, isRunning || state.sniperBusy)}

      <div class="field-col sniper-init-col">
        <div class="card-head" style="margin-bottom:4px">
          <label class="field-label" for="sniper-init-script-input" style="margin-bottom:0">${escapeHtml(t("抢到并验收通过后自动执行脚本（可选，后台脱钩运行）", "Post-Acquire Script (Optional, Detached)"))}</label>
          <label class="checkbox-label" style="margin:0">
            <input
              id="sniper-init-auto-stop"
              type="checkbox"
              ${state.sniperInitAutoStopDraft ? "checked" : ""}
              ${isRunning || state.sniperBusy ? "disabled" : ""}
            />
            <span>${escapeHtml(t("脚本跑完自动停机", "Auto-stop VM on finish"))}</span>
          </label>
        </div>
        <input
          id="sniper-init-script-input"
          class="code-input"
          type="text"
          placeholder="${escapeHtml(t("如 pip install -q vllm && nvidia-smi", "e.g. pip install -q vllm && nvidia-smi"))}"
          value="${escapeHtml(state.sniperInitScriptDraft)}"
          ${isRunning || state.sniperBusy ? "disabled" : ""}
        />
      </div>

      <div class="create-row create-footer">
        <span class="tiny-label">
          ${escapeHtml(
            sniper?.last_error
              ? t(`最近返回：${sniper.last_error}`, `Last response: ${sniper.last_error}`)
              : t(
                  "抢到后自动探测显存/机房，不达标自动释放重抽，超时自动对账防重复开卡",
                  "Auto-probes VRAM/region on acquire, releases if below Min VRAM, and reconciles timeouts to prevent duplicates"
                )
          )}
        </span>
        ${
          isRunning
            ? `<button id="btn-sniper-stop" class="btn btn-danger btn-sm" ${state.sniperBusy ? "disabled" : ""}>
                ${ICONS.stop}<span>${escapeHtml(state.sniperBusy ? t("停止中...", "Stopping...") : t("停止抢卡", "Stop Sniper"))}</span>
              </button>`
            : `<button id="btn-sniper-start" class="btn btn-primary btn-sm" ${state.sniperBusy ? "disabled" : ""}>
                <span>${escapeHtml(
                  state.sniperBusy
                    ? t("启动中...", "Starting...")
                    : t(
                        `开始抢 ${state.sniperHwDraft}${state.sniperFallbackDraft.trim() ? " (含备选)" : ""}`,
                        `Start Sniping ${state.sniperHwDraft}${state.sniperFallbackDraft.trim() ? " (+fallback)" : ""}`
                      )
                )}</span>
              </button>`
        }
      </div>
    </section>

    ${renderSniperLogsCard(snap, "cli")}
  `;
}

function renderStockHeatmapCard(snap: Snapshot): string {
  const hm = snap.heatmap || snap.sniper?.heatmap;
  const hws = hm?.hardwares || [];
  const totalAttempts = hm?.total_attempts ?? 0;
  const totalHits = hm?.total_hits ?? 0;
  const throttled = snap.sniper?.throttled_cards || [];
  const hotPoolOn = snap.preferences?.hot_pool_focus !== false;

  const axisHours = Array.from({ length: 24 }, (_, h) =>
    h % 4 === 0 ? `<span>${String(h).padStart(2, "0")}</span>` : `<span></span>`
  ).join("");

  const legendHtml = `
    <div class="heatmap-legend" aria-label="${escapeHtml(t("命中率图例", "Hit rate legend"))}">
      <span class="heatmap-legend-item"><span class="heatmap-cell heatmap-swatch"></span>${escapeHtml(t("无数据", "No data"))}</span>
      <span class="heatmap-legend-item"><span class="heatmap-cell hm-lv0-tried heatmap-swatch"></span>0%</span>
      <span class="heatmap-legend-item"><span class="heatmap-cell hm-lv1 heatmap-swatch"></span>&lt;20%</span>
      <span class="heatmap-legend-item"><span class="heatmap-cell hm-lv2 heatmap-swatch"></span>20–50%</span>
      <span class="heatmap-legend-item"><span class="heatmap-cell hm-lv3 heatmap-swatch"></span>&gt;50%</span>
    </div>
  `;

  const rowsHtml =
    hws.length === 0
      ? `<div class="tiny-label">${escapeHtml(t("暂无近 7 天抢卡放货样本。启动网页或后台抢卡后，将自动统计各卡型在 0–23 时的放货命中热力图。", "No 7-day sniping samples yet. Attempts and hits will automatically build the Hardware × 24h release heatmap."))}</div>`
      : `
        <div class="heatmap-wrap">
          <div class="heatmap-grid">
            <div class="heatmap-hours-axis"><span></span>${axisHours}</div>
            ${hws
              .map((hw) => {
                const cells = hm?.matrix?.[hw] || [];
                const cellsHtml = Array.from({ length: 24 }, (_, hr) => {
                  const c = cells[hr] || { hour: hr, attempts: 0, hits: 0, rate: 0 };
                  let cls = "";
                  if (c.hits > 0 && c.rate >= 0.5) cls = "hm-lv3";
                  else if (c.hits > 0 && c.rate >= 0.2) cls = "hm-lv2";
                  else if (c.hits > 0) cls = "hm-lv1";
                  else if (c.attempts > 0) cls = "hm-lv0-tried";
                  const tip = `${hw} ${String(hr).padStart(2, "0")}:00 · ${c.hits}/${c.attempts} (${Math.round(c.rate * 100)}%)`;
                  return `<div class="heatmap-cell ${cls}" title="${escapeHtml(tip)}"></div>`;
                }).join("");
                return `<div class="heatmap-row"><span class="heatmap-hw">${escapeHtml(hw)}</span>${cellsHtml}</div>`;
              })
              .join("")}
          </div>
        </div>
        ${legendHtml}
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

  const statsSummary =
    totalAttempts === 0
      ? t("暂无采样", "No samples")
      : `${totalHits}/${totalAttempts} (${Math.round((hm?.overall_hit_rate ?? 0) * 100)}%)`;

  return `
    <section class="card">
      <div class="card-head">
        <div class="item-top">
          <span class="card-title">${escapeHtml(t("近 7 天放货热力统计（卡型 × 24h）", "7-Day Stock Release Heatmap (GPU × 24h)"))}</span>
          <span class="pill ${hotPoolOn ? "pill-ok" : "pill-muted"}">${escapeHtml(hotPoolOn ? t("动态热池已开", "Hot-Pool ON") : t("热池已关", "Hot-Pool OFF"))}</span>
        </div>
        <span class="tiny-label">${escapeHtml(statsSummary)}</span>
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

  const locked = mode === "web" ? webActive || state.webSniperBusy : cliActive || state.sniperBusy;
  return `${modeBar}${renderOffPeakBanner(snap, locked)}${mode === "web" ? renderWebSniper(snap) : renderCliSniper(snap)}${renderStockHeatmapCard(snap)}`;
}
