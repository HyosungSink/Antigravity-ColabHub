# 架构说明

## 进程与数据流

```text
Antigravity Host
 ├── Native MCP App UI (ui://colabhub/dashboard.html, 全部 24 个工具)
 └── AI Agent (15 个模型可见工具，无法访问 app_* 内部工具)
        │ MCP JSON-RPC (stdio)
        ▼
 supervisor.py (保持 stdio 连接，按需重启 server.py)
        │
        ▼
 server.py (FastMCP Server)
  ├── daemon.py                 独立后台进程（关闭 IDE 后继续保活、费用检查与记账）
  ├── web_sniper_bridge.py      127.0.0.1:19731（接收浏览器扩展与 Webhook）
  └── LoopbackProxyRelay        127.0.0.1:<随机端口>（统一处理代理与 NO_PROXY）
        │ HTTPS / WSS / /colab/ssh
        ▼
 Google Colab VM
  ├── Jupyter Kernel & Contents API
  ├── /tmp/colabhub_jobs/<job_id>/
  ├── /tmp/colabhub_watchdog/watchdog.py
  ├── /colab/ssh (OpenSSH ControlMaster 复用)
  └── /content/drive (Google Drive FUSE)
```

## 目录结构

```text
server/
├── supervisor.py         stdio 监督进程，支持热重载 server.py
├── daemon.py             独立后台守护进程（单实例文件锁 + 空闲自动退出）
├── server.py             MCP App 内部工具（app_*）与状态聚合入口
├── agent_tools.py        15 个模型可见的整合 Agent MCP 工具实现
├── legacy_tools.py       可选开启的旧版工具兼容别名（COLABHUB_LEGACY_TOOLS=1）
├── settings.py           配置持久化、跨进程文件锁、多账号索引与原子写盘
├── formatters.py         紧凑/详细摘要与执行结果文本格式化
├── notifications.py      macOS 系统通知封装（带环境静音与参数安全转义）
├── auth_adapter.py       OAuth 流程与 macOS Keychain 多账号存储
├── secrets_vault.py      macOS Keychain 环境变量管理、内存注入与输出脱敏
├── public_api.py         官方 Colab Public API (v1beta/runtimes) 异步 :wait 客户端
├── quota_project.py      免 gcloud 自动创建免费 GCP 配额项目与 API 启用
├── gpu_leases.py         多 Agent GPU 租约锁与 1–4 卡分片协调
├── proxy_tunnel.py       标准库 HTTP/HTTPS/SOCKS5/WebSocket 转发与备用代理切换
├── proxy_detect.py       系统代理、TUN 路由与本地端口探测
├── watchdog.py           云端自动关机脚本部署、静默时段、60 秒预警与停机前备份
├── cu_ledger.py          历史 CU 消耗记录与活跃/闲置拆分
├── detached_jobs.py      云端后台任务管理与本地正则日志解析
├── console_jobs.py       控制台异步执行任务队列与中断控制
├── web_sniper_bridge.py  浏览器抢卡自动接管、Webhook 与 Chrome 扩展本地桥接
├── sniper.py             后台轮询抢卡、动态热池、显存检查、超时对账与 429 退避
├── sniper_heatmap.py     近 7 天按卡型 × 24h 放货命中热力统计与智能错峰窗口
├── sniper_logs.py        全型号芯片排队日志 JSONL 全量持久化、检索与导出
├── ssh_bridge.py         OpenSSH ProxyCommand 桥接与 Ed25519 密钥管理
├── ssh_tunnel.py         ControlMaster 管理与本地/反向端口转发
├── terminal_pty.py       内嵌 xterm.js 交互式 SSH 终端的本地 PTY 管理器
├── drive_creds.py        零浏览器 DriveFS 授权、macOS Keychain 存储与短时 Token 签发
├── drive_mount.py        零浏览器 DriveFS（反向 SSH/内存推送、只读、跨账号）与 FUSE 修复
├── drive_cleanup.py      Colab Notebooks 空白 Untitled*.ipynb 严格校验与安全移入回收站
├── keepalive.py          4 分钟后台保活调度
├── colab_engine.py       核心运行引擎装配（组合实例管理、执行器与文件传输）
├── engine_utils.py       远端路径规范化、内核无历史执行与硬件规格解析
├── runtime_manager.py    实例创建、接管、硬件探测与内核管理
├── kernel_executor.py    同步 Python/Bash/Notebook 执行
├── file_transfer.py      文件与目录上传下载（大文件自动走 ControlMaster SSH rsync）
├── pricing.py            实测/远端/内置三层费率目录
├── renewal.py            90 天过期时间估算
├── alerts.py             闲置与低余额提示
└── updater.py            GitHub Release 检查、SHA-256 校验与更新安装

extension/                Chrome / Edge MV3 伴生扩展（网页抢卡）
ui/                       TypeScript + esbuild 单文件 MCP App 前端
docs/                     VitePress 在线文档
```

## 安全设计要点

- **前端/模型工具隔离**：涉及 OAuth 授权、用户密钥、代理配置、内嵌终端、文件编辑与更新安装的 9 个 `app_*` 工具设置了 `visibility: ["app"]`，不会暴露给模型。
- **凭据不落明文**：OAuth Token 和用户自定义环境变量保存在 macOS Keychain；远端执行时只注入进程内存，并在返回输出和写日志前替换已知明文。
- **本地服务隔离**：回环代理和网页抢卡桥接都只绑定 `127.0.0.1`。回环代理要求每次请求的 Basic 认证令牌，网页桥接校验随机 Token 并限制 CORS 来源为浏览器扩展与 `colab.research.google.com`。
- **更新校验**：插件更新只允许下载 GitHub 官方域名下的发布包，校验 `SHA256SUMS`、检查压缩包内路径穿越，并在检测到 Git 未提交修改时拒绝覆盖。
- **原子写入**：持久化 JSON 文件都先写临时文件再 `fsync` + `os.replace`，避免中途退出写坏配置。
