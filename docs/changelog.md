# 更新日志

## v1.7.10

- **v1.7.9 全仓库深度审查 59 项缺陷全量修复（8 项 P0、30 项 P1、21 项 P2，新增 66 项回归测试，全量 319 项通过）**：
  - **抢卡引擎、守护进程、Supervisor、配额项目与网页桥接**：
    - 修复 `supervisor.py` 热重载关闭 `proc.stdin` 缺锁导致未捕获 `ValueError` 打崩 MCP 服务的问题；为 `_forward_host_line()` 增加 `(proc, proc_gen)` 校验杜绝重复响应与误杀新子进程；`_spawn_child()` 退出复核防孤儿 `server.py` 死占锁；非 JSON 子输出改转 `stderr` 并补齐热切换后崩溃检测。
    - 修复 `web_sniper_bridge.py` 接管完成遇重载/停止竞态丢卡导致双开付费 GPU；为网页与 API 抢卡的显存拒卡释放增加 3 次退避重试（失败中止队列并告警）；补齐扩展心跳触发降级清理的暂停/预约/错峰/`run_id` 门禁；`backend_has_new_gpu` 排除托管/租约卡防误停扩展；增加本地回环 `Host` 头防 DNS Rebinding 校验；`acquired`/`adopted` 补齐 `high_mem` 与 `specs`。
    - 将 `quota_project.py` Session 创建移入 `try...finally` 消除 150s 单飞死锁；`sniper.py` 让权时持久化 429/`FAILED_PRECONDITION` 冷却、对账 `resumed=False` 磁盘 UUID 并对新机显存探测做 3 次退避重试；`daemon.py` 补齐离线抢卡账单钩子与三路交接独立容错。
  - **MCP Server、看门狗、保活、账单、后台任务、运行时与鉴权**：
    - 修复 Colab 免费版 / `balance=None` 账号在 `format_summary()` 与 `server.py` 触发 `TypeError` 崩溃的问题。
    - `watchdog.py` `poll_vm_warnings()` 改为非执行 Jupyter Contents API 读取，同时禁止 `no_history=True` 探针覆盖 `last_execution`，彻底恢复闲置计时且不再干扰关闭保活的实例；修复仅配 Keep Plan 时被静默删除、`extend()` 漏继承默认 Keep Plan、同名备份互相覆盖、`idle_timeout` 60s 缓冲期不复查忙碌态、已租约 GPU 本地目录备份被拒，以及退出账号残留预警把保活锁死在 15s 轮询的问题。
    - 封堵 `colab_job(stop)` 跨账号 GPU 租约绕过；`auto_stop_on_complete=True` 停机前检查同机其他后台任务与繁忙内核；拦截非法实例名导致的图片输出路径穿越；缓存快照叠加最新 `a["watchdog"]` 与实时 `kernel_status`；`cu_ledger.py` 为 `get_summary()` 加跨进程文件锁、为同号已有实例补标并发兄弟防双倍归因、对网页短会话去重；消除 `auth_adapter._scoped_session_timeout()` 引用环并支持元组超时；修正空白本清理部分失败的文本计数。
  - **配置、DriveFS、空白笔记本清理与 SSH 隧道**：
    - `settings.py` `update_settings()` 引入严格读取与损坏备份（`.corrupt.<ts>`），杜绝瞬时 I/O 错误或损坏 JSON 静默清空整份配置。
    - 修复 `v1.7.8` 在 `drive_mount.py` 引入的 `_drive_account` 拼写回归（每 4 分钟强拆健康 DriveFS Reverse SSH 隧道）；`unmount_drive()` 失败改 fail-closed；`clear_endpoint()` 与重建隧道加端点锁防泄漏；`dfs_push` 清理远端 `user_ns` 令牌残留；`drive_creds.py` 加单飞刷新锁并保护并发 OAuth 流程。
    - 收紧 `v1.7.9` 空白本清理：无效 `account` 严格报错不回退当前号、超 200 文件时对显式 `file_ids` 直查元数据校验、`alt=media` 流式下载硬限 256 KB、补齐安全 JSON 解析、`pageSize=100` 页数/循环保护及 `429`/`503`/`403` 退避。
    - `ssh_tunnel.py` 重建 `ControlMaster` 时清理/重挂 `-R`/`-L` 转发并在恢复时校验本地端口监听，`list_forwards()` 将子进程探活移出锁外。
  - **前端面板、空白本清理 UI、Chrome 扩展与文档**：
    - 修复扩展在专用抢卡标签页 90s 内被关闭时回退繁忙用户标签页并叠加残留 `pendingAttempt` 误删运行中实例的 P0 缺陷；`syncAndRunTick` 尊重 `remoteState.adopting` 防止接管期双开 GPU；为 `runIdleHeartbeat()` 增加代际/Token 守卫并为 `passiveUsageTabs` 加串行互斥锁；收紧 `content.js` 降级提示解析。
    - 修复 `v1.7.9` 空白本清理部分移入回收站后反选误删与统计错乱、≥2 个 Drive 账号默认选中失配、切换默认盘缓存串盘及轮询重绘收起详情/跳顶的问题；为文件编辑器与内嵌 SSH 终端补齐异步代际号保护，断连/报错时始终显示关闭按钮；补齐 `SKILL.md` 与在线文档。

## v1.7.9

- **安全清理 Google Drive 空白笔记本（`server/drive_cleanup.py`、`colab_drive`、面板「清理空白笔记本」）**：
  - 复用已授权的零浏览器 DriveFS 凭据直连 Google Drive API v3（自动走 ColabHub 免 TUN 代理引擎并支持 HTTP `401` 令牌自动续期），在 `colab_drive` 新增 `action="cleanup_blank_notebooks"`（默认 `dry_run=True` 预览，支持 `file_ids` 精确子集清理）。
  - **严格安全边界与空白校验**：仅扫描本人 `My Drive/Colab Notebooks/` 下未进回收站且匹配 `Untitled*.ipynb` 的本人可操作文件，超过 256 KB 直接跳过；逐个下载解析 `.ipynb` JSON，仅当 **0 个 cell** 或 **全部 cell 均为空内容且无任何输出与附件** 时才列为可清理项，含任意代码、注释、文字或输出的文件一律保护跳过。
  - **先预览后移入回收站 + TOCTOU 二次校验**：执行清理（`dry_run=False`）前实时重新核验目录归属与文件内容，仅调用 `PATCH {"trashed": true}` 移入 Google Drive 回收站（可随时恢复），代码路径中绝不发起永久删除（`DELETE`）请求。
  - **面板交互集成**：在右上角「账号管理 → 零浏览器 Google Drive 授权」与「排队抢卡」页（`打开 Colab 网页端` 旁「清理空白笔记本」按钮）新增预览与勾选移入回收站面板，支持多 Drive 账号切换、单文件打开核查、保护跳过清单折叠查阅以及切号自动重置状态。

## v1.7.8

