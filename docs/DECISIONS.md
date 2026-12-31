# 架构决策与坑点索引

D01 [已取代 → 见 D02][2026-12-06][发布升级] 曾规划从 `2.1.16` 一步直升 `2.3.6`，并演练 Linux 冷卷回退。经 `2.3.0` 分段升级因增加停机、冷卷校验和混合版本排障而落选。
；相关：`docs/review/taskdock_2_3_5_review_and_upgrade_plan.md`

D02 [有效][2026-12-06][发布迁移] 稳定性、技术栈、UI 和功能里程碑集中验收后，用新镜像、配套插件和空白卷重部署一次。Windows 合成数据结果不能代替 Linux Docker、目标卷原子发布和实际业务恢复验收。生产切换前须保存业务数据。
；相关：`docs/review/taskdock_2_3_6_execution.md`、`PROJECT_STATUS.md`

D03 [有效][2026-12-06][业务恢复] 历史集中数据离线核对归属后按插件恢复。新实例恢复期间停自动任务和发信，核对排期及防重状态后再启用。旧插件环境、退役插件元数据和待执行更新队列不随业务数据恢复。
；相关：`docs/review/taskdock_2_3_6_execution.md`、`docs/maintenance-scripts.md`

D04 [有效][2026-12-07][冷卷回退] 冷卷停写后再取副本。历史离线升降级失败时先保全新卷，回退使用旧框架与原卷。备份和恢复在目标文件系统内暂存并发布到尚不存在的路径。SQLite 非空回滚日志须先在私有副本处理。
；相关：`docs/offline-2.3.0.md`、`docs/maintenance-scripts.md`

D05 [有效][2026-12-06][调度所有权] 米游社签到、原神兑换和 AI 签到由业务插件自管排期及更新窗口，工作台保留统一入口与邮件触发。切换时禁止旧调度与自治调度并行，迁移保留时区、抖动种子和兑换游标，避免跨日漂移和重复执行。
；相关：`PROJECT_STATUS.md`、`docs/offline-2.2.0.md`

D06 [有效][2026-12-06][调度停机] 先等待调度线程退出，再关闭其依赖资源。等待超时保留清理所需的资源，允许重试停止。涉及业务数据结构的更新须停写备份，便于恢复。
；相关：`docs/review/taskdock_2_3_6_execution.md`

D07 [有效][2026-12-07][提交防重] 调度进程退出不代表业务提交失败。兑换扫描在中断后可于当日补跑，已完成或结果不明的兑换不可自动重放。AI 签到提交后的异常保留待核实。
；相关：`docs/review/taskdock_2_3_6_execution.md`、`docs/review/taskdock_2_4_1_integrated_review.md`

D08 [已取代 → 见 D09][2026-11-30][签到重试] 曾用 `18:00` 作为签到失败的重试分界，同日纠正改按实际失败时间推算。
；相关：`docs/sign-retry-20261130.md`

D09 [有效][2026-11-30][签到重试] 实际失败时间加六小时，基准晚于当日 `22:30` 才改到 `22:00`，再加稳定抖动。`22:00` 起的失败等次日。每天最多自动补跑一次，仅重试明确安全的失败目标，重启不重抽已持久化的计划。
；相关：`docs/sign-retry-20261130.md`、`PROJECT_STATUS.md`

D10 [有效][2026-11-29][邮件归属] 业务插件拥有报告，邮件插件拥有冻结快照和持久化防重状态。未运行或已跳过模块不阻塞主邮件，随后首次参加的模块单独补信，同一模块每天最多一次。业务插件不为同一签到自行发信。
；相关：`docs/unified-sign-mail-20261129.md`、`docs/PLUGIN_DEVELOPMENT.md`

D11 [有效][2026-11-29][邮件防重] SMTP 提交阶段的 TLS 中断无法确认是否已投递，须标为待核实并禁止自动重放。确认尚在握手阶段的失败可以重试。
；相关：`docs/upgrade-2.1.6.md`、`docs/unified-sign-mail-20261129.md`

D12 [有效][2026-12-07][技术栈] 本地实测后保留 Flask/Waitress 和轮询，新增 AI 库采用 SQLite DELETE 模式。WAL 的收益和目标卷适用性待实测。`uv` 离线试跑缺少可解析的 `httpx` wheel，保留 pip。
；相关：`PROJECT_STATUS.md`、`docs/review/taskdock_2_3_5_review_and_upgrade_plan.md`

D13 [有效][2026-12-08][森空岛中断恢复] 中断的自动批次当天先恢复未访问角色，再按已持久化到期时间重试明确失败目标；已有结果的角色不重复提交。重试额度与首个目标的运行中记录同事务提交，账号读取失败或认领回滚不消耗额度；提交后中断转为待核实，当天不再自动重试。空闲轮询在操作锁外预判、锁内复核。
；相关：`docs/plugins/skland-sign.md`、`docs/optional-updates-2.7.0.md`

D14 [有效][2026-12-08][只读状态] MCP、框架排期与工作台状态查询不得写入或裁剪业务库；插件版本门槛只在管理操作路径提示升级。排期来源整批校验后才发布，避免部分结果与不可用标记并存。
；相关：`docs/plugins/automation-workspace.md`、`docs/optional-updates-2.7.0.md`

