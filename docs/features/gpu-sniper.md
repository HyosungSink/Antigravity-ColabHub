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

### 隐私与人工验证处理

- 伴生扩展不申请 `cookies` 权限，也不请求任何外部域名，只和本地 `127.0.0.1` 以及 `colab.research.google.com` 通信。
- 每次点击前都会检查登录状态和 reCAPTCHA / 人机验证弹窗。如果出现验证，扩展会立刻停止操作并通知 ColabHub 暂停，等你自己在浏览器里处理完再点继续。

### 本地桥接接口（`http://127.0.0.1:19731`）

| 路径 | 认证方式 | 用途 |
| :--- | :--- | :--- |
| `GET /health` | 无 | 健康检查 |
| `POST /webhook/<token>` | URL 中的 Token | 接收 `colab-gpu-grabber` 或自定义 Webhook 触发接管 |
| `GET /api/state` | Bearer Token | 扩展读取当前监听状态和目标卡型 |
| `POST /api/heartbeat` | Bearer Token | 扩展上报当前轮次和页面状态 |
| `POST /api/acquired` | Bearer Token | 扩展通知网页已连接，触发接管 |
| `POST /api/pause_human` | Bearer Token | 遇到登录过期或人机验证时上报暂停 |

### 安装自带 Chrome 扩展

1. 在 Chrome 打开 `chrome://extensions`（Edge 打开 `edge://extensions`），开启「开发者模式」。
2. 点击「加载已解压的扩展程序」，选择 `~/.gemini/config/plugins/colabhub/extension`。
3. 点击扩展图标，填入 ColabHub 抢卡页显示的 Bridge 地址和 Token，点「保存并测试连接」。

### 工具示例

```text
# 开启网页接管监听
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

# 浏览器里已经连上了一台机器，直接接管
colab_web_sniper(action="adopt_now", max_runtime_minutes=120)
```

## 方式二：后台轮询抢卡

不方便开浏览器时，可以用 [server/sniper.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/sniper.py) 在服务端后台轮询：

```text
colab_sniper_start(
  accelerator="A100",
  fallback_accelerators="L4,T4:highmem",
  min_vram_gb=24,
  interval=30,
  start_at="01:30",
  init_script="pip install -q vllm && nvidia-smi"
)
```

主要行为说明：

- **显存检查（`min_vram_gb`）**：分配成功后读取真实 `nvidia-smi` 显存（>= 20GB 时留 2GB 容差，避免把实测 79.3GB 的 80GB A100 误拒）。不达标则自动释放并重试。
- **多卡顺位（`fallback_accelerators`）**：按顺序依次尝试，单项支持 `:highmem` 或 `:std` 后缀。
- **超时对账**：如果申请请求抛出超时或 502/503/504 等不确定错误，下一轮重试前会先查 `list_assignments()` 对比前后差异；如果后台其实已经分出了新卡，直接接管，避免重复开卡。
- **429 退避**：遇到限流按 `min(300, max(base * 2^min(n, 4), Retry-After))` 延长等待（`n` 为连续 429 次数，上限 300 秒）。
- **预约时间（`start_at`）**：支持本地 `HH:MM`（已过当天则顺延次日）或完整 ISO 时间戳。
