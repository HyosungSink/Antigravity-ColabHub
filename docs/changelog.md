# 更新日志（Changelog）

## v1.2.0 — 全栈治理、零泄漏安全与零重启热重载

### 新增核心能力（P1）
- **零泄漏密钥保险库（Secrets Vault）**：OS Keychain 加密存储、`app_secrets` 严格 `visibility: ["app"]` 对 LLM 隐藏、建机与脱钩任务内存静默注入（不写云端磁盘），以及全链路输出与日志自动脱敏。
- **持久化消费账单（CU Ledger）**：落盘 `cu_ledger.json`，支持双轨 CU 核算、活跃计算 vs 闲置待机耗费拆分、停止原因记录、今日/7天/30天汇总及概览页 14 天堆叠 SVG 趋势图（新增 `colab_cu_ledger`）。
- **脱离 IDE 独立守护进程 + 零重启 MCP 热重载**：新增 `daemon.py`（`flock` 单实例锁、关 IDE 仍保活/熔断/记账、0 实例自动退出）与 `supervisor.py`（缓存 `initialize` 握手、热更新后无感切换并广播工具变更，不中断 SSH 隧道；新增 `colab_daemon`）。
- **单账号代理故障转移池与无 TUN 自动发现**：支持 `proxy_fallback_urls` 60 秒异常熔断自动切换，并在无 TUN 且无系统代理时毫秒级自动发现本机 Clash 端口（`auto_local` 临时态，端口关闭自动回退直连）。
- **Keep Plan 本机 Mac 拉回 + Drive FUSE 原地自愈**：支持未挂 Drive 时停机前将产物拉回本机目录；新增 `mount_colab_drive(action="heal")` 原地修复假死 FUSE 而不丢 GPU 显存。
- **CPU Watchdog 闲置判定修复**：无 `nvidia-smi` 的 CPU 实例自动退化检测 `/proc/stat` CPU 负载与本地 Jupyter kernel `busy` 状态。
- **路线 1 网页端抢卡与本地自动接管（Web Adopt Bridge + Chrome MV3 伴生扩展）**：新增 `server/web_sniper_bridge.py`、`colab_web_sniper` 工具与内置轻量扩展 `extension/`；通过 `127.0.0.1` 鉴权回环桥接兼容手动连接、`colab-gpu-grabber` 自定义 Webhook 与伴生扩展双向联动，网页抢到卡后自动执行 `_adopt_assignment()`、内存密钥注入、显存验收、挂 Watchdog 与 `init_script`，遇登录/人机验证严格自动暂停交由人工处理。
- **在线文档站点**：基于 VitePress 构建 PyTorch 文档风格 + Google Colab 配色的完整在线文档并接入 GitHub Pages 自动部署。

---

## v1.1.0 — 四大 P0 核心能力与代理引擎深度加固

### 新增核心能力（P0）
- **云端自动停机看门狗 & 成本硬熔断**：部署于 Colab VM 自身的自毁看门狗（关软件/合 Mac 仍生效、支持 `+2h` 续期与 Keep Plan 停机前同步）+ 本地 Spending Cap / Balance Floor 硬熔断（新增 `colab_watchdog`）。
- **脱钩后台长任务 + 0-Token 遥测**：支持突破 180s 超时的 VM 后台长任务、本地纯正则 `tqdm`/Epoch/Auto-ETA 解析、实时 SVG Loss 曲线与报错行高亮直达（新增 `colab_job_start` / `colab_job_logs` / `colab_job_stop`）。
- **进阶抢卡队列（Sniper）**：支持最低显存验收（防 A100 40G 降级）、多卡优先级回退队列、超时防重复开卡对账、预约定时开抢与抢后初始化脚本。
- **ControlMaster SSH & 本地端口转发**：多账号免 TUN OpenSSH `ProxyCommand` 桥接、Ed25519 自动密钥管理、单连接多路复用转发 TensorBoard / Gradio / vLLM / ComfyUI（新增 `colab_ssh_config` / `colab_port_forward`）。

### 代理引擎深度加固
- 修复 `https://` 上游代理双向转发，引入单线程 `SSL-Safe` 状态机解决 OpenSSL 并发安全与 `pending()` 死锁；
- 修正明文 HTTP 走 HTTP/HTTPS 上游代理改发绝对 URI；
- 补齐 `agy-powertools` 管道规范与 `proxyEnabled: false` 防误退让、跨协议扫描兜底、`AuthorizedSession` 外部切代理自动轮换及系统 TUN 路由检测。

---

## v1.0.0 — 首个正式融合版

- 融合 `antigravity-colab-monitor` 与 `agy-colab-panel` 核心能力：官方 `google-colab-cli` OAuth、macOS Keychain 多账号管理、三层动态费率、90 天 FIFO 过期估算、硬件与机房探针、流式控制台/文件/Drive 挂载、4 分钟后台保活、基础抢卡队列、零依赖免 TUN 代理与 SHA-256 校验热更新。
