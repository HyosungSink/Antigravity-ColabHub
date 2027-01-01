# MCP 工具参考

`colabhub_hub` 服务共注册了 **43 个 MCP 工具**：34 个供 Agent 和面板共同使用（`["model", "app"]`），9 个仅限面板内部使用（`["app"]`）。

::: info 工具前缀
在 Antigravity 中调用时，工具名会自动加上服务前缀 `colabhub_hub_`（最长 36 字符，满足 64 字符限制）。下面统一列出注册时的短名称。
:::

## 面板、账号与账单

### `open_colabhub` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">open_colabhub() -> Snapshot</div>

打开 ColabHub 控制面板并返回当前状态快照。

### `get_colab_status` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">get_colab_status(refresh_pricing=False, check_update=False, account="", all_accounts=False) -> Snapshot</div>

| 参数 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `refresh_pricing` | `bool` | `False` | 强制重新拉取远端费率表 |
| `check_update` | `bool` | `False` | 检查 GitHub Releases 是否有新版本 |
| `account` | `str` | `""` | 指定查询的账号邮箱或备注名，留空用当前账号 |
| `all_accounts` | `bool` | `False` | 同时刷新其余已登录账号的余额和活跃实例数 |

### `colab_accounts_switch` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_accounts_switch(account="") -> AccountsOverview</div>

`account` 为空时列出所有已登录账号；传入邮箱或备注名时切换当前激活账号。

### `set_billing_day` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">set_billing_day(day_of_month, monthly_grant_units=0, account="") -> Snapshot</div>

设置每月计算单元发放日（`1–31`，传 `0` 恢复自动检测）及月度额度，用于估算 90 天过期时间。

### `colab_cu_ledger` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_cu_ledger(days=14, account="") -> CuLedgerSummary</div>

返回消费账单汇总：今日 / 7 天 / 30 天用量、活跃与闲置拆分、按天趋势数组以及最近会话流水。

### `colab_public_api` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_public_api(action="status", backend="auto", project_id="", account="")</div>

管理官方 Colab Public API (`v1beta/runtimes`) 与免 `gcloud` 免费 GCP 配额项目：

| 参数 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `action` | `"status" \| "init_quota_project" \| "check_specs" \| "set_backend" \| "reset_quota_project"` | `"status"` | 查看状态、自动发现/创建免费配额项目并启用 `colaboratory.googleapis.com`、预检 `/v1beta/runtimespecs`、切换分配引擎或重置配额项目 |
| `backend` | `"auto" \| "public" \| "tunnel"` | `"auto"` | `action="set_backend"` 时生效 |
| `project_id` | `str` | `""` | 可选，显式指定已有的 GCP 项目 ID |
| `account` | `str` | `""` | 指定目标账号，留空使用当前账号 |

### `colab_gpu_lease` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_gpu_lease(action="list", endpoint_or_name="", owner="", shard_index=1, shard_total=1, preferred_hardware="", note="", ttl_minutes=120, force=False, account="")</div>

多 Agent 共享卡池租约协调与 1–4 卡分片锁，防止并发子 Agent 误停或重启正在使用的 GPU：

| 参数 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `action` | `"list" \| "acquire" \| "renew" \| "release" \| "claim_shard"` | `"list"` | 查看租约、加锁、续期、释放或按分片领取可用卡 |
| `endpoint_or_name` | `str` | `""` | 目标实例名或 Endpoint ID |
| `owner` | `str` | `""` | 租约持有者标识（如子 Agent ID 或 `"dashboard-user"`） |
| `shard_index` / `shard_total` | `int` | `1` / `1` | 分片编号与总分片数（支持 `1–4` 卡分片） |
| `preferred_hardware` | `str` | `""` | `claim_shard` 时优先匹配的硬件机型 |
| `ttl_minutes` | `int` | `120` | 租约有效期（分钟），超时自动过期释放 |
| `force` | `bool` | `False` | 强制抢占或释放他人持有的租约 |

## 自动关机、保活与守护进程

### `colab_watchdog` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_watchdog(action="status", session="", account="", max_runtime_minutes=None, idle_stop_minutes=None, extend_hours=2.0, snooze_minutes=30, spending_cap_cu=None, balance_floor_cu=None, keep_paths=None, keep_dest_dir=None, keep_local_dir=None)</div>

