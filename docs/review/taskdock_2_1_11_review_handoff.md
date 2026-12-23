# TaskDock 2.1.11 代码审查交接报告

| 项目属性 | 内容 |
| :--- | :--- |
| **目标版本** | TaskDock 2.1.11（静态源码审查副本） |
| **审查日期** | 2026-12-02 |
| **审查规模** | 245 个文件（Python 核心框架、15 个 `modules_src/` 插件、TypeScript AI 桥接模块、前端界面、Docker/Compose 配置、脚本与测试） |
| **审查范围说明** | 依据 `README.md`，本副本仅用于静态审查，不包含构建产物（`bundled-catalog/`、`bridge.mjs`、`static/vendor/`）、依赖目录及私有验证码插件；相关缺失项与依赖生成包的集成测试未计为缺陷 |

## 1. 架构概览与现有安全基线

交接整改时需**保留以下已落实的安全与工程防线**，避免在修复或重构过程中引入回退：

| 模块层 | 核心入口 | 已验证的现有防线 |
| :--- | :--- | :--- |
| **框架入口与鉴权** | `app.py`、`lan_access.py` | 强制 `TRUSTED_HOSTS`、独立 `taskdock_session`（`SameSite=Strict`）、`/api/` 校验 `X-TaskDock-Token`、写操作同源校验 `same_origin_write()`、登录/改密原子替换密码哈希 |
| **插件运行时与更新** | `module_runtime.py`、`dock_manager.py`、`plugin_environment.py` | 依赖图循环/版本校验、更新保护窗口 `update_guard`、中断回滚表 `dock_update_recovery`、依赖安装子进程隔离（Linux 进程组 / Windows Job Object） |
| **插件 Web 隔离** | `modules_src/*/app.py`（8 个带界面插件） | 各插件均具备独立 Session Cookie、`X-Local-Token` CSRF 校验、`MAX_CONTENT_LENGTH`、`TRUSTED_HOSTS` 与 CSP；极验验证页 `/verify` 使用 `sandbox allow-scripts` 且主页面严格校验 `event.origin === "null"` |
| **出站请求与解析** | `webpage-monitor/fetch.py`、`feed-subscriptions/feeds.py`、`module_build/ai/src/http.ts` | DNS 解析后校验全部 A/AAAA 记录（含 IPv6 NAT64/6to4/Teredo）并直连数值 IP 防 SSRF；XML 解析器拒绝 DTD/实体声明防 XXE；AI 桥接限定 17 个出站域名白名单与 1 MB 响应上限 |
| **密钥与容器部署** | `plugin_storage.py`、`module_build/ai/src/vault.ts`、`Dockerfile`、`compose.yaml` | 插件主密钥 `0o600` 创建、AI 桥接使用 AES-256-GCM + AAD 密封凭据、容器非特权用户 `10001:10001` 运行并启用 `no-new-privileges:true` |

## 2. 问题总览

| 编号 | 优先级 | 类别 | 代码位置 | 问题摘要 | 当前状态 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **TD-01** | 高 | 安全 / DoS | `module_runtime.py:544, 560` | ZIP 解包仅校验头部声明的 `file_size`，存在伪造长度触发 OOM 风险 | 待修复 |
| **TD-02** | 高 | 并发竞态 | `installation_tasks.py:58-87` | `self.thread` 在锁外创建与读取，与 `close()` 和取消检查存在竞态 | 待修复 |
| **TD-03** | 中 | 权限加固 | `module_runtime.py:294-300, 320-321` | `catalog.key` 与 `modules.sqlite3` 创建未显式设置 `0o600` 权限 | 待修复 |
| **TD-04** | 中 | 并发稳定性 | `module_runtime.py:320-321`, `plugin_storage.py:32` | Python 侧 SQLite 未启用 `WAL` 模式与外键约束，并发读写易锁库 | 待修复 |
| **TD-05** | 中 | 网络边界 | `app.py:173-190`, `dependency_sources.py:34-45` | 自定义镜像源连通性检查未阻断回环/链路本地地址 | 待评估 |
| **TD-06** | 中 | 可观测性 | `modules_src/ai-checkin/credit_bridge.py:48-52` | AI 桥接 Node 子进程 `stderr` 被定向到 `DEVNULL`，崩溃时无诊断日志 | 待修复 |
| **TD-07** | 低 | 代码漂移 | `modules_src/automation-workspace/miyoushe.py` | 残留 559 行陈旧副本，与 `miyoushe-account/miyoushe.py` 存在 104 行差异 | 待清理 |
| **TD-08** | 低 | 依赖冗余 | `module_build/ai/src/mailer.ts`, `package.json` | 邮件已迁移至 Python 插件，但 TS 侧保留未接入的 `mailer.ts` 与 `nodemailer` | 待清理 |
| **TD-09** | 低 | 工程维护 | `scripts/`（42 个脚本） | 历史一次性发布/维护脚本堆积，缺少统一参数化入口 | 待整理 |
| **TD-10** | 低 | 可用性 | `lan_access.py:59, 138-148` | 登录限流为全局共享队列，局域网单端输错 8 次会临时锁死管理员登录 | 待优化 |
| **TD-11** | 低 | 兼容性 | `modules_src/webpage-monitor/fetch.py:106` | 响应字符集白名单未包含 `utf8`、`latin1` 等常见别名 | 待优化 |
| **TD-12** | 低 | 跨时区一致 | `module_build/ai/src/bridge.ts:34`, `time.ts:3` | AI 签到日切硬编码 `UTC+8`，与控制台可配置 IANA `timezone` 不一致 | 待评估 |

