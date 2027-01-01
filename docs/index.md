---
title: 文档总览
outline: [2, 3]
---

# Antigravity-ColabHub 文档

<div class="doc-meta-row">
  <span class="doc-version-tag">v1.2.0</span>
  <span>Google Antigravity 原生 MCP App 工作台</span>
  <span>·</span>
  <a href="/Antigravity-ColabHub/guide/getting-started">快速开始</a>
  <span>·</span>
  <a href="/Antigravity-ColabHub/reference/mcp-tools">MCP API 参考</a>
  <span>·</span>
  <a href="https://github.com/HyosungSink/Antigravity-ColabHub" target="_blank" rel="noreferrer">GitHub 源码</a>
</div>

**Antigravity-ColabHub** 是面向 Google Antigravity（原生 macOS 体验）的 Google Colab 全栈算力工作台。它直接复用官方 `google-colab-cli` OAuth 与操作系统凭据库（Keychain），在单个 MCP 服务内提供实时算力遥测与 CU 消费账单、云端自动停机看门狗与成本硬熔断、脱钩后台长任务（0-Token 进度解析）、显存验收抢卡队列、ControlMaster 免 TUN SSH 端口转发、零依赖 6 级代理引擎、独立守护进程与零重启热重载。

---

## 快速安装

前置条件：已安装 [Antigravity](https://antigravity.google/) 与 [`uv`](https://docs.astral.sh/uv/getting-started/installation/)。仓库已内置预编译的单文件前端面板 `ui/dist/dashboard.html`，普通用户无需安装 Node.js。

```bash
git clone https://github.com/HyosungSink/Antigravity-ColabHub.git ~/.gemini/config/plugins/colabhub
uv --directory ~/.gemini/config/plugins/colabhub/server sync
```

安装后在 Antigravity 右侧辅助栏 **+** 菜单或左侧边栏打开 **ColabHub**，点击「打开 Google 授权页」完成官方 OAuth 登录。详细步骤见 [快速开始](/guide/getting-started)。

---

## 文档目录

<div class="doc-grid">
  <a class="doc-card" href="/Antigravity-ColabHub/guide/getting-started">
    <span class="doc-card-kicker">Getting Started</span>
    <span class="doc-card-title">快速开始与安装配置</span>
    <p class="doc-card-desc">完成环境准备、官方 OAuth 授权、Keychain 凭据隔离及首次云端执行与文件同步。</p>
  </a>
  <a class="doc-card" href="/Antigravity-ColabHub/guide/dashboard">
    <span class="doc-card-kicker">User Interface</span>
    <span class="doc-card-title">原生面板功能导览</span>
    <p class="doc-card-desc">详解概览监控、控制台与脱钩长任务、云端文件与 Drive 挂载、抢卡队列、SSH 与设置页。</p>
  </a>
  <a class="doc-card" href="/Antigravity-ColabHub/features/watchdog-and-cost">
    <span class="doc-card-kicker">Cost Governance</span>
    <span class="doc-card-title">云端看门狗、熔断与 CU 账单</span>
    <p class="doc-card-desc">关软件/合盖仍生效的 VM 自毁看门狗、Keep Plan 双轨产物同步、余额底线硬熔断与 14 天消费趋势。</p>
  </a>
  <a class="doc-card" href="/Antigravity-ColabHub/features/detached-jobs">
    <span class="doc-card-kicker">Long-Running Jobs</span>
    <span class="doc-card-title">脱钩长任务与 0-Token 遥测</span>
    <p class="doc-card-desc">突破 180 秒 MCP 超时，后台托管训练任务，本地正则零 Token 解析 tqdm、Epoch、Loss 曲线与 Auto-ETA。</p>
  </a>
  <a class="doc-card" href="/Antigravity-ColabHub/features/gpu-sniper">
    <span class="doc-card-kicker">Resource Allocation</span>
    <span class="doc-card-title">路线 1 网页抢卡与后台队列</span>
    <p class="doc-card-desc">浏览器原生高权重抢卡 + 127.0.0.1 Webhook/伴生扩展自动接管，叠加显存验收、回退队列与 429 指数退避。</p>
  </a>
  <a class="doc-card" href="/Antigravity-ColabHub/features/ssh-and-ports">
    <span class="doc-card-kicker">Remote Connectivity</span>
    <span class="doc-card-title">ControlMaster SSH 与端口转发</span>
    <p class="doc-card-desc">多账号免 TUN ProxyCommand 桥接、Ed25519 自动密钥与单连接多路复用转发 TensorBoard / Gradio / vLLM。</p>
  </a>
  <a class="doc-card" href="/Antigravity-ColabHub/features/proxy-engine">
    <span class="doc-card-kicker">Networking</span>
    <span class="doc-card-title">零依赖 6 级免 TUN 代理引擎</span>
    <p class="doc-card-desc">纯标准库 HTTP/HTTPS (SSL-Safe)/SOCKS5/WebSocket 隧道、TUN 路由识别、自动端口发现与节点故障转移池。</p>
  </a>
  <a class="doc-card" href="/Antigravity-ColabHub/features/keepalive-and-daemon">
    <span class="doc-card-kicker">Lifecycle &amp; Reliability</span>
    <span class="doc-card-title">静默保活、独立守护与零重启</span>
    <p class="doc-card-desc">4 分钟跨账号静默心跳、脱离 IDE 独立守护进程（0 实例自退）与 Stdio Hot-Swap Supervisor 零重启更新。</p>
  </a>
  <a class="doc-card" href="/Antigravity-ColabHub/features/drive-and-secrets">
    <span class="doc-card-kicker">Storage &amp; Security</span>
    <span class="doc-card-title">Drive FUSE 自愈与密钥保险库</span>
    <p class="doc-card-desc">不丢 GPU 显存的 Drive FUSE 原地修复、Keychain 零泄漏密钥库（对 LLM 不可见）与全链路输出脱敏。</p>
  </a>
  <a class="doc-card" href="/Antigravity-ColabHub/reference/mcp-tools">
    <span class="doc-card-kicker">API Reference</span>
    <span class="doc-card-title">MCP 工具完整参考 (38 Tools)</span>
    <p class="doc-card-desc">32 个 Agent+App 工具与 6 个严格 UI-only 边界工具的完整函数签名、参数表与返回语义。</p>
  </a>
</div>

---

## 模块与子系统索引

| 子系统 | 核心服务端模块 | 主要 MCP 工具 | 文档章节 |
| :--- | :--- | :--- | :--- |
| 账号、费率与监控 | `colab_client.py`, `pricing.py`, `specs.py` | `get_colab_status`, `colab_accounts_switch`, `inspect_colab_runtime` | [原生面板导览](/guide/dashboard) |
| 看门狗、熔断与账单 | `watchdog.py`, `cu_ledger.py` | `colab_watchdog`, `colab_cu_ledger`, `set_billing_day` | [看门狗与 CU 账单](/features/watchdog-and-cost) |
| 脱钩长任务遥测 | `detached_jobs.py` | `colab_job_start`, `colab_job_logs`, `colab_job_stop` | [脱钩长任务](/features/detached-jobs) |
| 抢卡队列与网页接管 | `web_sniper_bridge.py`, `sniper.py` | `colab_web_sniper`, `colab_sniper_start`, `colab_sniper_status`, `colab_sniper_stop` | [网页抢卡与队列](/features/gpu-sniper) |
| SSH 与端口转发 | `ssh_bridge.py`, `ssh_tunnel.py` | `colab_ssh_config`, `colab_port_forward` | [SSH 与端口转发](/features/ssh-and-ports) |
| 代理引擎与探活 | `proxy_tunnel.py`, `proxy_detect.py` | `app_proxy` (UI-only) | [6 级免 TUN 代理](/features/proxy-engine) |
| 保活、守护与热重载 | `keepalive.py`, `daemon.py`, `supervisor.py` | `colab_runtime_keepalive`, `colab_daemon`, `app_updater` | [守护与零重启](/features/keepalive-and-daemon) |
| 云盘与密钥安全 | `secrets_vault.py`, `keychain_store.py` | `mount_colab_drive`, `app_secrets` (UI-only) | [Drive 与密钥库](/features/drive-and-secrets) |

---

## 系统分层概览

<div class="arch-grid">
  <div class="arch-card">
    <h4>1. 原生 MCP App 前端</h4>
    <p>单文件 <code>ui://colabhub/dashboard.html</code>，支持 <code>aux_pane</code> 与 <code>global</code> 入口、深浅主题自适应及实时 Loss/CU SVG 图表。</p>
  </div>
  <div class="arch-card">
    <h4>2. Stdio Supervisor + MCP Server</h4>
    <p><code>supervisor.py</code> 缓存 <code>initialize</code> 握手实现零重启热替换；暴露 31 个 Agent+App 工具与 6 个对 LLM 隐藏的 <code>app_*</code> 边界工具。</p>
  </div>
  <div class="arch-card">
    <h4>3. 零依赖免 TUN 代理与 SSH 桥</h4>
    <p>常驻认证回环中继统一托管 <code>requests</code>、<code>colab_cli</code>、WebSocket 与 OpenSSH <code>ControlMaster</code>，无需第三方代理库与全局 TUN。</p>
  </div>
  <div class="arch-card">
    <h4>4. 云端 VM 自治层</h4>
    <p>脱钩任务 <code>/tmp/colabhub_jobs/</code>、云端看门狗 <code>/tmp/colabhub_watchdog/</code>、Drive FUSE 原地自愈与 Keep Plan 双轨同步。</p>
  </div>
</div>

进一步了解内部架构与数据流，请查阅 [系统架构与安全设计](/architecture/overview) 与 [配置与数据目录参考](/reference/configuration)。