- **全仓库深度审查 66 项缺陷全量修复（8 项 P0、34 项 P1、24 项 P2，新增 60+ 回归测试）**：
  - **守护进程、抢卡引擎、Public API 与 Supervisor**：
    - 修复 `daemon.py:710` 未定义变量 `engine`（应为 `eng`）导致守护进程运行时静默瘫痪全局看门狗熔断、账单心跳与后台任务监控的 P0 缺陷，并将异常日志提升至 `WARNING`。
    - 修复抢卡在途交接或停止时直接丢弃已开 GPU 造成无看门狗泄漏与双开的缺陷；将守护进程 `12s` 热重载宽限期扩展至 DriveFS 与 SSH 交接、移除陈旧 `observed_live_eps_by_acct` 误删存活 SSH 转发并在让权时清空守护进程内存转发记录。
    - 收紧 `429`/`412`/`too many` 匹配防误伤防重复开卡对账，补齐 `RATE_LIMIT_EXCEEDED` 与 HTTP 403 账号拒绝禁回退旧通道，修复 `web_sniper_bridge` 越权接管托管/租约实例、缺少 `run_id` 清空基线及休眠/暂停期间误杀手动实例的问题，修复 Supervisor 热重载重复响应与双重 `initialize` 回放。
  - **全量使用归档、秒开 SWR 缓存、遥测、看门狗、后台任务与鉴权**：
    - 拆分 `_snapshot_refresh_pool` 并加有限超时根治 `_cloud_io_pool` 嵌套自死锁；引入缓存代际号防旧刷新污染缓存或误归档新建实例；单飞刷新锁定目标账号防切号串扰；禁止陈旧 SWR 缓存清理存活 GPU 租约。
    - 修复 `export_history()` `hardware` 路径穿越与 Excel CSV 公式注入，升级为单遍 $O(N)$ 导出与唯一临时文件，补齐 `index.json` 损坏重建、按账号统计与超 500 条 30 天汇总、本地时区归日、账号别名解析、`hardware_update` 机型升级与 `auto_create` 短会话入账。
    - 为看门狗 `_tripped_endpoints` 增加 180s TTL 防重启永久锁死；设置页修改 `quiet_hours` 实时同步到活跃云端看门狗；关闭保活时保持 DriveFS 续期/SSH 自愈与后台任务巡检；手动 `colab_job(stop)` 不再销毁带 `auto_stop_on_complete=True` 的 VM；修复 `kernel_status="busy"` 永久粘滞与跨线程 Session 共享，补齐 GPU 租约一致性校验与 Keychain 缓存失效重试。
  - **DriveFS、SSH/PTY、文件传输、代理、密钥、热更新与打包**：
    - 修复 `_execute_silent()` 吞没异常降级为 `store_history=True` 泄露 `dfs_push` 令牌的问题；校验 `dfs_push` 续期远端执行错误；多进程同步 `drive_mounts.json` 变更与删除；卸载/修复自动使用已追踪自定义挂载路径。
    - 修复 ControlMaster 重建杀死 `-L` 转发并锁死恢复及 `prune_endpoints()` 泄漏端口的问题；补齐 `BatchMode=yes`、无密码密钥回退、`%` 转义、`stdout_buf` 刷新与 PTY EOF 防空转；为 `secrets_vault` 增加跨进程 `settings.json` 变更失效与轮换旧值脱敏；修复 `/content` 打包自包含、明文 HTTP 代理保活复用与 macOS `__SCOPED__` 系统代理检测；将 `uv sync` 纳入热更新失败回滚保护并加固 `package_release.py`。
  - **前端面板、Chrome 伴生扩展、CI 与在线文档**：
    - 放行 `background.js` `COLABHUB_USAGE_EVENT` 修复 v1.7.0 网页短会话捕获；修复网页抢卡多标签页误删用户工作本；将 `passiveUsageTabs` 持久化至 `storage.session` 并去重 `tab_closed`；桥接 Token `401` 失效时立即暂停抢卡；补齐 Shadow DOM `<slot>` 与 `md-outlined-button` 按钮识别并修正 `?authuser=` 误判。
    - 修复冷启动骨架屏与 `Syncing...` 未定义 CSS 变量及 3 种卡转场景；切号清空历史表与建机敏感草稿；修复窄屏溢出与死代码；CI 新增 `build-docs` 与 `release.yml` `dashboard.html` 差异守卫，并同步更新 6 篇在线文档至 `v1.7.8`。

## v1.7.7

- **修复 `FAILED_PRECONDITION` 软限流误判、提升冷却上限至 30 分钟并持久化退避状态（`server/sniper.py`、`server/daemon.py`、`ui/src/views/sniper.ts`）**：
  - **修正 `code=9 (FAILED_PRECONDITION / 412)` 夹带内层 `generic::resource_exhausted` 的分类冲突**：`_is_public_api_stockout()` 不再把外层 `412 / code=9` 误判为普通 `code=8` 缺货，`_format_sniper_attempt_error()` 优先输出 `FAILED_PRECONDITION` 原始 Google 返回与疑似动态冷却提示，彻底消除同一轮既报“暂无库存”又报“前置条件拦截”的文案割裂。
  - **将 0 活跃实例前置条件冷却上限由 180 秒提升至 30 分钟（`1800s`）**：连续触发时按 `30s → 60s → 120s → 300s (5m) → 600s (10m) → 900s (15m) → 1800s (30m)` 逐级退避（同时允许 `Retry-After` 最高遵循至 `1800s`），避免每 3 分钟反复顶撞续期 Google 动态风控窗口。
  - **跨插件重载 / 守护进程交接持久化退避状态与剩余冷却**：在 `sniper_state.json` 持久化 `consecutive_zero_precondition`、`backoff_seconds`、`next_attempt_at` 与 `last_attempt_started_at`，恢复与锁交接时完整继承计数并继续等完剩余冷却时间，不再归零打回 `30s` 密集重打。
  - **避免 1 秒热重载触发守护进程抢占与重复发包**：`server/daemon.py` 新增 `12s` 接管宽限期（`DAEMON_SNIPER_TAKEOVER_GRACE_SEC`），仅在 Antigravity 真正关闭超过 12 秒后才由独立守护进程接管抢卡队列。
  - **前端冷却提示条精准区分 412 与 429**：抢卡页告警横幅现区分展示 `412 FAILED_PRECONDITION` 动态冷却与 `HTTP 429` 速率退避。

## v1.7.6

- **首页状态条与算力配额标题栏合并为单行（`ui/src/views/overview.ts`、`ui/src/styles.css`）**：
  - 将「4m 后台保活、立即保活、累计次数、Public API、代理路由、抢卡状态」与「算力配额概览 / 自动刷新」合并为卡片顶部的单行紧凑工具栏，消除上方多余空行并在窄屏下自动折行。

## v1.7.5

