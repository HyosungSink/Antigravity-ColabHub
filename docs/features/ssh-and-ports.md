# SSH 与端口转发

Google Colab 运行时提供了 `/colab/ssh` WebSocket 接口。直接用官方 `colab ssh` 会有几个限制：只认单账号旧凭据、不能直接走本机代理（不开 TUN 时），而且单台实例同时开多条 SSH 连接容易触发 HTTP 429。

[server/ssh_bridge.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/ssh_bridge.py) 和 [server/ssh_tunnel.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/ssh_tunnel.py) 用 OpenSSH `ControlMaster` 复用单条连接，并通过本地代理桥接 WebSocket。

## 连接结构

```text
127.0.0.1:6006 (TensorBoard) ─┐
127.0.0.1:8000 (vLLM API)    ─┼──► OpenSSH ControlMaster (单条 Socket)
终端 / Remote-SSH            ─┘          │
                                         ▼ ProxyCommand
                                ssh_bridge.py (Keychain + 代理)
                                         │ wss://.../colab/ssh
                                         ▼
                                   Colab VM sshd
```

- **单连接复用**：每台实例只建一条 `ControlMaster` 连接（`ControlPersist=10m`），多个端口转发和终端窗口通过 `ssh -S <sock> -O forward/cancel` 复用它，避免并发数超限。macOS 上如果数据目录路径过长触发 Unix Socket 104 字节限制，会自动改放到 `/tmp/ch-ssh-<uid>/cm-<hash>.sock`（`0700` 权限）。
- **Ed25519 密钥**：Colab 服务端不接受 `ssh-rsa` 公钥，只接受 `ssh-ed25519` 或 `ecdsa-sha2-nistp*`。默认复用本机 `~/.ssh/id_ed25519` 或 `~/.ssh/id_ecdsa`；如果都没有，会在 `<data_dir>/ssh/id_ed25519` 自动生成一对（`0600` 权限）。
- **代理兼容**：`ssh_bridge.py` 启动时同步 ColabHub 的代理设置，不需要开全局 TUN 也能通过 Clash / SOCKS5 / HTTPS 代理连上 `/colab/ssh`。

## 常用端口

| 服务 | 默认远端端口 | 本机地址 |
| :--- | :---: | :--- |
| TensorBoard | `6006` | `http://127.0.0.1:6006` |
| Gradio | `7860` | `http://127.0.0.1:7860` |
| vLLM / OpenAI API | `8000` | `http://127.0.0.1:8000` |
| ComfyUI | `8188` | `http://127.0.0.1:8188` |
| Jupyter | `8888` | `http://127.0.0.1:8888` |

## 端口转发

```text
# 把云端 6006 转发到本机 6006
colab_ssh(action="forward_start", remote_port=6006, label="TensorBoard")

# 本机 8000 被占用时，改映射到 18000
colab_ssh(action="forward_start", remote_port=8000, local_port=18000, label="vLLM")

# 查看当前转发列表
colab_ssh(action="forward_list")

# 关闭某一条转发
colab_ssh(action="forward_stop", local_port=6006)

# 关闭全部转发与主控连接
colab_ssh(action="forward_stop_all")
```

## 终端与 Remote-SSH 登录

生成配置并写入 `~/.ssh/config`（以注释块包裹，重复调用只会更新对应片段，不会改动你原本的配置）：

```text
colab_ssh(action="config", write_ssh_config=True)
```

之后可以直接在终端或支持 Remote-SSH 的编辑器里连接：

```bash
ssh colabhub-<session>
```

如果之前外部终端异常断开导致云端残留了 `sshd` 会话并报 `HTTP 429`，在 `colab_ssh(action="config"|"forward_start", force=True)` 里传入 `force=True`，会先清理远端残留进程再重新建立连接。

## 内嵌 `xterm.js` 交互式 SSH 终端

在面板的「控制台与终端」标签页或实例卡片点击「SSH 终端」，可以直接在侧边栏打开基于 `xterm.js` 与本机 PTY（[server/terminal_pty.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/terminal_pty.py)）的真终端：

- 复用同一条 `ControlMaster` SSH 连接，不额外占用连接额度，也自动沿用免 TUN 代理；
- 支持完整 VT100 / 256 色终端交互，可直接运行 `nvtop`、`htop`、`tmux`、`vim` 等全屏 TUI 程序；
- 自动适配侧边栏尺寸缩放，支持 `Ctrl+C`、清屏、切换标签暂停轮询以及重连时回放缓冲输出。

## ControlMaster SSH `rsync` 断点续传

`colab_files(action="upload")` 与 `colab_files(action="download")` 会在传输大文件（默认超过 `rsync_threshold_mb = 16 MB`）或整个目录时，自动复用 `ControlMaster` SSH 隧道切换为 `rsync --partial --inplace`（带压缩与断点续传），也可以通过参数 `use_rsync=True` / `False` 显式控制：

```text
# 上传大数据集目录（自动走 SSH rsync）
colab_files(action="upload", local_path="/Users/you/datasets/imagenet_subset", remote_path="/content/data", use_rsync=True)

# 拉回大型 Checkpoint 权重文件
colab_files(action="download", remote_path="/content/checkpoints/model.safetensors", local_path="~/Downloads", use_rsync=True)
```
