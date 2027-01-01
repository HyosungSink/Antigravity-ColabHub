# 脱钩长任务托管与 0-Token 遥测

同步执行工具（`run_colab_code` / `run_colab_shell`）受限于单次请求超时与 WebSocket 长连接稳定性，不适合持续数小时的模型训练或推理批处理。**Detached Jobs（[server/detached_jobs.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/detached_jobs.py)）**彻底解决这一痛点。

---

## 1. 云端脱钩架构

调用 `colab_job_start`（或在控制台点击「后台脱钩运行」）后，ColabHub 在数秒内完成以下操作并立即返回 `job_id`：

1. 在 Colab VM 上创建隔离工作目录 `/tmp/colabhub_jobs/<job_id>/`：
   - `payload.py` 或 `payload.sh`：用户提交的代码、命令或本地脚本文件；
   - `runner.py`：以 `start_new_session=True`（独立 POSIX 进程组）拉起子进程，设置 `PYTHONUNBUFFERED=1`，合并 stdout/stderr 实时落盘至 `output.log`；
   - `pid` / `exit_code` / `finished_at`：进程状态文件；
   - `eta_until`：Auto-ETA 保护时间戳，联动云端看门狗防止误停机。
2. 密钥保险库中已启用的环境变量通过子进程内存 `env` 静默注入，**绝不写入 `/tmp` 下的任何脚本或日志文件**。
3. 本机 `<data_dir>/detached_jobs.json` 持久化任务元数据，即使重启 Antigravity 也能随时继续追踪日志。
4. 若启用 `auto_stop_on_complete=True`，任务结束后 `runner.py` 会自动调用 `google.colab.runtime.unassign()` 释放实例停止计费。

---

## 2. 0-LLM-Token 本地遥测解析器

调用 `colab_job_logs(job_id=...)` 或在控制台点击「查看日志/曲线」时，ColabHub 在本地使用纯 Python 正则解析日志流（**0 LLM Token 消耗**），自动提取四类关键信息：

### ① 进度识别与 Auto-ETA
支持自动识别以下主流训练进度格式（按优先级匹配）：
- **`tqdm` / Rich 进度条**：`45%|████▌     | 450/1000 [03:12<03:54, 2.34it/s]` → 提取百分比、步数、速率与原生剩余时间；
- **自定义进度信号**：在脚本中打印 `COLABHUB_PROGRESS: 42.5%` 或 `PROGRESS: 42/100`；
- **Step / Iter / Epoch 日志**：`Step 1200/5000`、`Epoch 3/10`。

当日志未提供原生 ETA 时，解析器自动按已耗时与完成百分比线性外推 **Auto-ETA**，并在下次轮询时将预计完成时间戳写入 VM 的 `eta_until` 文件通知云端看门狗。

### ② 实时 Loss 与指标提取
自动兼容 HuggingFace Trainer 字典日志与常规键值日志：

```text
Step 100/1000 | loss: 2.4500 | val_loss: 2.6100 | lr: 1e-4
{'loss': 1.8200, 'eval_loss': 1.9500, 'learning_rate': 8e-5, 'epoch': 2}
```

解析器会严格区分 `val_loss / eval_loss` 与 `loss / train_loss`（避免误匹配），提取至最多 80 个等距下采样点，在控制台直接绘制零依赖 **SVG 双曲线折线图**。

### ③ 报错与 Traceback 行高亮
自动扫描 `Traceback`、`CUDA out of memory`、`OutOfMemoryError`、`RuntimeError`、`ERROR`、`Segmentation fault`、`Killed` 等致命异常，记录精确行号并在 UI 顶部生成**可点击跳转的报错行按钮**。

### ④ 密钥自动脱敏
所有拉回的 `log_text` 均经过 `scrub_secrets()` 清洗，确保即便脚本误打印了环境变量也不会泄露给模型或用户屏幕。

---

## 3. 常用工具调用示例

```text
# 启动本地训练脚本（完结后自动停机）
colab_job_start(
  file_path="./train.py",
  label="resnet50-finetune",
  accelerator="L4",
  auto_stop_on_complete=True
)

# 增量拉取尾部 200 行日志与 0-Token 遥测
colab_job_logs(job_id="job-a1b2c3d4", tail_lines=200)

# 按字节偏移增量追看（适合长训练低开销轮询）
colab_job_logs(job_id="job-a1b2c3d4", offset_bytes=65536)

# 优雅终止整个进程组（含 DataLoader / DDP 子进程，不停止 VM）
colab_job_stop(job_id="job-a1b2c3d4")
```
