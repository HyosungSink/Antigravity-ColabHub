# 4 分钟静默保活、独立守护与零重启热重载

Google Colab 默认在约 **90 分钟无交互活动** 后强制回收运行中的虚拟机。ColabHub 提供三层韧性机制，确保长任务不断连、关掉 IDE 不停守护、插件热更新不中断会话。

---

## 1. 4 分钟静默 WebSocket 保活协议

由 [server/keepalive.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/keepalive.py) 实现，默认开启「防断连模式」（面板随时可一键关闭）：

- 每 4 分钟（240 秒）自动巡检所有活跃实例；
- 先拉取 `/api/kernels`（若实例尚未启动内核则自动创建 `python3`）并触达 `/api/colab/resources` 与 `/api/sessions`；
- 随后经由纯 Python **RFC 6455 WebSocket** 连接内核 Shell 通道：
  - **`idle`（空闲）内核**：发送静默执行请求 `execute_request`（代码 `_agy_keepalive = 1`，`silent=True`，`store_history=False`），真正刷新 Jupyter `last_activity` 并重置 90 分钟回收倒计时，且不污染变量历史；
  - **`busy`（运行中）内核**：仅发送轻量 `kernel_info_request` 探活，**零排队阻塞、绝不干扰正在跑的训练任务**。

---

## 2. 脱离 IDE 生命周期的独立守护进程（`daemon.py`）

如果需要在关闭 Antigravity 后依然维持 4 分钟保活、本地成本熔断（Spending Cap / Balance Floor）与 CU 账单入账，可以启动独立守护进程（[server/daemon.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/daemon.py)）：

```text
colab_daemon(action="start")
```

### 关键特性
- **完全独立进程组**：以 `start_new_session=True` 启动，关闭或重启 Antigravity 不会终止它；
- **单实例文件锁**：通过 `fcntl.flock` 锁定 `<data_dir>/daemon.lock`，防止重复拉起；
- **防重复心跳协作**：当独立守护进程在线且心跳新鲜时，MCP 进程内的保活定时器自动跳过重复巡检（手动点击「立即保活」仍可随时触发）；
- **0 实例自动退出**：连续 3 轮（约 12 分钟）检测到 0 台活跃实例后自动清理 PID 文件并优雅退出，绝不长期常驻空耗内存。

---

## 3. 零重启 MCP 热更新监督器（`supervisor.py`）

[mcp_config.json](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/mcp_config.json) 默认通过 [server/supervisor.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/supervisor.py) 托管 `server.py`：

```text
Antigravity Host ◄── stdin/stdout (永不断开) ──► supervisor.py ──► server.py (可随时热替换)
```

### ~150ms 无感热切换流程

当面板内点击 **「一键热更新」**（[server/updater.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/updater.py) 校验白名单域名 + SHA-256 + Zip Slip + 脏 Git 保护后覆写磁盘）或点击 **「零重启重载」**（`colab_daemon(action="reload")`）时：

1. 写入 `<data_dir>/reload.trigger` 触发信号；
2. `supervisor.py` 暂存新来的请求并等待当前在途 RPC 响应吐完（最多 3 秒）；
3. 优雅终止旧 `server.py` 子进程（**独立守护进程与 OpenSSH `ControlMaster` 隧道完全不受影响**）；
4. 拉起新版 `server.py`，在内部静默重放缓存的 `initialize` + `notifications/initialized` 握手（屏蔽重复回复，保持 JSON-RPC 协议严格合法）；
5. 向 Antigravity 广播 `notifications/tools/list_changed` 与 `notifications/resources/list_changed`，并立即回放暂存请求。

全程无需重启 Antigravity，也不中断你正在进行的对话与云端训练！
