# 自动抢卡

Google Colab 的高端卡（`H100 / G4 / A100 80GB / L4`）在高峰期经常缺货，另外 `google-colab-cli` 当前走的 `/tun/m/assign` 接口在分配慢时容易卡在 30 秒返回 HTTP 503。

ColabHub 提供两种抢卡方式：

1. **浏览器抢卡 + 自动接管**：在真实浏览器里走 Colab 网页端分配，抢到后由 ColabHub 自动接管。高峰期成功率更高。
2. **后台轮询抢卡**：不打开浏览器，由服务端在后台定时尝试分配，适合夜间挂机或多账号轮询。

## 方式一：浏览器抢卡 + 自动接管

你在 Chrome / Edge 的 `https://colab.research.google.com/` 上连上的任意实例，都会立即出现在同一账号的 `client.list_assignments()` 结果里，并带有完整的代理地址和临时令牌。

[server/web_sniper_bridge.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/web_sniper_bridge.py) 在本机启动一个只监听 `127.0.0.1` 的 HTTP 服务（默认端口 `19731`，带随机持久化 Token），支持三种配合方式：

| 用法 | 需要装扩展吗 | 触发方式 |
| :--- | :---: | :--- |
| 手动在浏览器点连接 | 不需要 | 每 8 秒巡检一次发现新实例，或点面板「立即接管当前网页实例」 |
| 搭配 `colab-gpu-grabber`（MIT） | 使用你现有的扩展 | 把面板的 Webhook URL 填入扩展的自定义推送，抢到后立刻触发接管 |
| 使用仓库自带的 Chrome 扩展（`extension/`） | 加载仓库内扩展 | 在 Antigravity 里设好目标机型，扩展自动操作已打开的 Colab 页面并回传状态 |

### 接管后会做什么

开启监听时，ColabHub 会先记下当前账号已经运行着的实例列表，只对之后**新出现**的实例触发接管：

1. 调用 `adopt_web_assignment()` 把实例加入本地管理并设为当前会话；
2. 如果配置了钥匙串环境变量，注入到远端内核内存；
3. 检测真实 GPU 型号、显存和机房区域。如果设置了 `min_vram_gb` 且开启了 `auto_reject_low_vram=True`，显存不够（例如只要 80GB 却分到 40GB A100）会自动停止该实例继续等；
4. 如果配置了自动关机参数，自动部署云端关机脚本；
5. 如果填了 `init_script`，自动作为后台任务执行，并发送 macOS 通知。

### 隐私、扩展加固与人工验证处理

- 伴生扩展不申请 `cookies` 权限，也不请求任何外部域名，只和本地 `127.0.0.1` 以及 `colab.research.google.com` 通信；消息通道、本地 `/api/pair` 一次性配对与回环桥接均做来源校验与状态机防重入保护。
- 每次点击前都会检查登录状态和 reCAPTCHA / 人机验证弹窗。如果出现验证，扩展会立刻停止操作并通知 ColabHub 暂停，等你自己在浏览器里处理完再点「我已完成验证，继续」（调用 `POST /api/resume`）。

### 本地桥接接口（`http://127.0.0.1:19731`）

| 路径 | 认证方式 | 用途 |
| :--- | :--- | :--- |
| `GET /health` | 无 | 健康检查 |
| `GET /pair` | 仅限 127.0.0.1 | 本地一次性自动配对与首次 10 秒扩展加载引导页 |
| `POST /api/pair` | 一次性 Nonce + `X-ColabHub-Extension: 1` | 伴生扩展自动免复制换取最新本地桥接地址与 Token |
| `POST /webhook/<token>` | URL 中的 Token | 接收 `colab-gpu-grabber` 或自定义 Webhook 触发接管 |
| `GET /api/state` | Bearer Token | 扩展读取当前监听状态和目标卡型 |
| `POST /api/heartbeat` | Bearer Token | 扩展上报当前轮次和页面状态 |
| `POST /api/acquired` | Bearer Token | 扩展通知网页已连接，触发接管 |
| `POST /api/pause_human` | Bearer Token | 遇到登录过期或人机验证时上报暂停 |
| `POST /api/resume` | Bearer Token | 人工验证完成后恢复扩展与桥接监听 |
| `POST /api/usage-event` | Bearer Token | 接收伴生扩展上报的网页端被动连接、硬件解析更新、断开与关页事件，补全网页短会话使用归档 |

### 一键自动配对 Chrome 扩展（首次 10 秒，之后永久一键）

1. 在 ColabHub 抢卡页选择目标卡型（如 `H100`），点击 **「一键网页抢卡」** 或 **「一键配对 Chrome」**，Chrome 会自动打开本地 `/pair` 引导页。
2. 首次使用时按页面提示打开 `chrome://extensions`，开启「开发者模式」，点击「加载已解压的扩展程序」并选择 `~/.gemini/config/plugins/colabhub/extension`。
3. 回到 `/pair` 页面刷新一下（`⌘R`），扩展会自动同步本地桥接地址与 Token、关闭引导页、在未开笔记本时自动新建 Colab 笔记页并开始抢卡；之后每次在面板点开始/停止都会自动遥控 Chrome 启停，不再需要手动复制 Token 或点扩展弹窗。

> 若本机同时启用了 `chrome-devtools` MCP 插件且不想加载任何 Chrome 扩展，也可直接在对话中让 Agent 结合 `chrome-devtools` 与 `colab_sniper(mode="web", action="start", auto_launch_chrome=False)` + `colab_sniper(mode="web", action="adopt_now")` 完成零扩展网页抢卡。

### 工具示例

