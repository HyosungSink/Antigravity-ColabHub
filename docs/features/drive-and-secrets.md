# Google Drive 与密钥

## Google Drive 挂载

[server/drive_mount.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/drive_mount.py) 沿用 `google-colab-cli` 的 `credentials-propagation` 流程，不需要把长期 Refresh Token 传到云端虚拟机：

1. 在远端内核调用 `drive.mount('/content/drive')`；
2. 通过 Jupyter WebSocket 拦截内核的 `dfs_ephemeral` 请求；
3. 本机请求 `/tun/m/credentials-propagation/{endpoint}`；如果 Google 要求网页确认，会暂停并返回授权链接；
4. 在浏览器点允许后回到面板点确认，随后完成 `/content/drive/MyDrive` 挂载。

不要直接在 `run_colab_code` 里执行 `drive.mount()`，它会因为等不到交互输入一直阻塞。挂载请使用面板里的「挂载 Drive」按钮或 `mount_colab_drive` 工具。

### 处理 Drive FUSE 卡死（不重启内核）

长时间读写大文件时，Colab 的 Google Drive 挂载偶尔会报 `Transport endpoint is not connected` 或者访问 `/content/drive/MyDrive` 卡住。可以点实例卡片上的「修复 FUSE」，或者调用：

```text
mount_colab_drive(action="heal", session="<实例名>")
```

它的做法是：

1. 起一个独立的短超时子进程（8 秒）探测 `/content/drive/MyDrive`，避免把主内核卡死；
2. 如果目录正常就直接返回；
3. 如果确认失效，在云端执行 `fusermount -uz /content/drive` 并清理残留 FUSE 进程，再用 `force_remount=True` 重新挂载。整个过程不重启 Python 内核，显存里的模型和内存变量会保留。

## 环境变量与密钥管理

直接通过工具参数把 `WANDB_API_KEY`、`OPENAI_API_KEY` 这类密钥传给 `create_colab_runtime(env=...)`，明文会留在对话记录和工具日志里。

[server/secrets_vault.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/secrets_vault.py) 提供了基于 macOS Keychain 的管理方式：

- **存储位置**：明文值加密存在 macOS Keychain（`colabhub-secrets` 服务下），`settings.json` 里只保留变量名、掩码（如 `sk-••••4321`）和启用开关。
- **权限限制**：操作密钥的 `app_secrets` 工具标记了 `visibility: ["app"]`，只能由面板前端调用，模型看不到也无法调用。
- **变量名检查**：禁止覆盖 `PATH`、`HOME`、`CUDA_VISIBLE_DEVICES`、`HTTPS_PROXY` 等系统变量。
- **自动注入**：新建实例（`create_colab_runtime`）、接管浏览器实例、执行代码（`run_colab_code`）和启动后台任务（`colab_job_start`）时，会把已启用的密钥直接注入远端进程环境变量，不写进虚拟机磁盘文件。
- **输出脱敏**：返回代码输出、报错栈、后台任务日志和写本地日志时，会自动把已知的密钥明文替换成 `***[REDACTED:<KEY>]***`。
