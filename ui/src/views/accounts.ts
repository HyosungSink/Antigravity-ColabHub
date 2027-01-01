import { ICONS } from "../constants.js";
import { t } from "../i18n.js";
import { escapeHtml, state } from "../store.js";
import type { AccountSummaryItem, Snapshot } from "../types.js";
import { renderBlankNotebookCleanupPanel } from "./drive_cleanup.js";

function shortEmail(email: string): string {
  const clean = (email || "").trim();
  const at = clean.indexOf("@");
  if (at > 0 && clean.length > 22) {
    return `${clean.slice(0, Math.min(at, 12))}…${clean.slice(at)}`;
  }
  return clean || t("已登录", "Signed In");
}

function accountDisplayName(acc: { label?: string | null; email?: string | null; id?: string | null }): string {
  const lbl = (acc.label || "").trim();
  if (lbl) return lbl;
  return shortEmail(acc.email || acc.id || "");
}

export function renderAccountTrigger(snap: Snapshot | null): string {
  if (!snap) return "";
  const accts = snap.accounts;
  const count = accts?.count ?? 0;
  if (!snap.cloud.authenticated && count === 0) return "";

  const activeItem = accts?.items?.find((a) => a.active);
  const label = activeItem
    ? accountDisplayName(activeItem)
    : accountDisplayName({
        label: snap.cloud.account_label,
        email: snap.cloud.email,
        id: snap.cloud.account_id,
      });

  const otherActive = accts?.other_active_count ?? 0;
  const countBadge = count > 1 ? `<span class="account-count-badge">${count}</span>` : "";
  const burnDot =
    otherActive > 0
      ? `<span class="account-burn-dot" title="${escapeHtml(t(`其他账号有 ${otherActive} 台运行中实例`, `${otherActive} active runtime(s) on other accounts`))}"></span>`
      : "";

  return `
    <button
      id="btn-account-switcher"
      class="btn btn-secondary btn-sm account-pill ${state.showAccountDrawer ? "account-pill-open" : ""}"
      title="${escapeHtml(t("切换或管理已连接的 Google Colab 账号", "Switch or manage connected Google Colab accounts"))}"
    >
      ${ICONS.user}
      <span class="account-pill-label">${escapeHtml(label)}</span>
      ${countBadge}
      ${burnDot}
      ${ICONS.chevronDown}
    </button>
  `;
}

export function renderOtherAccountsBurnBanner(snap: Snapshot | null): string {
  const accts = snap?.accounts;
  if (!accts || accts.other_active_count <= 0) return "";
  const burning = accts.other_burning_accounts || [];
  const first = burning[0];
  const summaryParts = burning.map((b) => {
    const name = b.label ? `${b.label} (${b.email})` : b.email;
    const ratePart = b.rate_hourly > 0 ? ` · ${b.rate_hourly.toFixed(2)} CU/hr` : "";
    return t(`${name}：${b.assignments_count} 台${ratePart}`, `${name}: ${b.assignments_count} active${ratePart}`);
  });
  const totalRateStr =
    accts.other_rate_hourly > 0
      ? t(`（合计约 ${accts.other_rate_hourly.toFixed(2)} CU/hr）`, ` (total ~${accts.other_rate_hourly.toFixed(2)} CU/hr)`)
      : "";

  return `
    <div class="alert-banner alert-warn other-burn-banner">
      <div class="alert-banner-text">
        ${ICONS.alert}
        <span>
          <strong>${escapeHtml(t(`其他账号有 ${accts.other_active_count} 台运行中实例${totalRateStr}`, `${accts.other_active_count} active runtime(s) on other accounts${totalRateStr}`))}</strong>${escapeHtml(t("：", ": "))}${escapeHtml(summaryParts.join(t("；", "; ")))}
        </span>
      </div>
      ${
        first
          ? `<button class="btn btn-secondary btn-sm" data-switch-account="${escapeHtml(first.id)}" ${state.switchingAccountId ? "disabled" : ""}>
              ${escapeHtml(state.switchingAccountId === first.id ? t("切换中...", "Switching...") : t("切换过去查看", "Switch & View"))}
            </button>`
          : ""
      }
    </div>
  `;
}

