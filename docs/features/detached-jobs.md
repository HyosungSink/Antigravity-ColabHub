# 后台任务

`run_colab_code` 和 `run_colab_shell` 适合跑几十秒到一两分钟的脚本，受单次工具超时限制，不适合持续数小时的训练。需要长时间运行时，可以用后台任务功能（[server/detached_jobs.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/detached_jobs.py)）。

## 运行方式

调用 `colab_job(action="start", ...)` 或在控制台点击「后台运行」后，服务端会做这几件事，然后立刻返回 `job_id`：

1. 在云端虚拟机创建 `/tmp/colabhub_jobs/<job_id>/`，写入：
   - `payload.py` 或 `payload.sh`：提交的代码、命令或上传的本地脚本；
   - `runner.py`：以独立进程组（`start_new_session=True`）启动子进程，设置 `PYTHONUNBUFFERED=1`，把 stdout 和 stderr 持续写入 `output.log`；
   - `pid`、`exit_code`、`finished_at`：进程状态文件；
   - `eta_until`：预计结束时间戳，供云端自动关机脚本参考，避免训练中途被误判为空闲。
2. 如果在设置里启用了系统钥匙串密钥，会直接注入到子进程环境变量中，不会写进 `/tmp` 下的文件。
3. 本机在 `<data_dir>/detached_jobs.json` 记录任务元信息，重启 Antigravity 后仍可继续查日志。
4. 传入 `auto_stop_on_complete=True` 时，任务退出后 `runner.py` 会调用 `google.colab.runtime.unassign()` 自动释放虚拟机。

## 本地日志解析

调用 `colab_job(action="logs", job_id=...)` 时，ColabHub 会在本地直接用正则分析拉回的日志文本（不消耗模型 Token），提取以下信息：

- **进度与剩余时间**：识别 `tqdm` / Rich 进度条、`Step 1200/5000`、`Epoch 3/10`，也支持脚本主动打印 `COLABHUB_PROGRESS: 42.5%` 或 `PROGRESS: 42/100`。如果日志里没有自带剩余时间，会按已运行时间和当前百分比推算 ETA，并同步写入虚拟机的 `eta_until`。
- **Loss 曲线**：解析常见的键值对日志和 HuggingFace Trainer 字典日志，例如：

  ```text
  Step 100/1000 | loss: 2.4500 | val_loss: 2.6100 | lr: 1e-4
  {'loss': 1.8200, 'eval_loss': 1.9500, 'learning_rate': 8e-5, 'epoch': 2}
  ```

  区分 `loss` / `train_loss` 与 `val_loss` / `eval_loss`，最多保留 80 个采样点用于在控制台绘制折线图。
- **报错定位**：标出包含 `Traceback`、`CUDA out of memory`、`OutOfMemoryError`、`RuntimeError`、`ERROR`、`Segmentation fault`、`Killed` 的行号，控制台点击即可滚动到对应行。
- **日志脱敏**：返回前调用 `scrub_secrets()` 替换掉已配置的密钥明文。

## 示例

```text
# 提交本地脚本并在结束后自动停止实例
colab_job(
  action="start",
  file_path="./train.py",
  label="resnet50-finetune",
  accelerator="L4",
  auto_stop_on_complete=True
)

# 查看尾部 200 行日志及解析后的进度/指标
colab_job(action="logs", job_id="job-a1b2c3d4", tail_lines=200)

# 按字节偏移增量读取
colab_job(action="logs", job_id="job-a1b2c3d4", offset_bytes=65536)

# 终止任务进程组（保留虚拟机）
colab_job(action="stop", job_id="job-a1b2c3d4")
```
