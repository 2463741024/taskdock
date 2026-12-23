# TaskDock 2.1.15 滚动条兼容修正

用户在 `2.1.14` 的「关于」页仍看到带箭头的滚动条。此前的干净 Edge 测试未覆盖深色扩展注入 `scrollbar-color` 的条件。`2.1.15` 在使用 Chromium 自定义滚动条的区域显式恢复 `scrollbar-color: auto`，保留贴边滑块与淡出。

「关于」页使用与本机 Dark Reader 同类的样式规则进行 Edge 像素回归，另验证三种窗口宽度及 13 组界面流程。Windows 回归 313 项通过、1 项跳过。测试使用隔离演示实例。

私有仓库标签 `framework-v2.1.15` 指向 `a3026300de3004c7935b88d05fc822e13f64fca8`。标签下的归档路径为 `framework/2.1.15/taskdock-upgrade-2.1.15.tar.gz`。归档 SHA-256 为 `812b3bf4fa71a8cb50527690ae688d42704f2e059c5e43c5b4552285351977c3`，发布回读与 NAS 传输均已验证。

NAS 生产运行 `2.1.15`，容器健康，重启次数为 0。12 个插件的版本和启用状态一致，13 个数据库通过 `PRAGMA quick_check`。内网健康接口正常，未登录的管理接口返回 HTTP 401。

## 回退

保留 `taskdock:2.1.14` 镜像和 `taskdock_taskdock-data-ui-2.1.14` 数据卷。需要回退时，先保全升级后的数据，再在 `/vol1/1000/Docker/.taskdock-ui-2.1.15.Rgczluju` 执行 `bash deploy_ui_2_1_15.sh rollback`。
