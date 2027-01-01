# 保活与守护进程

Google Colab 默认在大约 90 分钟没有交互活动时会回收运行中的虚拟机。ColabHub 提供了周期性保活心跳、独立后台进程，以及插件更新后的热重载。

## 4 分钟后台保活

由 [server/keepalive.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/keepalive.py) 实现，默认开启，可以在概览页或设置页随时关闭：

- 每 4 分钟（240 秒）检查所有已登录账号下的活跃实例；
- 查询 `/api/kernels`（若没有内核则创建一个 `python3` 内核）并请求 `/api/colab/resources` 与 `/api/sessions`；
- 通过 WebSocket 连接内核：
  - **内核空闲（`idle`）**：发送静默执行请求 `_agy_keepalive = 1`（`silent=True`, `store_history=False`），刷新 `last_activity` 并重置 90 分钟倒计时，不写入执行历史；
  - **内核忙碌（`busy`）**：只发送 `kernel_info_request`，不往执行队列里插代码，不会干扰正在运行的任务。

## 独立后台进程与离机接管

默认情况下保活、抢卡与隧道管理随 MCP Server 运行。启用独立后台进程（[server/daemon.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/daemon.py)）后（启动后台 API 抢卡时也会自动拉起），关闭 Antigravity 或插件热重载期间依然持续运作：

```text
colab_watchdog(action="daemon_start")
```

核心机制：

- 通过双重 fork 以独立会话启动（`start_new_session=True`），不受 Antigravity 关闭影响且不会残留僵尸进程；
- 通过 `<data_dir>/daemon.lock`、`<data_dir>/mcp_server.lock` 与 `<data_dir>/sniper_worker.lock` 系统级 `flock` 锁保证主进程与守护进程**严格单主交接**，杜绝重复开卡或端口争抢：
  - Antigravity 在线时：守护进程仅辅助巡检并在必要时退让；
  - Antigravity 关闭后：守护进程自动接管 **4 分钟保活、看门狗/费用熔断、后台 API 抢卡队列（`sniper_state.json`）、零浏览器 DriveFS 反向隧道与令牌续推（`drive_mounts.json`）、SSH 端口转发自愈（`ssh_forwards.json`）以及脱钩长任务完结/报错主动通知**；
  - 重开 Antigravity 后：守护进程将抢卡与 `dfs_ssh` 反向隧道安全移交回主进程，状态与日志无缝衔接；
- 仅当连续 3 轮（约 12 分钟）确认「0 台活跃实例、无排队抢卡、无运行中长任务且无挂盘」时才自动退出并清理 PID 文件，通宵抢卡期间绝不会提前退出。

## MCP 热重载

[mcp_config.json](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/mcp_config.json) 通过 [server/supervisor.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/supervisor.py) 启动 `server.py`：

```text
Antigravity ◄── stdio (保持连接) ──► supervisor.py ──► server.py (按需替换)
```

在设置页安装完插件更新，或执行 `colab_watchdog(action="reload")` 时：

1. 写入 `<data_dir>/reload.trigger`；
2. `supervisor.py` 暂存新请求并等待当前在途请求返回（最多等 3 秒）；
3. 结束旧的 `server.py` 子进程（独立后台进程、已建立的 SSH `ControlMaster` 隧道与全部落盘状态文件均保留不清空）；
4. 启动新版 `server.py`，自动恢复抢卡队列、Drive 挂载状态与 SSH 端口转发，重放缓存的 `initialize` 握手并向宿主发送 `tools/list_changed` 与 `resources/list_changed` 通知，随后继续处理暂存请求。

整个切换过程通常在百毫秒级别，不需要重启 Antigravity。
