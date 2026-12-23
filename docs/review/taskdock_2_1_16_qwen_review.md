# TaskDock 2.1.16 脱敏源码静态审查报告

## 一、审查范围与方法

- **方式**：纯静态、只读。仅使用 `read`/`glob`/`grep` 阅读当前目录源码；未访问上级目录、网络或真实服务，未写文件、未执行 Shell、未做任何复现/载荷/利用。
- **入口**：按 `README.md` 的范围表逐层展开（`app.py`/`lan_access.py` → `module_runtime.py`/`dock_manager.py`/`plugin_environment.py`/`installation_tasks.py`/`plugin_storage.py` → `modules_src/*` → `module_build/ai/src/*` → `static/`/`templates/` → `scripts/`/`tests/`/`docs/`）。
- **判定分级**：每条发现标注 **[证实]**（可从源码直接核对的行为）/ **[待验证]**（需运行期或完整环境证据）/ **[架构建议]**（非缺陷的改进机会）。
- **裁剪内容不计缺陷**：`bundled-catalog/`、`catalog/`、`packages/`、`static/vendor/lucide.min.js`、`modules_src/ai-checkin/bridge.mjs`、`module_build/ai/dist/`、`miyoushe-captcha` 私有验证码实现与模型、生产配置/凭据/运行数据、`docs/deploy-*.md`、`scripts/deploy_mail_recipients.sh`、`scripts/export_review_source.py` 等按 README 声明排除，均不作为缺陷。

## 二、总体评价

这是一套**防御性设计成熟度明显高于同类自托管项目**的代码。值得肯定的已核实做法：

- **出站收敛**：AI 桥接 `http.ts` 硬编码 17 个 API 域名 + 独立授权页白名单，`redirect:'error'`、拒绝凭据/非标准端口、1 MB 响应上限、15 s 超时；RSS/网页监控用「解析后全部地址公网校验 + 连接已校验数字地址 + 保留 TLS hostname」抗 DNS rebinding（`feeds.py`、`webpage-monitor/fetch.py`）。
- **外部写操作幂等**：兑换 `genshin-redeem` 提交前持久化 `sending` 声明、重启转 `uncertain`、不自动重发；SMTP 用 `getreply` 钩子区分 354 前后断连（`notifications.py:114-154`）；签到/活动/版本提醒均有「待核实不重放」与崩溃恢复。
- **包校验**：ZIP 仅 Stored/Deflate、路径白名单 + 设备名 + 符号链接 + 大小写碰撞拒绝、解包预算、`compile()` 语法检查不执行（`module_runtime.extract`）。
- **生命周期**：`quiesce→drain(10s)→stop`、`update_guard` 在生命周期锁外进入/退出、提交前重核对目录与依赖参与者身份、失败回退旧包并恢复运行态。
- **前端**：全部 `textContent`/`createElement`，全仓库无 `innerHTML`/`eval`/`document.write`；插件 API 用 `X-Local-Token` + `SameSite=Strict` + 框架 `same_origin_write` 双层 CSRF 防护。
- **测试**：314 个合成测试覆盖回退、并发、跨日、邮件幂等、SSRF、限流等关键路径。

下面列出需要处理的问题与机会。

---

## 三、证实的行为问题（可核对，附最小修复与回归验收）

### C1｜AI 备份「含密钥」选项因文件名不一致而静默失效 [证实]
- **位置**：`module_build/ai/src/service.ts:731`（`path.join(dataDir, '.master-key')`）对照 `module_build/ai/src/bridge.ts:16`（`join(directory, 'master.key')`）。
- **触发**：`runBackup({includeKey:true})` 时 `fs.existsSync('.master-key')` 恒为 false（实际密钥文件是 `master.key`），`keyFile` 恒为 null。
- **影响**：加密 DB 备份（`secret_enc` 用该密钥）在勾选「含密钥」时仍不含密钥；异地恢复时若无单独保存的 `master.key` 则备份不可用。属数据可恢复性缺陷。当前 `backupIncludeKey` 默认 false 且工作台 UI 未暴露该开关（`credit.js`/`app.py` 仅传 4 个字段），故为**潜伏**路径，但代码行为确凿。
- **最小修复**：`service.ts:731` 改为 `path.join(dataDir, 'master.key')`（与 bridge 一致）。
- **回归验收**：新增/扩展 `storage-recovery.mjs`：`runBackup({keep:1,includeKey:true})` 后断言 `key-*.txt` 存在且字节等于 `master.key`；`prune('key-')` 保留最新一份。

