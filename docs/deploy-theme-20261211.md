# TaskDock 深色主题与 NAS 插件同步

2026-12-11（UTC+8）上线 `taskdock:2.7.1-theme-20261211`。宿主样式基于生产 `2.7.1` 镜像更新，插件目录保留已有版本。此次发布范围为 NAS。[本地发布包](../artifacts/releases/taskdock-theme-nas-20261211.tar.gz)

发布前从生产插件注册表 `/data/modules.sqlite3` 读回版本。已安装文件位于 `/data/packages`。上一轮五个插件已安装到 12 月 10 日发布的版本。服务监控源码已有中文标题和单列布局，生产仍加载英文 `1.0.2` 对应旧包。同版本内容不可覆盖已发布的包。本轮递增补丁版本并显式安装。验证码生产原版本是 `1.1.0`，本地目录已收录 `1.1.1`，因此发布 `1.1.2`。

| 插件 | 上线版本 |
| --- | --- |
| `service-monitor` | `1.0.3` |
| `genshin-events` | `1.0.14` |
| `game-updates` | `1.0.10` |
| `skland-sign` | `1.3.8` |
| `ai-summarizer` | `1.0.3`（保持停用） |
| `automation-workspace` | `1.4.13` |
| `ai-checkin` | `1.5.3` |
| `genshin-redeem` | `1.1.10` |
| `mail-delivery` | `1.3.13` |
| `miyoushe-account` | `1.1.4` |
| `miyoushe-sign` | `1.3.7` |
| `miyoushe-captcha` | `1.1.2` |

## 验证

独立只读审查发现浅色运行徽标、危险按钮悬停及输入框边界的对比度问题，已修正并数值复核。Windows 项目 `.venv` 定向测试 23 项、子测试 32 项通过。断网副本保留启停状态，13 个 `*.sqlite3` 库通过 `quick_check`，服务监控页面和 CSS 路由返回 200，中文标题和单列样式均匹配。

生产容器 `healthy`，重启 0 次，安装 15 个、启用 14 个，已安装包均匹配当前目录。Windows 局域网 `/health` 返回 `ok=true`、`degraded=false`，新版 CSS 可达。生产注册表和已安装插件文件均确认服务监控的标题和布局。带真实会话的浏览器验收及自然任务仍待验证。

验证码升级需要新版 Pillow，先在空白卷准备依赖，再导入断网副本。断网启动验证关闭远程目录后台刷新，联网切换后检查完整健康状态。NAS 不可经自身局域网地址访问发布端口，旧容器同样如此，局域网验收从 Windows 发起。

## 回退

冷备位于 `/root/taskdock-theme-releases/20261211-prod/production-cold-backup`，包含旧数据卷归档、旧镜像与 Compose 文件。当前卷为 `taskdock_taskdock-data-theme-20261211-final`，原卷 `taskdock_taskdock-data-redeploy-2.7.1-prod` 和已停止的 `taskdock-rollback-271` 保留。

另保留 `taskdock_taskdock-data-theme-20261211-live`，该卷在局域网自访问检查触发回退前短暂承载过生产，可能含该时段新增写入。

回退前停写并保留新卷内上线后新增的数据，然后恢复旧容器并从 Windows 验证健康入口。

```sh
cd /vol1/1000/Docker/TaskDock
docker compose -p taskdock271theme -f compose-2.7.0.yaml -f compose-2.7.1.override.yaml -f compose-2.7.1-theme-20261211-final.override.yaml stop taskdock
docker rename taskdock taskdock-theme-20261211-stopped
docker rename taskdock-rollback-271 taskdock
docker start taskdock
docker inspect --format '{{.Config.Image}} {{.State.Health.Status}} {{.RestartCount}}' taskdock
```
