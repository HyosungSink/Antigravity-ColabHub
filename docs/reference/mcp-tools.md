# MCP 工具参考

自 `v1.4.0` 起，`colabhub_hub` 服务将原 34 个 Agent 工具按领域无损聚合为 **15 个精简 Agent 工具**（`["model", "app"]`）与 **9 个仅面板工具**（`["app"]`），总计 **24 个工具**——在功能零损失的前提下，减少约 **56%** 工具数与一半以上系统提示词 JSON Schema 体积，同时默认返回 300–600 字紧凑文本摘要，完整状态对象仅经 MCP App `structuredContent` 下发给控制面板。

::: info 工具前缀与旧工具名兼容
在 Antigravity 中调用时，工具名会自动加上服务前缀 `colabhub_hub_`（最长满足 64 字符限制）。如果旧脚本或工作流仍依赖 `v1.3.x` 的旧工具名（如 `get_colab_status`、`mount_colab_drive`、`colab_sniper_start`），可在启动环境中设置 `COLABHUB_LEGACY_TOOLS=1` 按需开启兼容别名。
:::

## 1. 面板、状态、账号与账单

### `open_colabhub` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">open_colabhub() -> Snapshot</div>

打开 ColabHub 控制面板并返回当前状态紧凑摘要。

### `colab_status` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_status(action="overview", account="", all_accounts=False, refresh_pricing=False, check_update=False, days=14, day_of_month=0, monthly_grant_units=0, hardware="", stop_reason="", date_from="", date_to="", search="", limit=50, offset=0, export_format="csv", verbose=False)</div>

合并原 `get_colab_status`、`colab_accounts_switch`、`colab_cu_ledger`、`set_billing_day`，并支持全量机器使用记录分页检索与导出。

| 参数 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `action` | `"overview" \| "switch_account" \| "ledger" \| "ledger_history" \| "ledger_export" \| "set_billing"` | `"overview"` | 查询概览、列出/切换账号、查看 CU 汇总账单、分页检索全量归档、导出 CSV/JSON、设置每月发放日 |
| `account` | `str` | `""` | 指定查询、切换或按账号筛选归档的邮箱/备注名 |
| `all_accounts` | `bool` | `False` | 同时刷新其余已登录账号的余额与活跃实例数 |
| `refresh_pricing` | `bool` | `False` | 强制同步远端机型费率表 |
| `check_update` | `bool` | `False` | 检查 GitHub Releases 新版本 |
| `days` | `int` | `14` | `action="ledger"` 趋势统计天数 |
| `day_of_month` / `monthly_grant_units` | `int` | `0` / `0` | `action="set_billing"` 设置每月发放日（`1–31`，`0` 恢复自动检测）与月度额度 |
| `hardware` | `str` | `""` | `ledger_history` / `ledger_export` 按机型筛选（如 `H100`、`A100`、`L4`、`CPU`） |
| `stop_reason` | `str` | `""` | `ledger_history` / `ledger_export` 按停机原因筛选（如 `manual`、`web_disconnect`、`watchdog_deadline`、`cost_breaker`、`quiet_hours`、`reclaimed_or_external` 等） |
| `date_from` / `date_to` | `str` | `""` / `""` | `ledger_history` / `ledger_export` 起止日期过滤（`YYYY-MM-DD`，按本地日期匹配） |
| `search` | `str` | `""` | `ledger_history` / `ledger_export` 关键字搜索（匹配会话名、GPU 型号、机房地区与账号） |
| `limit` / `offset` | `int` | `50` / `0` | `ledger_history` 分页大小与偏移量 |
| `export_format` | `"csv" \| "json"` | `"csv"` | `ledger_export` 导出格式，输出至 `<data_dir>/exports/` |
| `verbose` | `bool` | `False` | 展开完整文本详情（90 天过期批次、可用规格列表、多账号逐项明细） |

## 2. 实例生命周期、Public API 与内核保活

### `colab_runtime` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_runtime(action="create", session="", accelerator="CPU", name="", high_mem=False, init_kernel=True, work_dir="", packages=None, env=None, startup_code="", backend="auto", project_id="", account="", owner="", force=False)</div>

