# TaskDock 表单与容器日志修复

2026-12-11（UTC+8）上线 `taskdock:2.7.1-log-ui-20261211`，保留框架 `2.7.1`。本次发布目标为 NAS。[本地发布包](../artifacts/releases/taskdock-log-ui-nas-20261211.tar.gz)

| 插件 | NAS 版本 |
| --- | --- |
| `automation-workspace` | `1.4.14` |
| `service-monitor` | `1.0.4` |
| `ai-checkin` | `1.5.4` |
| `miyoushe-captcha` | `1.1.3` |

宿主和工作台采用柔和的表单填充和边框，并提高占位文字对比度。工作台的「立即兑换」跨列，服务监控采用中文单列卡片。保留指定的深色默认边框 `#3c4043`，它与输入底色 `#242628` 的对比度约为 1.45:1。

AI 签到修复已解压的正文被 HTTPX 二次解压的问题。生产 HTTPX `0.28.1` 默认宣告 `gzip, deflate`。损坏或未知压缩格式仍报错，原请求只发送一次。验证码插件仅过滤保活线程的 HTTPX INFO 日志，保留预热流程和 WARNING 日志。

## 验证

两位 DeepSeek 分别实现前端与日志修复，第三位做只读复核。Windows `.venv` 定向测试 15 项通过，包括正常 gzip、损坏 gzip 不重放 POST 和未知编码用例。

NAS 断网副本中 13 个 SQLite 库通过 `quick_check`，原 14 个插件保持启用，验证了中文单列服务监控页面和宿主样式。切换后容器内和 Windows 局域网的 `/health` 均返回 `ok=true`、`degraded=false`，Windows 从生产读取新版 CSS 返回 HTTP 200。

部署前、后各观察三分钟。AI 排期 `DecodingError` 和验证码 `gt=keepalive` 的 `403 Forbidden` INFO 均从 6 次降为 0 次。新容器为 `healthy`，重启 0 次。真实账号的完整签到结果和登录后的浏览器交互尚未验证。

## 回退

冷备目录为 `/root/taskdock-log-ui-20261211-prod/production-cold-backup`。旧生产卷 `taskdock_taskdock-data-theme-20261211-final` 和已停止的旧容器 `taskdock-rollback-theme-20261211` 保留。当前生产卷为 `taskdock_taskdock-data-log-ui-20261211`。

回退前停写并保留新卷中上线后新增的数据，再恢复旧容器并从 Windows 验证健康入口。

```sh
cd /vol1/1000/Docker/TaskDock
docker compose -p taskdock271logui -f compose-2.7.0.yaml -f compose-2.7.1.override.yaml -f compose-2.7.1-log-ui-20261211.override.yaml stop taskdock
docker rename taskdock taskdock-log-ui-20261211-stopped
docker rename taskdock-rollback-theme-20261211 taskdock
docker start taskdock
docker inspect --format '{{.Config.Image}} {{.State.Health.Status}}' taskdock
```
