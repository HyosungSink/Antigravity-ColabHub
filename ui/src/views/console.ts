import { ICONS } from "../constants.js";
import { t } from "../i18n.js";
import {
  buildCombinedOutput,
  buildHardwareOptions,
  escapeHtml,
  formatBytes,
  formatLocalTime,
  formatModelRate,
  getHardwareRef,
  hardwareBadgeClass,
  state,
} from "../store.js";
import type {
  DetachedJobItem,
  DetachedJobTelemetry,
  HardwareOption,
  Snapshot,
} from "../types.js";

function renderConsoleOutput(): string {
  if (state.lastExecError && !state.consoleRunning) {
    return `<div class="inline-error">${escapeHtml(state.lastExecError)}</div>`;
  }
  if (!state.lastExecResult && !state.consoleRunning) {
    return `
      <div class="terminal-empty">
        ${escapeHtml(
          t(
            "运行结果、实时流式日志与 Matplotlib 图表将显示在这里。长任务运行中可随时点击「中断执行」，同一会话内的变量与导入会持续保留。",
            "Execution output, live logs, and inline Matplotlib plots appear here. You can interrupt long runs anytime while keeping kernel variables intact."
          )
        )}
      </div>
    `;
  }

  const r = state.lastExecResult;
  const combined = r
    ? buildCombinedOutput(r)
    : state.consoleJobStatus === "starting"
    ? t("正在连接/预热云端内核，准备实时流式输出…", "Connecting to cloud kernel and preparing live stream...")
    : t("等待云端输出…", "Waiting for cloud output...");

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
      ? t("正在中断…", "Interrupting...")
      : state.consoleJobStatus === "starting"
      ? t("连接内核中…", "Connecting...")
      : t("实时输出中", "Streaming")
    : isInterrupted
    ? t("已中断执行", "Interrupted")
    : r?.ok
    ? t("执行成功", "Success")
    : t("执行出错", "Error");

  const hw = r?.hardware || "CPU";
  const sess = r?.session || t("初始化中", "Initializing");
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
          ${r?.auto_created ? `<span class="tag">${escapeHtml(t("已自动建机", "Auto-Launched"))}</span>` : ""}
        </div>
        <div class="controls">
          <button
            id="btn-jump-bottom"
            type="button"
            class="link-btn"
            ${state.consolePinBottom ? "hidden" : ""}
            title="${escapeHtml(t("滚动到最新输出并恢复自动跟随底部", "Scroll to latest output and resume auto-follow"))}"
          >${escapeHtml(t("回到底部", "Jump to Bottom"))}</button>
          ${
            !isRunning && r
              ? `<button id="btn-copy-output" class="link-btn">${escapeHtml(state.copiedKey === "console_out" ? t("已复制", "Copied") : t("复制", "Copy"))}</button>
                 <button id="btn-clear-output" class="link-btn">${escapeHtml(t("清空", "Clear"))}</button>`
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
          <span>${escapeHtml(t(`执行历史 (${history.length}/${limit})`, `History (${history.length}/${limit})`))}</span>
          <span class="tiny-label">${escapeHtml(state.showConsoleHistory ? t("收起", "Hide") : t("展开", "Show"))}</span>
        </button>
        <div class="controls">
          ${
            history.length > 0
              ? `<button id="btn-clear-history" class="link-btn" type="button">${escapeHtml(t("清空历史", "Clear History"))}</button>`
              : ""
          }
          <button id="btn-history-settings" class="link-btn" type="button">${escapeHtml(t("修改条数", "Limit"))}</button>
        </div>
      </div>
      ${
        state.showConsoleHistory
          ? history.length === 0
            ? `<div class="tiny-label history-empty">${escapeHtml(t("暂无执行记录。每次在控制台运行代码后会自动保存在这里，点击可一键回填。", "No history yet. Code executed in the console is saved here for quick reuse."))}</div>`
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
                        title="${escapeHtml(t("点击回填此段代码到编辑器", "Load snippet into editor"))}"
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
  const isEditorDirty = Boolean(
    state.editorPath && state.editorContent !== state.editorOriginalContent
  );
  const editorMatchesSession =
    !activeSession ||
    !state.editorSession ||
    state.editorSession === activeSession ||
    isEditorDirty ||
    Boolean(state.editorDiscardPrompt);

  let bodyHtml = "";
  if (!activeSession) {
    bodyHtml = `<div class="tiny-label files-empty">${t(
      "当前没有运行中的云端服务器。先在上方运行代码或在概览页新建实例后，即可浏览、上传与下载服务器 <code>/content</code> 目录文件。",
      "No active cloud runtime. Run code above or launch an instance in Overview to browse, edit, upload, and download files under <code>/content</code>."
    )}</div>`;
  } else if (!state.showFileBrowser) {
    bodyHtml = `<div class="tiny-label files-empty">${t(
      `点击右侧「浏览文件」实时查看实例 <code>${escapeHtml(activeSession)}</code> 上的目录文件，支持在线编辑、上传文件、下载权重/日志与删除。`,
      `Click Browse Files to inspect <code>${escapeHtml(activeSession)}</code> — supports inline editing, uploads, SSH rsync downloads, and deletion.`
    )}</div>`;
  } else {
    const entries = [...(state.filesEntries || [])].sort((a, b) => {
      if (a.type === "directory" && b.type !== "directory") return -1;
      if (a.type !== "directory" && b.type === "directory") return 1;
      return a.name.localeCompare(b.name);
    });

    const listHtml = state.filesLoading
      ? `<div class="tiny-label files-empty">${t(`正在读取 <code>${escapeHtml(curPath)}</code>...`, `Loading <code>${escapeHtml(curPath)}</code>...`)}</div>`
      : state.filesError
      ? `<div class="inline-error">${escapeHtml(state.filesError)}</div>`
      : !isLoadedForCurrent && entries.length === 0
      ? `<div class="tiny-label files-empty">${escapeHtml(t("点击「刷新」加载服务器目录。", "Click Refresh to load directory contents."))}</div>`
      : entries.length === 0
      ? `<div class="tiny-label files-empty">${t(`当前目录 <code>${escapeHtml(curPath)}</code> 为空。`, `Directory <code>${escapeHtml(curPath)}</code> is empty.`)}</div>`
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
                    <button type="button" class="icon-inline-btn" data-copy-path="${escapeHtml(fullPath)}" title="${escapeHtml(t("复制远程路径", "Copy remote path"))}">
                      ${isCopied ? ICONS.check : ICONS.copy}
                    </button>
                    ${
                      !isDir
                        ? isDeleting
                          ? `<span class="tiny-label">${escapeHtml(t("删除中...", "Deleting..."))}</span>`
                          : isConfirming
                          ? `
                            <button type="button" class="btn btn-danger btn-sm" data-confirm-del-file="${escapeHtml(fullPath)}">${escapeHtml(t("确认", "Confirm"))}</button>
                            <button type="button" class="btn btn-ghost btn-sm" data-cancel-del-file="1">${escapeHtml(t("取消", "Cancel"))}</button>
                          `
                          : `<button type="button" class="icon-inline-btn icon-danger-btn" data-ask-del-file="${escapeHtml(fullPath)}" title="${escapeHtml(t("删除云端文件", "Delete remote file"))}">${ICONS.trash}</button>`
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
          <div class="tiny-label">${escapeHtml(t("按本机路径上传（适合 >20MB 大文件或整个文件夹，大文件自动走 SSH rsync）：", "Upload by local path (for >20MB files or directories; auto SSH rsync):"))}</div>
          <div class="auth-row">
            <input
              id="files-local-path-input"
              class="code-input"
              type="text"
              placeholder="${escapeHtml(t("输入本机文件或文件夹绝对路径，如 /Users/you/data/train.csv", "Absolute local file or directory path, e.g. /Users/you/data/train.csv"))}"
              value="${escapeHtml(state.filesLocalUploadDraft)}"
              ${state.filesUploading ? "disabled" : ""}
            />
            <button id="btn-files-submit-path-upload" class="btn btn-primary btn-sm" type="button" ${state.filesUploading ? "disabled" : ""}>
              ${escapeHtml(state.filesUploading ? t("上传中…", "Uploading...") : t("上传到此目录", "Upload Here"))}
            </button>
          </div>
        </div>
      `
      : "";

    const downloadedBannerHtml = state.filesLastDownloaded
      ? `
        <div class="files-downloaded-bar">
          <span class="tiny-label">${escapeHtml(t("已保存到：", "Saved to:"))} <code>${escapeHtml(state.filesLastDownloaded)}</code></span>
          <button id="btn-copy-downloaded-path" class="link-btn" type="button">
            ${escapeHtml(state.copiedKey === "dl_path" ? t("已复制", "Copied") : t("复制路径", "Copy Path"))}
          </button>
        </div>
      `
      : "";

    // Prepend extra leading \n for HTML5 textarea parsing safety (also synced programmatically in app.ts:render)
    const safeTextareaHtml = state.editorContent.startsWith("\n")
      ? `\n${escapeHtml(state.editorContent)}`
      : escapeHtml(state.editorContent);

    const editorBoxHtml =
      state.editorPath && editorMatchesSession
        ? `
        <div class="file-editor-box">
          <div class="file-editor-header">
            <div class="item-top">
              <strong>${escapeHtml(state.editorPath)}</strong>
              ${
                state.editorSession
                  ? `<span class="tag" title="${escapeHtml(t("所属云端实例", "Target runtime session"))}">${escapeHtml(state.editorSession)}</span>`
                  : ""
              }
              ${
                state.editorSha256
                  ? `<span class="tag" title="SHA-256">${escapeHtml(state.editorSha256.slice(0, 10))}</span>`
                  : ""
              }
              <span id="editor-dirty-badge" class="pill pill-warn" ${isEditorDirty ? "" : "hidden"}>${escapeHtml(t("未保存", "Modified"))}</span>
            </div>
            <div class="controls">
              <button id="btn-editor-reload" type="button" class="btn btn-ghost btn-sm" ${state.editorLoading || state.editorSaving ? "disabled" : ""}>${escapeHtml(t("重新加载", "Reload"))}</button>
              <button id="btn-editor-save" type="button" class="btn btn-primary btn-sm" ${state.editorLoading || state.editorSaving ? "disabled" : ""}>${escapeHtml(state.editorSaving ? t("保存中...", "Saving...") : t("保存", "Save"))}</button>
              <button id="btn-editor-close" type="button" class="btn btn-ghost btn-sm">${escapeHtml(t("关闭", "Close"))}</button>
            </div>
          </div>
          ${
            state.editorDiscardPrompt
              ? `<div class="file-editor-discard-bar">
                  <span>${escapeHtml(state.editorDiscardPrompt)}</span>
                  <div class="controls">
                    <button id="btn-editor-discard-confirm" type="button" class="btn btn-danger btn-sm">${escapeHtml(t("放弃修改并继续", "Discard & Continue"))}</button>
                    <button id="btn-editor-discard-cancel" type="button" class="btn btn-ghost btn-sm">${escapeHtml(t("取消", "Cancel"))}</button>
                  </div>
                </div>`
              : ""
          }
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
          >${safeTextareaHtml}</textarea>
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
            ${ICONS.upload}<span>${escapeHtml(state.filesUploading ? t("上传中…", "Uploading...") : t("上传文件", "Upload"))}</span>
          </button>
          <button id="btn-files-toggle-path-upload" class="btn btn-ghost btn-sm" type="button" title="${escapeHtml(t("按本机路径上传大文件/目录（≥阈值自动走 SSH rsync 断点续传）", "Upload by local path (auto SSH rsync for large files/dirs)"))}">
            <span>${escapeHtml(state.filesShowPathUpload ? t("收起路径上传", "Hide Path Upload") : t("大文件/rsync", "Large / rsync"))}</span>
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
          <span class="card-title">${escapeHtml(t("云端文件浏览器", "Cloud File Browser"))}</span>
          ${activeSession ? `<span class="tag">${escapeHtml(activeSession)}</span>` : ""}
        </div>
        ${
          activeSession
            ? `<button id="btn-toggle-files" class="btn btn-secondary btn-sm" type="button">
                ${escapeHtml(state.showFileBrowser ? t("收起文件", "Hide Files") : t("浏览文件", "Browse Files"))}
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
        <span class="tiny-label"><strong>${escapeHtml(t("实时 Loss 曲线", "Live Loss Curve"))}</strong>${escapeHtml(t(`（0-Token 本地解析 · ${tel?.loss_points_total ?? series.length} 采样点）`, ` (0-Token local parse · ${tel?.loss_points_total ?? series.length} pts)`))}</span>
        <span class="tiny-label">
          ${trainPts.length ? `<span style="color:#3b82f6">● train</span> ${trainPts[trainPts.length - 1].loss.toFixed(4)}` : ""}
          ${valPts.length ? ` · <span style="color:#f59e0b">● val</span> ${valPts[valPts.length - 1].val_loss.toFixed(4)}` : ""}
          · ${escapeHtml(t("范围", "Range"))} [${minV.toFixed(3)}, ${maxV.toFixed(3)}]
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
      ? `<div class="tiny-label">${t(
          "暂无云端脱钩后台任务。点击上方「后台脱钩运行」可在 VM <code>/tmp/colabhub_jobs/</code> 长期训练，不受 180s 超时、断网或 Mac 合盖影响，并自动 0-Token 解析 tqdm/Epoch 进度、Auto-ETA 与 Loss 曲线。",
          "No detached jobs yet. Click Run Detached above to launch long-running jobs under <code>/tmp/colabhub_jobs/</code> — immune to 180s timeouts, disconnects, or Mac sleep, with local 0-Token tqdm/ETA/Loss parsing."
        )}</div>`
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
                        ${escapeHtml(state.detachedJobBusy && isSel ? t("拉取中...", "Loading...") : t("查看日志/曲线", "Logs / Curve"))}
                      </button>
                      ${
                        j.status === "running"
                          ? `<button type="button" class="btn btn-outline-danger btn-sm" data-djob-stop="${escapeHtml(j.job_id)}" ${state.detachedJobBusy ? "disabled" : ""}>${escapeHtml(t("终止", "Stop"))}</button>`
                          : ""
                      }
                    </div>
                  </div>
                  <div class="tiny-label">
                    ${escapeHtml(t("实例", "Session"))} ${escapeHtml(j.session)} · ${escapeHtml(t("启动于", "Started"))} ${escapeHtml(formatLocalTime(j.started_at))}
                    ${j.exit_code != null && j.status !== "running" ? ` · exit ${escapeHtml(j.exit_code)}` : ""}
                    ${pct != null ? ` · ${escapeHtml(t("进度", "Progress"))} <strong>${pct}%</strong>` : ""}
                    ${tel?.eta_human ? ` · Auto-ETA <strong>${escapeHtml(tel.eta_human)}</strong>` : ""}
                    ${metricsText ? ` · ${escapeHtml(metricsText)}` : ""}
                    ${j.auto_stop_on_complete ? ` · ${escapeHtml(t("完结自动停机", "Auto-stop on exit"))}` : ""}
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
            <div class="tiny-label"><strong>${escapeHtml(t("报错行高亮（点击直达定位）：", "Detected errors (click to jump):"))}</strong></div>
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
        : `<div class="tiny-label">${escapeHtml(t("暂无日志输出，点击「查看日志/曲线」刷新。", "No log output yet. Click Logs / Curve to refresh."))}</div>`;

    detailHtml = `
      <div class="djob-detail-panel">
        <div class="p0-strip-row">
          <strong>${escapeHtml(t("任务详情：", "Job Detail:"))} ${escapeHtml(selected.job_id)} (${escapeHtml(selected.label)})</strong>
          <div class="controls">
            <button type="button" class="btn btn-secondary btn-sm" data-djob-poll="${escapeHtml(selected.job_id)}" ${state.detachedJobBusy ? "disabled" : ""}>${escapeHtml(t("刷新日志", "Refresh Logs"))}</button>
            <button type="button" class="btn btn-ghost btn-sm" id="btn-djob-close-detail">${escapeHtml(t("收起", "Close"))}</button>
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
          <span class="card-title">${escapeHtml(t("脱钩后台长任务（0-Token 进度 / Loss / Auto-ETA）", "Detached Background Jobs (0-Token Progress / Loss / ETA)"))}</span>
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
            state.showTerminal
              ? `${
                  state.terminalConnected
                    ? `<button id="btn-term-ctrlc" type="button" class="btn btn-ghost btn-sm" title="Send Ctrl+C">Ctrl+C</button>
                       <button id="btn-term-clear" type="button" class="btn btn-ghost btn-sm">${escapeHtml(t("清屏", "Clear"))}</button>`
                    : activeSession
                    ? `<button id="btn-term-open" type="button" class="btn btn-secondary btn-sm" ${state.terminalOpening ? "disabled" : ""}>${escapeHtml(
                        state.terminalOpening ? t("连接中...", "Connecting...") : t("重新连接", "Reconnect")
                      )}</button>`
                    : ""
                }
                 <button id="btn-term-close" type="button" class="btn btn-outline-danger btn-sm">${escapeHtml(
                   state.terminalConnected ? t("断开", "Disconnect") : t("关闭", "Close")
                 )}</button>`
              : activeSession
              ? `<button id="btn-term-open" type="button" class="btn btn-secondary btn-sm" ${state.terminalOpening ? "disabled" : ""}>${escapeHtml(
                  state.terminalOpening ? t("连接中...", "Connecting...") : t("打开终端", "Open Terminal")
                )}</button>`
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

function renderCreateRuntimeCard(snap: Snapshot, hwOpts: HardwareOption[]): string {
  const assignments = snap.cloud.assignments || [];
  const quickChips = hwOpts.slice(0, 5);
  const bodyHtml = state.showCreateForm
    ? renderCreateDrawer(snap, hwOpts)
    : assignments.length === 0
    ? `
      <div class="quick-launch-row">
        <span class="tiny-label">${escapeHtml(t("快速配置：", "Quick configure:"))}</span>
        ${quickChips
          .map((o) => {
            const ref = getHardwareRef(snap, o.value);
            return `<button type="button" class="btn btn-secondary btn-sm" data-open-create-hw="${escapeHtml(o.value)}" ${state.creatingRuntime ? "disabled" : ""}>${escapeHtml(o.label)} <span class="btn-sub-tag">${escapeHtml(ref.vram)}</span></button>`;
          })
          .join("")}
      </div>
    `
    : "";

  return `
    <section class="card">
      <div class="card-head">
        <div class="item-top">
          ${ICONS.server}
          <span class="card-title">${escapeHtml(t("云端服务器", "Cloud Runtimes"))}</span>
          <span class="count-badge">${assignments.length}</span>
          ${
            assignments.length > 0 && !state.showCreateForm
              ? `<span class="tiny-label console-create-summary">${escapeHtml(
                  assignments.map((a) => `${a.name || a.endpoint} (${a.hardware})`).join(" · ")
                )}</span>`
              : ""
          }
        </div>
        <button id="btn-toggle-create" type="button" class="btn btn-primary btn-sm" ${state.creatingRuntime ? "disabled" : ""}>
          ${state.showCreateForm ? escapeHtml(t("收起配置", "Close Form")) : `${ICONS.plus}<span>${escapeHtml(t("新建服务器", "New Runtime"))}</span>`}
        </button>
      </div>
      ${bodyHtml}
    </section>
  `;
}

export function renderConsoleTab(snap: Snapshot): string {
  const assignments = snap.cloud.assignments || [];
  const hwOpts = buildHardwareOptions(snap);
  if (!hwOpts.some((o) => o.value === state.createHwDraft)) {
    state.createHwDraft = hwOpts[0]?.value || "CPU";
  }

  const targetOptions: string[] = [];
  if (assignments.length > 0) {
    targetOptions.push(
      `<optgroup label="${escapeHtml(t("复用运行中的服务器", "Reuse Active Runtime"))}">${assignments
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
    `<optgroup label="${escapeHtml(t("无匹配实例时自动新建", "Auto-Launch if None Active"))}">${hwOpts
      .map((o) => {
        const val = `auto:${o.value}`;
        const ref = getHardwareRef(snap, o.value);
        return `<option value="${escapeHtml(val)}" ${state.consoleTarget === val ? "selected" : ""}>${escapeHtml(t(`自动新建 ${o.label} (${ref.vram})`, `Auto-Launch ${o.label} (${ref.vram})`))}</option>`;
      })
      .join("")}</optgroup>`
  );

  const isAutoTarget = state.consoleTarget.startsWith("auto:");

  return `
    ${renderCreateRuntimeCard(snap, hwOpts)}

    <section class="card console-card">
      <div class="console-target-bar">
        <div class="console-target-left">
          <span class="tiny-label">${escapeHtml(t("执行目标", "Target"))}</span>
          <select id="console-target-select" class="select-input select-grow" ${state.consoleRunning ? "disabled" : ""}>
            ${targetOptions.join("")}
          </select>
        </div>
        <span class="pill ${isAutoTarget ? "pill-warn" : "pill-ok"}">
          ${escapeHtml(isAutoTarget ? t("将自动建机", "Auto-Launch") : t("直连复用", "Direct Reuse"))}
        </span>
      </div>

      <div class="preset-row">
        <span class="tiny-label">${escapeHtml(t("快捷片段", "Snippets"))}</span>
        <button class="preset-chip" data-preset="gpu">GPU (nvidia-smi)</button>
        <button class="preset-chip" data-preset="env">PyTorch / CUDA</button>
        <button class="preset-chip" data-preset="ls">${escapeHtml(t("列 /content", "ls /content"))}</button>
        <button class="preset-chip" data-preset="sys">${escapeHtml(t("磁盘 / 内存", "Disk / RAM"))}</button>
      </div>

      <div class="editor-box">
        <div class="editor-bar">
          <span class="tiny-label">Python / IPython (!shell, %%bash)</span>
          <span class="tiny-label">${escapeHtml(t("Ctrl+Enter 运行", "Ctrl+Enter to Run"))}</span>
        </div>
        <textarea
          id="console-code-input"
          class="console-textarea"
          rows="6"
          spellcheck="false"
          placeholder="${escapeHtml(t("输入 Python 代码或 !nvidia-smi...", "Enter Python code or !nvidia-smi..."))}"
        >${escapeHtml(state.consoleCode)}</textarea>
      </div>

      <div class="create-row create-footer">
        <div class="controls">
          <button id="btn-clear-code" class="btn btn-ghost btn-sm" ${state.consoleRunning ? "disabled" : ""}>${escapeHtml(t("清空代码", "Clear"))}</button>
          <label class="checkbox-label" title="${escapeHtml(t("后台脱钩任务执行完成后自动释放 Colab VM 停止计费", "Automatically stop and release Colab VM once the detached job completes"))}">
            <input id="djob-autostop-check" type="checkbox" ${state.detachedAutoStopDraft ? "checked" : ""} ${state.detachedJobBusy ? "disabled" : ""} />
            <span class="tiny-label">${escapeHtml(t("后台完结自停", "Auto-Stop on Done"))}</span>
          </label>
        </div>
        <div class="controls">
          ${
            state.consoleRunning
              ? `<button id="btn-interrupt-console" class="btn btn-danger btn-sm" ${state.consoleInterrupting ? "disabled" : ""}>
                  ${ICONS.stop}<span>${escapeHtml(state.consoleInterrupting ? t("正在中断…", "Interrupting...") : t("中断执行", "Interrupt"))}</span>
                </button>`
              : ""
          }
          <button id="btn-start-detached-job" class="btn btn-secondary btn-sm" ${state.detachedJobBusy ? "disabled" : ""} title="${escapeHtml(t("提交到云端 VM /tmp/colabhub_jobs/ 脱钩后台运行，不受 180s 超时与断网影响", "Submit detached job to /tmp/colabhub_jobs/ (immune to 180s timeout & disconnects)"))}">
            <span>${escapeHtml(state.detachedJobBusy ? t("提交中...", "Submitting...") : t("后台脱钩运行", "Run Detached"))}</span>
          </button>
          <button id="btn-run-console" class="btn btn-primary btn-sm" ${state.consoleRunning ? "disabled" : ""}>
            ${state.consoleRunning ? escapeHtml(t("实时运行中...", "Running...")) : `${ICONS.play}<span>${escapeHtml(t("运行代码", "Run"))}</span>`}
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
