# 原神活动通知 1.0.1

## 当前任务

- 用户授权：“审查后更新并发布”。2026-12-01 已完成，只升级 `genshin-events`，框架仍为 `2.1.7`，未重建镜像。
- 固定检查为北京时间 `09:00`、`18:00`；手动同步、已存配置及活动开始/截止提醒保留。游戏内活动标题打开缓存的官方公告，旧记录待下次成功采集正文后补齐。
- 不主动触发生产同步、签到、兑换或邮件。上线后的自然检查与真实提醒尚未验收。

## 验收与发布

- Windows / Python 3.12 及 NAS 隔离 Linux 各 147 项通过。无头 Edge 活动页 8 组通过，含固定排期、正文弹窗、设置、启停及深浅色三尺寸。官方公开接口只读验证可取正文，官网新闻入口 HTTP 200。
- 仅提交候选包、目录、仓库 README 和活动插件说明。私有 `2463741024/taskdock-modules` 的 `main` 为 `e919f30b606cee4db61c690be6bcb43b091ebb32`。重新 fetch 后，44 个包逐一核对 SHA-256，43 条历史目录记录未改动。
- 安装包 `catalog/packages/genshin-events/1.0.1.zip`：`7ac18e6beb053a871b48ddbce2e72e1d895e3aef33da687cc66f7842b2e56ce8`。

## NAS 部署与恢复

- NAS `192.168.5.7`，现有容器 `taskdock`，项目 `/vol1/1000/Docker/TaskDock`，卷 `taskdock_taskdock-data`。保持原 Compose 和镜像。
- 部署归档 `taskdock-events-1.0.1-20261201.tar.gz`，SHA-256 `fd996f52ec62bf8ae5f9cb19a7a0283e2dc08a5c8f8596fb62b77d87cee2198a`；入口 `scripts/deploy_events_schedule_20261201.sh <归档SHA256>`，不应对同一实例重复执行。
- 备份 `/vol1/1000/Docker/taskdock-before-genshin-events-1.0.1-20261201`，权限 700，含源码归档、停机后的全卷归档、精确镜像 ID、Compose 文件、插件和配置摘要。离线安装时禁止联网。切换前逐文件比较业务目录，11 个插件及启用标记保留，其他插件版本与摘要未变，SQLite 完整性通过，9 个安装文件与候选包一致。
- 恢复服务后容器 `healthy`、重启数 0，内部和客户端健康均 `ok:true,degraded:false`。活动页未登录跳转，活动公告 API 和框架插件 API 未登录返回 401。未登录生产管理台、未验证实际邮件投递。
- 如需回退，先停服务并确认没有其他卷写入者，再配套恢复整卷、原目录与 Compose，并使用备份中的镜像 ID 启动。此操作会丢弃备份点之后的写入，不自动执行。
