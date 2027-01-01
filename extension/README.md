# Antigravity-ColabHub Web Sniper (Chrome / Edge MV3 伴生扩展)

本扩展用于配合 **Antigravity-ColabHub 路线 1（网页端抢卡 + 本地自动接管）** 使用：

- **纯本地回环通信**：仅连接 `http://127.0.0.1:<端口>`（默认 `19731`）与你已打开的 `https://colab.research.google.com/` 标签页，零外部联网，不申请 `cookies` 权限，不读取任何 Google Cookie。
- **严格人工介入安全门禁**：遇到登录过期或任何 Google 人机验证（reCAPTCHA）弹窗时立即自动停止并通知你手动处理，绝不尝试自动点击或绕过验证码。
- **无缝交回 ColabHub**：网页端一旦连上 GPU，立即通过本地 Bridge 通知 ColabHub 执行 `_adopt_assignment()` 接管、显存验收、内存注入密钥、部署云端 Watchdog 并启动初始化任务。

## 安装步骤（30 秒）

1. 在 Chrome 打开 `chrome://extensions`（Edge 打开 `edge://extensions`）；
2. 开启右上角 **开发者模式**；
3. 点击 **加载已解压的扩展程序**，选择本 `extension/` 目录（默认 `~/.gemini/config/plugins/colabhub/extension`）；
4. 点击浏览器工具栏中的 **ColabHub Web Sniper**，填入 Antigravity ColabHub「排队抢卡 → 网页抢卡 · 路线 1」面板中的 **Bridge 地址** 与 **Bridge Token**，点击「保存并测试连接」即可联动。
