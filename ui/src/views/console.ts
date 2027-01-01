import { ICONS } from "../constants.js";
import { t } from "../i18n.js";
import {
  buildCombinedOutput,
  buildHardwareOptions,
  escapeHtml,
  formatBytes,
  formatLocalTime,
  getHardwareRef,
  hardwareBadgeClass,
  state,
} from "../store.js";
import type { DetachedJobItem, DetachedJobTelemetry, Snapshot } from "../types.js";

function renderConsoleOutput(): string {
  if (state.lastExecError && !state.consoleRunning) {
    return `<div class="inline-error">${escapeHtml(state.lastExecError)}</div>`;
  }
  if (!state.lastExecResult && !state.consoleRunning) {
    return `
      <div class="terminal-empty">
        运行结果、实时流式日志与 Matplotlib 图表将显示在这里。长任务运行中可随时点击「中断执行」，同一会话内的变量与导入会持续保留。
      </div>
    `;
  }

  const r = state.lastExecResult;
  const combined = r
    ? buildCombinedOutput(r)
    : state.consoleJobStatus === "starting"
    ? "正在连接/预热云端内核，准备实时流式输出…"
    : "等待云端输出…";

  const isRunning = state.consoleRunning;
  const isInterrupted = !isRunning && state.consoleJobStatus === "interrupted";
  const pillClass = isRunning
    ? "pill-warn"
    : isInterrupted
    ? "pill-warn"
    : r?.ok
    ? "pill-ok"
    : "pill-danger";
  const pillLabel = isRunning
    ? state.consoleInterrupting
      ? "正在中断…"
      : state.consoleJobStatus === "starting"
      ? "连接内核中…"
      : "实时输出中"
    : isInterrupted
    ? "已中断执行"
    : r?.ok
    ? "执行成功"
    : "执行出错";

  const hw = r?.hardware || "CPU";
  const sess = r?.session || "初始化中";
  const elapsed = isRunning ? state.consoleJobElapsed : r?.elapsed_seconds ?? 0;

  const imgsHtml =
    r?.image_previews && r.image_previews.length > 0
      ? `<div class="output-images">${r.image_previews
          .map(
            (im) =>
              `<img class="output-img" src="data:${escapeHtml(im.mime)};base64,${escapeHtml(im.data)}" alt="plot output" />`
          )
          .join("")}</div>`
      : "";

  return `
    <div class="console-output">
      <div class="console-output-head">
        <div class="item-top">
          <span id="console-live-pill" class="pill ${pillClass}">
            ${isRunning ? `<span class="pulse-dot pulse-warn"></span>` : ""}${escapeHtml(pillLabel)}
          </span>
          <span class="hw-badge ${hardwareBadgeClass(hw)}">${escapeHtml(hw)}</span>
          <span id="console-live-meta" class="tiny-label">${escapeHtml(sess)} · ${elapsed.toFixed(1)}s</span>
          ${r?.auto_created ? `<span class="tag">已自动建机</span>` : ""}
        </div>
        <div class="controls">
          <button
            id="btn-jump-bottom"
            type="button"
            class="link-btn"
            ${state.consolePinBottom ? "hidden" : ""}
            title="滚动到最新输出并恢复自动跟随底部"
          >回到底部</button>
          ${
            !isRunning && r
              ? `<button id="btn-copy-output" class="link-btn">${state.copiedKey === "console_out" ? "已复制" : "复制"}</button>
                 <button id="btn-clear-output" class="link-btn">清空</button>`
              : ""
          }
        </div>
      </div>
      <pre id="console-live-pre" class="console-pre">${escapeHtml(combined)}</pre>
      ${imgsHtml}
    </div>
  `;
}

