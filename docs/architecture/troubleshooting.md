# 常见问题与故障排查

## 1. 代理与网络相关

### 开了 Clash，为什么面板显示 `应用层直连 · 已由系统 TUN (utun5) 自动接管`？
这是**完全正常且最优**的状态。你当前开启了 Clash 的 TUN 模式（虚拟网卡接管系统内核路由），ColabHub 识别到 `utun` 路由后会刻意跳过应用层代理端口，避免出现「应用层代理 → TUN 虚拟网卡」双重转发。你发出的所有 Colab 请求都已经在走 Clash 了，无需配置任何代理地址。

### 关闭 Clash TUN 且关闭「系统代理」后还能连上吗？
可以。只要设置页的「自动发现本机 Clash / 代理端口」保持勾选（默认开启），ColabHub 会在无 TUN 且无系统代理时自动扫描本机常见端口（`7897 / 7890 / 10808 / 10809 / 1080 / 20171`），验证可达 `colaboratory.googleapis.com` 后以 **`自动免 TUN (auto_local)`** 临时接入，且 Clash 关闭时会自动回退直连。

### 使用自带密码的代理或非标准端口报 `ProxyError`
在设置页勾选「固定指定独立代理端口」，填入完整 URL（例如 `socks5://user:pass@127.0.0.1:1088`），点击 **「测试连通」** 与 **「保存代理（即时生效）」**。若代理有多个出口节点，还可在「备用代理故障转移池」填入备选地址，主节点异常时自动熔断 60 秒切换。

---

## 2. OAuth 授权相关

### 粘贴授权码后提示 `未勾选全部所需权限 (scope has changed)`
Google 授权确认页中若未勾选全部权限复选框，OAuth 库会因 Scope 不匹配而拒绝。请重新点击 **「1. 打开 Google 授权页」**，在权限页务必勾选 **「全选」** 后再复制新授权码完成授权。

---

## 3. SSH 直连与端口转发相关

### 开启端口转发或 SSH 时报 `HTTP 429 already-active-session`
Colab 对单台 VM 的并发 SSH 会话数有严格限制。ColabHub 自身通过单条 `ControlMaster` 复用来避免互踢；但如果你之前在外部终端用 `colab ssh` 异常断开留下了僵尸 `sshd` 进程，传入 `force=True` 即可自动清理：

```text
colab_port_forward(action="start", remote_port=6006, force=True)
# 或
colab_ssh_config(force=True, write_ssh_config=True)
```

### 报错 `Colab 拒绝了公钥类型`
Google Colab 服务端**明确拒绝 RSA 密钥 (`ssh-rsa`)**，仅接受 `ssh-ed25519` 或 `ecdsa-sha2-nistp*`。不要手动传 `~/.ssh/id_rsa`；留空 `identity` 时 ColabHub 会自动选用 `~/.ssh/id_ed25519` 或自动生成专用 Ed25519 密钥对。

### 报错 `HTTP 404: Endpoint not found (/colab/ssh)`
旧版或未启用 SSH 端点的运行时实例不暴露 `/colab/ssh`，请使用 `create_colab_runtime` 新建一台实例再连接。

---

## 4. Google Drive 挂载与 FUSE 假死

### 训练中途读写 `/content/drive/MyDrive` 报 `Transport endpoint is not connected` 或卡死
无需重启 GPU！在实例卡片上点击 **「修复 FUSE」**，或让 Agent 调用：

```text
mount_colab_drive(action="heal", session="<实例名>")
```

ColabHub 会在云端安全卸载失效 FUSE 并原地重挂，保留全部 Python 变量与 GPU 显存。

---

## 5. 调试日志定位

如需排查后台保活、抢卡、看门狗或独立守护进程运行细节，可查看本地脱敏日志文件：

```bash
tail -n 100 ~/.gemini/antigravity/plugin_data/colabhub/logs/colabhub.log
tail -n 100 ~/.gemini/antigravity/plugin_data/colabhub/logs/daemon.log
```
