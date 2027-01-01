# 安装与登录

## 环境要求

| 组件 | 要求 | 说明 |
| :--- | :--- | :--- |
| Antigravity | 支持 MCP App | 在侧边栏或右侧辅助栏加载插件面板 |
| `uv` | >= 0.4 | 用来创建和管理 Python 3.12+ 虚拟环境，[安装说明](https://docs.astral.sh/uv/getting-started/installation/) |
| OpenSSH | 系统自带 | 仅在使用 SSH 登录或端口转发时需要 |
| Node.js | 可选 | 仓库里已经带有编译好的 `ui/dist/dashboard.html`，普通使用不需要安装 |

登录过程复用官方 `google-colab-cli` 的 OAuth 客户端配置，不需要自己在 Google Cloud Console 创建项目或下载 `client_secret.json`。

## 1. 下载插件并安装依赖

::: code-group

```bash [macOS / Linux]
git clone https://github.com/HyosungSink/Antigravity-ColabHub.git ~/.gemini/config/plugins/colabhub
uv --directory ~/.gemini/config/plugins/colabhub/server sync
```

```powershell [Windows (PowerShell)]
git clone https://github.com/HyosungSink/Antigravity-ColabHub.git "$env:USERPROFILE\.gemini\config\plugins\colabhub"
uv --directory "$env:USERPROFILE\.gemini\config\plugins\colabhub\server" sync
```

:::

Antigravity 会读取 `~/.gemini/config/plugins/colabhub/plugin.json` 并自动加载 `colabhub_hub` 服务。

## 2. 登录 Google 账号

1. 在 Antigravity 侧边栏或右侧栏点击 **+**，打开 **ColabHub**。
2. 点击 **打开 Google 授权页**，登录你的 Google 账号。
3. 在权限确认页面勾选 **全选**，继续后复制页面给出的授权码。
4. 回到面板，把授权码粘贴进输入框并点击 **完成授权**。

OAuth 凭据保存在系统钥匙串（macOS Keychain / Windows 凭据管理器 / Linux Secret Service）中，不会以明文写进配置文件，也不会传给 AI 模型。

## 3. 检查代理（如有需要）

如果你的网络需要通过 Clash / Mihomo / v2ray 访问 Google：

- **开启了 TUN 模式**：ColabHub 会检测到虚拟网卡路由（例如 macOS 的 `utun5`），面板顶部显示 `系统 TUN`，不需要再填代理地址。
- **开启了系统代理**：自动读取系统代理设置，代理关闭后自动切回直连。
- **TUN 和系统代理都没开**：默认会探测本机常见代理端口（`7897 / 7890 / 10808 / 10809 / 1080 / 20171`），如果可用则临时走该端口。

需要指定自定义端口或带账号密码的代理，可以在面板右上角的设置里手动填写，详见 [代理设置](/features/proxy-engine)。

## 4. 运行第一个任务

登录完成后，可以直接在面板操作，或者在对话里让 Agent 调用工具：

- **短脚本**：在控制台输入代码按 `Cmd/Ctrl + Enter`，或者让 Agent 申请一台 GPU 并执行 `nvidia-smi`。
- **长时间训练**：使用控制台的「后台运行」或 `colab_job_start`，配合 `colab_watchdog` 设置自动关机和停机前备份目录。

下一步可以查看 [界面说明](/guide/dashboard) 或 [常见用法](/guide/workflows)。
