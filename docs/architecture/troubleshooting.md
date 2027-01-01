# 常见问题

## 代理与网络

### 开了 Clash，为什么面板显示「应用层直连 · 已由系统 TUN 接管」？

这是正常状态。Clash 开启 TUN 模式后，系统流量已经在网卡层（例如 macOS 的 `utun5`）走代理了。ColabHub 识别到 TUN 路由后会主动跳过应用层代理端口，避免再套一层代理。此时请求已经经过 Clash，不需要额外配置。

### 关掉 TUN 和系统代理后还能连上吗？

可以。设置页默认开启了「自动发现本机代理端口」，在没有 TUN 和系统代理时，ColabHub 会探测 `7897 / 7890 / 10808 / 10809 / 1080 / 20171` 等本地端口并测试能否连通 Google，可用时临时转发过去；代理软件关掉后会自动回退直连。

### 代理需要账号密码或用了非标准端口

在设置页勾选「固定指定独立代理端口」，填入完整地址（如 `socks5://user:pass@127.0.0.1:1088`），先点「测试连通」再保存。如果有多条代理，可以在「备用代理」里填多个地址（逗号隔开），主地址异常时自动切过去。

## 登录与授权

### 粘贴授权码后提示 `scope has changed`

在 Google 授权确认页面必须勾选 **全选**。漏勾权限会导致 OAuth 校验失败，重新点「打开 Google 授权页」勾选全部权限后再复制新授权码即可。

## SSH 与端口转发

### 连接时报错 `HTTP 429 already-active-session`

Colab 限制单台实例同时存在的 SSH 会话数。如果之前外部终端异常断开在云端留下了僵尸 `sshd` 进程，传入 `force=True` 会先清理再重连：

```text
colab_ssh(action="forward_start", remote_port=6006, force=True)
# 或
colab_ssh(action="config", force=True, write_ssh_config=True)
```

### 报错提示公钥类型被拒绝

Colab 服务端不接受 RSA 公钥（`ssh-rsa`），只支持 `ssh-ed25519` 或 `ecdsa-sha2-nistp*`。不要手动传 `id_rsa`；留空 `identity` 参数时 ColabHub 会自动使用 `~/.ssh/id_ed25519` 或在数据目录生成一对新的 Ed25519 密钥。

### 报错 `HTTP 404: Endpoint not found (/colab/ssh)`

部分旧实例或未启用 SSH 端点的运行时不支持 `/colab/ssh`，新建一台实例即可。

## Google Drive

### 训练中途 `/content/drive/MyDrive` 报 `Transport endpoint is not connected` 或卡死

不需要重启运行时。在实例卡片点击「修复 FUSE」，或者运行：

```text
colab_drive(action="heal", session="<实例名>")
```

ColabHub 会在云端卸载失效挂载点并重新挂载，Python 内核和显存里的状态不会丢。

## 查看日志

排障时可以直接看本地日志文件（已自动过滤密钥明文）：

```bash
tail -n 100 ~/.gemini/antigravity/plugin_data/colabhub/logs/colabhub.log
tail -n 100 ~/.gemini/antigravity/plugin_data/colabhub/logs/daemon.log
```
