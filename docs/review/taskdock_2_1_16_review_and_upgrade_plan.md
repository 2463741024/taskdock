# TaskDock 2.1.16 代码审查报告与后续升级计划

- **审查对象**：`TaskDock-2.1.16-Gemini.zip`（框架版本 `2.1.16`）
- **审查日期**：2026-12-05
- **技术栈概览**：Python 3.12 + Flask + Waitress 核心（10 个核心 `.py` 文件）、15 个 `modules_src/` 业务插件、TypeScript/Node 24 AI 签到桥接子模块（`module_build/ai/`）、38 个测试文件（8,197 行）、非 root Docker 运行环境（`10001:10001`）
- **核心产品约束**：
  1. **保留纯 SMTP 邮件通知**（`mail-delivery`），不引入第三方推送通道（如 Bark、飞书、钉钉、Apprise 等）。
  2. **坚持安全边界优先**：不开放任意在线脚本编辑或通用 Shell 执行器，所有扩展继续通过带 SHA-256 校验与显式能力声明的插件包机制运行。
  3. **增加登录状态保留**：同时覆盖浏览器关闭与容器重启场景，且保留改密自动吊销与全局强制下线能力。

## 一、现状评估与 2.1.11→2.1.16 已改进项确认

v2.1.16 的整体安全基线和工程纪律已非常扎实：非 root 容器隔离、流式 ZIP 解包限流（`module_runtime.py:read_package_entry`）、`O_NOFOLLOW` + `0o600` 私有文件权限控制（`plugin_storage.py:private_file`）、自定义镜像源 DNS 绑定校验（`dependency_sources.py:probe_custom_mirror`）、前端零 `innerHTML` 注入点，以及完备的单元测试体系。

此前 2.1.11 阶段指出的主要问题在 2.1.12–2.1.16 中均已验证解决：
- ZIP 流式解压大小上限与压缩方式白名单已落地（`module_runtime.py:48-72`）。
- `InstallationTasks.submit()` 的线程启动与异常回滚已纳入锁保护（`installation_tasks.py:76-93`）。
- `catalog.key` 与 `modules.sqlite3` 权限强制收敛至 `0o600`，SQLite 已启用 `PRAGMA foreign_keys=ON`（`plugin_storage.py:14-59`）。
- `credit_bridge.py` 已补充 `drain_stderr` 错误分类摘要日志（`modules_src/ai-checkin/credit_bridge.py:99-111`）。
- `miyoushe.py` 重复文件及 `module_build/ai` 未使用的 `mailer.ts`/`nodemailer` 依赖已清理。

## 二、项目结构与架构层面审查发现

### 1. 框架核心与第一方业务插件存在反向硬编码耦合（P1）
- **位置**：
  - `dock_manager.py:15-16, 438-440`：硬编码业务插件集合 `WORKSPACE_TASKS`（内含源码中已不存在的 `"miyoushe-captcha"`），并在 `update_protection()` 中将它们的更新守卫特判代理到 `"automation-workspace"`。
  - `dock_manager.py:239, 268`：`bootstrap()` 硬编码首次部署引导插件为 `"automation-workspace"`。
  - `plugin_storage.py:88-129`：框架级持久化基类 `Database.migrate_legacy()` 直接写死了历史路径 `automation-workspace/miyoushe.sqlite3`、表名 `settings` 与 `key != "smtp"` 的具体业务字段判断。
  - `module_runtime.py:762-765`：`track_call()` 用硬编码的方法名集合（`{"check", "quota"}`、`{"run", "check", "scan", "redeem", ...}`）决定是否写入 `module_last_run`。
- **影响**：核心宿主层掺杂了第一方插件的私有知识，新增插件时容易被迫改动框架代码。
- **建议**：通过 `module.json` 或 `Addon` 声明式字段（如 `guard_delegate`、`bootstrap_default`、可追踪操作列表）把业务元信息移回插件侧；将 `migrate_legacy()` 下沉为一次性迁移工具或由对应插件自身维护。