function renderConsoleHistory(snap: Snapshot): string {
  const history = snap.console_history || [];
  const limit = snap.preferences?.console_history_limit ?? 10;

  return `
    <div class="history-section">
      <div class="history-head">
        <button id="btn-toggle-history" class="advanced-toggle history-toggle" type="button">
          ${ICONS.history}
          <span>执行历史 (${history.length}/${limit})</span>
          <span class="tiny-label">${state.showConsoleHistory ? "收起" : "展开"}</span>
        </button>
        <div class="controls">
          ${
            history.length > 0
              ? `<button id="btn-clear-history" class="link-btn" type="button">清空历史</button>`
              : ""
          }
          <button id="btn-history-settings" class="link-btn" type="button">修改条数</button>
        </div>
      </div>
      ${
        state.showConsoleHistory
          ? history.length === 0
            ? `<div class="tiny-label history-empty">暂无执行记录。每次在控制台运行代码后会自动保存在这里，点击可一键回填。</div>`
            : `<div class="history-list">
                ${history
                  .map((h, idx) => {
                    const firstLine = (h.code || "").trim().split(/\r?\n/)[0] || "";
                    const preview =
                      firstLine.length > 72 ? `${firstLine.slice(0, 72)}…` : firstLine;
                    return `
                      <button
                        type="button"
                        class="history-item"
                        data-load-history="${idx}"
                        title="点击回填此段代码到编辑器"
                      >
                        <div class="history-item-top">
                          <span class="history-dot ${h.ok ? "dot-ok" : "dot-danger"}"></span>
                          <span class="hw-badge ${hardwareBadgeClass(h.hardware)}">${escapeHtml(h.hardware)}</span>
                          <code class="history-code">${escapeHtml(preview)}</code>
                          <span class="tiny-label history-meta">${escapeHtml(formatLocalTime(h.timestamp))}${h.elapsed_seconds != null ? ` · ${h.elapsed_seconds}s` : ""}</span>
                        </div>
                        ${
                          h.output_preview
                            ? `<div class="history-out">${escapeHtml(h.output_preview)}</div>`
                            : ""
                        }
                      </button>
                    `;
                  })
                  .join("")}
              </div>`
          : ""
      }
    </div>
  `;
}

function resolveActiveFileSession(snap: Snapshot): string | null {
  if (state.consoleTarget.startsWith("session:")) {
    return state.consoleTarget.slice("session:".length);
  }
  const first = snap.cloud.assignments?.[0];
  return first ? first.name || first.endpoint : null;
}

