# Wave B 本地验收记录

2026-12-16，TaskDock。Gate 1-A + Gate 2-A；仅项目本地生效，未提交、发布或部署。

## 01 基线与边界

保留 [Wave A](wave-a.md) 及 D07、D11、D14、D16、D17、D18。框架 2.8.0、插件 API 1。未访问发布副本、NAS 或生产，未发真实邮件或触发真实业务。未修改历史版本兼容性断言、独立验证沙箱 `verify.js`、登录表单导航或全局 SMTP 行为。

## 02 请求层

R41 TD-FE-P1-01、R42 FE-P2-1。[request.js](../project/static/request.js) 为主站和插件唯一传输入口；[resilience.js](../project/static/resilience.js) 保留原导出。插件模板按 `defer` 顺序加载。GET 8 秒，timeline/about 10 秒，写默认 30 秒，测试邮件 15 秒，上传、长管理操作及验证码配置 120 秒，星铁保留 8/12/30 秒预算，AI 可主动取消。

计时覆盖响应体；禁止跟随重定向。区分超时、主动取消、过期请求、HTTP、格式和会话错误。保留模块 ETag/304、FormData、DELETE、业务状态、合法的空调度健康映射。订阅导出检查 MIME 和内容，拒绝错误页。工作台将 AI 账号删除的空供应方返回值明确转成成功应答。

## 03 读写状态

R41。写超时标记结果未知，先解按钮与本地互斥再安排只读核对。安装共用在途读取，未知结果停止后续批次；只认服务器确认的运行状态。插件轮询完成后调度、失败退避至 60 秒，隐藏暂停，恢复可见或联网后允许安全 GET。一次性读取限制重试次数和有效期。扫码和授权状态 POST 仅在明确等待时继续，写入不自动重放。

## 04 停运插件

R43 FE-P2-2。[module_view](../project/app.py#L442) 未取得实例时 API 和非导航请求返回 503 `plugin_unavailable`，普通页面导航仍 302。未认领实例不释放；登录、同源、正常转发和请求计数保留。

## 05 测试邮件

R44 FE-P2-3。[进程常驻状态](../project/plugin_web.py#L8) 与[工作台发送入口](../project/modules_src/automation-workspace/app.py#L174) 共用非阻塞认领、运行标记和更新预约。执行中 409；尝试结束后单调时钟冷却 30 秒，429 含剩余秒数和 `Retry-After`。网络期间不占短锁，成功、失败、部分投递和待核实均冷却，不自动重发。主动停止或维护拒绝不计发送。

## 06 编辑保护

R45 FE-P2-4。主站按字段版本和请求序号回填，保留主题预览；依赖表单保存期间的新修改不被重建。验证码配置与运行统计分开刷新。工作台按 UID 保存编辑器和草稿版本，保留焦点与选区，退出编辑后应用最新快照。后台路由变化不静默销毁草稿。

## 07 会话联动

R46 FE-P2-5。仅 `401 login_required` 和 `403 plugin_session_expired` 触发联动。父页检查同源、窗口、类型、错误码、插件、路径和文档时间标识。登录失效保留路由，插件失效重载当前 iframe，保留平台参数及主题。相同文档去重，60 秒内重复失效提示手动恢复，未保存时不自动跳转。

## 08 本地验证

- DeepSeek、Qwen 并行只读复核，主流程核实并修正：后台导航丢稿、依赖表单迟到回填、旧文档消息、异常快照与写回执、安装状态读取、长周期退避、导出校验、确认对话框复用、测试邮件配置异常冷却。未放宽构建或一致性测试。
- `.venv` 启动器指向的用户目录解释器在当前权限下不可访问。使用本机 Python 3.12.14、项目 `.venv/Lib/site-packages` 和进程级 PowerShell 别名执行原脚本，临时目录指向项目 `.tmp/`，未修改虚拟环境或回归脚本。Node 24.22.3，Playwright 使用本机 Edge。
- 原 `scripts/run-regression.ps1 -Target` 串行通过：`test_collection_rollover.py` 15、`test_service_monitor.py` 22、`test_ai_summarizer.py` 7、`test_ui_resilience.py` 2、`test_runtime.py` 34、`test_daily_aggregation.py` 14，共 94。
- `node --check`：21 个非 vendor 业务 JS 与 `ui_resilience.cjs`、`ui_account_notes.cjs`、`ui_scheduler_health.cjs`、`ui_smoke.cjs`。`node --test tests/ui/test_resilience_unit.mjs` 15/15。
- 全量原脚本 PASS：497 通过、0 失败、2 跳过（Windows 不适用的两项 POSIX 权限测试），73.44 秒，含应用入口与候选包构建。只消费终端摘要。
- `dev_server.py --demo --demo-account --port 8796`，本地合成账号及拦截写入。`ui_resilience.cjs` 14 个流程通过，含慢 POST、超预算解锁且只发一次、首项未知中止批量、邮件与扫码超时、设置竞争、iframe 消息与草稿。`ui_account_notes.cjs` 通过，含取消、延迟保存、输入节点与选区、1440/760/390 宽度。`ui_scheduler_health.cjs` 3 个流程通过。演示进程已停止，端口已释放。
- 验证边界：并非 12 个插件全部真实业务交互。验证码引擎、AI 外部授权、真实投递、真实部署及旧框架独立升级未实测。`ui_smoke.cjs` 同步邮件读取失败模拟次数，只做语法检查。

## 09 本地目录

原 [build_catalog.py](../project/scripts/build_catalog.py) 重建 [catalog](../project/catalog/catalog.json)（20 个 ID、209 条版本）和 [bundled-catalog](../project/bundled-catalog/catalog.json)（工作台 1.4.16）。逐项核对目标版本、ZIP 存在和原 `framework.min` 未变化。

| 插件 | 本地版本 | 插件 | 本地版本 |
| --- | --- | --- | --- |
| automation-workspace | 1.4.16 | miyoushe-captcha | 1.1.4 |
| service-monitor | 1.0.6 | game-updates | 1.0.12 |
| genshin-events | 1.0.16 | genshin-notes | 1.1.2 |
| skland-account | 1.0.7 | skland-sign | 1.3.10 |
| webpage-monitor | 1.1.7 | feed-subscriptions | 1.0.7 |
| starrail-codes | 1.0.2 | ai-summarizer | 1.0.4 |

**Wave C 门禁**：不得独立发布上述本地包。统一升框架 2.8.1 时，提高依赖插件 `framework.min`，另增插件补丁号后重建，不得覆盖本轮 ZIP。不得把保留的旧最低版本视为对已发布旧框架的兼容证明。
