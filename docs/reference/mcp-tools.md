# MCP 工具完整参考（38 Tools）

Antigravity-ColabHub 通过 `colabhub_hub` MCP 服务共暴露 **38 个工具**（32 个 `["model", "app"]` 工具可供 AI Agent 与面板共同调用，6 个 `["app"]` 工具严格仅限原生面板使用以隔离凭据与高危操作）。

::: info 命名空间规则
在 Antigravity 内部，所有工具自动带上插件前缀 `colabhub_hub_<tool_name>`（最长 36 字符，严格满足 ≤ 64 字符规范）。下文列出工具注册名与完整参数签名。
:::

---

## 一、面板、配额与账单（5 个）

### `open_colabhub` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">open_colabhub() → Snapshot</div>

打开原生 **ColabHub** MCP App 交互面板（右侧辅助栏或侧边栏），返回实时算力与实例快照。

### `get_colab_status` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">get_colab_status(refresh_pricing=False, check_update=False, account="", all_accounts=False) → Snapshot</div>

| 参数 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `refresh_pricing` | `bool` | `False` | 强制刷新远端费率 JSON 目录 |
| `check_update` | `bool` | `False` | 强制触发 GitHub Release 版本检测 |
| `account` | `str` | `""` | 指定查询的账号邮箱或别名（留空使用当前激活账号） |
| `all_accounts` | `bool` | `False` | 是否同时刷新其余已登录账号的余额与活跃实例摘要 |

### `colab_accounts_switch` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_accounts_switch(account="") → AccountsOverview</div>

`account` 留空时列出全部已登录账号及余额摘要；传入邮箱或别名时切换当前激活账号。

### `set_billing_day` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">set_billing_day(day_of_month, monthly_grant_units=0) → Snapshot</div>

设置当前账号每月 CU 发放日（`1–31`，传 `0` 恢复自动检测）与月度发放额度，用于精确推算 90 天 FIFO 过期批次。

### `colab_cu_ledger` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_cu_ledger(days=14, account="") → CuLedgerSummary</div>

返回持久化消费账单汇总：`today_cu`、`days_7_cu`、`days_30_cu`、`active_30_cu`、`idle_30_cu`、`idle_pct`、`daily_trend`（每日活跃/闲置双轨序列）与 `recent_sessions`（含停止原因）。

---

## 二、云端看门狗、守护进程与热重载（3 个）

### `colab_watchdog` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_watchdog(action="status", session="", account="", max_runtime_minutes=None, idle_stop_minutes=None, extend_hours=2.0, spending_cap_cu=None, balance_floor_cu=None, keep_paths=None, keep_dest_dir=None, keep_local_dir=None)</div>

| 参数 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `action` | `"status" \| "configure" \| "extend" \| "disable"` | `"status"` | 查看状态 / 部署策略 / 延长定时 / 关闭看门狗 |
| `session` | `str` | `""` | 目标实例名或 Endpoint ID |
| `max_runtime_minutes` | `int \| None` | `None` | 云端定时自停总时长（分钟，0=不限，关软件仍生效） |
| `idle_stop_minutes` | `int \| None` | `None` | 云端闲置自停时长（分钟，GPU 查利用率，CPU 查负载/kernel 状态） |
| `extend_hours` | `float` | `2.0` | `action="extend"` 时顺延小时数（默认 `+2h`） |
| `spending_cap_cu` | `float \| None` | `None` | 单次会话 CU 消费硬熔断上限（0=不限） |
| `balance_floor_cu` | `float \| None` | `None` | 账户 CU 余额硬熔断底线（触发后自动停止付费卡） |
| `keep_paths` | `str \| None` | `None` | 停机前自动备份的远端路径（逗号分隔，如 `/content/checkpoints`） |
| `keep_dest_dir` | `str \| None` | `None` | 云端同步目标目录（默认 `/content/drive/MyDrive/colabhub_keep`） |
| `keep_local_dir` | `str \| None` | `None` | 停机前自动拉回本机 Mac 的目录（未挂载 Drive 时同样生效） |

### `colab_runtime_keepalive` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_runtime_keepalive(enabled=None, trigger=True, account="")</div>

开关 4 分钟静默 WebSocket 保活（`idle` 发 `_agy_keepalive = 1`，`busy` 发 `kernel_info_request`），或立即触发一次心跳巡检。

### `colab_daemon` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_daemon(action="status", interval_seconds=240)</div>

| `action` | 说明 |
| :--- | :--- |
| `"status"` | 查看独立守护进程 PID、巡检次数及是否处于 `supervisor.py` 托管模式 |
| `"start"` | 启动脱离 Antigravity 生命周期的独立守护进程（0 实例连续 3 轮自动退出） |
| `"stop"` | 优雅停止独立守护进程 |
| `"reload"` | 触发 `supervisor.py` 执行 ~150ms 零重启无感热重载（不掉 SSH 隧道） |

