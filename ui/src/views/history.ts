import { ICONS } from "../constants.js";
import { t } from "../i18n.js";
import { escapeHtml, hardwareBadgeClass, state } from "../store.js";
import type { Snapshot } from "../types.js";

function formatDur(secRaw: number): string {
  const sec = Math.max(0, Math.round(secRaw || 0));
  if (sec < 60) return `${sec}s`;
  const mins = Math.floor(sec / 60);
  const remS = sec % 60;
  if (mins < 60) return remS > 0 && mins < 10 ? `${mins}m ${remS}s` : `${mins}m`;
  const h = Math.floor(mins / 60);
  const remM = mins % 60;
  return `${h}h ${remM}m`;
}

function formatRangeTs(startIso: string, endIso: string): string {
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
}

export function renderHistoryTab(snap: Snapshot): string {
  const ledger = snap.ledger;
  if (!ledger) {
    return `
      <section class="card">
        <div class="empty-desc">${escapeHtml(t("暂无账单与机器使用记录数据。", "No billing or machine usage history available yet."))}</div>
      </section>
    `;
  }

  const trend = ledger.daily_trend || [];
  const maxCu = Math.max(1, ...trend.map((d) => d.cu || 0));
  const W = 760;
  const H = 124;
  const padL = 36;
  const padR = 10;
  const padT = 8;
  const padB = 18;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const slotW = trend.length > 0 ? plotW / trend.length : plotW;
  const barW = Math.max(12, Math.min(34, slotW * 0.56));

  const gridLines = [0, 0.5, 1]
    .map((frac) => {
      const y = padT + plotH * (1 - frac);
      const val = (maxCu * frac).toFixed(frac === 0 ? 0 : 1);
      return `
        <line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="currentColor" stroke-opacity="0.1" stroke-dasharray="3 3" />
        <text x="${padL - 6}" y="${(y + 3).toFixed(1)}" text-anchor="end" font-size="9.5" font-family="ui-monospace,monospace" fill="currentColor" opacity="0.48">${val}</text>
      `;
    })
    .join("");

  const barsSvg = trend
    .map((d, i) => {
      const x = padL + i * slotW + (slotW - barW) / 2;
      const totalH = maxCu > 0 ? (d.cu / maxCu) * plotH : 0;
      const actH = maxCu > 0 ? (d.active_cu / maxCu) * plotH : 0;
      const idlH = Math.max(0, totalH - actH);
      const yAct = padT + plotH - actH;
      const yIdl = padT + plotH - totalH;
      const showLbl = i === 0 || i === trend.length - 1 || i % 3 === 0;
      const tipText = `${d.date}: ${d.cu.toFixed(2)} CU (${t(`活跃 ${d.active_cu.toFixed(2)} / 闲置 ${d.idle_cu.toFixed(2)}`, `Active ${d.active_cu.toFixed(2)} / Idle ${d.idle_cu.toFixed(2)}`)})`;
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

  const sessions = ledger.recent_sessions || [];
  const totalCount =
    ledger.archive_total != null ? ledger.archive_total : sessions.length;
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
            : t("暂无匹配的机器使用记录，运行并释放云端实例后会自动入账。", "No matching machine usage records yet.")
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

  return `
    <section class="card">
      <div class="card-head">
        <div class="item-top">
          ${ICONS.history}
          <span class="card-title">${escapeHtml(t("历史消费账单（14 天趋势）", "CU Billing Ledger (14-Day Trend)"))}</span>
        </div>
        <button id="btn-open-billing" type="button" class="link-btn">${escapeHtml(t("Google 官方账单 ↗", "Google Billing ↗"))}</button>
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
    </section>

    <section class="card">
      <div class="card-head">
        <div class="item-top">
          ${ICONS.server}
          <span class="card-title">${escapeHtml(t("机器使用记录（全量归档 · 永不截断）", "Machine Usage History (Full Archive)"))}</span>
          <span class="count-badge">${totalArch}</span>
        </div>
        <button id="btn-ledger-refresh" type="button" class="btn btn-secondary btn-xs" ${state.ledgerHistoryLoading ? "disabled" : ""}>
          ${ICONS.refresh}<span>${escapeHtml(state.ledgerHistoryLoading ? t("刷新中...", "Loading...") : t("刷新记录", "Reload"))}</span>
        </button>
      </div>
      <div class="usage-history-panel usage-history-panel-standalone">
        ${hwChipsHtml}
        ${filterBarHtml}
        ${totalsStripHtml}
        ${rowsHtml}
        ${pagerHtml}
      </div>
    </section>
  `;
}
