# 国服兑换码采集

此插件已归档。工作台 `1.0.2` 起使用[原神兑换码](genshin-redeem.md)，以下内容供维护旧版工作台时参考。

插件 ID `code-discovery`，版本 `1.0.0`，框架 API 1。直接依赖 [自动化工作台](automation-workspace.md)。

保留历史 ZIP 和旧卷。历史采集记录位于工作台的 `miyoushe.sqlite3`，新原神兑换插件首次启动时可读取其中自有表。回退时恢复同一时点的旧框架、工作台和数据卷。

## 已有功能

- 从米游社官方源查询原神、星穹铁道和绝区零的国服前瞻码。
- 原神可启用工作台的 GitHub 补充码表，默认关闭。官方源和补充源的异常分别记录。
- 可在未登录且仅启用采集插件时取码，由工作台把来源、采集时间和已知的到期时间保存到数据卷。

## 开放接口

`context.require("code-discovery")["collect"](tasks, now)` 接收工作台的 `tasks` 以及 Unix 秒时间戳 `now`，返回 `dict[str, list[CollectedCode]]`。键是游戏业务 ID。每项包含原始码值 `value`、来源 `source` 和可空的 Unix 秒到期时间 `expires_at`。现有来源值为 `miyoushe` 或 `github`。需要构造记录时，从工作台导出的 `api` 取 `CollectedCode`。

采集回调负责取码和记录源异常，返回空字典表示本轮无可交付条目。工作台用 `store.stage_code_update(candidates, now)` 保存并去重，再通知[兑换码兑换](code-redemption.md)模块处理。读取已保存码使用工作台的 `store.saved_codes()`。采集本身无需登录账号。

## 修改与升级

采集编排位于 `modules_src/code-discovery/__init__.py`，官方客户端和补充源解析位于工作台的 `miyoushe.py`。新增来源应保留游戏业务 ID、原始码值和明确的来源标识，验证源断连、重复码、未发布和已过期等情况。变更结果结构时同时核对工作台存储、兑换模块和前端显示。
