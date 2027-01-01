import { ICONS } from "../constants.js";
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
          <div class="card-title">欢迎使用 Antigravity-ColabHub</div>
          <p class="muted small">
            复用官方 <code>google-colab-cli</code> OAuth（无需自建 GCP 项目），凭据加密存入 macOS Keychain / 系统凭据库。连接后即可使用实时显存/机房监控、直连控制台、Drive 挂载、4 分钟后台保活、排队抢卡与免 TUN 代理。
          </p>
        </div>
      </div>

      <div class="feature-grid">
        <div class="feature-chip"><strong>直连工作台 + Drive</strong><span>流式控制台、文件浏览器、Notebook 与官方挂盘</span></div>
        <div class="feature-chip"><strong>4m 保活 + 排队抢卡</strong><span>关窗不掉线、15–300s 排队与 429 自动退避</span></div>
        <div class="feature-chip"><strong>免 TUN 代理 + Keychain</strong><span>纯标准库代理隧道、Powertools 智能退让与热更新</span></div>
      </div>

      <div class="auth-steps">
        <div class="auth-row">
          <button id="btn-begin-auth" class="btn btn-primary" ${state.authBusy ? "disabled" : ""}>
            ${state.authBusy && !state.authUrl ? "正在生成授权链接..." : "1. 打开 Google 授权页"}
          </button>
          ${
            state.authUrl
              ? `<button id="btn-reopen-auth" class="btn btn-ghost">重新打开</button>`
              : ""
          }
        </div>
        ${
          state.authUrl
            ? `
          <div class="auth-url-box">
            <div class="tiny-label">若浏览器未自动打开，可复制下方链接：</div>
            <div class="auth-row">
              <input class="code-input url-readonly" type="text" readonly value="${escapeHtml(state.authUrl)}" id="auth-url-input" />
              <button data-copy-auth-url="1" class="btn btn-secondary btn-sm">
                ${state.copiedKey === "auth_url" ? "已复制" : "复制"}
              </button>
            </div>
          </div>
          <div class="auth-row">
            <input
              id="auth-code-input"
              class="code-input"
              type="text"
              placeholder="2. 粘贴 Google 页面返回的授权码"
              value="${escapeHtml(state.authCodeDraft)}"
              autocomplete="off"
            />
            <button id="btn-complete-auth" class="btn btn-accent" ${state.authBusy ? "disabled" : ""}>
              ${state.authBusy ? "验证中..." : "完成授权"}
            </button>
          </div>
        `
            : ""
        }
        ${cloudErr ? `<div class="inline-error">${escapeHtml(cloudErr)}${hasOtherAccounts ? "（可在右上角账号切换器切到其他正常账号）" : ""}</div>` : ""}
        ${state.authError ? `<div class="inline-error">${escapeHtml(state.authError)}</div>` : ""}
      </div>
      <div class="tiny-label">在 Google 权限确认页请勾选<strong>「全选」</strong>。凭证通过系统凭据管理器安全存储在本地，不会上传到第三方服务器。</div>
    </section>
  `;
}
