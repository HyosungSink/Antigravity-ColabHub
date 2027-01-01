# 5 分钟快速开始

本指南将带你在 5 分钟内完成 **Antigravity-ColabHub** 的安装、Google 官方 OAuth 授权，并运行你的第一个云端 GPU 任务。

## 前置条件

| 依赖项 | 最低要求 | 说明 |
| :--- | :--- | :--- |
| **Google Antigravity** | 支持 MCP App 的版本 | 原生支持右侧辅助栏 (`aux_pane`) 与左侧边栏 (`global`) |
| **`uv`** | ≥ 0.4 | 自动管理 Python 3.12+ 虚拟环境，[安装指南](https://docs.astral.sh/uv/getting-started/installation/) |
| **OpenSSH (`ssh` / `ssh-keygen`)** | 系统内置 | 仅在使用 SSH 直连或本地端口转发时需要（macOS/Linux 默认自带） |
| **Node.js** | 无需安装 | 仓库已内置预编译 `ui/dist/dashboard.html`，仅前端二次开发时需要 |

::: tip 无需自建 GCP 项目
ColabHub 直接复用 Google 官方 `google-colab-cli` 的 OAuth 客户端配置与权限范围，你**不需要**去 Google Cloud Console 建项目，也**不需要**下载 `client_secret.json`。
:::

---

## 第一步：安装插件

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

Antigravity 会自动发现 `~/.gemini/config/plugins/colabhub/plugin.json` 并注册 `colabhub_hub` MCP 服务与原生面板，无需修改任何启动参数。

---

## 第二步：完成官方 OAuth 授权

1. 在 Antigravity 左侧边栏或右侧辅助栏点击 **+** 菜单，打开 **ColabHub** 面板。
2. 点击 **「1. 打开 Google 授权页」**，在弹出的 Google 官方授权页面登录你的 Google 账号。
3. **重要**：在权限确认页面勾选 **「全选」**（确保涵盖 Colab 计算与授权所需全部 Scope），点击继续后复制授权码。
4. 回到 ColabHub 面板，粘贴授权码并点击 **「2. 完成授权」**。

::: info 安全存储边界
OAuth Token 会通过系统凭据库（macOS Keychain / Windows Credential Manager / Linux Secret Service）加密保存，**绝不以明文形式写入磁盘 JSON**，也不会暴露给 AI 对话上下文。
:::

---

## 第三步：验证网络与代理路由

如果你在国内网络环境运行了 Clash / Mihomo / v2ray 等代理软件：

- **已开启 Clash TUN 模式**：ColabHub 会自动检测内核级虚拟网卡（如 macOS `utun5`），面板顶部直接显示绿色 **`系统 TUN (utun5)`**，应用层不再重复套代理，**零配置开箱即用**。
- **未开 TUN 但开了「系统代理」**：ColabHub 自动读取 `scutil --proxy` / 系统注册表跟随代理，代理退出时自动回退直连。
- **未开 TUN 且未开系统代理**：ColabHub 会毫秒级探测本机常见端口（`7897 / 7890 / 10808 / 10809 / 1080 / 20171`），自动以 **`自动免 TUN`** 临时态接入可用 Clash 端口。

详见 [零依赖 6 级免 TUN 代理引擎](/features/proxy-engine)。

---

## 第四步：运行你的第一个云端任务

你可以直接通过自然语言让 Antigravity Agent 调用 ColabHub 工具，或在面板「控制台」页直接操作：

- **短脚本（< 2 分钟）**：在控制台输入代码按 `Cmd/Ctrl + Enter`，或对 Agent 说：
  > “用 Colab 帮我申请一台 L4 GPU，运行 `nvidia-smi` 检查显存与 PyTorch CUDA 版本。”
- **长时间训练（> 2 分钟）**：在控制台点击 **「后台脱钩运行」**，或对 Agent 说：
  > “把 `train.py` 提交到 Colab 后台脱钩运行，同时给这台实例配一个 4 小时自动停机看门狗，停机前把 `/content/checkpoints` 备份到本机 `~/Downloads/colabhub_keep`。”

---

## 下一步阅读

- [原生面板全功能导览](/guide/dashboard) — 熟悉概览、抢卡、控制台与设置页的所有操作
- [典型实战工作流](/guide/workflows) — 学习训练防烧钱、A100 80GB 精准抢卡与端口转发最佳实践
- [MCP 工具完整参考](/reference/mcp-tools) — 查看全部 37 个 MCP 工具的完整参数与返回值
