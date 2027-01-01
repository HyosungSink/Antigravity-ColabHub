# 抢卡队列：网页端抢卡（路线 1）与后台 CLI 抢卡

Google Colab 稀缺高端卡（`H100 / G4 / A100 80GB / L4 / V6E1`）在高峰期常出现旧 CLI 通道（`/tun/m/assign`）30 秒边缘超时（HTTP 503）且分配权重低于网页端的问题。Antigravity-ColabHub 提供**双模式抢卡**：

1. **网页抢卡 · 路线 1（推荐 · 最高权重）**：由真实浏览器走 Colab Web 原生分配通道，抢到瞬间由 [server/web_sniper_bridge.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/web_sniper_bridge.py) 自动接管（`_adopt_assignment()`）并串联显存验收、密钥内存注入、Watchdog 与初始化任务；
2. **后台 CLI 抢卡（无浏览器模式）**：由 [server/sniper.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/sniper.py) 在服务端纯后台轮询，适合夜间定时挂机与多账号轮询。

---

## 一、路线 1：网页端抢卡 + 本地自动接管（Web Adopt）

### 原理解耦：浏览器负责抢，ColabHub 负责干活
你在 Chrome / Edge 的 `https://colab.research.google.com/` 上抢到的任意 GPU 实例，会立即出现在同一 Google 账号的 `client.list_assignments()` 中，并携带完整的 `runtime_proxy_info (url + token)`。

ColabHub 的路线 1 通过 **本地 `127.0.0.1` 鉴权回环桥接**（默认固定端口 `19731`，持久化随机 Token，零 Cookie 窃取、严格 CORS 白名单）实现三种无缝接入方式：

| 接入方式 | 是否需要安装扩展 | 触发延迟 | 适用场景 |
| :--- | :---: | :---: | :--- |
| **手动浏览器连接 + Web Adopt** | 无需扩展 | 5–8 秒（或点击「立即接管」瞬时接管） | 临时手动在 Colab 网页点连接后无缝转入 ColabHub 控制台 / SSH / 看门狗 |
| **搭配 `colab-gpu-grabber` Webhook** | 已有第三方 MIT 扩展 | `< 100 ms`（Webhook 瞬时唤醒） | 已使用 `colab-gpu-grabber` v3.2.2，将 ColabHub Webhook URL 填入自定义推送即可 |
| **内置 Chrome MV3 伴生扩展（`extension/`）** | 30 秒加载仓库自带扩展 | `< 100 ms`（双向联动） | 在 Antigravity 面板下发目标顺位，由浏览器自动切卡连接并实时回传状态 |

### 接管后全自动流水线
开启「网页接管监听」时，ColabHub 会先快照当前存量实例（`baseline_endpoints`）避免误接旧卡。一旦浏览器抢到新实例并触发 Webhook 或巡检命中，自动依次执行：

1. **无缝纳管**：调用 `engine.adopt_web_assignment()` 注册为托管会话并设为当前激活实例；
2. **内存静默密钥注入**：若 OS Keychain 密钥保险库已配置启用项，自动注入内核环境变量（绝不写云端磁盘）；
3. **真实硬件与显存验收**：运行硬件探针获取真实 GPU 型号、显存与 GCP 机房；若设置了 `min_vram_gb=80` 且勾选「显存不达标自动释放重抽」，实测 40GB 降级 A100 时立即释放并继续等待；
4. **自动部署云端看门狗**：按预设自动下发 `max_runtime_minutes`、`idle_stop_minutes`、`spending_cap_cu` 与 Keep Plan；
5. **自动启动初始化长任务**：若配置了 `init_script`，自动以脱钩后台任务（`colab_job_start`）运行并发送 macOS 系统通知。

### 安全与人工介入约束
- **零 Cookie 窃取**：扩展不申请 `cookies` 权限，所有回环请求仅限 `127.0.0.1` + Bearer Token 校验，仅允许 `chrome-extension://` 与 `https://colab.research.google.com` 跨域来源；
- **人机验证严格暂停**：伴生扩展在每次操作前均检测 Google 登录态与 reCAPTCHA / 人机验证弹窗；一旦触发，立即停止一切点击并回调 `POST /api/pause_human` 发出桌面提醒，等待你自己在 Chrome 中手动处理后点击恢复。

### 本地桥接端点一览（`http://127.0.0.1:19731`）

