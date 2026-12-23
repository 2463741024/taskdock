# TaskDock 2.1.14 滚动条更新

2026-12-04 发布框架 `2.1.14` 并更新 NAS。主界面和嵌入插件页使用贴右的 7px 圆角滑块，隐藏轨道和箭头。停止滑动 1.5 秒后淡出，仍支持靠近边缘显示及拖动。前端资源随框架版本更新缓存。

私有仓库 `2463741024/taskdock-modules` 的 `framework-v2.1.14` 标签指向 `2e7fdb74dd2a40cd3ec39467cffcbf863248e149`。离线包位于标签下的 `framework/2.1.14/taskdock-upgrade-2.1.14.tar.gz`，以镜像 `taskdock:2.1.13` 为构建基线。归档 SHA-256 为 `ec0e3ddcf80554c9f805f574e569c55d2c47f3381f4ba72a519f54f805b8c3fe`，远端回读和 NAS 接收结果一致。

Windows 回归 313 项通过、1 项跳过。Edge 三种窗口宽度、滑块像素和 13 组界面流程通过。NAS 断网构建、隔离容器和生产健康检查通过，未登录的内网管理 API 返回 HTTP 401。生产 12 个插件的版本和启用状态对比一致，13 个数据库通过 `PRAGMA quick_check`，容器重启次数为 0。浏览器交互在隔离演示实例验证。

## 回退

现用数据卷为 `taskdock_taskdock-data-ui-2.1.14`。保留原镜像 `taskdock:2.1.13`、原数据卷 `taskdock_taskdock-data-ui-2.1.13` 和原 Compose 配置。需要回退时，先保全切换后的数据，再在 NAS 部署目录 `/vol1/1000/Docker/.taskdock-ui-2.1.14.Bts0gKXW` 执行 `bash deploy_ui_2_1_14.sh rollback`。