### C2｜安装工作线程仅捕获 `Exception`，`BaseException` 会永久卡死安装队列 [证实]
- **位置**：`installation_tasks.py:66`（`except Exception as exc:`）。
- **触发**：`operation()` 抛出 `SystemExit`/`KeyboardInterrupt` 等 `BaseException` 时，`work()` 不进入状态更新分支，`self.current["state"]` 停留在 `"running"`。
- **影响**：此后所有 `submit()` 被 `installation_tasks.py:79-80` 拒绝（"已有插件安装任务"），直到进程重启；`close()` 仅 join 25 s。安装/更新/环境修复全部不可用。框架自身路径多抛 `ValueError` 子类，触发概率低，但属确定性防御缺口。
- **最小修复**：将 `except Exception` 改为 `except BaseException`（或在 `finally` 中兜底把未终结的 `current` 置为 `failed`）。
- **回归验收**：`test_installation.py` 注入抛 `SystemExit` 的 operation → 断言 job 终态为 `failed`/`cancelled` 且下一次 `submit` 被接受。

### C3｜米游社签到日报/明细在无备注时回退展示完整账号 UID [证实]
- **位置**：`modules_src/miyoushe-sign/storage.py:148`（`name = account.get("note") or account.get("nickname") or f"账号 {uid}"`）。
- **触发**：账号未设备注。`accounts()` 返回的凭据字典无 `nickname` 键，故恒回退到 `f"账号 {完整uid}"`。
- **影响**：该 `account_name` 经 `report_items → daily_report → mail-delivery report_text` 进入**多收件人日报邮件**（最多 20 人），也进入工作台明细。与项目其余处的脱敏策略不一致（AI 用「账号尾号」、森空岛用「尾号」、角色用 `masked()`），向所有收件人泄露完整米游社账号 ID。
- **最小修复**：回退改为 `f"账号尾号 {uid[-4:]}"`（复用 `masked`）。
- **回归验收**：`test_sign_presentation.py`/`test_daily_aggregation.py`：无备注账号的 `report_items`/日报正文仅含尾号，不含完整 uid。

### C4｜插件源仓库校验允许 `.`/`..` 路径段 [证实]
- **位置**：`dock_manager.py:179`（`re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)`）。
- **触发**：管理员保存 `repository="a/.."` 或 `"../b"` 可通过校验；`module_runtime.github_request:415` 拼入 `https://api.github.com/repos/{repository}/contents/{path}`，httpx 规范化点段后请求路径可能逸出预期仓库前缀。
- **影响**：低。主机固定为 `api.github.com`、凭据仅发往该主机、属管理员信任边界；但会导致难以排查的 404/指向非预期 API 路径，削弱「来源=固定仓库」的语义。
- **最小修复**：校验时拒绝任一段为 `.`/`..`（或要求两段均非纯点）。
- **回归验收**：`test_manager.py`：`save_source(repository="a/..")` 抛 `ModuleError`；合法 `owner/repo` 仍通过。

### C5｜自定义依赖镜像「安装路径」不执行「探测路径」的地址策略 [证实]
- **位置**：`dependency_sources.py:30-55`（`validate` 仅查 https/端口/凭据/字符）对照 `66-84`（`mirror_address_allowed`/`mirror_probe_addresses` 拒绝回环/链路本地/特殊地址）；`plugin_environment.py:270-289` 安装直接用 `registry()`，不调用探测。
- **触发**：管理员设 `custom=https://127.0.0.1/…` 或 `https://169.254.169.254/…`，点「测试连接」会被拒，但直接安装插件时 pip/npm 仍会连接该地址（探测是可选步骤）。
- **影响**：低-中。属管理员配置信任边界内的 SSRF/策略不一致；探测与安装两套策略不一致易误导。另有探测→安装之间的 DNS rebinding 窗口。
- **最小修复**：安装前对 custom 主机做一次 `mirror_probe_addresses` 式解析校验（或明确文档化「custom 为管理员可信地址，安装不复核」并统一二者）。
- **回归验收**：`test_dependencies.py`：custom 指向回环/链路本地时 `install_dependencies` 在起子进程前拒绝。