合并原 `create_colab_runtime`、`inspect_colab_runtime`、`stop_colab_runtime`、`get_colab_web_url`、`colab_public_api`。

| `action` | 说明 |
| :--- | :--- |
| `"create"` | 申请新实例（`CPU`/`T4`/`L4`/`G4`/`A100`/`H100`/`V5E1`/`V6E1`）、预热内核并探测实时硬件与机房 |
| `"inspect"` | 实时探测 GPU 型号/显存/利用率/温度、系统内存、磁盘、GCP 机房区域与 CUDA/PyTorch 版本 |
| `"stop"` | 停止并释放 `session` 对应实例（受多 Agent GPU 租约保护，需传匹配 `owner` 或 `force=True`） |
| `"web_url"` | 获取浏览器直连当前实例的 Colab Web 链接 |
| `"api_status"` | 查看当前账号官方 Colab Public API (`v1beta/runtimes`) 与免费 GCP 配额项目状态 |
| `"api_init"` | 免 `gcloud` 自动发现或创建免费 GCP 配额项目并启用 `colaboratory.googleapis.com`（可选传 `project_id`） |
| `"check_specs"` | 实时查询 `/v1beta/runtimespecs` 核验当前账号可用硬件规格资格 |
| `"set_backend"` | 切换底层分配引擎（`backend="auto" \| "public" \| "tunnel"`） |
| `"reset_quota_project"` | 清除当前账号配额项目缓存 |

### `colab_kernel` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_kernel(action="restart", session="", enabled=None, trigger=True, account="", owner="", force=False)</div>

合并原 `restart_colab_kernel`、`interrupt_colab_kernel`、`colab_runtime_keepalive`。

| `action` | 说明 |
| :--- | :--- |
| `"restart"` | 重启远端 Python 内核（清空内存与显存，不释放 VM；受 GPU 租约保护） |
| `"interrupt"` | 发送 `SIGINT` 中断当前执行（保留内核变量；受 GPU 租约保护） |
| `"keepalive"` | 开关 4 分钟跨账号静默 WebSocket 保活（`enabled=True/False`）或立即触发一次巡检（`trigger=True`） |

## 3. 代码执行、Notebook、依赖安装与后台长任务

### `run_colab_code` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">run_colab_code(code="", file_path="", session="", accelerator="", high_mem=False, auto_create=True, auto_stop=False, timeout=180, save_images_dir="", env=None, account="", owner="", force=False)</div>

同步执行内联 Python/IPython 代码或本地 `.py` 文件（支持 `auto_create` 与一次性 `auto_stop`）。

### `run_colab_shell` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">run_colab_shell(command, session="", accelerator="", high_mem=False, auto_create=True, auto_stop=False, timeout=180, cwd="", account="", owner="", force=False)</div>

同步在 Colab VM 执行 Bash 命令并返回退出码、标准输出与标准错误。

### `run_colab_notebook` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">run_colab_notebook(notebook_path, session="", accelerator="", high_mem=False, auto_create=True, auto_stop=False, in_place=True, output_path="", cell_indices=None, stop_on_error=True, timeout=300, save_images_dir="", account="", owner="", force=False)</div>

逐 Cell 运行本地 `.ipynb` 并将输出与图表写回 Notebook。

### `install_colab_packages` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">install_colab_packages(packages=None, requirements_file="", session="", timeout=300, account="", owner="", force=False)</div>

在已有活跃实例上使用 `uv`/`pip` 安装 Python 依赖（受多 Agent GPU 租约保护，需传匹配 `owner` 或 `force=True`；无活跃实例时请先调用 `colab_runtime(action="create")`）。

### `colab_job` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_job(action="logs", job_id="", code="", command="", file_path="", label="", session="", accelerator="", high_mem=False, auto_create=True, auto_stop_on_complete=False, tail_lines=120, offset_bytes=0, account="", owner="", force=False)</div>

合并原 `colab_job_start`、`colab_job_logs`、`colab_job_stop`。在 `/tmp/colabhub_jobs/<job_id>/` 运行超过 2 分钟的脱钩后台训练任务，本地 0-Token 解析 tqdm/Epoch 进度、Auto-ETA、Loss 曲线与报错行。

