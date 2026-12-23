# TaskDock 2.1.16 静态、只读、防御性代码审查

## 0. 审查边界与方法

- 审查对象：当前目录下 README、`app.py`、`lan_access.py`、`module_runtime.py`、`dock_manager.py`、`plugin_environment.py`、`installation_tasks.py`、`plugin_storage.py`、`dependency_sources.py`、`task_timeline.py`、`framework_releases.py`、`templates/`、`static/`、`modules_src/`、`module_build/ai/src/`，以及 `tests/` 的行为约束。
- 全程只使用只读文件工具阅读；未访问网络、未连接真实服务、未执行 Shell、未运行测试、未写文件、未复现漏洞。
- 本包是脱敏裁剪后的静态审查包。以下内容按 README 说明视为**裁剪内容，不计缺陷**：缺失的 `bundled-catalog/`、`catalog/`、`static/vendor/lucide.min.js`、AI 预构建 `bridge.mjs`、私有插件 `miyoushe-captcha`、私有验证码实现及构建产物。它们会使包无法直接运行，但不属于本次代码问题。
- 证据等级：
  - **证实**：仅从源码即可确认的确定性行为或错误路径。
  - **待验证**：代码路径明确，但触发依赖旧数据库、部署方式、真实浏览器/上游行为或完整开发环境。
  - **架构建议**：不是已证实缺陷，属于信任边界、可维护性、长期运行或防御纵深改进。

---

## 1. 结论摘要

框架在以下几个关键面做得比较扎实：

- ZIP 上传、解压路径、压缩类型、文件数量、大小、`module.json`、Python 语法和符号链接限制较完整。
- 网页监控与 RSS 订阅对用户可控 URL 做了 DNS 全量校验、IP 固定、TLS 主机名校验、重定向/压缩/大小/超时限制。
- 原神兑换码的“待核实”状态、60 秒同账号提交间隔、冷却重试、跨角色/跨账号去重和邮件不确定状态处理比较严谨。
- 更新前任务保护、插件停止等待、在途调用计数、更新恢复记录和失败回退设计较完整。
- 前端动态内容大多使用 `textContent` 或 `createTextNode`，未发现 `innerHTML`、`eval`、`document.write` 等明显 DOM XSS sink。

仍存在若干可核对的真实问题，主要集中在：

1. 无 `TASKDOCK_LAN_HOST` 时“绑定所有接口且没有管理密码”的失效开放风险。
2. 森空岛签到在“同日中断后重启”时抑制自动补跑。
3. 安装任务遇到 `BaseException` 后状态永久卡在 running。
4. 旧数据迁移的 `INSERT OR IGNORE` 静默跳过冲突，以及源/目标 schema 漂移风险。
5. 插件源/更新来源接口对非法 `id` 缺少前置校验，可能返回 500 而非 400。
6. 依赖设置损坏时 `/api/dependencies` 500，导致整个前端初始化中断。
7. 邮件设置页在一次读取失败后永久保持 inert。
8. 游戏版本提醒/原神活动通知的出站客户端未关闭环境代理，和其他网络客户端不一致。

---

## 2. 已证实问题

### F-01｜无 LAN 模式默认无认证且监听 `0.0.0.0`（部署安全，条件性 P1）

**位置**

- `app.py:61-62`：只有 `lan_host` 非空才调用 `enable_lan_access()`。
- `app.py:388-400`：默认 `lan_host = os.environ.get("TASKDOCK_LAN_HOST", "")`；监听地址固定为 `0.0.0.0:8080`。
- `lan_access.py:59-60`：管理密码、登录限流、会话校验都只在 `enable_lan_access()` 内注册。
- `compose.yaml:9-10`：默认 compose 只发布到 `127.0.0.1:8081`，这是当前唯一的缓解。

**触发条件**

未设置 `TASKDOCK_LAN_HOST`，直接运行 `python app.py`，或把容器端口发布到 LAN/公网；或反向代理把 `Host` 改成 `localhost/127.0.0.1` 后转发到应用。

**影响**

- 应用没有任何管理密码、登录限流或 LAN 会话保护。
- `TRUSTED_HOSTS` 只校验 `Host` 请求头，不是认证。远程客户端可以手工发送 `Host: localhost` 访问。
- 默认 compose 绑定 loopback 时风险较低；一旦用户改为 `0.0.0.0:8081:8080` 或通过反向代理暴露，就是完整管理面暴露。

**最小修复**

- 没有 `lan_host` 时只监听 `127.0.0.1:8080`，或要求显式设置 `TASKDOCK_UNSAFE_OPEN=1` 才允许 `0.0.0.0`。
- 或者在 `lan_host` 为空时也强制要求管理密码，仅将“浏览器设密”限制在 loopback setup 端口。
- 在启动日志中明确打印“未启用管理认证，仅监听 loopback”。

**回归验收**

- 不设置 `TASKDOCK_LAN_HOST` 启动，确认监听 socket 为 `127.0.0.1:8080`；从另一台机器访问失败。
- 设置 `TASKDOCK_LAN_HOST` 且未设密码时，`/access/login` 返回 503，`/` 重定向登录。
- 默认 compose 仍可被本机浏览器访问。

---

### F-02｜森空岛签到“同日中断后重启”会抑制当天自动补跑（P2）

**位置**