### C6｜森空岛签到失败分类依赖精确字符串匹配 [证实]
- **位置**：`modules_src/skland-sign/service.py:38-50`（`failure()` 用 `message in (...)` 与 `re.fullmatch(r"签到接口返回错误码 …")`）对照 `skland-account/protocol.py` 的文案。
- **触发**：协议层文案一旦改动，分类静默退化。
- **影响**：维护性/正确性脆弱。当前失配方向是安全的（落入 `uncertain`→不自动重试），但「明确拒绝可重试」与「认证失败」的区分依赖文案同步，跨插件耦合隐蔽。
- **最小修复**：改用异常类型/错误码（`AuthError.code`、`RetryableError.retryable`、专用拒绝异常）分类，文案仅用于展示。
- **回归验收**：`test_skland.py`：修改协议文案后分类不变；认证失败/明确拒绝/传输失败三分支仍正确。

### C7｜旧版 `code-redemption` 缺少「待核实」持久保护（遗留插件） [证实]
- **位置**：`modules_src/code-redemption/__init__.py:70-86`。
- **触发**：`client.redeem` 抛 `APIError`（可能已发出）时仅本轮 `blocked`，无持久 `uncertain` 记录；下一轮扫描因无 `redemption` 结果行会再次提交该码。
- **影响**：歧义失败后可能重复兑换。`genshin-redeem 1.1.5` 已用 claim/uncertain 修复；本插件与 `code-discovery` 按 `docs/plugins/code-redemption.md` 仅作迁移参考保留，当前工作台 1.4.0 不调用它们。属**已知遗留风险**，非新缺陷。
- **最小修复**：在目录中将其标记 `retired`（或在文档/页面明示「勿与新版同时启用自动兑换」），避免误装。
- **回归验收**：目录构建后默认安装列表不含 retired 项；已安装实例仍可手动操作。

---

## 四、待验证的风险（需运行期/完整环境证据）

### V1｜AI `tick` 在多账号下可能超过桥接 120 s 回复超时 [待验证]
- **位置**：`module_build/ai/src/scheduler.ts:110-222`（逐账号串行网络调用，每次 15 s 超时）对照 `modules_src/ai-checkin/credit_bridge.py:26,84-87`（`reply_timeout=120`，超时 kill 进程）。
- **推断**：约 8+ 账号同时到期（额度刷新 + 签到）时单轮 `tick` 可能 >120 s，Python 侧 kill 桥接。`signin_retry.used=1` 已在调用前消费（`scheduler.ts:158`），若 kill 发生在 `runCheckin` 期间且 journal 为 `retryable`，下一轮 `retry.used` 为真 → 直接顺延次日，**当日重试丢失**；`pending` 声明可经只读核实恢复。
- **需证据**：多账号 + 慢适配器的合成计时测试。
- **建议**：给 `tick` 设预算（每轮处理子集并持久化进度）或自适应超时；回归：20 账号慢适配器下多轮 tick 完成且重试不丢。

### V2｜`fetch_asset` 对 `bundled` 源在 `catalog_root` 而非 `bundled_root` 找资源 [待验证]
- **位置**：`module_runtime.py:466-473`（`local = self.catalog_root / ("assets/"+sha)`，`source in ("local","bundled","cache")` 缺失即报错）。
- **推断**：随附插件若声明 `runtime.assets`，资源应随 `bundled-catalog/assets/` 分发，但代码只查 `/catalog/assets/`。当前 `build_catalog.py:40-47` 仅随附 `automation-workspace`（无 runtime），故无现网触发。
- **需证据**：构造带 assets 的 bundled 插件安装。
- **建议**：bundled 源改查 `self.bundled_root/assets`；回归：离线 bundled 带资源插件可安装。