### 2. 插件架构呈“双轨制”，`automation-workspace` 仍为遗留巨石中枢（P1）
- **现状**：
  - 新一代插件（`skland-account`、`skland-sign`、`webpage-monitor`、`feed-subscriptions`、`game-updates`、`genshin-events`、`genshin-notes`）各自独立持有 `app.py`、`service.py`、`storage.py`、模板与静态资源，均实现了 `update_guard` 与 `quiesce`。
  - 遗留体系（`automation-workspace` + `miyoushe-*` + `genshin-redeem` + `mail-delivery` + `ai-checkin` + `code-discovery` + `code-redemption`）仍围绕 1,019 行 Python + 954 行 JS + 256 行 HTML 的 `automation-workspace` 运转；`code-discovery`（26 行）与 `code-redemption`（91 行）反向 `require("automation-workspace")` 并直接操纵其内部 `tasks.store`。
- **建议**：分阶段将米游社签到/兑换与工作台解耦，让业务子插件各自拥有 `update_guard`/`quiesce`，消除业务插件反向依赖 UI 工作台的倒置关系。

### 3. 缺乏统一的插件 Web 与安全抓取 SDK，安全样板多处重复（P0/P1）
- **Flask 安全样板重复**：7 个独立插件的 `app.py` 与 `automation-workspace/app.py` 重复拷贝了 `SECRET_KEY`、`MAX_CONTENT_LENGTH`、`SESSION_COOKIE_*`、`TRUSTED_HOSTS`、`X-Local-Token` CSRF 校验和 CSP 响应头。
- **SSRF 防护三处分叉**：`dependency_sources.py`、`modules_src/webpage-monitor/fetch.py`、`modules_src/feed-subscriptions/feeds.py` 各自手写了一套 `public_ip` + DNS 校验 + `http.client` 流式读取，策略细节与多地址回退行为不一致。
- **建议**：在框架层提供 `plugin_web.py`（统一插件 Flask 工厂）和 `plugin_http.py`（统一安全出站与多地址回退），插件仅声明路由与业务规则。

### 4. 根目录平铺与 `scripts/` 脚本膨胀（P2）
- 根目录平铺 10 个核心 `.py` 文件，缺少 `taskdock/` 包命名空间，插件直接通过顶级模块名导入，存在命名冲突风险。
- `scripts/` 目录堆积 49 个文件（36 个 `.py` + 12 个 `.cjs` + `README.md`），大量为历史一次性发布/离线迁移脚本（如 `build_offline_2_1_11.py`、`build_offline_2_1_12.py`、`build_events_release.py`、`build_layout_release.py` 等）。建议将历史脚本归档至 `scripts/legacy/`，保留参数化的统一构建与维护入口。

### 5. 前端单文件过长（P2）
- `static/app.js` 达 1,232 行（38 个顶层函数），`modules_src/automation-workspace/static/app.js` 达 700 行。可在保持零构建链的前提下，利用浏览器原生 ES Modules（`<script type="module">`）按路由/功能拆分。

## 三、项目实现层面的具体缺陷