---

## 三、脱钩后台长任务与 0-Token 遥测（3 个）

### `colab_job_start` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_job_start(code="", command="", file_path="", label="", session="", accelerator="", high_mem=False, auto_create=True, auto_stop_on_complete=False, account="")</div>

在 Colab VM `/tmp/colabhub_jobs/<job_id>/` 启动独立进程组后台任务，立即返回 `job_id`（绝不触发 180s 超时）。支持 Python 代码、Shell 命令或本地 `.py`/`.sh` 文件，并静默注入 Keychain 密钥。

### `colab_job_logs` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_job_logs(job_id="", tail_lines=120, offset_bytes=0, account="")</div>

`job_id` 留空时列出全部脱钩任务；传入 `job_id` 时拉取尾部或偏移增量日志，并在本地执行 **0-LLM-Token 遥测解析**（返回 `progress_pct`、`eta_human`、`latest_metrics`、`loss_series`、`error_lines` 及脱敏后的 `log_text`）。

### `colab_job_stop` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_job_stop(job_id, account="")</div>

向云端任务进程组发送 `SIGTERM`（1.5 秒后未退则 `SIGKILL`），完整终止训练及其 DataLoader 子进程而不销毁 VM。

---

## 四、抢卡队列：路线 1 网页接管与后台 CLI 抢卡（4 个）

### `colab_web_sniper` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_web_sniper(action="status", accelerator="A100", fallback_accelerators="", high_mem=False, min_vram_gb=0.0, auto_reject_low_vram=False, poll_interval=8, extension_interval=30, account="", session_name="", start_at="", init_script="", max_runtime_minutes=None, idle_stop_minutes=None, spending_cap_cu=None, keep_paths="", keep_local_dir="")</div>

路线 1 网页端抢卡与本地 `127.0.0.1` 鉴权 Webhook / Chrome MV3 伴生扩展桥接工具。走真实浏览器 Colab Web 原生分配权重，抢到后自动执行 `_adopt_assignment()`、内存注入密钥、真实显存验收、部署云端 Watchdog 并运行 `init_script`。

| 参数 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `action` | `"status" \| "start" \| "stop" \| "adopt_now" \| "resume" \| "rotate_token"` | `"status"` | 查看桥接/Webhook 状态、启动接管监听、停止、立即接管当前网页实例、人工验证后恢复、轮换本地 Token |
| `accelerator` / `fallback_accelerators` | `str` | `"A100"` / `""` | 同步给伴生扩展的目标卡型与顺位队列（如 `H100` + `"G4,A100"`） |
| `min_vram_gb` / `auto_reject_low_vram` | `float` / `bool` | `0.0` / `False` | 接管后显存验收阈值；仅当显式开启 `auto_reject_low_vram=True` 时自动释放降级卡继续等待 |
| `max_runtime_minutes` / `idle_stop_minutes` / `spending_cap_cu` | `int \| float \| None` | `None` | 接管后自动部署到该实例的云端看门狗与消费上限策略 |
| `init_script` | `str` | `""` | 接管并通过显存验收后自动以脱钩后台任务执行的初始化脚本 |

### `colab_sniper_start` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_sniper_start(accelerator, high_mem=False, interval=30, account="", session_name="", fallback_accelerators="", min_vram_gb=0.0, accounts="", start_at="", init_script="")</div>

| 参数 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `accelerator` | `str` | 必填 | 首选机型：`CPU` / `T4` / `L4` / `A100` / `G4` / `H100` / `V5E1` / `V6E1` |
| `fallback_accelerators` | `str` | `""` | 逗号分隔优先级回退队列（如 `"A100,L4,T4:highmem"`） |
| `min_vram_gb` | `float` | `0.0` | 最低显存验收下限（如 `80` 自动拒绝 40GB 降级 A100 并释放重抽） |
| `interval` | `int` | `30` | 基础轮询间隔（`15–300` 秒，遇 429 自动指数退避） |
| `start_at` | `str` | `""` | 预约开抢时间（`HH:MM` 或 ISO 8601） |
| `init_script` | `str` | `""` | 抢到并通过显存验收后自动以脱钩任务执行的初始化命令 |
| `accounts` | `str` | `""` | 可选多账号轮询（`"all"` 或逗号列表） |

### `colab_sniper_status` / `colab_sniper_stop` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_sniper_status() · colab_sniper_stop()</div>

查询抢卡进度、429 冷却、显存拦截次数、防重复开卡接管次数与最近 60 条滚动日志，或立即停止抢卡。

---

## 五、ControlMaster SSH 与本地端口转发（2 个）