function renderFileBrowserCard(snap: Snapshot): string {
  const activeSession = resolveActiveFileSession(snap);
  const curPath = state.filesPath || "/content";
  const canGoUp = curPath !== "/" && curPath !== "/content" && curPath.includes("/");
  const isLoadedForCurrent =
    activeSession && state.filesSession === activeSession && !state.filesError;

  let bodyHtml = "";
  if (!activeSession) {
    bodyHtml = `<div class="tiny-label files-empty">当前没有运行中的云端服务器。先在上方运行代码或在概览页新建实例后，即可浏览、上传与下载服务器 <code>/content</code> 目录文件。</div>`;
  } else if (!state.showFileBrowser) {
    bodyHtml = `<div class="tiny-label files-empty">点击右侧「浏览文件」实时查看实例 <code>${escapeHtml(activeSession)}</code> 上的目录文件，支持上传文件、下载权重/日志与删除。</div>`;
  } else {
    const entries = [...(state.filesEntries || [])].sort((a, b) => {
      if (a.type === "directory" && b.type !== "directory") return -1;
      if (a.type !== "directory" && b.type === "directory") return 1;
      return a.name.localeCompare(b.name);
    });

    const listHtml = state.filesLoading
      ? `<div class="tiny-label files-empty">正在读取 <code>${escapeHtml(curPath)}</code>...</div>`
      : state.filesError
      ? `<div class="inline-error">${escapeHtml(state.filesError)}</div>`
      : !isLoadedForCurrent && entries.length === 0
      ? `<div class="tiny-label files-empty">点击「刷新」加载服务器目录。</div>`
      : entries.length === 0
      ? `<div class="tiny-label files-empty">当前目录 <code>${escapeHtml(curPath)}</code> 为空。</div>`
      : `<div class="files-list">
          ${entries
            .map((e) => {
              const base = curPath.endsWith("/") ? curPath.slice(0, -1) : curPath;
              const fullPath = `${base}/${e.name}`;
              const isDir = e.type === "directory";
              const isConfirming = state.confirmingDeleteFile === fullPath;
              const isDeleting = state.deletingFile === fullPath;
              const isDownloading = state.filesDownloadingPath === fullPath;
              const isCopied = state.copiedKey === `path:${fullPath}`;
              return `
                <div class="file-row">
                  <div class="file-row-main">
                    ${
                      isDir
                        ? `<button type="button" class="file-name-btn is-dir" data-open-dir="${escapeHtml(fullPath)}">${ICONS.folder}<span>${escapeHtml(e.name)}/</span></button>`
                        : `<span class="file-name-label">${ICONS.file}<span>${escapeHtml(e.name)}</span></span>`
                    }
                    ${
                      !isDir && e.size != null
                        ? `<span class="tiny-label file-size">${escapeHtml(formatBytes(e.size))}</span>`
                        : ""
                    }
                  </div>
                  <div class="controls">
                    ${
                      !isDir
                        ? `<button
                            type="button"
                            class="btn btn-ghost btn-sm"
                            data-edit-file="${escapeHtml(fullPath)}"
                            title="${escapeHtml(t("在线查看 / 编辑此文本文件（带 SHA-256 冲突检查）", "View / edit text file inline (with SHA-256 conflict guard)"))}"
                            ${state.editorLoading ? "disabled" : ""}
                          >${escapeHtml(t("编辑", "Edit"))}</button>`
                        : ""
                    }
                    <button
                      type="button"
                      class="icon-inline-btn"
                      data-download-file="${escapeHtml(fullPath)}"
                      title="${escapeHtml(isDir ? t("下载此目录（大文件自动走 SSH rsync 断点续传）", "Download directory (auto rsync over SSH)") : t("下载此文件（大文件自动走 SSH rsync 断点续传）", "Download file (auto rsync over SSH)"))}"
                      ${isDownloading ? "disabled" : ""}
                    >
                      ${isDownloading ? `<span class="tiny-label">${escapeHtml(t("下载中…", "Downloading..."))}</span>` : ICONS.download}
                    </button>
                    <button type="button" class="icon-inline-btn" data-copy-path="${escapeHtml(fullPath)}" title="复制远程路径">
                      ${isCopied ? ICONS.check : ICONS.copy}
                    </button>
                    ${
                      !isDir
                        ? isDeleting
                          ? `<span class="tiny-label">删除中...</span>`
                          : isConfirming
                          ? `
                            <button type="button" class="btn btn-danger btn-sm" data-confirm-del-file="${escapeHtml(fullPath)}">确认</button>
                            <button type="button" class="btn btn-ghost btn-sm" data-cancel-del-file="1">取消</button>
                          `
                          : `<button type="button" class="icon-inline-btn icon-danger-btn" data-ask-del-file="${escapeHtml(fullPath)}" title="删除云端文件">${ICONS.trash}</button>`
                        : ""
                    }
                  </div>
                </div>
              `;
            })
            .join("")}
        </div>`;

    const pathUploadHtml = state.filesShowPathUpload
      ? `
        <div class="files-transfer-box">
          <div class="tiny-label">按本机路径上传（适合 >20MB 大文件或整个文件夹）：</div>
          <div class="auth-row">
            <input
              id="files-local-path-input"
              class="code-input"
              type="text"
              placeholder="输入本机文件或文件夹绝对路径，如 /Users/you/data/train.csv"
              value="${escapeHtml(state.filesLocalUploadDraft)}"
              ${state.filesUploading ? "disabled" : ""}
            />
            <button id="btn-files-submit-path-upload" class="btn btn-primary btn-sm" type="button" ${state.filesUploading ? "disabled" : ""}>
              ${state.filesUploading ? "上传中…" : "上传到此目录"}
            </button>
          </div>
        </div>
      `
      : "";

    const downloadedBannerHtml = state.filesLastDownloaded
      ? `
        <div class="files-downloaded-bar">
          <span class="tiny-label">已保存到：<code>${escapeHtml(state.filesLastDownloaded)}</code></span>
          <button id="btn-copy-downloaded-path" class="link-btn" type="button">
            ${state.copiedKey === "dl_path" ? "已复制" : "复制路径"}
          </button>
        </div>
      `
      : "";

    const editorBoxHtml = state.editorPath
      ? `
        <div class="file-editor-box">
          <div class="card-head">
            <div class="item-top">
              <strong>${escapeHtml(state.editorPath)}</strong>
              ${
                state.editorSha256
                  ? `<span class="tag" title="SHA-256">${escapeHtml(state.editorSha256.slice(0, 10))}</span>`
                  : ""
              }
              ${
                state.editorContent !== state.editorOriginalContent
                  ? `<span class="pill pill-warn">${escapeHtml(t("未保存", "Modified"))}</span>`
                  : ""
              }
            </div>
            <div class="controls">
              <button id="btn-editor-reload" type="button" class="btn btn-ghost btn-sm" ${state.editorLoading || state.editorSaving ? "disabled" : ""}>${escapeHtml(t("重新加载", "Reload"))}</button>
              <button id="btn-editor-save" type="button" class="btn btn-primary btn-sm" ${state.editorLoading || state.editorSaving ? "disabled" : ""}>${state.editorSaving ? t("保存中...", "Saving...") : t("保存", "Save")}</button>
              <button id="btn-editor-close" type="button" class="btn btn-ghost btn-sm">${escapeHtml(t("关闭", "Close"))}</button>
            </div>
          </div>
          ${
            state.editorError
              ? `<div class="inline-error">
                  ${escapeHtml(state.editorError)}
                  ${
                    state.editorConflict
                      ? ` <button id="btn-editor-force-save" type="button" class="btn btn-danger btn-sm" ${state.editorSaving ? "disabled" : ""}>${escapeHtml(t("强制覆盖保存", "Force Overwrite"))}</button>`
                      : ""
                  }
                </div>`
              : ""
          }
          <textarea
            id="file-editor-textarea"
            class="file-editor-textarea"
            spellcheck="false"
            ${state.editorLoading || state.editorSaving ? "disabled" : ""}
          >${escapeHtml(state.editorContent)}</textarea>
        </div>
      `
      : "";

    bodyHtml = `
      <div class="files-toolbar">
        <div class="files-path-bar">
          <code class="files-path-code">${escapeHtml(curPath)}</code>
          ${
            canGoUp
              ? `<button id="btn-files-up" class="link-btn" type="button">${escapeHtml(t("返回上级", "Up"))}</button>`
              : ""
          }
          ${
            curPath !== "/content"
              ? `<button id="btn-files-root" class="link-btn" type="button">/content</button>`
              : ""
          }
        </div>
        <div class="controls">
          <input id="files-upload-input" type="file" hidden />
          <button id="btn-files-pick-upload" class="btn btn-secondary btn-sm" type="button" ${state.filesUploading ? "disabled" : ""} title="${escapeHtml(t("选择本机文件上传到当前目录（≤20MB）", "Upload local file (<=20MB)"))}">
            ${ICONS.upload}<span>${state.filesUploading ? t("上传中…", "Uploading...") : t("上传文件", "Upload")}</span>
          </button>
          <button id="btn-files-toggle-path-upload" class="btn btn-ghost btn-sm" type="button" title="${escapeHtml(t("按本机路径上传大文件/目录（≥阈值自动走 SSH rsync 断点续传）", "Upload by local path (auto SSH rsync for large files/dirs)"))}">
            <span>${state.filesShowPathUpload ? t("收起路径上传", "Hide Path Upload") : t("大文件/rsync", "Large / rsync")}</span>
          </button>
          <button id="btn-files-refresh" class="btn btn-ghost btn-sm ${state.filesLoading ? "is-spinning" : ""}" ${state.filesLoading ? "disabled" : ""} type="button">
            ${ICONS.refresh}<span>${escapeHtml(t("刷新", "Refresh"))}</span>
          </button>
        </div>
      </div>
      ${pathUploadHtml}
      <div class="files-dl-dir-row">
        <span class="tiny-label">${escapeHtml(t("下载保存目录：", "Download dir:"))}</span>
        <input
          id="files-download-dir-input"
          class="code-input files-dl-input"
          type="text"
          placeholder="${escapeHtml(t("留空默认保存到系统 Downloads 目录（大文件自动走 SSH rsync 断点续传）", "Leave blank for ~/Downloads (auto SSH rsync for large files)"))}"
          value="${escapeHtml(state.filesDownloadDirDraft)}"
        />
      </div>
      ${downloadedBannerHtml}
      ${listHtml}
      ${editorBoxHtml}
    `;
  }

  return `
    <section class="card files-card">
      <div class="card-head">
        <div class="item-top">
          ${ICONS.folder}
          <span class="card-title">云端文件浏览器</span>
          ${activeSession ? `<span class="tag">${escapeHtml(activeSession)}</span>` : ""}
        </div>
        ${
          activeSession
            ? `<button id="btn-toggle-files" class="btn btn-secondary btn-sm" type="button">
                ${state.showFileBrowser ? "收起文件" : "浏览文件"}
              </button>`
            : ""
        }
      </div>
      ${bodyHtml}
    </section>
  `;
}