function renderAccountRow(acc: AccountSummaryItem): string {
  const isRenaming = state.renamingAccountId === acc.id;
  const isConfirmingRemove = state.confirmingRemoveAccountId === acc.id;
  const isBusy =
    state.switchingAccountId === acc.id || state.removingAccountId === acc.id;

  const balText =
    typeof acc.balance === "number" ? `${acc.balance.toFixed(1)} CU` : "-- CU";
  const isBurning = acc.assignments_count > 0 || acc.rate_hourly > 0;
  const statusPill = acc.error
    ? `<span class="pill pill-danger" title="${escapeHtml(acc.error)}">${escapeHtml(t("状态异常", "Error"))}</span>`
    : isBurning
    ? `<span class="pill pill-warn"><span class="pulse-dot pulse-warn"></span>${escapeHtml(t(`${acc.assignments_count} 台 · ${acc.rate_hourly.toFixed(2)}/hr`, `${acc.assignments_count} active · ${acc.rate_hourly.toFixed(2)}/hr`))}</span>`
    : `<span class="pill pill-ok">${escapeHtml(t("空闲", "Idle"))}</span>`;

  if (isRenaming) {
    return `
      <div class="account-row ${acc.active ? "account-row-active" : ""}">
        <div class="account-rename-form">
          <input
            id="rename-account-input"
            class="code-input"
            type="text"
            maxlength="32"
            placeholder="${escapeHtml(t("输入账号备注（如：主号 / 工作号 / Pro+，留空清除）", "Account label (e.g. Personal / Work / Pro+, blank to clear)"))}"
            value="${escapeHtml(state.renameAccountDraft)}"
          />
          <button class="btn btn-primary btn-sm" data-save-rename="${escapeHtml(acc.id)}">${escapeHtml(t("保存", "Save"))}</button>
          <button class="btn btn-ghost btn-sm" id="btn-cancel-rename-account">${escapeHtml(t("取消", "Cancel"))}</button>
        </div>
      </div>
    `;
  }

  return `
    <div class="account-row ${acc.active ? "account-row-active" : ""}">
      <div class="account-row-main">
        <div class="account-row-title">
          <span class="account-name">${escapeHtml(acc.label || acc.email)}</span>
          ${acc.active ? `<span class="tag tag-active-account">${escapeHtml(t("当前", "Active"))}</span>` : ""}
          ${statusPill}
        </div>
        <div class="account-row-meta">
          ${acc.label ? `<span>${escapeHtml(acc.email)}</span><span>·</span>` : ""}
          <span>${escapeHtml(t("余额", "Balance"))} <strong>${balText}</strong></span>
        </div>
      </div>
      <div class="account-row-actions">
        ${
          !acc.active
            ? `<button class="btn btn-primary btn-sm" data-switch-account="${escapeHtml(acc.id)}" ${isBusy ? "disabled" : ""}>
                ${escapeHtml(state.switchingAccountId === acc.id ? t("切换中...", "Switching...") : t("切换", "Switch"))}
              </button>`
            : ""
        }
        <button class="btn btn-ghost btn-sm" data-start-rename="${escapeHtml(acc.id)}" data-current-label="${escapeHtml(acc.label || "")}" ${isBusy ? "disabled" : ""}>
          ${escapeHtml(t("改备注", "Rename"))}
        </button>
        ${
          isConfirmingRemove
            ? `
              <button class="btn btn-danger btn-sm" data-confirm-remove-account="${escapeHtml(acc.id)}" ${isBusy ? "disabled" : ""}>
                ${escapeHtml(state.removingAccountId === acc.id ? t("移除中...", "Removing...") : t("确认移除", "Confirm Remove"))}
              </button>
              <button class="btn btn-ghost btn-sm" id="btn-cancel-remove-account">${escapeHtml(t("取消", "Cancel"))}</button>
            `
            : `<button class="btn btn-outline-danger btn-sm" data-ask-remove-account="${escapeHtml(acc.id)}" ${isBusy ? "disabled" : ""}>
                ${escapeHtml(t("移除", "Remove"))}
              </button>`
        }
      </div>
    </div>
  `;
}