- **主页顶部置顶保活/路由/抢卡状态条（`ui/src/views/overview.ts`、`ui/src/styles.css`）**：
  - 将「4m 后台保活、立即保活、Public API、代理路由与实时抢卡进度」状态条移至 **监控与实例** 首页最顶部（「算力配额概览」卡片正上方），以独立卡片条呈现，打开主页一眼即可掌控全局运行状态。

## v1.7.4

- **精简机器使用记录表格首列并消除横向裁切（`ui/src/views/history.ts`、`ui/src/styles.css`）**：
  - 省略表格首列中冗长的随机 Colab 会话 ID，改为仅显示 **机型**（含 `High-RAM` 标签及地区/多账号副行，悬停首列仍可查看原始会话名，导出 CSV/JSON 完整保留）。
  - 禁止 `High-RAM` 与停机原因标签换行并优化单元格内边距与负载指标换行，确保 6 列内容（机型、使用时间、时长、消耗、硬件与负载峰值、停机原因）在一屏内完整展示不裁切。

## v1.7.3

- **机器使用记录改版为标准数据表格并美化筛选栏（`ui/src/views/history.ts`、`ui/src/styles.css`）**：
  - 将「使用记录与账单」页的居中堆叠卡片列表重构为标准 6 列全宽数据表格（**机型 / 会话**、**使用时间**、**时长**、**消耗 (CU)**、**硬件与负载峰值**、**停机原因**），数值列采用等宽右对齐（`tabular-nums`），长会话 ID 自动省略并支持悬停查看完整名称，停机原因按语义着色。
  - 统一筛选栏中下拉框、日期选择器与搜索输入框的圆角边框和 `28px` 高度对齐，补齐「今天 / 近7天 / 近30天」日期预设选中高亮，并修复汇总统计条的背景与边框主题变量。

## v1.7.2

- **独立「使用记录与账单」页面并精简首页结构（`ui/src/views/history.ts`、`ui/src/views/overview.ts`、`ui/src/views/console.ts`、`ui/src/app.ts`、`ui/src/styles.css`）**：
  - 将「历史消费账单（14 天趋势）」与全量「机器使用记录」拆分至全新的第 4 个顶部标签页 **「使用记录与账单」**，切入后自动加载全量归档并直接展开筛选条、统计汇总、硬件/负载峰值明细与 CSV/JSON 导出，无需再在首页底部折叠翻找。
  - 将「新建云端服务器」配置表单与快捷选卡入口从首页移至 **「控制台与终端」** 标签页顶部；点击首页机型卡片的「启动」按钮会自动跳转至控制台并预填对应机型打开配置面板。
  - 首页「监控与实例」在 0 台活跃实例时不再显示空状态建机框与账单卡片，仅聚焦算力配额、保活/路由状态与 4×2 机型计费表；有运行中实例时再自动展示「运行中的云端实例」监控卡片。

## v1.7.1

- **概览页宽屏布局、KPI 卡片语义与机器卡片边界对比度优化（`ui/src/views/overview.ts`、`ui/src/styles.css`）**：
  - 将页面容器由 `960px` 放宽至 `1560px` 自适应宽屏布局，并在宽屏（`>=1040px`）下将「可用机型与计费」升级为 **4 列 × 2 行** 平衡网格（8 款机型刚好排满两行，窄侧栏自动回退 3 / 2 / 1 列），消除左右大面积留白。
  - 移除「活跃云端实例」与待机「当前消耗速率」KPI 卡片上无意义的水平进度条，改为展示离散运行中机型标签（如 `G4 · 12.35/hr`）以及今日 / 近 7 天实耗 CU 摘要。
  - 引入不受宿主极浅边框变量冲淡的独立 `--card-border`、`--card-tray-bg` 与 `--card-surface` 层次体系，显著强化机型卡片、KPI 卡片、活跃实例卡片与机器使用记录行在浅色与深色主题下的边界区分度。

## v1.7.0

- **全量机器使用记录归档、硬件与负载峰值画像、极短会话捕获与 CSV/JSON 导出（`server/cu_ledger.py`、`server/server.py`、`server/agent_tools.py`、`server/daemon.py`、`server/web_sniper_bridge.py`、`extension/content.js`、`extension/background.js`、`ui/src/views/overview.ts`、`ui/src/app.ts`）**：
  - **全量持久化归档（永不截断）**：每台实例释放后永久追加写入 `<PLUGIN_DATA>/logs/usage/sessions.jsonl`（`0o600`、跨进程 `file_lock` 并发安全，配 O(1) `index.json` 索引），并自动幂等迁移既有 `cu_ledger.json` 历史流水，彻底解除 500 条截断限制。
  - **硬件画像与负载峰值记录**：持久保存真实 GPU 型号（`gpu_name`）、显存容量、系统内存、机房地区（`region`/`zone`/`location_label`）以及运行期间的峰值显存（`peak_vram_used_gb`）、峰值/平均 GPU 利用率（`peak_gpu_util_pct` / `avg_gpu_util_pct`）、峰值温度（`peak_gpu_temp_c`）与峰值 RAM；细化看门狗停机原因（`watchdog_deadline` / `watchdog_idle` / `spending_cap` / `balance_floor` / `quiet_hours`）。
  - **补齐极短会话与起止时间精度**：在创建/抢卡时立即记录精确开始时间，外部开机实例自动回锚 Jupyter `/api/status` 真实启动时间（`exact_jupyter`）；Chrome 伴生扩展新增只读被动生命周期监听（`POST /api/usage-event`），即使是心跳间隙内仅存活十几秒的纯 Colab 网页端会话也能精确记录起止与断开原因（`web_disconnect`）；服务端新增轻量自适应巡检（活跃 30s / 闲置 45s）密采负载峰值并捕获非扩展浏览器会话。
  - **面板全量检索、分页与一键导出**：新增 `colab_status(action="ledger_history"|"ledger_export")`，升级「监控与实例」页的账单卡片，支持按机型/账号/停机原因/日期区间/关键词筛选、实时统计汇总、`+50 / +200` 分页翻阅，以及一键导出 UTF-8-BOM CSV 与 JSON 文件。

## v1.6.9