### V3｜Docker NAT 下登录限流与浏览器设密的可用性 [待验证]
- **位置**：`lan_access.py:64-75`（按 `remote_addr` 限流）、`96-100`（`local_setup` 要求回环 `remote_addr`）；`compose.yaml:9-10`（仅 `127.0.0.1:8081:8080`，未发布 8082）。
- **推断**：bridge 网络下所有 LAN 客户端共享网关 IP → 每地址 8 次失败上限实际为全局，易被锁死；全局 32 次/60 s 亦构成限流 DoS。端口映射使容器内 `remote_addr` 非回环 → 浏览器设密不可用（与「终端优先」文档一致）。`TRUSTED_HOSTS` 仅允许 IP 字面量，用主机名访问会 400。
- **需证据**：真实 Docker/反代部署。
- **建议**：文档明示「反代/NAT 需配置可信代理或按会话限流」；设密默认走 `python lan_access.py`。

### V4｜`genshin-events.reminders` 假设 `start` 非空时 `end` 必非空 [待验证]
- **位置**：`modules_src/genshin-events/storage.py:214,216`（`min(event["start"]+900, event["end"])`、`event["end"] - …`）。
- **推断**：正常解析 `event_timing` 成对返回 start/end，`merge_timing` 证据也成对；仅当遗留/损坏 payload 出现 `start` 有值而 `end=None` 时抛 `TypeError`，使该轮 sync 中断。
- **需证据**：旧版本 DB 样本。
- **建议**：加 `end is None` 守卫（防御性）。

### V5｜`update_protection` 用 `id(addon)` 比对参与者身份 [待验证]
- **位置**：`dock_manager.py:446-447,486-487`。
- **推断**：guard 持有 addon 引用故其 id 稳定；但 `running` 参与者在两次 `update_protection` 之间若被停-启替换，旧对象回收后新对象可能复用 id → 误判「未变化」。概率极低，且提交仍在 operations 锁内重核对依赖/计划。
- **建议**：改用对象身份或递增实例令牌；属加固而非现网缺陷。

---

## 五、架构建议与改进机会（非缺陷）

| 编号 | 主题 | 位置 | 建议 |
|---|---|---|---|
| A1 | 框架/插件 SQLite 未启用 WAL | `plugin_storage.py:52-59` | 8 Waitress 线程 + 调度线程 + `track_call` 写 `last_run` 存在写竞争（10 s busy 超时兜底）。AI 桥接已用 WAL。建议框架/插件连接统一 `journal_mode=WAL` 降低停顿。 |
| A2 | 轮询负载 | `static/app.js:1227`(5 s×4 端点)、workspace 5 s、skland-sign 2 s、monitor 2.5 s、feeds 5 s | 多插件常驻高频轮询，`/api/modules` 每次多 DB 读 + `catalog()`。建议引入 revision/ETag 增量与合并端点，NAS 上降 CPU/IO。 |
| A3 | 子进程代理变量 | `plugin_environment.py:193-197` | 已剥离 `PIP_*/NPM_CONFIG_*/PYTHON*`，但保留 `HTTP(S)_PROXY/ALL_PROXY`。`trust_env=False` 仅覆盖 httpx。建议按需剥离或文档化代理继承。 |
| A4 | 停止失败留「停止中」 | `module_runtime.py:811-835` | 与文档一致（可重试），但 `stop()` 永久失败时模块卡死至重启，无强制卸载。属同进程信任模型的取舍，建议页面明示「需重启」终态。 |
| A5 | 卸载 `rmtree(ignore_errors=True)` | `module_runtime.py:878` | DB 行已删但包目录可能残留孤儿。建议失败时记录可见告警。 |
| A6 | 工作台登录锁覆盖上游网络 | `automation-workspace/app.py:362-444` | `login_lock` 在 QR/SMS 上游调用（12 s 超时）期间持有，慢上游阻塞所有登录操作。建议缩小锁范围或按 flow 串行。 |
| A7 | AI service 大量未接线表面 | `service.ts`（`getDay/saveReport/addTodo/calendar/listBackups/backupPath/historyCsv/listHistory` 等） | 这些方法未出现在 `bridge.ts` dispatch，产品不可达（仅测试/内部）。增加审计面与 C1 类潜伏 bug。建议裁剪或明确标注为内部/规划。 |
| A8 | AI `history` 表无保留清理 | `service.ts:187-201` | `runMaintenance` 仅清 snapshots/audit，history 每账号每日成功 +1 行，长期缓增。建议纳入保留策略。 |
| A9 | CSV 公式注入 | `service.ts:481-486` | `historyCsv` 引号包裹但未中和 `=,+,-,@` 前缀（当前未接线）。若将来暴露导出，建议前缀转义。 |
| A10 | Python 依赖未哈希锁定 | `requirements.txt`（范围约束） | 框架依赖用范围而非锁文件；插件 pip 无 `--require-hashes`。供应链可复现性可加强（Node 侧已有 package-lock）。 |
| A11 | `access_password` 未防文件缺失 | `lan_access.py:195-196` | 密码文件被外部删除时 `read_text` 抛 `FileNotFoundError`→500。建议存在性守卫。 |
| A12 | `getaddrinfo` 无超时 | `dependency_sources.py:79` | OS 解析可能超出 8 s 探测预算。建议设解析超时或异步。 |

