# Google Drive 与密钥

## 零浏览器 Google DriveFS 挂载（只读 + 跨账号共享盘）

自 `v1.4.0` 起，[server/drive_creds.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/drive_creds.py) 与 [server/drive_mount.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/drive_mount.py) 采用**三级凭据供给架构**，在实现「一次授权、后续永久免浏览器秒挂」的同时，确保长期 `refresh_token` 与 `client_secret` **永不离开本机 macOS Keychain**：

| 挂载模式 | 凭据供给原理 | 安全性 | 适用场景 |
| :--- | :--- | :--- | :--- |
| **模式 1：Reverse SSH 零落盘（`dfs_ssh`，默认首选）** | 本机启动仅监听 `127.0.0.1` 的轻量 GCE Metadata 服务，复用现有 OpenSSH `ControlMaster` 反向转发（`-R`）进 VM，直接启动 `/opt/google/drive/drive` | Refresh Token 与 Access Token 均不落云端磁盘，SSH 断连即失权 | 日常交互、Agent 读写数据集 |
| **模式 2：短期令牌内存 Shim（`dfs_push`，无 SSH 自动回退）** | 若 SSH 通道不可用，仅通过 `stdin` 管道向 VM 内存进程注入 60 分钟有效的短期 `access_token`（绝不写 `/tmp/dfs_creds.json`，不含 `refresh_token`），由 4 分钟保活循环在到期前静默续推 | 无长期凭据上云，无云端凭据文件 | 无法建立 SSH 隧道时的自动回退 |
| **模式 3：官方 `credentials-propagation`（`official` 兜底）** | 沿用 Google Colab 官方浏览器确认流程（`mount` → 浏览器点 Allow → `confirm`） | 官方协议，不依赖本机常在线 | 通宵合盖离线训练，或尚未完成零浏览器授权时自动回退 |

### 解锁的三项能力

1. **永久零浏览器秒挂**：在面板右上角「账号管理 → 零浏览器 Google Drive 授权」中完成一次 OAuth 授权（Token 加密存于独立 Keychain 服务 `colabhub-drive-accounts`，全程走仅面板工具 `app_auth` 不经过模型），此后任意新开 VM 直接秒挂 `/content/drive/MyDrive`。
2. **原生 FUSE 只读挂载（`read_only=True`）**：向 `/opt/google/drive/drive` 传入原生参数 `--features=...,read_only_mode:true`，在内核/FUSE 层彻底禁止写入与删除，防止训练脚本或 AI Agent 误删大容量云盘数据。
3. **跨账号共享 Drive（`drive_account`）**：DriveFS 凭据与算力账号完全解耦，可直接用 **A 号的付费 GPU** 挂载 **B 号的 20TB 大容量 Google Drive**，也可在账号抽屉中绑定默认共享盘与默认只读开关。

```text
# 自动优先走零浏览器秒挂（未授权则安全回退官方流程）
colab_drive(action="mount", session="h100-1")

# 以原生只读模式挂载另一个存储账号的 Google Drive
colab_drive(action="mount", session="h100-1", read_only=True, drive_account="storage@gmail.com")

# 安全卸载（关闭 DriveFS 与本机 Metadata 通道）
colab_drive(action="unmount", session="h100-1")
```

::: warning 卸载与重挂防误删红线
在重挂、卸载或自愈清理 `/content/drive` 目录前，远端脚本都会先读取 `/proc/mounts` 校验挂载点是否已彻底卸载；如果 FUSE 仍处于挂载状态，会立即中止并拒绝清理目录，杜绝误删真实云盘文件的风险。
:::

::: tip 安全护栏
如果显式请求了 `read_only=True` 或跨账号 `drive_account`，但目标账号尚未完成零浏览器 Drive 授权，ColabHub 会直接报错并提示先授权，**绝不会静默降级**为官方读写模式或挂载错误账号。
:::

不要直接在 `run_colab_code` 里执行 `drive.mount()`，它会因为等不到交互输入一直阻塞。挂载请使用面板里的「秒挂 Drive / 只读挂盘」按钮或 `colab_drive` 工具。

### 处理 Drive FUSE 卡死（不重启内核）

