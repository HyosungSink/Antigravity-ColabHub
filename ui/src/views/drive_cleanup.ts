import { ICONS } from "../constants.js";
import { t } from "../i18n.js";
import { escapeHtml, formatBytes, state } from "../store.js";
import type { DriveAuthInfo, DriveBlankNotebookItem, Snapshot } from "../types.js";

function formatShortDateTime(iso: string | undefined | null): string {
  if (!iso) return "—";
  try {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    const mm = String(d.getMonth() + 1).padStart(2, "0");
    const dd = String(d.getDate()).padStart(2, "0");
    const hh = String(d.getHours()).padStart(2, "0");
    const mi = String(d.getMinutes()).padStart(2, "0");
    return `${mm}-${dd} ${hh}:${mi}`;
  } catch {
    return iso;
  }
}

function formatCellBadge(item: DriveBlankNotebookItem): string {
  const n = typeof item.cell_count === "number" ? item.cell_count : 0;
  if (n === 0) return t("0 cell（空本）", "0 cells (empty)");
  return t(`${n} 个空 cell`, `${n} empty cell${n > 1 ? "s" : ""}`);
}

export function resolveEffectiveCleanupDriveAccount(
  driveAuth: DriveAuthInfo | undefined | null,
  explicitSelection = ""
): string {
  const driveAccounts = (driveAuth?.accounts || []).filter((a) => a.has_credentials);
  if (driveAccounts.length === 0) return "";
  const validIds = new Set(driveAccounts.map((a) => a.id));
  if (explicitSelection && validIds.has(explicitSelection)) {
    return explicitSelection;
  }
  if (driveAuth?.effective_drive_account && validIds.has(driveAuth.effective_drive_account)) {
    return driveAuth.effective_drive_account;
  }
  if (driveAuth?.default_drive_account && validIds.has(driveAuth.default_drive_account)) {
    return driveAuth.default_drive_account;
  }
  return driveAccounts[0]?.id || "";
}

