# TaskDock 2.3.5 源码审查与下一阶段升级规划（含 2026 联网调研修订）

- **审查基线**：TaskDock 框架 `2.3.5`（插件 API `1`），配套插件 `automation-workspace 1.4.9`、`miyoushe-sign 1.3.6`、`genshin-redeem 1.1.8`、`mail-delivery 1.3.12`、`ai-checkin 1.4.7`
- **生产基线**：NAS 最近记录版本为 `2.1.16`（切换前需重新核对实际运行状态与卷结构）
- **规划原则**：保留纯 SMTP 邮件通知、禁止在线脚本/Shell 执行、保护历史业务数据与整卷回退能力；**先完成生产稳定发布与底层技术栈升级，再统一开展下一阶段深度 UI 优化**。

## 执行结论与发布策略建议

建议**先发 `2.3.6` 稳定性补丁并集中构建离线包完成 NAS `2.1.16 → 2.3.6` 生产切换，再依次推进 `2.4.0` / `2.4.1` 底层技术栈升级（`ai-checkin` 纯 Python 化去 Node 24、全插件收口公共底座、按实测指标迁 ASGI/SSE），待技术栈升级稳定后再在 `2.5.0` 集中实施深度 UI 优化，最后在 `2.6.0` 启动新功能试点**。结合 2026 年最新联网技术调研，本版规划对原方案做了 6 项关键修订：明确了 **SSE 在 NAS HTTP/1.1 直连下的 6 连接上限与反代防缓冲规范**、将 ASGI 默认栈收敛为 **Starlette + Uvicorn**、补充了 **SQLite WAL 禁止运行于 NFS/SMB 挂载卷的文件系统预检**、补齐了 **`uv` 禁用自动下载外部 Python 的安全参数**、将只读 MCP 对齐至 **2026 Streamable HTTP 安全规范**，并核实了 2026 年米游社多游戏便笺与库街区协议生态现状。

## 一、2026 联网深度调研结论与计划修订要点

