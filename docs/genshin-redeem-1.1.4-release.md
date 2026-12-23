# 原神兑换码 1.1.4 发布记录

2026-12-04 发布原神兑换码 `1.1.4`，私有插件源 `main` 提交 `9b881ac1de6bb52ce428b975e62797b0494ce4ac`。NAS 从插件 `1.1.3` 升级至 `1.1.4`，运行于框架 `2.1.12`。

- 自动检查和刷新历史均合并同码信息，补齐有效期、标题、奖励及发布时间。明确的米游社有效期优先。
- 全量测试 312 项通过、1 项因平台条件跳过。使用合成数据验证跨来源补齐、重复发现和过期判定。插件包 SHA-256 `62ef6194fa90e8241a7cd0851ee34abeaa20f9536a5e5fe05a5531b412ab028f`。
- NAS 隔离升级和回退通过。生产保留 12 个插件的配置和启用状态，校验 13 个数据库及 4 个升级文件。内网健康接口 HTTP 200，容器健康且重启 0 次。生产合并效果待自然采集验证。

## 回退

- 发布目录 `/vol1/1000/Docker/.taskdock-code-metadata.1olG64st`。离线归档 SHA-256 `a7b358cf1f74c38734bba0876b1ec9627630183c00465f1daeeb52b091e3b7b3`。
- 现用卷 `taskdock_taskdock-data-code-metadata-20261204`。升级前卷 `taskdock_taskdock-data-daily-code-scan-20261204` 已保留，原框架数据库哈希校验通过。
- 回退前先保全切换后产生的数据，再从发布目录执行 `bash deploy_code_metadata.sh rollback`。
