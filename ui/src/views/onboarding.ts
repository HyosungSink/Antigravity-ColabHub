import { ICONS } from "../constants.js";
import { t } from "../i18n.js";
import { escapeHtml, state } from "../store.js";
import type { Snapshot } from "../types.js";

export function renderOnboarding(snap?: Snapshot | null): string {
  const cloudErr = snap?.cloud?.error || null;
  const hasOtherAccounts = (snap?.accounts?.count ?? 0) > 1;
  return `
    <section class="card onboarding-card">
      <div class="onboarding-hero">
        <div class="onboarding-icon">${ICONS.logo}</div>
        <div>
          <div class="card-title">${escapeHtml(t("欢迎使用 Antigravity-ColabHub", "Welcome to Antigravity-ColabHub"))}</div>
          <p class="muted small">
            ${t(
              "复用官方 <code>google-colab-cli</code> OAuth（无需自建 GCP 项目），凭据加密存入 macOS Keychain。连接后即可使用实时显存/机房监控、直连控制台、Drive 挂载、4 分钟后台保活、排队抢卡与免 TUN 代理。",
              "Reuses official <code>google-colab-cli</code> OAuth (no manual GCP project setup required) with credentials stored encrypted in macOS Keychain. Unlock live VRAM/region telemetry, direct console, Drive mounting, 4-min background keep-alive, GPU sniper, and no-TUN proxy."
            )}
          </p>
        </div>
      </div>

      <div class="feature-grid">
        <div class="feature-chip"><strong>${escapeHtml(t("直连工作台 + Drive", "Direct Console + Drive"))}</strong><span>${escapeHtml(t("流式控制台、文件浏览器、Notebook 与官方挂盘", "Streaming console, file browser, notebooks & Drive mount"))}</span></div>
        <div class="feature-chip"><strong>${escapeHtml(t("4m 保活 + 排队抢卡", "4m Keep-Alive + Sniper"))}</strong><span>${escapeHtml(t("关窗不掉线、15–300s 排队与 429 自动退避", "Anti-disconnect heartbeat, 15–300s queue & 429 backoff"))}</span></div>
        <div class="feature-chip"><strong>${escapeHtml(t("免 TUN 代理 + Keychain", "No-TUN Proxy + Keychain"))}</strong><span>${escapeHtml(t("纯标准库代理隧道、Powertools 智能退让与热更新", "Stdlib proxy relay, Powertools backoff & hot updates"))}</span></div>
      </div>

      <div class="auth-steps">
        <div class="auth-row">
          <button id="btn-begin-auth" class="btn btn-primary" ${state.authBusy ? "disabled" : ""}>
            ${escapeHtml(
              state.authBusy && !state.authUrl
                ? t("正在生成授权链接...", "Generating auth link...")
                : t("1. 打开 Google 授权页", "1. Open Google OAuth Page")
            )}
          </button>
          ${
            state.authUrl
              ? `<button id="btn-reopen-auth" class="btn btn-ghost">${escapeHtml(t("重新打开", "Reopen"))}</button>`
              : ""
          }
        </div>
        ${
          state.authUrl
            ? `
          <div class="auth-url-box">
            <div class="tiny-label">${escapeHtml(t("若浏览器未自动打开，可复制下方链接：", "If your browser did not open automatically, copy the link below:"))}</div>
            <div class="auth-row">
              <input class="code-input url-readonly" type="text" readonly value="${escapeHtml(state.authUrl)}" id="auth-url-input" />
              <button data-copy-auth-url="1" class="btn btn-secondary btn-sm">
                ${escapeHtml(state.copiedKey === "auth_url" ? t("已复制", "Copied") : t("复制", "Copy"))}
              </button>
            </div>
          </div>
          <div class="auth-row">
            <input
              id="auth-code-input"
              class="code-input"
              type="text"
              placeholder="${escapeHtml(t("2. 粘贴 Google 页面返回的授权码", "2. Paste the authorization code from Google"))}"
              value="${escapeHtml(state.authCodeDraft)}"
              autocomplete="off"
            />
            <button id="btn-complete-auth" class="btn btn-accent" ${state.authBusy ? "disabled" : ""}>
              ${escapeHtml(state.authBusy ? t("验证中...", "Verifying...") : t("完成授权", "Complete Sign-In"))}
            </button>
          </div>
        `
            : ""
        }
        ${
          cloudErr
            ? `<div class="inline-error">${escapeHtml(cloudErr)}${
                hasOtherAccounts
                  ? escapeHtml(t("（可在右上角账号切换器切到其他正常账号）", " (Switch to another connected account in the top-right switcher)"))
                  : ""
              }</div>`
            : ""
        }
        ${state.authError ? `<div class="inline-error">${escapeHtml(state.authError)}</div>` : ""}
      </div>
      <div class="tiny-label">${t(
        "在 Google 权限确认页请勾选<strong>「全选」</strong>。凭证加密保存在本机 macOS Keychain 中，不会上传到第三方服务器。",
        "Please check <strong>Select all</strong> on the Google consent screen. Credentials are stored locally in macOS Keychain and never sent to third-party servers."
      )}</div>
    </section>
  `;
}
