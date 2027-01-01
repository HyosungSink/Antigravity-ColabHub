# 进阶抢卡队列（GPU Sniper）

面对 Google Colab 稀缺高端卡（`H100 / A100 / G4 / L4 / V6E1`）容量紧张、A100 随机降级 40GB 以及高频轮询触发 HTTP 429 的痛点，[server/sniper.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/sniper.py) 提供了完整的生产级抢卡队列。

---

## 核心特性详解

### 1. 最低显存验收（Min VRAM Guard · 防 A100 40G 降级）
Google Colab 申请 `A100` 时可能会分配 40GB 或 80GB 两种显存版本。设置 `min_vram_gb=80` 后：
- 抢到实例后自动执行硬件探针读取真实 `nvidia-smi` 总显存；
- 内置合理容差（`≥ 20GB` 时容差 `2.0GB`，确保实测 `79.3 GB` 的 A100-SXM4-80GB 正常通过验收）；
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

每轮轮询都会优先尝试 `H100` → 再降级 `A100` → 再降级 `L4` → 最后 `T4 (High-RAM)`，避免死等单卡浪费时间。

### 3. 防重复开卡对账（Anti-Duplicate Allocation Guard）
网络抖动时，`client.assign()` 可能在 Google 已经成功分配 GPU 后才于本机侧报 `ReadTimeout` 或 `SSLEOFError`。若盲目重试，极易在同一账号意外开出两台付费卡。

ColabHub 的防重机制如下：
1. 每次申请前先快照当前账号的活跃实例集合 `before_eps`；
2. 仅当请求抛出**不确定类网络/超时异常**（排除明确的 429 与容量不足报错）时，立即拉取 `list_assignments` 得到 `after_eps`；
3. 若发现新增端点 `after_eps - before_eps`，立即记录 `anti_dup_recoveries` 并直接接管该实例（随后照常走显存验收与初始化脚本），绝不重复开卡。

### 4. HTTP 429 指数退避与 `Retry-After` 遵循
遇 HTTP 429 或限流提示时自动触发退避：

```text
wait = min(300, max(base * 2^min(n, 4), Retry-After))
```

其中 `n` 为连续 429 次数，基础间隔 `base` 支持 `15–300` 秒自定义。

### 5. 预约定时开抢 & 抢后自动初始化
- **`start_at`**：支持本地 `HH:MM`（如 `"02:30"`，若今日已过自动顺延至明日）或完整 ISO 8601 时间戳；队列进入预约倒计时状态，随时可取消。
- **`init_script`**：抢到并通过显存验收后，自动以脱钩后台任务（`colab_job_start`）执行初始化命令（如安装依赖、拉取数据、校验 CUDA），无需守在电脑前。
- **macOS 原生通知**：抢卡成功后自动触发系统通知提醒（伴随提示音）。

---

## 完整调用示例

```text
colab_sniper_start(
  accelerator="A100",
  fallback_accelerators="L4",
  min_vram_gb=24,
  interval=30,
  start_at="01:30",
  init_script="pip install -q vllm && nvidia-smi"
)
```