| 端点 | 鉴权 | 用途 |
| :--- | :---: | :--- |
| `GET /health` | 无需 | 存活探测（不返回任何敏感信息） |
| `POST /webhook/<token>` | 路径 Token | 通用 Webhook（直接兼容 `colab-gpu-grabber` 自定义推送与 `curl`） |
| `GET /api/state` | Bearer Token | 伴生扩展拉取 Antigravity 下发的目标卡型、顺位与暂停状态 |
| `POST /api/heartbeat` | Bearer Token | 伴生扩展上报轮次、当前尝试卡型与标签页状态 |
| `POST /api/acquired` | Bearer Token | 伴生扩展上报网页已连上算力，瞬时触发自动接管 |
| `POST /api/pause_human` | Bearer Token | 检测到登录过期或人机验证时上报暂停并通知人工介入 |

### 伴生扩展安装步骤（30 秒）
1. 在 Chrome 打开 `chrome://extensions`（Edge 打开 `edge://extensions`），开启右上角「开发者模式」；
2. 点击「加载已解压的扩展程序」，选择插件内的 `extension/` 目录（默认 `~/.gemini/config/plugins/colabhub/extension`）；
3. 在 Antigravity ColabHub「排队抢卡 → 网页抢卡 · 路线 1」复制 **Bridge 地址** 与 **Bridge Token**，填入扩展弹窗并点击「保存并测试连接」。

### `colab_web_sniper` 调用示例

```text
# 1. 启动网页接管监听（配合浏览器手动点连、colab-gpu-grabber Webhook 或伴生扩展）
colab_web_sniper(
  action="start",
  accelerator="H100",
  fallback_accelerators="G4,A100",
  min_vram_gb=80,
  auto_reject_low_vram=True,
  max_runtime_minutes=180,
  idle_stop_minutes=30,
  init_script="pip install -q vllm && nvidia-smi"
)

# 2. 如果你已在浏览器手动连上了一张卡，直接一句话立即接管
colab_web_sniper(action="adopt_now", max_runtime_minutes=120)
```

---

## 二、后台 CLI 抢卡队列（无浏览器模式）

无需打开浏览器时，仍可使用 `colab_sniper_start` 在后台纯 CLI 轮询抢卡，支持以下核心机制：

### 1. 最低显存验收（Min VRAM Guard · 防 A100 40G 降级）
Google Colab 申请 `A100` 时可能会分配 40GB 或 80GB 两种显存版本。设置 `min_vram_gb=80` 后：
- 抢到实例后自动执行硬件探针读取真实 `nvidia-smi` 总显存；
- 内置合理容差（`>= 20GB` 时容差 `2.0GB`，确保实测 `79.3 GB` 的 A100-SXM4-80GB 正常通过验收）；
- 若实测为 `40.0 GB` 不达标，立即记录 `vram_rejections`、调用 `stop_runtime` 释放降级实例止损，并在下一周期继续重抽。

### 2. 多规格优先级回退队列（Priority Fallback Queue）
通过 `fallback_accelerators` 按严格优先级依次尝试多种规格，支持为单个条目附加 `:highmem` 或 `:std` 修饰符：

```text
colab_sniper_start(
  accelerator="H100",
  fallback_accelerators="A100,L4,T4:highmem",
  interval=30
)
```

每轮轮询都会优先尝试 `H100` -> 再降级 `A100` -> 再降级 `L4` -> 最后 `T4 (High-RAM)`。

### 3. 防重复开卡对账（Anti-Duplicate Allocation Guard）
网络抖动时，`client.assign()` 可能在 Google 已经成功分配 GPU 后才于本机侧报 `ReadTimeout`、`HTTP 503` 或 `SSLEOFError`。ColabHub 每次申请前先快照 `before_eps`，仅当请求抛出不确定类网络/超时异常时重新拉取 `list_assignments`，若发现新增端点 `after_eps - before_eps` 则直接接管，避免重复开出多张付费卡。

### 4. HTTP 429 指数退避与 `Retry-After` 遵循
遇 HTTP 429 或限流提示时自动触发退避：

```text
wait = min(300, max(base * 2^min(n, 4), Retry-After))
```

其中 `n` 为连续 429 次数，基础间隔 `base` 支持 `15–300` 秒自定义。

### 5. 预约定时开抢与抢后自动初始化
- **`start_at`**：支持本地 `HH:MM`（如 `"02:30"`，若今日已过自动顺延至明日）或完整 ISO 8601 时间戳；
- **`init_script`**：抢到并通过显存验收后自动以脱钩后台任务（`colab_job_start`）执行初始化命令并触发 macOS 系统通知。