- **打开面板秒开架构与全链路启动/刷新性能深度优化（`5.3–13.5s -> ~12 ms` 首屏秒开）**：
  - **两级瞬开缓存（内存 + 磁盘）与单飞合流刷新（`server/server.py`、`server/agent_tools.py`）**：将脱敏后的云端快照持久化至内存与 `<data_dir>/dashboard_cache.json`（`0o600`，零密钥）；调用 `open_colabhub()` 时约 `12–15 ms` 内叠加 100% 实时本地状态秒级返回首屏，并同步在后台启动单飞（single-flight）云端刷新，前端随后发起的 `colab_status(action="overview")` 自动合流至同一在途请求，零重复拉取。
  - **消除 `~1.37s` 冗余 `userinfo` 请求并并行化云端接口（`server/server.py`、`server/auth_adapter.py`）**：账号邮箱已缓存在本地时不再每次冷启动/换 Token 同步请求 Google OAuth `userinfo`；为 macOS Keychain 凭据增加 60s 写穿内存缓存；使用独立长连接池（`pool_slot="ccu"` / `"assignments"`）并发请求 `ccu-info` 与 `list_assignments`，将温启动全量云端刷新由 `~5.9s` 压降至 `~1.8s`。
  - **池化并行 Jupyter 遥测与异步刷新（`server/runtime_manager.py`）**：复用代理域长连接池，并发拉取 `/api/status` 与 `/api/colab/resources`（面板快照跳过无用的 `/api/kernels`），命中本地缓存/已有规格时 `0 ms` 返回并在后台静默更新，消除单实例 `3.5–3.8s` 的串行遥测阻塞。
  - **本地操作秒响应与前端/启动体验优化（`server/updater.py`、`server/server.py`、`ui/src/app.ts`、`ui/build.mjs`）**：保存设置、切换中英文、密钥管理、看门狗策略、抢卡启停、GPU 租约与 SSH 端口转发直接复用近 120s 云端缓存并重算实时本地状态（`~12 ms` 响应）；6 小时更新缓存过期改为后台非阻塞刷新；`dashboard.html` 内存按 `(mtime, size)` 缓存并压缩内联 CSS；非关键启动恢复逻辑移出 stdio 绑定路径；前端首次加载呈现骨架屏并在后台静默同步期间显示非阻塞「同步中...」状态。

## v1.6.8

- **全仓库深度审查 48 项 Bug 全量修复（覆盖后端运行时、DriveFS、抢卡与 Public API、Chrome 扩展、前端面板、守护进程、测试隔离与文档）**：
  - **文件与 DriveFS 数据安全**：禁止 `colab_files(delete|download)` 在未传 `remote_path` 时静默回落 `/content`，`delete_file()` 拦截系统目录与 Drive 挂载路径；DriveFS 挂载前校验子挂载点并改用安全空目录清理（杜绝 `shutil.rmtree` 误删），修复 `already_mounted` 误拆旧隧道与谎报只读/账号、`heal_mount()` 阻塞探测、`ControlPersist` 残留 `-R` 端口冲突与远端日志 FD 泄漏。
  - **抢卡、Public API 与 GPU 租约保护**：修复 `public` 模式下 `unassign()` 吞超时谎报成功、POST 发出后回退旧通道导致重复开卡、HTTP `503 Service Unavailable` 绕过防重复对账、Public API 429 退避被误判为缺货与异常自引用链；补齐 4 处 GPU 租约绕过与 `WebSniperManager` 双主键（`endpoint`/`runtime_name`）基线保护；修复多卡无资格第 13 轮误停、跨进程 `sniper_state.json` `run_uuid` 并发覆盖、同进程启停竞态、配额项目原子 CAS、验证码暂停持久化、`:highmem` 重载保留、日志与桥接脱敏及 HTTP/1.1 桥接硬化。
  - **守护进程、保活、SSH、看门狗、热重载与热更新**：修复 `SecretScrubbingFilter` 堆栈密钥脱敏与全局通知静音；`ssh_forwards.json` 与 `drive_mounts.json` 改用 `file_lock` 合并写入防跨进程清空；双进程并存时持续刷新 `dfs_push` 令牌；`ssh_bridge.py` 开启 `stdout_fd` 非阻塞；修复繁忙内核保活误报、看门狗 60s 取消缓冲边界与 `keep_local_dir`、`supervisor.py` 热重载代际竞态与崩溃熔断挂死、`colab_sniper(mode="all")`、热更新保护 `tests`/`screenshots`/Git 跟踪文件及 `resolve_or_create_session()` `runtime_name` 匹配。
  - **Chrome 伴生扩展与前端面板**：修复单卡第 2 轮「保存」置灰卡死弹窗、`resolveBackendHwHint()` 错用基线 `activeHardwares` 误删新卡、`confirmTerminateSessionDialog()` 嵌套 Shadow DOM 误点、`V2-8`/通用 `TPU` 误删、未登录无限开 tab、`runIdleHeartbeat()` 接管期误重启与状态覆盖；修复面板自锁 `"dashboard-user"` 租约、控制台与抢卡轮询抢焦点/丢滚动条、后台任务列表不更新、删除账号草稿残留与浅/暗色对比度问题。
  - **测试隔离、CI 校验与文档同步**：全局隔离 pytest 与 `~/.gemini`、macOS Keychain、实盘 `19731` 端口及 `osascript`（新增 53 项测试，全量 `157 passed`）；CI/打包补齐 `extension/pair.js`、`EXT_VERSION` 与 `server/uv.lock` 校验；全量 11 篇在线文档迁移至 v1.4+ 精简 MCP 工具名。

## v1.6.7

- **完整透出 Google `FAILED_PRECONDITION`（`code=9` / `412`）原始报错并增加 0 实例冷却退避（`server/public_api.py`、`server/sniper.py`、`server/engine_utils.py`）**：
  - 不再将 Public API 返回的所有 gRPC `code = 9`（`FAILED_PRECONDITION`）或 HTTP `412` 一刀切翻译为「账号已达同时运行实例数量上限」，现完整提取并打印 Google 返回的原始 `op.error.message` 与 `ErrorInfo.reason`；仅当 Google 明确提示并发/会话数量上限时标注上限并同时附上原始原文。
  - 当 API 查得当前活跃实例为 `0` 台却连续触发 `FAILED_PRECONDITION` 时，自动在日志提示排查 Colab 网页端残留会话或短期分配冷却，并按 `30s → 60s → 120s → 180s` 渐进拉长冷却间隔，避免高频硬撞风控。
  - 单元测试默认静音 macOS `osascript` 桌面通知，避免测试弹出误导性提示。

## v1.6.6

- **优化抢卡表单文案并修复高内存参考费率倒挂（`ui/src/views/sniper.ts`、`server/pricing.py`）**：
  - 将网页抢卡与后台 API 抢卡页中晦涩的「伴生扩展顺位回退队列（可选）」「优先级回退队列（可选）」统一改为直观的 **「备选显卡（可选）」**，并将占位提示改为「留空只抢目标卡，可填如 G4,A100」。
  - 修复 `build_merged_catalog()` 在标准版已校准为更高实测费率（如 `A100` 实测 `9.59 CU/hr`）时，未实测的高内存（High-RAM）参考价仍回退显示旧低价（`~6.77 CU/hr`）导致的价格倒挂问题。

## v1.6.5