| 参数 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `action` | `"status" \| "configure" \| "extend" \| "cancel_shutdown" \| "disable"` | `"status"` | 查看、配置、延长、取消即将执行的关机（缓冲顺延）或关闭 |
| `session` | `str` | `""` | 目标实例名或 Endpoint ID |
| `account` | `str` | `""` | 目标账号邮箱或备注名，跨账号取消 60 秒关机预警时可显式传入 |
| `max_runtime_minutes` | `int \| None` | `None` | 最长运行时长（分钟，`0` 表示不限） |
| `idle_stop_minutes` | `int \| None` | `None` | 闲置自动停机时长（分钟） |
| `extend_hours` | `float` | `2.0` | `action="extend"` 时顺延的小时数 |
| `snooze_minutes` | `int` | `30` | `action="cancel_shutdown"` 时取消关机并顺延的分钟数（`5–240`） |
| `spending_cap_cu` | `float \| None` | `None` | 单次会话消费上限（CU，`0` 表示不限） |
| `balance_floor_cu` | `float \| None` | `None` | 账户余额下限（CU，触及后停止付费卡） |
| `keep_paths` | `str \| None` | `None` | 停机前需要备份的远端路径（逗号分隔） |
| `keep_dest_dir` | `str \| None` | `None` | 云端 Drive 备份目录 |
| `keep_local_dir` | `str \| None` | `None` | 停机前拉回本机的目录路径 |

### `colab_runtime_keepalive` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_runtime_keepalive(enabled=None, trigger=True, account="")</div>

开关 4 分钟后台保活，或者立即执行一次保活心跳。

### `colab_daemon` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_daemon(action="status", interval_seconds=240)</div>

| `action` | 说明 |
| :--- | :--- |
| `"status"` | 查看独立后台进程 PID、巡检次数及是否在 Supervisor 下运行 |
| `"start"` | 启动独立后台进程（0 台活跃实例连续 3 轮后自动退出） |
| `"stop"` | 停止独立后台进程 |
| `"reload"` | 触发 `supervisor.py` 热重载 `server.py` |

## 后台任务

### `colab_job_start` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_job_start(code="", command="", file_path="", label="", session="", accelerator="", high_mem=False, auto_create=True, auto_stop_on_complete=False, account="")</div>

在 Colab 虚拟机 `/tmp/colabhub_jobs/<job_id>/` 启动独立后台进程并立即返回 `job_id`。支持传入 Python 代码、Shell 命令或本地文件路径。

### `colab_job_logs` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_job_logs(job_id="", tail_lines=120, offset_bytes=0, account="")</div>

`job_id` 留空时列出任务列表；传入 `job_id` 时返回脱敏后的日志片段以及本地解析出的进度、ETA、Loss 序列和报错行号。

### `colab_job_stop` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_job_stop(job_id, account="")</div>

向云端任务进程组发送 `SIGTERM`（1.5 秒后仍存活则发送 `SIGKILL`），不停止虚拟机。

## 自动抢卡

### `colab_web_sniper` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_web_sniper(action="status", accelerator="A100", fallback_accelerators="", high_mem=False, min_vram_gb=0.0, auto_reject_low_vram=False, poll_interval=8, extension_interval=30, account="", session_name="", start_at="", init_script="", max_runtime_minutes=None, idle_stop_minutes=None, spending_cap_cu=None, keep_paths="", keep_dest_dir="", keep_local_dir="")</div>

管理浏览器抢卡监听和本地 `127.0.0.1` Webhook / Chrome 扩展桥接。

| 参数 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `action` | `"status" \| "start" \| "stop" \| "adopt_now" \| "resume" \| "rotate_token"` | `"status"` | 查看状态、开始/停止监听、立即接管已有网页实例、验证后继续、轮换本地 Token |
| `accelerator` / `fallback_accelerators` | `str` | `"A100"` / `""` | 同步给自带扩展的目标机型与顺位 |
| `min_vram_gb` / `auto_reject_low_vram` | `float` / `bool` | `0.0` / `False` | 接管后检查真实显存；开启 `auto_reject_low_vram=True` 时显存不够会自动释放重试 |
| `max_runtime_minutes` / `idle_stop_minutes` / `spending_cap_cu` | `int \| float \| None` | `None` | 接管后自动应用的关机与费用限制 |
| `init_script` | `str` | `""` | 接管并通过显存检查后自动在后台执行的初始化命令 |

### `colab_sniper_start` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_sniper_start(accelerator, high_mem=False, interval=30, account="", session_name="", fallback_accelerators="", min_vram_gb=0.0, accounts="", start_at="", init_script="")</div>

| 参数 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `accelerator` | `str` | 必填 | 首选机型：`CPU` / `T4` / `L4` / `A100` / `G4` / `H100` / `V5E1` / `V6E1` |
| `fallback_accelerators` | `str` | `""` | 逗号分隔的顺位备选列表（如 `"A100,L4,T4:highmem"`） |
| `min_vram_gb` | `float` | `0.0` | 最低显存要求（GB），不达标则释放重抽 |
| `interval` | `int` | `30` | 基础轮询间隔（`15–300` 秒，遇到 429 自动退避） |
| `start_at` | `str` | `""` | 预约开始时间（`HH:MM` 或 ISO 8601） |
| `init_script` | `str` | `""` | 抢到并通过显存检查后自动执行的命令 |
| `accounts` | `str` | `""` | 多账号轮询（`"all"` 或逗号分隔列表） |

### `colab_sniper_status` / `colab_sniper_stop` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_sniper_status() · colab_sniper_stop()</div>

