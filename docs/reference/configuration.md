# 配置与数据目录

## 数据目录

运行时数据默认存放在 `~/.gemini/antigravity/plugin_data/colabhub/`（可通过 `--data-dir` 或 `COLABHUB_DATA_DIR` 修改）：

| 文件 | 用途 | 备注 |
| :--- | :--- | :--- |
| `settings.json` | 偏好设置、费率缓存、代理配置、关机默认值、密钥掩码元信息 | 原子写盘（`os.replace`） |
| `dashboard_cache.json` | 面板秒开 SWR 温快照缓存 | 打开面板即刻呈现上次快照，同时后台异步刷新云端最新状态 |
| `cu_ledger.json` | 历史 CU 消耗热缓存与活跃实例跟踪 | 保留最近 500 条热缓存；全量归档见 `logs/usage/sessions.jsonl` |
| `detached_jobs.json` | 后台任务元信息与最近解析结果 | 不含密钥明文 |
| `gpu_leases.json` | 多 Agent GPU 租约锁与 1–4 卡分片状态 | 支持 TTL 自动过期与防误杀校验 |
| `sniper_heatmap.json` | 近 7 天卡型 × 24h 放货命中热力统计 | 自动按滑动窗口清理旧样本 |
| `sniper_state.json` / `web_sniper_state.json` | 后台 API 抢卡与网页接管队列持久状态 | 热重载或关闭软件后支持无感恢复，不含敏感 Token |
| `drive_mounts.json` | 零浏览器 DriveFS 挂载元数据（含只读与跨账号配置） | `0600` 权限，仅存元数据不含 OAuth Token |
| `ssh_forwards.json` | 活跃 ControlMaster 本地端口转发持久列表 | 重载后优先无感接管已存活隧道 |
| `watchdog_runtime.json` | 跨进程共享的 60 秒关机预警与顺延状态 | 供主进程与独立守护进程同步 |
| `accounts/<hash>/sessions.json` | 按账号隔离的 Colab 会话缓存（Endpoint / Kernel ID） | 仅含短期代理令牌 |
| `ssh/id_ed25519` (+ `.pub`) | 自动生成的 SSH 密钥 | `0600` 权限，仅本机用户可读 |
| `ssh/cm-<hash>.sock` | OpenSSH `ControlMaster` Socket | 路径过长时自动回退到 `/tmp/ch-ssh-<uid>/` |
| `daemon.pid` / `daemon.lock` / `daemon_status.json` | 独立后台进程锁与状态 | 自动退出时清理 PID |
| `mcp_server.lock` / `sniper_worker.lock` | 主 MCP Server 存活锁与防重复抢卡进程锁 | 协调主进程与守护进程无缝接力交接 |
| `reload.trigger` | `supervisor.py` 热重载触发文件 | 写入后自动消费 |
| `logs/colabhub.log` / `logs/daemon.log` | 运行日志 | 已过滤密钥明文 |
| `logs/sniper/<CHIP>.jsonl` / `logs/sniper/all.jsonl` | 全型号芯片 API + 网页排队日志全量归档 | 支持按芯片检索、分页查阅与导出 `.log` |
| `logs/usage/sessions.jsonl` / `logs/usage/index.json` | 全量机器使用记录永久归档（零截断）与汇总索引 | 完整记录起止时间、活跃/闲置 CU、硬件峰值与停机原因 |
| `exports/` | 账单与日志导出目录 | 存放 `ledger_export` 生成的 CSV / JSON 及抢卡导出的 `.log` 文件 |

### macOS Keychain 条目

| Service 名称 | 存储内容 |
| :--- | :--- |
| `colabhub-accounts` | 各 Google 账号的 OAuth 凭据 |
| `colabhub-drive-accounts` | 零浏览器 Google DriveFS 授权凭据（Refresh Token 仅存本机，永不上云） |
| `colabhub-secrets` | 用户在设置页添加的环境变量明文 |

## `settings.json` 字段