## 3. 问题详情与整改方案

### 高优先级（建议优先修复）

#### TD-01：插件 ZIP 解包实际体积未受控（ZIP 炸弹 / OOM 风险）
- **位置**：`module_runtime.py:544, 560`（`Hub.extract`）
- **现状与影响**：`Hub.extract()` 仅检查 `sum(part.file_size for part in entries) > 8_000_000`，而 `part.file_size` 读取自不受信任的 ZIP 中央目录头；随后第 560 行直接调用 `archive.read(part)` 将单个条目全量解压至内存。若压缩包头部声明的 `file_size` 被伪造，实际解压字节可远超 8 MB，导致进程内存耗尽（OOM）。
- **建议修复**：
  1. 维护跨条目的实际已解压字节计数器 `total_uncompressed = 0`。
  2. 使用 `with archive.open(part) as src:` 分块读取（例如每次 64 KiB），逐块累加 `total_uncompressed`，一旦超过 `8_000_000` 立即抛出 `ModuleError("模块解包后超过大小限制")`。
  3. 同步校验单条目实际读取长度与 `part.file_size` 一致，防止畸形包绕过。
- **验收标准**：构造一个头部声明 `file_size=100` 但实际解压超过 8 MB 的测试 ZIP，调用 `Hub.import_package()` / `Hub.extract()` 应在内存占用可控范围内快速抛出 `ModuleError`。

#### TD-02：后台安装任务线程引用竞态
- **位置**：`installation_tasks.py:58-87`（`submit`），以及 `51`（`phase`）、`98`（`check_cancelled`）、`107`（`begin_commit`）、`115-122`（`close`）
- **现状与影响**：
  1. `submit()` 在释放 `self.lock` 后（第 85–86 行）才创建并赋值 `self.thread` 并启动线程。若在锁释放后、线程启动前触发 `close()`，`close()` 设置 `self.closed = True` 并 `join` 旧线程后直接返回，新任务仍会在关闭流程后启动。
  2. `work()` 启动后若抢先执行 `phase()` / `check_cancelled()` / `begin_commit()`，而这些方法在锁外检查 `threading.current_thread() is self.thread`，可能因引用尚未写入或被覆盖而误判为非安装线程，导致取消信号失效。
- **建议修复**：
  1. 在 `with self.lock:` 内检查 `self.closed` 后，直接实例化 `thread = threading.Thread(...)` 并赋值 `self.thread = thread`，随后调用 `thread.start()`。
  2. 在 `phase()`、`check_cancelled()`、`begin_commit()` 与 `close()` 中统一在 `with self.lock:` 下读取 `self.thread`（或在退出锁前将 `thread` 局部变量取出后再 `join`）。
- **验收标准**：补充并发单元测试覆盖 `submit()` 与 `close()`、`cancel()` 交错执行场景，确认关闭后不会有孤立安装线程启动且取消信号稳定生效。

### 中优先级（稳定性与安全加固）

