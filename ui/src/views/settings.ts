import { ICONS } from "../constants.js";
import { t } from "../i18n.js";
import {
  buildHardwareOptions,
  escapeHtml,
  formatLocalTime,
  getUpdateCommand,
  state,
} from "../store.js";
import type { Snapshot } from "../types.js";

export function renderSettingsPanel(snap: Snapshot): string {
  const hwOpts = buildHardwareOptions(snap);
  const upd = snap.update;
  const proxy = snap.proxy;
  const ka = snap.keepalive;
  const daemon = snap.daemon;
  const secrets = snap.secrets;

  const dayOpts = [
    `<option value="0" ${state.settingsBillingDayDraft === 0 ? "selected" : ""}>自动检测（下次到账记录）</option>`,
    ...Array.from({ length: 31 }, (_, i) => i + 1).map(
      (d) =>
        `<option value="${d}" ${state.settingsBillingDayDraft === d ? "selected" : ""}>每月 ${d} 日</option>`
    ),
  ].join("");

  const pollOptions = [
    { val: 15, label: "每 15 秒" },
    { val: 30, label: "每 30 秒" },
    { val: 60, label: "每 60 秒" },
    { val: 0, label: "关闭（仅手动）" },
  ];

  const updateStatusHtml = upd?.has_update
    ? `<span class="pill pill-warn">有新版本 v${escapeHtml(upd.latest_version)}</span>`
    : upd?.latest_version
    ? `<span class="pill pill-ok">已是最新</span>`
    : `<span class="tiny-label">尚未检查</span>`;

  const proxyMode = proxy?.effective_mode || "direct";
  const tunDetected = Boolean(proxy?.tun_detected && proxy?.tun_interface);
  const proxyBadgeClass =
    proxyMode === "powertools" ||
    proxyMode === "env" ||
    proxyMode === "self" ||
    proxyMode === "system" ||
    proxyMode === "auto_local" ||
    (proxyMode === "direct" && tunDetected)
      ? "pill-ok"
      : "pill-muted";
  const proxyBadgeText =
    proxyMode === "powertools"
      ? "Powertools"
      : proxyMode === "env"
      ? "外部环境"
      : proxyMode === "self"
      ? "独立免 TUN"
      : proxyMode === "system"
      ? "系统代理"
      : proxyMode === "auto_local"
      ? "自动免 TUN"
      : tunDetected
      ? `系统 TUN (${proxy?.tun_interface})`
      : "应用层直连";

  let proxyExplainHtml = "";
  if (proxy?.backed_off) {
    proxyExplainHtml = `<div class="tiny-label">检测到外部免 TUN（${escapeHtml(
      proxy.backoff_source === "powertools" ? "Agy Powertools" : "进程环境变量"
    )}），ColabHub 已自动退让并直接复用该代理，避免冲突。</div>`;
  } else if (proxyMode === "auto_local") {
    proxyExplainHtml = `<div class="tiny-label">说明：未检测到系统 TUN 和系统代理，ColabHub 已自动发现本机可用的 Clash / 代理端口并<strong>临时免 TUN 接入</strong>（不写死配置）。如日后关闭代理软件会自动失效并回退直连；如需强制直连可取消勾选下方「自动发现」。</div>`;
  } else if (proxyMode === "direct" && tunDetected) {
    const gwPart = proxy?.tun_gateway ? ` / ${escapeHtml(proxy.tun_gateway)}` : "";
    proxyExplainHtml = `<div class="tiny-label">说明：当前为<strong>应用层直连</strong>（不额外再套一层代理），请求进入系统内核后会由 <code>${escapeHtml(
      proxy?.tun_interface || "utun"
    )}${gwPart}</code> 虚拟网卡自动接管走 Clash / VPN，<strong>无需再配置代理端口</strong>。若日后关闭 TUN 模式，ColabHub 会自动发现本机 Clash 端口免 TUN 接入。</div>`;
  } else if (proxyMode === "direct") {
    proxyExplainHtml = `<div class="tiny-label">说明：当前无 TUN、无系统代理，且未发现可用本地代理端口${
      proxy?.proxy_auto_discover === false ? "（已关闭自动发现，处于强制直连）" : ""
    }。若本机运行着非默认端口的代理，可勾选下方独立代理手动填入地址。</div>`;
  } else if (proxyMode === "system") {
    proxyExplainHtml = `<div class="tiny-label">已自动跟随操作系统代理，无需手动配置；如本地代理关闭，将自动回退直连。</div>`;
  } else if (proxyMode === "self" && tunDetected) {
    proxyExplainHtml = `<div class="tiny-label">提示：检测到本机同时开启了 TUN 虚拟网卡（<code>${escapeHtml(
      proxy?.tun_interface || "utun"
    )}</code>）。当前 ColabHub 流量优先走下方独立端口；如已全局 TUN 代理，取消勾选独立代理即可避免多绕一层。</div>`;
  }

  const detectedCandidatesHtml =
    state.proxyCandidates.length > 0
      ? `
        <div class="proxy-cands">
          <div class="tiny-label">探测到的可用本地代理（点击一键填入）：</div>
          <div class="proxy-cand-row">
            ${state.proxyCandidates
              .map(
                (c) => `
              <button
                type="button"
                class="preset-chip proxy-cand-chip ${c.verified ? "cand-verified" : ""}"
                data-pick-proxy="${escapeHtml(c.url)}"
                title="来源: ${escapeHtml(c.source)}${c.needs_auth ? " · 需要认证" : ""}"
              >
                ${escapeHtml(c.url)} · ${c.verified ? `${c.latency_ms}ms` : "需认证"}
              </button>`
              )
              .join("")}
          </div>
        </div>
      `
      : "";

  return `
    <section class="card settings-card">
      <div class="card-head">
        <div class="item-top">
          ${ICONS.gear}
          <span class="card-title">${escapeHtml(t("ColabHub 设置", "ColabHub Settings"))}</span>
        </div>
        <button id="btn-close-settings" class="btn btn-ghost btn-sm">${escapeHtml(t("返回面板", "Back"))}</button>
      </div>

      <div class="settings-group public-api-card">
        <div class="card-head">
          <div class="item-top">
            <span class="settings-group-title">${escapeHtml(t("官方 Colab Public API (v1beta/runtimes) · 免 gcloud 免费配额项目", "Colab Public API (v1beta/runtimes) · Zero-gcloud Quota Project"))}</span>
            <span class="pill ${snap.public_api?.ready ? "pill-ok" : "pill-muted"}">
              ${snap.public_api?.ready ? escapeHtml(t("已就绪", "Ready")) : escapeHtml(t("未初始化", "Not Initialized"))}
            </span>
          </div>
          <div class="controls">
            <button id="btn-pubapi-init" type="button" class="btn btn-primary btn-sm" ${state.publicApiBusy ? "disabled" : ""}>
              ${state.publicApiBusy ? t("初始化中...", "Initializing...") : t("自动初始化配额项目", "Auto-Init Quota Project")}
            </button>
            <button id="btn-pubapi-specs" type="button" class="btn btn-secondary btn-sm" ${state.publicApiBusy || !snap.public_api?.ready ? "disabled" : ""}>
              ${escapeHtml(t("规格预检", "Check Specs"))}
            </button>
          </div>
        </div>
        <div class="settings-grid">
          <div class="field-col">
            <label class="field-label" for="set-api-backend">${escapeHtml(t("无浏览器 API 分配引擎", "Headless API Engine"))}</label>
            <select id="set-api-backend" class="select-input" ${state.savingSettings ? "disabled" : ""}>
              <option value="auto" ${state.settingsApiBackendDraft === "auto" ? "selected" : ""}>${escapeHtml(t("自动（已初始化优先走 v1beta，否则兼容旧通道）", "Auto (prefer v1beta when initialized)")) }</option>
              <option value="public" ${state.settingsApiBackendDraft === "public" ? "selected" : ""}>${escapeHtml(t("强制官方 Public API (v1beta/runtimes)", "Force Official Public API (v1beta)")) }</option>
              <option value="tunnel" ${state.settingsApiBackendDraft === "tunnel" ? "selected" : ""}>${escapeHtml(t("兼容旧通道 (/tun/m/assign)", "Legacy Tunnel (/tun/m/assign)")) }</option>
            </select>
          </div>
          <div class="field-col">
            <span class="field-label">${escapeHtml(t("当前账号免费配额项目 (x-goog-user-project)", "Quota Project (x-goog-user-project)"))}</span>
            <div class="tiny-label" style="padding-top:6px">
              <code>${escapeHtml(snap.public_api?.quota_project_id || t("尚未初始化（无需绑卡）", "Not initialized (free, no billing)"))}</code>
              ${snap.public_api?.eligible_specs_count ? ` · ${t(`预检可用规格 ${snap.public_api.eligible_specs_count} 项`, `${snap.public_api.eligible_specs_count} eligible specs`)}` : ""}
            </div>
          </div>
        </div>
        ${
          state.publicApiTosUrl
            ? `<div class="inline-error">
                ${escapeHtml(t("该账号尚未同意免费 GCP 服务条款（无需绑卡），请先打开 Google Cloud Console 点一次同意，然后重试初始化。", "Accept the free GCP Terms of Service once (no credit card required), then retry."))}
                <button id="btn-open-gcp-tos" type="button" class="btn btn-secondary btn-sm" style="margin-left:8px">${escapeHtml(t("打开免费 GCP 条款页", "Open GCP ToS"))}</button>
              </div>`
            : `<div class="tiny-label">${escapeHtml(t("官方 v1beta 采用异步 :wait 长轮询，告别旧接口 30s 503 假失败，仅消耗个人 Colab CU，不产生 GCP 费用。", "Official v1beta uses async :wait long-polling (no 30s 503 timeouts) and bills only personal Colab CU."))}</div>`
        }
      </div>

      <div class="settings-group">
        <div class="card-head">
          <div class="item-top">
            <span class="settings-group-title">4 分钟跨账号后台静默保活</span>
            <span class="pill ${ka?.enabled ? "pill-ok" : "pill-muted"}">${ka?.enabled ? "守护中" : "已关闭"}</span>
          </div>
          <button id="btn-settings-ping-keepalive" class="btn btn-secondary btn-sm" ${state.keepAliveBusy ? "disabled" : ""}>
            ${state.keepAliveBusy ? "保活中..." : "立即保活全部账号"}
          </button>
        </div>
        <label class="checkbox-label">
          <input id="set-keepalive-check" type="checkbox" ${state.settingsKeepAliveDraft ? "checked" : ""} ${state.savingSettings ? "disabled" : ""} />
          <span>开启 4 分钟独立后台保活（关窗仍生效：idle 发静默 <code>_agy_keepalive = 1</code> 重置 90m 倒计时，busy 仅发 <code>kernel_info</code> 不干扰训练）</span>
        </label>
        <div class="tiny-label">
          累计巡检 ${ka?.runs ?? 0} 次 · 最近成功：${ka?.last_ok_at ? escapeHtml(formatLocalTime(ka.last_ok_at)) : "尚未执行"}
          ${ka?.last_error ? ` · 最近告警：${escapeHtml(ka.last_error)}` : ""}
        </div>
        <div class="p0-strip">
          <div class="p0-strip-row">
            <span class="tiny-label">
              <strong>脱离 IDE 独立守护进程：</strong>
              ${
                daemon?.running
                  ? `运行中（PID ${daemon.pid} · 已巡检 ${daemon.sweeps} 次 · 0 实例自动退出）`
                  : "未启动（开启后关闭 Antigravity 仍持续保活与成本熔断）"
              }
              ${daemon?.supervised_mcp ? " · <strong>已启用零重启 MCP 热重载</strong>" : ""}
            </span>
            <div class="controls">
              ${
                daemon?.running
                  ? `<button id="btn-daemon-stop" type="button" class="btn btn-ghost btn-sm" ${state.daemonBusy ? "disabled" : ""}>停止守护</button>`
                  : `<button id="btn-daemon-start" type="button" class="btn btn-secondary btn-sm" ${state.daemonBusy ? "disabled" : ""}>${state.daemonBusy ? "启动中..." : "启动独立守护"}</button>`
              }
              <button id="btn-supervisor-reload" type="button" class="btn btn-ghost btn-sm" ${state.daemonBusy ? "disabled" : ""} title="通过 Stdio Supervisor ~150ms 无感热重载服务端代码，无需重启 Antigravity">零重启重载</button>
            </div>
          </div>
        </div>
      </div>

      <div class="settings-group">
        <div class="card-head">
          <div class="item-top">
            <span class="settings-group-title">零泄漏密钥保险库（Keychain · 对 AI 隐藏）</span>
            <span class="pill ${(secrets?.enabled_count || 0) > 0 ? "pill-ok" : "pill-muted"}">
              ${secrets?.enabled_count || 0}/${secrets?.count || 0} 启用
            </span>
          </div>
        </div>
        <div class="tiny-label">密钥明文仅加密存于 macOS 钥匙串，对 AI Agent 完全不可见；建机和启动后台任务时静默注入云端内存（不写远端磁盘），并对全部终端输出与日志自动脱敏。</div>
        <div class="settings-grid settings-grid-3">
          <div class="field-col">
            <label class="field-label" for="secret-name-input">环境变量名</label>
            <input id="secret-name-input" class="code-input" type="text" placeholder="如 WANDB_API_KEY" value="${escapeHtml(state.secretNameDraft)}" ${state.secretsBusy ? "disabled" : ""} />
          </div>
          <div class="field-col">
            <label class="field-label" for="secret-value-input">密钥明文（不回显）</label>
            <input id="secret-value-input" class="code-input" type="password" placeholder="粘贴 Token / API Key" value="${escapeHtml(state.secretValueDraft)}" ${state.secretsBusy ? "disabled" : ""} />
          </div>
          <div class="field-col">
            <label class="field-label" for="secret-note-input">备注（可选）</label>
            <div class="auth-row">
              <input id="secret-note-input" class="code-input" type="text" placeholder="如 WandB" value="${escapeHtml(state.secretNoteDraft)}" ${state.secretsBusy ? "disabled" : ""} />
              <button id="btn-secret-add" type="button" class="btn btn-primary btn-sm" ${state.secretsBusy ? "disabled" : ""}>${state.secretsBusy ? "存入中..." : "存入"}</button>
            </div>
          </div>
        </div>
        ${
          secrets && secrets.items.length > 0
            ? `<div class="secrets-list">
                ${secrets.items
                  .map(
                    (it) => `
                  <div class="secret-row">
                    <div class="item-top">
                      <code>${escapeHtml(it.name)}</code>
                      <span class="tag">${escapeHtml(it.masked)}</span>
                      ${it.note ? `<span class="tiny-label">${escapeHtml(it.note)}</span>` : ""}
                    </div>
                    <div class="controls">
                      <button type="button" class="btn btn-ghost btn-sm" data-secret-toggle="${escapeHtml(it.name)}" data-secret-next="${it.enabled ? "0" : "1"}" ${state.secretsBusy ? "disabled" : ""}>${it.enabled ? "已启用" : "已暂停"}</button>
                      <button type="button" class="btn btn-ghost btn-sm" data-secret-delete="${escapeHtml(it.name)}" ${state.secretsBusy ? "disabled" : ""}>删除</button>
                    </div>
                  </div>
                `
                  )
                  .join("")}
              </div>`
            : `<div class="tiny-label">当前尚未存入密钥。</div>`
        }
      </div>

      <div class="settings-group">
        <div class="card-head">
          <div class="item-top">
            <span class="settings-group-title">代理路由（支持 Clash TUN / 系统代理 / 免 TUN 直连端口）</span>
            <span class="pill ${proxyBadgeClass}">${escapeHtml(proxyBadgeText)}</span>
          </div>
          <div class="controls">
            <button id="btn-proxy-detect" class="btn btn-secondary btn-sm" ${state.proxyDetecting ? "disabled" : ""}>
              ${state.proxyDetecting ? "扫描中..." : "自动检测"}
            </button>
            <button id="btn-proxy-test" class="btn btn-secondary btn-sm" ${state.proxyTesting ? "disabled" : ""}>
              ${state.proxyTesting ? "测试中..." : "测试连通"}
            </button>
          </div>
        </div>

        <div class="proxy-status-line">
          <span>当前路由：<strong>${escapeHtml(proxy?.mode_label || "应用层直连")}</strong>${proxy?.effective_display_url ? ` (<code>${escapeHtml(proxy.effective_display_url)}</code>)` : ""}</span>
        </div>

        ${proxyExplainHtml}

        <label class="checkbox-label">
          <input id="set-proxy-auto-discover" type="checkbox" ${state.proxyAutoDiscoverDraft ? "checked" : ""} ${state.proxySaving ? "disabled" : ""} />
          <span>无 TUN 且无系统代理时，自动发现本机 Clash / 代理端口并临时启用免 TUN（端口关闭自动回退直连；取消勾选即强制直连）</span>
        </label>

        <label class="checkbox-label">
          <input id="set-proxy-enabled" type="checkbox" ${state.proxyEnabledDraft ? "checked" : ""} ${state.proxySaving ? "disabled" : ""} />
          <span>固定指定独立代理端口（覆盖自动发现；支持 HTTP / HTTPS / SOCKS5 / WebSocket，保存即生效）</span>
        </label>

        <div class="settings-grid">
          <div class="field-col">
            <label class="field-label" for="set-proxy-url">代理地址</label>
            <input
              id="set-proxy-url"
              class="code-input"
              type="text"
              placeholder="如 http://127.0.0.1:7897 或 socks5://127.0.0.1:7890"
              value="${escapeHtml(state.proxyUrlDraft)}"
              ${state.proxySaving ? "disabled" : ""}
            />
          </div>
          <div class="field-col">
            <label class="field-label" for="set-proxy-bypass">绕过规则 (NO_PROXY)</label>
            <input
              id="set-proxy-bypass"
              class="code-input"
              type="text"
              placeholder="localhost,127.0.0.1,::1"
              value="${escapeHtml(state.proxyBypassDraft)}"
              ${state.proxySaving ? "disabled" : ""}
            />
          </div>
        </div>

        <div class="field-col">
          <label class="field-label" for="set-proxy-fallbacks">备用代理故障转移池（逗号分隔，主节点异常时自动熔断 60s 并无缝切换）</label>
          <input
            id="set-proxy-fallbacks"
            class="code-input"
            type="text"
            placeholder="可选，如 socks5://127.0.0.1:7898, http://127.0.0.1:10809"
            value="${escapeHtml(state.proxyFallbackDraft)}"
            ${state.proxySaving ? "disabled" : ""}
          />
          ${
            proxy?.unhealthy_proxies && proxy.unhealthy_proxies.length > 0
              ? `<div class="tiny-label tone-warn">当前冷却中的异常代理节点：${proxy.unhealthy_proxies
                  .map((u) => `${escapeHtml(u.display_url)} (${u.cooldown_remaining_sec}s)`)
                  .join(" · ")}</div>`
              : ""
          }
        </div>

        ${detectedCandidatesHtml}
        ${
          state.proxyTestMessage
            ? `<div class="tiny-label ${state.proxyTestOk ? "tone-ok" : "tone-danger"}">${escapeHtml(state.proxyTestMessage)}</div>`
            : ""
        }

        <div class="create-row">
          <span class="tiny-label">支持扫描 macOS 系统代理及 7897 / 7890 / 10808 / 10809 / 1080 / 20171 端口</span>
          <button id="btn-proxy-save" class="btn btn-primary btn-sm" ${state.proxySaving ? "disabled" : ""}>
            ${state.proxySaving ? "应用中..." : "保存代理（即时生效）"}
          </button>
        </div>
      </div>

      <div class="settings-group">
        <div class="settings-group-title">刷新与默认机型</div>
        <div class="settings-grid">
          <div class="field-col">
            <label class="field-label" for="set-poll-select">自动刷新间隔</label>
            <select id="set-poll-select" class="select-input" ${state.savingSettings ? "disabled" : ""}>
              ${pollOptions
                .map(
                  (p) =>
                    `<option value="${p.val}" ${state.settingsPollDraft === p.val ? "selected" : ""}>${escapeHtml(p.label)}</option>`
                )
                .join("")}
            </select>
          </div>
          <div class="field-col">
            <label class="field-label" for="set-hw-select">默认新建机型</label>
            <select id="set-hw-select" class="select-input" ${state.savingSettings ? "disabled" : ""}>
              ${hwOpts
                .map(
                  (o) =>
                    `<option value="${escapeHtml(o.value)}" ${state.settingsDefaultHwDraft === o.value ? "selected" : ""}>${escapeHtml(o.label)}</option>`
                )
                .join("")}
            </select>
          </div>
        </div>
      </div>

      <div class="settings-group">
        <div class="settings-group-title">
          计算单元发放周期（当前账号${
            snap.cloud.email
              ? `：${escapeHtml(snap.cloud.account_label ? `${snap.cloud.account_label} · ${snap.cloud.email}` : snap.cloud.email)}`
              : ""
          } · 自然月同号 · 90 天 FIFO 滚动过期）
        </div>
        <div class="settings-grid">
          <div class="field-col">
            <label class="field-label" for="set-billing-day">每月发放日</label>
            <select id="set-billing-day" class="select-input" ${state.savingSettings ? "disabled" : ""}>
              ${dayOpts}
            </select>
          </div>
          <div class="field-col">
            <label class="field-label" for="set-monthly-grant">每月发放额度 (CU)</label>
            <div class="input-with-presets">
              <input
                id="set-monthly-grant"
                class="code-input"
                type="number"
                min="1"
                max="100000"
                step="10"
                value="${state.settingsMonthlyGrantDraft}"
                ${state.savingSettings ? "disabled" : ""}
              />
              <div class="preset-mini-row">
                <button type="button" class="preset-chip" data-preset-grant="100" ${state.savingSettings ? "disabled" : ""}>100</button>
                <button type="button" class="preset-chip" data-preset-grant="200" ${state.savingSettings ? "disabled" : ""}>200</button>
                <button type="button" class="preset-chip" data-preset-grant="500" ${state.savingSettings ? "disabled" : ""}>500</button>
              </div>
            </div>
          </div>
        </div>
      </div>

      <div class="settings-group">
        <div class="settings-group-title">成本硬熔断与停机产物同步（Keep Plan）</div>
        <div class="settings-grid">
          <div class="field-col">
            <label class="field-label" for="set-balance-floor">账户余额底线硬熔断 (CU · 0=关闭)</label>
            <input
              id="set-balance-floor"
              class="code-input"
              type="number"
              min="0"
              max="100000"
              step="5"
              value="${state.settingsBalanceFloorDraft}"
              ${state.savingSettings ? "disabled" : ""}
            />
          </div>
          <div class="field-col">
            <label class="field-label" for="set-spending-cap">默认单次会话消费上限 (CU · 0=不限)</label>
            <input
              id="set-spending-cap"
              class="code-input"
              type="number"
              min="0"
              max="100000"
              step="5"
              value="${state.settingsSpendingCapDraft}"
              ${state.savingSettings ? "disabled" : ""}
            />
          </div>
          <div class="field-col">
            <label class="field-label" for="set-keep-paths">停机前自动备份路径（逗号分隔）</label>
            <input
              id="set-keep-paths"
              class="code-input"
              type="text"
              placeholder="如 /content/checkpoints, /content/outputs"
              value="${escapeHtml(state.settingsKeepPathsDraft)}"
              ${state.savingSettings ? "disabled" : ""}
            />
          </div>
          <div class="field-col">
            <label class="field-label" for="set-keep-dest">云端同步目标目录（需挂载 Drive）</label>
            <input
              id="set-keep-dest"
              class="code-input"
              type="text"
              placeholder="/content/drive/MyDrive/colabhub_keep"
              value="${escapeHtml(state.settingsKeepDestDraft)}"
              ${state.savingSettings ? "disabled" : ""}
            />
          </div>
        </div>
        <div class="field-col">
          <label class="field-label" for="set-keep-local">停机前拉回本机 Mac 目录（未挂载 Google Drive 时同样有效）</label>
          <input
            id="set-keep-local"
            class="code-input"
            type="text"
            placeholder="可选，如 ~/Downloads/colabhub_keep"
            value="${escapeHtml(state.settingsKeepLocalDirDraft)}"
            ${state.savingSettings ? "disabled" : ""}
          />
        </div>
        <div class="settings-grid settings-grid-3" style="margin-top:8px">
          <div class="field-col">
            <label class="checkbox-label" style="padding-top:18px">
              <input id="set-quiet-enabled" type="checkbox" ${state.settingsQuietEnabledDraft ? "checked" : ""} ${state.savingSettings ? "disabled" : ""} />
              <span>${escapeHtml(t("启用静默时段清场", "Enable Quiet Hours"))}</span>
            </label>
          </div>
          <div class="field-col">
            <label class="field-label" for="set-quiet-start">${escapeHtml(t("静默开始 (HH:MM)", "Quiet Start (HH:MM)"))}</label>
            <input id="set-quiet-start" class="code-input" type="text" placeholder="02:00" value="${escapeHtml(state.settingsQuietStartDraft)}" ${state.savingSettings ? "disabled" : ""} />
          </div>
          <div class="field-col">
            <label class="field-label" for="set-quiet-end">${escapeHtml(t("静默结束 (HH:MM)", "Quiet End (HH:MM)"))}</label>
            <input id="set-quiet-end" class="code-input" type="text" placeholder="07:00" value="${escapeHtml(state.settingsQuietEndDraft)}" ${state.savingSettings ? "disabled" : ""} />
          </div>
        </div>
        <div class="settings-grid" style="margin-top:8px">
          <div class="field-col">
            <label class="checkbox-label" style="padding-top:18px">
              <input id="set-hot-pool" type="checkbox" ${state.settingsHotPoolDraft ? "checked" : ""} ${state.savingSettings ? "disabled" : ""} />
              <span>${escapeHtml(t("抢卡动态热池（冷卡连空 12 轮自动降频为 1/3 轮）", "Dynamic Hot-Pool (throttle cold GPUs after 12 misses)"))}</span>
            </label>
          </div>
          <div class="field-col">
            <label class="field-label" for="set-rsync-mb">${escapeHtml(t("大文件自动切 SSH rsync 阈值 (MB)", "Auto SSH rsync Threshold (MB)"))}</label>
            <input id="set-rsync-mb" class="code-input" type="number" min="1" max="1024" step="4" value="${state.settingsRsyncThresholdDraft}" ${state.savingSettings ? "disabled" : ""} />
          </div>
        </div>
        <div class="tiny-label">触及余额底线、消费上限或静默时段时，先发出 60 秒红条预警（支持一键取消）并同步 Keep Plan 产物，再自动释放实例。</div>
      </div>

      <div class="settings-group">
        <div class="settings-group-title">闲置预警（关闭保活时生效）、余额预警与执行历史</div>
        <div class="settings-grid settings-grid-3">
          <div class="field-col">
            <label class="field-label" for="set-idle-alert">闲置防忘关预警 (分钟)</label>
            <input
              id="set-idle-alert"
              class="code-input"
              type="number"
              min="0"
              max="1440"
              step="5"
              value="${state.settingsIdleAlertDraft}"
              ${state.savingSettings ? "disabled" : ""}
            />
          </div>
          <div class="field-col">
            <label class="field-label" for="set-low-balance">低余额预警阈值 (CU)</label>
            <input
              id="set-low-balance"
              class="code-input"
              type="number"
              min="0"
              max="100000"
              step="5"
              value="${state.settingsLowBalanceDraft}"
              ${state.savingSettings ? "disabled" : ""}
            />
          </div>
          <div class="field-col">
            <label class="field-label" for="set-history-limit">控制台历史条数 (1~50)</label>
            <input
              id="set-history-limit"
              class="code-input"
              type="number"
              min="1"
              max="50"
              step="1"
              value="${state.settingsHistoryLimitDraft}"
              ${state.savingSettings ? "disabled" : ""}
            />
          </div>
        </div>
      </div>

      <div class="settings-group">
        <div class="settings-group-title">远端费率源（高级）</div>
        <input
          id="set-pricing-url"
          class="code-input"
          type="text"
          placeholder="留空使用默认 GitHub 源；填 off 禁用远端同步；或填 https:// 自定义 JSON 镜像"
          value="${escapeHtml(state.settingsPricingUrlDraft)}"
          ${state.savingSettings ? "disabled" : ""}
        />
      </div>

      <div class="settings-group">
        <div class="card-head">
          <div class="item-top">
            <span class="settings-group-title">版本检测与热更新</span>
            <span class="tag">v${escapeHtml(upd?.current_version || "1.2.0")}</span>
            ${updateStatusHtml}
          </div>
          <div class="controls">
            <button id="btn-check-update" class="btn btn-secondary btn-sm" ${state.checkingUpdate ? "disabled" : ""}>
              ${state.checkingUpdate ? "检查中..." : "检测更新"}
            </button>
            ${
              upd?.has_update && upd?.can_install
                ? `<button id="btn-install-update" class="btn btn-primary btn-sm" ${state.installingUpdate ? "disabled" : ""}>
                    ${state.installingUpdate ? "校验并更新中..." : `一键热更新 v${escapeHtml(upd.latest_version)}`}
                  </button>`
                : ""
            }
          </div>
        </div>
        <label class="checkbox-label">
          <input id="set-auto-update" type="checkbox" ${state.settingsAutoUpdateDraft ? "checked" : ""} ${state.savingSettings ? "disabled" : ""} />
          <span>启动 Antigravity 时静默检查更新（白名单域名 + SHA-256 校验 + 脏 Git 保护）</span>
        </label>
        ${
          upd?.has_update
            ? `<div class="tiny-label">最新版本 <strong>v${escapeHtml(upd.latest_version)}</strong> 已发布${upd.sha256 ? "（已附 SHA-256 校验摘要）" : ""} · <button id="btn-settings-open-release" class="link-btn">前往 GitHub 查看</button></div>`
            : upd?.checked_at
            ? `<div class="tiny-label">上次检查：${escapeHtml(formatLocalTime(upd.checked_at))}</div>`
            : ""
        }
      </div>

      ${
        snap.cloud.authenticated
          ? `
        <div class="settings-group settings-danger-group">
          <div class="settings-group-title">账号与本地缓存</div>
          <div class="create-row create-footer">
            <div class="controls">
              <button id="btn-reset-observed" class="btn btn-ghost btn-sm" ${state.savingSettings ? "disabled" : ""}>
                重置实测费率缓存
              </button>
              <button id="btn-clear-history-settings" class="btn btn-ghost btn-sm" ${state.savingSettings ? "disabled" : ""}>
                清空执行历史
              </button>
            </div>
            ${
              state.confirmingSignOut
                ? `
                  <div class="controls">
                    <button id="btn-confirm-sign-out" class="btn btn-danger btn-sm">确认退出授权</button>
                    <button id="btn-cancel-sign-out" class="btn btn-ghost btn-sm">取消</button>
                  </div>
                `
                : `<button id="btn-ask-sign-out" class="btn btn-outline-danger btn-sm">退出当前账号授权</button>`
            }
          </div>
        </div>
      `
          : ""
      }

      <div class="create-row create-footer">
        <button id="btn-cancel-settings" class="btn btn-ghost btn-sm" ${state.savingSettings ? "disabled" : ""}>取消</button>
        <button id="btn-save-settings" class="btn btn-primary btn-sm" ${state.savingSettings ? "disabled" : ""}>
          ${state.savingSettings ? "保存中..." : "保存设置"}
        </button>
      </div>
    </section>
  `;
}