- `modules_src/skland-sign/storage.py:27`：启动时把 `daily_run.state='running'` 改为 `interrupted`。
- `modules_src/skland-sign/service.py:60-61`：`last_auto = today if self.store.run_state(today) else ""`。
- `modules_src/skland-sign/service.py:203-212`：`next_at()` 在 `last_auto == today` 时直接顺延到次日。
- `modules_src/skland-sign/service.py:246-267`：`schedule()` 的 `auto` 条件要求 `last_auto != day`。

**触发条件**

签到任务正在执行时进程退出，数据库留下 `daily_run.day=今天,state='running'`；同一天重启应用。

**影响**

- `Store.__init__` 将状态标为 `interrupted`，但 `Service.__init__` 仍把它当作“今天已经运行过”，导致当天自动签到不再启动。
- 已执行到一半的角色结果停留在 `uncertain`；用户只能手动点击“重试未完成项”。
- 这是“中断恢复”与“防止重复”之间的状态建模缺口。

**最小修复**

- `last_auto` 仅在 `run_state == "completed"` 时设为今天；`interrupted` 时保留空值，让调度器按当天时间重新评估。
- 若产品要求中断后不自动重复，应把 `interrupted` 明确作为“需要人工确认”的状态展示，而不是静默顺延到次日。
- 对 `uncertain` 行继续使用现有的手动确认重试路径，避免自动重复提交。

**回归验收**

- 预置 `daily_run` 为 running，重启后 `last_auto` 为空；到计划时间时自动运行一次。
- 预置 `daily_run` 为 completed，重启后当天不再自动运行。
- 中断后已有 `uncertain` 角色：普通自动运行不重复提交；明确确认后重试只提交一次。

---

### F-03｜安装任务遇到 `BaseException` 后永久卡在 running（P2）

**位置**

- `installation_tasks.py:59-75`：`work()` 只捕获 `Exception`。
- `installation_tasks.py:76-86`：`submit()` 在 `current.state in ("running","cancelling")` 时拒绝新任务。

**触发条件**

安装/更新回调、插件代码或依赖处理代码在线程内抛出 `SystemExit`、`KeyboardInterrupt` 等 `BaseException`，而不是普通 `Exception`。

**影响**

- `current` 不会被更新为 failed/cancelled，`state` 保持 `running`，`cancellable=True`。
- 之后所有 `submit()` 都报“已有插件安装任务”，必须重启进程才能恢复。
- `close()` 还会把该任务标记为 cancelling，但线程已经退出，形成僵尸状态。

**最小修复**

- 在 `work()` 使用`except BaseException`（或至少覆盖 `SystemExit`/`KeyboardInterrupt`）记录终止状态，再按需重新抛出。
- 最稳妥是使用 `try/finally` 保证 `current.state` 从 `running/cancelling` 迁移到终态，且只允许一次迁移。
- 不要静默吞掉 `KeyboardInterrupt`；在 worker 线程中至少记录并清理。

**回归验收**

- 构造 `operation` 抛 `SystemExit`：`snapshot().state` 为 `failed` 或 `cancelled`，后续 `submit()` 可成功。
- 构造 `operation` 抛普通异常：仍返回 failed，日志脱敏。
- `close()` 后新任务被拒绝，但已有任务状态不会永久 running。

---

### F-04｜旧数据迁移的 `INSERT OR IGNORE` 会静默跳过冲突，且 schema 漂移风险未被显式处理（P2）

**位置**

- `plugin_storage.py:88-129`：通用 `migrate_legacy()`。
- 特别是 `plugin_storage.py:123-125`：`INSERT OR IGNORE`。
- `plugin_storage.py:129`：迁移标记在复制后直接写入。
- `scripts/migrate_plugin_data.py:71-89`：脚本路径有逐行验证；插件启动时调用的 `migrate_legacy()` 没有同等验证。

**触发条件**

- 目标数据库已经存在同主键但不同值的行；`INSERT OR IGNORE` 会保留目标行并继续。
- 旧源表缺少目标表新增的 `NOT NULL` 且无默认值列；插入可能失败，导致整个迁移回滚。
- 旧表有额外列或目标 schema 已演进。

**影响**

- 冲突行被静默忽略，随后写入 `migration` 标记，之后不会再次迁移；可能造成账号、签到、兑换或邮件配置数据不一致。
- schema 漂移时迁移失败可能表现为插件启动失败，且没有“需要人工修复”的明确状态。
- 这是数据归属迁移中最需要优先加固的部分。

**最小修复**

- 对每个源行先按主键查询目标行；若存在且内容不同，明确报错并回滚，不要 `INSERT OR IGNORE`。
- 或在仅拥有自身业务表的场景使用受控 `INSERT OR REPLACE`，并在迁移后逐行校验。
- 对目标表新增列提供默认值/迁移前检查；不要过滤掉源列后直接插入。
- 只有所有表复制和校验成功后才写 `migration` 标记。

**回归验收**

- 目标存在同主键不同值：迁移整体回滚，`migration` 标记不存在，错误可读。
- 修正冲突后重试成功。
- 旧 schema 缺列：迁移失败且原数据不变，或按明确默认值成功。
- `scripts/migrate_plugin_data.py` 与插件启动内迁移结果一致。

---

### F-05｜插件源/更新来源接口对非法 `id` 缺少前置类型校验，可能 500（P2）

**位置**

