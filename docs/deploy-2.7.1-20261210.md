# TaskDock 2.7.1 生产部署与回退

2026-12-10（UTC+8）将 NAS 更新至 `taskdock:2.7.1-release`。本地[部署包](../artifacts/releases/taskdock-redeploy-2.7.1.tar.gz)与 NAS 所用文件一致，SHA-256 为 `daf00bf87b48666b06b2e7da9c194a9c0ce59f960903df51120a485479111e6b`。

GitHub `main` 的[插件发布提交](https://github.com/2463741024/taskdock-modules/commit/1021c6bef67548f460bbfaa1bc57dfe4e0f3bb89)已读回。此次同步五个插件包、目录和说明，保留 98 条历史记录。框架 `2.7.1` 归档在本地和 NAS。

| 插件 | 生产与 GitHub 版本 | NAS 状态 |
| --- | --- | --- |
| 自动化工作台 | `1.4.12` | 启用 |
| 原神活动通知 | `1.0.13` | 启用 |
| 游戏版本提醒 | `1.0.9` | 启用 |
| 森空岛签到 | `1.3.7` | 启用 |
| AI 文本摘要 | `1.0.2` | 沿用停用状态 |

原神活动通知、游戏版本提醒和森空岛签到使用框架 `2.7.1` 的视图切换脚本。候选包及生产沿用线上 `service-monitor 1.0.2`。

## 备份与切换

| 项目 | 位置或名称 |
| --- | --- |
| 冷备份目录 | `/vol1/1000/Docker/.taskdock-redeploy-2.7.1.cjeklp8o/production-cold-backup` |
| 旧卷、镜像、Compose 备份 | `data-pre-cutover.tar`、`taskdock-2.7.0-image.tar`、`compose-2.7.0.yaml` |
| 回退容器及原卷 | `taskdock-rollback-270`（已停止）、`taskdock_taskdock-data-redeploy-2.7.0-prod` |
| 生产容器及数据卷 | `taskdock`、`taskdock_taskdock-data-redeploy-2.7.1-prod` |
| 生产 Compose | 项目 `taskdock271`，基准 `compose-2.7.0.yaml` 加 `compose-2.7.1.override.yaml` |

停写归档通过原卷与新卷两次逐文件对照。在断网环境升级新卷上的五个插件，核对其余已安装包摘要和所有启停状态，并通过 15 个 SQLite 库的 `quick_check`。切换前用断网容器验证 `/health`、14 个活跃插件和新版 UI 资源。

## 验收

- Windows `.venv` 定向测试 13 项和 15 个子测试通过。
- 生产容器 `healthy`，重启 0 次。生产卷读回 15 个已安装插件、14 个启用，五个版本匹配发布目录。
- Windows 局域网 `/health` 返回 200、`ok=true`、`degraded=false`，新版公共脚本与匿名登录入口可达。
- 启动日志未见 ERROR、CRITICAL 或 traceback，仍有旧版已有的 AI 签到排期 `DecodingError`。浏览器实际交互、自然签到、兑换和 SMTP 投递尚待观察。

## 回退

回退前停写并备份 `2.7.1` 卷中上线后新增的数据。保留旧卷，切回原容器后检查局域网健康与 `/data` 挂载。

```sh
cd /vol1/1000/Docker/TaskDock
docker compose -p taskdock271 -f compose-2.7.0.yaml -f compose-2.7.1.override.yaml stop taskdock
docker rename taskdock taskdock-271-stopped
docker rename taskdock-rollback-270 taskdock
docker start taskdock
docker inspect --format '{{.Config.Image}} {{.State.Health.Status}} {{.RestartCount}}' taskdock
```
