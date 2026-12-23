# 米游社账号

插件 ID `miyoushe-account`，版本 `1.1.3`，框架 API 1，要求框架 `>=2.6.1`。无插件依赖，可独立启动。

`1.1.2` 为通用协议响应和公开补充码表设定读取大小和时限。兑换虽使用 GET，仍按有副作用的提交处理；只有连接未建立类错误标记 `request_not_sent`，HTTP 异常和提交后读取失败不作安全重试依据。

1.1.1 为协议错误增加 `retryable` 标志：只读查询的临时网络/服务错误、连接未建立和明确限流可安全重试；提交后的读取超时、认证失效及人工验证不标记。签到插件自行决定重试计划，本模块不管理调度。

## 已有功能

- 支持米游社扫码、中国大陆手机号短信登录和 Cookie 导入。
- 处理登录过程中出现的人机验证，刷新通行证凭据。工作台的登录入口随后核对绑定角色并保存账号。

## 开放接口

调用者通过 `context.require("miyoushe-account")` 获取导出。账号凭据、角色、备注、设备信息和密钥均由本插件管理；凭据只交给获授权的业务调用，不返回页面或日志。工作台只保留登录交互和 API 代理。

| 键 | 约定 |
| --- | --- |
| `from_cookie(text)` | 解析用户输入的 Cookie，返回包含 `uid`、`mid`、`stoken`、`source` 的基础账号字典。格式冲突或字段缺失时抛出 `ValueError`。 |
| `Passport(client)` | 使用本插件的米游社 `Client` 创建登录实例。方法见下表。 |
| `connect(transport=None)` | 返回 HTTP 客户端上下文管理器；设备信息由本插件提供。 |
| `accounts()`、`save_account(account)`、`remove_account(uid)` | 读写本插件加密账号存储，移除时同时删除备注。 |
| `save_account_note(uid, note)` | 保存最多 40 字符备注；空值清除，拒绝控制字符；账号不存在返回 `False`。重新登录保留备注。 |
| `api`、`masked(uid)`、`role_label(uid, role)` | 米游社协议、异常与脱敏标签。新业务插件从这里获取，不再从工作台借用。 |
| `HumanCheck` | 登录接口需要人机验证时抛出的异常。工作台使用其 `config` 展示挑战，再将用户完成后的凭证交给 `header(proof)` 生成后续请求所需的值。 |

| `Passport` 方法 | 约定 |
| --- | --- |
| `create_qr()` | 返回 `(url, ticket)`，其中 URL 供用户扫码，票据用于同一登录流程。 |
| `poll_qr(ticket)` | 返回 `(status, account_or_none)`。等待扫码或确认时账号为 `None`，确认后返回基础账号字典。 |
| `sms(phone, *, code=None, action=None, aigis="")` | 请求发送短信时返回下一步的行动类型。提交短信验证码和行动类型时返回基础账号字典。需要人机验证时抛出 `HumanCheck`。 |
| `exchange(account)` | 校验上游返回的账号标识并补齐 `ltoken`、`cookie_token`，返回账号字典的副本。 |

## 修改与升级

协议实现位于 `passport.py`、`miyoushe.py`，存储在 `storage.py`。首次启动从旧工作台只读复制账号、备注及设备信息到 `/data/data/miyoushe-account/`，并使用本插件密钥重新加密；迁移事务失败可重试。浏览器会话仍由工作台处理。停机备份整个数据卷后升级；迁移后不能仅回退代码，须连同备份数据恢复。修改时验证扫码、短信挑战、Cookie 导入、绑定角色和备注持久化。