```text
# 开启网页接管监听
colab_sniper(
  mode="web",
  action="start",
  accelerator="H100",
  fallback_accelerators="G4,A100",
  min_vram_gb=80,
  auto_reject_low_vram=True,
  max_runtime_minutes=180,
  idle_stop_minutes=30,
  init_script="pip install -q vllm && nvidia-smi"
)

# 浏览器里已经连上了一台机器，直接接管
colab_sniper(mode="web", action="adopt_now", max_runtime_minutes=120)
```

## 方式二：后台 API 抢卡与官方 Public API (`v1beta`)

不方便开浏览器时，可以用 [server/sniper.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/sniper.py) 在服务端后台轮询。当通过 `colab_runtime(action="api_init")` 完成免 `gcloud` 免费配额项目初始化后（`api_backend="auto"` 或 `"public"`），后台抢卡会自动改走官方 **Colab Public API (`v1beta/runtimes`)** 的异步 `:wait` 长轮询接口：

- 告别旧 `/tun/m/assign` 接口 30 秒超时返回 503 的假失败；
- 支持 `/v1beta/runtimespecs` 规格预检，自动跳过当前套餐不可用的机型；
- 仅消耗个人 Colab Compute Units，无需绑定 GCP 计费卡。

```text
# 可选：首次初始化免费 GCP 配额项目（无需安装 gcloud）
colab_runtime(action="api_init")

# 启动后台抢卡
colab_sniper(
  mode="poll",
  action="start",
  accelerator="A100",
  fallback_accelerators="L4,T4:highmem",
  min_vram_gb=24,
  interval=30,
  start_at="01:30",
  init_script="pip install -q vllm && nvidia-smi"
)
```

主要行为说明：

- **动态热池聚焦（`hot_pool_focus`）**：在多卡顺位队列中，如果某张稀缺冷卡连续 12 轮未命中，系统会自动将其降频为每 3 轮探测 1 次，把主要配额留给更容易放货的卡型（可在设置中关闭）。
- **近 7 天放货热力图（`sniper_heatmap.json`）**：网页接管与后台抢卡的所有尝试和命中都会按「卡型 × 本地 0–23 时」记录在 `<data_dir>/sniper_heatmap.json`，并在抢卡页底部展示热力图与高峰放货窗口。
- **显存检查（`min_vram_gb`）**：分配成功后读取真实 `nvidia-smi` 显存（>= 20GB 时留 2GB 容差，避免把实测 79.3GB 的 80GB A100 误拒）。不达标则自动释放并重试。
- **多卡顺位（`fallback_accelerators`）**：按顺序依次尝试，单项支持 `:highmem` 或 `:std` 后缀。
- **超时对账**：如果申请请求抛出超时或 502/503/504 等不确定错误，下一轮重试前会先查 `list_assignments()` 对比前后差异；如果后台其实已经分出了新卡，直接接管，避免重复开卡。
- **429 与 `Retry-After` 退避**：遇到 HTTP 429 按 `max(base * 2^min(n, 4), Retry-After)` 延长等待（`n` 为连续 429 次数；无 `Retry-After` 时指数退避上限 `300s`，存在更大 `Retry-After` 头时严格尊重至最高 **1800 秒 / 30 分钟**）。
- **前置条件渐进冷却（`FAILED_PRECONDITION` / HTTP 412）**：当云端活跃实例为 0 却连续收到 `FAILED_PRECONDITION`（疑似触发 Google 动态软限流或冷却）时，按 `30s -> 60s -> 120s -> 300s (5m) -> 600s (10m) -> 900s (15m) -> 1800s (30m)` 逐级冷却，避免高频探测反复刷新冷却窗口。
- **热重载冷却持久化与守护进程 12 秒宽限期**：连续退避计数与 `next_attempt_at` 会持久化写入 `sniper_state.json`，插件热重载或交接给独立守护进程后自动承接剩余冷却时长，不会重置回 30 秒；独立守护进程在检测到主 MCP 失活后会等待 **12 秒宽限期**再接管抢卡队列，防止 ~1 秒热重载期间触发双发探测。
- **预约时间（`start_at`）**：支持本地 `HH:MM`（已过当天则顺延次日）、`next_offpeak`（下个错峰窗口）、`next_prime`（下个黄金错峰窗口）或完整 ISO 时间戳。
- **智能错峰抢卡（`off_peak_mode`）**：基于全球 GCP/Colab 欧美工作潮汐（自动换算本机时区：北京时间 `07:00–10:00` 及周末为黄金窗、`04:00–16:00` 为低谷、`16:00–次日 04:00` 为欧美高峰）并结合本地 7 天热力图实测高命中时段，支持「智能错峰变频（`adaptive`，高峰自动降频 `90–300s`、黄金窗提速 `15s`）」与「仅错峰窗口抢（`offpeak_only`，欧美高峰自动休眠等放货）」。
- **无人值守止损护栏与全自动闭环**：后台 API 抢卡与网页抢卡均支持配置抢后定时自停、闲置自停、CU 消费上限、停前备份路径、自动零浏览器挂载 Drive（支持只读 `RO` 与跨账号共享盘）以及抢后脱钩脚本完结自停（`init_auto_stop`），并在关软件后由独立守护进程无缝接管。
- **全型号芯片排队日志全量持久化**：所有芯片型号（`H100 / G4 / A100 / L4 / T4 / V6E1 / V5E1 / CPU` 等）的 API 与网页排队日志都会全量追加保存至 `<data_dir>/logs/sniper/<CHIP>.jsonl` 与 `all.jsonl`（不再受实时视图 60 条上限截断，重启与切卡均不丢失）。可在抢卡页日志卡片直接按芯片、通道、级别与关键字分页查阅，或一键导出 `.log` 文件，也支持 Agent 调用 `colab_sniper(action="logs"|"export_logs", mode="all", log_hardware="H100")` 查询。