D15 [有效][2026-12-14][公网代理] 采用 `TASKDOCK_TRUSTED_PROXY_SCHEME="https"` 替代雷池 WAF 付费自定义回源头或额外 Nginx 中转，以零额外组件成本实现公网 HTTPS 与局域网 HTTP 双栈兼容。安全边界：仅当直连 `REMOTE_ADDR` 等于受信任代理 `TASKDOCK_TRUSTED_PROXY`、目标 Host 属于 `TASKDOCK_ALLOWED_HOSTS` 且未显式携带 `X-Forwarded-Proto` 时回填 `wsgi.url_scheme="https"`；局域网直连伪造公网 Host 仍由 `enforce_public_transport` 拦截并返回 `400`。
；相关：`project/app.py`、`project/lan_access.py`、`PROJECT_STATUS.md`

D16 [有效][2026-12-16][插件信任链][离线回退] 保留短摘要解压目录，另存 `packages/<id>/archives/<完整 SHA-256>.zip`，随既有 packages 目录备份。只从匹配已选摘要的本地或随附原包补建，无法验证的历史上传须重新导入。
启动、切换、回退和迁移导入均核对整棵文件树，Python 只加载核验过的源码快照，禁止以解压树自证或执行旁路字节码。相关：`project/module_runtime.py`。

D17 [有效][2026-12-16][更新预约][网络] 下载、探测、邮件和森空岛请求通过短锁认领及运行标记互斥，网络期间释放锁及数据库事务。可选通知提供方更新也须检查监控预约，不增加强依赖。
监控发信以查询能力后复核的目标绑定、配置代次和历史记录为准，提交之后不可撤销。范围仅为 Wave A 涉及的调用链。相关：`project/dock_manager.py`、`project/modules_src/service-monitor`。

D18 [有效][2026-12-16][邮件][防重] SMTP 单会话共享 8 秒，给 D06 停机留余量。永久拒绝终止，认证失败中止批次，部分成功或提交后未确认不重放。日报与兑换码只有明确临时失败可自动重试。
含首次最多 5 次，30 分钟起指数退避至 6 小时，48 小时过期；终态正文保留 30 天，防重标识独立保留。相关：`project/modules_src/mail-delivery`。

D19 [有效][2026-12-16][森空岛][补偿] 安全失败、重试目标及首次排期同事务提交，沿用 D09、D13。外部提交后本地写失败只补偿仍在执行的记录；持续锁库时进程内隔离，调度开关判断前优先收敛。
只读查询只反映待核实状态，不触发写入，不自动重放。相关：`project/modules_src/skland-sign`。

D20 [有效][2026-12-16][邮件][回退兼容] `mail-delivery 1.3.13` 的日报入队使用六列位置写入。新版停机排空调用后，在单事务内暂存预算至 `signin_budget` 并还原六列；再次启动时合并旧版投递结果、回填旧版新增记录、恢复预算并移除暂存表。
认证拒绝不随认证机制重试，记录结果失败也必须结束本批次。相关：`project/modules_src/mail-delivery/storage.py`、`tests/test_mail_recovery.py`。

D21 [有效][2026-12-16][共享请求层][插件版本] 框架向经典脚本和 ES Module 提供同一 `request.js`。Wave B 仅在本地 2.8.0 联调，不代表已发布的旧框架具备此文件或测试邮件常驻状态。
Wave C 发布前统一升框架 2.8.1，并为依赖方提高 `framework.min`；清单进入 ZIP，必须另增补丁号，禁止改写 Wave B 已建同版本包。相关：`docs/wave-b.md`。

D22 [有效][2026-12-16][超时][测试邮件][防重] 浏览器写超时不能证明服务端已停止。只解本地锁、不重放；授权状态 POST 仅在明确等待后继续。插件失效只认同源当前文档的明确错误码，草稿优先于重载。
测试邮件按进程互斥，尝试结束后冷却 30 秒，避免换标签或重载绕过；不影响普通投递与日报。相关：`project/plugin_web.py`、`project/static/request.js`。

D23 [有效][2026-12-16][Wave C][发布门禁] C-G1=A：2.8.1 发布仅扩白名单源码、测试、目录与发布副本产物，保留历史 ZIP 与目录元数据，不混入项目源码、运行数据或验证码分发包。C-G2=A：森空岛数据库按实际路径使用跨进程非阻塞文件租约，覆盖恢复与执行，第二实例不得改写活动记录。C-G3=A：持久化邮件坏收件地址按项隔离；确定性配置错误记为 `failed` 并停止批次，不自动重试。
发布副本必须以 `project/scripts/check_publish_repo.py` 校验框架归档、包列表、SHA-256、关键成员与白名单，并随全量回归执行。相关：`docs/wave-c.md`、`project/modules_src/skland-sign/storage.py`、`project/modules_src/mail-delivery/`。