- **「会话太多」自动进「管理会话」清理 + 已连降级卡防误点加固（`extension/content.js`、`extension/background.js`、`server/web_sniper_bridge.py`）**：
  - 升级 `会话太多 / Too many sessions` 处理逻辑：不再仅仅点击取消，而是自动进入 **`管理会话`（`Manage sessions`）**，逐行识别并自动点击 **`终止`（`Terminate`）** 清理当前页非目标会话、`Untitled*.ipynb` / `未命名*.ipynb` 临时抢卡会话以及无名降级 GPU 会话，完成后自动关闭弹窗并继续抢卡（严格保护用户自定义命名的独立笔记本会话与已命中目标规格的会话）。
  - 升级 `colab-connect-button` 解析（`getConnectWidgetMeta()`）：同时读取工具栏 `aria-label` / `title` / `tooltip` 属性，即使左下角降级提示条已自动消失，也能准确识别出当前连上的 `L4` / `T4` / `A100` 并直接断开删除，不再误判为未知 GPU。
  - 新增后端 `backend_downgraded_hardwares` 透传与前端 **防误点保护**：只要页面处于 `conn.connected` 状态，严禁再进入「更改运行时类型」反复盲点；若后端确认是降级卡或已在云端释放，立刻断开删除当前页运行时再干净重试，并在点击保存后自动处理「更改运行时类型将终止当前会话」确认框。

## v1.6.4

- **彻底解决网页抢卡静默降级（H100 → A100/L4/T4）与「会话太多」卡死循环（`extension/content.js`、`extension/background.js`、`server/web_sniper_bridge.py`）**：
  - 前端 `extension/content.js` 新增左下角静默降级提示条识别（`所选的 GPU 类型不可用。您现在已连接到 A100/L4/T4。` / `The selected GPU type is unavailable...`）与非目标在连卡检测：遇到不在用户回退队列内的降级卡时，立即记为目标卡本轮 `miss` 并自动触发「断开连接并删除运行时」释放该降级会话（若命中用户配置的顺位回退卡则正常保留接管）。
  - 将「会话太多 / Too many sessions」与后端错误弹窗检测优先级提到 `正在连接` 状态判断之前，彻底杜绝顶栏仍显示 `正在连接` 时掩盖阻塞弹窗、导致扩展假死空等的问题；并防止在 Colab 笔记本跳转加载期间重复打开多个 `Untitled*.ipynb` 标签页。
  - 后端 `WebSniperManager` 新增双保险自动清理 `cleanup_downgraded_runtimes()`：在 8 秒巡检与扩展心跳中自动释放**开抢后新出现**的非目标静默降级实例（严格保护 `baseline_endpoints` 存量实例、ColabHub 托管实例及 `GpuLeaseManager` 租约实例，绝不误碰你原本在跑的机器），防止降级卡空烧 CU 与占满并发槽位。
  - 在 `extension/background.js` 新增「会话太多」智能自愈与安全暂停机制：若释放了降级实例则自动退避重试；若连续 2 次均无可清理降级实例（说明确有外部自建会话占满上限），则安全暂停并推送桌面通知提醒在 Chrome「管理会话」清理旧会话。

## v1.6.3

- **修复网页抢卡日志停滞与 7 天热力图漏记 `miss`（`extension/content.js`、`extension/background.js`、`server/web_sniper_bridge.py`）**：
  - 修复 `extension/content.js` 在新一轮静默关闭上一轮滞后弹出的「无法连接到 GPU 后端 / 配额上限」弹窗（`staleErr`）时丢失失败结果的问题，现会将失败原因完整回传给 `background.js`（遇配额冷却提示同步自动延长至 180 秒退避）。
  - 在 `extension/background.js` 增加 `pendingAttempt` 跨轮追踪：Colab 网页端异步分配 15–30 秒后失败（无论弹窗尚在还是已自动退回未连接状态）均会在下轮补报 `previous_miss`；同时 `waiting` 等待状态不再虚增轮次，后台待机保活心跳标记 `heartbeat_only: true` 避免刷屏。
  - 升级后端 `WebSniperManager.on_extension_heartbeat()`：按 `(芯片, 轮次, 状态)` 去重记录延迟 `previous_miss` 及每轮网页发起/重试/等待进展，同步写入 7 天放货热力图、实时网页抢卡日志、`web_sniper_state.json` 与全量按芯片归档日志（`<CHIP>.jsonl`）。

## v1.6.2

- **全型号芯片排队日志全量持久化归档（`server/sniper_logs.py`）**：
  - 彻底打破原内存 60 条截断限制，在 `<PLUGIN_DATA>/logs/sniper/` 下为所有芯片型号建立只追加 JSONL 持久化归档（`all.jsonl` + 按芯片分库 `H100.jsonl`、`G4.jsonl`、`A100.jsonl`、`L4.jsonl`、`T4.jsonl`、`V6E1.jsonl`、`V5E1.jsonl`、`CPU.jsonl`，权限 `0o600`，跨 MCP Server 与独立守护进程 `file_lock` 并发安全，自动脱敏密钥并维护 O(1) `index.json` 索引）。
  - 完整记录后台 API 抢卡（含多卡顺位回退中每张芯片的尝试与失败详情）与网页抢卡（含 Chrome 扩展每轮未命中上报），切卡、热重载、重启与离线接管均不丢历史，并在启动时自动从 `logs/colabhub.log` 一次性无损回填历史记录。
  - 新增 `colab_sniper(action="logs"|"export_logs")` 与抢卡面板「全量归档」查阅视图：支持按芯片快捷标签、通道（API/网页）、日志级别、关键字筛选、分页加载（`+200` / `+1000`）、复制路径及导出时间正序 `.log` 文件。
- **面板视觉全面重构（Komodo 极简浅/暗体系 + Vast.ai 风格 GPU 计费卡片）**：
  - 统一升级为 shadcn/ui 中性灰白/深碳表面层次（`#FAFAFA` / `#FFFFFF` 与 `#09090B` / `#111114`）配合单一 Colab 琥珀强调色（`#E37400`），去除彩虹高饱和药丸徽章，修复浅色模式下日志框底色偏脏的问题。
  - 重构「可用机型与计费」为 3 列等高卡片网格，新增 `全部 / GPU / TPU / CPU` 快捷筛选、清晰架构与完整显存展示（告别 `RTX PRO 600...` 截断）、基于 7 天放货热力的迷你趋势线、大字等宽 `CU/hr` 主单价以及一键「启动 / 抢卡」直达入口。
  - 按 Komodo 风格重构顶部三联配额 KPI 卡片、活跃实例顶部横向 `System Info` 元信息条、高对比深墨色显存/内存/磁盘进度条与全宽 14 天 CU 账单柱状图。

## v1.6.1

### 修复
- 修复 `evaluate_off_peak_window()` 与 `next_off_peak_start()` 在传入带时区的时间戳时被转换到系统默认时区的问题，确保在任意时区环境（含 UTC CI 节点）结果一致。

## v1.6.0