- `dock_manager.py:84-90`：`select_origin()` 先执行 `if name not in self.hub.installed()`，没有先检查 `name` 是否为字符串。
- `dock_manager.py:151-174`：`source()` 先按 `ident` 查询数据库；`save_source()` 直到 `dock_manager.py:171-172` 才校验 `id`。
- `app.py:206-219`：`/api/sources` 直接把 JSON `id` 传入。
- `app.py:239-255`：`/api/updates` 的 `origin` 直接把 JSON `id` 传入。

**触发条件**

- `POST /api/sources` 传入 `{"id": [], ...}` 或非空对象。
- `POST /api/updates` 的 `action="origin"` 传入 `{"id": [], ...}`。

**影响**

- `source()` 的 SQLite 参数绑定可能抛 `sqlite3.ProgrammingError`；`select_origin()` 的字典成员判断可能抛 `TypeError`。
- Flask 没有对应的 JSON 错误处理，返回 500/HTML；前端 `response.json()` 会再失败，显示“Unexpected token”等无关错误。
- 这是输入校验与错误边界问题，不是远程未授权问题，但会造成控制台不可用和排障困难。

**最小修复**

- 在 `source()`、`save_source()`、`select_origin()` 的入口统一校验 `ident/name` 为字符串并符合 `(?:github|gh-[a-f0-9]{12}|local)` 等合法集合。
- 非法值统一抛 `ModuleError`，确保返回 400 JSON。

**回归验收**

- 上述两个接口传入 list/dict/bool/null 均返回 400 JSON，不出现 500。
- 合法新增、编辑、删除来源和切换来源流程不变。

---

### F-06｜损坏/旧版依赖设置会导致 `/api/dependencies` 500，进而阻断整个控制台初始化（P2）

**位置**

- `dock_manager.py:119-120`：`dependency_settings()` 直接 `validate_dependencies(self.get_value(...))`，没有捕获 `ValueError`。
- `dependency_sources.py:30-55`：`validate()` 对字段集合和结构严格校验，失败抛 `ValueError`。
- `app.py:168-172`：GET `/api/dependencies` 直接返回该结果。
- `static/app.js:1222-1226`：初始化先等待 `api("dependencies")`，再执行 `refresh()`。

**触发条件**

- 旧版本写入的 `dock_config.dependencies` 结构不完整、字段名不同、JSON 损坏，或人工修改数据库。
- 插件升级后依赖设置 schema 发生变化。

**影响**

- GET 返回 500（Flask 默认 HTML），`init()` 在 `api("dependencies")` 处抛错，后面的 `refresh()` 不执行，控制台基本无法使用。
- 用户也无法通过设置页修复，因为页面初始化未完成。

**最小修复**

- `dependency_settings()` 捕获 `ValueError`，返回 `dependency_defaults()`，并在 `hub.catalog_errors` 或专用设置警告中提示“依赖设置已恢复默认”。
- 或在应用启动时校验并修复/提示，而不是让 GET 失败。
- 同时让前端 `api()` 对非 JSON 响应做兜底。

**回归验收**

- 预置损坏的 dependencies JSON，GET 返回 200 + 默认设置；前端能进入控制台并提示修复。
- 正常设置仍原样返回。
- 保存非法设置仍返回 400，不覆盖数据库。

---

### F-07｜启动恢复遇到循环依赖时不会清除 `running` 标志（P2/P3）

**位置**

- `module_runtime.py:882-899`：`start_saved()` 在 `pending` 非空但 `ready` 为空时记录错误并直接 `return`。
- `module_runtime.py:886-890`：`ready` 的条件。

**触发条件**

数据库 `modules` 中存在 `running=1` 的模块，其 `requires` 形成环（旧数据、手工修改、异常升级）。

**影响**

- 所有相关模块永久保持 `running=1`，下次启动再次尝试，重复记录错误，健康检查持续 degraded。
- 用户看到“运行中”/“需处理”状态不一致，且没有自动清理路径。

**最小修复**

- 检测到环时，将 `pending` 所有模块的 `running` 置 0，并记录一次“检测到循环依赖，已取消自动启动”。
- 或将环中模块统一标记为禁用并允许用户手动修复依赖。

**回归验收**

- 构造 A↔B 的 running 记录，重启后两行 `running=0`，只有一次错误记录。
- 无环的启动恢复行为不变。

---

### F-08｜邮件设置页读取失败后永久保持 `inert`（P2，前端）

**位置**

- `modules_src/automation-workspace/static/app.js:619-623`：`blockMail()` 设置 `mailForm.inert`。
- `modules_src/automation-workspace/static/app.js:637-647`：`loadMail()` 只在 `await readMail()` 成功后调用 `blockMail(false)`；`finally` 只清空 `loadingMail`。

**触发条件**

打开邮件设置页时 `/api/mail` 返回 500、网络中断、JSON 解析失败或插件短暂不可用。

**影响**

- `mailForm.inert` 保持 true，输入框和按钮永久不可用。
- `loadMail` 没有定时重试，用户只能整页刷新或重新进入页面。
- 错误提示可能只是一条 toast，用户不知道表单被锁定。

**最小修复**

```js
try {
  await loadingMail;
} finally {
  loadingMail = null;
  blockMail(false);
}
```

或者捕获异常后解除 inert，并保留错误信息供“重试”按钮使用。

**回归验收**

- 模拟 `/api/mail` 首次失败、第二次成功：表单首次尝试后恢复可编辑，重试成功。
- 正常读取不受影响。

---

### F-09｜游戏版本提醒/原神活动通知未关闭 `httpx` 环境代理（P2/P3，网络一致性）

**位置**

