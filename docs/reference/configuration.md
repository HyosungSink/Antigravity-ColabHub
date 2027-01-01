# 配置项、数据目录与环境变量参考

## 数据目录与持久化文件

ColabHub 默认将所有运行时数据保存在 Antigravity 分配的 `${PLUGIN_DATA}` 目录（macOS/Linux 默认为 `~/.gemini/antigravity/plugin_data/colabhub/`）：

| 路径 | 用途 | 是否包含敏感明文 |
| :--- | :--- | :---: |
| `settings.json` | 偏好设置、费率校准缓存、看门狗策略、代理配置、密钥掩码元数据 | ❌ 否（原子写 `os.replace`） |
| `cu_ledger.json` | 持久化 CU 消费账单流水与活跃会话核算状态 | ❌ 否 |
| `detached_jobs.json` | 云端脱钩长任务注册表与最新 0-Token 遥测缓存 | ❌ 否 |
| `accounts/<hash>/sessions.json` | 按账号隔离的 Colab 会话状态（Endpoint / Kernel ID） | ⚠️ 仅短期代理令牌 |
| `ssh/id_ed25519` (+ `.pub`) | 自动生成的专用 Ed25519 SSH 密钥（权限 `0600`） | 🔐 私钥（仅限本机用户读） |
| `ssh/cm-<hash>.sock` | OpenSSH `ControlMaster` 复用 Socket（过长路径自动回退 `/tmp/ch-ssh-<uid>/`） | ❌ 否 |
| `daemon.pid` / `daemon.lock` / `daemon_status.json` | 独立守护进程单实例锁、PID 与心跳状态 | ❌ 否 |
| `reload.trigger` | `supervisor.py` 零重启热重载触发信号文件 | ❌ 否 |
| `logs/colabhub.log` / `logs/daemon.log` | 保活、看门狗、抢卡、SSH 与守护进程运行日志（已自动脱敏） | ❌ 否 |

### 系统凭据库（OS Keychain）槽位

| Keyring Service 名 | 存储内容 |
| :--- | :--- |
| `colabhub-accounts` | Google Colab 官方 OAuth 凭据（按账号 ID 隔离加密存储） |
| `colabhub-secrets` | 零泄漏密钥保险库用户自定义环境变量明文（仅 `app_secrets` 可写，对 LLM 不可见） |

---

## `settings.json` 核心配置项

| 字段 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `keep_alive_enabled` | `bool` | `true` | 是否默认开启 4 分钟防断连静默保活 |
| `poll_interval_seconds` | `int` | `15` | 面板自动刷新间隔（`0 / 15 / 30 / 60` 秒） |
| `default_accelerator` | `str` | `"CPU"` | 新建服务器默认硬件规格 |
| `auto_check_updates` | `bool` | `true` | 启动时静默检查 GitHub Release 新版本 |
| `balance_floor_cu` | `float` | `0.0` | 账户余额底线硬熔断阈值（`0` 表示关闭） |
| `default_spending_cap_cu` | `float` | `0.0` | 默认单次会话消费上限（`0` 表示不限） |
| `default_keep_paths` | `str` | `""` | 默认停机前同步路径（逗号分隔） |
| `default_keep_dest_dir` | `str` | `"/content/drive/MyDrive/colabhub_keep"` | Keep Plan 云端 Drive 同步目录 |
| `default_keep_local_dir` | `str` | `""` | Keep Plan 本机 Mac 拉回目录（免挂 Drive） |
| `proxy_auto_discover` | `bool` | `true` | 无 TUN 且无系统代理时自动发现本机 Clash 端口（`auto_local`） |
| `proxy_enabled` | `bool` | `false` | 是否启用固定独立免 TUN 代理 |
| `proxy_url` | `str` | `""` | 主独立代理地址（`http://`、`https://`、`socks5://`、`socks5h://`） |
| `proxy_fallback_urls` | `str` | `""` | 备用代理故障转移池（逗号分隔，自动 60s 熔断切换） |
| `proxy_bypass` | `str` | `"localhost,127.0.0.1,::1"` | 绕过代理规则（支持通配符、CIDR、端口规则） |
| `pricing_url` | `str` | `""` | 自定义远端费率 JSON（留空用默认源，填 `off` 禁用远端同步） |
| `idle_alert_minutes` | `int` | `20` | 关闭保活时的闲置提醒阈值（分钟） |
| `low_balance_threshold` | `float` | `20.0` | 低余额预警阈值（CU） |
| `console_history_limit` | `int` | `10` | 控制台持久化历史条数（`1–50`） |

---

## 支持的环境变量

| 环境变量 | 说明 |
| :--- | :--- |
| `COLABHUB_DATA_DIR` | 覆盖默认持久化数据目录（也可通过 `--data-dir` 传入） |
| `COLABHUB_APP_HTML` | 开发调试时指定自定义 `dashboard.html` 路径，免重打包即时生效 |
| `COLABHUB_SUPERVISED` | 由 `supervisor.py` 自动注入为 `"1"`，启用零重启热重载 |
| `AGY_POWERTOOLS_PROXY_SPEC` | `agy-powertools` 注入的免 TUN 规范（支持 `<url>\|<bypass>` 格式，ColabHub 自动退让） |
| `HTTPS_PROXY` / `HTTP_PROXY` / `NO_PROXY` | 启动前外部注入的代理环境变量（优先级高于内置独立代理，启动后由认证回环中继接管） |