export function renderUpdatePopup(snap: Snapshot | null): string {
  const upd = snap?.update;
  if (!upd || !upd.has_update || upd.dismissed || !upd.latest_version) {
    return "";
  }
  const latest = upd.latest_version;
  return `
    <aside class="update-popup" role="status" aria-live="polite">
      <div class="update-popup-head">
        <div class="item-top">
          <span class="update-badge">${ICONS.sparkle} 发现新版本</span>
          <strong class="update-ver">v${escapeHtml(latest)}</strong>
        </div>
        <button
          id="btn-popup-close"
          class="icon-inline-btn"
          data-dismiss-ver="${escapeHtml(latest)}"
          title="忽略此版本更新提醒"
          ${state.dismissingUpdate ? "disabled" : ""}
        >
          ${ICONS.close}
        </button>
      </div>
      <div class="update-popup-body">
        当前版本 <code>v${escapeHtml(upd.current_version)}</code> → 最新 <code>v${escapeHtml(latest)}</code>
      </div>
      <div class="update-popup-hint">
        支持面板内一键热更新（白名单域名 + SHA-256 校验 + 脏 Git 保护）；更新后重载插件或重启 Antigravity 生效。
      </div>
      <div class="update-popup-actions">
        ${
          upd.can_install
            ? `<button id="btn-popup-install" class="btn btn-primary btn-sm" ${state.installingUpdate ? "disabled" : ""}>
                ${state.installingUpdate ? "更新中..." : "一键热更新"}
              </button>`
            : ""
        }
        <button id="btn-popup-open" class="btn btn-secondary btn-sm" data-release-url="${escapeHtml(upd.release_url)}">
          ${ICONS.external}<span>查看发布</span>
        </button>
        <button id="btn-popup-copy-cmd" class="btn btn-ghost btn-sm" title="${escapeHtml(getUpdateCommand())}">
          ${state.copiedKey === "update_cmd" ? "已复制 ✓" : "复制命令"}
        </button>
      </div>
    </aside>
  `;
}
