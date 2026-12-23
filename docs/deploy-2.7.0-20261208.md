# TaskDock 2.7.0 生产部署与回退

2026-12-08 21:50（UTC+8）在 NAS 切换生产实例。使用本地验收通过的候选归档，SHA-256 为 `2f11acc5b91191928b699559b586e868b02f899dd06aa8bb3e5a3c39d473b306`。[候选包](../artifacts/releases/taskdock-redeploy-2.7.0-candidate-2026-12-08.tar.gz)

GitHub `main` 和 `framework-v2.7.0` 已读回并确认指向 `13d69066bc91126ad7c1c4f55efb09e671274ab7`。发布提交保留 92 条旧目录记录，增加 6 个新版插件包，框架归档与 NAS 构建所用候选包相同。交付沿用已有的框架标签和仓库内构建产物，未创建独立 Release 对象。[提交](https://github.com/2463741024/taskdock-modules/commit/13d69066bc91126ad7c1c4f55efb09e671274ab7) · [标签](https://github.com/2463741024/taskdock-modules/tree/framework-v2.7.0) · [带标签的部署包](https://github.com/2463741024/taskdock-modules/blob/framework-v2.7.0/framework/2.7.0/taskdock-redeploy-2.7.0.tar.gz)

## 备份与切换

| 项目 | 位置或名称 |
| --- | --- |
| 最终停写数据备份 | `/vol1/1000/Docker/.taskdock-redeploy-2.7.0.sp6YNZ3A/production-cold-backup/data-pre-cutover.tar` |
| 同目录的旧镜像及 Compose 备份 | `taskdock-2.6.1-image.tar`、`compose-2.6.1.yaml` |
| 回退容器及原卷 | `taskdock-rollback-261`（已停止）、`taskdock_taskdock-data-redeploy-2.6.1` |
| 生产容器及镜像 | `taskdock`、`taskdock:2.7.0-release` |
| 生产数据卷 | `taskdock_taskdock-data-redeploy-2.7.0-prod` |
| 生产 Compose | `/vol1/1000/Docker/TaskDock/compose-2.7.0.yaml`，项目 `taskdock270` |

停机后将完整业务卷打包，与原卷逐文件比较。恢复至新卷后再次核对归档，随后离线升级 AI 签到、自动化工作台及森空岛签到。第一次试切因 NAS 宿主机访问自身发布端口超时而回退，旧版在同一路径也超时。第二次在离线工具阶段中止并恢复旧版。最终切换重新备份，以容器内部和 Windows 客户端两处验证服务。首次试切曾短时写入的可能性仍在，相应卷 `taskdock_taskdock-data-redeploy-2.7.0` 留存。

## 验收

- Linux Docker 断网副本保留原有 12 个插件的启用状态和原有业务表行数。既有米游社、森空岛、AI 签到、邮件和网页监控随整卷迁移。RSS 原先无安装及业务库，`feed-subscriptions 1.0.6` 继续由目录按需提供。
- 断网副本激活 15 个插件，插件目录及 `service-monitor 1.0.2`、`ai-summarizer 1.0.1`、`genshin-notes 1.1.1` 页面返回 HTTP 200。米游社、森空岛及 AI 签到均返回排期条目。
- 生产容器 `healthy`、重启 0 次、15 个插件已启用，13 个 SQLite 库通过 `quick_check`。Windows 局域网访问 `/health` 返回 200，`ok=true`、`degraded=false`，未登录访问插件目录跳转至 200 的登录页。
- 生产 MCP 保持关闭，Ollama 白名单和服务监控目标均未配置。验收未手动触发账号、兑换或 SMTP 操作。生产日志未见 ERROR、CRITICAL 或 traceback，AI 签到排期仍出现旧版已有的 `DecodingError`，其自然任务结果尚待观察。

## 仍待观察

观察自然签到、兑换扫描与实际兑换、验证码挑战、真实便笺和自然 SMTP 投递。生产 HTTPS、服务监控目标和实际 Ollama 需在相应功能启用时验证。

## 回退

停机切回前保存 `2.7.0` 卷新增的数据。原卷保留切换时点内容。回退不会自动合并新数据。

```sh
cd /vol1/1000/Docker/TaskDock
docker compose -p taskdock270 -f compose-2.7.0.yaml stop taskdock
docker rename taskdock taskdock-270-stopped
docker rename taskdock-rollback-261 taskdock
docker start taskdock
docker inspect --format '{{.Config.Image}} {{.State.Health.Status}} {{.RestartCount}}' taskdock
```

回退后从 Windows 局域网核对 `/health` 和登录页，并核对 `/data` 挂载。