D24 [有效][2026-12-16][Wave D][邮件清理][发布门禁] 坏收件地址清理回写必须在 `BEGIN IMMEDIATE` 写锁内重读当前 SMTP 配置，仅当与读取快照一致时写入；用户并发保存的新配置优先，清理让位且不覆盖用户新字段。发布门禁的框架归档校验复用 `build_redeploy_candidate.candidate_files()` 打包规则，校验完整成员集（禁多余/缺失）与全部源码/静态资源逐字节一致，不再限于关键文件；打包规则单一来源，构建与门禁不得各写一套。
相关：`project/modules_src/mail-delivery/storage.py`、`project/scripts/check_publish_repo.py`、`project/scripts/build_redeploy_candidate.py`、`tests/test_mail_recovery.py`、`tests/test_publish_consistency.py`。

D25 [有效][2026-12-18][模块轮询][状态缓存][资源完整性] 目录快照仅限同一请求；内存、SQLite 和外部文件没有统一变更版本，故保留完整响应体 ETag，不按 TTL 提前 304。
仅模块展示可复用成功指纹，等长改写并恢复时间戳可能不被察觉，不能作为执行授权；严格 `ready()` 每次重算摘要。插件模板暂统一框架版本，独立升级不保证刷新缓存。相关：`docs/modules-performance.md`。

D26 [有效][2026-12-19][停机更新][提交防重] 沿用 D06、D07、D17。只有单个运行目标自身缺少保护接口时，允许手动确认一次停机更新。服务端内存确认限时 120 秒，绑定插件、来源、版本、摘要及运行参与者；不入队、不随重试传递。下载在锁外，停机前重验，停止失败不安装。验证码调用按单调时钟共享总预算，提交结果不明不重放，明确拒绝与基础设施熔断分开统计。
相关：`project/dock_manager.py`、`project/modules_src/miyoushe-captcha/service.py`。

D27 [已取代 → 见 D29][2026-12-22][发布边界][更新保护] 2.8.4 起，本地专属插件的源码版本记入本地目录 `local_sources`，不生成 ZIP，不冒充带摘要的可安装版本；已存在的历史包和摘要不改写。发布副本只追加公开白名单条目。2026-12-23 因发布仓库确认为私有，2.8.5 起恢复统一分发 `miyoushe-captcha` 源码，不含 ONNX 权重。
工作台和米游社签到用 `capability:` 匹配可选验证提供者，避免在公开包中写死私有 ID；旧框架不识别该保护目标，两包最低版本同步提高至 2.8.4。相关：`project/scripts/build_catalog.py`、`project/dock_manager.py`。

D28 [有效][2026-12-23][插件源][来源迁移] 旧 `local` 记录无法区分历史默认与用户选择，不能整表改源。仅在启用的 GitHub 目录有同 ID 的非退役条目时迁移；显式选择本地另行持久化，切源或卸载时解除。没有来源记录的旧安装仍按摘要匹配。
检查时间不代表拉取成功。远程失败保留上次成功时间及目录供手动选择，暂停从该源发现更新，直至成功解码新目录。相关：`project/dock_manager.py`、`project/module_runtime.py`。

D29 [有效][2026-12-23][发布边界][私有仓库] 已确认 `2463741024/taskdock-modules` 为私有仓库，2.8.5 起恢复纳入 `miyoushe-captcha 1.1.7` 统一分发。仅发布源码 ZIP，部署归档也不含 ONNX 大模型权重；清单保留资源摘要，运行环境另备权重。仓库转公开前必须重新审查分发边界。
保留 D27 的 `local_sources` 机制、历史包不可改写和按能力匹配的更新保护；自动化工作台及米游社签到的框架下限仍为 2.8.4。相关：`project/scripts/build_catalog.py`、`project/scripts/build_redeploy_candidate.py`。

D30 [有效][2026-12-23][源码仓][GHCR CI] 方案 B：根目录作为独立私有源码仓 `2463741024/taskdock`，`artifacts/publish-repo` 仍是独立发布仓。根 `.gitignore` 隔离整个 `artifacts/`、本地数据和模型权重，保留构建及一致性测试需要的插件包。
CI 先跑单测，再以 `project/` 为上下文复用唯一的 `project/Dockerfile`，通过 `/health` 与登录页版本冒烟后才推送轻量纯框架镜像至私有 `ghcr.io/2463741024/taskdock`。仅主分支更新 `latest`；源码仓流水线不改写发布仓或部署 NAS。

D31 [有效][2026-12-24][停机更新][确认时限] 补充 D26：120 秒仅限 `DockManager.update()` 入口受理并核销一次性确认。锁外准备耗时不再使已受理的确认过期；准备后重验绑定和受影响集合，停机前复核实例与在途调用。准备失败后重试须重新确认。

D32 [有效][2026-12-31][控制台][原生模块] `static/app.js` 统一装配控制器、请求与轮询分区；`static/console/` 使用纯元数据函数与按页面实例创建的控制器。模块快照整体替换，表单编辑序号、弹窗目标和安装单飞等状态由各控制器持有。所有相对导入逐层传递入口版本查询串，避免独立缓存旧依赖；离线测试直接导入模块，不依赖源码行序。