## 4. 文件传输与零浏览器 Google Drive

### `colab_files` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_files(action="list", path="/content", local_path="", remote_path="", session="", use_rsync=None, account="", owner="", force=False)</div>

合并原 `colab_list_files`、`colab_upload_file`、`colab_download_file`、`colab_delete_file`。大文件或目录自动复用 `ControlMaster` SSH 走 `rsync --partial` 断点续传。

### `colab_drive` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_drive(action="mount", session="", mount_path="/content/drive", mode="auto", read_only=None, drive_account="", purge_state=False, force_remount=False, job_id="", account="", dry_run=True, file_ids=None)</div>

升级替代原 `mount_colab_drive`，支持 **零浏览器 DriveFS 挂载 + 原生只读 + 跨账号共享盘 + 空白 `Untitled*.ipynb` 安全清理**：

| 参数 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `action` | `"mount" \| "unmount" \| "status" \| "heal" \| "confirm" \| "cancel" \| "cleanup_blank_notebooks"` | `"mount"` | 挂载、安全卸载、查状态、FUSE 原地自愈、官方协议确认/取消，或安全扫描/移入回收站清理 `My Drive/Colab Notebooks/` 空白 `Untitled*.ipynb` |
| `mode` | `"auto" \| "dfs" \| "official"` | `"auto"` | `auto` 优先走零浏览器 DriveFS（已授权时秒挂），未授权回退官方弹窗协议 |
| `read_only` | `bool \| None` | `None` | `True` 开启 DriveFS 原生 FUSE 只读模式（防脚本或 Agent 误删数据）；`None` 沿用账号默认设置 |
| `drive_account` | `str` | `""` | 指定存储盘账号邮箱/备注（支持用算力账号 A 挂载存储账号 B 的大容量 Drive） |
| `purge_state` | `bool` | `False` | 清理云端 `/root/.config/Google/DriveFS` 损坏 sqlite 缓存后再挂载 |
| `force_remount` | `bool` | `False` | 强制重新挂载（清理前严格校验 `/proc/mounts` 防止误删云盘文件） |
| `dry_run` | `bool` | `True` | 仅用于 `cleanup_blank_notebooks`：`True` 只读预览待清理与保护跳过清单；`False` 实时二次校验后仅 `PATCH trashed=true` 移入回收站 |
| `file_ids` | `list[str] \| None` | `None` | 仅用于 `cleanup_blank_notebooks`：按预览结果指定精确清理的 Drive 文件 ID 列表（`dry_run=False` 传空列表 `[]` 安全跳过 0 个文件） |

## 5. 自动抢卡、看门狗与守护进程、SSH 与 GPU 租约

### `colab_sniper` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_sniper(mode="web", action="status", accelerator="A100", fallback_accelerators="", high_mem=False, min_vram_gb=0.0, auto_reject_low_vram=False, interval=30, poll_interval=8, account="", accounts="", session_name="", start_at="", off_peak_mode="off", init_script="", init_auto_stop=False, max_runtime_minutes=None, idle_stop_minutes=None, spending_cap_cu=None, keep_paths="", keep_dest_dir="", keep_local_dir="", auto_mount_drive=False, drive_mount_path="/content/drive", drive_read_only=None, drive_account="", drive_mode="auto", auto_launch_chrome=True, log_hardware="", log_level="", log_search="", log_limit=200, log_offset=0)</div>

合并原 `colab_web_sniper` 与 `colab_sniper_start` / `status` / `stop`，两种模式均支持智能错峰策略（`off_peak_mode="off"|"adaptive"|"offpeak_only"` 与 `start_at="next_offpeak"|"next_prime"`）、抢到后自动零浏览器挂载 Drive（含只读与跨账号）、自动部署云端看门狗与消费上限、以及启动完结自停脱钩脚本（`init_auto_stop=True`），并支持按芯片全量检索与导出持久化排队日志：
- `mode="web"`：浏览器原生抢卡与 `127.0.0.1` 伴生扩展桥接（支持 `status` / `start` / `stop` / `adopt_now` / `resume` / `pair_extension`）。
- `mode="poll"`：无浏览器后台 Public API `v1beta` 轮询抢卡（支持 `status` / `start` / `stop`、最低显存验收、多卡回退队列、多账号轮询、预约时间、429 自动退避，以及关闭 Antigravity 后由独立守护进程无缝接管）。
- `action="logs" | "export_logs"`（配合 `mode="all"|"poll"|"web"`、`log_hardware`、`log_level`、`log_search`、`log_limit`、`log_offset`）：分页查阅或导出任意芯片型号的全量持久化排队日志（`<PLUGIN_DATA>/logs/sniper/<CHIP>.jsonl`）。

