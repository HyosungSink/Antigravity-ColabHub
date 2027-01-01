# 保活与守护进程

Google Colab 默认在大约 90 分钟没有交互活动时会回收运行中的虚拟机。ColabHub 提供了周期性保活心跳、独立后台进程，以及插件更新后的热重载。

## 4 分钟后台保活

由 [server/keepalive.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/keepalive.py) 实现，默认开启，可以在概览页或设置页随时关闭：

- 每 4 分钟（240 秒）检查所有已登录账号下的活跃实例；
- 查询 `/api/kernels`（若没有内核则创建一个 `python3` 内核）并请求 `/api/colab/resources` 与 `/api/sessions`；
- 通过 WebSocket 连接内核：
  - **内核空闲（`idle`）**：发送静默执行请求 `_agy_keepalive = 1`（`silent=True`, `store_history=False`），刷新 `last_activity` 并重置 90 分钟倒计时，不写入执行历史；
  - **内核忙碌（`busy`）**：只发送 `kernel_info_request`，不往执行队列里插代码，不会干扰正在运行的任务。

## 独立后台进程

默认情况下保活线程随 MCP Server 运行，关闭 Antigravity 后会一起退出。如果希望关掉 IDE 之后继续保活、检查费用上限和记录账单，可以启动独立的后台进程（[server/daemon.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/daemon.py)）：

```text
colab_daemon(action="start")
```

说明：

- 以独立会话启动（macOS / Linux 使用 `start_new_session=True`，Windows 使用 `DETACHED_PROCESS`），不受 Antigravity 关闭影响；
- 通过 `<data_dir>/daemon.lock` 文件锁（POSIX `flock` / Windows `msvcrt.locking`）保证同一时间只跑一个实例；
- 独立后台进程运行期间，MCP 进程内的定时器会自动跳过重复巡检，避免重复发请求（手动点击「立即保活」不受影响）；
- 连续 3 轮（约 12 分钟）检测到 0 台活跃实例时会自动退出并清理 PID 文件，不会一直留在后台占内存。

## MCP 热重载

[mcp_config.json](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/mcp_config.json) 通过 [server/supervisor.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/supervisor.py) 启动 `server.py`：

```text
Antigravity ◄── stdio (保持连接) ──► supervisor.py ──► server.py (按需替换)
```

在设置页安装完插件更新，或执行 `colab_daemon(action="reload")` 时：

1. 写入 `<data_dir>/reload.trigger`；
2. `supervisor.py` 暂存新请求并等待当前在途请求返回（最多等 3 秒）；
3. 结束旧的 `server.py` 子进程（独立后台进程和已经建立的 SSH `ControlMaster` 隧道不受影响）；
4. 启动新版 `server.py`，在内部重放缓存的 `initialize` 握手，并向宿主发送 `tools/list_changed` 与 `resources/list_changed` 通知，随后继续处理暂存请求。

整个切换过程通常在百毫秒级别，不需要重启 Antigravity。