### `colab_ssh_config` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_ssh_config(session="", account="", identity="", write_ssh_config=False, force=False)</div>

生成带 `ControlMaster` 复用与免 TUN `ssh_bridge.py` ProxyCommand 的完整 `ssh` 命令与 `~/.ssh/config` 块（自动保障 Ed25519 密钥）。`write_ssh_config=True` 时安全幂等写入 `~/.ssh/config`；`force=True` 时先清理云端僵尸 `sshd`。

### `colab_port_forward` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_port_forward(action="list", remote_port=None, local_port=None, session="", account="", label="", force=False)</div>

基于单条 OpenSSH `ControlMaster` 复用转发多个远端端口到 `127.0.0.1:<local_port>`（`action`: `"list" | "start" | "stop" | "stop_all"`）。

---

## 六、实例生命周期、同步执行、文件与 Drive（15 个）

| 工具名 | 关键参数 | 说明 |
| :--- | :--- | :--- |
| `create_colab_runtime` | `accelerator="CPU", high_mem=False, name="", work_dir="/content", packages=None, env=None, startup_code="", probe_specs=True` | 分配新实例、预热内核、静默注入密钥并探针硬件与机房 |
| `inspect_colab_runtime` | `session="", account=""` | 实时探针 GPU 型号/显存/温度/利用率、RAM、磁盘、GCP 地区与 CUDA/PyTorch |
| `stop_colab_runtime` | `endpoint_or_name, account=""` | 停止释放实例、自动结算 CU 账单并清理看门狗与 SSH 隧道 |
| `restart_colab_kernel` | `session="", account=""` | 重启远端 Python 内核清空显存/内存（保留 VM 与磁盘） |
| `interrupt_colab_kernel` | `session="", account=""` | 发送 `SIGINT` 中断当前同步执行（保留已加载变量） |
| `get_colab_web_url` | `session="", account=""` | 获取浏览器挂载同一实例的 Colab Web URL |
| `run_colab_code` | `code="", file_path="", session="", accelerator="", auto_create=True, auto_stop=False, timeout=180, save_images_dir="", env=None` | 同步执行 Python/IPython 或 `.py` 文件，输出自动脱敏 |
| `run_colab_shell` | `command, session="", accelerator="", auto_create=True, auto_stop=False, timeout=180, cwd=""` | 同步执行远端 Bash 命令 |
| `run_colab_notebook` | `notebook_path, in_place=True, output_path="", cell_indices=None, stop_on_error=True, auto_stop=False` | 逐 Cell 云端运行 `.ipynb` 并将结果与图像写回 |
| `install_colab_packages` | `packages, requirements_file="", session="", timeout=300` | 云端快速安装 Python 依赖（优先 `uv pip`） |
| `colab_list_files` | `remote_path="/content", session=""` | 列出远端目录文件与大小 |
| `colab_upload_file` | `local_path, remote_dir="/content", session=""` | 上传本机单文件或整目录到 Colab VM |
| `colab_download_file` | `remote_path, local_path="", session=""` | 下载云端文件或整目录（自动打包）到本机 |
| `colab_delete_file` | `remote_path, session=""` | 删除云端文件 |
| `mount_colab_drive` | `action="start"\|"confirm"\|"status"\|"cancel"\|"heal", session="", job_id="", mount_path="/content/drive"` | 官方协议挂载 Google Drive，或 `action="heal"` 原地自愈 FUSE 假死 |

---

## 七、App-Only 面板边界工具（6 个，对 LLM 严格隐藏）

以下工具均声明 `meta={"ui": {"visibility": ["app"]}}`，仅限原生面板前端调用，AI Agent 无法看见也无法调用：

| 工具名 | 说明 |
| :--- | :--- |
| `app_auth` <span class="api-badge api-badge-app">App Only</span> | OAuth 授权发起/完成、账号切换/重命名/退出（保护授权码与 Keychain 写入） |
| `app_secrets` <span class="api-badge api-badge-app">App Only</span> | 零泄漏密钥保险库增删改查与开关（杜绝 LLM 读取密钥明文） |
| `app_settings` <span class="api-badge api-badge-app">App Only</span> | 保存刷新间隔、费率源、成本熔断默认值、Keep Plan、检查/执行 SHA-256 热更新 |
| `app_proxy` <span class="api-badge api-badge-app">App Only</span> | 检测本地代理、连通测速、即时保存独立代理/自动免 TUN/故障转移池 |
| `app_console_job` <span class="api-badge api-badge-app">App Only</span> | 面板内流式控制台作业的启动、轮询与中断 |
| `app_upload_file` <span class="api-badge api-badge-app">App Only</span> | 面板文件选择器 Base64 直传小文件（≤ 20MB） |