function renderLossCurveSvg(tel: DetachedJobTelemetry | null | undefined): string {
  const series = tel?.loss_series || [];
  const trainPts = series.filter((p) => typeof p.loss === "number") as Array<{ step: number; loss: number }>;
  const valPts = series.filter((p) => typeof p.val_loss === "number") as Array<{ step: number; val_loss: number }>;
  if (trainPts.length < 2 && valPts.length < 2) {
    return "";
  }
  const allVals = [
    ...trainPts.map((p) => p.loss),
    ...valPts.map((p) => p.val_loss),
  ];
  const minV = Math.min(...allVals);
  const maxV = Math.max(...allVals);
  const span = maxV - minV || 1;
  const W = 420;
  const H = 96;
  const padX = 8;
  const padY = 10;

  const toPoints = (pts: Array<{ v: number }>) =>
    pts
      .map((p, i) => {
        const x = padX + (pts.length > 1 ? (i / (pts.length - 1)) * (W - padX * 2) : 0);
        const y = padY + (1 - (p.v - minV) / span) * (H - padY * 2);
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      })
      .join(" ");

  const trainPoly = trainPts.length >= 2
    ? `<polyline fill="none" stroke="#3b82f6" stroke-width="2" points="${toPoints(trainPts.map((p) => ({ v: p.loss })))}" />`
    : "";
  const valPoly = valPts.length >= 2
    ? `<polyline fill="none" stroke="#f59e0b" stroke-width="2" stroke-dasharray="4 3" points="${toPoints(valPts.map((p) => ({ v: p.val_loss })))}" />`
    : "";

  return `
    <div class="loss-chart-box">
      <div class="p0-strip-row">
        <span class="tiny-label"><strong>实时 Loss 曲线</strong>（0-Token 本地解析 · ${tel?.loss_points_total ?? series.length} 采样点）</span>
        <span class="tiny-label">
          ${trainPts.length ? `<span style="color:#3b82f6">● train</span> ${trainPts[trainPts.length - 1].loss.toFixed(4)}` : ""}
          ${valPts.length ? ` · <span style="color:#f59e0b">● val</span> ${valPts[valPts.length - 1].val_loss.toFixed(4)}` : ""}
          · 范围 [${minV.toFixed(3)}, ${maxV.toFixed(3)}]
        </span>
      </div>
      <svg class="loss-chart-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
        ${trainPoly}
        ${valPoly}
      </svg>
    </div>
  `;
}

