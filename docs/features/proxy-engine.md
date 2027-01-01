# 代理设置

[server/proxy_tunnel.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/proxy_tunnel.py) 和 [server/proxy_detect.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/proxy_detect.py) 只用 Python 标准库实现了 HTTP、HTTPS、SOCKS5/SOCKS5h 和 WebSocket 代理转发，不需要额外装 `PySocks`，也不要求打开系统全局 TUN。

ColabHub 内部启动一个只监听 `127.0.0.1` 的本地回环代理（带随机 Basic 认证），统一接管 OAuth、Colab API、文件上传下载、Jupyter WebSocket、后台保活、SSH 桥接和插件更新的流量。每次建立连接时动态决定上游出口，修改代理设置后直接生效，不需要重启服务。

## 路由优先级

按以下顺序从高到低匹配：

| 顺序 | 模式 | 触发条件 | 代理不可用时的行为 |
| :---: | :--- | :--- | :--- |
| 1 | `powertools` | 检测到 `agy-powertools` 启用了免 TUN 代理（同时读取其配置和环境变量） | 沿用其配置（如果 `proxyEnabled: false`，会忽略残留环境变量） |
| 2 | `env` | 进程启动前已设置 `HTTPS_PROXY` / `HTTP_PROXY` / `ALL_PROXY` | 沿用环境变量 |
| 3 | `self` | 在设置页手动开启了独立代理（支持 `http://`、`https://`、`socks5://`、`socks5h://`） | 尝试备用代理列表；全部不可用时报错（HTTP 502），不会偷偷切直连 |
| 4 | `system` | 读取到系统代理（macOS `scutil --proxy` / Windows 注册表 / Linux `gsettings` / WSL） | 代理退出后清除缓存并回退直连 |
| 5 | `auto_local` | 既没开 TUN 也没开系统代理，且开启了「自动发现本机代理端口」：扫描 `7897 / 7890 / 10808 / 10809 / 1080 / 20171` 并测试连通性 | 仅在内存中生效，代理关闭后自动回退直连 |
| 6 | `direct` | 检测到系统 TUN 路由（如 macOS `utun5`），或手动关闭了自动发现 | 直接由系统网络栈发包 |

## 与 Clash / Mihomo / v2ray 配合

| 本机状态 | ColabHub 的处理方式 | 是否需要额外配置 |
| :--- | :--- | :--- |
| 开启了 TUN 模式 | 检测到 `utun` 路由，面板显示 `系统 TUN`，跳过本地端口扫描，避免套两层代理 | 不需要 |
| 关了 TUN，开了系统代理 | 自动读取系统代理并转发过去 | 不需要 |
| TUN 和系统代理都关了 | 自动扫描 `7897` 等常见端口，连通后临时走 `自动免 TUN` | 不需要 |
| 非标准端口或带用户名密码 | 在设置页勾选固定独立代理，填入完整 URL 后保存 | 手动填一次 |
| 海外网络直连，不希望误扫本地端口 | 在设置页取消勾选「自动发现本机代理端口」 | 取消勾选即可 |

## 备用代理切换

使用固定独立代理时，可以在设置页的「备用代理」里填多个地址（用逗号隔开）：

```text
主代理: http://127.0.0.1:7897
备用代理: socks5://127.0.0.1:7898, http://127.0.0.1:10809
```

主代理出现连接拒绝、超时或认证失败时，会被临时标记冷却 60 秒，期间自动切换到下一个可用地址；60 秒后恢复候选。

## 实现细节

- **SOCKS5h 远端解析**：通过 `ATYP=0x03` 把目标域名交给代理端解析，支持 RFC 1929 用户名密码认证。
- **HTTPS 上游代理**：当上游代理本身是 `https://` 时，改用单线程非阻塞循环处理 `ssl.SSLSocket` 双向读写，避免多线程并发操作同一个 OpenSSL 对象导致卡死。
- **明文 HTTP**：走 HTTP/HTTPS 上游代理时发送绝对 URI，不强制对 80 端口发 `CONNECT`。
- **绕过规则（`NO_PROXY`）**：统一在回环代理层匹配通配符（`*.cn`）、域名后缀（`.corp.local`）、CIDR（`10.0.0.0/8`）和带端口规则（`host:8443`）。
