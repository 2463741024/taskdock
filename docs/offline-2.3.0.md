# TaskDock 2.3.0 界面升级

`2.3.0` 合入控制台界面、停写卷备份和部分运维功能。配套工作台 `1.4.4` 和邮件通知 `1.3.10` 提供可选 HTML 日报。

从 `2.2.1` 停机，保留原镜像、配置和冷数据卷，将包解到独立暂存目录。沿用 `scripts/upgrade_installed.py` 在冷副本上更新已安装的两个配套插件，再用新框架启动隔离实例。核对插件版本与启用状态、健康接口、登录和嵌入页。回退时保全升级后的卷，用旧框架和原卷重新启动。恢复旧卷时，按 [2.1.18 的恢复说明](offline-2.1.18.md) 在离线状态轮换会话签名密钥。

插件管理的「更新全部」按当前可用更新依次提交，可在底部查看成功、延期和未完成数。每个插件仍使用既有的依赖和任务保护。取消正在准备的安装会停止继续提交剩余项目。

## 加密备份与恢复预检

暂停应用和外部任务对数据卷的写入，再对停机卷或停写期间取得的副本执行导出。SQLite 库通过备份接口生成一致的独立文件。备份包含业务数据、插件安装文件、配置及业务密钥。恢复目录须为新路径。插件运行时环境需要按原配置重新准备，登录会话将在恢复后重新签发。

```sh
python -B scripts/backup_volume.py export --data /path/to/cold-data --output /path/to/taskdock.tdb
python -B scripts/backup_volume.py check --backup /path/to/taskdock.tdb
python -B scripts/backup_volume.py restore --backup /path/to/taskdock.tdb --output /path/to/restored-data
```

命令在终端读取口令。暂存需要目标文件系统有足够空间容纳数据库快照及归档。在隔离实例核对恢复结果后，再由运维切换数据卷。

## 反代与日报

可用 `TASKDOCK_TRUSTED_PROXY` 配置直接连接 Waitress 的单个代理 IP。代理应生成客户端地址的 `X-Forwarded-For` 并保留请求的 `Host`。管理主机仍由 `TASKDOCK_LAN_HOST` 校验。TLS 终结继续通过 `TASKDOCK_HTTPS=1` 配置。浏览器初始设密与代理信任选项互斥，使用终端完成首次设密。

工作台邮件设置中的日报格式默认为纯文本。选择 HTML 后，签到日报将同时包含纯文本和 HTML 两种正文。

## 2.3.1 在线快照与通知策略

在数据卷所在主机上，使用验证过的 `2.3.1` 源码运行加密备份。在线模式默认给 SQLite 快照留 15 秒的写入协调窗口。压缩和加密在释放写锁后执行。若已有写入或检测到卷文件变动，命令会退出并提示重试。

```sh
python -B scripts/backup_volume.py export --online --data /path/to/taskdock-data --output /path/to/taskdock.tdb
```

邮件设置可分别控制签到日报、兑换结果、版本提醒，以及新活动、活动开始和活动截止三类通知。签到失败或待核实、版本提醒、活动开始与截止属于重要事件。静默期使用 UTC+8，允许跨午夜。日报和兑换结果保留在待发队列，时效提醒到期后按原规则取消。网页监控、RSS 和树脂提醒沿用各插件已有的通知开关。
