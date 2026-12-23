# TaskDock 2.7.0 可选更新

2026-12-08 的本地候选包含框架及 15 个维护中的插件，已纳入下文「复审五项修复」。[全新部署候选包](../artifacts/releases/taskdock-redeploy-2.7.0-candidate-2026-12-08.tar.gz)

| 功能 | 使用方式 |
| --- | --- |
| 服务可用性与 TLS 证书监控 `1.0.2` | 安装并启用 `service-monitor`。部署时把 `TASKDOCK_SERVICE_MONITOR_TARGETS` 设为由完整目标 URL 映射到固定 IP 的 JSON 对象，再从插件页选择目标。探测使用 HTTP `HEAD`。HTTPS 验证主机名和系统信任链，并保存证书到期时间。自动检查和 SMTP 状态变化通知可分别启用。 |
| 米游社实时便笺 `1.1.1` | 安装或更新 `genshin-notes`，沿用已配置的 `miyoushe-account`（`>=1.1.3,<2.0.0`）。同一页面显示国服原神树脂、星穹铁道开拓力及绝区零电量和预计回满时间。既有原神提醒设置保持有效。 |
| 只读 MCP | 启动框架时传入 `--mcp-port 8792`，并通过部署环境独立配置 `TASKDOCK_MCP_TOKEN`。客户端连接 `http://127.0.0.1:8792/mcp`，通过 Bearer 授权调用 `taskdock_status`。未指定端口时保持关闭。 |
| AI 文本摘要 `1.0.1` | 安装并启用 `ai-summarizer`。默认在 TaskDock 内生成摘录。部署明确配置模型白名单后，用户可逐次授权将完整原文交给回环 Ollama。模型不可用时返回摘录。 |

## 部署配置

- 服务监控默认没有已准许的目标。配置由部署人员维护，可用 `{"https://service.example.test/health":"192.168.1.10"}` 作为格式示例。目标应支持 `HEAD`，且健康响应为 `2xx`。SMTP 使用既有邮件插件和默认收件人。
- 同一 URL 改绑 IP 后，监控保留历史并重新建立当前状态和排期。邮件同时只允许一条发送尝试。遇到重叠通知会标记为跳过。停用时尚未完成的发送记为不确定，已开始的 SMTP 请求仍可能完成。
- `genshin-notes 1.1.1` 保留原神旧表结构，星铁和绝区零另存。曾试装 `1.1.0` 的卷应先启动 `1.1.1` 完成迁移，再同卷回退 `1.0.3`。生产恢复按部署记录保留升级前备份。
- MCP 使用独立的 IPv4 回环监听。令牌格式为 32 至 256 位 URL 安全字符。Docker 内部的回环连接需要在同一网络命名空间发起，宿主管理端口继续提供原有界面。
- Ollama 摘要通过 `TASKDOCK_AI_SUMMARIZER_LOCAL_MODELS` 配置逗号分隔的本地模型名。部署人员需关闭 Ollama 云功能并限制其出站访问。TaskDock 无法核验这两项控制。
- 可选插件由插件管理页安装。`2.7.0` 生产状态、Linux Docker 验收及回退见[部署与回退](deploy-2.7.0-20261208.md)。

## 初版验收

- Windows Python 回归共 382 项，381 项通过、1 项跳过。[回归日志](../build/2.7.0-validation/python-regression.log)
- 最终归档校验通过。15 个插件包与目录摘要一致，MCP 模块已列入 Docker 构建上下文。
- 使用候选包解包并安装 `miyoushe-account`、`genshin-notes`、`service-monitor`、`ai-summarizer`。四个插件启动成功，Waitress 回环监听通过 MCP 握手与状态查询。
- Edge 验证监控目标保存、AI 摘录和合成的三款游戏便笺展示。三个插件页面分别检查 390px 和 1280px 宽度。
- 真实游戏账号、生产服务探测、证书与 SMTP、实际 Ollama 模型和 Linux Docker 待对应环境验收。

## 审查修复版验收

- Windows Python 全量回归 391 项，390 通过、1 跳过。覆盖三游戏便笺回退写入、逐角色采样、监控改绑和模拟慢 SMTP、摘要授权、MCP 协议校验和跨日排期。[回归日志](../build/2.7.0-validation/python-review-fixes-verified.log)
- 本地修复包包含 15 个插件，打包器核对了目录摘要及 ZIP 内源码。完整和增量 Dockerfile 都复制 `status_mcp.py`，回归测试验证了两套构建输入。
- 修复包 SHA-256 为 `46edc657fb5107d47966d553bb18b30506fd36ef2b8073eb1965091364319e49`。

## 复审五项修复（先修后审）

DeepSeek 单路修复、Qwen 只读复核、DeepSeek 补修一轮。原审查 #2（服务监控停用与发信的锁/并发逻辑）按用户要求跳过，`service-monitor/service.py` 与修复前逐字节一致。

- **#1 MCP 只读**：低版本插件检查不再写入或裁剪工作台活动表；测试核对查询前后全部 251 条记录。
- **#3 日报缓存隔离**：补发前一天日报不覆盖当天 AI 签到排期缓存。
- **#4 森空岛中断补跑**：中断后先恢复当天未访问角色，再按持久化到期时间重试明确失败目标；重试额度与首个目标的 `running` 记录同事务提交，账号读取失败或认领回滚不消耗额度；提交后中断的目标转为待核实，当天不再自动重试。空闲轮询在锁外预判、锁内复核。
- **#5 MCP 解码兜底**：JSON 解码 `RecursionError` 返回 HTTP 400 与 JSON-RPC `-32700`。
- **#6 探测跳过 1xx**：连续 `1xx` 状态行及其响应头被跳过，以最终状态判定；沿用 5 秒总期限与 512 字节读取上限。

本阶段的定向回归使用项目 `.venv` 和 `scripts/run-regression.ps1 -Target`。首轮六组共 56 项通过。补修后 `test_sign_retry.py` 10 项、`test_schedule_handoff.py` 6 项、`test_skland.py` 15 项，共 31 项通过，0 失败、0 跳过。

本轮改动涉及 `status_mcp.py`、`automation-workspace/app.py`、`ai-checkin/__init__.py`、`skland-sign/{service,storage}.py` 和 `service-monitor/probe.py`。回归覆盖见 `test_status_mcp.py`、`test_ai_python.py`、`test_schedule_handoff.py`、`test_sign_retry.py` 和 `test_service_monitor.py`。

## 2026-12-08 本地候选验收

- 插件目录已重建。递增了 `ai-checkin 1.5.2`、`automation-workspace 1.4.11`、`service-monitor 1.0.2` 和 `skland-sign 1.3.6`。
- 从新归档读回校验，15 个插件 ZIP 的 SHA-256 均与目录一致，ZIP 内文件逐字节匹配当前源码。随附工作台包与主目录一致。`status_mcp.py`、`Dockerfile` 和 `Dockerfile.upgrade` 逐字节匹配当前源码。
- 候选归档 SHA-256 为 `2f11acc5b91191928b699559b586e868b02f899dd06aa8bb3e5a3c39d473b306`。
- Windows 项目 `.venv` 同步完成一次全量回归，396 通过、0 失败、1 跳过。框架入口和候选包构建检查均通过。回归入口已排除 `tests/output/` 内的历史审查副本。[回归日志](../build/2.7.0-validation/python-candidate-2026-12-08.log)
- Linux Docker 恢复和上线验收见[部署记录](deploy-2.7.0-20261208.md#验收)。真实账号和验证码挑战、生产服务和 HTTPS/TLS 证书、SMTP 投递与本地 Ollama 模型仍待实际场景验证。