export function renderAccountDrawer(snap: Snapshot | null): string {
  if (!state.showAccountDrawer || !snap) return "";
  const items = snap.accounts?.items || [];

  const addPanelHtml = state.showAddAccountForm
    ? `
      <div class="account-add-panel">
        <div class="account-add-head">
          <span class="settings-group-title">${escapeHtml(t("添加新的 Google Colab 账号", "Add Google Colab Account"))}</span>
          <button id="btn-cancel-add-account" class="btn btn-ghost btn-sm">${escapeHtml(t("收起", "Collapse"))}</button>
        </div>
        <div class="tiny-label">
          ${t(
            "授权页会提示选择 Google 账号；在权限确认页请记得勾选<strong>「全选」</strong>。凭证按账号分槽安全保存在本机 macOS Keychain 中。",
            "Select your Google account on the OAuth page and check <strong>Select all</strong> on the permissions prompt. Credentials are stored per-account in macOS Keychain."
          )}
        </div>
        <div class="field-col">
          <label class="field-label" for="add-account-label-input">${escapeHtml(t("账号备注（可选）", "Account Label (Optional)"))}</label>
          <div class="auth-row">
            <input
              id="add-account-label-input"
              class="code-input"
              type="text"
              maxlength="32"
              placeholder="${escapeHtml(t("例如：工作号 / 学校号 / AI Ultra（不填则显示邮箱）", "e.g. Work / School / AI Ultra (defaults to email)"))}"
              value="${escapeHtml(state.addAccountLabelDraft)}"
              ${state.authBusy ? "disabled" : ""}
            />
            <button id="btn-add-begin-auth" class="btn ${state.authUrl ? "btn-secondary" : "btn-primary"} btn-sm" ${state.authBusy ? "disabled" : ""}>
              ${escapeHtml(
                state.authBusy && !state.authUrl
                  ? t("生成链接中...", "Generating...")
                  : state.authUrl
                  ? t("重新生成授权页", "Regenerate Link")
                  : t("1. 打开 Google 授权页", "1. Open Google OAuth Page")
              )}
            </button>
            ${
              state.authUrl
                ? `<button id="btn-add-reopen-auth" class="btn btn-ghost btn-sm">${escapeHtml(t("重新打开", "Reopen"))}</button>`
                : ""
            }
          </div>
        </div>
        ${
          state.authUrl
            ? `
          <div class="auth-url-box">
            <div class="tiny-label">${escapeHtml(t("若浏览器未自动打开，可复制下方链接：", "If your browser did not open automatically, copy the link below:"))}</div>
            <div class="auth-row">
              <input class="code-input url-readonly" type="text" readonly value="${escapeHtml(state.authUrl)}" />
              <button data-copy-auth-url="1" class="btn btn-secondary btn-sm">
                ${escapeHtml(state.copiedKey === "auth_url" ? t("已复制", "Copied") : t("复制", "Copy"))}
              </button>
            </div>
          </div>
          <div class="field-col">
            <label class="field-label" for="add-auth-code-input">${escapeHtml(t("2. 粘贴 Google 返回的授权码", "2. Paste the authorization code from Google"))}</label>
            <div class="auth-row">
              <input
                id="add-auth-code-input"
                class="code-input"
                type="text"
                placeholder="${escapeHtml(t("在此粘贴 4/0A... 开头的授权码", "Paste the 4/0A... code here"))}"
                value="${escapeHtml(state.addAccountCodeDraft)}"
                autocomplete="off"
                ${state.authBusy ? "disabled" : ""}
              />
              <button id="btn-add-complete-auth" class="btn btn-primary btn-sm" ${state.authBusy ? "disabled" : ""}>
                ${escapeHtml(state.authBusy ? t("验证中...", "Verifying...") : t("完成添加并切换", "Add & Switch"))}
              </button>
            </div>
          </div>
        `
            : ""
        }
        ${state.authError ? `<div class="inline-error">${escapeHtml(state.authError)}</div>` : ""}
      </div>
    `
    : "";

  const driveAuth = snap.drive_auth;
  const driveAccounts = driveAuth?.accounts || [];
  const defaultDriveAcct = driveAuth?.default_drive_account || "";
  const defaultDriveRo = Boolean(driveAuth?.default_drive_readonly);

  const driveAuthFormHtml = state.showDriveAuthForm
    ? `
      <div class="account-add-panel">
        <div class="account-add-head">
          <span class="settings-group-title">${escapeHtml(t("一次性零浏览器 Google Drive 授权", "One-Time Zero-Browser DriveFS Auth"))}</span>
          <button id="btn-cancel-drive-auth" class="btn btn-ghost btn-sm">${escapeHtml(t("收起", "Collapse"))}</button>
        </div>
        <div class="tiny-label">
          ${t(
            "Refresh Token <strong>仅加密存在本机 macOS Keychain</strong>，永不上传至云端 VM；后续每次新开机将经 Reverse SSH 秒挂 Drive，支持原生只读（RO）与跨账号挂载大容量云盘。",
            "Refresh tokens stay <strong>strictly in macOS Keychain</strong> and are never uploaded to Colab VMs. Future mounts attach via Reverse SSH in seconds with native read-only and cross-account Drive support."
          )}
        </div>
        <div class="field-col">
          <label class="field-label" for="drive-auth-label-input">${escapeHtml(t("存储盘备注（可选）", "Drive Account Label (Optional)"))}</label>
          <div class="auth-row">
            <input
              id="drive-auth-label-input"
              class="code-input"
              type="text"
              maxlength="32"
              placeholder="${escapeHtml(t("例如：20TB 存储盘 / 数据集主盘", "e.g. 20TB Storage / Dataset Drive"))}"
              value="${escapeHtml(state.driveAuthLabelDraft)}"
              ${state.driveAuthBusy ? "disabled" : ""}
            />
            <button id="btn-drive-begin-auth" class="btn ${state.driveAuthUrl ? "btn-secondary" : "btn-primary"} btn-sm" ${state.driveAuthBusy ? "disabled" : ""}>
              ${escapeHtml(
                state.driveAuthBusy && !state.driveAuthUrl
                  ? t("生成链接中...", "Generating...")
                  : state.driveAuthUrl
                  ? t("重新生成链接", "Regenerate")
                  : t("1. 打开 Drive 授权页", "1. Open Drive Consent")
              )}
            </button>
            ${
              state.driveAuthUrl
                ? `<button id="btn-drive-reopen-auth" class="btn btn-ghost btn-sm">${escapeHtml(t("重新打开", "Reopen"))}</button>`
                : ""
            }
          </div>
        </div>
        ${
          state.driveAuthUrl
            ? `
          <div class="auth-url-box">
            <div class="tiny-label">${escapeHtml(t("若未自动打开浏览器，请复制下方链接：", "Copy link if browser did not open:"))}</div>
            <div class="auth-row">
              <input class="code-input url-readonly" type="text" readonly value="${escapeHtml(state.driveAuthUrl)}" />
              <button data-copy-drive-auth-url="1" class="btn btn-secondary btn-sm">
                ${escapeHtml(state.copiedKey === "drive_auth_url" ? t("已复制", "Copied") : t("复制", "Copy"))}
              </button>
            </div>
          </div>
          <div class="field-col">
            <label class="field-label" for="drive-auth-code-input">${escapeHtml(t("2. 粘贴 Google 返回的授权码", "2. Paste authorization code"))}</label>
            <div class="auth-row">
              <input
                id="drive-auth-code-input"
                class="code-input"
                type="text"
                placeholder="${escapeHtml(t("在此粘贴 4/0A... 开头的授权码", "Paste 4/0A... code here"))}"
                value="${escapeHtml(state.driveAuthCodeDraft)}"
                autocomplete="off"
                ${state.driveAuthBusy ? "disabled" : ""}
              />
              <button id="btn-drive-complete-auth" class="btn btn-primary btn-sm" ${state.driveAuthBusy ? "disabled" : ""}>
                ${escapeHtml(state.driveAuthBusy ? t("保存中...", "Saving...") : t("存入 Keychain", "Save to Keychain"))}
              </button>
            </div>
          </div>
        `
            : ""
        }
        ${state.driveAuthError ? `<div class="inline-error">${escapeHtml(state.driveAuthError)}</div>` : ""}
      </div>
    `
    : "";

  const driveSectionHtml = `
    <div class="settings-group" style="margin-top:12px;padding-top:12px;border-top:1px solid var(--border-subtle,rgba(0,0,0,0.08));">
      <div class="card-head">
        <div class="item-top">
          ${ICONS.drive}
          <span class="settings-group-title">${escapeHtml(t("零浏览器 Google Drive 授权与共享盘", "Zero-Browser DriveFS & Shared Drive"))}</span>
          <span class="tag ${driveAuth?.ready ? "tag-ok" : ""}">${escapeHtml(
            driveAuth?.ready
              ? t("已就绪（免浏览器秒挂）", "Ready (Zero-Browser)")
              : t("未授权（当前走官方弹窗）", "Not Configured")
          )}</span>
        </div>
        ${
          !state.showDriveAuthForm
            ? `<button id="btn-open-drive-auth" class="btn btn-secondary btn-sm">${ICONS.plus}<span>${escapeHtml(t("授权 Drive 账号", "Authorize Drive"))}</span></button>`
            : ""
        }
      </div>

      ${
        driveAccounts.length > 0
          ? `
        <div class="account-list" style="margin-bottom:8px;">
          ${driveAccounts
            .map(
              (da) => `
            <div class="account-row">
              <div class="account-row-main">
                <div class="account-row-title">
                  <span class="account-name">${escapeHtml(da.label ? `${da.label} (${da.email})` : da.email)}</span>
                  <span class="tag ${da.has_credentials ? "tag-ok" : ""}">${escapeHtml(da.has_credentials ? "Keychain" : t("凭据缺失", "Missing"))}</span>
                </div>
              </div>
              <div class="account-row-actions">
                <button class="btn btn-outline-danger btn-xs" data-remove-drive-account="${escapeHtml(da.id)}" ${state.driveAuthBusy ? "disabled" : ""}>${escapeHtml(t("移除", "Remove"))}</button>
              </div>
            </div>
          `
            )
            .join("")}
        </div>
        <div class="settings-grid settings-grid-2" style="align-items:center;">
          <div class="field-col">
            <label class="field-label" for="drive-default-account-select">${escapeHtml(t("当前算力账号默认挂载盘（支持跨账号）", "Default Shared Drive for Active Compute Account"))}</label>
            <select id="drive-default-account-select" class="select-input" ${state.driveDefaultsBusy ? "disabled" : ""}>
              <option value="" ${!defaultDriveAcct ? "selected" : ""}>${escapeHtml(t("自动匹配当前算力账号", "Auto-match active compute account"))}</option>
              ${driveAccounts
                .map(
                  (da) =>
                    `<option value="${escapeHtml(da.id)}" ${defaultDriveAcct === da.id ? "selected" : ""}>${escapeHtml(da.label ? `${da.label} (${da.email})` : da.email)}</option>`
                )
                .join("")}
            </select>
          </div>
          <label class="checkbox-label" style="margin-top:18px;">
            <input id="drive-default-readonly-check" type="checkbox" ${defaultDriveRo ? "checked" : ""} ${state.driveDefaultsBusy ? "disabled" : ""} />
            <span>${escapeHtml(t("默认只读挂载（FUSE 只读保护，防误删数据）", "Default read-only mount (FUSE RO guard)"))}</span>
          </label>
        </div>
      `
          : `<div class="tiny-label">${escapeHtml(
              t(
                "完成一次授权后，新开实例即可免浏览器秒挂 Google Drive，并支持只读挂载（防 Agent 误删）与跨账号共享大容量云盘。",
                "Authorize once to mount Google Drive on any VM without browser popups, with native read-only protection and cross-account shared Drive support."
              )
            )}</div>`
      }

      ${driveAuthFormHtml}
      ${renderBlankNotebookCleanupPanel(snap, "accounts")}
    </div>
  `;

  return `
    <section class="card account-drawer">
      <div class="card-head">
        <div class="item-top">
          ${ICONS.user}
          <span class="card-title">${escapeHtml(t("Google Colab 账号管理", "Google Colab Accounts"))}</span>
          <span class="tag">${escapeHtml(t(`${items.length} 个已连接`, `${items.length} connected`))}</span>
        </div>
        <div class="controls">
          ${
            !state.showAddAccountForm
              ? `<button id="btn-open-add-account" class="btn btn-primary btn-sm">${ICONS.plus}<span>${escapeHtml(t("添加账号", "Add Account"))}</span></button>`
              : ""
          }
          <button id="btn-close-account-drawer" class="btn btn-ghost btn-sm">${escapeHtml(t("收起", "Close"))}</button>
        </div>
      </div>

      ${
        items.length > 0
          ? `<div class="account-list">${items.map(renderAccountRow).join("")}</div>`
          : `<div class="tiny-label">${escapeHtml(t("当前尚未连接 Google 账号。", "No Google account connected yet."))}</div>`
      }

      ${addPanelHtml}
      ${driveSectionHtml}
    </section>
  `;
}
