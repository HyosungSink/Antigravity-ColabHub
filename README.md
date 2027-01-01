# Antigravity-ColabHub

> 面向 **Google Antigravity**（100% 原生 macOS 体验）的一体化 **Google Colab 官方 MCP App 工作台**：融合零 GCP 官方 OAuth、系统 Keychain 多账号管理、实时显存/机房/闲置倒计时监控、直连代码/文件/Drive 挂载、**4 分钟跨账号后台静默保活**、**15–300s 排队抢卡（含 429 退避）**、**零依赖免 TUN 代理隧道**与 **SHA-256 校验一键热更新**。

## 核心特性

1. **复用官方 `google-colab-cli` OAuth，免自建 GCP 项目**
   - 直接复用 Google 官方 `google-colab-cli` 客户端配置与标准权限集，无需去 Google Cloud Console 建项目、配置同意屏幕或手动下载 `client_secret.json`。
2. **macOS Keychain / 系统凭据库加密存储 + 官方 MCP App**
   - 多账号 OAuth Token 分槽安全存入操作系统凭据管理器（macOS Keychain / Windows 凭据管理器 / Linux Secret Service），按账号隔离会话状态，杜绝明文落盘。
   - 基于 Antigravity 官方 MCP App（`ui://colabhub/dashboard.html`）规范构建，原生支持右侧辅助栏（`aux_pane`）与左侧边栏（`global`）入口及深浅主题同步，无需修改启动参数或开启 `DevToolsActivePort`。
3. **全方位算力与硬件监控 + 三层动态费率表**
   - 实时展示可用 CU 余额、每小时消耗速率、90 天 FIFO 滚动过期估算、RAM / GPU 显存 / 磁盘进度条、**云端机房地区（GCP Zone / Region）**与 **90 分钟闲置回收倒计时**。
   - 三层动态费率（单实例实测自动校准 > 远端 JSON > 内置目录）+ 真实硬件探针（GPU 型号、显存、利用率、温度、vCPU、Python / CUDA / PyTorch 版本）。
4. **直连控制台、云端文件浏览器、Notebook 与官方 Drive 挂载**
   - 内置流式代码控制台（Python / `!shell` / `%%bash`、`Cmd/Ctrl+Enter` 运行、运行中一键中断、Matplotlib 图表内联预览、持久化执行历史一键回填）。
   - 云端文件浏览器（浏览/上传/下载/删除，支持单文件直传及整目录打包同步）、本地 `.ipynb` 逐 Cell 跑完写回、Google 官方 `credentials-propagation` 协议一键挂载 `/content/drive/MyDrive`。
5. **关窗仍运行的 4 分钟跨账号静默保活 + 15–300s 排队抢卡**
   - 默认开启「防断连模式」（面板随时可一键切换）：MCP 服务端后台每 4 分钟错峰巡检所有已登录账号活跃实例；对 `idle` 内核经纯 Python RFC 6455 WebSocket 静默发送 `_agy_keepalive = 1`（`store_history=False`）重置 90 分钟闲置回收计时，对 `busy` 内核仅发送 `kernel_info_request` 不干扰训练。
   - 独立「排队抢卡（Sniper）」面板支持指定任意账号、`A100 / H100 / G4 / L4 / T4 / V5E1 / V6E1 / CPU` 及 15–300s 轮询间隔，遇 HTTP 429 自动按 `Retry-After` / 指数退避，抢到后自动预热探测并发送 macOS 原生系统通知。
6. **零依赖纯 Python 免 TUN 代理引擎（含 `agy-powertools` 智能退让）**
   - 100% Python 标准库实现 HTTP / HTTPS / SOCKS5 / SOCKS5h 与 RFC 6455 WebSocket 代理隧道及进程内鉴权回环中继，无需额外安装 `PySocks`/`socksio`，也不必开启系统全局 TUN。
   - 5 级智能路由：`agy-powertools` 免 TUN 智能退让 → 外部进程代理环境变量 → ColabHub 独立代理（保存即时生效）→ 系统代理（macOS `scutil` / Win Registry / Linux `gsettings` / WSL）→ 直连；支持一键扫描常见本地端口（`7897 / 7890 / 10808 / 10809 / 1080 / 20171`）与直连延迟测试。
7. **面板内一键热更新（安全四重门禁）**
   - 支持 GitHub Release 自动/手动检测与面板内一键热更新：严格校验 GitHub 白名单域名与重定向目标、校验 SHA-256 摘要、拦截 Zip Slip 路径穿越，并在检测到未提交 Git 修改时自动跳过覆盖保护开发工作区。

---

## 快速安装（macOS / Linux）

前置条件：已安装 [Antigravity](https://antigravity.google/) 与 [`uv`](https://docs.astral.sh/uv/getting-started/installation/)（自动管理 Python 3.12+，仓库已预编译 `ui/dist/dashboard.html`，普通用户无需 Node.js）。

```bash
git clone https://github.com/HyosungSink/Antigravity-ColabHub.git ~/.gemini/config/plugins/colabhub
uv --directory ~/.gemini/config/plugins/colabhub/server sync
```

安装完成后，在 Antigravity 右侧辅助栏 **+** 菜单或左侧边栏即可直接打开 **ColabHub**，点击 **「1. 打开 Google 授权页」** 勾选「全选」完成授权即可使用。

---

## 内置 MCP 工具一览（23 个 Agent 工具）

| 分类 | 工具名 | 说明 |
| :--- | :--- | :--- |
| **面板与账号** | `open_colabhub`, `get_colab_status`, `colab_accounts_switch`, `set_billing_day` | 打开原生面板、多账号概览与切号、CU 余额/过期/显存/机房/保活/代理状态 |
| **后台保活** | `colab_runtime_keepalive` | 开关 4 分钟跨账号静默 WebSocket 保活或立即触发一次全账号保活心跳 |
| **排队抢卡** | `colab_sniper_start`, `colab_sniper_status`, `colab_sniper_stop` | 启动/查看/停止 15–300s 后台抢卡队列（自动 429 退避、支持指定目标账号） |
| **直接执行** | `run_colab_code`, `run_colab_shell`, `run_colab_notebook`, `install_colab_packages` | 免 VS Code 云端运行 Python / Bash / `.ipynb` 及安装依赖 |
| **文件与云盘** | `mount_colab_drive`, `colab_list_files`, `colab_upload_file`, `colab_download_file`, `colab_delete_file` | 官方协议挂载 Google Drive、云端文件与整目录上传下载 |
| **实例控制** | `create_colab_runtime`, `inspect_colab_runtime`, `restart_colab_kernel`, `interrupt_colab_kernel`, `stop_colab_runtime`, `get_colab_web_url` | 建机、实时硬件与机房探针、重启/中断内核、释放实例、获取网页直连地址 |

---

## 开发与测试

```bash
# 运行服务端单元测试
uv --directory server sync --extra dev
uv --directory server run pytest -v

# 重新编译单文件 MCP App 前端
cd ui && npm install && npm run build

# 打包发布 ZIP 与 SHA256SUMS
python3 scripts/package_release.py
```

## 开源协议与致谢

本项目采用 [MIT License](LICENSE) 开源，融合并致谢以下 MIT 开源项目（详见 [NOTICE](NOTICE)）：
- [wanwandegit/antigravity-colab-monitor](https://github.com/wanwandegit/antigravity-colab-monitor)
- [cyscjl/agy-colab-panel](https://github.com/cyscjl/agy-colab-panel)
