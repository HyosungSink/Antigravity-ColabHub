# Antigravity-ColabHub

[![Online Docs](https://img.shields.io/badge/docs-GitHub%20Pages-F9AB00?style=flat-square&logo=googlecolab&logoColor=white)](https://hyosungsink.github.io/Antigravity-ColabHub/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue?style=flat-square)](LICENSE)
[![Version](https://img.shields.io/badge/version-v1.2.0-E37400?style=flat-square)](CHANGELOG.md)

> 面向 **Google Antigravity**（100% 原生 macOS 体验）的一体化 **Google Colab 官方 MCP App 工作台**：融合零 GCP 官方 OAuth、OS Keychain 多账号与零泄漏密钥库、持久化 CU 消费账单与 14 天趋势、云端自动停机看门狗与成本硬熔断、脱钩后台长任务与 0-Token 进度遥测、显存验收抢卡队列、ControlMaster 免 TUN SSH 端口转发、脱离 IDE 独立守护进程、零重启 MCP 热重载与 SHA-256 校验热更新。

**在线文档（三栏技术文档 · 支持本地全文检索）**：[https://hyosungsink.github.io/Antigravity-ColabHub/](https://hyosungsink.github.io/Antigravity-ColabHub/)

- [快速开始](https://hyosungsink.github.io/Antigravity-ColabHub/guide/getting-started) · [原生面板指南](https://hyosungsink.github.io/Antigravity-ColabHub/guide/dashboard) · [典型工作流](https://hyosungsink.github.io/Antigravity-ColabHub/guide/workflows)
- [云端看门狗与成本账单](https://hyosungsink.github.io/Antigravity-ColabHub/features/watchdog-and-cost) · [脱钩长任务与 0-Token 遥测](https://hyosungsink.github.io/Antigravity-ColabHub/features/detached-jobs) · [进阶抢卡队列](https://hyosungsink.github.io/Antigravity-ColabHub/features/gpu-sniper)
- [ControlMaster SSH 与端口转发](https://hyosungsink.github.io/Antigravity-ColabHub/features/ssh-and-ports) · [免 TUN 代理与故障转移](https://hyosungsink.github.io/Antigravity-ColabHub/features/proxy-engine) · [独立守护与热重载](https://hyosungsink.github.io/Antigravity-ColabHub/features/keepalive-and-daemon) · [Drive 自愈与密钥库](https://hyosungsink.github.io/Antigravity-ColabHub/features/drive-and-secrets)
- [MCP 工具 API 全参考（37 个工具）](https://hyosungsink.github.io/Antigravity-ColabHub/reference/mcp-tools) · [系统架构与安全模型](https://hyosungsink.github.io/Antigravity-ColabHub/architecture/overview)

---

## 核心特性

1. **官方 `google-colab-cli` OAuth + OS Keychain 多账号与零泄漏密钥保险库**
   - 免自建 GCP 项目，直接复用官方权限集；多账号 OAuth Token 与用户自定义密钥（API Keys / Tokens）均加密存入 macOS Keychain / 系统凭据库。
   - `app_secrets` 严格限定 `visibility: ["app"]`（LLM 不可见），建机与脱钩长任务自动内存静默注入环境变量（绝不落云端磁盘），全链路输出与日志自动脱敏。
2. **全方位算力监控、三层动态费率与持久化 CU 消费账单**
   - 实时展示可用 CU 余额、每小时消耗速率、90 天 FIFO 滚动过期估算、RAM / GPU 显存 / 磁盘、GCP 机房地区与 90 分钟闲置倒计时；三层动态费率（单实例实测 > 远端 > 内置）+ 实时硬件探针。
   - `cu_ledger.json` 持久化记录每次实例会话的双轨 CU 消费、活跃计算 vs 闲置待机拆分与停机原因，概览页内置 14 天堆叠 SVG 消费趋势图。
3. **云端自动停机看门狗 + 成本硬熔断 + Keep Plan 产物保护**
   - 部署于 Colab VM 自身的自毁看门狗（支持最长运行时限、闲置自动停机、`+2h` 一键续期；兼容无 GPU 的纯 CPU 实例），关闭 IDE 或合盖休眠后依然在云端触发停机止损。
   - 停机前自动执行 Keep Plan 同步产物至 Google Drive 或拉回本机 Mac 目录；叠加本地单实例消费上限（Spending Cap）与账户余额底线（Balance Floor）硬熔断。
4. **脱钩后台长任务 + 0-Token 遥测 + 直连控制台与 Drive FUSE 原地自愈**
   - 突破 180s MCP 工具超时限制：VM 内脱钩运行长时间训练/微调，`colab_job_logs` 零 LLM Token 解析 `tqdm`/Epoch/Loss/Auto-ETA，面板实时绘制 SVG Loss 曲线并高亮报错行。
   - 内置流式代码控制台、云端文件浏览器、`.ipynb` 逐 Cell 跑完写回、官方协议挂载 Google Drive，以及不丢 GPU 显存的 **Drive FUSE 原地自愈**（`mount_colab_drive(action="heal")`）。
5. **路线 1 网页抢卡自动接管 + 后台 CLI 抢卡队列**
   - **路线 1（推荐 · 最高权重）**：内置 `127.0.0.1` 持久化鉴权回环桥接与轻量 Chrome MV3 伴生扩展（`extension/`），同时兼容手动网页连接与 `colab-gpu-grabber` 自定义 Webhook；网页抢到卡的瞬间自动执行 `_adopt_assignment()`、内存注入密钥、真实显存验收、部署 Watchdog 并运行初始化脚本（新增 `colab_web_sniper`）。
   - **后台 CLI 抢卡**：支持多账号轮询、`H100 / A100 / G4 / L4 / T4 / V5E1 / V6E1 / CPU`、最低显存验收、多规格优先级回退队列、超时防重复开卡对账、定时预约与 HTTP 429 指数退避。
6. **ControlMaster 免 TUN SSH 与本地端口转发**
   - 自动生成多账号 OpenSSH `ProxyCommand` 配置与 Ed25519 密钥，支持 VS Code / Cursor / Antigravity Remote-SSH 直连；单连接多路复用一键转发 TensorBoard、Gradio、vLLM、ComfyUI 到本机端口。
7. **脱离 IDE 独立守护进程 + 零重启 MCP 热重载 + 四重门禁热更新**
   - 默认开启 4 分钟跨账号静默 WebSocket 保活；支持脱离 Antigravity 独立驻留后台（`flock` 单实例锁、0 活跃实例自动退出）。
   - 内置 `supervisor.py` 零重启热重载进程，热更新（GitHub 白名单域名 + SHA-256 校验 + Zip Slip 防护 + 脏 Git 保护）后无需重启 Antigravity 且不中断 SSH 隧道。
8. **6 级智能免 TUN 代理引擎 + 故障转移池**
   - 纯 Python 标准库实现 HTTP / HTTPS (`SSL-Safe`) / SOCKS5 / WebSocket 代理隧道与进程内鉴权中继，自动检测 macOS TUN 路由、兼容 `agy-powertools` 智能退让、无 TUN 时自动发现本机 Clash 端口，并支持多节点 60 秒熔断故障转移。

---

## 快速安装（macOS / Linux）

前置条件：已安装 [Antigravity](https://antigravity.google/) 与 [`uv`](https://docs.astral.sh/uv/getting-started/installation/)（自动管理 Python 3.12+，仓库已预编译 `ui/dist/dashboard.html`，普通用户无需 Node.js）。

```bash
git clone https://github.com/HyosungSink/Antigravity-ColabHub.git ~/.gemini/config/plugins/colabhub
uv --directory ~/.gemini/config/plugins/colabhub/server sync
```

安装完成后，在 Antigravity 右侧辅助栏 **+** 菜单或左侧边栏打开 **ColabHub**，点击 **「1. 打开 Google 授权页」** 勾选「全选」完成授权即可使用。

---

## 内置 MCP 工具一览（32 个 Agent 工具 + 6 个仅面板 App 工具）

| 分类 | 工具名 | 说明 |
| :--- | :--- | :--- |
| **面板与账单** | `open_colabhub`, `get_colab_status`, `colab_accounts_switch`, `set_billing_day`, `colab_cu_ledger` | 打开原生面板、多账号状态与切号、计费日校准、持久化 CU 账单与 14 天趋势 |
| **看门狗与守护** | `colab_watchdog`, `colab_runtime_keepalive`, `colab_daemon` | 云端自毁看门狗/续期/成本硬熔断/Keep Plan、4 分钟静默保活、独立后台守护进程 |
| **脱钩长任务** | `colab_job_start`, `colab_job_logs`, `colab_job_stop` | 启动脱钩长训练、0-Token 解析 tqdm/Loss/Auto-ETA/报错行、终止后台任务 |
| **抢卡与网页接管** | `colab_web_sniper`, `colab_sniper_start`, `colab_sniper_status`, `colab_sniper_stop` | 路线 1 网页抢卡自动接管（Webhook + 伴生 Chrome 扩展）、显存验收与后台回退队列 |
| **SSH 与端口** | `colab_ssh_config`, `colab_port_forward` | 生成免 TUN OpenSSH 配置、ControlMaster 多路复用本地端口转发 |
| **直接执行** | `run_colab_code`, `run_colab_shell`, `run_colab_notebook`, `install_colab_packages` | 免 VS Code 云端运行 Python / Bash / `.ipynb` 及安装依赖 |
| **文件与云盘** | `mount_colab_drive`, `colab_list_files`, `colab_upload_file`, `colab_download_file`, `colab_delete_file` | 官方协议挂载与 **Drive FUSE 原地自愈**、云端文件与整目录同步 |
| **实例控制** | `create_colab_runtime`, `inspect_colab_runtime`, `restart_colab_kernel`, `interrupt_colab_kernel`, `stop_colab_runtime`, `get_colab_web_url` | 建机、硬件与机房探针、重启/中断内核、停机释放、获取网页地址 |
| **仅面板 App 工具** | `app_auth`, `app_proxy`, `app_updater`, `app_catalog`, `app_history`, `app_secrets` | 严格 `visibility: ["app"]`，仅供原生面板调用，密钥与凭据操作对 LLM 不可见 |

完整参数与返回结构见在线文档：[MCP 工具 API 参考](https://hyosungsink.github.io/Antigravity-ColabHub/reference/mcp-tools)。

---

## 开发、测试与本地预览文档

```bash
# 运行服务端单元测试（36 项覆盖核心、代理、热更新、P0 与 P1）
uv --directory server sync --extra dev
uv --directory server run pytest -v

# 重新编译单文件 MCP App 前端
cd ui && npm install && npm run build

# 本地实时预览在线文档站点（VitePress）
cd docs && npm install && npm run docs:dev

# 打包发布 ZIP 与 SHA256SUMS
python3 scripts/package_release.py
```

## 开源协议与致谢

本项目采用 [MIT License](LICENSE) 开源，融合并致谢以下 MIT 开源项目（详见 [NOTICE](NOTICE)）：
- [wanwandegit/antigravity-colab-monitor](https://github.com/wanwandegit/antigravity-colab-monitor)
- [cyscjl/agy-colab-panel](https://github.com/cyscjl/agy-colab-panel)