---

## 六、分批升级计划

> 原则：每批独立可发布、可回退；先低风险确证修复，再可靠性，再架构/性能，最后加固与文档。插件改动按 `PLUGIN_DEVELOPMENT.md` 递增版本并 `build_catalog.py` 重建；框架改动递增 `FRAMEWORK_VERSION`。

### 批次 1 — 确证低风险修复（数据可恢复性 / 隐私 / 防御兜底）
- **内容**：C1（备份密钥文件名）、C3（UID 脱敏）、C2（`BaseException` 兜底）、C4（仓库点段校验）、A11（密码文件守卫）。
- **涉及**：`module_build/ai/src/service.ts`、`miyoushe-sign/storage.py`、`installation_tasks.py`、`dock_manager.py`、`lan_access.py`。
- **回归验收**：
  - AI：`storage-recovery.mjs` 含密钥备份断言通过；`npm --prefix module_build/ai test` 全绿。
  - 签到：无备注日报仅尾号；`test_sign_presentation.py`、`test_daily_aggregation.py` 通过。
  - 安装：注入 `SystemExit` 后队列可恢复；`test_installation.py` 通过。
  - 来源：`a/..` 被拒；`test_manager.py` 通过。
  - 全量 `python -m unittest discover -s tests` 通过（基线 313 通过/1 跳过）。
- **回退**：均为局部改动，恢复对应文件即可；C1/C3 不涉及 schema 变更，无需数据迁移。

### 批次 2 — 可靠性与出站策略一致性
- **内容**：V1（tick 预算/自适应超时）、C5（custom 镜像安装期校验）、A3（代理变量）、A6（登录锁范围）、C6（失败分类改异常码）、A5（卸载告警）。
- **涉及**：`scheduler.ts`/`credit_bridge.py`、`dependency_sources.py`/`plugin_environment.py`、`automation-workspace/app.py`、`skland-sign/service.py`、`module_runtime.py`。
- **回归验收**：
  - 多账号慢适配器合成测试：tick 分轮完成、当日重试不丢、桥接不被误杀。
  - `test_dependencies.py`：回环/链路本地 custom 安装前拒绝；代理变量剥离断言。
  - `test_skland.py`：文案改动后分类不变。
  - `test_runtime.py`/`test_manager.py`：停止/卸载/登录并发路径全绿。
- **回退**：V1 若引入进度持久化，需保证旧版可读（加字段不删字段）；其余可文件级回退。

### 批次 3 — 架构与性能（需基准与部署验证）
- **内容**：A1（WAL）、A2（轮询增量/合并）、V3（限流/设密部署文档与可信代理）、A4（停止终态提示）、C7（遗留插件 retired）。
- **涉及**：`plugin_storage.py`、`static/app.js` 及各插件前端、`lan_access.py`、`docs/`、`catalog.json`。
- **回归验收**：
  - WAL：`test_review_2112.py` 外键/权限断言 + 并发写压测无 `SQLITE_BUSY` 停顿；`PRAGMA quick_check` 全库 ok。
  - 轮询：UI 冒烟（`ui_*.cjs`）三宽度通过；空闲轮询请求数下降。
  - 限流：真实 Docker/反代下按会话限流生效、终端设密可用。
  - 遗留：retired 项不出现在默认列表。
