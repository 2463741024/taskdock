# TaskDock 2.4.1 双模型审查与整改

2026-12-07。OpenCode 的 DeepSeek V4.1 Flash 1017 与 Qwen4 Max 分别审查了脱敏快照。原始输出留在 [DeepSeek 记录](../../artifacts/reviews/TaskDock-2.4.1-deepseek-review.jsonl) 和 [Qwen 记录](../../artifacts/reviews/TaskDock-2.4.1-qwen-review.jsonl)。下方结论均按正式源码复核。本轮按要求暂缓测试和打包。

| 事项 | 源码处理 | 集中验收 |
| --- | --- | --- |
| ZCode 活动 ID 被权益实例 ID 覆盖 | 分开使用两个变量，提交和账本继续引用活动 ID。[平台适配](../../project/modules_src/ai-checkin/platforms.py) | 用已有权益的合成账号领取另一个活动，核对账本和请求中的 ID。 |
| AI 提交后授权或业务异常返回状态不一致 | 已提交的异常保持待核实，业务异常响应与账本状态一致。授权失效仍提示重新授权。[AI 服务](../../project/modules_src/ai-checkin/service.py) | 核对待核实、恢复授权和停止后继续查询，确保不重复领取。 |
| CodeArts 领取和确认之间中断 | 持久保存活动 ID 及确认尝试标记，只在平台显示已领取且未尝试确认时补确认。已尝试确认的活动继续查询结果。[平台适配](../../project/modules_src/ai-checkin/platforms.py) | 分别模拟领取后中断、确认前中断、确认回执丢失。 |
| AI 协作停止及耗时 | 停止信号传至 HTTP 请求和调度循环。请求共享命令时间预算，写入竞争有限时等待。[平台请求](../../project/modules_src/ai-checkin/platform_http.py) | 模拟慢响应、停止超时与重试，检查进行中记录和全局管理状态。 |
| AI 业务备份恢复 | 启动时检查必要表、列与账号密钥配对。轮转扫描当前格式的孤立密钥文件。[AI 存储](../../project/modules_src/ai-checkin/storage.py) | 验证错配密钥、缺表和缺列时明确报错，核对合法数据恢复及备份中断。 |
| 无 Node 的镜像 | 旧 AI 包与声明了 Node 依赖的包在缺少对应运行时的环境给出具体错误。[框架入口](../../project/module_runtime.py) | 在最终 Linux 镜像分别验证旧包拒绝与 Python AI 包正常安装。 |
| 界面轮询与监控任务竞争 | 工作台状态及 AI 轮询在隐藏时暂停，并合并同时发起的同类查询。网页监控后台遇到锁竞争时延期。[工作台页面](../../project/modules_src/automation-workspace/static/app.js) · [监控服务](../../project/modules_src/webpage-monitor/service.py) | 验证前台恢复刷新、慢响应及手动检查与后台检查交错。 |

DeepSeek 的工作台更新自锁判断未获源码支持。实际 `update_guard` 在 `yield` 前退出内部 `ExitStack`，只保留维护标记。把守卫内停止工作台纳入集中验收。[工作台守卫](../../project/modules_src/automation-workspace/__init__.py#L28)

合成与部署待核事项包括 AI 日报在非 UTC+8 工作台的业务日对齐、Trae 设备已签到的实际返回、其他插件页的后台轮询、HTTPS 子应用 Cookie、启动包和目录选择、停机预期及宿主目录查询耗时。旧工作台仍集中存放的业务数据在停写副本上明确归属，按新卷恢复流程验收。[集中部署计划](taskdock_2_3_6_execution.md)