| 优先级 | 类别 | 问题详情与精确位置 | 修复方案 |
| --- | --- | --- | --- |
| **P0** | 网络可靠性 | `modules_src/webpage-monitor/fetch.py:82` 与 `modules_src/feed-subscriptions/feeds.py:62` 仅连接 `getaddrinfo()` 返回的 `addresses[0]`；在无公网 IPv6 的 NAS/Docker 容器访问双栈域名时，命中 AAAA 记录会直接失败而不回退 IPv4 | 复用 `dependency_sources.py:98-113` 的多地址循环回退逻辑，收口至公共 `plugin_http.py` |
| **P0** | 网络安全 | `modules_src/game-updates/sources.py:223` 与 `modules_src/genshin-events/sources.py:165` 创建 `httpx.Client` 时遗漏 `trust_env=False`，与核心及其他插件策略不一致 | 统一显式设置 `trust_env=False`，防止宿主机代理环境变量或 `.netrc` 干扰 |
| **P0** | 存储并发 | `plugin_storage.py:52-59`（`connect_database`）未启用 SQLite `WAL` 模式（而 `module_build/ai/src/db.ts:100` 已启用），且高频短连接开关在多线程并发读写下易产生锁竞争 | 在 `prepare_database()` 启用 `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;`，并减少热路径上的重复连接开销 |
| **P1** | 并发封装 | `dock_manager.py:494-495, 598` 直接无锁访问 `self.hub.installations.thread` 与 `cancel_event` | 在 `InstallationTasks` 增加线程安全的 `is_cancelled_by_current_thread()` 方法 |
| **P1** | 锁一致性 | `module_runtime.py:696, 719` 在 `Hub.activate()` 遍历 `self.active` 时未持有 `self.lock`（写入在 734 行加了锁），依赖外层隐式持锁 | 在读取 `self.active` 时统一通过 `with self.lock:` 获取快照 |
| **P1** | 数据清理 | `module_runtime.py:868-878` 卸载插件时未清理 `module_last_run` 表残留记录 | 卸载事务中补充 `DELETE FROM module_last_run WHERE id=?` |
| **P1** | AI 桥接阻塞 | `modules_src/ai-checkin/credit_bridge.py:51` 用全局 `self.lock` 串行化所有命令，慢签到（最长 120s）会阻塞前端只读 `status` 查询与 `automation-workspace/__init__.py:65` 的 `update_guard` | 为 `status` 增加短时状态快照缓存，或允许只读状态不与长耗时 `check`/`tick` 共用同一阻塞锁 |
| **P1** | AI 子模块 | `module_build/ai/src/bridge.ts:34` 硬编码 `+08:00` 时区；`module_build/ai/src/db.ts:111` 的迁移解析正则 `/^CREATE (TABLE\|INDEX) (\w+)/` 对 `ALTER TABLE` 或 `CREATE UNIQUE INDEX` 会触发非空断言崩溃 | 从工作台配置透传时区；改用显式元数据或兼容 `ALTER`/`UNIQUE INDEX` 的迁移执行器 |
| **P2** | 模块拆分与测试 | `module_runtime.py`（910 行）与 `dock_manager.py`（630 行）职责过重；`tests/test_webpage_monitor.py:12` 跨测试文件导入 `test_skland` | 按 `manifest`/`archive`/`catalog`/`hub` 拆分运行时；抽离公共夹具至 `tests/helpers.py` |
| **P2** | 反代兼容 | `lan_access.py:66-70` 仅按 `request.remote_addr` 限流，若经 NAS 反向代理部署会导致所有客户端共享单一 IP 限流配额 | 若支持反代，增加显式受信任代理白名单 `TASKDOCK_TRUSTED_PROXIES` 解析真实来源 IP；否则在部署文档中明确直连约束 |

## 四、UI 与交互体验优化清单

1. **嵌入插件页布局由 `columns: 2` 改为 CSS Grid**
   - **位置**：`static/plugin-ui.css:22-35`。
   - **问题**：多列排版为“先纵后横”，内容高度变化时会触发整列重排跳动。
   - **改动**：统一改用 `display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); align-items: start;`（与 `plugin-ui.css:113-115` 的 `.platform-layout` 对齐）。
2. **合并双层固定顶栏，释放纵向可视空间**
   - **位置**：`templates/index.html:74-80`、`static/app.css:126-139`、`static/app.js:312`。
   - **问题**：面包屑栏（48px）与标题栏（约 60px）内容高度重复，合计占用约 110px 固定高度。
   - **改动**：合并为单行顶栏（左侧窄屏菜单按钮 + 页面层级/标题，右侧页级操作按钮），可释放 45–50px 纵向空间。
3. **消除主题闪烁（FOUC）与 iframe 切换白屏**
   - **位置**：`templates/index.html`、`static/app.js:189`、`static/plugin-ui.js:10-13`。
   - **改动**：服务端渲染 `index.html` 与插件页面时直接输出 `<html data-theme="...">`（兼容严格 CSP，无需内联脚本）；切换 `#workspace` iframe 时展示轻量加载指示直到 `load` 完成；插件热更新导致子会话失效时自动无感重载 iframe 而非直接抛 `403`。
