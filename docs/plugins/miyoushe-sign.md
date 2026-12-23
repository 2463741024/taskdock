# 米游社签到

「社区打卡」读取账号的米游币每日任务，提交时使用原神社区（`gids=2`）。游戏角色签到另按账号绑定的受支持国服角色执行。

插件 ID `miyoushe-sign`，版本 `1.3.6`，框架 API 1，要求框架 `>=2.6.1`。只依赖[米游社账号](miyoushe-account.md) `>=1.1.3,<2.0.0`，不再依赖工作台。

自 `1.3.1` 起，本插件保存自动签到开关、时间和抖动范围，并计算实际签到时间。工作台 `1.4.0` 首次连接时迁移设置及已有抖动标识，继续提供共享业务时区和统一任务触发。

## 失败自动重试

工作台 `>=1.2.7` 自动签到开启时，明确可重试的失败目标每天自动补跑一次。按实际失败时间加6小时；结果晚于当天22:30才改为当天22:00，再叠加原范围的稳定前后抖动；22:00后首次失败等待次日。计划持久化，重启及修改设置不重抽。成功、已完成、跳过、人工验证、失效凭据以及提交结果不明均不自动重放。升级前旧失败记录不推断为可重试。

`retry_due(day)` 返回本日待自动重试的 Unix 秒或 `None`；`check(tasks, day, *, force=False, automatic_retry=False)` 保持原调用兼容，自动补跑需传 `automatic_retry=True`，执行前消耗本日次数。目标与计划均保存在本插件，不由工作台读写业务表。未安装工作台仍可手动运行，但不独立启动定时线程。

## 已有功能

- 执行米游社社区打卡和各绑定游戏角色签到，保存逐角色结果和业务错误。
- 自动任务按业务日记录成功账号，手动运行可要求重新检查。角色查询失败时可用已知角色留下失败记录。
- 社区打卡遇到 `1034` 时依次请求 `createVerification`、可选验证服务、`verifyVerification`，再使用获得的新挑战重试签到。
- 游戏签到使用 `x-rpc-challenge`、`x-rpc-validate` 和 `x-rpc-seccode` 重试。验证插件异常、超时、关闭或结果无效时，具体原因写入签到明细和日报。

## 开放接口

`1.2.0` 新增 `signin.daily-report.miyoushe.v1(day)`，由本插件读取自身批次与明细并报告参与/完成状态；保留 v1/v2 报告。意外批次中断会记录简短失败并结束等待，不持久化任意异常原文；后续明确重试完成清除批次错误。

`context.require("miyoushe-sign")["check"](tasks, day, *, force=False)` 接收工作台传入的任务上下文，`day` 为工作台配置时区下的 `YYYY-MM-DD`。函数同步执行并写入签到记录和批次标记，返回 `None`。自动调度默认跳过已完成的账号；`force=True` 会再次查询签到状态。需要从工作台插入一次任务时，使用其 `POST /api/tasks` 的 `job="sign"` 作业入口。

新版可通过 `check_now_v1(day, *, force=False, automatic_retry=False)` 直接调用。`sign_schedule_config_v1()` 读取设置，`sign_schedule_save_v1(settings)` 保存 `auto_sign`、`sign_at` 和 `sign_jitter_minutes`，`sign_schedule_due_v1(settings, day)` 接收含时区的设置及 `date`，返回带时区的实际签到时间。

### 可选验证能力

本插件在 `/data/data/miyoushe-sign/state.sqlite3` 拥有签到结果、每日账号去重及批次状态，首次启动从旧工作台复制一次。导出 `report(day)`、`statistics(first_day)`、`checked(uid, day)` 和 `batch_completed(day)` 等读取接口。通过 `miyoushe.report.v1` 可选能力提供日报。新版通过 `workspace.timezone.v1` 获取共享时区，`workspace.services.v1` 用于聚合日志和旧工作台设置兼容。工作台缺失时默认使用 `Asia/Shanghai`，仍可读取结果、执行签到和使用普通日志。

`1.1.1` 新增导出 `report_items(day)`，也注册为 `miyoushe.report.v2(day)` 可选能力，返回字典列表：`account_id`、`account_name`、`target`、`game`、`at`、`status`、`detail`。账号显示名优先备注，其次昵称，无名称时为「账号 UID」；游戏名来自账号插件的公开游戏映射，不拼接区服及角色 UID。`at` 为 Unix 秒，旧记录及未执行项为 `None`。新时间保存在独立的 `check_result_time` 表，保持旧 `check_result` 六列结构和 v1 五项元组合约兼容；已成功的记录不会被后续重复检查覆盖时间。当前报告不包含连续签到天数、游戏奖励或米游币余额。

提供方注册 `Addon(capabilities={"miyoushe.sign-verification.v1": handler})`。回调接受一个字典，字段为：

| 字段 | 含义 |
| --- | --- |
| `api` | 整数 `1`。 |
| `kind` | `community` 表示社区打卡，`game` 表示游戏签到。 |
| `game` | 社区使用 `bbs_cn`，游戏使用对应业务 ID。 |
| `gt`、`challenge` | 上游提供的挑战字符串，未提供时为 `None`。 |

成功结果必须包含 `challenge` 和 `validate`。可选 `seccode` 缺失时按 `validate + "|jordan"` 生成。字段为 1 至 4096 个非空白可打印 ASCII 字符。返回 `None` 即沿用人工处理提示。提供者缺失、异常、超时、返回值无效或匹配到多个提供者时，签到会保留验证所需的提示和脱敏失败原因。回调参数仅含挑战信息，结果有效时对当前请求最多重试一次，并以官方结果为准。内置提供者为[米游社验证码](miyoushe-captcha.md)，也可停用或卸载后回退到人工处理。

## 修改与升级

签到编排位于 `modules_src/miyoushe-sign/__init__.py`，存储在 `storage.py`，协议与验证重试位于账号插件的 `miyoushe.py`。升级时覆盖旧数据迁移、已完成、失败、缺少提供者、提供者失败、社区二次挑战、游戏三请求头、超时和一次重试。
