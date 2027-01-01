# 典型实战工作流

下面结合几个高频深度学习与研发场景，演示如何把 ColabHub 的各项能力串联成高效、省钱、零中断的工作流。

---

## 场景一：多小时 PyTorch / LoRA 微调（防超时 + 防断连 + 防烧钱）

**痛点**：训练动辄 3–6 小时，同步执行必然 180s 超时；合上 Mac 后怕忘关 GPU 烧光余额，或者停机把权重抹掉。

### 推荐操作流

1. **在设置页存入密钥（仅需一次）**：在「零泄漏密钥保险库」存入 `WANDB_API_KEY`，训练脚本里直接用 `os.environ["WANDB_API_KEY"]`，密钥绝不进入对话上下文与日志。
2. **挂载 Google Drive 或配置本机 Keep Plan 目录**：
   - 在实例卡片点击「挂载 Drive」；
   - 或在看门狗策略里填写 `keep_paths="/content/checkpoints"` 与 `keep_local_dir="~/Downloads/colabhub_keep"`（即使没挂 Drive 也能停机前拉回本机）。
3. **部署云端看门狗 + 成本硬熔断**：
   ```text
   colab_watchdog(
     action="configure",
     session="train-a100",
     max_runtime_minutes=240,
     idle_stop_minutes=30,
     spending_cap_cu=30.0,
     keep_paths="/content/checkpoints",
     keep_local_dir="~/Downloads/colabhub_keep"
   )
   ```
4. **启动独立守护进程（可选，若准备关闭 Antigravity）**：
   ```text
   colab_daemon(action="start")
   ```
5. **以脱钩后台任务启动训练**：
   ```text
   colab_job_start(
     file_path="./train_lora.py",
     label="qwen-lora-v1",
     session="train-a100",
     auto_stop_on_complete=True
   )
   ```
6. **0-Token 追看进度与 Loss 曲线**：随时调用 `colab_job_logs(job_id="job-xxxxxxxx")` 或在控制台点「查看日志/曲线」，查看 `tqdm` 进度、Auto-ETA、Loss 折线图与报错高亮；如果快到 4 小时还没训完，点一下实例卡片的 **`+2h 续期`** 即可无缝延长。

---

## 场景二：精准抢一张 80GB A100（绝不接受 40GB 降级）

**痛点**：Google Colab 申请 A100 时常随机分配 40GB 版本，且高峰期频繁遇到容量不足或 HTTP 429 限流。

### 推荐配置

在「抢卡」页选择 `A100`，设置：
- **最低显存验收**：`≥ 80 GB (防 A100 40G 降级)`
- **预约时间（可选）**：`02:00`（避开高峰）
- **抢后初始化脚本**：`pip install -q flash-attn accelerate && nvidia-smi`

或直接由 Agent 调用：

```text
colab_sniper_start(
  accelerator="A100",
  min_vram_gb=80,
  interval=30,
  start_at="02:00",
  init_script="pip install -q accelerate && nvidia-smi"
)
```

执行效果：
- 若抽到 40GB A100，ColabHub 自动记录拦截日志、立即调用 `stop_runtime` 止损并继续重试；
- 若申请请求因网络抖动超时，内置 **Anti-Duplicate 对账** 会先拉 `list_assignments` 确认是否已出机，避免重复开出两台付费卡；
- 抽到真正 80GB（实测 ~79.x GB）后自动停止排队、发出 macOS 通知，并启动初始化脚本。

---

## 场景三：在 Mac 浏览器直连云端 TensorBoard / Gradio / vLLM + IDE Remote-SSH

**痛点**：Colab 限制单实例 SSH 并发会话数（容易触发 HTTP 429），且裸 `colab ssh` 不支持免 TUN 代理。

### 推荐操作流

1. **云端拉起服务**（以 TensorBoard 与 vLLM 为例）：
   ```text
   colab_job_start(command="tensorboard --logdir /content/runs --port 6006 --bind_all", label="tb")
   colab_job_start(command="vllm serve Qwen/Qwen2.5-7B-Instruct --port 8000", label="vllm")
   ```
2. **一键开启多路复用本地端口转发**（共用同一条 `ControlMaster` 隧道，绝不互踢）：
   ```text
   colab_port_forward(action="start", remote_port=6006, label="TensorBoard")
   colab_port_forward(action="start", remote_port=8000, label="vLLM")
   ```
   此时本机浏览器直接访问 `http://127.0.0.1:6006`，本地代码直接请求 `http://127.0.0.1:8000/v1`！
3. **终端或 IDE Remote-SSH 直连同一台机器**：
   ```text
   colab_ssh_config(write_ssh_config=True)
   ```
   写入 `~/.ssh/config` 后，在终端执行 `ssh colabhub-<session>` 即可秒连 `/content`（复用同一条 `ControlMaster` 通道）。

---

## 场景四：批量执行本地 `.ipynb` 并写回结果

如果已有现成的 Jupyter Notebook，无需手动上传到网页版 Colab：

```text
run_colab_notebook(
  notebook_path="./experiments/eval.ipynb",
  accelerator="L4",
  auto_create=True,
  auto_stop=True,
  in_place=True
)
```

ColabHub 会逐 Cell 在云端执行，将文本输出、错误信息与图像产出标准写回 `.ipynb` 单元格，完成后自动释放 L4 停止计费。