4. **优化暗色模式层级与状态色阶**
   - **位置**：`static/ui.css:19-29, 118, 151`、`static/plugin-ui.css:60`。
   - **改动**：暗色模式将 `--surface` 从 `#191b1f` 微调至 `#1f2228` 与 `--bg` 拉开层次；主按钮改用 `--primary` / `--primary-hover` 变量；新增琥珀色 `--warning` 变量，区分“逾期未运行 / 等待重试 / 延迟更新”与红色“运行失败”。
5. **移动端布局与抽屉动效优化**
   - **位置**：`static/app.css:614-619, 650-657`。
   - **改动**：`<=760px` 下 `.metrics` 由 4 列改为 `repeat(2, minmax(0, 1fr))` 2×2 宫格；窄屏侧边栏增加 `transform: translateX(-100%)` 平滑滑入过渡（保留 `prefers-reduced-motion` 降级）。
6. **基准字号与细节一致性打磨**
   - **位置**：`static/ui.css:2`、`templates/index.html:45-48, 209-214`、`templates/access.html:9-12`。
   - **改动**：全局正文字号由 `13px` 提升至 `14px`，辅助文本不低于 `12px`；侧边栏底部状态点与 `/health` 及轮询状态联动（异常/失联时变色提示）；设置页修改密码表单补齐“显示/隐藏密码”切换按钮；`access.html` 静态资源补齐 `?v={{ framework_version }}`；插件管理页增加按运行状态筛选与一键批量更新。

## 五、重点专题设计：登录状态保留

### 现状根因
1. `app.py:52` 每次启动随机生成 `SECRET_KEY = secrets.token_bytes(32)`，容器重启或升级后旧会话 Cookie 签名立即失效。
2. `lan_access.py:143-146, 169-172` 未设置 `session.permanent = True`，浏览器关闭即清除会话级 Cookie。

### 实施方案
1. **独立持久化签名密钥（`app.py` + `plugin_storage.py`）**
   - 在 `/data/session.key` 持久化 32 字节随机密钥，复用 `plugin_storage.private_file` + `os.link` 原子创建并强制 `0o600` 权限，与 `catalog.key` 严格域隔离。
   - `create_app()` 加载 `session.key` 作为 `SECRET_KEY`，显式配置 `SESSION_COOKIE_HTTPONLY = True`、`SESSION_COOKIE_SAMESITE = "Strict"`、`PERMANENT_SESSION_LIFETIME = timedelta(days=30)`。
   - **注意**：NAS 局域网直连常走 HTTP，不可无条件开启 `SESSION_COOKIE_SECURE = True`（仅在显式启用 HTTPS 模式时开启）。
2. **登录页勾选与服务端绝对过期校验（`templates/access.html` + `lan_access.py`）**
   - 在 `access.html` 登录表单新增勾选框：`保持登录状态（30 天）`（`name="remember"`）。
   - 勾选时设置 `session.permanent = True` 并写入 `session["access_expires_at"] = int(time.time()) + 30 * 86400`；未勾选时保持 `session.permanent = False` 并写入较短上限（如 12 小时）。
   - `authenticated()` 在校验现有 `access_generation`（密码哈希摘要）的基础上，同步校验 `time.time() < session.get("access_expires_at", 0)`，防止客户端忽略 Cookie `Max-Age` 强行重放过期会话。
3. **全局会话吊销闭环**
   - 保留现有“修改密码后自动吊销全部旧设备会话”的行为。
   - 在“设置 → 常规 → 管理员密码”旁增加**“退出所有其他设备”**按钮，服务端原子轮换 `/data/session.key`（或递增持久化 `session_epoch`）并为当前客户端重新签发会话。
4. **回归测试清单（`tests/test_audit_access.py`）**
   - 勾选“保持登录”后销毁并重建 `create_app()`（模拟容器重启），携带原 Cookie 仍可正常访问受保护 API。
   - 未勾选时 `Set-Cookie` 不包含持久 `Max-Age`/`Expires`。
   - 超过 `access_expires_at` 后原 Cookie 被服务端拒绝（返回 `401` 或跳转登录页）。
   - 修改密码或触发“退出所有设备”后，所有旧设备持久 Cookie 立即失效。

## 六、后续升级路线图（v2.2 → v2.4+）