- **回退**：WAL 切换需停机备份数据卷（`-wal/-shm` 侧车）；按 `scripts/audit_maintenance.py` 冷校验流程回退。

### 批次 4 — 加固、清理与文档
- **内容**：V2（bundled 资源路径）、V4（end 守卫）、V5（实例令牌）、A7（裁剪未接线表面）、A8（history 保留）、A9（CSV 中和）、A10（依赖锁定）、A12（解析超时）、文档同步。
- **回归验收**：对应新增合成测试 + 全量回归 + `build_catalog.py` 校验通过；`docs/plugins/*` 与 `PLUGIN_INVENTORY.md` 版本一致。
- **回退**：文件级；A7 裁剪前确认无内部调用方。

---

## 七、覆盖清单

**框架核心（逐行读）**：`app.py`、`lan_access.py`、`module_runtime.py`、`dock_manager.py`、`plugin_environment.py`、`installation_tasks.py`、`plugin_storage.py`、`dependency_sources.py`、`task_timeline.py`、`framework_releases.py`。

**业务插件（全部 15 个，含 `__init__`/service/storage/app/protocol/sources/schedule 及前端）**：`automation-workspace`（app/tasks/reports/__init__ + static/app.js、credit.js、verify.js + templates）、`miyoushe-account`（__init__/storage/miyoushe/passport）、`miyoushe-sign`（__init__/storage/schedule）、`genshin-redeem`（__init__/storage/schedule）、`skland-account`（__init__/storage/protocol/app + accounts.js）、`skland-sign`（__init__/service/storage/app + sign.js）、`mail-delivery`（__init__/notifications/storage）、`ai-checkin`（__init__/credit_bridge）、`genshin-events`（__init__/service/sources/storage/app）、`genshin-notes`（__init__/service/storage/app）、`game-updates`（service/sources/storage/app + updates.js）、`feed-subscriptions`（feeds/service/storage/app + feeds.js）、`webpage-monitor`（fetch/service/storage/app + monitor.js）、`code-discovery`、`code-redemption`；全部 `module.json`。

**AI 桥接 TypeScript（逐行读）**：`bridge.ts`、`http.ts`、`scheduler.ts`、`db.ts`、`service.ts`、`vault.ts`、`jwt.ts`、`time.ts`、`errors.ts`、`summary.ts`(类型)、`platforms/{index,types,qoder,zcode,minimax,trae,workbuddy,codearts}.ts`；`package.json`、`tsconfig.json`；测试 `http-safety.mjs`、`storage-recovery.mjs`、`sign-retry.mjs`。

**前端/模板**：`static/app.js`、`access.js`、`plugin-ui.js`、`scrollbars.js`；`templates/index.html`、`access.html`；各插件 `templates/index.html`、`verify.html`；全仓库 `innerHTML/eval/document.write` 扫描（无命中）。

**脚本**：`migrate_plugin_data.py`、`offline_plugin_schedules.py`、`upgrade_installed.py`、`audit_maintenance.py`（全）、`build_catalog.py`、`dev_server.py`、`scripts/README.md`。

**配置/文档/测试**：`compose.yaml`、`Dockerfile`、`Dockerfile.upgrade`、`requirements.txt`、`.dockerignore`、`README.md`、`CHANGELOG.md`、`PLUGIN_INVENTORY.md`、`PLUGIN_DEVELOPMENT.md`、`docs/review-development.md`、`docs/plugins/{genshin-redeem,ai-checkin,automation-workspace}.md`；`tests/` 全部 38 个文件的用例名清单（314 用例）及关键恢复/幂等/SSRF 用例抽样。

**未计入缺陷的裁剪项**：见第一节。

---

**结论**：未发现可被远程未授权利用的高危漏洞；出站白名单、幂等与包校验防线扎实。需优先处理的是 **C1（备份密钥失效，数据可恢复性）**、**C3（日报 UID 泄露）**、**C2（安装队列卡死兜底）** 三项确证问题，以及 **V1（多账号 tick 超时丢重试）** 这一需合成计时验证的可靠性风险。其余为策略一致性、性能与加固机会，按上述四批推进即可。
