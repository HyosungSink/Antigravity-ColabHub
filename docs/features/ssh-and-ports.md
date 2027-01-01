# ControlMaster SSH 与本地端口转发

Google Colab 原生提供 `/colab/ssh` WebSocket 端点，但直接调用官方 `colab ssh` 存在三个痛点：① 仅支持单账号旧凭据库；② 不兼容免 TUN 代理；③ 单实例严格限制 SSH 并发会话数（容易触发 HTTP 429 互踢）。

ColabHub 通过 [server/ssh_bridge.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/ssh_bridge.py) 与 [server/ssh_tunnel.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/ssh_tunnel.py) 一次性解决了这三个问题。

---

## 架构亮点

```text
浏览器 / 本地程序 ──► 127.0.0.1:6006 (TensorBoard) ─┐
浏览器 / 本地程序 ──► 127.0.0.1:8000 (vLLM API)    ─┼──► OpenSSH ControlMaster (单条 Socket)
终端 / Remote-SSH ──► ssh colabhub-a100            ─┘          │
                                                               ▼ ProxyCommand
                                                      ssh_bridge.py (Keychain + 免 TUN 代理)
                                                               │ wss://.../colab/ssh
                                                               ▼
                                                        Colab VM sshd
```

1. **单连接 `ControlMaster` 多路复用**
   - 每台 Colab 实例只建立 **一条** 主控 SSH 连接（`ControlMaster=auto`、`ControlPersist=10m`），多个本地端口转发与终端会话全部经 `ssh -S <sock> -O forward/cancel` 复用该连接，**彻底消除 HTTP 429 并发会话上限**。
   - 自动适配 macOS Unix Domain Socket 的 **104 字节 `sun_path` 长度限制**：若数据目录路径偏长，自动回退到用户独占的 `/tmp/ch-ssh-<uid>/cm-<hash>.sock`（权限 `0700`）。
2. **自动 Ed25519 密钥管理（杜绝 RSA 拒连）**
   - Google Colab 服务端拒绝 `ssh-rsa` 公钥，仅接受 `ssh-ed25519` 或 `ecdsa-sha2-nistp*`。
   - ColabHub 优先复用本机 `~/.ssh/id_ed25519` / `~/.ssh/id_ecdsa`；若都不存在，自动在 `<data_dir>/ssh/id_ed25519` 生成专用 Ed25519 密钥对（`0600` 权限），开箱零配置。
3. **透明走免 TUN 代理**
   - `ssh_bridge.py` 启动时自动调用 `sync_process_proxy_env()`，使 `/colab/ssh` 的 WebSocket 连接原生穿过 Clash / SOCKS5 / HTTPS 代理隧道。

---

## 常用端口一键预设

| 服务 | 默认远端端口 | 本机访问地址 |
| :--- | :---: | :--- |
| **TensorBoard** | `6006` | `http://127.0.0.1:6006` |
| **Gradio** | `7860` | `http://127.0.0.1:7860` |
| **vLLM / OpenAI API** | `8000` | `http://127.0.0.1:8000` |
| **ComfyUI** | `8188` | `http://127.0.0.1:8188` |
| **Jupyter** | `8888` | `http://127.0.0.1:8888` |

---

## 操作方式

### 1. 开启与管理本地端口转发

```text
# 转发 TensorBoard 到本机 6006
colab_port_forward(action="start", remote_port=6006, label="TensorBoard")

# 转发远端 8000 到本机 18000（避免本机 8000 冲突）
colab_port_forward(action="start", remote_port=8000, local_port=18000, label="vLLM")

# 查看所有活跃转发
colab_port_forward(action="list")

# 关闭单条转发（不影响其他端口）
colab_port_forward(action="stop", local_port=6006)

# 关闭全部转发及 ControlMaster
colab_port_forward(action="stop_all")
```

### 2. 终端直连与 IDE Remote-SSH

```text
# 生成配置并安全写入 ~/.ssh/config（以标记块幂等更新，不破坏已有配置）
colab_ssh_config(write_ssh_config=True)
```

写入后即可直接在任意终端或 Remote-SSH 客户端连接：

```bash
ssh colabhub-<session>
```

::: tip 遇到 HTTP 429 残留会话怎么办？
若之前有其他终端异常断开导致云端 `sshd` 会话残留，调用 `colab_ssh_config(force=True)` 或 `colab_port_forward(action="start", remote_port=6006, force=True)` 会自动先在云端清理僵尸 `sshd` 子进程再重建连接。
:::
