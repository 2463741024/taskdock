# TaskDock 2.8.0 生产部署与回退记录

2026-12-12（UTC+8）将 NAS 生产更新至 `taskdock:2.8.0-20261212`（并打标签 `taskdock:2.8.0`），整合 **D-2（管理页自恢复与局部故障隔离）** 与 **D-1（自治调度健康度与故障可观测性）**。[本地部署包](../artifacts/releases/taskdock-redeploy-2.8.0.tar.gz) SHA-256 为 `b8aaae153c2eb6003d29928b50a16490a8bc1bbb01ba417994ccc887cde96820`。

GitHub 私有仓库 `2463741024/taskdock-modules` `main` 已推送提交 `e6c094a` 与标签 `framework-v2.8.0`，包含框架 `2.8.0` 全新部署包及 11 个配套插件最新稳定包（不含验证码识别包 `miyoushe-captcha`）。

| 同步条目 | 版本 | 说明 |
| --- | --- | --- |
| TaskDock 宿主框架 | `2.8.0` | D-2 分区自恢复 + D-1 纯内存调度健康观测 |
| `automation-workspace` | `1.4.14` | 同步至最新稳定包（NAS 启用） |
| `ai-checkin` | `1.5.4` | 同步至最新稳定包（NAS 启用） |
| `ai-summarizer` | `1.0.3` | 同步至最新稳定包（NAS 保持停用） |
| `game-updates` | `1.0.10` | 同步至最新稳定包（NAS 启用） |
| `genshin-events` | `1.0.14` | 同步至最新稳定包（NAS 启用） |
| `genshin-redeem` | `1.1.10` | 同步至最新稳定包（NAS 启用） |
| `mail-delivery` | `1.3.13` | 同步至最新稳定包（NAS 启用） |
| `miyoushe-account` | `1.1.4` | 同步至最新稳定包（NAS 启用） |
| `miyoushe-sign` | `1.3.7` | 同步至最新稳定包（NAS 启用） |
| `service-monitor` | `1.0.4` | 同步至最新稳定包（NAS 启用） |
| `skland-sign` | `1.3.8` | 同步至最新稳定包（NAS 启用） |

## 备份与切换

| 项目 | 位置或名称 |
| --- | --- |
| 冷备份目录 | `/root/taskdock-2.8.0-20261212/production-cold-backup/data-pre-cutover-20261212.tar`（1.7 GiB） |
| 保留旧镜像与回退容器 | `taskdock:2.7.1-log-ui-20261211`、`taskdock-rollback-log-ui-20261211`（已停止） |
| 旧生产卷（保留未改） | `taskdock_taskdock-data-log-ui-20261211` |
| 新生产卷 | `taskdock_taskdock-data-2.8.0-20261212` |
| 生产 Compose | 项目 `taskdock280`，`compose-2.7.0.yaml` + `compose-2.7.1.override.yaml` + `compose-2.8.0-20261212.override.yaml` |

## 验收结果

- **本地发版前验收**：`scripts/run-regression.ps1` `PASS | passed 404 | failed 0 | skipped 1`；Playwright `ui_resilience.cjs`（8/8）、`ui_scheduler_health.cjs`（3/3）、`ui_smoke.cjs`（18/18）全绿。
- **冷备与存储校验**：新卷 `15` 个 SQLite 数据库全部通过 `PRAGMA quick_check`；`15` 个已安装插件中 `14` 个启用、`ai-summarizer` 保持停用。
- **断网隔离副本校验**：在临时副本卷与 `--network none` 隔离容器中验证 `/health` 返回 `ok=true`；鉴权后 `GET /api/scheduler-health` 返回 `200`（`Cache-Control: no-store`），覆盖 `ai-checkin`、`genshin-redeem`、`miyoushe-sign`（均 `idle`、`errs=0`、`err_type=None`）；`/api/modules` 返回 ETag 且 `If-None-Match` 命中 `304`。临时验证容器与副本卷已清理。
- **生产切换与 3 分钟观测**：容器 `taskdock` 状态 `healthy`，重启 `0` 次；容器内与 Windows 局域网 `/health` 均返回 `200`（`{"degraded":false,"ok":true}`），新版 `resilience.js?v=2.8.0` / `app.js?v=2.8.0` 可达，未登录 `GET /api/scheduler-health` 返回 `401`。上线后 3 分钟日志未见 `DecodingError`、`gt=keepalive` 噪音、异常堆栈或 `ERROR`/`CRITICAL`。真实账号后续自然签到、兑换与 SMTP 投递继续观察。

## 回退

回退前先停写并保留新卷中上线后新增数据，再切回旧容器并验证健康入口：

```sh
cd /vol1/1000/Docker/TaskDock
docker compose -p taskdock280 -f compose-2.7.0.yaml -f compose-2.7.1.override.yaml -f compose-2.8.0-20261212.override.yaml stop taskdock
docker rename taskdock taskdock-2.8.0-20261212-stopped
docker rename taskdock-rollback-log-ui-20261211 taskdock
docker start taskdock
docker inspect --format '{{.Config.Image}} {{.State.Health.Status}} {{.RestartCount}}' taskdock
```