export function renderBlankNotebookCleanupPanel(
  snap: Snapshot,
  context: "accounts" | "sniper"
): string {
  const driveAuth = snap.drive_auth;
  const driveAccounts = (driveAuth?.accounts || []).filter((a) => a.has_credentials);
  const hasAnyDriveCreds = driveAccounts.length > 0;
  const selectedDrive = resolveEffectiveCleanupDriveAccount(
    driveAuth,
    state.driveCleanupDriveAccount
  );

  const res = state.driveCleanupResult;
  const busy = state.driveCleanupScanning || state.driveCleanupTrashing;
  const remainingBlanks = (res?.blank_files || []).filter((f) => !f.trashed);
  const selectedSet = new Set(state.driveCleanupSelectedIds);
  const activeSelectedIds = remainingBlanks
    .filter((f) => selectedSet.has(f.id))
    .map((f) => f.id);
  const allSelected =
    remainingBlanks.length > 0 && activeSelectedIds.length === remainingBlanks.length;

  const drivePickerHtml =
    driveAccounts.length > 1
      ? `
        <select
          class="select-input select-xs"
          data-cleanup-drive-select="1"
          aria-label="${escapeHtml(t("选择要清理的 Drive 账号", "Select Drive account to scan"))}"
          ${busy ? "disabled" : ""}
        >
          ${driveAccounts
            .map(
              (da) => `
              <option value="${escapeHtml(da.id)}" ${selectedDrive === da.id ? "selected" : ""}>
                ${escapeHtml(da.label ? `${da.label} (${da.email})` : da.email)}
              </option>`
            )
            .join("")}
        </select>
      `
      : "";

  let bodyHtml = "";
  if (!hasAnyDriveCreds) {
    bodyHtml = `
      <div class="cleanup-auth-hint">
        <div class="tiny-label">
          ${escapeHtml(
            t(
              "需要复用一次性「零浏览器 Google Drive 授权」（凭据仅加密存本机 macOS Keychain），即可直连 Drive API 扫描 My Drive/Colab Notebooks/ 下的空白 Untitled*.ipynb 并安全移入回收站。",
              "Uses your one-time Zero-Browser DriveFS authorization (stored in macOS Keychain) to scan My Drive/Colab Notebooks/Untitled*.ipynb via Drive API and safely move verified blank notebooks to Trash."
            )
          )}
        </div>
        ${
          context === "sniper"
            ? `<button type="button" class="btn btn-primary btn-xs" data-cleanup-action="open-drive-auth">
                ${ICONS.drive}<span>${escapeHtml(t("去授权 Drive 账号", "Authorize Drive Account"))}</span>
              </button>`
            : ""
        }
      </div>
    `;
  } else {
    const errHtml = state.driveCleanupError
      ? `<div class="inline-error">${escapeHtml(state.driveCleanupError)}</div>`
      : "";

    let resultHtml = "";
    if (res) {
      const statsParts: string[] = [
        t(`扫描 ${res.scanned_count} 个`, `Scanned ${res.scanned_count}`),
        t(`空白 ${remainingBlanks.length} 个`, `Blank ${remainingBlanks.length}`),
      ];
      if (res.trashed_count > 0) {
        statsParts.push(t(`已移入回收站 ${res.trashed_count} 个`, `Trashed ${res.trashed_count}`));
      }
      if (res.skipped_count > 0) {
        statsParts.push(t(`已保护跳过 ${res.skipped_count} 个`, `Protected ${res.skipped_count}`));
      }

      const tableHtml =
        remainingBlanks.length > 0
          ? `
            <div class="cleanup-table-wrap">
              <table class="cleanup-table">
                <thead>
                  <tr>
                    <th class="cleanup-col-check">
                      <input
                        type="checkbox"
                        data-cleanup-action="toggle-all"
                        ${allSelected ? "checked" : ""}
                        ${busy ? "disabled" : ""}
                        aria-label="${escapeHtml(t("全选空白笔记本", "Select all blank notebooks"))}"
                      />
                    </th>
                    <th>${escapeHtml(t("文件名", "Notebook"))}</th>
                    <th>${escapeHtml(t("校验结果", "Check"))}</th>
                    <th class="cleanup-col-num">${escapeHtml(t("大小", "Size"))}</th>
                    <th class="cleanup-col-num">${escapeHtml(t("修改时间", "Modified"))}</th>
                  </tr>
                </thead>
                <tbody>
                  ${remainingBlanks
                    .map((item) => {
                      const checked = selectedSet.has(item.id);
                      const colabLink =
                        item.web_view_link &&
                        item.web_view_link.startsWith("https://colab.research.google.com/drive/")
                          ? item.web_view_link
                          : "";
                      return `
                        <tr>
                          <td class="cleanup-col-check">
                            <input
                              type="checkbox"
                              data-cleanup-file-id="${escapeHtml(item.id)}"
                              ${checked ? "checked" : ""}
                              ${busy ? "disabled" : ""}
                            />
                          </td>
                          <td class="cleanup-col-name">
                            ${
                              colabLink
                                ? `<button type="button" class="link-btn cleanup-file-link" data-cleanup-open-url="${escapeHtml(colabLink)}" title="${escapeHtml(t("在 Colab 中打开核查", "Open in Colab to inspect"))}">${escapeHtml(item.name)}</button>`
                                : `<span class="cleanup-file-name">${escapeHtml(item.name)}</span>`
                            }
                          </td>
                          <td><span class="tag">${escapeHtml(formatCellBadge(item))}</span></td>
                          <td class="cleanup-col-num">${escapeHtml(formatBytes(item.size) || "—")}</td>
                          <td class="cleanup-col-num">${escapeHtml(formatShortDateTime(item.modified_time))}</td>
                        </tr>
                      `;
                    })
                    .join("")}
                </tbody>
              </table>
            </div>
            <div class="cleanup-confirm-bar">
              <span class="tiny-label">
                ${escapeHtml(
                  t(
                    "执行前将再次实时校验内容是否仍为空白；确认后仅移入 Google Drive 回收站（可随时恢复），绝不永久删除。",
                    "Content is re-verified live right before trashing. Files are moved to Google Drive Trash only (recoverable), never permanently deleted."
                  )
                )}
              </span>
              <button
                type="button"
                class="btn btn-outline-danger btn-sm"
                data-cleanup-action="trash"
                ${busy || activeSelectedIds.length === 0 ? "disabled" : ""}
              >
                ${ICONS.trash}
                <span>${escapeHtml(
                  state.driveCleanupTrashing
                    ? t("移入回收站中...", "Moving to Trash...")
                    : t(
                        `移入回收站（已选 ${activeSelectedIds.length} 个）`,
                        `Move to Trash (${activeSelectedIds.length})`
                      )
                )}</span>
              </button>
            </div>
          `
          : "";

      const skippedHtml =
        res.skipped_files && res.skipped_files.length > 0
          ? `
            <details class="cleanup-skipped-details">
              <summary class="tiny-label">
                ${escapeHtml(
                  t(
                    `已保护跳过 ${res.skipped_files.length} 个非空或受保护文件（点击查看）`,
                    `Protected & skipped ${res.skipped_files.length} non-blank file(s) (click to inspect)`
                  )
                )}
              </summary>
              <div class="cleanup-skipped-list">
                ${res.skipped_files
                  .map(
                    (sf) => `
                    <div class="cleanup-skipped-row">
                      <code>${escapeHtml(sf.name)}</code>
                      <span class="tiny-label">${escapeHtml(sf.reason_label || sf.reason || "")}</span>
                    </div>`
                  )
                  .join("")}
              </div>
            </details>
          `
          : "";

      const failedHtml =
        res.failed_files && res.failed_files.length > 0
          ? `
            <div class="inline-error">
              ${res.failed_files
                .map((ff) => `${escapeHtml(ff.name)}: ${escapeHtml(ff.error)}`)
                .join("<br/>")}
            </div>
          `
          : "";

      const truncatedHtml = res.truncated
        ? `<div class="tiny-label" style="color:var(--warn)">${escapeHtml(
            t(
              "目录中匹配文件超过单次扫描上限，可清理本批后再次扫描。",
              "More matching files exist than the single-scan cap; clean this batch and scan again."
            )
          )}</div>`
        : "";

      resultHtml = `
        <div class="cleanup-summary-bar">
          <span class="cleanup-summary-msg">${escapeHtml(res.message)}</span>
          <span class="cleanup-summary-stats">${escapeHtml(statsParts.join(" · "))}</span>
        </div>
        ${truncatedHtml}
        ${tableHtml}
        ${skippedHtml}
        ${failedHtml}
      `;
    } else if (!state.driveCleanupError) {
      resultHtml = `
        <div class="tiny-label">
          ${escapeHtml(
            t(
              "仅扫描 My Drive/Colab Notebooks/ 下未进回收站的 Untitled*.ipynb，严格校验 0 个 cell 或全部为空内容且无输出；先预览清单，确认后再移入回收站。",
              "Scans only non-trashed Untitled*.ipynb files in My Drive/Colab Notebooks/, strictly verifying 0 cells or empty cells with no outputs. Preview first, then move to Trash."
            )
          )}
        </div>
      `;
    }

    bodyHtml = `${errHtml}${resultHtml}`;
  }

  return `
    <div class="cleanup-panel ${context === "sniper" ? "cleanup-panel-sniper" : "cleanup-panel-accounts"}">
      <div class="cleanup-panel-head">
        <div class="item-top">
          ${ICONS.trash}
          <span class="settings-group-title">${escapeHtml(t("清理空白笔记本（Colab Notebooks）", "Clean Blank Notebooks (Colab Notebooks)"))}</span>
          <span class="tag">${escapeHtml(t("仅移入回收站", "Trash Only"))}</span>
        </div>
        <div class="controls">
          ${drivePickerHtml}
          ${
            hasAnyDriveCreds
              ? `<button
                  type="button"
                  class="btn btn-secondary btn-xs"
                  data-cleanup-action="scan"
                  ${busy ? "disabled" : ""}
                >
                  ${ICONS.refresh}
                  <span>${escapeHtml(
                    state.driveCleanupScanning
                      ? t("扫描中...", "Scanning...")
                      : res
                      ? t("重新扫描", "Rescan")
                      : t("扫描空白笔记本", "Scan Blank Notebooks")
                  )}</span>
                </button>`
              : ""
          }
          ${
            context === "sniper"
              ? `<button type="button" class="btn btn-ghost btn-xs" data-cleanup-action="close">${escapeHtml(t("收起", "Close"))}</button>`
              : ""
          }
        </div>
      </div>
      ${bodyHtml}
    </div>
  `;
}