### 新增
- **智能错峰抢卡与全球算力潮汐（`server/sniper_heatmap.py`、`server/sniper.py`、`server/web_sniper_bridge.py`、`ui/src/views/sniper.ts`）**：
  - 内置基于 UTC 自动换算至本机时区的欧美 GCP/Colab 昼夜潮汐模型（北京时间 `07:00–10:00` 及周末为黄金错峰窗、`04:00–16:00` 为错峰低谷、`16:00–次日 04:00` 为欧美叠加高峰），并融合本地 7 天放货热力图自动学习（实测命中率 `≥20%` 的时段自动升级为黄金窗口）。
  - 为后台 API 抢卡与网页抢卡双模式新增 `off_peak_mode` 三档策略：
    - `adaptive`（智能错峰变频）：欧美高峰期自动降频至 `90–300s` 省配额防 429，进入黄金错峰窗自动提速至 `15s` 抢第一时间放货槽位；
    - `offpeak_only`（仅错峰窗口抢）：欧美高峰期自动休眠不空耗轮次，进入错峰窗口自动唤醒开抢（支持跨夜/跨日 48 小时守护进程与重载持久化）。
  - `start_at` 新增 `next_offpeak` 与 `next_prime` 快捷语义，抢卡页顶部新增「全球算力潮汐」实时状态条、一键预约黄金窗/错峰预设按钮，以及跨夜小时级倒计时显示。

## v1.5.0

### 新增与架构升级
- **跨热重载与离机全链路持久化、自愈与独立守护进程接管**：
  - **DriveFS 状态持久化与反向隧道自愈（`server/drive_mount.py`）**：挂载元数据落盘至 `drive_mounts.json`（`0o600`，零 OAuth 令牌），插件热重载或重启后立刻保留只读/跨账号挂载标记，并自动重建本机 `_LocalDriveMetadataServer` 与 SSH `-R` 反向隧道（`dfs_ssh`）以及继续续推 `dfs_push` 短期令牌。
  - **SSH 端口转发持久化与无感接管（`server/ssh_tunnel.py`）**：本地端口转发落盘至 `ssh_forwards.json`（`0o600`），热重载时保留 `ControlMaster` 隧道不中断，重启后零中断认领存活转发并自动重建断连端口。
  - **脱钩长任务完结/失败主动通知（`server/detached_jobs.py`）**：后台巡检与独立守护进程主动监测运行中的脱钩任务，训练完成（`exit=0`）或异常退出（如 OOM）时立刻触发 macOS 系统通知并附带报错行摘要。
  - **独立守护进程单主接管与无冲突移交（`server/daemon.py`、`server/server.py`）**：新增 `mcp_server.lock` 与 `sniper_worker.lock` 系统级 `flock` 互斥锁；启动后台 API 抢卡时自动确保独立守护进程就绪，关闭 Antigravity 后无缝接管后台 API 抢卡、零浏览器 DriveFS、SSH 端口转发与脱钩长任务巡检（队列/挂盘/长任务运行期间不因 0 实例误退出），重开 Antigravity 后安全退让回交，彻底杜绝双进程重复开卡；同时修复网页抢卡 `shutdown()` 覆盖 `watching` 状态的问题。
- **后台 API 抢卡无人值守止损护栏与全自动闭环（`server/sniper.py`、`server/web_sniper_bridge.py`、`server/agent_tools.py`、`ui/src/views/sniper.ts`）**：
  - 为后台 API 抢卡补齐与网页抢卡对齐的看门狗预设（定时自停、闲置自停、CU 消费上限、停前备份路径与本机拉回目录），并在抢卡页双模式新增「抢到后自动零浏览器挂载 Drive（支持只读 RO 与跨账号共享盘，含只读与 Keep Plan 冲突预警）」以及「抢后脱钩脚本跑完自动停机（`init_auto_stop`）」。
  - 抢到算力并验收显存通过后，按「自动挂 Drive → 部署云端看门狗 → 启动脱钩脚本」顺序自动执行，所有预设随 `sniper_state.json` 落盘，主进程与独立守护进程执行一致。

## v1.4.1

### 新增
- **抢卡队列磁盘持久化与重载/重启自动恢复**：
  - 后台 API 抢卡（`sniper_state.json`）与网页抢卡监听（`web_sniper_state.json`）均新增 `0o600` 原子持久化，保留目标配置、当前轮数、存量实例基线与最近 60 条实时日志。
  - `server.py` 启动时自动恢复 12 小时内仍处于运行状态的抢卡队列（超过 12 小时自动暂停防误扣费；网页抢卡静默恢复监听不弹窗；手动停止或已抢到卡的任务绝不复活），插件热重载、版本更新或重开 Antigravity 后排队与日志不再丢失。

## v1.4.0

### 新增与架构升级
- **真正「零浏览器」Google DriveFS 挂载 + 原生只读 + 跨账号共享盘**：
  - 新增 `server/drive_creds.py`：在 macOS Keychain 独立服务（`colabhub-drive-accounts`）中完成一次 DriveFS OAuth 授权（全程仅面板可见 `app_auth`，不经过模型），长期 `refresh_token` 与 `client_secret` 永不离开 Mac。
  - 升级 `server/drive_mount.py` 与 `server/ssh_tunnel.py`（ControlMaster `-R` 反向隧道）为三级凭据架构：优先经 Reverse SSH 回连本机 `127.0.0.1` GCE Metadata 服务零落盘秒挂；无 SSH 时自动回退至仅通过 `stdin` 传递 60 分钟短期令牌的内存 Shim 并由 4 分钟保活循环自动续推；未授权或通宵离线训练时无缝回退官方 `credentials-propagation` 协议。
  - 原生支持 FUSE 只读挂载（`read_only=True`，防训练脚本或 Agent 误删 20TB 云盘数据）、跨账号挂载共享 Drive（A 号付费 GPU 挂载 B 号大容量云盘）、安全卸载（`unmount`）、坏缓存清理（`purge_state=True`），并在重挂/卸载前严格校验 `/proc/mounts` 杜绝误删真实云盘文件。
  - 面板账号抽屉新增一次性零浏览器 Drive 授权、默认共享盘绑定与默认只读开关；实例卡片新增「秒挂 Drive / 只读挂盘 / 卸载 Drive」与只读/跨账号标签。
- **MCP 工具精简（34 → 15 个 Agent 工具，大幅降低上下文 Token 占用）**：
  - 将原 34 个 Agent 工具按领域无损聚合为 15 个（`open_colabhub`、`colab_status`、`colab_runtime`、`colab_kernel`、`run_colab_code`、`run_colab_shell`、`run_colab_notebook`、`install_colab_packages`、`colab_job`、`colab_files`、`colab_drive`、`colab_sniper`、`colab_watchdog`、`colab_ssh`、`colab_gpu_lease`）+ 9 个仅面板工具，采用 `Literal` 枚举、精简描述与裁剪冗余建机参数。
  - 默认摘要输出压缩至 300–600 字符（`colab_status(..., verbose=True)` 按需展开），大对象仅通过 MCP App `structuredContent` 传给前端面板。
  - 提供环境变量 `COLABHUB_LEGACY_TOOLS=1` 按需开启旧工具名兼容别名，同步迁移控制面板前端、`rules/AGENTS.md`、`skills/colabhub/SKILL.md` 及全套文档。

