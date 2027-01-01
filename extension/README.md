# Antigravity-ColabHub Web Sniper（Chrome / Edge 扩展）

用于配合 Antigravity-ColabHub 的浏览器端抢卡与本地自动接管功能：

- **纯本地回环通信**：仅连接 `http://127.0.0.1:<端口>`（默认 `19731`）和你当前打开的 `https://colab.research.google.com/` 笔记本标签页，不请求外部网络，不申请 `cookies` 权限。
- **人工介入安全门禁**：遇到登录过期或任何 Google 人机验证（reCAPTCHA）弹窗时自动停止并通知你手动处理，不会尝试点击或绕过验证码。
- **自动交回 ColabHub**：网页端连上目标 GPU 后，通过本地 Bridge 通知 ColabHub 接管实例、检查实测显存、注入 Keychain 密钥、挂载云端看门狗并启动初始化任务。

## 安装步骤

1. 在 Chrome 打开 `chrome://extensions`（Edge 打开 `edge://extensions`）。
2. 打开右上角 **开发者模式**。
3. 点击 **加载已解压的扩展程序**，选择本 `extension/` 目录（默认 `~/.gemini/config/plugins/colabhub/extension`）。
4. 点击工具栏中的 **ColabHub Web Sniper**，填入 Antigravity ColabHub 面板「排队抢卡 → 网页抢卡」里的 **Bridge 地址** 与 **Bridge Token**，点击「保存并测试连接」。
