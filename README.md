# Antigravity-ColabHub

[![Docs](https://img.shields.io/badge/docs-GitHub%20Pages-F9AB00?style=flat-square&logo=googlecolab&logoColor=white)](https://hyosungsink.github.io/Antigravity-ColabHub/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue?style=flat-square)](LICENSE)
[![Version](https://img.shields.io/badge/version-v1.5.0-E8710A?style=flat-square)](CHANGELOG.md)

在 **Google Antigravity** 中管理 Google Colab 实例的 macOS 原生 MCP 插件与控制面板。

完整文档：[https://hyosungsink.github.io/Antigravity-ColabHub/](https://hyosungsink.github.io/Antigravity-ColabHub/)

![Antigravity-ColabHub Dashboard](assets/screenshots/dashboard-overview.png)

## 主要功能

- **零浏览器 Google DriveFS 挂载（只读 + 跨账号共享盘）**：一次 macOS Keychain DriveFS 授权后永久免浏览器秒挂，Refresh Token 永不上云（优先经 OpenSSH ControlMaster `-R` 反向隧道按需签发，无 SSH 自动回退短期内存令牌并由 4 分钟保活续推）；支持原生 FUSE 只读挂载（`read_only=True` 防误删）与跨账号共享大容量云盘（A 号 GPU 挂载 B 号存储盘），卸载/重挂前严格校验 `/proc/mounts`。
- **精简 15 个 Agent MCP 工具（防上下文膨胀）**：将原 34 个 Agent 工具按领域无损聚合为 15 个（附带 9 个仅面板 App-Only 工具），JSON Schema 体积减半且默认输出紧凑摘要，支持设置 `COLABHUB_LEGACY_TOOLS=1` 按需兼容旧工具名。
- **官方 Colab Public API (`v1beta/runtimes`) 双引擎**：内置免 `gcloud` 免费 GCP 配额项目自动初始化（`x-goog-user-project`）、免费条款引导、异步 `:wait` 长轮询、`runtime_name` / `endpoint` 双主键持久化与 `/v1beta/runtimespecs` 规格资格预检，同时兼容旧通道。
- **官方 OAuth 与多账号管理**：复用 `google-colab-cli` 官方授权流程（不需要自建 GCP 项目），OAuth 凭据和用户环境变量加密存在 macOS Keychain，不暴露给模型。
- **用量监控与历史账单**：实时查看 CU 余额、每小时消耗速率、90 天滚动过期估算、GPU 显存/温度/利用率、GCP 机房区域与 90 分钟空闲倒计时，并持久化记录近 14 天活跃/闲置消耗趋势；面板支持 **中文 / EN 双语实时切换**。
- **自动关机、60 秒取消缓冲与静默时段**：可在 Colab 虚拟机内运行自动关机脚本（定时、闲置、支持 `+2h` 续期，关电脑依然生效），到点或进入静默时段（Quiet Hours）前提前 60 秒红条与桌面通知预警并支持随时取消本次关机；搭配单次消费上限、余额下限与停机前自动备份到 Drive 或本机目录。
- **交互控制台、内嵌 SSH 真终端与高速传输**：支持短脚本实时输出/中断/图表预览、`.ipynb` 逐格运行写回、面板内嵌 `xterm.js` 交互式 SSH 终端（直接运行 `nvtop` / `htop` / `tmux` / `vim`）；大文件与目录自动复用 `ControlMaster` 走 `rsync` 断点续传，文件浏览器支持小文本文件原地查看/编辑（带 SHA-256 冲突检查）；长时间训练支持后台运行并在本地解析 tqdm 进度、ETA、Loss 曲线和报错行。
- **自动抢卡、放货热力图与扩展加固**：支持通过本地 `127.0.0.1` 桥接自动接管浏览器抢到的卡（兼容手动点连、`colab-gpu-grabber` Webhook 以及仓库自带的 Chrome MV3 扩展 `extension/`，支持顶栏折叠回退与后台标签页 WebSocket 假断连识别），也支持无浏览器的后台轮询、最低显存检查、近 7 天 `卡型 × 24h` 放货热力图、冷卡自动降频与 429 退避。
- **多 Agent 共享卡池租约（GPU Leases）**：支持跨并发子 Agent 锁定实例归属与 1–4 卡分片分配，防止并发 Agent 互相误停正在运行的 GPU。
- **SSH 与本地端口转发**：基于 OpenSSH `ControlMaster` 单连接复用，转发 TensorBoard (`6006`)、Gradio (`7860`)、vLLM (`8000`)、ComfyUI (`8188`) 等端口或直接 `ssh` 登录，自动管理 Ed25519 密钥。
- **代理、保活与热重载**：纯 Python 标准库实现 HTTP/HTTPS/SOCKS5/WebSocket 代理转发（自动识别 TUN、系统代理和本机常见代理端口，支持备用代理切换）；支持 4 分钟静默保活、关闭 IDE 后继续运行的独立后台进程，以及 SHA-256 校验更新与热重载。

## 安装（macOS）

仅支持 **macOS**，需要提前安装 [Antigravity](https://antigravity.google/) 和 [`uv`](https://docs.astral.sh/uv/getting-started/installation/)。前端面板已经预编译在 `ui/dist/dashboard.html`，普通使用无需 Node.js。

```bash
git clone https://github.com/HyosungSink/Antigravity-ColabHub.git ~/.gemini/config/plugins/colabhub
uv --directory ~/.gemini/config/plugins/colabhub/server sync
```

安装后在 Antigravity 侧边栏或右侧栏打开 **ColabHub**，点击「打开 Google 授权页」勾选「全选」完成登录即可使用。

## MCP 工具（34 个 Agent 工具 + 9 个仅面板工具）

| 分类 | 工具 |
| :--- | :--- |
| 面板、账号与账单 | `open_colabhub`, `get_colab_status`, `colab_accounts_switch`, `set_billing_day`, `colab_cu_ledger`, `colab_public_api` |
| 自动关机、保活与守护 | `colab_watchdog`, `colab_runtime_keepalive`, `colab_daemon` |
| 后台任务 | `colab_job_start`, `colab_job_logs`, `colab_job_stop` |
| 自动抢卡与卡池租约 | `colab_web_sniper`, `colab_sniper_start`, `colab_sniper_status`, `colab_sniper_stop`, `colab_gpu_lease` |
| SSH 与端口转发 | `colab_ssh_config`, `colab_port_forward` |
| 代码执行与安装 | `run_colab_code`, `run_colab_shell`, `run_colab_notebook`, `install_colab_packages` |
| 文件与 Google Drive | `mount_colab_drive`, `colab_list_files`, `colab_upload_file`, `colab_download_file`, `colab_delete_file` |
| 实例管理 | `create_colab_runtime`, `inspect_colab_runtime`, `restart_colab_kernel`, `interrupt_colab_kernel`, `stop_colab_runtime`, `get_colab_web_url` |
| 仅面板内部工具（`app`） | `app_auth`, `app_secrets`, `app_settings`, `app_proxy`, `app_web_bridge`, `app_console_job`, `app_upload_file`, `app_file_editor`, `app_terminal` |

详细参数说明见 [MCP 工具参考](https://hyosungsink.github.io/Antigravity-ColabHub/reference/mcp-tools)。

## 本地开发

```bash
# 服务端测试
uv --directory server sync --extra dev
uv --directory server run pytest -v

# 编译前端面板
cd ui && npm install && npm run build

# 预览在线文档
cd docs && npm install && npm run docs:dev

# 打包发布 ZIP 与 SHA256SUMS
python3 scripts/package_release.py
```

## 开源协议与致谢

本项目基于 [MIT License](LICENSE) 开源，参考并整合了以下项目（详见 [NOTICE](NOTICE)）：
- [wanwandegit/antigravity-colab-monitor](https://github.com/wanwandegit/antigravity-colab-monitor)
- [cyscjl/agy-colab-panel](https://github.com/cyscjl/agy-colab-panel)
