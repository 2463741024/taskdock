# Wave A 本地验收记录

2026-12-16，TaskDock `2.8.0`，插件 API `1`。本轮只改本地项目，未访问发布副本、NAS、生产业务库、真实 SMTP 或真实签到服务。下列测试按验收条件与现有接口新增或扩展，不是找回的阶段 2 测试原文。

## 授权与产物

- Gate 1-A：仅增补实际改动的插件。`project/catalog/catalog.json` 从 189 条变为 197 条，逐项核对原 189 条未变；`project/bundled-catalog` 按现有构建规则只随附最新工作台，已与本地 ZIP 逐字节比对。
- Gate 2-A：保留原解压目录结构，原始 ZIP 另按完整 SHA-256 寻址。历史上传没有匹配原包时须重新导入；不采信旧解压目录。停用后可显式修复损坏的普通文件树。含链接或重解析点则拒绝，不自动清理可疑路径。
- Gate 3-A：只覆盖下列缺陷直接涉及的下载、探测、发信、签到调用链。其他业务插件内部既有联网锁另行治理；三个通知消费者仅同步永久失败协议及必要的存储与展示。
- 版本：`automation-workspace 1.4.15`、`mail-delivery 1.3.14`、`service-monitor 1.0.5`、`skland-sign 1.3.9`、`skland-account 1.0.6`、`game-updates 1.0.11`、`genshin-events 1.0.15`、`starrail-codes 1.0.1`。框架 `2.8.1` 和发布留至 Wave C。

## 缺陷与回归位置

下表文件均在 `tests/`，实现路径相对于 `project/`。新增用例先复现失败，修复后走定向和全量回归。

| 编号 | 实现与关键断言 | 测试文件 |
| --- | --- | --- |
| TD-P0-01 | `module_runtime.py`、`dock_manager.py`、`scripts/migrate_plugin_data.py`：安装、导入、相同摘要、切换、回退、启动及维护导入均验证原包和整树；只执行已核验源码。等长改写时入口标记未生成，健康插件正常启动。 | `test_runtime.py`、`test_upload.py`、`test_manager.py` |
| TD-P0-07 | `plugin_storage.py`、`plugin_environment.py`、`lan_access.py`、`app.py`：逐级拒绝链接、重解析及越界，打开后核对身份；就绪检查流式验证资源摘要，列表锁外执行。 | `test_installation.py`、`test_dependencies.py`、`test_review_2112.py`、`test_runtime.py` |
| TD-P0-04 | `service-monitor`：探测及能力查询后复核绑定、配置代次、状态转换和历史记录；禁用、删除重建、停机、过时告警取消。已经进入 SMTP 的操作不能撤销。 | `test_service_monitor.py` |
| TD-P0-05 | `dock_manager.py`、`service-monitor`、`mail-delivery`、`automation-workspace`：更新预约和业务调用计数保护；慢 SMTP 延期且未调用停机，结束后可更新，下载及发信不占互斥锁。 | `test_manager.py`、`test_collection_rollover.py`、`test_service_monitor.py`、`test_mail_recovery.py` |
| TD-P0-06 | `mail-delivery`、工作台及三个通知消费者：临时拒绝可重试，永久拒绝终止，首次认证失败停止批次。部分投递和提交后失联不重放；错误不暴露响应或地址。 | `test_mail_recovery.py`、`test_collection_rollover.py`、`test_game_updates.py`、`test_genshin_events.py`、`test_starrail_codes.py` |
| TD4-01 | `mail-delivery/storage.py`：事务认领和条件完成，含首次 5 次、30 分钟起指数退避至 6 小时、48 小时 TTL、终态正文 30 天后清理。保留防重键、冻结快照和独立补信。 | `test_mail_recovery.py`、`test_daily_aggregation.py`、`test_collection_rollover.py`、`test_modular_storage.py` |
| TD4-02 | `mail-delivery/smtp_transport.py`、`notifications.py`：单封从 DNS 到 QUIT 共用单调时钟 8 秒预算；仅解析可在超时后结束，解析线程不持有邮件和 SMTP 连接。脚本化多行响应、分段读写、TLS、AUTH、DATA 和 QUIT 验证提交边界。 | `test_mail_recovery.py` |
| TD-P0-02 | `skland-sign`、`skland-account`：安全失败结果、目标与计划原子提交，故障注入验证回滚和预约释放；请求期间可获取操作锁，不重抽排期或重置额度。 | `test_sign_retry.py`、`test_schedule_handoff.py`、`test_plugin_guard_recovery.py`、`test_skland.py` |
| TD-P0-03 | `skland-sign`：外部成功而本地写入异常时，条件补偿或进程内隔离；同进程解锁后收敛，签到只调用一次，已提交成功不覆盖，只读查询不补写。 | `test_skland.py`、`test_sign_retry.py` |

