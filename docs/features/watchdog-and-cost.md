# 自动关机与账单

开启后台保活后，Colab 不会因为 90 分钟无操作自动回收机器。为了避免训练跑完或离开电脑后持续扣费，ColabHub 提供了云端自动关机脚本、本地费用上限检查、停机前文件备份和历史用量记录。

## 云端自动关机脚本

调用 `colab_watchdog(action="configure", ...)` 后，[server/watchdog.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/watchdog.py) 会在 Colab 虚拟机的 `/tmp/colabhub_watchdog/` 写入一个纯标准库 Python 脚本并后台运行。因为它跑在云端虚拟机内部，即使关闭 Antigravity 或合上电脑也会按时执行。

虚拟机上的相关文件：

| 路径 | 说明 |
| :--- | :--- |
| `/tmp/colabhub_watchdog/watchdog.py` | 后台监控脚本，每 30 秒检查一次条件 |
| `/tmp/colabhub_watchdog/state.json` | 当前策略（截止时间戳、闲置阈值、备份路径等），支持热更新 |
| `/tmp/colabhub_watchdog/pid` | 守护进程 PID |
| `/tmp/colabhub_watchdog/watchdog.log` | 运行日志 |
| `/tmp/colabhub_watchdog/warning.json` | 关机前 60 秒预警状态，面板据此前置展示取消按钮 |
| `/tmp/colabhub_watchdog/triggered.json` | 触发关机后的原因与备份结果 |

## 60 秒关机前取消缓冲与静默时段

- **60 秒关机前预警**：无论是云端定时/闲置触发，还是本地费用熔断/静默时段触发，在真正停止实例前都会先进入 60 秒缓冲窗口（同步写入 `<data_dir>/watchdog_runtime.json` 以便守护进程与主进程共享状态），并在面板所有标签页顶部显示倒计时红条。
- **一键取消并顺延**：点击「取消本次关机 (+30m)」或调用 `colab_watchdog(action="cancel_shutdown", session="<实例名>", snooze_minutes=30)` 会立即取消本次关机、更新云端 `cancel_seq` 并顺延 30 分钟（支持自定义 `5–240` 分钟）。
- **静默时段清场（Quiet Hours）**：在设置中启用 `quiet_hours_enabled` 并配置本机 24 小时制窗口（如 `02:00`–`07:00`，支持跨午夜窗口如 `23:00`–`06:00`）后，进入静默时段时会自动对付费运行实例发起 60 秒预警并在缓冲结束后释放，避免通宵忘关机器。

### 触发条件与延长

- **最长运行时长（`max_runtime_minutes`）**：按绝对截止时间判断。在面板点 `+2h` 或调用 `colab_watchdog(action="extend", extend_hours=2)` 会直接更新 `state.json` 中的截止时间，不需要重启监控脚本。
- **闲置自动关机（`idle_stop_minutes`）**：
  - GPU 实例：检查是否存在运行中的后台任务（`/tmp/colabhub_jobs/*/pid` 及 `eta_until`）以及 `nvidia-smi` GPU 利用率（默认阈值 5%）。静默保活心跳不会重置闲置计时。
  - CPU 实例（没有 `nvidia-smi`）：退化检查后台任务、本地 Jupyter `/api/kernels` 是否为 `busy`，以及 `/proc/stat` 采样 CPU 占用（阈值 15%）。
- **释放方式**：满足任一条件后，先执行文件备份，再调用 `google.colab.runtime.unassign()` 并退出主进程以停止计费。

## 费用上限与余额下限

本地后台巡检（每 4 分钟的保活线程、独立后台进程以及面板刷新）会同时检查两项费用限制：

| 配置项 | 触发条件 | 触发后的动作 |
| :--- | :--- | :--- |
| `spending_cap_cu` / `default_spending_cap_cu` | 单次会话实耗（取速率估算与单机余额实降较大值）达到上限 | 先备份文件，再停止该实例并发送系统通知 |
| `balance_floor_cu` | 账户剩余 CU 降到或低于该数值（仅影响付费 GPU/TPU，免费 CPU 不停） | 先备份文件，再停止全部付费实例并发送系统通知 |

即使在设置里关闭了 4 分钟自动保活，只要配置了费用上限、余额下限或活跃的关机策略，后台仍会定期只做费用检查（不发送保活心跳）。

## 停机前备份（Keep Plan）

在触发自动关机或费用上限停机前，可以把指定的远端目录或文件（如 `/content/checkpoints`）同步出来，支持两个目标：

- **Google Drive 目录（`keep_dest_dir`，默认 `/content/drive/MyDrive/colabhub_keep`）**：由云端脚本通过 `rsync -a`（或 `shutil.copytree`）直接复制，本机离线时同样有效。
- **本机目录（`keep_local_dir` / `default_keep_local_dir`）**：在本地触发停机前，通过 Colab 文件接口把远端目录拉回本机（例如 `~/Downloads/colabhub_keep/<session>_<timestamp>/`），适合没挂载 Google Drive 的情况。

`keep_paths` 仅允许正常的远端绝对路径，包含 `..` 的路径会被拒绝。

## 历史用量账单与全量使用归档

[server/cu_ledger.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/cu_ledger.py) 采用**热缓存 + 无限追加归档**双层存储记录每一次云端机器会话：

- **全量永久归档（零截断）**：每次会话结束都会追加写入 `<data_dir>/logs/usage/sessions.jsonl`，并维护汇总统计索引 `<data_dir>/logs/usage/index.json`；导出的 CSV / JSON 报表保存在 `<data_dir>/exports/`。
- **热缓存与精准计费**：`<data_dir>/cu_ledger.json` 保留最近 500 条热缓存与当前活跃实例状态；同时记录按费率计算的理论消耗与单实例期间余额实降，取较严格值入账。
- **活跃/闲置拆分与网页短会话捕获**：每次巡检根据内核 `busy` 状态、GPU 利用率（>= 5%）和后台任务情况，将消耗拆分为 `active_cu`（活跃计算）与 `idle_cu`（闲置待机），并记录峰值显存/利用率/温度；配合 Chrome 伴生扩展的只读被动监听（`POST /api/usage-event`），即使是在网页端手动开关的短会话（`<45s`）也会补全精确起止时间。
- **完整停机原因分类**：支持区分 `running`（运行中）、`manual`（手动停止）、`web_disconnect`（网页断开）、`cost_breaker`（成本熔断）、`spending_cap`（消费上限）、`balance_floor`（余额底线）、`watchdog_deadline`（定时关机）、`watchdog_idle`（闲置自停）、`quiet_hours`（静默时段）、`auto_stop`（任务自停）与 `reclaimed_or_external`（外部停止或被回收）。

可以通过以下工具查询和导出，或在面板独立的 **「使用记录与账单」** 标签页按机型、账号、停机原因、日期范围与关键字检索并导出：

- `colab_status(action="ledger", days=14)`：查询今日 / 7 天 / 30 天汇总与 14 天趋势；
- `colab_status(action="ledger_history", hardware="", account="", stop_reason="", date_from="", date_to="", search="", limit=50, offset=0)`：分页检索全量机器使用归档；
- `colab_status(action="ledger_export", export_format="csv"|"json", ...)`：按筛选条件导出至 `<data_dir>/exports/`。
