# 更新日志

## v1.2.0

### 新增
- **浏览器抢卡与自动接管**：新增本地 `127.0.0.1` 桥接服务（`server/web_sniper_bridge.py`）、`colab_web_sniper` 工具和 Chrome / Edge MV3 伴生扩展（`extension/`）。兼容手动网页连接、`colab-gpu-grabber` 自定义 Webhook 与伴生扩展联动；接管后自动检查显存、注入钥匙串密钥、配置自动关机与初始化脚本，遇到登录或人机验证时暂停提醒人工处理。
- **系统钥匙串环境变量管理**：新增 `server/secrets_vault.py` 和仅面板可见的 `app_secrets` 工具，支持自动注入远端进程内存并对输出与日志脱敏。
- **历史 CU 账单**：新增 `server/cu_ledger.py` 与 `colab_cu_ledger`，持久化记录每次会话消耗、活跃/闲置拆分、结束原因，并在概览页展示近 14 天柱状图。
- **独立后台进程与热重载**：新增 `server/daemon.py`（使用 `flock` 单例锁，0 台活跃实例自动退出）、`server/supervisor.py` 与 `colab_daemon`，插件更新后无需重启 Antigravity。
- **备用代理切换与本地端口自动发现**：支持 `proxy_fallback_urls` 异常冷却 60 秒自动切换；未开 TUN 且未开系统代理时自动探测本地 Clash 等代理端口。
- **停机前拉回本机与 Drive FUSE 重挂**：Keep Plan 支持未挂 Drive 时直接下载产物到本机目录；新增 `mount_colab_drive(action="heal")` 修复假死挂载而不重启内核。
- **在线文档**：基于 VitePress 建立文档站点并接入 GitHub Pages 自动部署。

### 修复与安全加固
- 修复 `daemon.py` 与 `ssh_bridge.py` 的 `ColabEngine` 构造参数签名，并移除 `ssh_bridge.py` 建立连接后的 15 秒空闲读超时，防止长时 SSH 会话掉线。
- 收紧所有模型可见输出中的敏感信息脱敏：默认隐藏代理账号密码、本地桥接 Token 与 Webhook 地址，新增仅面板可见的 `app_web_bridge` 工具，禁止通过 URL `?token=` 传参鉴权。
- 密钥注入改用 `store_history=False` 独立执行路径，避免写入远端 IPython 历史数据库；修复 macOS Keychain 锁定时缓存空字典和日志脱敏过滤器递归问题，并保留已删/禁用密钥的进程期脱敏。
- 修复多账号场景下自动关机基线、`balance_floor_cu` 与 Drive 挂载状态串号问题；修复修改配置时覆盖原定关机截止时间以及 VM 端僵尸进程误判。
- 修复网页抢卡与后台抢卡的多项问题：基线查询失败时拒绝启动（避免误删已有实例）、新增 `POST /api/resume` 支持人机验证后双向恢复、修复显存校验调用方法名与拒绝后继续降级的问题、修复扩展 Shadow DOM 对话框检测与重复注入。
- 强化代理转发、文件传输与热更新安全：过滤 macOS 分流 VPN（`IFSCOPE`）误判、修复明文 HTTP 复用和 IPv6 绕过、禁止打包下载根文件系统 `/`、热更新强制要求 SHA-256 并校验每次重定向目标域名、限制解压体积并拒绝符号链接。
- 修复面板样式缺失的 CSS 变量、3 栏底部导航对齐、轮询竞态与账号切换后的状态残留。

## v1.1.0

### 新增
- **云端自动关机与费用上限**：新增 `server/watchdog.py` 与 `colab_watchdog`，支持定时关机、`+2h` 续期、闲置停机、余额下限、单次消费上限及停机前同步到 Drive。
- **后台长任务与本地日志解析**：新增 `server/detached_jobs.py` 和 `colab_job_start` / `colab_job_logs` / `colab_job_stop`，支持突破同步超时并在本地解析 tqdm、ETA、Loss 曲线和报错行。
- **抢卡队列增强**：增加最低显存检查、多卡顺位回退、超时对账防重复开卡、预约开始时间与抢后初始化脚本。
- **SSH 与端口转发**：新增 `server/ssh_bridge.py`、`server/ssh_tunnel.py`、`colab_ssh_config` 与 `colab_port_forward`，支持 `ControlMaster` 多路复用与免 TUN 代理。

### 修复
- 修复 `https://` 上游代理双向转发时的 OpenSSL 并发问题（改用单线程非阻塞循环）。
- 修复明文 HTTP 经代理转发时的请求格式、`agy-powertools` 禁用状态误识别以及系统 TUN 路由检测。

## v1.0.0

- 首个发布版本：复用 `google-colab-cli` 官方 OAuth 与系统钥匙串多账号存储、Antigravity MCP App 面板、实时用量/显存/机房/90 天过期监控、三层费率表、交互控制台、文件浏览器、Notebook 运行、Google Drive 挂载、4 分钟后台保活、基础抢卡队列、纯标准库代理转发与 SHA-256 校验更新。