查询后台轮询抢卡的当前状态与最近 60 条日志，或停止排队。

## SSH 与端口转发

### `colab_ssh_config` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_ssh_config(session="", account="", identity="", write_ssh_config=False, force=False)</div>

生成 `ssh` 连接命令和 `~/.ssh/config` 片段。`write_ssh_config=True` 时写入 `~/.ssh/config`；`force=True` 时先清理云端残留 `sshd` 会话。

### `colab_port_forward` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_port_forward(action="list", remote_port=None, local_port=None, session="", account="", label="", force=False)</div>

通过单条 `ControlMaster` 隧道管理本地端口转发（`action`: `"list" | "start" | "stop" | "stop_all"`）。

## 实例控制、代码执行、文件与 Drive

| 工具名 | 主要参数 | 说明 |
| :--- | :--- | :--- |
| `create_colab_runtime` | `accelerator="CPU", name="", high_mem=False, init_kernel=True, work_dir="", packages=None, env=None, startup_code="", account=""` | 申请新实例、初始化内核并探测硬件信息 |
| `inspect_colab_runtime` | `session="", account=""` | 探测 GPU 型号/显存/温度/利用率、内存、磁盘、GCP 区域和 CUDA/PyTorch 版本 |
| `stop_colab_runtime` | `endpoint_or_name, account="", owner="", force=False` | 停止并释放实例（受多 Agent 租约保护，传匹配 `owner` 或 `force=True` 解锁） |
| `restart_colab_kernel` | `session="", account="", owner="", force=False` | 重启远端 Python 内核（受多 Agent 租约保护） |
| `interrupt_colab_kernel` | `session="", account=""` | 发送 `SIGINT` 中断当前同步执行 |
| `get_colab_web_url` | `session="", account=""` | 获取在浏览器打开同一实例的 Colab 链接 |
| `run_colab_code` | `code="", file_path="", session="", accelerator="", auto_create=True, auto_stop=False, timeout=180, save_images_dir="", env=None` | 同步执行 Python/IPython 代码或本地 `.py` 文件 |
| `run_colab_shell` | `command, session="", accelerator="", auto_create=True, auto_stop=False, timeout=180, cwd=""` | 同步执行远端 Bash 命令 |
| `run_colab_notebook` | `notebook_path, in_place=True, output_path="", cell_indices=None, stop_on_error=True, auto_stop=False` | 逐格运行本地 `.ipynb` 并写回输出 |
| `install_colab_packages` | `packages=None, requirements_file="", session="", timeout=300` | 安装 Python 包（优先使用 `uv pip`） |
| `colab_list_files` | `path="/content", session="", account=""` | 列出远端目录内容 |
| `colab_upload_file` | `local_path, remote_path="", session="", account="", use_rsync=None` | 上传本地文件或目录（大文件自动走 ControlMaster SSH `rsync` 断点续传） |
| `colab_download_file` | `remote_path, local_path="", session="", account="", use_rsync=None` | 下载远端文件或目录（大文件/目录自动走 SSH `rsync` 断点续传） |
| `colab_delete_file` | `remote_path, session="", account=""` | 删除远端文件 |
| `mount_colab_drive` | `action="start"\|"confirm"\|"status"\|"cancel"\|"heal", session="", job_id="", mount_path="/content/drive"` | 挂载 Google Drive，或用 `action="heal"` 修复失效的 FUSE 挂载 |

## 仅面板可用工具（App Only）

以下 9 个工具只暴露给面板前端，不会出现在模型的工具列表中：

| 工具名 | 说明 |
| :--- | :--- |
| `app_auth` <span class="api-badge api-badge-app">App Only</span> | OAuth 授权流程、账号重命名与退出登录 |
| `app_secrets` <span class="api-badge api-badge-app">App Only</span> | 读写 macOS Keychain 里的用户环境变量 |
| `app_settings` <span class="api-badge api-badge-app">App Only</span> | 修改偏好设置（含双语、静默时段、API 引擎、rsync 阈值）、检查与安装插件更新 |
| `app_proxy` <span class="api-badge api-badge-app">App Only</span> | 扫描本地代理、读取带认证代理原值、测试连通、保存代理配置 |
| `app_web_bridge` <span class="api-badge api-badge-app">App Only</span> | 获取或轮换本地 Web Bridge 完整鉴权 Token 与 Webhook URL |
| `app_console_job` <span class="api-badge api-badge-app">App Only</span> | 面板控制台流式输出的启动、轮询和中断 |
| `app_upload_file` <span class="api-badge api-badge-app">App Only</span> | 面板文件选择器上传小文件（20MB 以内） |
| `app_file_editor` <span class="api-badge api-badge-app">App Only</span> | 面板文件浏览器在线读写文本文件（带 SHA-256 冲突检查） |
| `app_terminal` <span class="api-badge api-badge-app">App Only</span> | 面板内嵌 `xterm.js` 交互式 SSH 终端的 PTY 生命周期管理 |