- `modules_src/game-updates/sources.py:223-224`：创建 `httpx.Client(..., transport=self.transport, headers=...)`，没有 `trust_env=False`。
- `modules_src/genshin-events/sources.py:165-166`：同样没有 `trust_env=False`。
- 对比：`modules_src/miyoushe-account/__init__.py:20`、`modules_src/skland-account/protocol.py:28`、`app.py:186`、`app.py:422`、`module_runtime.py:422` 都显式 `trust_env=False`。

**触发条件**

运行环境设置 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY` 或相关代理变量。

**影响**

- `httpx` 默认 `trust_env=True`，官方公告请求可能被环境代理转发到非预期路径，影响可用性、来源完整性和排障。
- 不涉及登录凭据（这两个插件没有账号凭据），但公告内容可被代理篡改/污染，进而影响提醒邮件。
- 与其他所有出站客户端的边界策略不一致。

**最小修复**

在两个 `httpx.Client(...)` 构造中加入 `trust_env=False`。

**回归验收**

- 设置一个不可达/恶意的 `HTTPS_PROXY`，使用 `httpx.MockTransport` 或隔离网络，确认请求仍直接走 test transport/目标地址。
- 正常公告抓取、提醒和邮件流程不变。

---

### F-10｜被停用的插件源仍可通过直接 API 解析和安装（P2/P3）

**位置**

- `dock_manager.py:93-99`：`resolve_candidate()` 在 `hub.catalog()` 中按 `id/source/version/sha256` 匹配，没有检查来源是否 `enabled`。
- `dock_manager.py:151-161`：`source()` 返回 `enabled`，只在 `updates()` 中用于过滤。
- `app.py:317-321`：已安装模块的安装/切换版本会调用 `manager.resolve_candidate()` 后 `manager.update()`。
- `module_runtime.py:628-631`：`resolve_package()` 只按 source 取目录，不校验来源启用状态。

**触发条件**

管理员在 UI 中停用某个插件源后，直接调用 `/api/modules` 或 `/api/updates`，传入该 source 的 id/version/sha256。

**影响**

- “停用来源”只阻止自动检查和 UI 目录，不阻止手动 API 安装/更新。
- 如果停用原因是来源被怀疑污染，直接 API 仍可能从该来源下载并切换版本。
- 这是策略一致性/防御纵深问题，不是未授权访问（仍需管理 token）。

**最小修复**

- `resolve_candidate()` 或 `manager.update()` 对 `source` 做 `enabled` 检查；`local/bundled/cache` 作为明确例外。
- 或在 app API 层统一过滤，禁止从停用来源解析候选。

**回归验收**

- 停用来源后直接 POST 该 source 的安装候选，返回 400/403。
- 重新启用后可正常安装；本地/随附/缓存来源不受影响。

---

### F-11｜卸载后 `module_last_run` 残留，重装显示旧运行记录（P3）

**位置**

- `module_runtime.py:337-339`：`module_last_run` 表。
- `module_runtime.py:867-878`：`remove` 删除 `modules`、`cached_versions`、`dock_origins`、`dock_pending`、`dock_update_backoff`，但没有删除 `module_last_run`。
- `app.py:144-161`：`/api/modules` 使用 `hub.last_runs()` 返回 `last_run`。

**触发条件**

卸载模块后重新安装。

**影响**

- 重装后“最近一次运行”仍显示卸载前的记录，容易误导用户以为新版本已经执行过任务。
- 无安全影响，属于状态一致性。

**最小修复**

在 `remove` 事务中增加：

```sql
DELETE FROM module_last_run WHERE id=?
```

**回归验收**

- 卸载后重新安装，`last_run` 为空。
- 未卸载模块的运行记录保留。

---

### F-12｜`Hub.activate()` 在 `create()` 之后失败时可能不调用插件关闭回调（P3）

**位置**

- `module_runtime.py:710-742`。
- `addon = plugin.create(...)` 在 `716`；`exports` 映射在 `727-729`；`capabilities` 映射在 `730-733`；异常处理只在 `738-742` 做 `unload(namespace)`。

**触发条件**

插件返回的 `Addon.exports` 或 `Addon.capabilities` 不是字典、映射过程中 `track_call` 抛异常，或能力冲突清理路径中 `quiesce/stop` 自身抛异常。

**影响**

- 插件可能已经在 `create()` 中启动了线程、子进程或定时器，但框架只清理 `sys.modules`，不调用 `quiesce/stop`。
- 失败启动后资源泄漏，重试启动可能产生重复 worker。
- 需要恶意或错误插件才能触发，但属于生命周期健壮性。

**最小修复**

- 在 `create()` 返回后，把注册过程放入 `try/except`；失败时先尝试 `addon.quiesce()` 和 `addon.stop()`，再 `unload`。
- 对 `quiesce/stop` 的异常单独记录，不掩盖原始注册错误。

**回归验收**

- 构造返回非字典 exports 的 Addon：`activate` 返回 ModuleError，且 stop 回调被调用一次。
- 正常插件启动/停止无变化。

---

### F-13｜AI 每日维护在失败前写入 `maintenance_state`，当天不会重试（P3）

**位置**

- `module_build/ai/src/scheduler.ts:81-93`。
- `maintenance_state` 在 `86-87` 写入 `lastDay=day`，之后才在 `88-93` 调用 `service.runMaintenance()` 并 `catch`。

**触发条件**

AI 数据库繁忙、SQLite 错误、清理/checkpoint 失败等导致 `runMaintenance` 抛异常。

**影响**

- `maintenance_state` 已记录今天，后续 tick 直接跳过，直到次日。
- 快照/审计清理和 `PRAGMA optimize`/WAL checkpoint 当天不会重试。
- 与代码注释“维护失败下次再试”不一致。

**最小修复**

把 `maintenance_state` 写入移到 `runMaintenance` **成功之后**；失败时保留旧状态以允许下一 tick 重试。

**回归验收**

- mock `runMaintenance` 首次抛错：第二次 tick 仍调用；成功后写入状态。
- 正常维护只执行一次。

---

## 3. 待验证问题

以下问题有明确代码路径，但触发依赖旧数据、真实环境或产品语义；不建议在没有证据时直接标为“已确认缺陷”。

### V-01｜旧版原神活动记录可能缺少 `end`，导致提醒路径 `TypeError`

**位置**

- `modules_src/genshin-events/storage.py:205-218`：`reminders()` 使用 `min(event["start"] + 900, event["end"])` 和 `event["end"] - config["end_hours"] * 3600`。
- `modules_src/genshin-events/service.py:139-148`：`deliver()` 对 `kind=="end"` 使用 `event["end"]`。

**条件**

当前 `sources.event_timing()` 在绝对时间场景总是同时返回 `start/end`，相对版本场景返回两者 `None`。但旧数据库或手工导入的行可能存在 `start` 有值、`end` 为 `None`。

**影响**

- `reminders()` 或 `deliver()` 抛 `TypeError`，后台同步报“后台任务异常”，该批通知无法处理。
- 用户只看到 `error`，没有明确的“旧记录时间不完整”提示。

**建议**

- 在 `reminders()`/`deliver()` 对 `end is None` 显式 `continue` 或标为 `unknown`。
- 迁移时为旧记录补 `end=None` 的默认处理。

**验收**

- 预置 `start` 有值、`end=None` 的活动，同步和发送不抛异常；页面显示“时间不完整/待确认”。
- 正常带 `end` 的记录行为不变。

---

### V-02｜旧账号迁移后可能缺少 `ltoken`/`cookie_token`，兑换和便笺报 `KeyError`

**位置**

- `modules_src/miyoushe-account/storage.py:34-37`：迁移时按原样保存旧 `credentials`。
- `modules_src/miyoushe-account/miyoushe.py:128-130`：`web_cookie()` 直接访问 `account["cookie_token"]`。
- `modules_src/miyoushe-account/miyoushe.py:355-362`：兑换直接访问 `account["ltoken"]`。
- `modules_src/genshin-notes/service.py:14-18`：便笺同时使用 `web_cookie()` 和 `ltoken`。
- `modules_src/automation-workspace/app.py:346-354`：新登录流程会调用 `Passport.exchange()` 补齐 token。

**条件**

旧工作台账号只保存了 `stoken/mid`，没有 `ltoken/cookie_token`；迁移后用户不重新登录，直接使用兑换或便笺。

**影响**

- 可能抛出 `KeyError`，而不是明确提示“请重新登录以刷新凭据”。
- 签到可能仍可用（只依赖部分 cookie），造成功能不一致。

**建议**

- 迁移后对缺失 token 的账号标记 `needs_reauth`，在兑换/便笺入口返回明确错误。
- 或首次使用前调用 `Passport.exchange()` 补齐；失败则提示重新登录。

**验收**

- 用只含 `stoken/mid` 的旧账号迁移，兑换/便笺返回可读的“重新登录”错误，不出现 500 或 KeyError。
- 重新登录后功能恢复。

---

### V-03｜`same_origin_write()` 在完全缺少 `Origin/Referer` 时放行，依赖前端令牌兜底

**位置**

- `app.py:30-46`，特别是 `app.py:45-46` 返回 `True`。

**说明**

- 这是为 CLI 客户端保留的兼容行为。
- 对 `/api/` 还有 `X-TaskDock-Token` 校验，风险有限。
- 但 `/access/login`、`/access/setup` 表单没有 API token，理论上存在“登录 CSRF/强制登录”类风险；现代浏览器 POST 通常发送 Origin，风险取决于浏览器/代理/隐私策略。

**建议**

- 对浏览器请求要求至少一个同源 `Origin`、`Referer` 或 `Sec-Fetch-Site`；没有这些头的请求要求显式 CLI 标记或独立 token。
- 不要在安全边界上把“无头”当作“可信”。

---

### V-04｜更新/启动恢复的若干“来源”语义需要产品确认

**位置**

- `dock_manager.py:239-265`：`bootstrap()` 从 `bundled` 或 `local` 安装后，统一 `remember_origin(name, "github")`（`264`）。
- `dock_manager.py:72-82`：旧安装的 bundled 也会迁移为 `github`。

**可能影响**

- 从本地/随附目录首次安装的控制台，更新来源被标为 GitHub；如果 GitHub 源未配置/不可用，自动更新不会从本地/随附源继续。
- 这可能是“随附包只是初始安装，后续统一走 GitHub”的设计，但应在文档/UI 中明确，否则用户会认为来源选择与安装来源不一致。

**建议**

- 明确产品语义：若 bundled/local 是正式更新通道，`remember_origin` 应记录真实来源；若只是首次引导，UI 应显示“初始随附，后续 GitHub 更新”。
- 增加 bootstrap 来源的回归测试。

---

### V-05｜反向代理/HTTPS 部署下的 Host 与 Cookie 安全需要验证

**位置**

- `app.py:51-55`：未设置 `SESSION_COOKIE_SECURE`，`TRUSTED_HOSTS` 来自 `trusted_hosts(lan_host)`。
- `app.py:30-46`：同源判断使用 `request.host_url`，未启用 ProxyFix。
- `lan_access.py:24-30`：`trusted_hosts` 只接受 NAS IPv4。

**可能影响**

- HTTPS 反向代理终止 TLS 时，应用看到 `http` scheme，Origin 为 `https` 的写请求可能被拒绝；会话 Cookie 也没有 Secure 标志。
- 外部 Host 不在 trusted_hosts 时，代理配置需要额外处理。

**建议**

- 明确支持的部署拓扑（直接 HTTP/HTTPS 反代）；若支持反代，增加受控的 `ProxyFix`、`PREFERRED_URL_SCHEME=https`、`SESSION_COOKIE_SECURE=True`。
- 不要盲目信任 `X-Forwarded-*`；仅从受信代理启用。

---

## 4. 架构与维护建议

以下不是已证实缺陷，但对长期运行和升级有价值。

### A-01｜全局 `hub.operations` 仍覆盖插件代码执行

`Hub.change()` 在 `module_runtime.py:837-840` 持有全局 `operations` 锁执行 `activate/deactivate`；`Hub.activate()` 会在 `710-716` 执行插件 `create()`。这样无关插件的启停、插件代码初始化、依赖等待会共享同一把全局锁。现有测试只证明“安装下载/依赖准备移出锁”，没有证明启动/停止完全隔离。

**建议**：按插件 ID/依赖组使用细粒度锁；至少将 `entry.loader.exec_module` 和 `plugin.create()` 移出全局生命周期锁，提交阶段再短锁重检状态。

### A-02｜密钥与数据库同卷，缺少轮换/备份策略

- `plugin_storage.py:35-49`：Fernet key 与数据库同目录。
- `module_runtime.py:333`：框架密钥 `/data/catalog.key`。
- AI `module_build/ai/src/bridge.ts:16-23`：`master.key` 与加密数据库同目录。

同卷备份会同时带走密钥和密文；有磁盘读取权限即可解密。**建议**：明确“数据卷即信任边界”，提供密钥轮换/外部 KMS/备份加密指引；至少确保所有新建 key 为 600，现有 key 也修复权限。

### A-03｜插件缓存包内容不做二次校验

- `module_runtime.py:508-533`：`location` 已存在时跳过我解压，只在下载阶段校验原始 ZIP 的 SHA-256。
- `module_runtime.py:636-644`：提交时只检查 `__init__.py` 存在和环境 ready，不重新校验目录内容。

如果数据卷被篡改，缓存包可被替换。**建议**：在 `_commit_package` 对缓存目录做一次受控文件清单/哈希校验，或至少在启动时记录并比对目录摘要。

### A-04｜长期运行数据缺少统一保留策略

已确认没有明显清理路径的表/文件包括：

- `genshin-events/storage.py:182-189`：事件只限制显示 500 条，不删除旧事件；`notices()` 只限制显示 200 条。
- `miyoushe-sign/storage.py`：`check_result`、`check_result_time`、`automatic_retry` 长期累积。
- `genshin-redeem/storage.py`：`redemption`、`discovered_code`、`redemption_update` 长期累积。
- `mail-delivery/storage.py`：`daily_mail`、`signin_delivery`、`signin_collection` 长期累积。
- `skland-sign/storage.py`：`retry_target`、`automatic_retry` 没有清理。
- `module_build/ai` 的 `removeAccount()` 只删除 account，`history`/`snapshots` 没有级联删除（`module_build/ai/src/service.ts:434-437`）。

**建议**：由各插件拥有者增加按业务日的保留任务（如 90/180/366 天），并记录清理日志；AI 账号删除时明确是“保留审计”还是“删除/匿名化历史”。

### A-05｜全局 API 的同步网络调用和超时

- `/api/updates` 的 `check`、`/api/modules` 的 `refresh` 会在请求线程同步访问网络/多个来源（`app.py:244-246`、`263-264`）。
- 插件 `task_timeline` provider 没有强制超时（`task_timeline.py:15-40`），慢插件会拖住 `/api/timeline`。

**建议**：把这些操作统一放入后台任务/短超时；对 timeline provider 增加文档约束和框架级软超时（线程/进程隔离的代价需评估）。

### A-06｜安装器保留代理环境变量

`plugin_environment.py:193-197` 过滤了 `PIP_*`、`NPM_CONFIG_*`、`PYTHON*`，但保留 `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`。这可能是为了让企业代理可用，但也意味着依赖安装的出站路径不完全由镜像源设置控制。**建议**：在文档中明确，或提供“忽略环境代理”选项并与插件源策略一致。

---

## 5. 分批升级计划

### 批次 1：安全边界与输入/错误处理（建议作为 2.1.17 或插件补丁第一批）

| 顺序 | 问题 | 改动 |
|---|---|---|
| 1 | F-01 无 LAN 默认开放 | `app.py` 启动改为 loopback 或强制认证 |
| 2 | F-05 非法 source/origin id | `dock_manager.py` 前置类型/格式校验 |
| 3 | F-06 损坏依赖设置 | `dependency_settings()` 容错并恢复默认 |
| 4 | F-08 邮件表单 inert | `loadMail()` 的 `finally` 解除 |
| 5 | F-09 环境代理 | 两个 `httpx.Client` 加 `trust_env=False` |
| 6 | F-10 停用来源 | `resolve_candidate()` 过滤 enabled |

**特点**：不涉及数据库 schema 变更，不需要停机迁移；可以先发框架补丁，再发前端/插件补丁。

**回归门禁**

- 无 `TASKDOCK_LAN_HOST` 时只监听 loopback。
- 非法 JSON id 全部 400 JSON。
- 损坏 dependencies 数据后控制台仍可进入。
- 邮件 API 首次失败后表单可恢复。
- 停用来源无法通过直接 API 安装。

### 批次 2：生命周期、迁移与恢复（建议单独发布，需备份）

| 顺序 | 问题 | 改动 |
|---|---|---|
| 1 | F-02 森空岛同日中断 | `last_auto` 只认 completed；明确中断重试语义 |
| 2 | F-03 安装 BaseException | worker 终态收敛 |
| 3 | F-04 迁移冲突/schema 漂移 | 冲突检测、逐行校验、标记后置 |
| 4 | F-07 循环依赖 running 标志 | 清 0 并记录 |
| 5 | F-11 卸载 last_run | 删除 `module_last_run` |
| 6 | F-12 激活失败清理 | 注册失败调用 quiesce/stop |
| 7 | V-02 旧账号 token | 迁移后标记/刷新 |

**特点**：包含数据迁移和生命周期语义变化，必须：

1. 停止容器；
2. 备份整个数据卷；
3. 执行离线迁移/校验脚本；
4. 启动后核对插件版本、启用状态、SQLite `quick_check`；
5. 验证“中断恢复不重复提交”和“失败可重试”。

### 批次 3：AI、前端与长期维护（可跟随常规版本）

| 顺序 | 问题 | 改动 |
|---|---|---|
| 1 | F-13 AI 维护状态 | 成功后再写 `maintenance_state` |
| 2 | A-04 数据保留 | 各插件清理任务 |
| 3 | V-01 旧事件 end | 防御性空值处理 |
| 4 | V-03 同源 fallback | 无头请求显式标记 |
| 5 | V-04 bootstrap 来源 | 统一产品语义并补测试 |
| 6 | V-05 反向代理 | 文档和可选 ProxyFix/Cookie Secure |
| 7 | A-01/A-03/A-05 | 细粒度锁、缓存校验、后台化长请求 |

---

## 6. 回归验收清单

建议至少新增以下合成测试（无需真实账号/网络）：

| ID | 用例 | 预期 |
|---|---|---|
| F-01 | 无 `TASKDOCK_LAN_HOST` 启动 | 仅 loopback 监听；LAN 访问失败 |
| F-02 | 预置 `daily_run=running`，同日重启 | `last_auto` 空；到期自动执行一次；completed 不重跑 |
| F-03 | 安装 operation 抛 `SystemExit` | job 终态 failed；下一次 submit 可启动 |
| F-04 | 迁移目标存在同主键不同值 | 整体回滚；migration 标记不存在 |
| F-04 | 源表缺目标 NOT NULL 列 | 明确失败或按默认值成功，不静默丢行 |
| F-05 | `/api/sources`、`/api/updates` 传 list/dict id | 400 JSON，不是 500 |
| F-06 | 预置损坏 dependencies 配置 | `/api/dependencies` 200 + 默认值；前端可初始化 |
| F-07 | 预置 A↔B 循环 running | 启动后 running=0，错误记录一次 |
| F-08 | `/api/mail` 首次 500、第二次 200 | 表单恢复可编辑 |
| F-09 | 设置不可达代理 + mock transport | 请求不走环境代理，仍走测试 transport |
| F-10 | 停用来源后直接 API 安装 | 400/403；启用后成功 |
| F-11 | 卸载后重装 | `last_run` 为空 |
| F-12 | Addon exports 非 dict | 返回 ModuleError；stop 被调用 |
| F-13 | AI `runMaintenance` 首次抛错 | 下一 tick 重试，成功后不再重试 |
| V-01 | `start` 有值、`end=None` | 不抛异常，显示时间不完整 |
| V-02 | 旧账号仅 stoken/mid | 兑换/便笺返回可读重新登录提示 |
| A-04 | 时间推进多日 | 旧事件/通知/结果按策略清理 |
| A-01 | 无关插件启停并发 | 不互相阻塞超过约定时间 |

现有测试已覆盖不少关键路径，可作为回归基础：

- `test_manager.py:345-370`：工作台 update_guard 释放调度锁、可在 guard 内停止工作台；说明该处**不是**我最初怀疑的死锁点，已在审查中排除。
- `test_audit_access.py`：LAN setup、同源写入、框架/插件 frame boundary。
- `test_audit_network.py`：跨日提醒、feed rollover、notes/event guard。
- `test_audit_redemption.py`：兑换幂等、待核实、冷却重试。
- `test_audit_runtime.py`：本地包大小、ZIP 路径、来源回退、失败回滚。
- `test_modular_storage.py`：旧数据迁移、原子回滚、密文重加密。
- `test_framework_fixes.py`：慢安装不阻塞无关生命周期、更新回退、退避。
- `test_review_2112.py`：登录限流、私钥/数据库权限、AI stderr 脱敏。

---

## 7. 覆盖清单

| 范围 | 文件/入口 | 审查结论 |
|---|---|---|
| 框架入口、会话、路由 | `app.py`、`templates/index.html`、`static/app.js` | 覆盖；F-01、F-05、F-06、V-03、V-05 |
| LAN 登录/密码 | `lan_access.py`、`templates/access.html`、`static/access.js` | 覆盖；限流、会话代际、CSRF 基本正确；F-01、V-05 |
| 生命周期、包校验、更新 | `module_runtime.py`、`dock_manager.py`、`installation_tasks.py` | 覆盖；F-03、F-04、F-07、F-10、F-11、F-12；ZIP 边界未发现可确认绕过 |
| 独立依赖环境 | `plugin_environment.py`、`dependency_sources.py` | 覆盖；依赖固定版本、无 URL/路径、子进程隔离；A-06 |
| 持久化、加密、迁移 | `plugin_storage.py`、`scripts/migrate_plugin_data.py` | 覆盖；F-04、V-02 |
| 公共导航/UI | `static/`、`templates/`、`plugin-ui.js` | 覆盖；未发现 `innerHTML/eval` 等 sink；F-08 |
| 自动化工作台 | `automation-workspace/` 全部 | 覆盖；调度、锁、日报、邮件代理；F-08、V-02 |
| 米游社账号 | `miyoushe-account/` 全部 | 覆盖；协议、Cookie/扫码/短信、HumanCheck、存储；V-02 |
| 米游社签到 | `miyoushe-sign/` 全部 | 覆盖；签到、重试、日报、排期；未发现新确认缺陷 |
| 原神兑换码 | `genshin-redeem/` 全部 | 覆盖；幂等、冷却、待核实、批次；未发现新确认缺陷 |
| 邮件通知 | `mail-delivery/` 全部 | 覆盖；SMTP TLS/STARTTLS、部分拒收、不确定状态、日报队列；未发现新确认缺陷 |
| 森空岛账号/签到 | `skland-account/`、`skland-sign/` 全部 | 覆盖；F-02；账号协议、重试、stop/guard 基本正确 |
| RSS/Atom | `feed-subscriptions/` 全部 | 覆盖；DNS/IP 固定、XML 限制、摘要去重；未发现新确认缺陷 |
| 游戏版本提醒 | `game-updates/` 全部 | 覆盖；F-09；来源、排期、邮件去重、基线逻辑 |
| 原神活动通知 | `genshin-events/` 全部 | 覆盖；F-09；V-01；事件合并、通知去重 |
| 原神便笺 | `genshin-notes/` 全部 | 覆盖；V-02；树脂周期、提醒保护 |
| 网页变化监控 | `webpage-monitor/` 全部 | 覆盖；用户 URL 的 SSRF/重定向/DNS 防护较完整，未发现确认绕过 |
| AI 签到桥接 | `ai-checkin/`、`module_build/ai/src/{bridge,http,vault,scheduler,db,service}.ts` + 平台适配器 | 覆盖核心边界与适配器；F-13、A-02；平台域名白名单、AES-GCM 信封、凭据不返回页面 |
| 旧采集/兑换兼容 | `code-discovery/`、`code-redemption/` | 覆盖接口兼容；依赖工作台旧适配器 |
| 离线升级/迁移脚本 | `scripts/migrate_plugin_data.py`、`offline_plugin_schedules.py`、`audit_maintenance.py` 等 | 覆盖入口和关键校验；F-04 |
| 测试 | `tests/` 38 个文件 | 只读审阅，未执行；用于确认既有覆盖和定位缺口 |

---

## 8. 不纳入缺陷的裁剪/缺件

以下不是代码缺陷，不能作为审查结论：

- 缺少 `bundled-catalog/catalog.json` 和 `catalog/`，导致 `Dockerfile` 的 `COPY bundled-catalog/` 在快照中不可构建；README 已说明排除安装包/构建产物。
- 缺少 `static/vendor/lucide.min.js`：第三方压缩前端库被裁剪；页面图标会缺失，但不属于业务代码缺陷。
- 缺少 AI `bridge.mjs` 预构建 bundle：`ai-checkin` 在快照中无法实际启动；源码在 `module_build/ai/src` 中可按说明构建。
- 缺少私有 `miyoushe-captcha` 插件及私有验证码实现；不计入插件清单缺陷。
- `REPOSITORY=example-owner/taskdock-modules`、测试 IP、合成凭据均是脱敏占位符。
- `Dockerfile.upgrade` 依赖本地基础镜像和完整构建环境，静态包中无法验证其构建结果。

---

## 9. 最终判断

- **没有发现默认 compose 部署下的未授权远程管理入口**：默认 `127.0.0.1:8081` + `Host` 校验 + 登录密码路径是有效的；但 F-01 的 fail-open 结构仍是高风险部署问题，建议优先修复。
- **最值得先修的运行正确性问题**：F-02（森空岛中断）、F-03（安装任务卡死）、F-04（迁移冲突）、F-05/F-06（500 导致控制台不可用）、F-08（邮件表单锁死）。
- **最值得先修的防御问题**：F-01、F-09、F-10。
- **没有确认的严重 SSRF/路径穿越漏洞**：用户 URL 的网页监控/RSS 防护比一般实现更严格；ZIP 解包边界也较完整。剩余是数据卷信任、代理/DNS、缓存包二次校验等纵深问题。
- **插件同进程信任边界仍然存在**：插件与框架共享 Python 进程和权限，`Content-Security-Policy`/frame boundary 不是代码隔离；这属于既定架构，不应被误认为安全沙箱。
