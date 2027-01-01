# 云端看门狗、成本熔断与 CU 账单

ColabHub 把「防断连保活」和「防烧钱硬停」组成完整闭环：**有任务时保活防踢，超时、闲置或触及成本红线时自动备份产物并硬停释放实例**。

---

## 1. 云端 VM 自毁看门狗（关软件 / 合盖仍生效）

云端看门狗源码由 [server/watchdog.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/watchdog.py) 部署到 Colab VM 自身的 `/tmp/colabhub_watchdog/` 目录，以独立会话组（`start_new_session=True`）守护运行：

| VM 文件 | 用途 |
| :--- | :--- |
| `/tmp/colabhub_watchdog/watchdog.py` | 纯 Python 标准库守护脚本，每 30 秒检查一次策略 |
| `/tmp/colabhub_watchdog/state.json` | 实时热读取的策略配置（`deadline_epoch`、`idle_stop_minutes`、`keep_paths` 等） |
| `/tmp/colabhub_watchdog/pid` | 守护进程 PID，防止重复拉起 |
| `/tmp/colabhub_watchdog/watchdog.log` | 巡检与自停日志 |
| `/tmp/colabhub_watchdog/triggered.json` | 触发自停时的原因与同步产物记录 |

### 核心机制

1. **定时关机与一键 `+2h` 续期**
   - 设置 `max_runtime_minutes` 后计算绝对截止时间戳 `deadline_epoch` 写入 `state.json`。
   - 点击实例卡片上的 **`+2h 续期`**（或调用 `colab_watchdog(action="extend", extend_hours=2)`）会原子改写 VM 上的 `state.json`，无需重启守护进程即可实时延长截止时间。
2. **智能闲置判定（GPU + CPU 双模式兼容）**
   - **GPU 实例**：检测活跃脱钩任务（`/tmp/colabhub_jobs/*/pid` 与 `eta_until` 保护窗口）以及真实 `nvidia-smi` GPU 利用率（默认阈值 `≥ 5%`）。因此**不会与 4 分钟静默心跳 `_agy_keepalive = 1` 冲突**。
   - **CPU 实例**：当 VM 不存在 `nvidia-smi` 时，自动退化为检测脱钩任务、本地 Jupyter `/api/kernels` 的 `busy` 状态以及 `/proc/stat` 1 秒采样 CPU 负载（`≥ 15%`），防止同步控制台任务被误杀。
3. **优雅自毁停费**
   - 触发前先执行 Keep Plan 产物同步，随后调用 `google.colab.runtime.unassign()` 并以 `SIGTERM`/`SIGKILL` 终止容器主进程，即使本机离线或 Mac 合盖也能确保停止计费。

---

## 2. 本地成本硬熔断（Spending Cap & Balance Floor）

除了云端时间与闲置守卫，ColabHub 在本地后台巡检（4 分钟保活线程、独立守护进程 `daemon.py` 以及面板刷新）中执行两道成本硬熔断：

| 熔断类型 | 配置项 | 触发条件 | 动作 |
| :--- | :--- | :--- | :--- |
| **单次会话消费上限** | `spending_cap_cu` / `default_spending_cap_cu` | `max(速率估算耗费, 单机余额实降) ≥ 上限` | 执行 Keep Plan 同步 → 自动 `stop_runtime` → 发出 macOS 通知 |
| **账户余额底线** | `balance_floor_cu` | `currentBalance ≤ 底线`（仅作用于付费 GPU/TPU，免费 CPU 豁免） | 执行 Keep Plan 同步 → 自动停止全部付费实例 → 发出 macOS 通知 |

::: tip 即使关闭保活，成本熔断依然巡检
当 `balance_floor_cu > 0`、`default_spending_cap_cu > 0` 或存在活跃看门狗策略时，即使关闭了 4 分钟自动保活，后台调度器仍会按周期检查成本红线（仅执行熔断检查、不发送保活心跳）。
:::

---

## 3. Keep Plan 停机前产物守卫（Drive + 本机 Mac 双轨备份）

在任何自动停机触发前，ColabHub 支持将指定远端路径（如 `/content/checkpoints, /content/outputs`）自动备份到两个目标：

1. **云端目录（默认 `/content/drive/MyDrive/colabhub_keep`）**：在 VM 端使用 `rsync -a`（回退 `shutil.copytree`）同步到挂载的 Google Drive，**离线合盖时同样有效**。
2. **本机 Mac 拉回目录（`keep_local_dir` / `default_keep_local_dir`）**：在本地触发停机熔断前，直接经 `ContentsClient` 将文件或整个目录打包下载至本机 Mac（例如 `~/Downloads/colabhub_keep/<session>_<timestamp>/`），**即使未挂载 Google Drive 也能保住权重**。

::: warning 路径安全校验
所有 `keep_paths` 均禁止包含 `..` 路径穿越片段，且只允许合法远端绝对路径字符集。
:::

---

## 4. 持久化消费账单（CU Ledger）

由 [server/cu_ledger.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/cu_ledger.py) 持久化保存至 `<data_dir>/cu_ledger.json`（保留最近 500 条会话记录）：

- **双轨核算**：同时累计 `rate_hourly × Δt` 与单实例期间账户余额实降，取两者较严格值作为实耗 CU；
- **活跃 vs 闲置拆分**：根据每次巡检时的 `kernel_status == "busy"`、GPU 利用率 `≥ 5%` 或运行中的脱钩任务，自动拆分 `active_cu` 与 `idle_cu`，直观量化「闲置浪费占比」；
- **停止原因入账**：精确区分 `manual`（手动停止）、`cost_breaker`（成本熔断）、`reclaimed_or_external`（外部或 Google 回收）等结束原因；
- **概览页可视化**：展示今日 / 近 7 天 / 近 30 天汇总，以及近 14 天堆叠 SVG 柱状图（蓝 = 活跃计算，琥珀 = 闲置待机）。