### 阶段一：v2.2.0 — 底层加固、架构解耦与登录状态保留
- [ ] **登录状态保留**：落地 `/data/session.key` 持久化、登录页“保持登录（30 天）”开关、服务端绝对过期校验、“退出所有设备”及 `test_audit_access.py` 回归测试。
- [ ] **P0 网络与存储修复**：抽离 `plugin_http.py` 修复 `webpage-monitor` 与 `feed-subscriptions` 双栈单 IP 缺陷；为 `game-updates`、`genshin-events` 补齐 `trust_env=False`；在 `plugin_storage.py` 开启 SQLite `WAL` 模式。
- [ ] **P1 并发与解耦**：抽离 `plugin_web.py` 统一 8 个插件 Flask 安全样板；修复 `credit_bridge.py` 慢签到阻塞只读查询、`bridge.ts` 硬编码时区与 `db.ts` 迁移正则；清理 `dock_manager.py` 的 `WORKSPACE_TASKS` 硬编码与 `module_runtime.py` 卸载残留；将 `scripts/` 历史版本脚本归档至 `scripts/legacy/`。

### 阶段二：v2.3.0 — UI 体验升级与平台基础运维完善
- [ ] **UI 集中打磨**：落地本文第四节的全部 6 项 UI 改进（插件页 Grid 布局、单行顶栏、服务端直出 `data-theme` 消除闪烁、暗色层级与 `--warning` 色阶、移动端 2×2 指标与抽屉动效、14px 字号与状态灯联动）。
- [ ] **一键加密备份与恢复**：基于 SQLite Online Backup API 生成一致性快照，支持带用户口令加密导出/校验/恢复 `/data` 核心库与各插件数据，降低 NAS 迁移和升级风险。
- [ ] **纯 SMTP 邮件体验增强**：在保持纯 SMTP 架构的前提下，支持按事件级别/插件配置邮件开关与静默时段、HTML + 纯文本双格式日报模板、以及“测试发信 + 结构化退信诊断”。
- [ ] **实时状态推送（SSE）与反代适配**：安装任务日志与时间线支持 SSE 增量推送替代高频轮询；按需支持 `TASKDOCK_TRUSTED_PROXIES` 受信任反代限流配置。

### 阶段三：v2.4.0+ — 现有插件深化与高价值新插件扩展
- [ ] **监控类插件进阶**（参考 [changedetection.io](https://github.com/dgtlmoon/changedetection.io)）：为 `webpage-monitor` 与 `feed-subscriptions` 增加包含/排除关键词触发、正则/数值阈值告警、忽略动态噪声行（Diff 去噪）以及 OPML / 网址批量导入导出。
- [ ] **游戏生态插件扩展**（参考 [MihoyoBBSTools](https://github.com/Womsxd/MihoyoBBSTools)、[SklandAutoSign](https://github.com/FCAnon89/SklandAutoSign)、[Arietta](https://github.com/PaperKito/Arietta)）：
  - 实时便笺从《原神》扩展至《崩坏：星穹铁道》《绝区零》与《明日方舟》理智/基建提醒，支持体力溢出前 N 小时邮件预警。
  - 新增**库街区（KuroBBS）**双插件（`kuro-account` + `kuro-sign`），覆盖《鸣潮》《战双帕弥什》签到与体力便笺。
  - 账号类插件统一增加凭据健康巡检与连续风控熔断邮件提醒。
- [ ] **轻量自托管运维新插件**（参考 [Uptime Kuma](https://github.com/louislam/uptime-kuma)）：
  - **Mini Uptime & SSL 监控插件**：监控家庭 NAS/路由器 HTTP(S) 服务存活、HTTPS 证书到期提醒（提前 14/7/3 天）与公网 IP/DDNS 变动邮件通知。
  - **GitHub Release / 镜像版本追踪插件**：专门跟踪自托管组件与插件源版本更新并发送变更摘要。
- [ ] **中长期可选能力**：提供独立的 `ai-summarizer` 可选插件（对接 BYOK 或本地 Ollama）用于压缩长网页变更与长公告日报；按需暴露只读 MCP 状态查询接口。
