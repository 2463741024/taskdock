# TaskDock 2.1.16 滚动条淡出调整

滚动停止 1.5 秒后开始淡出，动画时长为 280 毫秒。Edge 三种窗口宽度的滚动测试覆盖了淡出时长和减少动态效果模式。

2026-12-04 已更新 NAS。升级包 `taskdock-upgrade-2.1.16.tar.gz` 的 SHA-256 为 `7d82763468594cec01d504d5607f92a56fe315efb350fdafd95175943d416742`。生产容器健康，重启次数为 0。12 个插件的版本和启用状态对比一致，13 个数据库通过 `PRAGMA quick_check`。内网健康接口正常，未登录的管理接口返回 HTTP 401。

## 回退

保留 `taskdock:2.1.15` 镜像和 `taskdock_taskdock-data-ui-2.1.15` 数据卷。需要回退时，先保全升级后的数据，再在 `/vol1/1000/Docker/.taskdock-ui-2.1.16.cbf59OSf` 执行 `bash deploy_ui_2_1_16.sh rollback`。