function renderDetachedJobsCard(snap: Snapshot): string {
  const jobs: DetachedJobItem[] = snap.detached_jobs || [];
  const selected =
    state.detachedJobDetail && state.detachedJobDetail.job_id === state.selectedDetachedJobId
      ? state.detachedJobDetail
      : jobs.find((j) => j.job_id === state.selectedDetachedJobId) || null;

  const listHtml =
    jobs.length === 0
      ? `<div class="tiny-label">暂无云端脱钩后台任务。点击上方「后台脱钩运行」可在 VM <code>/tmp/colabhub_jobs/</code> 长期训练，不受 180s 超时、断网或 Mac 合盖影响，并自动 0-Token 解析 tqdm/Epoch 进度、Auto-ETA 与 Loss 曲线。</div>`
      : `<div class="djob-list">
          ${jobs
            .map((j) => {
              const tel = j.telemetry;
              const isSel = j.job_id === state.selectedDetachedJobId;
              const stClass =
                j.status === "running"
                  ? "pill-warn"
                  : j.status === "succeeded"
                  ? "pill-ok"
                  : j.status === "failed"
                  ? "pill-danger"
                  : "pill-muted";
              const metricsText =
                tel?.latest_metrics && Object.keys(tel.latest_metrics).length > 0
                  ? Object.entries(tel.latest_metrics)
                      .map(([k, v]) => `${k}=${v}`)
                      .join(" · ")
                  : "";
              const pct = tel?.progress_pct;
              return `
                <div class="djob-row ${isSel ? "djob-selected" : ""}">
                  <div class="p0-strip-row">
                    <div class="item-top">
                      <span class="pill ${stClass}">${escapeHtml(j.status)}</span>
                      <span class="hw-badge ${hardwareBadgeClass(j.hardware)}">${escapeHtml(j.hardware)}</span>
                      <strong>${escapeHtml(j.label)}</strong>
                      <code class="tiny-label">${escapeHtml(j.job_id)}</code>
                    </div>
                    <div class="controls">
                      <button type="button" class="btn btn-secondary btn-sm" data-djob-poll="${escapeHtml(j.job_id)}" ${state.detachedJobBusy ? "disabled" : ""}>
                        ${state.detachedJobBusy && isSel ? "拉取中..." : "查看日志/曲线"}
                      </button>
                      ${
                        j.status === "running"
                          ? `<button type="button" class="btn btn-outline-danger btn-sm" data-djob-stop="${escapeHtml(j.job_id)}" ${state.detachedJobBusy ? "disabled" : ""}>终止</button>`
                          : ""
                      }
                    </div>
                  </div>
                  <div class="tiny-label">
                    实例 ${escapeHtml(j.session)} · 启动于 ${escapeHtml(formatLocalTime(j.started_at))}
                    ${pct != null ? ` · 进度 <strong>${pct}%</strong>` : ""}
                    ${tel?.eta_human ? ` · Auto-ETA <strong>${escapeHtml(tel.eta_human)}</strong>` : ""}
                    ${metricsText ? ` · ${escapeHtml(metricsText)}` : ""}
                    ${j.auto_stop_on_complete ? ` · 完结自动停机` : ""}
                  </div>
                  ${
                    pct != null
                      ? `<div class="progress-track"><div class="progress-fill tone-ok" style="width:${Math.min(100, Math.max(0, pct)).toFixed(1)}%"></div></div>`
                      : ""
                  }
                </div>
              `;
            })
            .join("")}
        </div>`;

  let detailHtml = "";
  if (selected) {
    const tel = selected.telemetry;
    const errSet = new Set((tel?.error_lines || []).map((e) => e.line));
    const normLog = (state.detachedJobLogText || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
    const lines = normLog.split("\n");
    const baseOffset = state.detachedJobLineOffset || 0;
    const errJumpHtml =
      tel?.error_lines && tel.error_lines.length > 0
        ? `
          <div class="djob-err-list">
            <div class="tiny-label"><strong>报错行高亮（点击直达定位）：</strong></div>
            ${tel.error_lines
              .slice(0, 6)
              .map(
                (e) =>
                  `<button type="button" class="djob-err-btn" data-djob-jump-line="${e.line}">L${e.line}: ${escapeHtml(e.text)}</button>`
              )
              .join("")}
          </div>
        `
        : "";
    const logLinesHtml =
      lines.length > 0 && normLog
        ? `<div id="djob-log-box" class="djob-log-box">
            ${lines
              .map((ln, idx) => {
                const lno = baseOffset + idx + 1;
                const isErr = errSet.has(lno);
                const isJump = state.detachedHighlightLine === lno;
                return `<div id="djob-ln-${lno}" class="djob-log-line ${isErr ? "is-error-line" : ""} ${isJump ? "is-jump-target" : ""}"><span class="djob-ln">${lno}</span><span>${escapeHtml(ln)}</span></div>`;
              })
              .join("")}
          </div>`
        : `<div class="tiny-label">暂无日志输出，点击「查看日志/曲线」刷新。</div>`;

    detailHtml = `
      <div class="djob-detail-panel">
        <div class="p0-strip-row">
          <strong>任务详情：${escapeHtml(selected.job_id)} (${escapeHtml(selected.label)})</strong>
          <div class="controls">
            <button type="button" class="btn btn-secondary btn-sm" data-djob-poll="${escapeHtml(selected.job_id)}" ${state.detachedJobBusy ? "disabled" : ""}>刷新日志</button>
            <button type="button" class="btn btn-ghost btn-sm" id="btn-djob-close-detail">收起</button>
          </div>
        </div>
        ${renderLossCurveSvg(tel)}
        ${errJumpHtml}
        ${logLinesHtml}
      </div>
    `;
  }

  return `
    <section class="card">
      <div class="card-head">
        <div class="item-top">
          ${ICONS.terminal}
          <span class="card-title">脱钩后台长任务（0-Token 进度 / Loss / Auto-ETA）</span>
          <span class="count-badge">${jobs.length}</span>
        </div>
      </div>
      ${listHtml}
      ${detailHtml}
    </section>
  `;
}

function renderInteractiveTerminalCard(snap: Snapshot): string {
  const activeSession = resolveActiveFileSession(snap);
  const pillCls = state.terminalConnected
    ? "pill-ok"
    : state.terminalOpening
    ? "pill-warn"
    : "pill-muted";
  const pillTxt = state.terminalConnected
    ? t("SSH PTY 已连接", "SSH PTY Live")
    : state.terminalOpening
    ? t("建连中...", "Connecting...")
    : t("未连接", "Disconnected");

  return `
    <section class="card terminal-card">
      <div class="card-head">
        <div class="item-top">
          ${ICONS.terminal}
          <span class="card-title">${escapeHtml(t("交互式真终端 (xterm.js over SSH)", "Interactive Terminal (xterm.js over SSH)"))}</span>
          <span class="pill ${pillCls}">${escapeHtml(pillTxt)}</span>
          ${state.terminalSession ? `<span class="tag">${escapeHtml(state.terminalSession)}</span>` : ""}
        </div>
        <div class="controls">
          ${
            state.showTerminal && state.terminalConnected
              ? `<button id="btn-term-ctrlc" type="button" class="btn btn-ghost btn-sm" title="Send Ctrl+C">Ctrl+C</button>
                 <button id="btn-term-clear" type="button" class="btn btn-ghost btn-sm">${escapeHtml(t("清屏", "Clear"))}</button>
                 <button id="btn-term-close" type="button" class="btn btn-outline-danger btn-sm">${escapeHtml(t("断开", "Disconnect"))}</button>`
              : activeSession
              ? `<button id="btn-term-open" type="button" class="btn btn-secondary btn-sm" ${state.terminalOpening ? "disabled" : ""}>${
                  state.terminalOpening ? t("连接中...", "Connecting...") : t("打开终端", "Open Terminal")
                }</button>`
              : ""
          }
        </div>
      </div>
      ${
        !activeSession
          ? `<div class="tiny-label">${escapeHtml(t("当前没有活跃云端实例。新建或接管实例后，可直接在此运行 nvtop / htop / tmux / vim（复用 ControlMaster SSH 隧道）。", "No active runtime. Launch a runtime to use nvtop, htop, tmux, or vim over ControlMaster SSH."))}</div>`
          : state.showTerminal
          ? `
            ${state.terminalError ? `<div class="inline-error">${escapeHtml(state.terminalError)}</div>` : ""}
            <div id="xterm-mount" class="xterm-shell"></div>
            <div class="tiny-label" style="margin-top:6px">${escapeHtml(t("支持完整 ANSI/256 色终端交互：nvtop · htop · tmux · vim · 窗口自适应缩放", "Full VT100/256-color PTY over ControlMaster SSH: nvtop · htop · tmux · vim"))}</div>
          `
          : `<div class="tiny-label">${escapeHtml(t("点击右侧「打开终端」即可在侧边栏直接进入交互式 Shell，支持 nvtop / htop / tmux / vim。", "Click Open Terminal to start an interactive SSH shell directly inside the side pane."))}</div>`
      }
    </section>
  `;
}

export function renderConsoleTab(snap: Snapshot): string {
  const assignments = snap.cloud.assignments || [];
  const hwOpts = buildHardwareOptions(snap);

  const targetOptions: string[] = [];
  if (assignments.length > 0) {
    targetOptions.push(
      `<optgroup label="复用运行中的服务器">${assignments
        .map((a) => {
          const val = `session:${a.name || a.endpoint}`;
          const vram = a.specs?.gpu_vram_total_gb
            ? ` · ${a.specs.gpu_vram_total_gb}G VRAM`
            : "";
          const label = `${a.name || a.endpoint} (${a.hardware}${vram})`;
          return `<option value="${escapeHtml(val)}" ${state.consoleTarget === val ? "selected" : ""}>${escapeHtml(label)}</option>`;
        })
        .join("")}</optgroup>`
    );
  }
  targetOptions.push(
    `<optgroup label="无匹配实例时自动新建">${hwOpts
      .map((o) => {
        const val = `auto:${o.value}`;
        const ref = getHardwareRef(snap, o.value);
        return `<option value="${escapeHtml(val)}" ${state.consoleTarget === val ? "selected" : ""}>自动新建 ${escapeHtml(o.label)} (${escapeHtml(ref.vram)})</option>`;
      })
      .join("")}</optgroup>`
  );

  const isAutoTarget = state.consoleTarget.startsWith("auto:");

  return `
    <section class="card console-card">
      <div class="console-target-bar">
        <div class="console-target-left">
          <span class="tiny-label">执行目标</span>
          <select id="console-target-select" class="select-input select-grow" ${state.consoleRunning ? "disabled" : ""}>
            ${targetOptions.join("")}
          </select>
        </div>
        <span class="pill ${isAutoTarget ? "pill-warn" : "pill-ok"}">
          ${isAutoTarget ? "将自动建机" : "直连复用"}
        </span>
      </div>

      <div class="preset-row">
        <span class="tiny-label">快捷片段</span>
        <button class="preset-chip" data-preset="gpu">GPU (nvidia-smi)</button>
        <button class="preset-chip" data-preset="env">PyTorch / CUDA</button>
        <button class="preset-chip" data-preset="ls">列 /content</button>
        <button class="preset-chip" data-preset="sys">磁盘 / 内存</button>
      </div>

      <div class="editor-box">
        <div class="editor-bar">
          <span class="tiny-label">Python / IPython (!shell, %%bash)</span>
          <span class="tiny-label">Ctrl+Enter 运行</span>
        </div>
        <textarea
          id="console-code-input"
          class="console-textarea"
          rows="6"
          spellcheck="false"
          placeholder="输入 Python 代码或 !nvidia-smi..."
        >${escapeHtml(state.consoleCode)}</textarea>
      </div>

      <div class="create-row create-footer">
        <div class="controls">
          <button id="btn-clear-code" class="btn btn-ghost btn-sm" ${state.consoleRunning ? "disabled" : ""}>清空代码</button>
          <label class="checkbox-label" title="后台脱钩任务执行完成后自动释放 Colab VM 停止计费">
            <input id="djob-autostop-check" type="checkbox" ${state.detachedAutoStopDraft ? "checked" : ""} ${state.detachedJobBusy ? "disabled" : ""} />
            <span class="tiny-label">后台完结自停</span>
          </label>
        </div>
        <div class="controls">
          ${
            state.consoleRunning
              ? `<button id="btn-interrupt-console" class="btn btn-danger btn-sm" ${state.consoleInterrupting ? "disabled" : ""}>
                  ${ICONS.stop}<span>${state.consoleInterrupting ? "正在中断…" : "中断执行"}</span>
                </button>`
              : ""
          }
          <button id="btn-start-detached-job" class="btn btn-secondary btn-sm" ${state.detachedJobBusy ? "disabled" : ""} title="提交到云端 VM /tmp/colabhub_jobs/ 脱钩后台运行，不受 180s 超时与断网影响">
            <span>${state.detachedJobBusy ? "提交中..." : "后台脱钩运行"}</span>
          </button>
          <button id="btn-run-console" class="btn btn-primary btn-sm" ${state.consoleRunning ? "disabled" : ""}>
            ${state.consoleRunning ? "实时运行中..." : `${ICONS.play}<span>运行代码</span>`}
          </button>
        </div>
      </div>

      ${renderConsoleOutput()}
      ${renderConsoleHistory(snap)}
    </section>

    ${renderInteractiveTerminalCard(snap)}
    ${renderDetachedJobsCard(snap)}
    ${renderFileBrowserCard(snap)}
  `;
}