| 调研主题 | 2026 业界现状与关键依据 | 对 TaskDock 升级计划的具体修订 |
| --- | --- | --- |
| **SSE 与 HTTP/1.1 / 反代陷阱** | 浏览器在 **HTTP/1.1** 下对同源并发连接硬限制为 ~6 个（跨全部标签页及同源 iframe 共享），多标签开 SSE 会直接饿死常规 API（[Svix 2026](https://www.svix.com/resources/faq/websocket-vs-sse/)、[AlgoMaster 2026](https://algomaster.io/learn/computer-networks/server-sent-events)）；Nginx/群晖反代默认缓冲响应并 60s 断连（[OneUptime 2025](https://oneuptime.com/blog/post/2025-12-16-server-sent-events-nginx/view)、[Hugging Face 2026](https://huggingface.co/blog/hal9/llm-app-timeouts-production)）；原生 `EventSource` 不支持自定义鉴权头（[Medium 2026](https://medium.com/womenintechnology/most-real-time-features-dont-need-websockets-bb6f8ffb4607)） | **`2.4.1` 修订**：① 严禁每个标签页/iframe 独立常驻 SSE，改为 **单源单流**（通过 `BroadcastChannel` 跨标签复用，或仅在活跃安装/更新时按需建连）；② 后端强制输出 `Cache-Control: no-cache, no-transform`、`X-Accel-Buffering: no` 与 20s `: ping` 心跳；③ 文档明确直连 HTTP/1.1 走按需流，反代 HTTPS 开启 HTTP/2 才启用长驻流 |
| **ASGI 服务器选型（Uvicorn vs Granian）** | 2026 对比显示（[DeployHQ 2026](https://www.deployhq.com/blog/python-application-servers-wsgi-vs-asgi-guide)），Rust 实现的 Granian 单 worker 约 15 MB（Uvicorn 约 20 MB），但在低 QPS 数据库/CRUD 负载下吞吐差距 <10%，且 Granian 跨 Rust/Python 边界调试栈不如 Uvicorn 直观 | **`2.4.1` 修订**：明确将 **Starlette + Uvicorn（+ `a2wsgi` 挂载旧 Flask 插件）** 设为首选默认，保证 Windows/Linux 双端一致的调试与稳健性；Granian 仅保留为后续可选评估项 |
| **SQLite WAL 在 NAS 卷上的边界** | SQLite 官方与 2026 生产实践明确指出：**WAL 依赖本地 POSIX 共享内存（`-shm`），在 NFS/SMB/CIFS 网络文件系统上无法工作且会导致毁库**；同时需防范 `-wal` 无限增长引发的延迟尖峰（[SQLite WAL Mode in Production APIs 2026](https://www.kunalganglani.com/blog/sqlite-production-api-wal)） | **`2.4.1` 修订**：开启 WAL 前增加 **本地文件系统类型预检**（检测到 NFS/SMB 挂载拒绝开启并告警）；启用时成套配置 `busy_timeout=5000`、`synchronous=NORMAL`、`wal_autocheckpoint=1000`，备份统一强制走 `sqlite3.Connection.backup()` 并配合低峰期 `wal_checkpoint(TRUNCATE)` |
| **`uv` 隔离安装供应链安全** | 根据 [Astral uv CLI 文档](https://docs.astral.sh/uv/reference/cli/)，`uv` 默认可能读取宿主配置或自动从外网下载受管 Python 运行时 | **`2.4.1` 修订**：若引入 `uv` 替代 `pip`，必须强制附加 **`UV_NO_CONFIG=1`**、**`UV_NO_MANAGED_PYTHON=1`**（`--no-managed-python`）、`--only-binary :all:`、`--no-cache`、`--no-progress`，并剥离宿主 `UV_*` 环境变量 |
| **MCP 2026 传输与安全规范** | [MCP 2026-07-28 规范](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http) 已用单一 `POST /mcp` 的 **Streamable HTTP** 取代旧版 HTTP+SSE；[CSA 2026-11 安全报告](https://labs.cloudsecurityalliance.org/research/csa-research-note-mcp-transport-trust-gap-20261109-csa-style/) 披露多个官方 SDK 因未校验 `Content-Type: application/json`（允许 `text/plain` 绕过 CORS 预检）及未校验 `Origin` 导致本机 DNS 重绑定漏洞 | **`2.6.0` 修订**：只读 MCP 试点明确基于 **Streamable HTTP（`POST /mcp`）**，强制校验 `Content-Type: application/json`、对非法 `Origin` 返回 `403`、默认仅绑定 `127.0.0.1`、强制独立 Bearer Token（严禁复用 Cookie） |
| **游戏生态 2026 协议现状** | [seriaati/genshin.py](https://github.com/seriaati/genshin.py) 与社区项目（如 [mihoyo-mcp](https://glama.ai/mcp/servers/AI1379/mihoyo-mcp?locale=de-DE)）在 2026 下半年持续维护《原神》《崩坏：星穹铁道》《绝区零》的实时便笺；库街区（《鸣潮》）已有持续活跃的纯 Python 异步库 [Wuthery/kuro.py](https://github.com/Wuthery/kuro.py) | **`2.6.0` 修订**：游戏生态内优先扩展复用 `miyoushe-account` 的**星铁/绝区零实时便笺**（零新增账号登录体系、投入产出比最高），库街区独立双插件排在其后并在实施前做风控实测 |

## 二、v2.3.5 开发进度盘点与历史审查条目核对

从 `2.1.16` 到 `2.3.5`，团队已经完成了原规划中绝大部分高优先级整改。以下是逐项源码核对结果：

| 历史规划条目 | 当前状态 | 源码与测试依据 | 说明 |
| --- | --- | --- | --- |
| 非本机缺少鉴权时安全失败与设密指引 | **已完成** | `CHANGELOG.md` 2.1.17、`lan_access.py`、`tests/test_audit_access.py` | Linux 反代 HTTPS 场景仍待环境实测 |
| 可选持久登录（30 天）与退出其他设备 | **已完成** | `CHANGELOG.md` 2.1.18、`lan_access.py`、`templates/access.html` | 需在生产 HTTPS 反代下补验 Cookie 行为 |
| 插件自主更新守卫与退役旧插件 | **已完成** | `module_runtime.py:27`（`RETIRED_MODULES`）、`dock_manager.py`、`tests/test_schedule_handoff.py` | `WORKSPACE_TASKS` 硬编码已彻底清除，`code-discovery`/`code-redemption` 已退役 |
| 签到与兑换调度归还插件与时区持久化 | **已完成** | `modules_src/miyoushe-sign/schedule.py`、`modules_src/genshin-redeem/schedule.py`、`tests/test_schedule_jitter.py` | 发现每日模式领取后崩溃漏跑瑕疵，见下文 |
| 公共 Web 工厂与多地址安全抓取器 | **部分完成** | `plugin_web.py`（57 行）、`public_fetch.py`（27 行）、`tests/test_fetch_fallback.py` | 当前仅 `webpage-monitor` 与 `feed-subscriptions` 已接入，其余 5 个独立插件尚未迁移 |
| 加密卷备份与 SMTP 事件级别/静默期 | **已完成** | `scripts/backup_volume.py`、`tests/test_backup_volume.py`、`CHANGELOG.md` 2.3.1 | 生产真实 SMTP 投递与退信仍待环境实测 |
| 首批 UI 改进（单行顶栏、状态筛选、批量更新） | **已完成** | `CHANGELOG.md` 2.3.0、`static/app.js`、`tests/ui/ui_*.cjs` | 深度 UI 优化（Grid 布局、暗色层级、14px 字号、ES Modules）按要求延后至技术栈升级后 |
| 底层技术栈升级（去 Node 24、ASGI/SSE、`uv`） | **待实施** | `Dockerfile:1-13` 仍含 `node:24`、`requirements.txt` 仍为 Flask + Waitress | 规划纳入 `2.4.0` / `2.4.1` |
| SQLite WAL 评估与脚本目录归档 | **延后/待实施** | `plugin_storage.py:57-64` 未开 WAL；`scripts/` 增至 42 个 `.py` 文件 | `ui_*.cjs` 已移至 `tests/ui/`，历史离线脚本仍待归档 |

## 三、发布前可靠性深度审查（源码实证）

### 1. `attach_scheduler` 停止顺序竞态 — **阻断发布（Blocker，必进 `2.3.6`）**
- **依据**：`module_runtime.py:155-169`。
- **问题**：`stop()` 中先调用 `previous_stop()`，再执行 `worker.join(10)`；同时第 167 行 `addon.quiesce = stopping.set` 直接覆盖了插件原有的 `quiesce`。对于 `ai-checkin`，`previous_stop` 会立即关闭 `CreditBridge` 并强杀 Node 子进程，而此时调度线程 `worker` 可能仍在执行 `run()`；若 `previous_stop()` 阻塞或抛异常，`worker.join(10)` 甚至不会被执行。
- **最小改动**：先执行 `stopping.set()` 和 `previous_quiesce()`（若存在），再等待 `worker.join(10)`，确认调度线程退出后再在 `finally` 中调用 `previous_stop()`。
- **合成故障测试**：构造一个 `run()` 内持锁休眠 1 秒、且 `previous_stop()` 释放共享资源的合成插件，验证停止时不会在 `run()` 执行期间提前关闭资源，且超时后再次调用 `stop()` 可正常重试。

### 2. `genshin-redeem` 每日模式领取执行权后崩溃漏跑 — **建议进 `2.3.6` 补丁**
- **依据**：`modules_src/genshin-redeem/schedule.py:82-88`。
- **问题**：定时每日模式（配置了 `scan_at`）下，第 84–87 行在调用 `scan()` **之前**即提交 `UPDATE scan_schedule SET last_day=?`。若进程在提交后、完成扫描前崩溃或被重启，重启后 `last_day == today`，当日全天兑换扫描被静默跳过（区间模式仅跳过 1 个短周期，影响远小于每日模式）。
- **最小改动**：将每日执行权拆分为“租约/进行中标记”（如增加 `scan_state` = `idle|running|done` 与 `claimed_at`），仅在 `scan()` 完整返回后置 `done`；重启若发现当日停留在 `running`，因单码兑换已有 `redemptions` 表幂等保护，可允许在安全窗口内补跑一次或在时间线显式标出“扫描中断，待确认”。
- **合成故障测试**：Mock `scan()` 抛出 `SystemExit` 或模拟中断，重建插件实例后验证不会静默吞掉当日排期且已兑换过的码不会重复提交。

### 3. `ai-checkin` 重试标记写入后中断 — **非阻断，建议 `2.3.6` 补审计或在 `2.4.0` 纯 Python 迁移时一并收口**
- **依据**：`module_build/ai/src/scheduler.ts:166-179`。
- **问题**：第 167 行在 `service.runCheckin()` 前写入 `signin_retry.used = 1`。从防风控角度，这种“至多一次”语义是合理的（避免提交结果不确定时重启重放触发风控）；但若在写入 `used=1` 后、`checkin_journal` 落库 `pending` 前进程退出，重启后第 160–162 行会直接把 `next_run_at` 顺延至次日，**没有任何审计记录或界面提示**。
- **最小改动**：保持不自动重放不确定提交的保守策略，但在第 167 行写入 `used=1` 时同步写一条 `checkin.retry_claimed` 审计记录，或在重启检测到 `journal.status === 'retryable' && retry.used === 1` 时记入一次明确的状态提示，方便用户识别并决定是否手动补签。

### 4. `WorkspaceMigration` 缺表/冲突即永久完结与在线更新回退边界 — **建议进 `2.3.6` 补丁**
- **依据**：`plugin_storage.py:121-176`、`dock_manager.py:525-553`。
- **问题**：
  1. `WorkspaceMigration.run()` 无论 `source.is_file()` 是否存在、或 `counts["missing"]`/`counts["conflict"]` 是否大于 0，第 173 行均无条件写入 `INSERT INTO migration VALUES ('workspace-v1')`，导致异常或乱序安装后永久跳过补迁；且冲突仅打 `INFO` 日志，用户无感知。
  2. `dock_manager.py` 的 `dock_update_recovery` 仅恢复 `modules.sqlite3` 元数据，不会回滚插件自身 `data/<plugin>/state.sqlite3` 的写入；若在线更新激活新版触发迁移后因后续步骤失败回退，旧版面对已写入的插件库可能出现状态不一致。
- **最小改动**：当 `source` 不存在时写入独立标记或允许显式补迁命令；将 `conflict` 升级为 `WARNING` 日志并记录到框架事件表；在线更新前文档/流程明确“含数据结构迁移的大版本走离线整卷备份升级，不依赖热回退”。

### 5. 维护与性能核查（轮询、未接线 AI 接口、CSV 导出与 SSE 判据）
- **前端轮询现状**：宿主 `static/app.js:1316` 每 `5s` 轮询；同时多个插件 iframe 内置独立高频轮询——`skland-sign`（2s）、`webpage-monitor`（2.5s）、`genshin-events`（2.5s）、`game-updates`（3s）、`feed-subscriptions` / `genshin-notes` / `automation-workspace`（5s）。
- **未接线 AI 接口与 CSV 安全**：`module_build/ai/src/service.ts:837-872` 导出了 12 个未接入 `bridge.ts` 的死代码方法（`refreshToken`、`listHistory`、`historyCsv`、`getDay`、`saveReport`、`addTodo`、`updateTodo`、`removeTodo`、`calendar`、`listBackups`、`backupPath`、`removeBackup`）。其中 `historyCsv`（`service.ts:481-486`）**未对 `=`, `+`, `-`, `@`, `\t`, `\r` 做 CSV 公式中和**。当前因未暴露无安全风险，建议在 `2.4.0` 纯 Python 迁移时直接清理未接线死代码；若未来开放 CSV 导出，必须前置实现公式中和与单测。
- **是否引入 SSE 的量化判据与采样方法**：
  - **采样方法**：在典型 NAS 上开启 3 个浏览器标签页（总览 + 插件管理 + 任一插件页）并执行一次依赖安装/批量更新，持续 5 分钟采样：Waitress 活跃工作线程数、`/api/modules` 与 `/api/timeline` 的 P95 响应耗时、以及容器空闲 CPU 占用。
  - **引入门槛**：仅当满足以下任一条件时在 `2.4.1` 随 ASGI 启用 SSE——① 活跃线程持续占用 ≥ 50%（≥ 4/8）；② API P95 耗时 > 500 ms；③ 产品明确要求实时安装日志与任务状态推送。若未达门槛，在 `2.3.6` 先通过 `document.visibilityState === 'hidden'` 暂停后台标签页轮询，即可极低成本削减大部分无效请求。

## 四、生产 NAS 升级路径（`2.1.16` → `2.3.6`）与回退方案

### 1. 路径选择：推荐“离线整包一步直升 `2.3.6`”
- **对比**：若经 `2.3.0` 分段升级，需经历两次停机、两套离线包制作与两次冷卷校验，且 `2.3.0` 仍保留旧调度接口，反而增加混合版本排障面。鉴于约束明确“旧版插件无须保持运行兼容”，且 `2.3.5+` 的 `WorkspaceMigration` 与 `legacy_workspace_schedule` 已直接兼容 `2.1.16` 的 `automation-workspace/miyoushe.sqlite3`，**推荐构建 `taskdock-upgrade-2.3.6.tar.gz` 离线包一步直升**。
- **测试矩阵补全**：保留 Windows 已验证的 `2.3.0 → 2.3.6 → 2.3.0` 冷卷路径，并**强制补齐 Linux Docker 下的 `2.1.16 → 2.3.6 → 2.1.16` 合成旧卷实测**。

### 2. 切换前卷预检与切换顺序
1. **生产核对与停机快照**：在 NAS 确认当前实际框架版本、已安装插件清单、运行状态，以及是否存在 `code-discovery`/`code-redemption`；停止容器后使用 `scripts/backup_volume.py` 生成加密快照并额外保留一份原卷只读物理备份（用于故障回退）。
2. **离线包切换顺序**：
   - 检查 `dock_update_recovery` 与 `dock_pending` 无未决冲突（`scripts/upgrade_installed.py`）。
   - 替换框架镜像至 `2.3.6` 并按依赖拓扑依次离线更新插件：`miyoushe-account` → `miyoushe-sign 1.3.6+` / `genshin-redeem 1.1.8+` / `genshin-notes` → `skland-account` → `skland-sign` → `ai-checkin` / `mail-delivery 1.3.12+` / `webpage-monitor` / `feed-subscriptions` / `game-updates` / `genshin-events` → `automation-workspace 1.4.9+`。
   - 退役插件处理：`code-discovery` 与 `code-redemption` 停止并卸载元数据，其历史兑换记录保留在既有业务库中，由 `genshin-redeem` 通过 `WorkspaceMigration` 一次性接续。
3. **停机影响与硬停止条件**：预计停机 5–10 分钟（避开每日签到/兑换窗口）。出现以下任一情况立即中止切换并回退：① 离线预检发现未清理的 `dock_update_recovery`；② 启动后 `/health` 返回 `degraded: true` 且存在核心业务插件报错；③ 既有米游社/森空岛/AI 账号或 SMTP 凭据解密失败；④ 时间线排期丢失或时区偏移。
4. **故障回退步骤与成功判据**：停止 `2.3.6` 容器 → 切回原 `2.1.16` 镜像与原 `compose.yaml` → 用停机前原卷只读备份完整覆盖 `/data` → 启动容器。**成功判据**：`/health` 正常、所有原启用插件恢复运行、登录鉴权有效、历史账号与近期日志完整可读。

## 五、分批升级计划（先稳生产 → 再升技术栈 → 后做 UI 优化 → 再扩功能）

| 批次和建议版本 | 优先级及依据 | 改动范围与依赖 | 验收环境及通过标准 | 失败停止点与回退方式 |
| --- | --- | --- | --- | --- |
| **批次 1 · `2.3.6`**（生产发布基线补丁） | **P0 · 发布阻断修复与生产切换基线**。先修复 `attach_scheduler` 停止顺序竞态并收口调度/迁移边界，再切生产 NAS | `module_runtime.py`（`attach_scheduler` 停止与 `quiesce` 链）、`genshin-redeem/schedule.py`（每日租约防漏跑）、`plugin_storage.py`（`WorkspaceMigration` 缺表/冲突处理与告警）、`ai/src/scheduler.ts`（重试中断审计）、前端后台标签页降频轮询；构建 `taskdock-upgrade-2.3.6.tar.gz` | Windows Python 全量回归 + AI 28 项 + Edge 18 组；**新增 Linux Docker 实测 `2.1.16 → 2.3.6 → 2.1.16` 合成冷卷**、加密恢复、反代 HTTPS、模拟 SMTP 与定时调度验收 | Linux 冷卷迁移出现凭据解密失败、排期丢失或停启死锁即停止发布；生产切换失败按原镜像 + 原配置 + 原卷恢复 |
| **批次 2 · `2.4.0`**（技术栈升级一：去 Node 24 与底座统一） | **P1 · 最高 ROI 底层减负**。砍掉仅服务单一插件的 Node 24 双运行时，消除跨进程锁阻塞，统一全插件安全底座 | 将 `module_build/ai/src/`（18 个文件，零 Node 专属依赖）重写为纯 Python 插件，复用 `cryptography.AESGCM` 与 `sqlite3` 100% 兼容既有 `master.key` 和 `creditdock.db`；清理 12 个未接线死代码接口；其余 5 个独立插件迁入 `plugin_web.py` 与 `public_fetch.py`；归档 `scripts/` 历史版本脚本；**过渡期保留 Node 一个小版本验证后再于正式版移除 `Dockerfile` 中的 `node-runtime`** | 旧 Node 生成的 `master.key` + `creditdock.db` 无损解密；原 3 套 `.mjs` 测试 1:1 迁入 Python `unittest` 全绿；慢签到期间并发 `status` 与 `update_guard` < 200 ms；镜像体积与空闲 RSS 内存显著下降 | 任意平台协议回归失败或旧库凭据无法解密即暂停移除 Node；插件层一键回退旧版 `ai-checkin`（依赖过渡期镜像） |
| **批次 3 · `2.4.1`**（技术栈升级二：ASGI/SSE、WAL 防护与 `uv`） | **P1 · 并发与运维底座升级**。结合 2026 调研修订，规避 HTTP/1.1 连接耗尽、NFS 毁库与 `uv` 供应链风险 | 若满足 SSE 判据，宿主层迁至 **Starlette + Uvicorn + `a2wsgi`**（挂载现有 Flask 插件）；实现**单源单流 SSE**（`BroadcastChannel` 复用或按需建连）+ `X-Accel-Buffering: no` + `Cache-Control: no-cache, no-transform` + 20s `: ping` 心跳；补齐安全中间件对等校验（`TRUSTED_HOSTS`、请求体上限、同源校验、持久登录、`--setup` 双端口、优雅停机）；分库压测且**通过本地文件系统预检（拒绝 NFS/SMB）**后按需启用 WAL（配 `wal_autocheckpoint=1000` + `backup()`）；按需引入 `uv` 并强制 `UV_NO_CONFIG=1`、`UV_NO_MANAGED_PYTHON=1`、`--only-binary :all:` | 全量安全/鉴权/上传/双端口 `--setup` 回归 100% 通过；HTTP/1.1 多标签压测不阻塞常规 API；Nginx 反代 SSE 实时无缓冲且断连无协程泄漏；Linux Docker `SIGTERM` 优雅退出与 WAL 加密备份一致性验证通过 | 任一安全中间件行为漂移、反代/持久登录异常、HTTP/1.1 连接饥饿或优雅退出超时即中止；切回 `2.4.0` WSGI 镜像 Tag（数据卷与插件格式零变化） |
| **批次 4 · `2.5.0`**（技术栈升级完毕后的深度 UI 优化） | **P2 · 集中界面与前端架构打磨**。严格排在技术栈升级完毕后，避免先改前端再因 SSE/ASGI 返工 | `static/plugin-ui.css` 通用插件页 `columns: 2` 改 CSS Grid；`static/ui.css` 暗色 `--surface` 提亮、主按钮变量化、补充 `--warning` 色阶；正文基准提至 `14px`（辅助 ≥ 12px）；窄屏抽屉滑入过渡与移动端密度复核；`static/app.js` 按浏览器原生 ES Modules 拆分；接入 `2.4.1` 的单流 SSE 实时日志与时间线无感刷新，补齐密码显示切换与 `access.html` 缓存版本号 | Edge 18 组 UI 回归全绿并新增暗色/窄屏/Grid 布局/SSE 断线重连测试；保持零 `innerHTML` 注入点、贴边滚动条与 `prefers-reduced-motion` 兼容 | 出现嵌入页滚动冲突、主题闪烁或移动端遮挡即回滚前端静态资源提交 |
| **批次 5 · `2.6.0`**（下一批功能试点） | **P3 · 业务价值增量扩展**。在稳定平台与新 UI 上做单点可控试点 | **首选试点：`webpage-monitor` 与 `feed-subscriptions` 进阶增强**（包含/排除关键词、正则/数值阈值、动态行去噪、OPML 与网址批量导入导出）。次选独立插件按需立项：① 复用 `miyoushe-account` 的星铁/绝区零实时便笺（优先于库街区新账号体系）；② Mini Uptime & TLS 证书监控；③ 默认关闭的只读 MCP 适配器（**Streamable HTTP `POST /mcp`** + 严格 `Content-Type: application/json` + `Origin` 403 校验 + `127.0.0.1` 默认绑定 + 独立 Bearer Token） | 对应插件独立单测与合成样本测试全绿；不破坏现有监控基线与纯 SMTP 告警；只读 MCP 若立项须通过未授权拒绝、非法 Origin/Content-Type 拦截、字段白名单与只读不改库专项验收 | 按独立插件粒度停用或卸载，零影响宿主及其他业务插件 |

## 六、下一批功能候选横向对比（首选试点依据）

下表保留规划时的排序。服务可用性与 TLS 证书监控、星铁和绝区零便笺、只读 MCP、AI 摘要的实施进度见[项目状态](../../PROJECT_STATUS.md#当前任务)。

| 候选项 | 用户价值 | 已有能力复用 | 外部依赖与风险 | 推荐排序 |
| --- | --- | --- | --- | --- |
| **网页监控 & RSS 进阶（关键词/阈值/去噪/OPML）** | 高，直接解决日常监控误报多与批量管理痛点 | 完全复用 `public_fetch.py`、纯 SMTP 通知与现有存储 | 零新第三方依赖，接口稳定无封控风险 | **第 1 顺位（首选试点）** |
| **自托管运维插件（服务存活/TLS 证书到期/DDNS）** | 高，极契合 NAS 个人长期运行场景 | 复用 `attach_scheduler` 与纯 SMTP 通知 | 需单独定义局域网目标策略，避免放宽通用 SSRF 边界 | 第 2 顺位 |
| **游戏生态扩展（先星铁/绝区零便笺，后库街区）** | 中高，面向特定游戏玩家 | 星铁/绝区零直接复用 `miyoushe-account`；库街区参考 `kuro.py` 拆双插件 | 外部官方接口易变动、存在风控成本，实施前须核实 | 第 3 顺位 |
| **只读 MCP 状态查询适配器（Streamable HTTP）** | 中，方便外部 AI 助手查询当日任务状态 | 复用 `/health`、`/api/modules`、`/api/timeline` 内部模型 | 须满足 2026 MCP 安全基线（`Origin` + `application/json` + 独立 Bearer） | 第 4 顺位（ASGI 就绪后实施更顺滑） |
| **可选 `ai-summarizer` 摘要插件** | 中，压缩长公告与长网页变更 | 通过可选能力接入监控与日报 | 需用户自带模型服务或本地 Ollama，明确脱敏与失败回退 | 延后 |

## 七、首批可直接实施的任务、缺失证据与决策点

### 首批可直接实施的任务（`2.3.6` 范围）
1. 修复 `module_runtime.py:155-169` 的 `attach_scheduler` 停止顺序与 `quiesce` 链，并补充合成超时/资源回收单测。
2. 修复 `modules_src/genshin-redeem/schedule.py:82-88` 每日模式先改 `last_day` 再扫描的崩溃漏跑问题，补充中断恢复单测。
3. 修复 `plugin_storage.py:121-176` `WorkspaceMigration` 遇缺表/冲突即永久跳过的问题，提升冲突日志级别并补充补迁单测。
4. 为 `module_build/ai/src/scheduler.ts:166-179` 补齐重试领取审计日志与中断可见状态。
5. 为前端轮询增加 `visibilityState === 'hidden'` 节流，并在 NAS 镜像上采集一次轮询与 Waitress 线程基线数据（决定 `2.4.1` 是否上 SSE）。

### 仍缺的环境证据（`2.3.6` 切生产前必须补齐）
- Linux Docker 环境下 **`2.1.16` 真实结构合成冷卷 → `2.3.6` → `2.1.16`** 的完整迁移、加密恢复与回退演练记录。
- 生产 NAS 实际版本号、已安装插件清单、启用状态与卷目录（含文件系统类型，确认非 NFS/SMB 挂载）核对记录。
- 生产 HTTPS 反向代理下的持久登录 Cookie、同源校验与限流实测。
- 生产网络下的官方公告直连、真实定时器跨日触发与真实 SMTP 投递（含多收件人与静默期）验证。

### 需要项目负责人拍板的 3 个取舍
1. **`2.3.6` 生产切换时机**：是补完上述 4 项可靠性小修后立刻切生产 NAS，还是等 `2.4.0` 砍掉 Node 24 后合并做一次大切换？（推荐先发 `2.3.6` 稳住生产，降低单次变更半径。）
2. **是否需要引入 SSE 与 ASGI（`2.4.1`）**：如果实测加了后台标签页降频轮询后 Waitress 负载极低，是否仍要为了实时安装日志迁至 Starlette + Uvicorn，还是保留轻量 Flask + Waitress？
3. **未接线 AI 能力（`todos` / `daily_reports` / `historyCsv`）的去留**：在 `2.4.0` 纯 Python 重写 `ai-checkin` 时，是直接裁剪这 12 个未接线死代码接口保持极简，还是保留并在 `2.5.0` UI 阶段接上前端（若保留 `historyCsv` 须同步补齐公式注入中和）？

### 统一发布门槛（Release Gate）
任何面向生产的候选版（`2.3.6` 及后续主版本）均须同时满足：
- Windows Python 全量 `unittest` 零失败（明确记录合法跳过项）；
- 受影响的 Edge UI 回归测试（`tests/ui/*.cjs`）与 AI 回归测试全绿；
- Linux Docker 隔离环境通过 `2.1.16` 及上一正式版的合成冷卷升级、回退、SQLite `integrity_check` 与加密备份恢复演练；
- 反代 HTTPS、跨日定时触发与模拟/真实 SMTP 投递验收留证。
