# TaskDock 2.6.1 发布与部署

2026-12-07 发布至 `2463741024/taskdock-modules`。远端 `main` 与标签 `framework-v2.6.1` 均指向 `944afa1c40844bb2c6f023c65b59b4cbe29bdd02`。提交包含框架源码部署包、13 个配套插件以及目录和 README。13 个新包统一要求框架 `2.6.1`，此前 79 个目录条目保留。

[本地正式部署包](../artifacts/releases/taskdock-redeploy-2.6.1.tar.gz)的 SHA-256 为 `587c85c9e43554c17634e6ebc5decd9f991bcb01a54c32ceb1c03156869e574e`。私有插件与生产数据仅保存在 NAS。

## 验收

- Windows 整改基线回归 361 项通过、1 项跳过。最终重包限定了最低框架版本，逐包验证源码、清单、依赖和摘要。
- Linux Docker 隔离验收使用停写副本，关闭容器网络。11 个原有公开插件离线更新，私有插件 `1.1.0` 及本地运行环境保留。12 个已安装插件全部激活，13 个 SQLite 库通过 `quick_check`，AI 账号、签到记录和历史条数与冷副本一致。
- 生产切换使用新的停写备份和目标卷。`taskdock` 为 `healthy`，重启计数为 0，12 个原插件均启用，13 个 SQLite 库复查通过。Windows 请求 `/health` 得到 HTTP 200 且 `degraded=false`，未登录入口跳转至登录页，登录页返回 200。
- 真实账号登录、验证码挑战、跨日签到、兑换、SMTP 投递及生产 HTTPS 尚未实测。断网隔离时，后台访问远程更新源报告降级。关闭后台更新后，插件运行和健康检查均正常。

## 上线后观察

2026-12-07 23:09（UTC+8）复查。生产容器从当日 17:47 启动后持续健康，重启计数为 0。Windows 局域网直连 `/health` 返回 `ok=true`、`degraded=false`。

- **原神兑换**。自动扫描设置为每天 21:00。切换前冷备份的排期游标是 `2026-12-06`，生产库已推进至 `2026-12-07`，确认上线后当日定时扫描已走完。上线后未新增兑换码记录，实际兑换提交仍待有新码时验证。下一次跨日扫描排在 2026-12-08 21:00。
- **米游社签到**。自动签到已开启，当天批次已有完成记录，上线后未写入新签到结果。下一次自然排期为 2026-12-08 10:00–11:00（配置 10:30，前后抖动 30 分钟）。
- **邮件**。12 月 6 日、7 日各保留一条已发送的签到日报记录。上线后未出现新的签到日报或兑换邮件投递尝试，SMTP 验收需等新的投递事件。

本轮使用只读 SQL 核对排期和状态，未触发签到、兑换或邮件。

## 生产与回退

| 项目 | 当前版本 | 回退版本 |
| --- | --- | --- |
| 容器 | `taskdock` | `taskdock-rollback-216`，已停止 |
| 镜像 | `taskdock:2.6.1-release` | `taskdock:2.1.16` |
| 卷 | `taskdock_taskdock-data-redeploy-2.6.1` | `taskdock_taskdock-data-ui-2.1.16` |
| Compose | `taskdock261` 项目的 `compose-2.6.1.yaml` | 原 `taskdock` 项目的 `compose.yaml` |

两个 Compose 文件均在 NAS 的 `/vol1/1000/Docker/TaskDock`。切换前的独立停写备份位于 `/vol1/1000/Docker/.taskdock-redeploy-2.6.1.o2XaJz/production-cold-volume`。新实例使用同一部署目录下的 `release-catalog`。

需要回退时在 NAS 执行以下命令。旧卷保留在切换时点。新版本上线后新增的业务数据留在新卷中，回退不会自动合并。

```sh
cd /vol1/1000/Docker/TaskDock
docker compose -p taskdock261 -f compose-2.6.1.yaml stop taskdock
docker rename taskdock taskdock-261-stopped
docker rename taskdock-rollback-216 taskdock
docker start taskdock
docker inspect --format '{{.Config.Image}} {{.State.Health.Status}}' taskdock
```

回退后从 LAN 核对 `/health` 和登录页，并在 NAS 核对数据卷挂载。