## v1.3.3

### 修复与优化
- **后台 API 抢卡防 3 分钟卡死与实时反馈**：
  - 修复 `server/public_api.py` 中 `/v1beta/runtimespecs` 解析未兼容 Google 线上 `entry["key"]` 结构的问题，完整识别账号可用的全部规格（含 `H100`、`G4`、`A100`、`L4`、`T4`、`V6E1`、`V5E1`、`CPU`）。
  - 为后台抢卡链路新增 `single_attempt=True` 单次请求模式，绕过底层 `google-colab-cli` 默认 3 次静默重试加 70 秒退避导致的单轮盲等 3 分钟问题，并阻止 `auto` 模式在 Public API 明确返回缺货（gRPC `8` / `RESOURCE_EXHAUSTED`）、上限（`9`）或限流（`429`）时回退慢速旧接口 `/tun/m/assign`。
  - 后台抢卡新增每轮开始通道日志、单轮实测耗时、精简中文报错翻译、前端 1 秒级实时读秒（已等待 / 下轮倒计时）、`Public API v1beta 就绪` 徽章以及未初始化免费 GCP 配额项目时的一键初始化引导横幅。

## v1.3.2

### 修复
- **Chrome 伴生扩展实机 Google Colab DOM 适配**：
  - 修复 `extension/content.js` 中 `queryAllDeep(selector, root)` 漏遍历根节点自身 `shadowRoot` 导致无法定位 `colab-connect-button` 按钮的问题。
  - 新增 `dispatchClosureClick()`（`mouseover` → `mousedown` → `mouseup`）完整鼠标事件序列，解决 Google Closure UI 顶栏 `#runtime-menu-button` 与「更改运行时类型」菜单项不响应单纯 `.click()` 的问题。
  - 修复 `selectHardwareInDialog()` 兼容 Material Web `mwc-radio` 的 `value="GPU,H100"` / `TPU,V6E1` 与 `opacity: 0` 原生单选/开关输入可见性判定；`triggerConnectButton()` 兼容 `连接 H100 高 RAM` 等中文前缀与 `colab-toolbar-button#connect`，`extension/background.js` 兼容 `/notebook#create=true` 路径，并优化 `/pair` 引导页内联代码排版与 5 分钟有效期提示。

## v1.3.1

### 新增
- **网页抢卡一键免复制配对与面板遥控启停**：新增 `GET /pair` 与 `POST /api/pair` 本地一次性回环配对接口（`#nonce` 一次性凭证、校验 `X-ColabHub-Extension: 1` 与 Origin），扩展新增 `extension/pair.js`；点击面板「一键网页抢卡」自动唤醒 Chrome、免复制同步本地端口与 Token、自动新开 Colab 笔记本页并开抢，面板点停止时同步停止。
- **零扩展 `chrome-devtools` 网页抢卡流程**：在 `skills/colabhub/SKILL.md` 与 `rules/AGENTS.md` 中固化结合 `chrome-devtools` MCP 驱动当前 Chrome 选卡并由 ColabHub 自动接管的零扩展方案。

### 修复与安全加固（第二轮全面审查 66 项）
- **SSH / `rsync` / 在线文件编辑 / 密钥安全**：修复 `ssh_tunnel.py` 缺少 `import time` 导致的 `rsync` 崩溃、`_ensure_master(force=True)` 自死锁、冷启动 30 秒 `stderr` 管道超时、`rsync` 参数注入与 GNU `rsync >= 3.2.4` 路径引号兼容、`~/.ssh/config` 换行注入、`download_file`/`upload_file` 提前拉取全量 Base64、`..` 路径越过根目录护栏；在线编辑器（仅面板可见）默认不脱敏避免写坏远端密钥并增加 `[REDACTED]` 写保护；`execute_no_history()` 禁止回退到 `store_history=True`；修复脱敏缓存未热放行与普通 `env` 污染脱敏表；`ssh_bridge.py` 切换为单线程 `selectors` 桥接避免并发 `SSL_read`/`SSL_write`。
- **Public API `v1beta` / 鉴权 / 守护进程与 macOS 锁**：补齐 ProtoJSON 省略字段归一化与空 `op.response`/HTTP `409` 恢复、`unassign()` 捕获 `QuotaProjectError` 回退、修复 `list_assignments_with_retry()` 死代码超时与 `AuthorizedSession` 刷新通道绕过免 TUN 代理、Session 池改 LRU、修复配额项目 Single-Flight 竞态与幽灵账号注入；清理 Windows/Linux 死代码，实现 macOS 可重入 `file_lock()` 与 `0o600` 原子写；`daemon.py` 增加 `ps` 进程校验、按卡型加权算费与真实 `/api/kernels` 状态。
- **看门狗 / GPU 租约 / 抢卡 / 长任务 / 扩展**：看门狗预警与静默顺延持久化至跨进程 `watchdog_runtime.json` 消除 `daemon.py` 与主进程脑裂，补充 VM 端 Quiet Hours 与 15s 紧急唤醒周期；修复多账号快照清空他账号 GPU 租约及 4 条租约绕过路径、`claim_shard()` 排除 CPU 并按卡池隔离；修复扩展首轮误判假断连、下拉箭头盲连、顶栏误折叠、热力图重复计失败与 MV3 停启竞态；修复长任务 128 KiB 分页截断。
- **内嵌终端 / 全量双语 / 打包与文档**：修复内嵌终端切机轮询死锁与并发读写/关闭竞态（接入 `selectors`、`TIOCSCTTY`、后台回收线程与复用回放）、切账号/切机清理终端与编辑器状态、全局顶栏展示 60s 预警倒计时、面板停机/重启支持租约强操；英文界面覆盖率从 14.8% 补齐至 100% 并修复语言切换竞态；发布 ZIP 排除 438 KB 截图（瘦身约 40%），发版脚本与 CI 增加全量版本号、Tag、锁文件与 `ui/dist/dashboard.html` 一致性校验，文档站全量同步。

## v1.3.0

