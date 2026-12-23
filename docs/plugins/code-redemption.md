# 兑换码兑换

此插件已归档。工作台 `1.0.2` 起使用[原神兑换码](genshin-redeem.md)，以下内容供维护旧版工作台时参考。

插件 ID `code-redemption`，版本 `1.0.0`，框架 API 1。直接依赖 [自动化工作台](automation-workspace.md)。工作台按已绑定的米游社账号发起请求，采集模块可独立关闭。

既有兑换终态与批次报告保存在工作台的 `miyoushe.sqlite3`。迁移时保留工作台旧卷和两个历史 ZIP，在副本启动 `genshin-redeem` 后核对导入的终态和批次，再切换。历史 ZIP 与依赖关系继续提供离线回退。

## 已有功能

- 处理已采集的待兑换批次，也支持手动提交兑换码。
- 按账号、角色、游戏区服和码值保存终态结果，已记录的兑换可去重。遇到限流、验证或凭据错误时，对同一角色保留其余码的未执行原因。
- 自动批次生成逐码报告，供[邮件通知](mail-delivery.md)读取。

## 开放接口

通过 `context.require("code-redemption")` 获取以下两个同步入口。

| 键 | 约定 |
| --- | --- |
| `redeem(tasks, accounts, by_game, *, scan_at=None)` | `accounts` 为工作台提供的授权账号字典列表，`by_game` 为游戏业务 ID 到码值字符串列表的映射。自动任务传入 Unix 秒 `scan_at` 检查本地已知到期时间。函数发送实际兑换请求，写入终态和日志，返回四元组列表 `(biz, code, target, detail)`。 |
| `consume(tasks, accounts, candidates, now)` | 处理已保存待兑换批次，并检查本轮候选码的可重试结果。`candidates` 使用[采集模块](code-discovery.md)的形状，`now` 为 Unix 秒。写入批次报告，返回 `None`。 |

`target` 是脱敏账号或角色标签，`detail` 为用户可读结果。需要机器判断终态时用工作台的 `store.redemption_result(account, role, code)`。待处理批次和报告由工作台的 `pending_code_updates()` 与 `complete_code_update(id, report)` 管理，邮件模块通过独立的发送队列读取。手动操作可从工作台的 `POST /api/redeem` 发起。

## 修改与升级

主逻辑位于 `modules_src/code-redemption/__init__.py`。修改去重键、上游终态映射或报告格式时，核对工作台旧记录与邮件消费接口。验收至少覆盖同一码重试、多个角色、已过期、限流和账号不可用。
