---
title: 概述
outline: [2, 3]
---

# Antigravity-ColabHub

<div class="doc-meta-row">
  <span class="doc-version-tag">v1.7.10</span>
  <span>Google Colab MCP 插件与控制面板</span>
  <span>·</span>
  <a href="/Antigravity-ColabHub/guide/getting-started">安装与登录</a>
  <span>·</span>
  <a href="/Antigravity-ColabHub/reference/mcp-tools">MCP 工具</a>
  <span>·</span>
  <a href="https://github.com/HyosungSink/Antigravity-ColabHub" target="_blank" rel="noreferrer">GitHub</a>
</div>

Antigravity-ColabHub 是一个运行在 Google Antigravity 中的 MCP 插件，提供一组工具和一个内置界面，用来管理 Google Colab 运行时、查看计算单元用量、运行远程代码或后台训练任务，以及通过 SSH 转发端口。

它专为 **macOS** 打造，复用官方 `google-colab-cli` 的 OAuth 授权流程，不需要自己建 GCP 项目；OAuth 凭据和用户环境变量存在 macOS Keychain 中。

## 安装

需要 macOS 上已安装 [Antigravity](https://antigravity.google/) 和 [`uv`](https://docs.astral.sh/uv/getting-started/installation/)。前端页面已经提前编译好放在仓库里，使用时不需要安装 Node.js。

```bash
git clone https://github.com/HyosungSink/Antigravity-ColabHub.git ~/.gemini/config/plugins/colabhub
uv --directory ~/.gemini/config/plugins/colabhub/server sync
```

装好后在 Antigravity 侧边栏或右侧栏打开 **ColabHub**，点击「打开 Google 授权页」登录账号即可。完整步骤见 [安装与登录](/guide/getting-started)。

## 文档目录

<div class="doc-grid">
  <a class="doc-card" href="/Antigravity-ColabHub/guide/getting-started">
    <span class="doc-card-kicker">Guide</span>
    <span class="doc-card-title">安装与登录</span>
    <p class="doc-card-desc">克隆插件、同步 Python 依赖、完成 Google OAuth 登录，以及初次运行云端代码。</p>
  </a>
  <a class="doc-card" href="/Antigravity-ColabHub/guide/dashboard">
    <span class="doc-card-kicker">UI</span>
    <span class="doc-card-title">界面说明</span>
    <p class="doc-card-desc">面板四个主标签页（监控与实例、排队抢卡、控制台与终端、使用记录与账单）及账号与设置抽屉说明。</p>
  </a>
  <a class="doc-card" href="/Antigravity-ColabHub/features/watchdog-and-cost">
    <span class="doc-card-kicker">Cost</span>
    <span class="doc-card-title">自动关机与账单</span>
    <p class="doc-card-desc">定时/闲置自动停止实例、费用上限和余额下限、停机前备份文件，以及历史 CU 统计。</p>
  </a>
  <a class="doc-card" href="/Antigravity-ColabHub/features/detached-jobs">
    <span class="doc-card-kicker">Jobs</span>
    <span class="doc-card-title">后台任务</span>
    <p class="doc-card-desc">在 Colab 虚拟机后台跑长时间训练，本地解析 tqdm 进度、ETA、Loss 曲线和报错行。</p>
  </a>
  <a class="doc-card" href="/Antigravity-ColabHub/features/gpu-sniper">
    <span class="doc-card-kicker">Allocation</span>
    <span class="doc-card-title">自动抢卡</span>
    <p class="doc-card-desc">浏览器抢卡自动接管（支持 Webhook 与 Chrome 扩展）和后台轮询抢卡、显存检查与 429 退避。</p>
  </a>
  <a class="doc-card" href="/Antigravity-ColabHub/features/ssh-and-ports">
    <span class="doc-card-kicker">SSH</span>
    <span class="doc-card-title">SSH 与端口转发</span>
    <p class="doc-card-desc">使用 ControlMaster 复用单条 SSH 连接，转发 TensorBoard、Gradio、vLLM 等端口或直接终端登录。</p>
  </a>
  <a class="doc-card" href="/Antigravity-ColabHub/features/proxy-engine">
    <span class="doc-card-kicker">Network</span>
    <span class="doc-card-title">代理设置</span>
    <p class="doc-card-desc">检测系统 TUN、系统代理和本地常见代理端口，支持 HTTP/HTTPS/SOCKS5 与备用代理切换。</p>
  </a>
  <a class="doc-card" href="/Antigravity-ColabHub/features/keepalive-and-daemon">
    <span class="doc-card-kicker">Runtime</span>
    <span class="doc-card-title">保活与守护进程</span>
    <p class="doc-card-desc">4 分钟后台保活、关闭 Antigravity 后继续运行的独立后台进程，以及插件热重载。</p>
  </a>
  <a class="doc-card" href="/Antigravity-ColabHub/features/drive-and-secrets">
    <span class="doc-card-kicker">Storage</span>
    <span class="doc-card-title">Google Drive 与密钥</span>
    <p class="doc-card-desc">挂载和修复 Google Drive，以及把 API Key 存在系统钥匙串里自动注入远端环境。</p>
  </a>
  <a class="doc-card" href="/Antigravity-ColabHub/reference/mcp-tools">
    <span class="doc-card-kicker">Reference</span>
    <span class="doc-card-title">MCP 工具参考</span>
    <p class="doc-card-desc">全部 24 个 MCP 工具（15 个 Agent 工具 + 9 个面板内部工具）的签名、参数表与权限范围说明。</p>
  </a>
</div>

## 模块对照

| 功能 | 主要代码文件 | 对应 MCP 工具 |
| :--- | :--- | :--- |
| 账号、实例与代码执行 | `auth_adapter.py`, `colab_engine.py`, `runtime_manager.py`, `kernel_executor.py`, `pricing.py` | `open_colabhub`, `colab_status`, `colab_runtime`, `colab_kernel`, `run_colab_code`, `run_colab_shell`, `run_colab_notebook`, `install_colab_packages` |
| 官方 Public API 与配额项目 | `public_api.py`, `quota_project.py` | `colab_runtime` (`api_status` / `api_init` / `check_specs` / `set_backend` / `reset_quota_project`) |
| 多 Agent GPU 租约与分片 | `gpu_leases.py` | `colab_gpu_lease`, `colab_runtime`, `colab_kernel` |
| 自动关机、静默时段与全量账单 | `watchdog.py`, `cu_ledger.py`, `renewal.py` | `colab_watchdog`, `colab_status` (`ledger` / `ledger_history` / `ledger_export` / `set_billing`) |
| 后台任务 | `detached_jobs.py` | `colab_job` (`start` / `logs` / `stop`) |
| 抢卡、网页接管、日志归档与热力图 | `web_sniper_bridge.py`, `sniper.py`, `sniper_heatmap.py`, `sniper_logs.py` | `colab_sniper` (`mode="web"\|"poll"\|"all"`, `start` / `status` / `stop` / `adopt_now` / `logs` / `export_logs`) |
| SSH、内嵌终端、转发与文件传输 | `ssh_bridge.py`, `ssh_tunnel.py`, `terminal_pty.py`, `file_transfer.py` | `colab_ssh`, `colab_files`, `app_terminal`, `app_file_editor`, `app_upload_file` |
| 代理 | `proxy_tunnel.py`, `proxy_detect.py` | `app_proxy` |
| 保活、守护与热重载 | `keepalive.py`, `daemon.py`, `supervisor.py` | `colab_kernel` (`keepalive`), `colab_watchdog` (`daemon_*` / `reload`) |
| 零浏览器 DriveFS、空白本清理与密钥管理 | `drive_mount.py`, `drive_creds.py`, `drive_cleanup.py`, `secrets_vault.py` | `colab_drive`, `app_auth`, `app_secrets` |