### 新增
- **官方 Colab Public API (`v1beta/runtimes`) 双引擎**：新增 `server/quota_project.py`、`server/public_api.py` 与 `colab_public_api` 工具，支持免 `gcloud` 自动发现或创建免费 GCP 配额项目（`x-goog-user-project`）、检测未同意服务条款并提供直达链接、通过异步 `:wait` 长轮询创建实例（避免旧通道 30s 503 超时）、双主键（`runtime_name` / `endpoint`）持久化与 `/v1beta/runtimespecs` 规格资格预检。
- **ControlMaster `rsync` 断点续传与远端文本在线编辑**：超过阈值（默认 16 MB）的文件和目录自动经现有 SSH `ControlMaster` 隧道走 `rsync --partial` 传输（兼容 macOS 自带 `openrsync` 与 GNU rsync 3.x）；新增 `app_file_editor` 与文件浏览器内置编辑器，支持 `.py` / `.yaml` / `.json` / `.log` 原地查看编辑与 SHA-256 冲突检查。
- **面板内嵌交互式真终端（`xterm.js` over SSH）**：新增 `server/terminal_pty.py` 与 `app_terminal`，在单文件面板中内嵌 `@xterm/xterm` 与自适应尺寸插件，复用 `ControlMaster` SSH 隧道直接在侧边栏运行 `nvtop` / `htop` / `tmux` / `vim`。
- **关机前 60 秒取消缓冲、静默时段与放货热力图**：定时关机与静默时段（Quiet Hours）触发前提前 60 秒弹出顶部红条和桌面通知并支持取消本次关机（`colab_watchdog(action="cancel_shutdown")`）；新增 `server/sniper_heatmap.py` 记录近 7 天 `卡型 × 24h` 放货热力图，并对连续 12 轮无货的冷卡自动降频为每 3 轮探测 1 次。
- **多 Agent 共享卡池租约（GPU Leases）**：新增 `server/gpu_leases.py` 与 `colab_gpu_lease`，支持 1–4 卡分片分配与跨 Agent 归属锁，阻止并行子 Agent 误停或重启正在使用中的实例。
- **中英双语界面与首个正式 GitHub Release**：面板顶栏新增 `中文 / EN` 实时切换并持久化；发布带 `antigravity-colabhub.zip` 与 `SHA256SUMS` 的正式 Release，启用内置热更新校验链路。

### 修复与加固
- **Chrome 伴生扩展实战加固**：`extension/content.js` 增加顶栏折叠自动展开与右上角连接按钮下拉箭头回退；`extension/background.js` 结合后端 `GET /api/state` 活跃实例信息识别后台标签页 WebSocket 假断连，避免重复抢卡。

## v1.2.0

### 新增
- **浏览器抢卡与自动接管**：新增本地 `127.0.0.1` 桥接服务（`server/web_sniper_bridge.py`）、`colab_web_sniper` 工具和 Chrome / Edge MV3 伴生扩展（`extension/`）。兼容手动网页连接、`colab-gpu-grabber` 自定义 Webhook 与伴生扩展联动；接管后自动检查显存、注入钥匙串密钥、配置自动关机与初始化脚本，遇到登录或人机验证时暂停提醒人工处理。
- **系统钥匙串环境变量管理**：新增 `server/secrets_vault.py` 和仅面板可见的 `app_secrets` 工具，支持自动注入远端进程内存并对输出与日志脱敏。
- **历史 CU 账单**：新增 `server/cu_ledger.py` 与 `colab_cu_ledger`，持久化记录每次会话消耗、活跃/闲置拆分、结束原因，并在概览页展示近 14 天柱状图。
- **独立后台进程与热重载**：新增 `server/daemon.py`（使用 `flock` 单例锁，0 台活跃实例自动退出）、`server/supervisor.py` 与 `colab_daemon`，插件更新后无需重启 Antigravity。
- **备用代理切换与本地端口自动发现**：支持 `proxy_fallback_urls` 异常冷却 60 秒自动切换；未开 TUN 且未开系统代理时自动探测本地 Clash 等代理端口。
- **停机前拉回本机与 Drive FUSE 重挂**：Keep Plan 支持未挂 Drive 时直接下载产物到本机目录；新增 `mount_colab_drive(action="heal")` 修复假死挂载而不重启内核。
- **在线文档**：基于 VitePress 建立文档站点并接入 GitHub Pages 自动部署。

### 修复与安全加固
- 修复 `daemon.py` 与 `ssh_bridge.py` 的 `ColabEngine` 构造参数签名，并移除 `ssh_bridge.py` 建立连接后的 15 秒空闲读超时，防止长时 SSH 会话掉线。
- 收紧所有模型可见输出中的敏感信息脱敏：默认隐藏代理账号密码、本地桥接 Token 与 Webhook 地址，新增仅面板可见的 `app_web_bridge` 工具，禁止通过 URL `?token=` 传参鉴权。
- 密钥注入改用 `store_history=False` 独立执行路径，避免写入远端 IPython 历史数据库；修复 macOS Keychain 锁定时缓存空字典和日志脱敏过滤器递归问题，并保留已删/禁用密钥的进程期脱敏。
- 修复多账号场景下自动关机基线、`balance_floor_cu` 与 Drive 挂载状态串号问题；修复修改配置时覆盖原定关机截止时间以及 VM 端僵尸进程误判。
- 修复网页抢卡与后台抢卡的多项问题：基线查询失败时拒绝启动（避免误删已有实例）、新增 `POST /api/resume` 支持人机验证后双向恢复、修复显存校验调用方法名与拒绝后继续降级的问题、修复扩展 Shadow DOM 对话框检测与重复注入。
- 强化代理转发、文件传输与热更新安全：过滤 macOS 分流 VPN（`IFSCOPE`）误判、修复明文 HTTP 复用和 IPv6 绕过、禁止打包下载根文件系统 `/`、热更新强制要求 SHA-256 并校验每次重定向目标域名、限制解压体积并拒绝符号链接。
- 修复面板样式缺失的 CSS 变量、3 栏底部导航对齐、轮询竞态与账号切换后的状态残留。

## v1.1.0

### 新增
- **云端自动关机与费用上限**：新增 `server/watchdog.py` 与 `colab_watchdog`，支持定时关机、`+2h` 续期、闲置停机、余额下限、单次消费上限及停机前同步到 Drive。
- **后台长任务与本地日志解析**：新增 `server/detached_jobs.py` 和 `colab_job_start` / `colab_job_logs` / `colab_job_stop`，支持突破同步超时并在本地解析 tqdm、ETA、Loss 曲线和报错行。
- **抢卡队列增强**：增加最低显存检查、多卡顺位回退、超时对账防重复开卡、预约开始时间与抢后初始化脚本。
- **SSH 与端口转发**：新增 `server/ssh_bridge.py`、`server/ssh_tunnel.py`、`colab_ssh_config` 与 `colab_port_forward`，支持 `ControlMaster` 多路复用与免 TUN 代理。

### 修复
- 修复 `https://` 上游代理双向转发时的 OpenSSL 并发问题（改用单线程非阻塞循环）。
- 修复明文 HTTP 经代理转发时的请求格式、`agy-powertools` 禁用状态误识别以及系统 TUN 路由检测。

## v1.0.0

- 首个发布版本：复用 `google-colab-cli` 官方 OAuth 与系统钥匙串多账号存储、Antigravity MCP App 面板、实时用量/显存/机房/90 天过期监控、三层费率表、交互控制台、文件浏览器、Notebook 运行、Google Drive 挂载、4 分钟后台保活、基础抢卡队列、纯标准库代理转发与 SHA-256 校验更新。
