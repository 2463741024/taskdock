# 原神兑换码 1.1.3 发布与部署

2026-12-04 已审查并发布私有插件源 `main`，提交 `12ea72f743b6c6e4301f1c7419fd3370b818c70c`。NAS 框架版本为 `2.1.12`，原神兑换码插件由 `1.1.1` 升至 `1.1.3`。

- 专项测试 16 项通过，覆盖同账号间隔、冷却重试顺序、再次冷却、等待时过期、重复输入及待核实状态。全量测试 309 项通过、1 项因平台条件跳过。兑换请求使用模拟服务。
- 插件包 SHA-256 为 `9d77f78aa58b4ab02625a970aaf2c4fd3bc51e31535add901bd0ae732a461884`。发布目录与本机产物校验一致。
- NAS 隔离卷的升级和回退演练通过。生产冷复制前检查了 10 分钟排期，未发现已持久化的阻塞任务。生产切换后核对 12 个插件的启用状态和配置、13 个数据库、4 个升级文件。容器 `healthy`，重启计数 0，内网 `/health` 返回 HTTP 200 和 `degraded:false`，匿名插件接口返回 HTTP 401。

## 回退

- 发布目录 `/vol1/1000/Docker/.taskdock-genshin-redeem.eGaE3Ohh`，离线归档 SHA-256 为 `6e347a2d7a223a11850b9b0c7fd1080d42d3cac27ea52c14e56ace79b3d701fd`。
- 现用卷 `taskdock_taskdock-data-genshin-redeem-20261204`。旧卷 `taskdock_taskdock-data-mail-recipients-20261204` 已保留，原框架数据库哈希校验通过。
- 回退前先保全切换后产生的数据。整卷回退可从发布目录运行 `bash deploy_genshin_redeem.sh rollback`。保留两个卷，避免使用 `docker compose down -v`。