#### TD-03：核心密钥与主库文件缺少显式 `0o600` 权限
- **位置**：`module_runtime.py:294-300`（`catalog.key`）、`module_runtime.py:320-321`（`modules.sqlite3`）；对比 `plugin_storage.py:17, 24` 与 `app.py:386`
- **现状与影响**：`plugin_storage.py` 已显式使用 `os.open(..., 0o600)` 创建 `master.key` 和插件 SQLite 文件，但 `Hub.__init__()` 创建 `catalog.key` 仅依赖 `app.py` 入口 `__main__` 段的 `os.umask(0o077)`。若通过其他 WSGI 服务器或脚本调用 `create_app()` / `Hub()`，`catalog.key`（用于加密 GitHub Token）及主库可能按默认 umask 落盘为组/全局可读。
- **建议修复**：在 `Hub.__init__()` 中改用 `os.open(key_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)` 创建 `catalog.key`，并在首次建库前显式以 `0o600` 创建 `modules.sqlite3`。
- **验收标准**：在 `umask 0o022` 环境下直接实例化 `Hub()`，验证 `catalog.key` 与 `modules.sqlite3` 权限位均为 `0600`。

#### TD-04：Python 侧 SQLite 未开启 `WAL` 模式与外键约束
- **位置**：`module_runtime.py:320-321`（`Hub.db`）、`plugin_storage.py:32`（`Database.connection`）；对比 `module_build/ai/src/db.ts:100`
- **现状与影响**：Python 侧所有 SQLite 连接均使用默认回滚日志模式且未开启 `PRAGMA foreign_keys = ON`。Waitress 默认运行 8 个工作线程（`app.py:395`），同时存在 `DockManager` 后台线程及各插件定时任务线程，默认日志模式下读写互斥容易触发 `sqlite3.OperationalError: database is locked`。
- **建议修复**：
  1. 在 `Hub.__init__()` 与 `Database.__init__()` 初始化数据库时执行 `PRAGMA journal_mode=WAL;` 与 `PRAGMA synchronous=NORMAL;`。
  2. 在 `Hub.db()` 与 `Database.connection()` 每次建连时执行 `PRAGMA foreign_keys=ON;` 与 `PRAGMA busy_timeout=10000;`。
- **验收标准**：检查 `PRAGMA journal_mode` 返回 `wal`，并对并发读写路径运行回归测试无锁超时异常。

#### TD-05：自定义依赖镜像源检查缺少目标地址边界校验
- **位置**：`app.py:173-190`（`/api/dependencies/check`）、`dependency_sources.py:34-45`
- **现状与影响**：虽然已限定 `https` 与 `443` 端口且禁用重定向，但未像 `webpage-monitor/fetch.py` 那样过滤回环（`127.0.0.1`、`[::1]`）及链路本地/云元数据网段（`169.254.169.254`、`fe80::/10`）。
- **建议修复**：
  - 若业务不需要本机或私网自建镜像，直接引入与 `webpage-monitor/fetch.py` 一致的 `public_ip()` 校验。
  - 若需支持 NAS 局域网内的私有 PyPI/npm HTTPS 镜像，至少明确拒绝 `is_loopback`、`is_link_local`、`is_unspecified` 和 `is_multicast` 地址，并在界面提示支持范围。
- **验收标准**：对 `https://127.0.0.1/` 与 `https://169.254.169.254/` 发起检查请求返回 `400` 校验错误。

#### TD-06：AI 桥接子进程 `stderr` 被静默丢弃
- **位置**：`modules_src/ai-checkin/credit_bridge.py:48-52`
- **现状与影响**：`subprocess.Popen(..., stderr=subprocess.DEVNULL)` 会丢弃 Node.js 进程的所有未捕获异常、模块加载报错和原生模块警告，线上故障时难以定位根因。
- **建议修复**：将 `stderr` 改为 `subprocess.PIPE`，使用守护线程按行读取（限制单行长度与速率），经 `safe_log()` 脱敏后输出到 `logging.getLogger(__name__)`，并在 `discard()` 中安全关闭管道。
- **验收标准**：模拟 `bridge.mjs` 抛出未捕获异常，确认脱敏后的摘要日志可在框架日志中检索到，且不会因 stderr 管道满导致子进程阻塞。

### 低优先级（技术债与细节优化）

#### TD-07：消除 `miyoushe.py` 跨插件陈旧副本
- **位置**：`modules_src/automation-workspace/miyoushe.py`（559 行）与 `modules_src/miyoushe-account/miyoushe.py`（581 行）
- **现状与影响**：两份文件已产生 104 行分叉。`miyoushe-account/miyoushe.py` 已补齐 `MAX_RESPONSE_BYTES`、`RESPONSE_READ_SECONDS` 流式读取限制以及 `APIError(ModuleError)` 重试属性，而 `automation-workspace/miyoushe.py` 仍为旧版（`APIError` 继承自 `Exception`、无响应体大小限制）。当前 `automation-workspace/app.py:18, 95`、`tasks.py:14`、`__init__.py:6` 仍在引用旧副本。
- **建议修复**：将 `GAMES`、`valid_code` 等纯常量/工具统一由 `miyoushe-account` 导出或抽离为轻量公共定义，删除 `automation-workspace/miyoushe.py` 避免后续维护双写失步。