### `colab_watchdog` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_watchdog(action="status", session="", account="", max_runtime_minutes=None, idle_stop_minutes=None, extend_hours=2.0, snooze_minutes=30, spending_cap_cu=None, balance_floor_cu=None, keep_paths=None, keep_dest_dir=None, keep_local_dir=None, interval_seconds=240, owner="", force=False)</div>

合并原 `colab_watchdog` 与 `colab_daemon`：
- 看门狗：`status` / `configure` / `extend`（`+2h`）/ `cancel_shutdown`（60 秒预警缓冲顺延）/ `disable`。
- 独立后台守护进程与热重载：`daemon_status` / `daemon_start` / `daemon_stop` / `reload`（~150ms 零重启热重载，关闭 Antigravity 后自动接管保活、成本熔断、后台 API 抢卡、零浏览器 DriveFS、SSH 端口转发自愈与脱钩长任务完结通知）。

### `colab_ssh` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_ssh(action="config", session="", remote_port=None, local_port=None, label="", identity="", write_ssh_config=False, account="", force=False)</div>

合并原 `colab_ssh_config` 与 `colab_port_forward`：`config` 生成并可选写入 `~/.ssh/config`；`forward_list` / `forward_start` / `forward_stop` / `forward_stop_all` 复用单条 ControlMaster 隧道转发 TensorBoard / Gradio / vLLM / ComfyUI / Jupyter 等端口。

### `colab_gpu_lease` <span class="api-badge api-badge-agent">Agent + App</span>
<div class="api-sig">colab_gpu_lease(action="list", endpoint_or_name="", owner="", shard_index=1, shard_total=1, preferred_hardware="", note="", ttl_minutes=120, force=False, account="")</div>

多 Agent 共享卡池租约锁与 1–4 卡分片协调（`list` / `acquire` / `renew` / `release` / `claim_shard`）。

## 仅面板可用工具（App Only，9 个）

以下 9 个工具标记 `visibility: ["app"]`，只暴露给面板前端，不进入模型上下文：

| 工具名 | 说明 |
| :--- | :--- |
| `app_auth` <span class="api-badge api-badge-app">App Only</span> | Colab OAuth 多账号登录/切号/登出，以及一次性零浏览器 DriveFS 授权与默认共享盘/只读配置 |
| `app_secrets` <span class="api-badge api-badge-app">App Only</span> | 读写 macOS Keychain 里的用户环境变量 |
| `app_settings` <span class="api-badge api-badge-app">App Only</span> | 修改偏好设置（双语、静默时段、API 引擎、rsync 阈值）、检查与安装热更新 |
| `app_proxy` <span class="api-badge api-badge-app">App Only</span> | 扫描本地代理、测试连通、保存免 TUN 代理配置 |
| `app_web_bridge` <span class="api-badge api-badge-app">App Only</span> | 获取或轮换本地 Web Bridge 鉴权 Token 与 Webhook URL |
| `app_console_job` <span class="api-badge api-badge-app">App Only</span> | 面板控制台流式输出的启动、轮询和中断 |
| `app_upload_file` <span class="api-badge api-badge-app">App Only</span> | 面板文件选择器上传小文件（20MB 以内） |
| `app_file_editor` <span class="api-badge api-badge-app">App Only</span> | 面板文件浏览器在线读写文本文件（带 SHA-256 冲突检查） |
| `app_terminal` <span class="api-badge api-badge-app">App Only</span> | 面板内嵌 `xterm.js` 交互式 SSH 终端的 PTY 生命周期管理 |