## 双审与复核

DeepSeek、Qwen 独立只读审查，主流程复核并补修。除矩阵所列外，重点覆盖以下边界：

- 使用项目现有 `mail-delivery 1.3.13` 包复现日报位置写入列数错误，验证正常停机、回退入队、再次升级保持原预算及新任务可认领。正常停机事务临时保留 `signin_budget`，重新启动后并回；异常掉电后直接换旧版不在该用例范围。上线前按 D06 停写备份。
- SMTP `454`、`535` 不切换机制掩盖首次拒绝；结果落库异常也不能重开本批认证。`504` 机制不支持可继续协商。监控同状态复测不误取消，离开再返回原状态也不补发过时告警，停机先发布信号。
- 旧字节码阻止启动时提供显式修复；补查本地及随附索引、迁移桥接入口和两端文件；记录运行状态失败仍归还调用计数。
- 森空岛恢复事务包含批次中断。只在获得完整快照后清理已失效的目标，暂时不可用退避 60 秒，不消耗额度，不修改原排期。

架构取舍见 [D16–D20](DECISIONS.md)。实际投递、自然签到、生产升级和登录后浏览器交互未验证。

| 优先级 | 触发条件与复核结果 | 源码坐标（相对 `project/`） |
| --- | --- | --- |
| 高 | 旧缓存残留字节码：复现拒启，实测停用后从可信原包修复，运行中拒绝替换。 | `module_runtime.py:741`、`:808` |
| 高 | 旧版六值日报入队：复现列数错误，实测停机回退和再次升级。 | `modules_src/mail-delivery/storage.py:68` |
| 高 | 多 AUTH 机制：复现拒绝后仍继续认证，实测首次拒绝后无第二条 AUTH、无 MAIL。 | `modules_src/mail-delivery/notifications.py:189` |
| 高 | 能力查询期间状态变化：实测恢复、反复变化均取消旧告警。 | `modules_src/service-monitor/service.py:222` |
| 高 | 旧桥接文件缺失：复现迁移误报，实测现已拒绝；迁移两端路径通过代码复核。 | `scripts/migrate_plugin_data.py:35`、`:100` |
| 高 | 角色写失败后批次中断也失败：实测故障注入整笔回滚，解除后关闭自动签到仍可收敛。 | `modules_src/skland-sign/storage.py:112`、`modules_src/skland-sign/service.py:106` |
| 高 | 补偿到期后目标被删除、游戏被禁用或账号暂不可用：实测清理和退避，不重复认领。 | `modules_src/skland-sign/storage.py:133` |
| 中 | 索引或迁移路径被替换：复核文件身份和目录校验共用入口；重解析属性、断链、描述符不匹配已测。 | `plugin_storage.py:46`、`:67`、`module_runtime.py:471` |
| 中 | 停机撞上 SQLite 写锁：实测锁内等待有界且停机信号先发。 | `modules_src/service-monitor/service.py:80`、`:281` |
| 中 | 认证失败后回写异常：复现短路信号丢失，实测仍结束批次且日志脱敏。 | `modules_src/mail-delivery/notifications.py:262` |
| 中 | 旧版新增兑换码创建时间缺失：实测再升级后仍能认领。 | `modules_src/mail-delivery/storage.py:59` |
| 中 | 运行记录路径失败：复现未归还调用计数，实测仍返回原结果、归还计数。 | `module_runtime.py:1211` |

## 验收结果

- Windows，Python 3.12.3。原解释器目录受本次执行环境限制，验证临时使用项目内同版本解释器及已有虚拟环境依赖。定向测试通过项目脚本逐文件串行执行。
- `.\.venv\Scripts\python.exe -X utf8 -B .\project\scripts\build_catalog.py` 成功。重建后日报、包布局、三个邮件消费者和运行时 6 个文件共 117 项通过；框架和三个插件改动的 JS 文件通过 `node --check`。
- 首轮全量 490 通过、2 失败、2 跳过。修正 `test_audit_runtime.py` 的受保护文件读取模拟、`test_sign_presentation.py` 的包加载方式，保留原读取上限与旧数据展示断言。`.\scripts\run-regression.ps1 -LastFailed` 复跑 2 项通过。
- 最终 `.\scripts\run-regression.ps1`：**PASS，492 通过、0 失败、2 跳过，77.95 秒**。含 `project/app.py --help` 和候选安装包构建及源码一致性检查。候选包由回归脚本在临时目录构建，不是发布产物。
- 跳过 1：`tests/test_review_2112.py:225`，重开插件数据库、登录和会话文件后修复 POSIX 权限位，Windows 不适用。
- 跳过 2：`tests/test_review_2112.py:271`，私有文件创建及既有权限修复依赖 POSIX `umask` 与模式位，Windows 不适用。