#### TD-08：清理 AI 模块未使用的邮件代码与第三方依赖
- **位置**：`module_build/ai/src/mailer.ts`（224 行）、`module_build/ai/src/config.ts`（103 行）、`module_build/ai/package.json`
- **现状与影响**：`bridge.ts:24` 调用 `createScheduler({ service })` 时未传入 `mailer`，邮件通知已收敛至 Python 侧 `mail-delivery` 插件；但 `package.json` 仍保留 `nodemailer` 生产依赖及 `mailer.ts` 实现，增加供应链审计面和依赖维护负担。
- **建议修复**：移除 `scheduler.ts` 中对 `mailer` 的可选依赖分支（或保留最小接口定义），删除 `mailer.ts` 与 `nodemailer` 依赖，重新生成 `package-lock.json` 并验证 `npm test` 与 `npm run bundle`。

#### TD-09：收拢 `scripts/` 目录中的历史发布与维护脚本
- **位置**：`scripts/`（共 42 个文件，含 24 个按单次版本/特性命名的 `build_*_release.py`、`*_maintenance.py`、`offline_2_1_11.py`）
- **现状与影响**：历史迭代脚本与现行构建入口（`build_catalog.py`、`dev_server.py`、`prepare_plugin_release.py`）混放，新人交接时难以快速分辨有效入口。
- **建议修复**：将历史一次性迁移/发布脚本归档至独立目录（或结合 Git 历史移除过期脚本），保留统一的文档化发布与校验入口。

#### TD-10 ~ TD-12：体验与边界细节优化
- **TD-10 登录限流粒度（`lan_access.py:59, 138-148`）**：将 60 秒 8 次的全局单队列改为“按 `request.remote_addr` 分桶 + 全局总上限”双层限流，避免局域网内其他设备误触导致管理员本机被锁。
- **TD-11 网页监控字符集别名（`modules_src/webpage-monitor/fetch.py:106`）**：对提取的 `charset` 做标准化映射（例如 `utf8 -> utf-8`、`latin1 -> iso-8859-1`），避免兼容页面被误拒。
- **TD-12 AI 签到日切时区（`module_build/ai/src/bridge.ts:34`, `time.ts:3`）**：评估是否需要将控制台配置的 IANA `timezone` 透传给 AI 桥接模块，或在文档中明确说明 AI 签到按东八区（`UTC+8`）日切。

## 4. 建议排期与交接核对清单

| 阶段 | 包含编号 | 目标与交付物 |
| :--- | :--- | :--- |
| **P0（立即修复）** | TD-01、TD-02 | 修复 ZIP 流式解压限流与后台任务线程锁竞态，补齐对应单元测试 |
| **P1（下个小版本）** | TD-03、TD-04、TD-05、TD-06 | 收紧密钥文件权限、开启 SQLite WAL、明确镜像源地址策略、补齐 AI 桥接 stderr 脱敏日志 |
| **P2（技术债清理）** | TD-07 ~ TD-12 | 移除重复 `miyoushe.py` 与冗余 `nodemailer`、整理 `scripts/` 并优化限流/编码/时区细节 |

### 回归验证清单
- [ ] 安装完整依赖（`requirements.txt` 与 `module_build/ai/package.json`）后运行 `tests/test_audit_*.py`、`tests/test_runtime.py`、`tests/test_installation.py`、`tests/test_manager.py` 全量通过。
- [ ] 在 `module_build/ai/` 下执行 `npm test` 与 `npm run bundle`，确认无 TypeScript 编译错误及打包产物异常。
- [ ] 使用 `Dockerfile` 与 `Dockerfile.upgrade` 验证镜像构建、非特权用户 `/data` 权限及 `/health` 探针正常。
- [ ] 核对新增测试覆盖：伪造 `file_size` 的 ZIP 炸弹拦截、`InstallationTasks.submit()` 与 `close()`/`cancel()` 并发竞态、`umask 0o022` 下 `catalog.key` 权限 `0600`。
