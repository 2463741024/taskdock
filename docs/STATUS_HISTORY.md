# TaskDock 状态历史

> 2026-12-15 迁移的历史快照。下文“当前”“已上线”“下一步”及授权均限对应日期，不代表实时核验或新的操作许可。现行入口见[当前任务](../PROJECT_STATUS.md#当前任务)。地址、身份及代理配置值已隐去；命令与行内路径沿用原项目根语境。

来源：原 `PROJECT_STATUS.md`，正文按原行序保留，未重新编号。

| 原行号 | 内容 |
| --- | --- |
| 1–96 | [原当前任务](#当前任务)、阶段增量、R1–R24、D-1、D-2 与当时的授权。第 95 行 13 库是 12 月 11 日记录，12 月 12 日快照见[部署基线](deploy-2.8.0-20261212.md)。 |
| 97–250 | [历史记录](#历史记录)、[近期发布与审查](#近期发布与审查记录)、[历史阶段](#历史阶段记录) |
| 251–341 | [项目目标](#项目目标)、[UI 设计方案](#ui-设计方案)、接手说明、功能和[源码导航](#源码导航) |
| 342–411 | 启动、调试、发布、[验证及待验收事项](#验证结果与待验收事项) |
| 412 | 逐轮追加已废止；凭据保护仍有效。 |

---

# TaskDock 项目介绍与开发进度

框架插件 API 为 `1`。NAS 生产已更新至 `taskdock:2.8.0-20261214-proxy-scheme`（支持公网 HTTPS 双栈与受信任代理），GitHub 发布仓库已同步至 `2.8.0`（含 D-2 与 D-1，11 个配套插件同步至最新稳定包）。[部署与回退记录](deploy-2.8.0-20261212.md)

## 当前任务

- **2026-12-14 已上线公网 HTTPS 双栈与受信任代理方案（NAS 生产已生效）**：
  - **核心改动**（[app.py](../project/app.py)、[lan_access.py](../project/lan_access.py)、[compose.yaml](../project/compose.yaml)、[test_audit_access.py](../tests/test_audit_access.py)）：
    - 新增 `TASKDOCK_ALLOWED_HOSTS` 精确域名校验（`allowed_domains`）与 `TRUSTED_HOSTS` 合并，支持公网域名与局域网混合访问，并经 `enforce_public_transport` 阻断公网 Host 走 HTTP 或局域网伪造公网 Host（返回 `400`）。
    - `RequestSessionInterface.get_cookie_secure` 按请求 `request.is_secure` 动态判定 `Secure` Cookie，兼顾局域网 HTTP 与公网 HTTPS。
    - Waitress 启用单跳受信任代理（`TASKDOCK_TRUSTED_PROXY`），并新增 `TASKDOCK_TRUSTED_PROXY_SCHEME`（`public_proxy_middleware` / `prepare_proxy_application`）：仅当直连来源等于受信任代理 IP、目标为已配置公网域名且未显式携带 `X-Forwarded-Proto` 时，才回填 `wsgi.url_scheme="https"` 与 `SERVER_PORT="443"`。
  - **NAS 线上状态**：
    - 运行镜像：`taskdock:2.8.0-20261214-proxy-scheme`，项目名 `taskdock280`，3 层 compose 叠加（`compose-2.7.0.yaml` + `compose-2.7.1.override.yaml` + `compose-2.8.0-20261214-domain.override.yaml`），保留 `taskdock:2.8.0-20261212` 作为回滚镜像。
    - 双栈访问：公网 HTTPS 经 NAS `tunnel-taskdock.service` 反向 SSH 隧道至阿里云雷池 WAF（端口 8081）；局域网 HTTP 直连（端口 8081）。两端地址已隐去。
    - 代理配置：`TASKDOCK_TRUSTED_PROXY` + `TASKDOCK_TRUSTED_PROXY_SCHEME`（取值已脱敏）。
  - **回归验证**：`scripts/run-regression.ps1` 全量通过（`421 passed, 1 skipped, 324 subtests passed in 36.85s`）。
  - **说明**：本次公网改动已直接发布至 NAS 运行，**未重新打包发布至 `artifacts/publish-repo`（GitHub）**。

- **2026-12-12 已完成星铁兑换码插件 `starrail-codes 1.0.0`（仅本地开发与回归，待统一发版部署）**：
  - 新建独立插件 [starrail-codes](../project/modules_src/starrail-codes/module.json)（中文名：星铁兑换码，`1.0.0`，`api: 1`，`schedule: autonomous-v1`，依赖 `miyoushe-account`、`framework.min: 2.8.0`），专注国服《崩坏：星穹铁道》前瞻/直播兑换码自动采集、持久化去重、纯 SMTP 邮件合并提醒与一键复制，**不调用 `public-operation-hkrpg` 直兑端点**，**不改动任何现有稳定插件**。
  - **后端实现**（`group/gpt-6.0-astra` 主设计并审查 → 反重力审阅落盘）：
    - [storage.py](../project/modules_src/starrail-codes/storage.py)：基于 `plugin_storage.Database`（`starrail_codes.db`）建 `codes` 与 `settings` 表；大小写去重（`code_key`）且同码仅补充元数据，保留 `discovered_at` / `claimed` / `notified_at`；支持 `claim_unnotified_batch` / `finish_notify_batch` 批次防重状态机与崩溃残留 `sending -> uncertain` 恢复。
    - [service.py](../project/modules_src/starrail-codes/service.py) 与 [__init__.py](../project/modules_src/starrail-codes/__init__.py)：`Collector` 解耦复用 `miyoushe-account` 的 `Client.live_codes(GAMES["hkrpg_cn"], now)`；发现 1 个或多个未通知有效码时通过 `notification.mail.v3` 严格合并为 1 封邮件（含紧凑排版防 50,000 字符截断阻塞）；先写检查结果与 `next_check_at` 再发信，邮件失败不回滚采集；通过 `attach_scheduler(..., 15)` 接入 D-1 健康度，正常空检查返回 `idle`，上游 `ModuleError` 延期记为 `deferred`。
    - [app.py](../project/modules_src/starrail-codes/app.py)：基于 `plugin_web.plugin_app` 暴露 `/`、`/api/status`、`/api/check`、`/api/claim`、`/api/settings` 及 JSON 异常处理器。
  - **M3 深色前端**（[index.html](../project/modules_src/starrail-codes/templates/index.html)、[codes.css](../project/modules_src/starrail-codes/static/codes.css)、[codes.js](../project/modules_src/starrail-codes/static/codes.js)）：遵循 TaskDock M3 深色中性炭灰体系与 `日常 / 设置` 同页切换；提供摘要栏、有效码一键复制（`navigator.clipboard` + `textarea/setSelectionRange` 降级）、标记已领与折叠归档区/撤销、列表增量差异对比防焦点丢失、`AbortController` 超时保护与窄屏适配。
  - **双异构只读审查整改**：经 `group/gpt-6.0-astra` 与 `group/qwen` 独立只读审查，已修复 `Service.stop()` 重入 `UpdateReservation.guard` 导致更新提交停止失败的高危问题（H1，改为仅检查 `reservation.operations`）、超长邮件紧凑排版兜底（M2）、前端复制降级选区/轮询 DOM 重建/请求超时与空白标题/测试竞态等全部实锤问题。
  - **本地打包与回归全绿**：
    - 已打包至本地目录 [starrail-codes 1.0.0](../project/catalog/packages/starrail-codes/1.0.0.zip) 并更新 [catalog.json](../project/catalog/catalog.json)（SHA-256：`84cf77dfe2683e5fd7ec8d5ba10b1687452db24ce6b9241457caefc49d963900`），同步更新 [test_runtime.py](../tests/test_runtime.py) 目录插件集预期。
    - `scripts/run-regression.ps1`：`PASS | passed 412 | failed 0 | skipped 1 | 32.89s`（含新增 [test_starrail_codes.py](../tests/test_starrail_codes.py) 8 项单测与 `build_redeploy_candidate.py` 逐文件校验）。
    - Playwright 回归全绿：[ui_starrail_codes.cjs](../tests/ui/ui_starrail_codes.cjs)（6/6）、[ui_resilience.cjs](../tests/ui/ui_resilience.cjs)（8/8）、[ui_scheduler_health.cjs](../tests/ui/ui_scheduler_health.cjs)（3/3）、[ui_smoke.cjs](../tests/ui/ui_smoke.cjs)（18/18）。
  - **本地待统一发版项**：与已完成的本地总览模块网格对齐（`app.css` 方案 A 4 列等高布局）一并暂存本地，**未部署 NAS、未推送 GitHub**，待后续统一发版。

- **2026-12-12 已发布并部署 `2.8.0`（D-2 + D-1 整合发版）**：
  - 宿主框架升至 `2.8.0`（[module_runtime.py](../project/module_runtime.py)、[framework_releases.py](../project/framework_releases.py)、[README.md](../README.md)），生成全新部署包 [taskdock-redeploy-2.8.0.tar.gz](../artifacts/releases/taskdock-redeploy-2.8.0.tar.gz)（SHA-256：`b8aaae153c2eb6003d29928b50a16490a8bc1bbb01ba417994ccc887cde96820`）。
  - 本地发版前验证全绿：`scripts/run-regression.ps1` `PASS | passed 404 | failed 0 | skipped 1`，Playwright `ui_resilience.cjs`（8/8）、`ui_scheduler_health.cjs`（3/3）、`ui_smoke.cjs`（18/18）全绿。
  - **NAS 冷备与上线**：冷备旧生产卷至 `〈私有目录〉/data-pre-cutover-20261212.tar` 并保留旧镜像 `taskdock:2.7.1-log-ui-20261211` 与回退容器 `taskdock-rollback-log-ui-20261211`；新卷 15 个 SQLite 库通过 `quick_check`，断网隔离副本验证鉴权后 `GET /api/scheduler-health`（`200`、`no-store`，覆盖 `ai-checkin` / `genshin-redeem` / `miyoushe-sign`）与 `/api/modules` ETag `304`。切换后容器 `taskdock:2.8.0-20261212` 状态 `healthy`、重启 `0` 次、14 个启用插件就绪（`ai-summarizer` 保持停用），Windows 局域网 `/health` 返回 `ok=true, degraded=false`、未登录 `/api/scheduler-health` 返回 `401`，上线 3 分钟日志无新增异常、无 `DecodingError` 或 `gt=keepalive` 噪音回流。[部署与回退记录](deploy-2.8.0-20261212.md)
  - **GitHub 推送**：`artifacts/publish-repo` 已提交 `e6c094a` 并推送至 `main` 与标签 `framework-v2.8.0`（含框架 `2.8.0` 与 11 个非验证码稳定插件包），已 `ls-remote` 读回核对。

- **2026-12-12 已完成 D-1（自治调度健康度与故障可观测性，仅本地改造）**：
  - 后端改造 [module_runtime.py](../project/module_runtime.py) 与 [app.py](../project/app.py)：
    - 在 `attach_scheduler()` 生命周期内维护纯内存、零 SQLite 写入的调度健康快照（独立轻量锁 `_scheduler_health_lock` 与 `self.lock` 分段获取、`_scheduler_revision` 防快照竞态、健康记录对象身份作为实例隔离 token）。
    - 区分 `scheduler_state`（`idle` / `running` / `degraded` / `stopped`）与 `last_outcome`（`ok` / `deferred` / `error` / `None`），`ModuleError` 延期记 `deferred` 不递增 `consecutive_errors`，耗时基于 `time.monotonic()` 计算，`_safe_error_type` 仅导出安全异常类名；`Hub.change(..., "remove")` 与版本切换至非自治版本时清理记录；完整保留 `tests/test_schedule_handoff.py` 停机超时重试与 `track_call()`/`last_runs` 契约。
    - 新增只读端点 `GET /api/scheduler-health`（同级鉴权、`Cache-Control: no-store`），保持 `/api/modules` 响应结构与 ETag 缓存不变。
  - 前端改造 [index.html](../project/templates/index.html)、[app.js](../project/static/app.js) 与 [app.css](../project/static/app.css)：
    - 通过 `resilience.registerPartition({ id: "scheduler-health", critical: false, timeoutMs: 8000, baseIntervalMs: 5000, ... })` 挂载只读轮询并透传 `signal`/`timeoutMs`，局部降级条（`#overview-scheduler-status`、`#plugins-scheduler-status`）保留缓存且不污染顶栏全局健康态。
    - 总览卡片与插件列表实现三态拆分展示（启停状态 / 调度健康 / 最近业务 `last_runs`），被动插件不误报，支持 M3 深色中性炭灰体系与多断点窄屏自适应。
  - 经 `group/gpt-6.0-astra` 与 `group/qwen` 双异构只读审查，已修复版本切换至非自治版本残留旧记录、异常类名读取元类异常防护、前端未知调度态与 `last_run.at` 防御校验，以及多项单测确定性与 Playwright 覆盖盲区。
  - 本地验证全绿：`scripts/run-regression.ps1` 输出 `PASS | passed 404 | failed 0 | skipped 1`（含新增 [test_scheduler_health.py](../tests/test_scheduler_health.py) 6 项单测与更新后的 [test_ui_resilience.py](../tests/test_ui_resilience.py)）；Playwright [ui_resilience.cjs](../tests/ui/ui_resilience.cjs)（8/8）、[ui_scheduler_health.cjs](../tests/ui/ui_scheduler_health.cjs)（3/3）与 [ui_smoke.cjs](../tests/ui/ui_smoke.cjs)（18/18）全绿。**未连接 NAS、未构建生产镜像或发布 release**。

- **2026-12-12 已完成 D-2（管理页自恢复与局部故障隔离，仅本地改造）**：
  - 新增 [resilience.js](../project/static/resilience.js)（`BACKOFF_STEPS_MS`、`backoffDelay`、`createRequestSignal`、`createPartitionController`），重构 [app.js](../project/static/app.js)，并更新 [index.html](../project/templates/index.html) 与 [app.css](../project/static/app.css)。
  - 实现生命周期反转（先挂恢复控制器、`visibilitychange`、`online` 再首刷）、`core`/`timeline`/`about` 分区刷新与局部故障隔离、`5→10→20→40→60s` 指数退避、只读 GET 超时取消（`core` `8s`、`timeline`/`about` `10s`）、单飞与 `requestSeq`/`installationSeq` 乱序丢弃、写操作零自动重放，以及 Material 3 深色炭灰风格状态条（`#connection-banner`）与局部重试按钮（`.section-degraded`）。
  - 通过 `group/gpt-6.0-astra` 两轮只读审查并修复全部 6 项重要发现与 4 项建议（含 `loadSources` / `loadDependencies` 8s 超时与写后一致性、依赖未就绪写拦截、`installationSeq` 跨链路防乱序、批量更新状态未知暂停、`onSuccess` 后置提交、`onError`/`onStateChange` 异步隔离与 `moduleETag` 原子提交）。
  - 本地验证全绿：`scripts/run-regression.ps1` 输出 `PASS | passed 398 | failed 0 | skipped 1`（含新增 [test_ui_resilience.py](../tests/test_ui_resilience.py) / [test_resilience_unit.mjs](../tests/ui/test_resilience_unit.mjs) 9 项单测及候选包校验）；Playwright [ui_resilience.cjs](../tests/ui/ui_resilience.cjs)（8/8）与 [ui_smoke.cjs](../tests/ui/ui_smoke.cjs)（18/18）全绿。**未连接 NAS、未构建生产镜像或发布 release**。
  - **D-1 接入 `resilience.registerPartition` 前端注意点**：
    1. 直接通过 `resilience.registerPartition({ id, critical: false, timeoutMs: 8000, baseIntervalMs: 5000, run, onSuccess, onError })` 挂载健康度只读分区，严禁自建 `setInterval`。
    2. `run` 回调必须将控制器传入的 `signal` 和 `timeoutMs` 显式透传给 `api(..., undefined, "GET", { timeoutMs, signal })`。
    3. `registerPartition` 仅完成注册，不自动启动轮询；需经 `refreshAll`（已包含全部分区）或显式调用 `resilience.runPartition(id)` 触发首刷。
    4. 保持 `critical: false` 与局部降级容器模式（保留上次成功缓存 + 原地更新降级条），防止局部健康度端点抖动污染顶栏全局健康态，且不泄露后端原始堆栈或敏感配置。

- **2026-12-11 已上线表单与容器日志修复**。NAS 镜像 `taskdock:2.7.1-log-ui-20261211` 健康，重启 0 次。部署前、后各三分钟，AI 排期 `DecodingError` 和验证码保活 INFO 均从 6 次降为 0 次。15 项定向测试通过。[版本、验证与回退](deploy-log-ui-20261211.md)

- **2026-12-11 已上线深色主题与插件同步**。生产镜像 `taskdock:2.7.1-theme-20261211`，服务监控 `1.0.3` 已验证中文标题和单列布局。12 个插件已同步，启停状态保留。独立审查发现的三处对比度问题已修正并复验。`.venv` 定向测试 23 项和 32 个子测试通过，生产健康、Windows 局域网和新版 CSS 已读回。[发布与回退记录](deploy-theme-20261211.md)
- **2026-12-10 已交付 UI 精修**：宿主总览、常规设置和关于页，公共插件布局，三款独立插件视图和自动化工作台已更新。保留统计页方框按钮与 KPI 顺序。DeepSeek 完成只读差异审查。NAS 已上线 `2.7.1`，GitHub 已读回插件提交 `1021c6b`。
- **项目身份锁**：`projects/TaskDock`｜入口：`projects/TaskDock/PROJECT_STATUS.md`
- **原始要求清单**：
  - [x] R1：完成 `2.6.1` 的 Qwen 审查整改。
  - [x] R2：改完后集中做 Windows 回归并验证全新部署候选包。
  - [x] R3：在 Linux Docker 验收新实例和业务数据恢复。
  - [x] R4：通过验收后保存实际业务数据，再重部署 NAS。
  - [x] R5：向 GitHub 发布框架部署包和 13 个配套插件。
  - [x] R6：完成服务可用性与 TLS 证书监控的本地实施和候选包验证。
  - [x] R7：完成星铁和绝区零便笺的本地实施和候选包验证。
  - [x] R8：完成只读 MCP 的本地实施和回环验收。
  - [x] R9：完成 AI 摘要的本地实施和候选包验证。
  - [x] R10：由 DeepSeek 和 Qwen 独立审查 `2.7.0` 可选更新。
  - [x] R11：修复全部审查发现并重打本地候选包。
  - [x] R12：按「先修后审」修复 DeepSeek 复审的 #1/#3/#4/#5/#6（跳过 #2 并发逻辑），Qwen 只读复核后由 DeepSeek 补修一轮森空岛调度。
  - [x] R13：两跳核对 `TODO.md` 和本节，确认 `2.7.0` 本地收尾范围。
  - [x] R14：递增四个受影响插件的版本，同步测试及插件说明，重建插件目录。
  - [x] R15：重打 `2.7.0` 候选包并读回校验 15 个插件 ZIP、MCP 模块和两套 Dockerfile。
  - [x] R16：同步完成一次 Windows 全量回归，396 通过、0 失败、1 跳过。[日志](../build/2.7.0-validation/python-candidate-2026-12-08.log)
  - [x] R17：回填本地候选状态与根待办，归档回归日志。
  - [x] R18：完成 `2.6.1` 镜像及业务卷冷备份，在 Linux Docker 断网副本验证恢复。
  - [x] R19：切换 NAS `2.7.0` 并从 Windows 验收，保守配置生效。AI 排期告警在旧版已存在。
  - [x] R20：核对 GitHub 暂存白名单，推送 `13d6906` 和 `framework-v2.7.0`，已读回远端。
  - [x] R21：回填部署与回退记录和根待办。
  - [x] D-2：管理页自恢复与局部故障隔离（本地源码改造 + 398 项 Python 回归与 Playwright 8+18 组全绿）。
  - [x] D-1：自治调度健康度与故障可观测性（纯内存快照 + `/api/scheduler-health` + 三态拆分 UI + 404 项 Python 回归与 Playwright 8+3+18 组全绿）。
  - [x] R22：整合 D-2 + D-1 发版为 `2.8.0`，完成 NAS 冷备平滑上线、3 分钟无异常验收与 GitHub `main` / `framework-v2.8.0` 推送。
  - [x] R23：新建并本地验收星铁兑换码插件 `starrail-codes 1.0.0`（仅采集+持久去重+合并 SMTP 提醒+一键复制，412 项 Python 与 Playwright 全绿），待与方案 A 网格对齐统一发版。
  - [x] R24：完成 TaskDock 公网 HTTPS 双栈与受信任代理改造（`TASKDOCK_ALLOWED_HOSTS`、`Secure` Cookie 动态判定、`TASKDOCK_TRUSTED_PROXY_SCHEME`），全量回归 421 passed 并上线 NAS `taskdock:2.8.0-20261214-proxy-scheme`。
- **下一步动作**：待用户授权后将本地 `starrail-codes 1.0.0` 与方案 A 网格对齐统一发版部署至 NAS 并同步 GitHub；生产侧持续观察真实账号完整签到、兑换、SMTP 投递及 D-1 自治调度健康度面板运行情况。
- **授权边界**：本轮发布到 NAS，保留原插件启停状态。
- **关键定位与验证状态**：生产保持启用 14 个插件。冷备恢复、13 个 SQLite 库、Windows 局域网和新版 CSS 已验证。[冷备份与回退](deploy-log-ui-20261211.md#回退)

## 历史记录

- **`2.6.1` Qwen 审查整改。** 候选包逐文件校验插件源码。备份和恢复在暂存数据校验完成后原子发布。冷备份在私有副本恢复 SQLite 回滚日志。RSS `1.0.6` 保留同步进度并重试匹配超时的条目。候选包用途为全新部署。[Qwen 审查记录](../artifacts/reviews/TaskDock-2.6.0-qwen-review.jsonl)
- **切换前本地验收。** Windows Python 362 项，361 通过、1 跳过。候选归档验证了 13 个插件包的摘要与完整性，并从解包目录启动 4 个插件、恢复合成订阅。后续 Linux Docker 实卷复制、恢复及生产验收见[部署记录](deploy-2.6.1-20261207.md)。[Python 日志](../build/2.6.1-validation/python-regression.log) · [候选验收](../build/2.6.1-validation/candidate-verify.log)

### 2.6.0 本地基线

- **`2.6.0` 试点与本地集中验收。** RSS `1.0.5` 支持标题包含、排除和正则，以及 OPML 和网址列表导入导出。网页监控 `1.1.6` 支持忽略 CSS 区域、文本邮件筛选和 JSON 阈值。Windows Python 358 项，357 通过、1 跳过，含 Python AI 专项 7 项。Edge 主流程 18 组、插件 7 组、滚动 3 种宽度和回环 HTTPS 登录通过。[Python 日志](../build/2.6.0-validation/python-regression.log) · [Edge 主流程](../tests/output/2.6.0/smoke/result.json) · [插件流程](../tests/output/2.6.0/plugins/1235-result.json) · [HTTPS 登录](../tests/output/2.6.0/https/result.json)
- **重新部署候选。** 已核验归档中的 13 个插件摘要，从解包目录启动 4 个关键插件，并将合成订阅备份恢复至新卷后重新启动。Linux Docker 镜像、实际业务数据接续、生产 HTTPS、跨日任务和邮件待验收。[候选包](../build/2.6.0-validation/taskdock-redeploy-2.6.0-candidate.tar.gz) · [验收记录](../build/2.6.0-validation/candidate-verify.log)

### 2.5.0 本地基线

- **`2.5.0` 界面更新已实施。** 插件页面改用响应式 Grid，调整 14px 基础字号、深浅主题的表面层级和警告色。宿主页面改用原生 ES Modules，补齐移动导航收起和密码自动隐藏，登录资源使用框架版本。受影响的 Edge 用例已改为读取页面状态。

### 2.4.1 本地基线

- **`2.4.1` 审查整改。** OpenCode DeepSeek 与 Qwen 已完成静态审查。已修正 ZCode 目标 ID、CodeArts 确认中断、AI 数据恢复校验和协作停止，并更新工作台轮询、监控锁竞争及无 Node 环境的报错。用户要求全部改动完成后集中测试，本轮源码改动尚未运行测试或回归。[联合审查与验收清单](review/taskdock_2_4_1_integrated_review.md)
- **`2.4.1` 本地技术栈。** 修复调度停止顺序和原神每日扫描中断恢复，宿主页后台暂停轮询。AI 签到 `1.5.0` 使用 Python 实现六个平台适配、调度、备份与中断提示，当前 Dockerfile 移除 Node。五个插件页面接入公共 Web 工厂。业务备份可按插件导出并恢复至新卷。[维护与选型](maintenance-scripts.md#241-技术栈验收)
- **验收。** Windows Python 356 项，355 通过、1 项 POSIX 跳过，包含 Python AI 专项。Edge 主流程 18 组与插件流程 6 组通过。选型保留 Flask/Waitress、现有轮询与 pip，新增 AI 库采用 SQLite DELETE 模式。Windows 合成样本未覆盖 NAS 代理、卷类型与真实平台接口。[Python 日志](../build/2.4.1-validation/python-regression.log) · [Edge 主流程](../tests/output/2.4.1/smoke/result.json) · [负载记录](../build/2.4.1-validation/technology-baseline.log)
- **生产数据接续。** 本地已验证独立插件业务目录的选取和恢复。生产卷若仍有集中存放的历史数据，在导出前核对业务归属。正式离线包为 `2.3.0`。

### 2.3.5 本地基线
- **`2.3.5` 本地源码。** 工作台 `1.4.9`、米游社签到 `1.3.6`、原神兑换码 `1.1.8` 和邮件通知 `1.3.12` 完成旧调度接口清理。签到和兑换分别保存排期时区，工作台保留统一设置入口。框架要求工作台至少为 `1.4.9` 方可启动，移除了旧工作台与自治插件的组合判断。一次性迁移保留历史时区、签到抖动种子和兑换执行游标。[工作台说明](plugins/automation-workspace.md)
- **本地验收。** Windows 隔离副本 Python 347 项，346 通过、1 跳过。AI 28 项、Edge 18 组通过。12 个插件的合成冷卷通过 `2.3.0 → 2.3.5 → 2.3.0`、加密恢复和 SQLite 完整性检查。[Python 日志](../build/2.3.5-validation/python-regression.log) · [Edge 结果](../tests/output/2.3.5/smoke/result.json) · [升降级日志](../build/2.3.5-validation/decoupled-upgrade.log)
- **最终验收。** 本机无 Docker 运行环境，Linux 新实例与业务数据恢复、HTTPS、定时和邮件安排在最终候选版集中验收。现有正式离线包为 `2.3.0`。

### 2.3.4 本地基线

- **`2.3.4` 本地源码。** 工作台 `1.4.8` 移除旧版签到、兑换、邮件调用和排期计算回退。配套功能要求米游社账号 `1.1.3`、米游社签到 `1.3.5`、原神兑换码 `1.1.7`、AI 签到 `1.4.7` 和邮件通知 `1.3.11` 或更高版本。历史数据库读取入口保留。[工作台说明](plugins/automation-workspace.md)
- **本地验收。** Windows 隔离副本 Python 346 项，345 通过、1 跳过。AI 28 项和 Edge 17 组通过。使用 12 个插件和合成数据完成 `2.3.0 → 2.3.4 → 2.3.0`，核对排期、启用状态、SQLite 完整性和加密卷恢复。[Python 日志](../build/2.3.4-validation/python-regression.log) · [Edge 结果](../tests/output/2.3.4/smoke/result.json) · [升降级日志](../build/2.3.4-validation/workbench-upgrade.log)
- **待完成。** 将签到和兑换时区迁入各自插件，清理共享工作台能力、插件端旧导出及框架的旧调度组合规则。本机缺少 Docker 和 WSL 发行版，Linux 旧卷、生产 HTTPS 和定时任务仍待验收。正式离线包沿用 `2.3.0`，本轮未发布或切换 NAS。

### 2.3.3 本地基线

- **`2.3.3` 本地源码。** `code-discovery` 与 `code-redemption` 已退役，框架拒绝上传、安装和启用这两个插件。新版工作台 `1.4.7` 移除了旧兑换适配接口、旧调度器和旧邮件汇总接口。三个自治插件各自执行排期，工作台继续处理手动入口与邮件汇总。框架按插件声明选择更新守卫。历史包与迁移入口保留，用于从旧数据接续。
- **本地验收。** 隔离副本 Python 345 项，344 通过、1 跳过。Edge 管理流程 17 组通过。测试插件只构建在隔离目录，正式离线包基线为 `2.3.0`。部署 `2.3.3` 时，应在停机副本同时验证工作台、自治插件和邮件的配套版本。隔离 Docker 与 NAS 验收待补。[Edge 记录](../tests/output/2.3.3/smoke/result.json)

### 2.3.2 本地基线

- **`2.3.2` 本地源码。** 工作台 `1.4.6` 在保存时检查排期所属插件的运行状态，并为旧版邮件汇总读取同一日报日期的自治 AI 结果。米游社签到 `1.3.5` 将可被抖动推迟的每日签到排期限定在业务日 `23:59:30` 之前或该时刻。框架保留已启用、尚未恢复运行的插件在更新前的启用状态。
- **本地验收。** Windows 隔离副本 Python 349 项，348 通过、1 跳过。Edge 管理流程 17 组通过。新增回归覆盖四项兼容性修复。测试插件仅构建在隔离目录，正式离线包基线为 `2.3.0`。Docker、生产 HTTPS 和 NAS 验收待补。[Edge 记录](../tests/output/2.3.2/smoke/result.json)

### 2.3.1 本地基线

- **`2.3.1` 本地源码。** `backup_volume.py export --online` 在短时写入协调窗口内快照 SQLite 数据库并检查卷文件变化。工作台 `1.4.5`、邮件 `1.3.11`、游戏版本提醒 `1.0.7` 和原神活动 `1.0.11` 支持按事件筛选及 UTC+8 静默时间。[使用说明](offline-2.3.0.md#231-在线快照与通知策略)
- **本地验收。** 隔离副本的 Python 回归 345 项，344 通过、1 跳过。Edge 17 组通过，覆盖通知级别和跨午夜静默设置保存与读回。Windows 源码演练通过 `2.3.0 → 2.3.1 → 2.3.0`，核对 12 个插件与合成库，并恢复加密卷。并发写入、WAL、静默期延期及 SMTP 防重使用合成数据验证。[Edge 记录](../tests/output/2.3.1/smoke/result.json)
- **交付约定。** 离线升级包在大更新或集中升级时构建，本轮按源码交付。现有归档继续作为回退基线。Docker、生产 HTTPS 和 NAS 验收待补。

### 2.3.0 本地基线

- **`2.3.0` 界面和管理首批。** 单行固定顶栏，窄屏指标 2×2，导航抽屉支持减少动态效果。框架与嵌入页应用现有主题后再显示，重新登录可恢复原页面。插件管理新增健康状态、状态筛选与批量更新汇总。批量更新逐项沿用现有更新保护。
- **测试。** Windows Python 342 项，341 通过、1 跳过。Edge 冒烟 16 组，登录 8 组，滚动 3 种宽度通过。批量反馈使用合成成功、延期与失败回执。真实单插件切换、会话恢复与窄屏截图也已核验。Windows 冷副本完成 `2.2.1 → 2.3.0 → 2.2.1`，核对 11 个插件的版本、启用状态和合成库。[Edge 冒烟](../tests/output/2.3.0/smoke/result.json) · [登录](../tests/output/2.3.0/access/result.json)
- **轮询基线。** Windows 回环演示实例含 6 个插件，每个接口采 20 次。`modules` 完整响应约 73.8 KB，耗时中位数 13.52 ms，P95 为 31.92 ms。`installations`、`timeline`、`about` 分别为 31、403、13715 字节，P95 为 4.18、9.07、5.35 ms。`modules` 新增 ETag，未变化返回 `304` 且无响应体。服务端仍生成快照，CPU 优化待实测。
- **备份与恢复。** 停写卷可加密导出、校验和恢复到新目录。从最终归档导出并恢复的数据已启动隔离实例。专项测试覆盖 WAL 提交、合成凭据解密、错口令、截断包和快照期间改写。[离线说明](offline-2.3.0.md)
- **邮件与反代。** 工作台 `1.4.4` 和邮件通知 `1.3.10` 增加可选 HTML 日报，模拟 SMTP 验证了替代正文。Waitress `3.0.2` 中间件验证了显式代理 IP 与直接连接的地址判定。[配置说明](offline-2.3.0.md#反代与日报)
- **本地交付。** [离线包](../artifacts/releases/taskdock-upgrade-2.3.0.tar.gz) SHA-256 为 `b17d5a390899ed20335104771289a1587d4db3b9fe43a2a8ce805c627c5d6a2d`。待补运行中备份协调、通知策略与静默期、隔离 Docker、生产 HTTPS 和 NAS 验收。

### 2.2.1 本地基线

- **`2.2.1` 审查修复。** AI 签到 `1.4.7` 在备份通过完整性检查后发布，恢复含账号的旧库时要求原密钥。森空岛签到 `1.3.3` 优先恢复未处理角色，再处理失败重试。离线升级预检拒绝未恢复的在线更新和冲突的待执行手动更新。[离线说明](offline-2.2.0.md#221-修复包)
- **本地包。** Windows Python 全量 337 项，336 通过、1 跳过。AI 28 项通过，覆盖部分写入失败、截断备份及旧库缺密钥。Windows 冷副本完成 `2.2.0 → 2.2.1 → 2.2.0`，核对十个插件的版本、启用状态和合成数据。[离线包](../artifacts/releases/taskdock-upgrade-2.2.1.tar.gz) SHA-256 为 `6e766d6397c79a77e1e7f2993597daf71dd29ca7504de9d8de802a7c6eb94fbb`。

### 2.2.0 本地基线

- **2026-12-06，本地 `2.2.0` 调度升级。** 米游社签到、原神兑换和 AI 签到接管排期及更新保护，兼容工作台仍代管旧插件并汇总日报。框架阻止旧工作台与自治插件同时运行。首次冷切换后兑换轮询从当前时间起算，后续用插件数据库的间隔游标。AI 每轮最多推进八个账号，在开始下一个账号前检查 20 秒软预算，日界仍为北京时间。[升级与回退说明](offline-2.2.0.md)
- **迁移及恢复。** 工作台旧数据迁移区分导入、重复、冲突和缺表，冲突保留目标数据。历史采集和兑换 ZIP 继续留档。网页监控、RSS 共用 Web 保护和已校验地址连接逻辑。森空岛恢复未处理目标，已提交待核实项跳过自动重放。AI 备份恢复、新旧账号字段和活动时间缺失的处理纳入本轮。
- **本地验收。** Windows Python 全量 333 项，332 通过、1 项跳过，另补验旧登录凭据和缺结束时间的历史活动两项。AI 测试 26 项通过。Edge 主流程 14 组、试点插件 6 组通过。Windows 冷副本演练覆盖 `2.1.18 → 2.2.0 → 2.1.18`、十个插件的启用状态、排期和合成数据库。[主流程](../tests/output/2.2.0/smoke/result.json) · [试点流程](../tests/output/2.2.0/plugins/1235-result.json) · [冷副本脚本](../tests/check_offline_2_2_0.py)
- **交付与环境待验。** [离线包](../artifacts/releases/taskdock-upgrade-2.2.0.tar.gz) SHA-256 为 `d9955a87a766128c180055547e3d37f9a0e1ff254681a099e566444231b9f243`。待补隔离 Docker、Linux 旧卷、生产 HTTPS 与公告直连、生产定时与邮件。扫码和短信继续共用工作台登录锁，公共抓取的五秒预算从 DNS 解析完成后起算。仓库发布和 NAS 切换待授权。

### 2.1.18 本地基线

- **2026-12-06，`2.1.18` 本地实施与验收完成。** 新增默认不勾选的 30 天持久登录与「退出所有其他设备」。普通登录上限 12 小时，应用重启后失效。旧卷恢复时离线轮换 `session.key` 可使备份中的会话失效。[离线升级与回退说明](offline-2.1.18.md)
- **本地回归。** Windows Python 全量 327 项，326 通过、1 项跳过。Edge HTTP 8 组通过，HTTPS 使用回环临时证书验证 `Secure` 持久 Cookie。实际归档在 Windows 冷副本完成 `2.1.17 → 2.1.18 → 2.1.17`，工作台版本与启用状态、合成数据库、持久会话重启和恢复后失效通过。[HTTP](../tests/output/2.1.18/http/result.json) · [HTTPS](../tests/output/2.1.18/https/result.json) · [冷副本脚本](../tests/check_offline_2_1_18.py)
- **框架离线包已核验。** SHA-256 为 `aca14ed9dde4872104058db808137b2733a908de628b95ae285e1a798c3ec9b1`。待补隔离 Docker、生产 HTTPS 入口和公告直连验证。仓库及 NAS 未操作。[2.1.18 本地归档](../artifacts/releases/taskdock-upgrade-2.1.18.tar.gz)

### 2.1.17 本地基线

- **2026-12-06，本地 `2.1.17` 首批补丁已实施。** `module_runtime.py` 与脱敏交接快照的原始差异仅为仓库标识，相关插件清单与快照一致。改动覆盖管理鉴权、安装与插件源、邮件重试与日报脱敏、四个网络插件及 AI 迁移。持久登录与插件调度移交分别排在 `2.1.18` 和 `2.2`。[执行单及逐项结果](review/taskdock_2_1_17_execution.md#本轮验收)
- **本地回归。** Windows Python 325 项，324 通过、1 跳过。AI 编译及 24 项测试通过。Edge 登录 7 组、管理与邮件 14 组、滚动 3 种宽度通过。[本地验证命令](maintenance-scripts.md) · [Edge 登录记录](../tests/output/2.1.17/access/result.json) · [Edge 管理记录](../tests/output/2.1.17/smoke/result.json)
- **离线包与回退。** Windows 独立冷副本完成 `2.1.16 → 2.1.17 → 2.1.16`。核对八个升级插件和一个原版本依赖插件的版本及启用状态，九个合成业务库内容与原卷逐文件一致，相关应用 SQLite 库及多收件人配置通过检查。[离线说明](offline-2.1.17.md) · [归档](../artifacts/releases/taskdock-upgrade-2.1.17.tar.gz)。归档 SHA-256 为 `0988d2d98b6393fa29bc0d64bab37d8efff082adab1223866778e4c2ea499b2c`。
- **待验证与授权。** 本机无 Docker CLI 或可用 WSL 发行版。真实容器回环健康、桥接同网段访问及 Linux 冷卷回退待补。公告客户端的部署环境直连和代理依赖待核对。仓库发布及 NAS 切换未执行，真实账号和真实邮件未触发。

## 近期发布与审查记录

- **2026-12-06 2.1.16 三方审查已完成**。Gemini Neon、OpenCode DeepSeek 和 Qwen 报告已复核。源码依据和优先级判断见[联合审查记录](review/taskdock_2_1_16_integrated_review.md)。

- **2026-12-04 滚动条淡出调整已部署 NAS**。框架 `2.1.16` 在停止滚动 1.5 秒后开始 280 毫秒淡出。Edge 三种宽度的滚动测试通过。生产健康、重启 0 次，12 个插件状态及 13 个数据库核对通过。[部署与回退记录](deploy-ui-2.1.16-20261204.md)

- **2026-12-04 滚动条兼容修正已发布并部署 NAS**。浏览器深色扩展的 `scrollbar-color` 会覆盖 Chromium 的自定义滑块，框架 `2.1.15` 对受管理的滚动区恢复使用所定义的贴边滑块。「关于」页注入 Dark Reader 同类规则后的像素检查通过。Windows 313 项通过、1 项跳过，Edge 13 组界面流程通过。私有标签 `framework-v2.1.15` 已回读，生产健康、重启 0 次，12 个插件状态及 13 个数据库核对通过。[发布与回退记录](deploy-ui-2.1.15-20261204.md)

- **2026-12-04 滚动条样式修正，已审查、发布并部署 NAS**。框架 `2.1.14` 使用贴边的 7px 圆角滑块，隐藏轨道与上下箭头，保留 1.5 秒自动隐藏及拖动，并按框架版本刷新前端资源。Windows 313 项通过、1 项跳过，Edge 三种宽度、滚动条像素检查及 13 组界面流程通过。私有仓库标签 `framework-v2.1.14` 已回读。生产 12 个插件版本及启用状态保留，13 个数据库校验通过，容器健康、重启 0 次。[发布与回退记录](deploy-ui-2.1.14-20261204.md)

- **2026-12-04 工作台滚动与顶栏，已审查并部署 NAS**。顶栏常驻，正文去除多层滚动，细圆角滑块在停止滚动 1.5 秒后淡出。Windows 回归 313 项通过、1 项跳过，Edge 三种宽度与 13 组界面冒烟流程通过。生产 12 个插件状态保留，13 个数据库完整。[部署与回退记录](deploy-ui-2.1.13-20261204.md)

- **2026-12-04 插件排期职责拆分，已审查、部署并发布**。工作台 `1.4.0`、原神兑换码 `1.1.5`、米游社签到 `1.3.1`。两插件各自持有排期配置，工作台聚合页面和日志，并串行触发任务。Windows 全量回归 314 项（313 通过、1 跳过），NAS 隔离升级和回退通过。生产迁移设置、每日检查标记和签到抖动标识已核对，12 个插件及启用状态保留，13 个数据库和 20 个安装文件校验通过。私有插件源提交 `876e711` 已回读验证。见[发布与回退记录](plugin-schedules-release-20261204.md)。

- **2026-12-04 原神兑换码跨来源合并，已审查、发布并部署**。兑换插件 `1.1.4` 在自动检查和刷新历史时合并同码元数据，补齐有效期、标题、奖励和发布时间。私有插件源提交 `9b881ac`。全量测试 312 项通过、1 项跳过。NAS 隔离升级和回退通过，生产容器健康、重启 0 次，12 个插件的启用状态和配置保留，13 个数据库校验通过。见[发布与回退记录](genshin-redeem-1.1.4-release.md)。

- **2026-12-04 原神兑换码每日定时检查，已审查、发布并部署**：工作台 `1.3.8` 支持每日固定时间和间隔轮询。沿用工作台时区并显示下次计划，当天错过可补跑一次，重启后保留每日执行记录。私有插件源提交 `fdfcf1d`。全量测试 310 项通过、1 项跳过，Edge 保存回读和 18 组布局通过，NAS 隔离升级和回退演练通过。生产容器健康、重启 0 次，12 个插件的启用状态和配置保留，13 个数据库校验通过。见[发布与回退记录](daily-code-scan-1.3.8-release.md)。

- **2026-12-04 原神兑换间隔与冷却重试，已审查、发布并部署**：原神兑换码 `1.1.3` 按米游社账号间隔至少 60 秒提交，收到冷却后等待 60 秒优先重试同一码一次，其余码顺延。私有插件源提交 `12ea72f`。全量测试 310 项（309 通过、1 跳过），NAS 隔离升级和回退通过，生产 12 个插件的启用状态与配置保留，13 个 SQLite 数据库校验通过。容器健康，重启 0 次。见[发布与回退记录](genshin-redeem-1.1.3-release.md)。

- **2026-12-04 多收件人已双审、更新 NAS 并发布**：工作台 `1.3.7`、邮件通知 `1.3.8`、游戏版本提醒 `1.0.5`、原神活动通知 `1.0.8`；框架保持 `2.1.12`。Codex 和 DeepSeek 独立审查后修复表单时序、SMTP 明文回退、明确拒收保留重试等问题。Windows Python 305 项（304 通过、1 跳过）、Edge、模拟 SMTP、NAS 隔离升级回退通过；生产 12 插件、配置与数据保留，13 个 SQLite 数据库完整、33 个安装文件一致、容器健康、重启 0。私有源提交 `064d40b` 已独立回读。未主动发送真实邮件。见[双审、发布与回退](mail-recipients-release-20261204.md#当前任务)。

- **2026-12-03 Gemini 审查整改已部署并发布**：框架 `2.1.12`、工作台 `1.3.4`、AI 签到 `1.4.3`、网页监控 `1.1.3`；私有仓库提交 `673581b` 已回读校验。Windows Python 297 项（跳过 1 项 POSIX 专属测试）、Node 22 项、浏览器 13 组通过；NAS 隔离升级及回退演练覆盖 Linux 权限。生产 12 个插件、配置与数据保留，13 个数据库完整，容器健康、重启 0，旧卷保留。未主动触发真实业务。详见[整改与验收](review-fixes-2.1.12.md#当前任务)与[部署回退记录](deploy-2.1.12-20261203.md)。

- **2026-12-03 框架 2.1.11 已更新 NAS 并发布四个插件**：工作台 `1.3.3`、AI 签到 `1.4.2`、游戏版本提醒 `1.0.3`、邮件 `1.3.4`；私有仓库提交 `d178649`。Windows Python 286 项、AI 22 项及 Edge 回归通过；NAS Linux 隔离容器完成升级和回退演练。生产原 12 个插件、启用状态、配置和数据保留，13 个数据库完整，容器 healthy、重启 0；旧镜像、旧配置和原卷保留，真实业务未主动触发。另备脱敏源码供用户交给 Gemini，未上传。[部署、回退及副本说明](deploy-2.1.11-20261203.md#当前任务) · [审查修复记录](full-review-2.1.11-20261202.md#修复与验收)。

- **游戏版本提醒分平台及可编辑提前时间**：已包含在框架 `2.1.11` 和游戏提醒 `1.0.3`。米游社六款、森空岛两款分别展示，兼容旧链接；订阅独立，提前 `1～168` 小时（默认 `48` 小时）及邮件开关共用，升级保留订阅和历史。功能验收使用合成公告，生产实际订阅通知未主动触发。[配置与兼容性](plugins/game-updates.md)。

- **2026-12-02 框架 2.1.10 已审查、更新及发布八个配套插件**：覆盖首次设密、请求限制、插件安装与回退、依赖安全、兑换防重和任务保护。Windows 273 项、隔离 Linux 273 项（另跳过 1 项 Windows 专属）、AI 18 项，无头 Edge 25 组流程通过；旧卷隔离恢复通过。生产先更新框架和六个已安装插件，12 个插件及原状态、配置与数据保留；13 个数据库完整，容器 healthy、重启 0、LAN 健康与未登录 401 正常。之后推送 `2a281c7`，62 个包远端摘要一致，54 个历史包和记录未改。首次自回连失败已通过不重启的独立续验处理。验证码包不分发，真实业务未主动触发。见[审查记录](audit-20261202.md)和[部署及回退](deploy-2.1.10-20261202.md#当前任务)。

- **2026-12-02 游戏版本提醒已审查、部署及发布**：框架 2.1.9、新插件 1.0.0，覆盖已有八款游戏，更新前 48 小时提醒，设置中按游戏独立开关及可选邮件。Windows/Linux 各 218 项、六组新增及 13 组原 UI 流程通过；八款官方源只读核验完成，崩坏学园2当前无匹配公告。NAS 原 11 插件、配置和业务数据保留，新订阅与邮件关闭；数据库及九个安装文件核验通过，healthy、重启 0、客户端健康及未登录 401 正常。提交 `3880678`，远端 54 包哈希一致、53 历史条目不变。真实提醒与邮件未主动触发；完整备份、部署修正及验收边界见[当前交接](game-updates-20261202.md#当前任务)。

- **2026-12-02 2.1.8 已审查、更新及发布**：框架和六个已有插件已升级，原 11 插件集合、开关、配置、端口和数据卷保留；便笺/RSS 各 1.0.1 仅发布供按需安装。Windows/Linux 各 196 项、AI 7 项与 TypeScript 通过；完整备份、启动前业务目录比较、启动后数据库/配置/46 个安装文件及内外健康通过，容器 healthy、重启 0、启动错误 0。仓库提交 `9c4fbd6`，53 包远端摘要一致、45 历史条目不变。未主动触发真实业务；恢复与剩余验收见[部署记录](deploy-2.1.8-20261201.md#当前任务)。

### 本轮历史节点

以下“未发布/未部署”均是独立阶段当时的边界，已被上方 2026-12-02 最终结果取代；不表示当前仍未上线。

- **2026-12-01 五项 P2 已修复，本地验收通过，未发布**：旧会话改密撤销、长依赖准备移出全局启停锁、失败自动更新持久化退避、目录扩容至 5000 条/4 MB、网页监控空闲维护窗口全部完成。仍纳入未发布框架 2.1.8，网页监控 1.1.2；Windows Python 195 项、AI 7 项/编译、登录改密 7 组和管理 UI 13 组通过，83 包哈希与 15 当前源码包一致。原五项“待修复”状态由此取代；未发布、未操作 NAS 或生产凭据，本轮临时服务已停。后续与证据见[修复记录](framework-fixes-20261201.md#当前任务)。

- **2026-12-01 登录页优化完成，未发布**：正式登录、首次设密与未初始化页面统一 A 版主题，增加品牌图标、紧凑面板、密码可见切换、局部错误及提交状态，不改认证规则。Windows 186 项回归、Edge 六组流程与八组深浅色响应式布局通过；未操作 NAS，此前五项 P2 仍待修复。预览及证据见[登录页记录](login-ui-20261201.md#当前任务)。

- **2026-12-01 全项目与框架审查完成，未修复/发布**：本地框架 2.1.8 确认五项 P2：改密不撤销旧会话、安装准备持全局启停锁、失败更新缺少退避、目录 120 条历史版本上限、短间隔监控可能持续延迟更新。Windows 186 项 Python、AI 7 项及 TypeScript 编译通过，五项均完成隔离复现或边界验证。仅更新审查记录，不改代码/包，不操作 NAS；建议先修复再发布，详见[审查报告](framework-review-20261201.md#当前任务)。

- **2026-12-01 Astra 修复版本已合并并通过本地验收，未发布**：暂停功能扩展，将 `../TaskDock_NEW` 的框架及插件修复合入 `TaskDock`，保留已有 1235 功能。框架 2.1.8、工作台/森空岛 1.3.1、邮件 1.3.3、活动 1.0.4、网页 1.1.1、便笺/RSS 1.0.1。Windows Python 186 项、AI 7 项/编译、28 组 UI 流程通过；历史 75 条目录不变，82 包哈希及当前 15 模块包源码一致。原副本保留、临时服务已停，未发布、未更新 NAS。后续以本目录为主，范围与验收边界见[合并记录](astra-merge-20261201.md#当前任务)。

- **2026-12-01 1235 功能升级，本地验收通过，未发布**：用户纠正 Astra 的 bug 修复早于本次升级且不在本机，撤销此前误判的暂停交接。任务时间线、原神实时便笺、网页文字对照、RSS/Atom 关键词订阅已实现及打包。框架 2.1.8；Windows Python 161 项、AI 7 项和 TypeScript 编译、6 组 UI 流程及 18 组深浅色布局通过。未做 Linux/Docker 或真实账号邮件验收，无 NAS 或生产凭据操作；发布部署待明确授权。详见 [本轮记录](upgrade-1235-20261201.md#当前任务)。

- **2026-12-01 原神活动通知 1.0.3 已审查、部署及发布**：仅更新该插件，框架保持 2.1.7。展示版本期间、跨版本及永久开放时间，旧缓存正文无需重拉；不推算版本日期或触发对应的定时提醒。开关改为「发送提醒邮件」，发送逻辑不变。Windows/Linux 各 149 项、无头 Edge 9 组通过；NAS 健康，原 11 个插件、启用状态、业务数据保留。远端 main `47b63ac`，45 个包回读哈希一致，44 条历史目录不变。备份、验证范围和回退见 [部署记录](upgrade-events-1.0.3.md#当前任务)。

- **2026-12-01 原神活动通知 1.0.1 已审查、部署及发布**：按“审查后更新并发布”授权，仅更新该插件，框架仍为 2.1.7。自动检查改为北京时间 09:00、18:00；旧客户端空公告改为本地官方正文及官网新闻入口，保留米游社原帖。Windows/Linux 各 147 项、无头 Edge 8 组及深浅色三尺寸通过。NAS 11 个插件及原启用状态保留，业务文件与备份一致、SQLite 完整、9 个安装文件逐字节一致，容器健康且重启 0，客户端登录保护正常。私有插件仓库 main `e919f30`，44 包回读哈希一致、43 条历史记录不变。未主动触发生产同步或邮件。备份及后续验收见[部署记录](upgrade-events-1.0.1.md#当前任务)。

- **2026-11-30 签到失败自动重试已审查、发布和部署**：最新纠正“只是延迟6小时晚于22:30的需要统一到22:00跑”，取代18:00分界；按实际失败时间+6小时，晚于当日22:30才改为22:00，再加稳定抖动。22:00起失败等次日，每日最多自动重试一次；仅覆盖米游社、森空岛、AI签到。只补明确安全的失败目标，凭据失效/人工验证/提交结果不明不重放。Windows/Linux各145项、AI7项和既有页面验收通过。六包发布提交`23f091d`，43远端包哈希一致、37历史条目不变。NAS框架仍2.1.7，六插件及40个代码文件一致；11插件集合/原开关/配置保留，完整备份、业务目录比较、SQLite完整性、内外健康及未登录401通过，容器healthy重启0。未主动触发真实签到或SMTP；备份和恢复见 [本轮交接](sign-retry-20261130.md)。

- **2026-11-30 米游社页面拆分已审查、发布及部署**：用户随后授权“审查后更新和发布”，取代仅本地边界。框架2.1.7、工作台1.2.6上线账号、签到、兑换独立页面与设置，补充概况和绑定角色，不迁移业务数据。Windows/Linux各134项、新页面5组/导航4组/原框架13组UI及18组布局通过。发布提交 `efe603a`，远端37包哈希和36历史条目核对通过；NAS11插件及原开关/配置保留，完整备份、业务目录比较和SQLite完整性通过，健康正常、未登录401，页面文件哈希一致。未主动触发真实签到、兑换或SMTP测试。备份、回退及验收边界见[当前交接](miyoushe-pages-20261130.md#当前任务)。
- **2.1.6 统一升级已完成**：签到抖动、统一日报、平台菜单已审查、发布并部署。工作台 1.2.4、米游社签到/AI 1.2.0、森空岛签到 1.1.2、邮件 1.3.2。Windows/Linux 各133项、原有26组和新增4组UI通过；发布提交 `6d6f5bb`，远端36包哈希回读一致、31条历史条目未变。NAS 11插件及启用标记保留，容器 healthy，客户端健康正常。完整备份、镜像及验收边界见[统一记录](upgrade-2.1.6.md)。下列历史独立验收中的待发布状态及中间版本已被本条取代。
- **独立待验事项**：网页监控的 NAS DNS、真实账号签到及邮件不随上述本地测试而视为通过。分别见[新模块记录](upgrade-new-modules-20261129.md)和[活动模块记录](upgrade-events-1.0.0.md)。

## 历史阶段记录

以下为按阶段保留的历史证据；前三项的本地完成状态已由上述 2.1.6 发布部署结果取代，不能据此判断当前未上线。

- **平台菜单归组已发布部署（2026-11-29）**：框架 2.1.6 将现有平台页面集中到米游社、森空岛折叠菜单。保持主题、路由和生命周期，旧插件兼容映射，新插件可用 `navigation` 声明。米游社共用页仍为「账号、签到与兑换」，不伪造后台模块独立页面；不改插件包与存储。独立验收时 Windows 131 项、原有 26 组及新增 4 组 UI、深浅色 1440/760/390px 通过；最终统一升级 Windows/Linux 各133项通过。见[验收记录](platform-navigation-20261129.md)。

- **统一签到邮件已发布部署（2026-11-29）**：米游社、森空岛、AI 首次参与的签到结束后汇总发送；明确跳过/未运行的模块不阻塞，主邮件之后补运行的模块单独发信。顺序为总结、米游社、森空岛、其他游戏、AI、其他功能，全部采用账号/游戏分段简洁文本。框架提供可选能力命名空间发现，业务报告由各插件拥有，邮件持有加密快照与持久化去重。修复手动在途/排队等待、旧日报成员迁移、旧森空岛单发防重复、开关文案及SMTP提交TLS中断重试风险，最终邮件1.3.2。独立阶段127项、26组UI通过，最终结果见顶部统一记录。未主动触发真实签到或SMTP投递。实现与历史证据见[本轮记录](unified-sign-mail-20261129.md)。
- **签到前后抖动已发布部署**：用户要求“米游社签到的随机延时也改为ai工具那样的随机抖动,森空岛签到也加上同样的功能”。工作台原 1.2.3、森空岛原 1.0.1 的改动已分别包含在最终 1.2.4、1.1.2；不再单独发布两个中间版本。默认 30、范围 0–120、0 关闭，每日固定且重启保持，保留整批调度与手动立即执行。独立阶段115项及后续127项、26组UI再次覆盖排期与设置，最终随2.1.6统一验收。范围及旧配置/回退兼容见[抖动记录](sign-jitter-20261129.md)。
- **插件包分目录已发布及部署**：路径统一为 `packages/<id>/<version>.zip`；本地 47 个包、随附目录 6 个包及仓库 31 个包按插件归档，均保留历史。框架 2.1.4 优先新路径，仅文件不存在时回退旧路径；同步构建、发布、维护、上传夹具及文档。Windows/Linux 各 109 项、13 组 UI 和 24 组布局检查通过。先升级 NAS 再发布提交 `f0d0a4b8204c3375d9dc3a7dfed7dbfbc4b695ed`，远端 31 个包 SHA-256 和目录原始字节回读通过。11 插件状态及数据库完整性通过，临时服务已停止。受保护快照的只读验证改用 root 工具完成，不放宽备份权限。未用生产凭据额外下载或触发业务任务，详见[升级记录](upgrade-2.1.4.md)。
- **森空岛 Token 教程已审查、发布及部署**：账号 `1.0.2` 在导入区新增默认折叠教程，官方链接、`data.content` 复制范围、排错及安全提醒同步到插件说明。包内仅清单、模板和 CSS 改动，无协议或存储变化，未发现阻塞发布问题；未读取真实 Token 或使用用户登录态。Windows/Linux 各 103 项回归、12 组 UI 及展开教程后的 18 组布局检查通过。发布提交 `b39ab1231b91212d6c31f260db9b32d639721a81`，远端包与本地哈希一致，30 条历史元数据不变。NAS 完整备份后只升级账号插件，11 个启用标记、其余十插件与已有业务文件不变；线上模板/CSS 哈希、数据库、内部和客户端健康及未登录 401 校验通过，临时预览已停止。恢复与限制见[升级记录](upgrade-skland-account-1.0.2.md)。首次安装脚本仍为历史流程，不可用于重复安装已有模块。
- **本批审查、发布与部署已完成**：修复账号页面空白备注覆盖旧值，发布提交 `8dd3565`，三个远端 ZIP 哈希一致、27 条历史元数据未变。NAS 停机整卷备份后离线新增三个插件，原镜像与原卷不变，已有业务文件逐文件核对一致。
- **验收边界与下一步**：Windows/Linux 各 103 项回归、本地 12 组 UI 和 18 组布局、安装重启检查通过。NAS 新模块默认无账号/监控、自动签到和邮件关闭，数据库完整性及登录保护通过。DNS 上游为公开域名返回两个保留地址（均已隐去），按规则拒绝，需确认真实解析方案再验证站点；真实账号授权、双游戏签到与邮件仍待本人配置。[本轮发布与待办](upgrade-new-modules-20261129.md)
- **已部署活动模块的后续观察**：11 月 28 日 NAS 首次同步已保存 31 条活动。接下来观察后续定时同步和提醒，真实活动邮件待用户开启后验收。[活动模块部署与验证记录](upgrade-events-1.0.0.md)

## 项目目标

TaskDock 是一个可用 Docker 自托管的通用插件框架。框架负责统一导航、主题、设置、插件管理、依赖启停、更新策略和兼容性检查。首次部署从镜像随附包自动安装控制台，其他业务按需安装。控制台仍为独立插件，手动卸载不自动装回。账号、任务时间、兑换码来源、SMTP 和 GitHub 凭据通过相应 UI 配置。

维护者统一管理插件。Docker 部署默认仅通过宿主机回环地址开放。插件与框架共享进程和文件权限，安装来源为项目自带目录和维护者的私有 GitHub 更新仓库。

## UI 设计方案

已确认采用 `docs/ui-comparison.html` 中的 **A 版：Linear 风格紧凑工作台**，B 版仅作历史对照，不是正式页面的可切换主题。目标是适合反复操作的管理台，不使用营销式大标题和大面积装饰留白。

- **布局**：桌面侧栏 216px，主区自适应铺开；顶部只有简短路径和页面标题，不再展示 `TASKDOCK / WORKSPACE`。移动端导航换行，管理入口不藏在不可见区域。
- **字体与密度**：沿用 Segoe UI / Microsoft YaHei / 系统字体；正文 13px，列表次级文字 11–12px，页面标题 24px；不使用负字距或随屏幕宽度缩放字号。
- **配色**：浅色白底、中性浅灰侧栏；深色炭灰底；蓝色仅用于选中、主操作与焦点，绿色表示正常状态，红色用于失败。主题保留浅色、深色、跟随系统。
- **控件**：细边框、6px 常用控件圆角，本地 Lucide 图标；纯图标操作带名称和悬停提示。设置页采用页签、分隔行及原生表单，不将整页套进卡片。
- **插件页**：「已安装」采用插件、版本、状态、更新来源、操作五列；窄屏重排。支持搜索和可更新筛选；策略、来源、环境修复、卸载在详情弹窗；「模块目录」单独页签合并同插件历史版本。上传入口接收 ZIP，校验后确认安装，复用安装进度和日志。
- **业务插件**：继续通过 `static/ui.css`、`static/plugin-ui.css` 和 `static/plugin-ui.js` 统一配色、字号和控件；不要求已有插件为这次换肤重新打包。自绘复杂业务结构仍需插件遵循 UI 接入规范。
- **反馈与防误操作**：「检查更新」只放在设置常规；长操作显示进行中通知，完成/失败在右下角报告，弹窗内同时显示状态；忙碌时点击其他入口给出说明；插件源取消、Esc、删除及未保存修改均有对应处理。

本轮验收使用 `scripts/dev_server.py --demo` 的临时数据，通过 Playwright 的 `tests/ui/ui_smoke.cjs` 测试真实页面与 API。脚本只允许回环地址，不能用来测试生产 NAS。Node 运行环境需提供 `playwright`（可通过 `TASKDOCK_PLAYWRIGHT` 指向已有安装），并安装 Edge；`TASKDOCK_UI_TEST_URL` 可指定隔离服务端口。截图和结果保存在 `tests/output/`。测试区分真实上传/版本安装/源设置/启停与用于覆盖提示分支的模拟更新成功、失败响应。

本轮实测：Windows / Python 3.12 的 59 项后端测试通过；无头 Edge 的 13 组页面流程通过，覆盖上传损坏包/取消/安装、本地版本切换与日志、源新增/编辑/持久化/删除、取消与未保存确认、依赖镜像设置及恢复默认、插件启停与邮件入口同步、策略保存失败恢复、更新成功/失败反馈、主题持久化与业务页继承。版本切换验收先停止兑换插件和工作台，检查实际安装版本及非延迟结果后再恢复，避免将延迟更新误判为完成。此前备注保存、刷新持久化、取消确认及 1440/760/390px 检查通过；本轮统计页 24 组主题/尺寸检查通过，新增运行记录与签到明细的结果最右侧检查。1440、1024、760、390px 主页面无横向溢出，已核对浅深色截图，未出现浏览器脚本或 CSP 错误。生产 NAS、真实管理员登录/密码修改及带凭据远程下载未在本轮浏览器测试中执行；原有登录/改密行为由后端回归覆盖。

**范围说明**：Python/pip 和 npm 镜像源已接入正式插件安装器，支持常见国内镜像、自定义 HTTPS、连接检查、失败回退和恢复默认。仅影响后续依赖安装，不更改既有环境、模型地址或 Docker 系统包源。NAS `2.1.3` 已部署并通过数据保留、完整性及健康复核；正式管理登录后的真实账号操作、带凭据远程下载不在本轮验收范围。

## 接手时从哪里开始

### 2026-11-28 原神活动通知

- 新增 `genshin-events 1.0.0`，自行拥有采集、SQLite、排期及统一风格页面，依靠框架已有的插件页面导航自动显示/隐藏菜单；不依赖工作台或账号，不读取其他插件的数据。
- 官方公告和米游社活动分别保存同步基线、成功时间、错误、退避及下次检查。额外公告分类也参与筛选，覆盖当前千星奇域活动。网页详情 403 时降级，不借账号或 Cookie 绕过。
- 首次同步不推送已有活动，后续按 ID/提醒类型持久化去重；默认游戏内活动及网页活动、30 分钟检查、截止前 24 小时、仅站内通知。时间从正文明确区间解析，不推断相对日期，日期验证过期暂停提醒。
- 邮件 `1.2.0` 新增 `notification.mail.v1`，不暴露 SMTP；活动页独立开关，不借用签到日报开关。发送结果不明确时停在“待核实”，手动确认才可重试。队列发送前复核活动日期，避免时间变更和已过期开始提醒。
- 审查修复控制字符与旧邮件队列补发问题，设置保存与同步/发信互斥。76 项后端测试（含 17 项新模块覆盖）、新增 7 组及原有 13 组浏览器流程全部通过；目录重复构建通过，两个包与源码逐文件及 SHA-256 一致。新页面深浅色 × 1440/760/390px 六组无横向溢出，已检查截图；真实源只读取得 12 条公告活动（8 条明确时间）、20 条米游社官方活动（2 条网页活动），部分米游社详情 403 已验证降级。未使用生产数据或 SMTP，真实投递和长期稳定性尚待部署后验收。
- 构建产物为 `catalog/packages/genshin-events-1.0.0.zip`（18,106 字节）和 `mail-delivery-1.2.0.zip`（4,813 字节）；哈希见插件说明。模拟预览使用 `scripts/dev_server.py --demo --demo-events --port 8786`，即使在页面启停插件，也不会把活动采集切到真实网络。
- 已按用户授权完成审查、仓库发布和 NAS 安装，未重建框架镜像。八插件健康正常，两个源基线成功，活动邮件仍关闭；备份及恢复路径见 [升级记录](upgrade-events-1.0.0.md)。

### 2026-11-28 记录与日报精简

- 本地框架 `2.1.3`：运行记录拆成时间、插件名与操作、最右侧结果列，已知插件优先展示中文名称，结果保持不拆行。
- 工作台 `1.2.2`、签到 `1.1.1`：明细使用「时间 - 账号备注或名称 - 游戏名」，状态固定最右；成功/已完成隐藏重复详情，其他状态保留原因。时间随工作台时区显示；旧记录显示「时间未知」，未执行显示「待执行」。
- 签到持有新增的 `check_result_time` 表，原六列 `check_result` 与 `miyoushe.report.v1` 合约不变。结构化 `report_items(day)` 同时通过 `miyoushe.report.v2` 提供，工作台不拥有业务存储。
- 邮件 `1.1.1` 优先使用 v2 报告，兼容 v1，按账号、游戏分段，去除区服和角色 UID。接口未采集的连续签到天数、游戏奖励和米游币余额不伪造展示。
- 三个新版插件已发布，提交 `0ce27abdb0e2ec9de2a887c48cca5a9095c086ad`，中文说明「精简签到记录与日报展示」。框架及插件已部署 NAS，业务数据在离线切换前后逐文件一致，七个插件均保留并启用。现场已安装验证码插件，本轮不改其版本或环境。详见 [2.1.3 升级与恢复记录](upgrade-2.1.3.md)。

### 2026-11-28 模块职责拆分

- 已定位并修复：米游社账号凭据、角色和备注原属工作台；AI 借用工作台 `credit/`；签到、兑换与邮件直接写工作台业务表。
- 框架目标 `2.1.2`，工作台 `1.2.1`，账号/AI/签到/兑换/邮件 `1.1.0`。新 schema 与业务方法在各模块 `storage.py`，账号协议在账号模块 `miyoushe.py`；工作台旧协议与导出仅为兼容保留，新插件不得使用其目录或数据库。低于 `1.1.0` 的旧业务插件暂停接线并提示升级，避免混用存储及聚合页面报错。
- 工作台只持有 UI、排期、任务锁和聚合日志。业务模块不再强制依赖工作台；签到、兑换只声明账号依赖，邮件通过可选报告接口协作。停止工作台会停止其定时触发，不影响业务模块启动和数据读取。
- `plugin_storage.py` 仅提供通用 SQLite/加密/迁移原语；可选能力回调已纳入在途调用等待及过期引用保护。
- 新增真实旧版数据迁移、独立启动、加密、备注重登/删除、邮件去重与失败迁移重试覆盖。Windows 和 Linux 容器均通过 56 项后端回归；本地通过 13 组浏览器流程、备注交互和 24 组统计页主题/尺寸检查，目录重复构建通过。NAS 已配套升级六个已安装插件并校验迁移，未新增验证码插件。
- 已备份整个数据卷；首次迁移只读复制旧业务行，AI 成套复制并原子切换，旧数据保留。回退必须同步恢复整卷备份及旧镜像，不能只回退代码。部署结果与回退路径见 [2.1.2 升级记录](upgrade-2.1.2.md)。六个配套插件已于 2026-11-28 发布到 GitHub，提交 `4f07f04bf2c5bf2c93437294828222463bd54d5e`。

- 当前源码目录为 `projects/TaskDock/project/`。这份本地副本没有 `.git`。修改前确认会话的当前目录，检查实际文件与已有改动。历史升级包保存在同级的 `artifacts/releases/`。
- [README](../README.md) 是部署和操作入口。[插件编写规范](PLUGIN_DEVELOPMENT.md) 记录清单格式、接口、最小示例和升级流程。[现有插件记录](plugins/) 按插件 ID 查功能、依赖、参数与返回值。
- [私有模块仓库的本地副本](../artifacts/publish-repo/README.md) 用于分发。框架、业务源码和 Docker 构建文件在本地项目维护。
- UI 风格参考本机 `TeyvatGuide`，AI 自动签到迁入自 `credit-dock`。现有功能修改从 TaskDock 源码入手，这两个项目可用于追查原始行为。

## 已实现的功能

| 范围 | 当前进度 |
| --- | --- |
| 框架与插件页 | 展示本地、GitHub 和本机缓存版本，支持安装、启停、卸载和离线回退。本地目录损坏时保留框架并显示原因。校验包的 SHA-256、解包路径和依赖版本。启用的插件可在服务重启时恢复。 |
| [自动化工作台](plugins/automation-workspace.md) | 工作台、定时编排、账号状态、任务结果、统计、日志与已采集码。社区验证补齐官方二次挑战流程，游戏验证发送标准三个请求头。 |
| [米游社账号](plugins/miyoushe-account.md) | 扫码、短信、人机验证由用户操作、Cookie 导入和绑定角色读取。 |
| [米游社验证码](plugins/miyoushe-captcha.md) | 按插件卡片启停本地验证码识别子进程，提供极验九宫格与图标点选，支持内部令牌、超时、熔断、健康检查和脱敏统计。停用、卸载或识别失败时，签到插件保留人工处理回退及失败原因。 |
| [米游社签到](plugins/miyoushe-sign.md) | 社区打卡、绑定角色签到、手动与定时触发、逐目标状态与失败原因。自动使用 `miyoushe.sign-verification.v1`，失败或插件停用时回退并记录原因。 |
| [原神兑换码](plugins/genshin-redeem.md) | 通过米游社官方源采集并保存原神国服码，可启用 GitHub 补充源。登录后自动或手动兑换。按角色记录结果，供邮件插件单独发信。旧记录沿用原工作台数据。 |
| [原神活动通知](plugins/genshin-events.md) | 已发布并部署 NAS；独立采集官方活动、分类订阅、开始/截止提醒、持久化去重及可选邮件；不依赖账号或工作台。 |
| [森空岛账号](plugins/skland-account.md) | 已发布部署 1.0.2：自有加密存储、Token 导入与获取教程、备注、双游戏角色及认证恢复；真实账号待验收。 |
| [森空岛签到](plugins/skland-sign.md) | 已发布部署 1.1.2：仅依赖账号模块，手动与 UTC+8 定时签到、稳定前后抖动和持久化去重，可选纳入统一日报；首次安装默认自动和邮件关闭。 |
| [网页变化监控](plugins/webpage-monitor.md) | 已发布部署 1.0.0：公网全文/CSS 子集/JSON、基线、变化、退避及可选邮件；NAS 真实抓取因保留 DNS 地址被拦截。 |
| [AI 工具签到](plugins/ai-checkin.md) | 已迁入 Qoder、ZCode、MiniMax、Trae、WorkBuddy、CodeArts 适配。账号、授权、额度与签到按平台和档位开放。当前 Qoder 档位提供额度查询。 |
| [邮件通知](plugins/mail-delivery.md) | 已发布部署 1.3.2：统一汇总米游社、森空岛、AI 等签到报告；跳过不阻塞，补运行单发。新码与兑换等通知仍独立发送。持久化快照、去重及安全重试；投递结果不明确时待核实，不自动重发。 |

## 源码导航

| 修改任务 | 入口 |
| --- | --- |
| 插件页、管理 API、挂载 | [app.py](../project/app.py)，[templates/index.html](../project/templates/index.html)，[static/app.js](../project/static/app.js) |
| 首次安装、来源、设置、兼容性与更新 | [dock_manager.py](../project/dock_manager.py)，新增回归在 [test_manager.py](../tests/test_manager.py) |
| 清单、包校验、生命周期、依赖和可选能力 | [module_runtime.py](../project/module_runtime.py) 的 `Hub`、`Addon`、`Context` |
| 工作台页面与业务设置 | [工作台 app.py](../project/modules_src/automation-workspace/app.py)，同目录的 `templates/` 和 `static/` |
| 定时编排、日志与业务数据 | 工作台 [tasks.py](../project/modules_src/automation-workspace/tasks.py) 管理协调与日志；业务数据在各模块 `storage.py`，新米游社协议在账号模块 `miyoushe.py`。 |
| 查找签到、采集、兑换、邮件的入口 | 对应 `modules_src/<插件 ID>/__init__.py`。登录协议在 [passport.py](../project/modules_src/miyoushe-account/passport.py)，发信和日报在 [notifications.py](../project/modules_src/mail-delivery/notifications.py)。 |
| 验证码识别器 | 适配与进程生命周期在 [miyoushe-captcha](../project/modules_src/miyoushe-captcha/)，推理源码在同目录 `engine/`，模型在 [captcha_runtime/models](../project/captcha_runtime/models/)，隔离依赖在 [requirements-captcha-engine.txt](../project/requirements-captcha-engine.txt)。 |
| AI 平台适配与 Node 桥接 | 源码在 [module_build/ai/src](../project/module_build/ai/src/)，入口是 `bridge.ts`。Python 调用封装是 [credit_bridge.py](../project/modules_src/ai-checkin/credit_bridge.py)，`bridge.mjs` 由构建生成。 |
| 构建和回归 | [Dockerfile](../project/Dockerfile)、[compose.yaml](../project/compose.yaml)、[打包脚本](../project/scripts/build_catalog.py)、[运行时测试](../tests/test_runtime.py) |

业务插件入口为 `create(context)`。必需依赖用 `requires` 和 `context.require()`，可选范围用 `requires_versions`。可选跨插件能力用 `Addon.capabilities` 和 `context.optional()`。`Addon.quiesce` 和 `Addon.stop` 分别停止接收新任务和收尾，详见编写规范。工作台只调度已有接入点，新插件可以自行运行，接入统一调度和统计时需补工作台调用位置和数据映射。

## 启动、调试与发布

在 `project/` 执行 `docker compose up -d --build`，打开本机管理入口（端口 8081）。首次部署自动安装工作台。已有实例升级前备份数据卷，搬迁时停止写入并保留 UID 10001 的读写权限。本地包以只读方式挂载在 `/catalog`，业务数据在 `/data/data/<插件 ID>/`。

NAS 项目位于 `〈私有目录〉/TaskDock`，管理页绑定到内网 IPv4。首次设密及访问流程见 [部署说明](../project/README.md#nas-内网访问)。

本机使用 Python 3.12。Python 回归、AI 桥接构建、浏览器预览、打包与审查导出的命令统一见 [本地开发与维护](maintenance-scripts.md)。框架或插件接口变化时，按 [插件编写规范](PLUGIN_DEVELOPMENT.md) 同步版本和接口记录。

## 验证结果与待验收事项

- **2026-11-29 森空岛账号教程 1.0.2 发布部署完成** 包内仅版本号、教程模板和样式改动，无阻塞问题。Windows/Linux 各 103 项后端回归，12 组 UI、18 组浅深色/屏宽检查及实际包冒烟通过。仓库提交 `b39ab1231b91212d6c31f260db9b32d639721a81`，新包 SHA-256 `a907d8e27a11d6e3d78db57efd3f080010a9ade1ba81f55058d9ab3e197e0c93` 回读一致，30 条历史目录元数据不变。NAS 备份 `〈私有目录〉/taskdock-before-skland-account-1.0.2-20261129`，归档及停机逐项比较通过；只切换账号插件，其余十插件、全部启用标记及原业务文件不变。原镜像和卷不变，容器健康、重启 0，内外健康正常，线上模板/CSS 与本地一致，未登录 API 401。未使用真实登录态、未手动触发真实任务或发信。详见[升级记录](upgrade-skland-account-1.0.2.md)。
- **2026-11-29 新模块审查、发布及 NAS 更新完成** 修复页面重导入空白备注覆盖旧值，账号发布 `1.0.1`，签到及网页监控 `1.0.0`。Windows 和 NAS 隔离 Linux 各 103 项回归、本地 12 组 UI 和 18 组布局检查通过，包与源码及远端哈希一致，27 条历史元数据保留。仓库提交 `8dd35652b5e174876707b18f196a9717e9b356fb`。完整备份 `〈私有目录〉/taskdock-before-new-modules-20261129`；原八插件和已有业务文件不变，现 11 插件启用，原镜像/卷不变、容器健康、重启 0，内外健康正常，未登录新插件 API 均 401。新插件无账号/监控、自动和邮件关闭，未触发真实任务。NAS DNS 将公开域名返回 Fake-IP 保留地址，安全抓取被拒绝，未放宽防护或改网络；真实站点及本人账号待验收。两个本地模拟服务已停止。见[升级记录](upgrade-new-modules-20261129.md)。

- **2026-11-29 森空岛及网页监控本地验收完成，待发布** 新增账号、签到、网页监控三个 `1.0.0` 插件，框架与原八插件未修改。独立实现协议和任务，不直接复制上游代码或安装上游服务；参考仓库 HEAD、提交日期和许可已在线核对。103 项后端测试通过（新增 27 项），12 组真实页面流程通过，3 页面 × 浅深色 × 3 尺寸共 18 组截图无横向溢出，签到状态右对齐无重叠。四份 JS 语法、重复构建、历史目录保留、ZIP 源码及哈希、实际包安装启动重启检查通过。本机 DNS 将公开样例解析为保留地址（已隐去），抓取器按设计拒绝，真实站点待 NAS 解析核对；未使用真实 Token、触发真实签到、发信、发布 GitHub 或变更 NAS。范围、包哈希、验收入口及下一步见 [本地交接](new-modules-1.0.0.md)。

- **2026-11-28 活动通知审查、发布与 NAS 更新完成** 修复关闭订阅后旧队列补发、设置与发信并发及标题控制字符问题；Windows 与隔离 Linux 各 76 项回归通过，原有 13 组及新活动页 7 组浏览器流程通过。私有仓库发布提交 `110a2a5ed2cf99243273485c0bc9072dfd4f8b3f`，两个新包回读校验一致，25 条历史元数据未变。NAS 正常停机整卷备份后离线升级邮件 `1.2.0`、新装活动 `1.0.0`；原七个启用标记、其余版本/哈希及已有业务数据不变。容器使用原镜像与原卷，`running healthy`、重启 0，内外健康 `ok:true,degraded:false`；两个来源首次同步成功，保存 31 条活动。部分官方详情受限已有警告；活动邮件仍关闭，未手动触发真实任务或投递。备份为 `〈私有目录〉/taskdock-before-events-1.0.0-20261128`。已完成与待观察范围见 [活动模块升级记录](upgrade-events-1.0.0.md)。

- **2026-11-28 2.1.3 审查、发布及 NAS 部署完成** 对比已发布包及上一轮框架源码，未发现阻塞发布的问题。Windows 与 NAS 隔离 Linux 容器各 59 项后端测试通过；本地再次通过 13 组 UI 流程、24 组统计页主题/尺寸及总览/关于检查。私有仓库 `main` 已推送并回读确认提交 `0ce27abdb0e2ec9de2a887c48cca5a9095c086ad`，三个新包与本地逐字节及 SHA-256 一致，22 条历史目录元数据未变。NAS 先构建和测试，再正常停机整卷备份；离线切换三个插件后，业务目录与备份逐文件一致，七个安装及启用标记不变。当前框架 `2.1.3`、工作台 `1.2.2`、签到及邮件 `1.1.1`，其余四插件 `1.1.0`；验证码已在现场安装，本轮保留。七个 SQLite 库完整性通过，容器 `running healthy`、重启计数及启动错误扫描均为 0；内部及 Windows 客户端健康为 `ok:true,degraded:false`，线上 CSS/JS 与本地一致，登录入口及未登录 API 401 校验通过。完整备份 `〈私有目录〉/taskdock-before-2.1.3-20261128`，保留精确旧镜像。未手动触发真实账号任务或发信，正式登录后业务页面未另行截图。完整校验值和恢复路径见 [升级记录](upgrade-2.1.3.md)。

- **2026-11-28 记录与日报精简，本地验收** 框架 `2.1.3`、工作台 `1.2.2`、签到及邮件 `1.1.1`。59 项后端测试通过，含旧签到表写入兼容、时间与备注、v1/v2 报告、停止工作台后报告能力及模拟 SMTP 邮件内容；两份 JS 语法检查通过。13 组按钮与流程回归通过。浏览器展示检查通过浅深色 × 1440/1024/760/390px × 三个统计视图的 24 组检查，以及总览、关于页桌面/手机检查；逐项断言结果位于最右侧、与正文无重叠，运行结果不拆行，长备注无横向溢出。截图位于 `tests/output/stats-*.png`、`tests/output/overview-*.png`，数据为演示夹具。本地预览使用回环入口（端口 8773）；目录构建通过。本轮未发布仓库、部署 NAS 或发送真实邮件，生产数据和真实业务结果未验收。

- **2026-11-28 补充模块化编写约定并同步仓库** `docs/PLUGIN_DEVELOPMENT.md` 新增「模块化与解耦原则」，明确框架、工作台和业务插件边界、数据归属、必需与可选依赖、最小公开接口、独立运行、故障与资源管理及渐进兼容要求，并补充跨插件协作验收范围。已同步私有插件仓库 `taskdock-modules` 的 `main`，中文提交「完善插件模块化与解耦编写规范」，提交号 `15759aa20766cc8a84e3ad54baff91500706687d`，远端回读确认一致。新增章节与本地规范一致，仓库版其他文字和链接未变，差异检查通过。本轮仅修改文档，未修改运行代码、插件包或 NAS，未重跑运行代码测试。

- **2026-11-28 六模块审查与仓库发布完成** 未发现阻塞发布的问题；再次执行 Windows 56 项后端回归全部通过，六个 ZIP 的源码、清单、框架范围、依赖范围及 SHA-256 校验通过。待发布目录的包级冒烟覆盖六插件安装启动、AI Node 桥接、备注持久化、停止工作台后独立读取账号及完整重启。私有仓库 `taskdock-modules` 的 `main` 已推送并回读确认提交 `4f07f04bf2c5bf2c93437294828222463bd54d5e`，中文提交说明为「发布六个模块的独立存储版本」；工作台 `1.2.1`，账号、AI、签到、兑换、邮件均为 `1.1.0`。提交中的六个包哈希与目录一致，保留全部历史条目及包，不发布中间版本、验证码插件或模型。发布工作区为 `artifacts/publish-repo/`，维护校验脚本为 `scripts/prepare_plugin_release.py`。本轮只更新仓库，未重新部署 NAS，未执行真实账号任务、发信或带生产凭据的远程下载。

- **2026-11-28 NAS 2.1.2 模块拆分部署完成** 已通过 SSH root 密钥更新 `〈私有目录〉/TaskDock`。Windows 和隔离 Linux 容器各 56 项后端回归通过；本地 13 组浏览器流程、备注保存/刷新/取消确认、24 组统计页响应式主题检查通过。版本切换测试已改为核对实际版本与非延迟结果，避免误把任务保护延迟当成完成。停机后整卷备份、升级六个既有插件，逐表核对账号、签到明细、兑换码、邮件状态及 AI 六个文件；未输出凭据、未新增未安装插件。当前框架 `2.1.2`、工作台 `1.2.1`、五个业务插件 `1.1.0`，六个启用标记仍为 1，原数据卷不变。容器 `running healthy`、重启计数 0、启动错误扫描为 0；容器内部和 Windows 到 NAS 的健康检查均为 HTTP 200、`ok:true`、`degraded:false`，管理入口仍受登录保护。新账号与 SMTP 密钥权限为 600、属主 10001:10001。备份位于 `〈私有目录〉/taskdock-before-2.1.2-20261128`，旧镜像为 `taskdock:before-upgrade-2.1.2-20261128`。未手动触发真实账号登录、签到、兑换、发信或密码修改，也未发布 GitHub。详见 [升级记录](upgrade-2.1.2.md)。

- **2026-11-28 NAS 2.1.1 部署完成** 本地 51 项后端回归、13 组真实页面流程及 24 组主题/尺寸检查通过。NAS 镜像重建完成，容器 taskdock 为 running healthy；框架 2.1.1、工作台 1.1.1，六个已安装插件启用标记均为 1，原 taskdock_taskdock-data 仍挂载 /data。健康接口返回 ok:true，保留既有 degraded:true；本轮未重新诊断远程源。源码和数据备份在 〈私有目录〉/taskdock-before-2.1.1-20261128，数据 tar 校验通过；旧镜像标记 taskdock:before-upgrade-2.1.1-20261128。首次迁移因挂载脚本缺少模块路径中止，补充 PYTHONPATH=/app 后完成。普通用户通过已有密钥连接 SSH（端口 22）；该用户无 Docker socket 权限且 sudo 需要密码，Docker 操作通过已认证 DPanel root Shell 完成。未手动触发真实账号任务、邮件或改密。

- **2026-11-28 迁移与依赖设置验收** 源码已迁入 projects/TaskDock。依赖源设置接入插件独立环境安装器；回归覆盖设置持久化、非法地址拒绝、连接检查、官方回退、npm 部分锁文件清理和取消不重试。Docker 构建白名单已补齐 framework_releases.py 与 dependency_sources.py。迁移后复跑 51 项后端测试通过，目录重复构建通过。NAS 更新待完成；未触发真实账号任务、邮件发送或生产密码修改。

- **2026-11-28 更新记录与统计重整** 关于页从 `framework_releases.py` 读取已核对的 `2.1.0`、`2.1.1` 框架更新内容；不猜测更早版本记录。总览展示最近已结束的业务导出调用时间及完成/异常，空记录隐藏，重启保留；轮询与调度检查不覆盖结果，不将正常返回误称业务成功。工作台 `1.1.1` 改为今日汇总及明细/历史/日志页签，工作台日志可搜索，移除米游社页重复日志。新包与镜像随附目录已生成；Docker 已加入更新记录模块。Windows / Python 本地 46 项后端回归、原有 12 组浏览器流程通过；`tests/ui/ui_presentation.cjs` 使用业务数据夹具验证新页面、日志搜索、空状态以及浅深色 × 1440/1024/760/390px × 三个视图的 24 组无溢出检查。截图位于 `tests/output/stats-*.png`。本轮未构建 Docker、部署 NAS 或执行真实账号任务；已有部署需同时更新框架镜像和工作台插件。

- **2026-11-27 关于页与统一底栏** 移除公共页头「TASKDOCK / WORKSPACE」；关于页按参考图改为居中的品牌图标、TaskDock、英文副标题、实际版本及简介，下方保留插件 API、仓库、检查时间和更新记录。底栏版本状态居中，取消红绿底色，复用普通控件配色，仅保留运行小圆点。Windows 隔离实例通过深浅色、桌面及 390px 手机截图检查，品牌图标正常加载、居中且无页面横向溢出，40 项现有回归和 JS 语法检查通过。通过 NAS 已认证桌面入口重新打开 DPanel，完成镜像重建；容器 `taskdock` 为 `healthy`，原 `taskdock_taskdock-data` 仍挂载 `/data`，健康接口 HTTP 200，线上 CSS 与 JS 均和本机一致。仍有既存 `degraded: true` 标记，本轮未调整更新源或执行真实账号任务，正式管理登录后的 UI 未另行验收。

- **2026-11-27 侧栏状态与退出面板** 底部改为两条等宽面板：上方显示运行圆点及框架实际版本「2.1.0 · 运行中」，下方为带退出图标的整行按钮，保留原 POST 和 CSRF 校验。替换原「自动化工作空间」文字，状态与退出配色复用公共主题变量；无管理登录模式仅显示版本状态。Windows 隔离实例检查桌面深浅色与 390px 窄屏布局，面板无重叠和页面横向溢出，40 项现有测试和 JS 语法检查通过。用户重新登录 DPanel 后完成 NAS 镜像重建和容器替换，`taskdock` 为 `healthy`，原 `taskdock_taskdock-data` 仍挂载 `/data`，健康端点 HTTP 200，线上 CSS 与本机一致。健康响应仍有既存 `degraded: true` 标记，本轮未调整更新源，未重新诊断其原因。未触发真实账号任务或退出生产会话，正式管理登录后的 UI 未另行验收。

- **2026-11-27 插件源弹窗与侧栏底部** 插件源改为纯列表与独立新增按钮，新增和编辑使用弹窗；修复取消只重置表单而未退出的问题，编辑入口不再误报操作完成。取消或 Esc 时有改动须确认放弃/继续编辑，刷新离开使用浏览器未保存提醒；保存期间防止重复提交及关闭，失败在弹窗内提示，成功关闭并刷新列表。关闭清空未提交输入，凭据不回显。退出登录移入贴底的侧栏底部区域，说明文字居中，手机上退出入口不再覆盖顶部品牌。Windows 隔离实例验证新增/编辑保存、无改动取消、有改动取消和 Esc、继续编辑保留输入、放弃后重置、服务端错误提示及 390px 弹窗无横向溢出；桌面底栏贴底居中，隔离管理会话模板验证退出表单位于底栏。40 项现有测试和 JS 语法检查通过。NAS 经 DPanel 重建部署，`taskdock` 为 `healthy`，原数据卷挂载未变，健康端点 HTTP 200，脚本与样式均与本机一致。未修改生产插件源，未验收真实管理登录后的页面，浏览器刷新离开提醒未单独触发验收。

- **2026-11-27 邮件设置与统一插件 UI** 邮件入口由侧边栏移到设置顶部标签，旧 `#mail` 地址兼容跳转至 `#settings/mail`，标签随邮件插件启停显示与隐藏。框架提取 `static/ui.css` 为统一字体、主题变量及基础控件，嵌入插件时自动加载公共资源、旧页面兼容层和 UI 辅助脚本；工作台业务页复用框架样式，无需更新插件包。主题消息只接受同源父窗口，专用业务交互仍由插件负责，并非任意插件的声明式自动转换。Windows 隔离实例完成邮件迁移、标签切换与返回、米游社与 AI 页面、深浅色同步、390px 页面及邮件 iframe 无横向溢出、停用邮件隐藏标签验证，浏览器无脚本错误；40 项现有 Python 回归通过。未触发真实登录、兑换或发信。NAS 已经 DPanel 重建镜像，`taskdock` 为 `healthy`，原数据卷仍挂载 `/data`。线上健康端点 HTTP 200，公共 UI 静态资源与本机一致；管理页要求重新登录，因此正式账号页面及可选验证码页面未做登录后的验收。

- **2026-11-27 插件目录合并** 模块目录按插件 ID 合并为单行，版本与来源改为下拉选择；同版本同哈希的多个来源合并，当前安装包标记为「当前版本」并禁用重复安装。切换版本同步更新来源、说明、依赖和安装入口，保留旧版本选择。Windows 本机浏览器验证 7 个插件各一行、版本和来源切换、当前版本状态及 390px 窄屏无横向溢出，JS 语法检查通过。静态文件已同步至 NAS，经 DPanel 重建后 `taskdock` 健康状态为 `healthy`，原 `taskdock_taskdock-data` 数据卷仍挂载 `/data`。

- **2026-11-27 框架 2.1 插件环境与安装进度** 新增 `plugin_environment.py` 和 `installation_tasks.py`，支持清单声明独立 Python/Node 依赖和按哈希分发的大型资源。安装先准备环境再切换版本，失败不替换旧版；卸载清理该插件全部环境和模型但保留业务数据。保留旧环境供版本回退。验证码插件 `1.1.0` 使用独立解释器和五个按需模型，框架镜像不再包含验证码专用依赖。
- **安装可观测性** 手动安装、升级、环境修复及自动更新使用后台任务，页面显示阶段、下载字节进度及最多 400 行脱敏日志，提交前可取消，失败/取消可重试。刷新页面恢复当前进程内任务，重启不保留日志。Windows Python 3.12 下 40 项测试通过，覆盖真实依赖子进程取消、资源失败保留旧版、数据保留、环境修复、后台 API 与离线迁移保留启用标记。JS/Python 语法检查和目录重复构建通过。浏览器通过实际插件安装入口验证完成日志与刷新恢复，窄屏无横向溢出。
- **NAS 部署已生效** 新镜像构建成功，Linux 容器内 40 项隔离回归通过；已停止旧容器、备份完整数据卷并使用 `scripts/upgrade_installed.py` 迁移已安装插件。当前容器名 `taskdock`，Docker 健康状态 `healthy`，仍挂载原 `taskdock_taskdock-data` 到 `/data`，内网端口不变。框架 `2.1.0`，工作台 `1.1.0`、签到 `1.0.2`、兑换码 `1.0.2`，其余三个插件版本未变，六个启用标记均保留，未发现插件启动失败。NAS 原先未安装验证码插件，本轮没有擅自新增业务插件。
- **备份与待验收** 完整数据卷备份位于 NAS `〈私有目录〉/taskdock-data-before-2.1.0-20261127.tar.gz`（仅管理员可读），精确原镜像标记为 `taskdock:before-upgrade-2.1.0-20261127`。健康端点 HTTP 200，但 `degraded: true`，已定位为 GitHub 更新源 HTTP 403；进一步携带已配置凭据的外部诊断被安全审查拒绝，未重试、未改动凭据。本次使用校验后的本地包升级，未向 GitHub 发布。重启使原管理登录失效，NAS 登录后 UI 待用户重新认证再验收；本机安装页面验证已通过。真实账号任务、邮件发送、验证码插件完整依赖下载及真实挑战未在本轮触发。

- **2026-11-27 管理员密码修改** 在「设置 → 常规」增加独立密码表单，仅管理登录模式可见。验证当前密码、新密码长度与确认输入，沿用登录尝试限流，原子替换哈希；失败保留原密码，已有会话保持有效。真实 NAS 部署尚待验证。

- **2026-11-27 框架 2.0 升级** 实现 Google 设置页式紧凑布局、浅色/深色/系统主题、统一导航、插件管理、设置及关于。工作台 `1.1.0` 用同源嵌入视图与框架融合，邮件归入设置子菜单，插件启停同步菜单。镜像仅随附控制台安装包，首次自动安装，后续可独立更新或卸载。
- **更新与兼容性** 新增多个 GitHub 来源、加密凭据、原来源追踪、启动后后台检查提醒、定期检查和自动安装独立开关、逐模块策略、任务前默认 10 分钟保护、持久化延迟队列、失败回退原版本及运行状态。依赖启停弹窗确认并重新核对计划。框架启动禁用不兼容插件及其调用方，重复能力或声明冲突时禁用新启动方。未知第三方逻辑冲突和死循环不属于版本检查或进程隔离保证。
- **本轮浏览器检查** Windows 本机隔离数据实例验证桌面、390px 手机宽度无页面横向溢出、浅色保存、深色系统主题、工作台嵌入、依赖停止清单、AI 菜单随启停隐藏和恢复，控制台无脚本错误。正式 NAS 镜像重建、真实账号定时任务、GitHub 私有源下载和邮件发送仍待部署验证；本轮未上传或发布远端版本。
- **本轮自动化检查** Windows Python 3.12 下 33 项测试通过，包括任务保护门控不阻碍停止、排期变更保守延迟、显式手动更新不被固定策略取消、冲突能力在启动时禁用、远端检查不占用启停锁；两份修改的 JavaScript 语法检查通过，发布包重复构建检查通过。另在隔离预览中通过正常插件管理入口切换工作台包，验证五个调用方与控制台均恢复运行、更新记录可见。本机未提供 Docker 命令，未执行镜像构建。

- **2026-11-27 品牌图标** 新增蓝底、白色停靠托盘和薄荷绿勾选图标，预览页侧栏与 favicon 共用 SVG。框架管理页、登录页和工作台 `1.0.9` 使用统一标签页图标。正式部署需重建框架镜像并升级工作台；SVG 由框架静态目录提供，不进入插件 ZIP。

- **2026-11-27 历史兑换码** 工作台 `1.0.8`、原神兑换码 `1.0.2` 新增公开历史码加载、活动分组、标题/奖励/时间、整组复制与当前账号一键兑换；过期码仅展示和复制。Windows 本机 21 项测试通过，JavaScript 语法检查通过；独立临时数据预览实例实际读取公开码表得到两组活动、4 个国服码，浏览器验证分组、复制成功提示、过期禁用与窄屏无横向溢出。NAS 与真实账号兑换未执行，仍须先升级工作台再升级兑换插件。

- **2026-11-27 审查修复** 框架等待导出函数的在途调用结束后再停止插件，停止中拒绝新调用，重启后拒绝旧函数引用。工作台 `1.0.7` 提供持久化未过期码查询，原神兑换码 `1.0.1` 不再依赖采集源重复返回来重试临时失败。Windows 本机 20 项回归通过，覆盖在途调用、异常计数清理、旧引用、重启后重试、过期及成功去重；本地发布包已生成。NAS 镜像重建、插件升级及真实账号验证尚未执行。

- **本机回归** 自动验证已重新实现为按需插件。18 项测试覆盖进程启动停止、内部令牌、脱敏统计、熔断、游戏三请求头、社区二次挑战、重复提供者、任务调度、NAS 登录和原神兑换码流程。
- **浏览器已验证** 窄屏和桌面布局均展示一个原神兑换码安装入口，两个已归档插件只出现在已安装区。新版工作台的手动输入只面向原神角色。
- **NAS Docker 已启动** 通过 DPanel 重新构建并部署，NAS 的应用使用内网入口（端口 8081）。从 Windows 访问时健康检查返回 HTTP 200，管理页跳转登录，未登录 API 请求返回 401。首次设置页只在 NAS 本机 8082 可访问，NAS 的 SSH 策略拒绝转发。可由用户在 DPanel 本地 Shell 运行 `docker compose exec taskdock python -m lan_access` 初始化管理密码。
- **NAS 随机延时已生效** 管理页显示工作台 `1.0.4` 和其余五个插件均在运行。工作台已显示 30 分钟延时上限和当天计划。
- **真实账号与邮件待验收** 在配置了测试账号和 SMTP 的环境，逐项确认扫码及短信登录、社区与角色签到、AI 平台授权及签到、官方领奖码采集及兑换、日报与兑换邮件的内容和失败原因。私有仓库下载已做模拟测试，仍需在运行中的插件页验证实际凭据的目录刷新和下载。
- **验证码发布包已生成** `miyoushe-captcha 1.0.2` 的 ZIP 为 13 个文件、36,282 字节，SHA-256 为 `47d3cddb88d078e6b41df64d58d0245aba4650974bd5b417b1f83a23b6a0950e`，与本地 `catalog.json` 一致；重复构建未覆盖已发布版本。
- **验证码待真实挑战验收** 模型文件完整性、推理模块导入、内部令牌、脱敏日志和插件进程启停在开发环境已验证。当前环境禁止本地回环连接，真实极验域名解析与 NAS 容器内端到端识别仍需部署后确认。
- **模型许可待确认** 参考项目没有 LICENSE，README 声明仅供学习交流并禁止商业用途。未经授权不得公开分发包含模型或第三方源码的镜像。

**[已废止，仅保留原规则]** 后续每轮开发结束时，在这份文件补上功能变化、版本、验证环境、实际结果和仍待办事项。**[仍有效]** 凭据由用户在对应界面输入，交接文档只记录配置入口与验证状态。
