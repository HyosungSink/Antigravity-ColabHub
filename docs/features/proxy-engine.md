# 零依赖 6 级免 TUN 代理引擎

[server/proxy_tunnel.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/proxy_tunnel.py) 与 [server/proxy_detect.py](https://github.com/HyosungSink/Antigravity-ColabHub/blob/main/server/proxy_detect.py) 完全基于 **Python 标准库**（`socket` / `ssl` / `select` / `struct`）实现，**零 `PySocks` / `socksio` / `python-socks` 第三方依赖**，覆盖 OAuth、Colab REST API、文件传输、Jupyter 内核 WebSocket、4 分钟静默保活、OpenSSH 桥接与 GitHub 热更新全链路。

---

## 6 级智能路由优先级

ColabHub 的常驻认证回环中继（`LoopbackProxyRelay`，监听 `127.0.0.1:<随机端口>` + 每进程随机 Basic Token）会在**每次建连时动态解析路由**，任何修改或外部开关变化均**零重启即时生效**：

| 优先级 | 路由模式 | 触发条件 | 代理失效行为 |
| :---: | :--- | :--- | :--- |
| **1** | `powertools` | 检测到 `agy-powertools` 开启免 TUN（支持 `settings.json` 与 `AGY_POWERTOOLS_PROXY_SPEC` 管道格式） | 严格退让复用（`proxyEnabled: false` 时正确忽略残留环境变量） |
| **2** | `env` | 外部进程显式注入 `HTTPS_PROXY` / `HTTP_PROXY` / `ALL_PROXY` | 严格复用 |
| **3** | `self` | 用户在面板勾选固定独立代理（支持 `http://` / `https://` / `socks5://` / `socks5h://` 及**备用代理故障转移池**） | 严格失败（HTTP 502）或切换至池中下一健康节点，绝不静默泄漏直连 |
| **4** | `system` | 操作系统已启用代理（macOS `scutil --proxy` / Windows 注册表 / Linux GNOME `gsettings` / WSL） | 代理退出或不可达时清缓存并**自动回退直连** |
| **5** | `auto_local` | **无 TUN 且无系统代理**，且未关闭「自动发现」：`<1ms` TCP 探活本机常见端口（`7897/7890/10808/10809/1080/20171`）并验证连通 Colab | 内存临时态生效（不写死配置），代理关闭后**自动回退直连** |
| **6** | `direct` | 已检测到系统内核 TUN（如 macOS `utun5`）或用户选择强制直连 | 直接经内核网络栈出站 |

---

## 如何与 Clash / Mihomo / v2ray 搭配？

| 你的本机 Clash 状态 | ColabHub 自动表现 | 需要手动操作吗？ |
| :--- | :--- | :---: |
| **开了 Clash TUN 模式** | 识别到 `utun` 路由（如 `utun5 / 198.18.0.1`），显示 **`系统 TUN (utun5)`**，跳过本地端口扫描，避免双重代理 | ❌ 零配置 |
| **关了 TUN，开了「系统代理」** | 自动读取 macOS `scutil --proxy`，显示 **`系统代理`** 并直连 Clash 端口 | ❌ 零配置 |
| **关了 TUN，也关了「系统代理」** | 毫秒级扫描发现本机 `7897` 端口并验证通过，显示 **`自动免 TUN`** 临时接管 | ❌ 零配置 |
| **使用非标准端口或带账密代理** | 勾选「固定指定独立代理端口」填入 URL（如 `socks5://user:pass@127.0.0.1:1088`） | ✅ 保存即生效 |
| **海外直连 / 防止误连本地端口** | 取消勾选「自动发现本机代理端口」，进入 **`强制应用层直连`** | ✅ 一键切换 |

---

## 备用代理故障转移池（自动熔断与恢复）

在设置页「备用代理故障转移池」中可填入多个备用代理（逗号分隔），例如：

```text
主代理: http://127.0.0.1:7897
备用池: socks5://127.0.0.1:7898, http://127.0.0.1:10809
```

- 当主代理发生连接拒绝、超时或认证失败时，ColabHub 自动将该节点标记为**熔断冷却 60 秒**，并立即无缝切换至池中下一个健康节点；
- 冷却期满后自动重新纳入候选，实现自动恢复；
- 设置页会实时展示当前处于冷却中的异常节点与剩余秒数。

---

## 底层协议与工程细节

- **SOCKS5 / SOCKS5h 远程 DNS**：默认通过 `ATYP=0x03` 发送目标域名给代理端解析，杜绝本地 DNS 污染与泄漏；完整支持 RFC 1929 用户名/密码认证。
- **单线程 SSL-Safe 双向管道**：当上游代理为 `https://`（`ssl.SSLSocket`）时，自动切换单线程非阻塞多路复用状态机（显式处理 OpenSSL `pending()`、`SSLWantReadError`、`SSLWantWriteError` 与背压），避免多线程并发操作同一 `SSL*` 对象引发崩溃或死锁。
- **明文 HTTP 绝对 URI 转发**：普通 `http://` 请求经过 `http://`/`https://` 上游代理时直接发绝对 URI，避免向不支持 `CONNECT :80` 的代理发送 CONNECT 握手。
- **全链路统一绕过规则（NO_PROXY）**：`LoopbackProxyRelay` 统一执行通配符（`*.cn`）、后缀（`.corp.local`）、CIDR（`10.0.0.0/8`）及端口级（`host:8443`）绕过规则，同时覆盖 `requests`、`AuthorizedSession`、`google-colab-cli` 与 `websocket-client`。
