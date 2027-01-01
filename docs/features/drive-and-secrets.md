# Google Drive 挂载自愈与零泄漏密钥保险库

---

## 1. Google Drive 官方协议挂载与 FUSE 原地自愈

### 官方 `credentials-propagation` 挂载协议
ColabHub（[server/drive_mount.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/drive_mount.py)）完整复现了 `google-colab-cli` 官方 Drive 挂载流程，**不向云端临时 VM 上传长期 Refresh Token**：

1. 在云端执行 `from google.colab import drive; drive.mount('/content/drive')`；
2. 通过 Jupyter WebSocket 拦截内核发出的 `dfs_ephemeral` `colab_request`；
3. 本机直连 `/tun/m/credentials-propagation/{endpoint}`；若 Google 需要浏览器二次确认，暂停挂钩并返回官方 `unauthorized_redirect_uri`；
4. 用户点击允许并确认后下发 `dryrun=false` + `colab_reply`，数秒内完成 `/content/drive/MyDrive` 挂载。

::: warning 不要在 `run_colab_code` 中裸调 `drive.mount()`
直接运行 `drive.mount()` 会无限阻塞等待交互式凭证。请始终使用面板「挂载 Drive」按钮或 `mount_colab_drive` 工具。
:::

### Drive FUSE 假死原地自愈（不重启 GPU 内核）
长时间训练读写大文件时，Colab 的 Google Drive FUSE 偶发出现 `Transport endpoint is not connected` 或目录 `stat` 卡死。传统做法往往只能重启整个运行时，导致显存里的模型状态全丢。

使用 **`mount_colab_drive(action="heal")`**（或实例卡片上的 **「修复 FUSE」** 按钮）：
1. 在独立子进程中限时 8 秒探测 `/content/drive/MyDrive`（绝不把主 Python 内核卡死）；
2. 若健康正常，直接返回目录项数并结束；
3. 若检测到假死或断开，立即在云端执行 `fusermount -uz /content/drive` 与清理残留 `drive` FUSE 进程，随后以 `force_remount=True` 原地重挂——**全程不重启 Python 内核，已加载的权重与 GPU 显存 100% 保留**。

---

## 2. 零泄漏密钥保险库（Secrets Vault）

在常规 AI Agent 工作流里，如果通过 `create_colab_runtime(env={"WANDB_API_KEY": "..."})` 传递密钥，明文 Token 会不可避免地进入对话历史与工具日志。

[server/secrets_vault.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/secrets_vault.py) 提供端到端零泄漏方案：

| 安全层次 | 具体措施 |
| :--- | :--- |
| **加密存储** | 密钥明文仅存于系统凭据库（macOS Keychain `service="colabhub-secrets"`），`settings.json` 只记录变量名、掩码预览（如 `sk-••••4321`）与启用状态 |
| **AI 边界隔离** | 增删改查工具 `app_secrets` 严格声明 `visibility: ["app"]`，**对 LLM 不可见、不可调用** |
| **保留变量保护** | 禁止覆盖 `PATH`、`HOME`、`CUDA_VISIBLE_DEVICES`、`HTTPS_PROXY` 等系统关键环境变量 |
| **静默内存注入** | 建机（`create_colab_runtime`）、执行代码（`run_colab_code`）与脱钩后台任务（`colab_job_start`）自动将已启用密钥注入远端进程内存，**不写入云端 `/tmp` 磁盘** |
| **全链路输出脱敏** | `scrub_secrets()` 自动拦截并替换 `stdout`、`stderr`、`display`、`traceback`、脱钩任务日志及本机 `colabhub.log` 中的任意密钥明文为 `***[REDACTED:<KEY>]***` |
