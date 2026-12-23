# TaskDock 2.1.17 执行单

以 `2.1.16` 审查基线定位，开工前核对当前版本和行号。顺序为部署鉴权、安装与插件源、界面和脱敏、配套插件。配套插件分别打包和验证。总路线见 [后续升级计划](taskdock_upgrade_roadmap.md)。

| 工作项 | 入口与边界 | 回归验收 |
| --- | --- | --- |
| 鉴权与诊断 | [应用入口](../../project/app.py#L388)、[访问保护](../../project/lan_access.py#L113)、[密码更新](../../project/lan_access.py#L183)、[容器健康检查](../../project/Dockerfile#L27)、[默认映射](../../project/compose.yaml#L9)。明确本机维护模式。配置缺失时保护管理页和 API，返回对应的 `TASKDOCK_LAN_HOST` 或设密指引，日志限频并排除敏感信息。确认容器请求来源和反代边界。 | 扩展 [访问测试](../../tests/test_audit_access.py)，隔离 Docker 验证回环健康检查、同网段和非回环管理访问、首次设密、密码文件缺失及正常登录。 |
| 安装与生命周期 | [安装线程](../../project/installation_tasks.py#L58)、[更新取消](../../project/dock_manager.py#L457)、[激活](../../project/module_runtime.py#L688)、[停用](../../project/module_runtime.py#L811)、[卸载](../../project/module_runtime.py#L869)、[启动恢复](../../project/module_runtime.py#L882)。补齐异常终态及取消归属。清理宿主运行摘要，保留插件自有业务数据。 | 扩展 [安装测试](../../tests/test_installation.py) 和 [运行时测试](../../tests/test_runtime.py)，覆盖工作异常后重试、提交阶段取消、激活失败、循环依赖、停用超时和卸载重装。 |
| 插件源与依赖设置 | [来源切换](../../project/dock_manager.py#L84)、[依赖设置读取](../../project/dock_manager.py#L119)、[来源读取及保存](../../project/dock_manager.py#L151)、[包解析](../../project/module_runtime.py#L619)、[界面初始化](../../project/static/app.js#L1217)。统一来源结构和错误，明确停用的远程源与离线缓存回退的区别。损坏配置允许界面降级，保留原值供排查。 | 扩展 [管理测试](../../tests/test_manager.py) 和 [依赖测试](../../tests/test_dependencies.py)，覆盖无效类型、停用源、缓存回退及损坏配置。 |
| 邮件设置与日报 | [表单加载](../../project/modules_src/automation-workspace/static/app.js#L637)、[签到展示数据](../../project/modules_src/miyoushe-sign/storage.py#L140)、[邮件渲染](../../project/modules_src/mail-delivery/notifications.py#L229)。失败后提供重试，回读成功才允许保存。缺省展示账号尾号，保留内部关联键。 | 扩展 [界面测试](../../tests/ui/ui_smoke.cjs)、[签到展示](../../tests/test_sign_presentation.py) 和 [日报聚合](../../tests/test_daily_aggregation.py)，验证失败重试、原配置保留、已移除账号及多收件人。 |
| 公网抓取与公告 | [网页监控](../../project/modules_src/webpage-monitor/fetch.py#L76)、[RSS](../../project/modules_src/feed-subscriptions/feeds.py#L59)、[游戏公告](../../project/modules_src/game-updates/sources.py#L223)、[原神活动](../../project/modules_src/genshin-events/sources.py#L165)。前两者在同一超时预算内回退至其他已校验地址，保留 TLS 主机名校验。公告客户端显式设置 `trust_env=False`，发布前核对现有代理依赖。 | [网页监控](../../tests/test_webpage_monitor.py)、[RSS](../../tests/test_feed_subscriptions.py)、[版本提醒](../../tests/test_game_updates.py) 和 [活动](../../tests/test_genshin_events.py) 分别覆盖首地址失败、后备地址、全部失败及环境代理隔离。 |
| AI 桥接与迁移 | [日界计算](../../project/module_build/ai/src/bridge.ts#L34)、[数据库迁移](../../project/module_build/ai/src/db.ts#L102)。覆盖旧库和后续 DDL 的迁移执行，保留已发布迁移语义。桥接局部修复仅在与现有调度日界兼容时同批发布。 | 扩展 [AI 存储恢复](../../tests/ai/storage-recovery.mjs)，验证旧库升级、重跑、错误回滚和跨午夜状态。变更业务日切另行排入 `2.2`。 |

逐项记录验证结果。从 TaskDock 根目录执行 `python -B -m unittest discover -s tests -t .`。涉及界面时补跑 Edge，涉及 AI 时编译并运行桥接测试。[本地验证命令](../maintenance-scripts.md)

准备升级包前，用隔离实例检查插件版本、数据库、旧数据迁移与回退。后续阶段开工时分别更新执行单，核对源码行号、范围和通过条件。

## 本轮验收

日期为 2026-12-06。测试环境为 Windows、Python 3.12、Node 24 和无头 Edge。全量 Python 325 项，324 项通过、1 项跳过。AI 24 项通过，Edge 分别通过登录 7 组、管理与邮件 14 组、滚动 3 种宽度。

| 工作项 | 本地结果 | 待核对 |
| --- | --- | --- |
| 鉴权与诊断 | 未配置地址或密码时管理请求得到 `503` 配置指引，已设密后的未登录 API 返回 `401`。回环健康、请求对端分类、转发头边界、限频告警通过 Python 检查。Edge 完成首次设密、登录和改密撤销会话。 | 隔离 Docker 中的实际桥接对端、容器内回环与默认宿主机端口映射。 |
| 安装与生命周期 | 工作线程异常可进入终态并重试，提交开始后取消不生效。启动失败恢复、循环依赖、停止超时后重试、卸载重装均有回归覆盖。卸载清除宿主运行摘要，保留插件数据。 | Linux 容器停机与回退。 |
| 插件源与依赖设置 | 非法来源类型及仓库点段拒绝，停用远程源和显式本机缓存分别验证。损坏依赖配置返回警告和展示默认值，原始设置保留。 | 私有源真实凭据与网络只在后续获授权时核验。 |
| 邮件设置与日报 | Edge 注入读取失败后表单保持不可写，重试从真实隔离 API 读回。Python 验证无备注、已移除账号、内部关联 ID 和多收件人。 | 生产 SMTP 投递未触发。 |
| 公网抓取与公告 | 模拟首地址超时、后备地址成功及全失败。后备仍使用原始 TLS 主机名。公告客户端明确禁用环境代理并有回归。 | 核对目标部署的直连和环境代理依赖。 |
| AI 桥接与迁移 | 旧库升级、重复执行、后续 DDL 和失败回滚通过。桥接与调度使用相同的北京时间边界，跨午夜测试通过。 | 新部署环境的长期调度留待后续观察。 |

[Windows 冷副本脚本](../../tests/check_offline_2_1_17.py)使用 `2.1.16` 归档、基线审查快照及原版插件 ZIP 启动先前版本，并应用本地离线包。核对九个插件的版本与启用状态、九个逐字节一致的合成业务库、相关应用 SQLite 完整性及多收件人配置，随后用原框架与原卷副本回退成功。本机无 Docker CLI 或可用的 WSL 发行版，本次容器验收尚未完成。仓库及 NAS 保持本轮操作前状态。
