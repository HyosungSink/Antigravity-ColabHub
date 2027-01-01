# 系统架构与安全设计

## 总体架构分层

```text
┌─────────────────────────────────────────────────────────────────────────────┐
│                        Google Antigravity Host                              │
│   ┌───────────────────────────────┐     ┌────────────────────────────────┐  │
│   │ Native MCP App UI (Webview)   │     │ AI Agent (LLM Tool Calls)      │  │
│   │ ui://colabhub/dashboard.html  │     │ 31 MODEL_AND_APP tools         │  │
│   │ 37 tools (含 6 个 app_* 工具)  │     │ (无法访问 app_auth/app_secrets) │  │
│   └───────────────┬───────────────┘     └───────────────┬────────────────┘  │
└───────────────────┼─────────────────────────────────────┼───────────────────┘
                    └──────────────────┬──────────────────┘
                                       ▼ MCP JSON-RPC (stdio)
                     ┌──────────────────────────────────────┐
                     │ supervisor.py (Zero-Restart Hot-Swap)│
                     └─────────────────┬────────────────────┘
                                       ▼
                     ┌──────────────────────────────────────┐
                     │ server.py (FastMCP Server)           │
                     │ • auth_adapter   • proxy_tunnel      │
                     │ • watchdog       • cu_ledger         │
                     │ • detached_jobs  • sniper            │
                     │ • ssh_tunnel     • drive_mount       │
                     │ • secrets_vault  • updater           │
                     └──────┬───────────────────┬───────────┘
                            │                   │
       ┌────────────────────▼─────┐    ┌────────▼────────────────────────┐
       │ daemon.py (独立后台守护)  │    │ LoopbackProxyRelay (127.0.0.1)  │
       │ 关 IDE 仍保活/熔断/记账   │    │ 6 级路由 + 故障转移 + SSL-Safe  │
       └──────────────────────────┘    └────────┬────────────────────────┘
                                                │ HTTPS / WSS / SSH-WS
                                                ▼
                     ┌──────────────────────────────────────┐
                     │ Google Colab Cloud VM                │
                     │ • Jupyter Kernel + Contents API      │
                     │ • /tmp/colabhub_jobs/<job_id>/       │
                     │ • /tmp/colabhub_watchdog/watchdog.py │
                     │ • /colab/ssh (ControlMaster 多路复用)│
                     │ • /content/drive (FUSE + 原地自愈)    │
                     └──────────────────────────────────────┘
```

---

## 服务端模块职责树

```text
server/
├── supervisor.py       # Stdio Hot-Swap Supervisor（~150ms 零重启热重载）
├── daemon.py           # 脱离 IDE 独立守护进程（flock 单实例 + 0 实例自退）
├── server.py           # FastMCP 服务入口、37 个工具注册与快照聚合
├── auth_adapter.py     # 官方 google-colab-cli OAuth + OS Keychain 多账号封装
├── secrets_vault.py    # OS Keychain 密钥保险库、静默内存注入与输出脱敏
├── proxy_tunnel.py     # 零依赖纯 Python 6 级免 TUN 代理、故障转移池、SSL-Safe 管道与 RFC 6455 WS
├── proxy_detect.py     # macOS/Win/Linux/WSL 系统代理、TUN 路由与本地端口扫描
├── watchdog.py         # 云端 VM 自毁看门狗、+2h 续期、成本硬熔断与 Keep Plan 双轨同步
├── cu_ledger.py        # 持久化双轨 CU 消费账单与活跃/闲置统计
├── detached_jobs.py    # 云端脱钩长任务托管与 0-Token tqdm/Loss/Auto-ETA/报错解析
├── sniper.py           # 进阶抢卡（Min VRAM 防降级、优先级回退、防重复开卡、预约、初始化）
├── ssh_bridge.py       # 多账号免 TUN OpenSSH ProxyCommand 桥接与 Ed25519 自动密钥
├── ssh_tunnel.py       # 单连接 ControlMaster 管理器与多路复用本地端口转发
├── drive_mount.py      # Google 官方 credentials-propagation Drive 挂载与 FUSE 原地自愈
├── keepalive.py        # 4 分钟静默 WebSocket 保活调度器
├── runtime_manager.py  # 实例生命周期、硬件/机房探针与内核管理
├── kernel_executor.py  # 同步 Python/Bash/Notebook 执行引擎
├── file_transfer.py    # 云端单文件与整目录同步传输
├── pricing.py          # 三层动态费率表（实测自动校准 > 远端 > 内置）
├── renewal.py          # 90 天 FIFO 滚动过期估算
├── alerts.py           # 90 分钟闲置倒计时与低余额预警
└── updater.py          # 白名单域名 + SHA-256 + Zip Slip + 脏 Git 保护热更新器
```

---

## 安全与隐私边界设计

1. **严格的 `visibility: ["app"]` 权限隔离**
   - `app_auth`、`app_secrets`、`app_proxy`、`app_settings` 等涉及 OAuth 授权码、密钥明文、代理凭证与热更新覆写的工具全部仅对原生面板可见，彻底隔离于 LLM 决策链之外。
2. **零明文落盘与全链路输出脱敏**
   - OAuth Refresh Token 与用户自定义密钥均加密存于 macOS Keychain / 系统凭据库；远端执行注入只驻留进程内存；`scrub_secrets()` 对所有返回值与本地日志做明文掩码。
3. **进程内认证回环代理防本机未授权借用**
   - `LoopbackProxyRelay` 仅绑定 `127.0.0.1`，并强制校验每进程随机生成的 128-bit Basic Token（未认证请求直接返回 `HTTP 407`）。
4. **热更新四重安全门禁**
   - 下载与重定向 URL 严格校验 GitHub 官方白名单域名；
   - 强制校验发布包 `SHA256SUMS` 摘要（不匹配立即拦截并清除缓存）；
   - 解压前逐项校验防止 Zip Slip 路径穿越；
   - 检测到未提交 Git 脏工作区时拒绝覆写，保护开发者本地修改。
5. **原子写盘防配置损坏**
   - `settings.json`、`cu_ledger.json`、`detached_jobs.json` 全部通过同目录临时文件 + `fsync` + `os.replace` 原子写入，防止并发或异常断电导致 JSON 损坏。