长时间读写大文件时，Colab 的 Google Drive 挂载偶尔会报 `Transport endpoint is not connected` 或者访问 `/content/drive/MyDrive` 卡住。可以点实例卡片上的「修复 FUSE」，或者调用：

```text
colab_drive(action="heal", session="<实例名>", purge_state=True)
```

它的做法是：

1. 起一个独立的短超时子进程（8 秒）探测 `/content/drive/MyDrive`，避免把主内核卡死；
2. 如果目录正常（且未传 `purge_state=True`）直接返回；
3. 若确认失效，先校验 `/proc/mounts` 安全卸载并清理残留 DriveFS 进程，传入 `purge_state=True` 时一并清理 `/root/.config/Google/DriveFS` 损坏的 sqlite 缓存，随后保留原 `mode` / `read_only` / `drive_account` 配置原地重挂。整个过程不重启 Python 内核，显存里的模型和内存变量会保留。

### 安全清理空白笔记本（`Untitled*.ipynb`）

网页端反复打开 Colab 或网页抢卡时，`My Drive/Colab Notebooks/` 下容易积累大量空白的 `Untitled1.ipynb` ~ `UntitledN.ipynb`。自 `v1.7.9` 起，[server/drive_cleanup.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/drive_cleanup.py) 复用已授权的零浏览器 DriveFS 凭据直连 Drive API v3，在面板（「账号管理」抽屉与「排队抢卡」页「清理空白笔记本」按钮）和 `colab_drive` 工具中提供安全清理能力：

- **严格目录与命名边界**：仅扫描本人 `My Drive/Colab Notebooks/` 下未进回收站、文件名匹配 `^Untitled(?:\d+)?(?:\s*\(\d+\))?\.ipynb$`、且本人拥有且具备 `canTrash` 权限的文件，不扫描共享盘或其他子目录。
- **逐文件严格空白校验**：单文件超过 256 KB 直接跳过；其余候选下载解析 `.ipynb` JSON，仅当 **0 个 cell**，或**所有 cell 源码去空白后均为空且无任何输出（`outputs`）和附件（`attachments`）** 时才判定为空白本，只要写过一行注释、代码、Markdown 文字或存在输出就跳过并列在保护名单中。
- **先预览后执行 + 仅移入回收站**：默认 `dry_run=True` 只读预览；确认执行（`dry_run=False`）前还会实时重新拉取内容做 TOCTOU 二次校验，并仅调用 `PATCH {"trashed": true}` 移入 Google Drive 回收站（可随时恢复），代码路径中不存在任何永久删除（`DELETE`）请求。

```text
# 1. 只读预览空白 Untitled*.ipynb 清单（默认 dry_run=True）
colab_drive(action="cleanup_blank_notebooks")

# 2. 确认无误后移入 Google Drive 回收站（支持指定 file_ids 精确清理勾选子集）
colab_drive(action="cleanup_blank_notebooks", dry_run=False, file_ids=["<file_id_1>", "<file_id_2>"])
```

## 环境变量与密钥管理

直接通过工具参数把 `WANDB_API_KEY`、`OPENAI_API_KEY` 这类密钥传给 `colab_runtime(action="create", env=...)`，明文会留在对话记录和工具日志里。

[server/secrets_vault.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/secrets_vault.py) 提供了基于 macOS Keychain 的管理方式：

- **存储位置**：明文值加密存在 macOS Keychain（`colabhub-secrets` 服务下），`settings.json` 里只保留变量名、掩码（如 `sk-••••4321`）和启用开关。
- **权限限制**：操作密钥的 `app_secrets` 工具标记了 `visibility: ["app"]`，只能由面板前端调用，模型看不到也无法调用。
- **变量名检查**：禁止覆盖 `PATH`、`HOME`、`CUDA_VISIBLE_DEVICES`、`HTTPS_PROXY` 等系统变量。
- **自动注入**：新建实例（`colab_runtime(action="create")`）、接管浏览器实例、执行代码（`run_colab_code`）和启动后台任务（`colab_job(action="start")`）时，会把已启用的密钥直接注入远端进程环境变量（`store_history=False`），不写进虚拟机磁盘文件。
- **输出脱敏**：返回代码输出、报错栈、后台任务日志和写本地日志时，会自动把已知的密钥明文替换成 `***[REDACTED:<KEY>]***`。
