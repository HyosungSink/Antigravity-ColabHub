---
layout: home

hero:
  name: Antigravity-ColabHub
  text: Google Colab 全栈算力工作台
  tagline: 专为 Google Antigravity 打造的原生 MCP App：零 GCP 官方 OAuth、云端自动停机看门狗与 CU 熔断、脱钩长任务 0-Token 遥测、进阶显存验收抢卡、ControlMaster SSH 端口转发、零依赖 6 级免 TUN 代理与零重启热重载。
  image:
    src: /logo.svg
    alt: Antigravity-ColabHub Logo
  actions:
    - theme: brand
      text: 5 分钟快速开始
      link: /guide/getting-started
    - theme: alt
      text: MCP API 参考 (37 Tools)
      link: /reference/mcp-tools
    - theme: alt
      text: GitHub 仓库
      link: https://github.com/HyosungSink/Antigravity-ColabHub

features:
  - icon: 🛡️
    title: 云端看门狗 + 成本硬熔断 + CU 账单
    details: VM 端自毁看门狗关软件/合盖仍生效（支持 +2h 续期、CPU/GPU 闲置判定与 Keep Plan Drive/本机双重备份），叠加余额底线与消费上限硬熔断及 14 天活跃/闲置账单趋势。
  - icon: 🚀
    title: 脱钩长任务托管 + 0-Token Loss/ETA
    details: 彻底告别 180s 同步超时：任务脱钩跑在 VM 后台，本地纯正则 0-Token 解析 tqdm/Epoch 进度、Auto-ETA、SVG 实时 Loss 曲线与报错行直达定位。
  - icon: 🎯
    title: 进阶抢卡队列（显存验收防降级）
    details: 支持最低显存验收（如 ≥80GB 自动拒收 40GB A100 并释放重抽）、多卡优先级回退队列、超时防重复开卡对账、预约定时开抢、抢后初始化与 429 指数退避。
  - icon: 🔌
    title: ControlMaster SSH & 一键端口转发
    details: 多账号免 TUN ProxyCommand + 自动 Ed25519 密钥；单连接多路复用转发 TensorBoard (6006)、Gradio (7860)、vLLM (8000)、ComfyUI (8188)，彻底消除 SSH 429 互踢。
  - icon: 🌐
    title: 零依赖 6 级免 TUN 代理引擎
    details: 100% Python 标准库实现 HTTP/HTTPS/SOCKS5/WebSocket 隧道、单线程 SSL-safe 转发与故障转移池；自动识别 Clash TUN、智能退让 Powertools、无 TUN 时自动发现本机端口。
  - icon: ⚡
    title: 独立后台守护 + 零重启 MCP 热重载
    details: 脱离 IDE 生命周期的本机守护进程（关 Antigravity 仍保活/熔断、0 实例自退）+ Stdio Hot-Swap Supervisor 实现热更新后无感切换，全程不丢 SSH 隧道。
---

## 三行命令完成安装

前置条件：已安装 [Antigravity](https://antigravity.google/) 与 [`uv`](https://docs.astral.sh/uv/getting-started/installation/)。仓库已预编译单文件前端面板，**普通用户无需安装 Node.js**。

```bash
git clone https://github.com/HyosungSink/Antigravity-ColabHub.git ~/.gemini/config/plugins/colabhub
uv --directory ~/.gemini/config/plugins/colabhub/server sync
```

安装后在 Antigravity 侧边栏或右侧辅助栏 **+** 菜单打开 **ColabHub**，点击「打开 Google 授权页」完成官方 OAuth 授权即可直接使用。

## 全景架构速览

<div class="arch-grid">
  <div class="arch-card">
    <h4>1. 原生 MCP App 前端</h4>
    <p>单文件 <code>ui://colabhub/dashboard.html</code>，支持 aux_pane 与 global 入口、深浅主题自适应、实时 Loss/CU SVG 折线与柱状图。</p>
  </div>
  <div class="arch-card">
    <h4>2. Stdio Supervisor + MCP Server</h4>
    <p><code>supervisor.py</code> 缓存 <code>initialize</code> 握手实现零重启热替换；暴露 31 个 Agent+App 工具与 6 个对 LLM 隐藏的 <code>app_*</code> 边界工具。</p>
  </div>
  <div class="arch-card">
    <h4>3. 零依赖免 TUN 代理与 SSH 桥</h4>
    <p>常驻认证回环中继统一托管 <code>requests</code>、<code>colab_cli</code>、WebSocket 与 OpenSSH <code>ControlMaster</code>，无需 PySocks 与全局 TUN。</p>
  </div>
  <div class="arch-card">
    <h4>4. 云端 VM 自治层</h4>
    <p>脱钩任务 <code>/tmp/colabhub_jobs/</code>、云端看门狗 <code>/tmp/colabhub_watchdog/</code>、Drive FUSE 原地自愈与 Keep Plan 产物双轨同步。</p>
  </div>
</div>