| 字段 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `keep_alive_enabled` | `bool` | `true` | 是否开启 4 分钟后台保活 |
| `poll_interval_seconds` | `int` | `15` | 面板自动刷新间隔（`0 / 15 / 30 / 60` 秒） |
| `default_accelerator` | `str` | `"CPU"` | 新建实例时的默认机型 |
| `auto_check_updates` | `bool` | `true` | 启动时检查 GitHub Release |
| `api_backend` | `str` | `"auto"` | 无浏览器 API 分配引擎（`"auto"` / `"public"` / `"tunnel"`） |
| `ui_locale` | `str` | `""` | 面板界面语言（`"zh"` / `"en"`，留空时跟随 Antigravity 宿主语言） |
| `quiet_hours_enabled` | `bool` | `false` | 是否启用静默时段自动清场 |
| `quiet_hours_start` | `str` | `"02:00"` | 静默时段开始时间（24 小时制 `HH:MM`） |
| `quiet_hours_end` | `str` | `"07:00"` | 静默时段结束时间（24 小时制 `HH:MM`） |
| `hot_pool_focus` | `bool` | `true` | 抢卡动态热池开关（冷卡连空 12 轮自动降频为 1/3 轮） |
| `rsync_threshold_mb` | `int` | `16` | 上传/下载大文件自动切换 ControlMaster SSH `rsync` 的体积阈值（`1–1024` MB） |
| `balance_floor_cu` | `float` | `0.0` | 余额下限（`0` 为关闭） |
| `default_spending_cap_cu` | `float` | `0.0` | 默认单次会话消费上限（`0` 为不限） |
| `default_keep_paths` | `str` | `""` | 停机前默认备份的远端路径（逗号分隔） |
| `default_keep_dest_dir` | `str` | `"/content/drive/MyDrive/colabhub_keep"` | Drive 备份目录 |
| `default_keep_local_dir` | `str` | `""` | 本机拉回目录 |
| `proxy_auto_discover` | `bool` | `true` | 无 TUN 且无系统代理时自动探测本地端口 |
| `proxy_enabled` | `bool` | `false` | 是否启用固定独立代理 |
| `proxy_url` | `str` | `""` | 固定独立代理地址 |
| `proxy_fallback_urls` | `str` | `""` | 备用代理列表（逗号分隔） |
| `proxy_bypass` | `str` | `"localhost,127.0.0.1,::1"` | 绕过代理的地址规则 |
| `web_bridge_port` | `int` | `19731` | 网页抢卡本地桥接首选端口 |
| `web_bridge_token` | `str` | 自动生成 | 网页抢卡本地桥接 Token |
| `pricing_url` | `str` | `""` | 自定义远端费率 JSON 地址（填 `off` 禁用） |
| `idle_alert_minutes` | `int` | `20` | 关闭保活时的闲置提醒阈值（分钟） |
| `low_balance_threshold` | `float` | `20.0` | 低余额提醒阈值（CU） |
| `console_history_limit` | `int` | `10` | 控制台历史记录条数（`1–50`） |

## 环境变量

| 变量名 | 说明 |
| :--- | :--- |
| `COLABHUB_DATA_DIR` | 指定数据目录，覆盖默认路径 |
| `COLABHUB_APP_HTML` | 开发前端时直接指定本地 `dashboard.html` 路径 |
| `COLABHUB_SUPERVISED` | 由 `supervisor.py` 自动设为 `"1"` |
| `COLABHUB_LEGACY_TOOLS` | 设为 `"1"` / `"true"` 时额外注册旧版（v1.3 及以前）兼容别名工具 |
| `COLABHUB_DISABLE_AUTO_DAEMON` | 设为 `"1"` 时禁止抢卡启动时自动拉起独立后台守护进程（测试/受控环境常用） |
| `COLABHUB_DISABLE_NOTIFICATIONS` | 设为 `"1"` 时静默关闭全部 macOS 系统桌面通知弹窗 |
| `AGY_POWERTOOLS_PROXY_SPEC` | `agy-powertools` 传入的代理规范（`<url>\|<bypass>`），自动识别 |
| `HTTPS_PROXY` / `HTTP_PROXY` / `NO_PROXY` | 外部进程代理环境变量 |
