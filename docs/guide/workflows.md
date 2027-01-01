# 常见用法

下面列出几种日常使用中比较典型的组合方式，可以直接在对话里让 Agent 按类似参数调用，也可以在面板中对应操作。

## 1. 跑几小时的训练并防止忘关机

同步执行工具（`run_colab_code` / `run_colab_shell`）默认有单次超时，跑长时间训练建议用后台任务配合自动关机：

1. 如果脚本需要 `WANDB_API_KEY` 这类环境变量，先在面板设置抽屉的「密钥管理」里填好。远端运行时会自动注入进程内存，不需要写进命令参数。
2. 给实例配好自动关机规则和停机前备份目录：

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

3. 如果准备关闭 Antigravity，可以顺手拉起独立后台进程，继续负责保活、费用检查和记账：

```text
colab_watchdog(action="daemon_start")
```

4. 提交本地脚本到后台运行，并在跑完后自动释放机器：

```text
colab_job(
  action="start",
  file_path="./train_lora.py",
  label="qwen-lora-v1",
  session="train-a100",
  auto_stop_on_complete=True
)
```

5. 随时调用 `colab_job(action="logs", job_id="...")` 或在控制台打开任务详情，查看进度、ETA 和 Loss 曲线。如果 4 小时快到了还没训完，在概览页点 `+2h` 延长即可。

## 2. 抢 80GB A100（避开 40GB）

Colab 申请 A100 时有时会分到 40GB 版本，而且高峰期 CLI 通道容易超时。

- **方式 A：浏览器抢卡 + 自动接管（推荐）**

  先在 ColabHub 启动接管监听，再通过 Chrome 伴生扩展、`colab-gpu-grabber` Webhook 或手动在浏览器点连接：

  ```text
  colab_sniper(
    mode="web",
    action="start",
    accelerator="A100",
    fallback_accelerators="L4",
    min_vram_gb=80,
    auto_reject_low_vram=True,
    max_runtime_minutes=180,
    init_script="pip install -q accelerate && nvidia-smi"
  )
  ```

  浏览器连上之后，ColabHub 会自动接管并检测真实显存。如果实测只有 40GB，会自动释放并继续等。

- **方式 B：后台轮询抢卡（不需要开浏览器）**

  ```text
  colab_sniper(
    mode="poll",
    action="start",
    accelerator="A100",
    min_vram_gb=80,
    interval=30,
    start_at="02:00",
    init_script="pip install -q accelerate && nvidia-smi"
  )
  ```

## 3. 本机访问云端 TensorBoard / vLLM 并用终端 SSH 登录

先在云端后台起服务：

```text
colab_job(action="start", command="tensorboard --logdir /content/runs --port 6006 --bind_all", label="tb")
colab_job(action="start", command="vllm serve Qwen/Qwen2.5-7B-Instruct --port 8000", label="vllm")
```

把端口转发到本机（多个端口复用同一条 SSH 连接，不会因为并发数超限报 429）：

```text
colab_ssh(action="forward_start", remote_port=6006, label="TensorBoard")
colab_ssh(action="forward_start", remote_port=8000, label="vLLM")
```

然后本机直接访问 `http://127.0.0.1:6006` 和 `http://127.0.0.1:8000/v1`。如果还要用终端或 IDE Remote-SSH 登录同一台机器，写入 SSH 配置后直接连即可：

```text
colab_ssh(action="config", write_ssh_config=True)
```

```bash
ssh colabhub-<session>
```

## 4. 跑本地 `.ipynb` 并把输出写回原文件

```text
run_colab_notebook(
  notebook_path="./experiments/eval.ipynb",
  accelerator="L4",
  auto_create=True,
  auto_stop=True,
  in_place=True
)
```

ColabHub 会逐个运行单元格，把标准输出、报错和图片写回原 `.ipynb`，跑完后自动释放实例。
