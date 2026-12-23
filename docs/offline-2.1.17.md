# TaskDock 2.1.17 本地离线包

归档包含框架、随附工作台和八个配套插件 ZIP。归档内 `catalog/` 是本次更新的独立暂存目录。已有完整目录继续保留。仅对已安装的插件应用更新，新增实例仍沿用框架的工作台初装行为。

| 插件 | 基线 | 目标 |
| --- | --- | --- |
| `automation-workspace` | 1.4.0 | 1.4.1 |
| `miyoushe-sign` | 1.3.1 | 1.3.2 |
| `mail-delivery` | 1.3.8 | 1.3.9 |
| `webpage-monitor` | 1.1.3 | 1.1.4 |
| `feed-subscriptions` | 1.0.2 | 1.0.3 |
| `game-updates` | 1.0.5 | 1.0.6 |
| `genshin-events` | 1.0.8 | 1.0.9 |
| `ai-checkin` | 1.4.3 | 1.4.4 |

先停服务，再保留原框架、原配置和冷数据卷。将离线包解到暂存目录，使用本次框架与独立卷副本执行以下命令。启动隔离实例前核对插件版本、启用状态、配置与数据库。

```sh
python -B scripts/upgrade_installed.py --data /path/to/copied-data --catalog /path/to/staged/catalog
python -B scripts/upgrade_installed.py --data /path/to/copied-data --catalog /path/to/staged/catalog --apply
```

回退时先保全升级后的数据副本，停止新实例，再用原框架和原冷数据卷启动。旧版本只能使用旧卷快照。`/health` 检查进程，管理访问还需要 `TASKDOCK_LAN_HOST` 和管理密码。游戏版本提醒和原神活动公告使用直连，发布前应核对部署是否依赖环境代理及能否直连。
