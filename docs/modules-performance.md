# TaskDock 2.8.1 模块轮询与静态资源：第一阶段验收

范围：本地框架和插件源码、定向测试。无版本递增、发布构建、提交、推送或部署。

## 实测

Windows，项目 `.venv` CPython 3.12.3 x64，Flask `test_client()`，关闭后台任务和 bootstrap。
每轮在项目 `.tmp/` 下独立生成 10 个有来源的本地插件，每个依次安装两个版本，共 20 个缓存版本、41 行合并目录。
其中一个插件的当前版本含 5 个合成文件，各 792,689、15,379,470、86,474,453、71,987,007、10,458,940 字节。不启动实际识别服务。
命令：`.\.venv\Scripts\python.exe -B .\.tmp\bench_modules.py --label before --runs 30`，改后只把 `before` 换为 `after`。
先普通 GET，后复用响应 ETag 发送条件 GET。每组首次请求单列，再预热 3 次，正式 30 次。
冷态指模型状态缓存为空（改后条件组开始前主动失效一次），不是清理操作系统文件缓存。
用 `perf_counter_ns()` 包装实际调用，按请求累计各函数耗时，P95 取升序第 29 项。父子段有重叠，不可相加。
`hash` 计 `_asset_ready`，改后打开文件和身份复查归环境段；字节统计来自实际传入模型 `digest.update()` 的分块，不含签名、ETag、安装下载和标记文件。

| 每次请求 | `catalog()` | `cached_versions()` | 完整模型 SHA-256 次数 | 摘要读取字节 |
|---|---:|---:|---:|---:|
| 改前，200/304，冷/热 | 11 | 11 | 5 | 185,092,559 |
| 改后，200/304，冷 | 1 | 1 | 5 | 185,092,559 |
| 改后，200/304，热 | 1 | 1 | 0 | 0 |

热态耗时（毫秒，中位数 / P95）；次数为每次请求的改前 → 改后，单值表示不变。

| 分段 | 次数 | 200 前 | 200 后 | 304 前 | 304 后 |
|---|---:|---:|---:|---:|---:|
| GET 总耗时 | 1 | 178.4738 / 184.9827 | 19.0049 / 20.0959 | 180.3804 / 196.5885 | 18.3973 / 18.6154 |
| catalog | 11 → 1 | 61.0735 / 63.7965 | 6.0763 / 6.6857 | 61.4230 / 64.3211 | 5.8359 / 6.0168 |
| cached_versions | 11 → 1 | 61.0033 / 63.7259 | 6.0702 / 6.6748 | 61.3530 / 64.1627 | 5.8301 / 6.0112 |
| installed | 2 | 1.7187 / 1.8385 | 1.7568 / 1.9843 | 1.7100 / 1.8192 | 1.7413 / 1.8035 |
| last_runs | 1 | 0.8146 / 0.8823 | 0.8269 / 1.0928 | 0.8213 / 0.8795 | 0.8127 / 0.8898 |
| updates | 1 | 58.7244 / 61.4237 | 3.8123 / 4.2513 | 59.0553 / 61.8738 | 3.6976 / 3.8876 |
| origins | 2 | 1.6713 / 1.8385 | 1.7851 / 2.0302 | 1.6847 / 1.8570 | 1.6994 / 1.8216 |
| sources | 1 | 1.8866 / 2.0153 | 2.0202 / 2.1196 | 1.9021 / 2.0858 | 1.9344 / 2.1249 |
| pending | 1 | 0.8000 / 0.8617 | 0.8589 / 1.0232 | 0.8195 / 1.0074 | 0.8390 / 0.9362 |
| ready → ready_for_status | 10 | 109.5738 / 112.9800 | 5.1646 / 6.0491 | 110.8597 / 125.4017 | 4.9523 / 5.1696 |
| hash | 5 → 0 | 108.4656 / 111.6882 | 0 / 0 | 109.7798 / 124.3032 | 0 / 0 |
| jsonify | 1 | 0.1953 / 0.2205 | 0.0900 / 0.1080 | 0.1946 / 0.2233 | 0.0867 / 0.1085 |
| add_etag | 1 | 0.0238 / 0.0306 | 0.0147 / 0.0190 | 0.0232 / 0.0310 | 0.0144 / 0.0161 |
| make_conditional | 1 | 0.0472 / 0.0512 | 0.0233 / 0.0363 | 0.0556 / 0.0666 | 0.0275 / 0.0309 |

首次请求各一条（毫秒，不推断分位数）：

| 分段 | 200 前 | 200 后 | 304 前 | 304 后 |
|---|---:|---:|---:|---:|
| GET 总耗时 | 182.5127 | 134.5761 | 180.3186 | 138.6728 |
| catalog | 62.7770 | 5.7068 | 61.9437 | 6.1310 |
| cached_versions | 62.7029 | 5.6984 | 61.8739 | 6.1241 |
| installed | 1.7710 | 1.7623 | 1.8586 | 1.7650 |
| last_runs | 0.8010 | 0.9558 | 0.9398 | 0.8252 |
| updates | 60.7394 | 3.6069 | 59.4939 | 3.7934 |
| origins | 1.9116 | 1.6649 | 1.8037 | 1.6852 |
| sources | 1.8788 | 1.8816 | 2.0657 | 2.0064 |
| pending | 0.8364 | 0.8693 | 0.8056 | 0.8441 |
| 环境检查 | 111.0493 | 120.8514 | 110.0030 | 124.7459 |
| hash | 109.8734 | 113.5653 | 108.8844 | 117.4371 |
| jsonify | 0.3628 | 0.1846 | 0.1805 | 0.1549 |
| add_etag | 0.0707 | 0.0247 | 0.0221 | 0.0229 |
| make_conditional | 0.1625 | 0.0602 | 0.0580 | 0.0587 |

## 改动清单

以下均相对项目根，以改后源码行号定位；Lucide 为删除前行号。

| 路径与行号 | 变更 |
|---|---|
| `project/app.py:242,258,260` | `modules` 复用请求目录，锁外走 `ready_for_status`；保留完整响应体 ETag。 |
| `project/dock_manager.py:405,414-416,507` | `updates(catalog=None)` 惰性取一次快照，接受空列表；`update` 同摘要仍严格校验。 |
| `project/module_runtime.py:721,729,736,989,1000,1043` | `Hub.preparation` 最外层进出失效；`verify_installation` 复用于 `install` 同摘要和 `_commit_package`。 |
| `project/plugin_environment.py:167,172,213,227,232,257,260,263,403,410,484` | `_asset_stamp`、`_asset_ready`、`EnvironmentManager.__init__`、`invalidate_assets`、`_check_asset`、`ready`、`ready_for_status`、`_ready`、`prepare`、`_prepare`、`remove`。每个插件的字典对象标识一代，脱离当前代后禁止回填。 |
| `project/templates/index.html:8,12,16,25,273` | 提前赋值，补 favicon、Lucide、两处 Logo。 |
| `project/templates/access.html:17` | 补登录 Logo。 |
| `project/plugin_web.py:7,39-41` | `plugin_app` 注入 `FRAMEWORK_VERSION`。 |
| `project/modules_src/automation-workspace/app.py:20,33-35` | `create_app` 同上。 |
| `project/modules_src/miyoushe-captcha/service.py:16,482,495` | 仅导入框架版本并在 `create_service` 注入模板变量。 |
| `project/static/app.js:1-3` | 顶层按顺序加载带入口查询串的 `console-view.js`、`resilience.js`。 |
| `project/static/resilience.js:1` | 等待同查询串 `request.js` 完成后读取 `TaskDockRequest`。 |
| `project/static/vendor/lucide.min.js:12` | 仅移除缺失的映射注释，文件缩短 39 字节，保留许可证。 |

插件模板：共享资源保留 `/static/` 并补 `?v={{ asset_version }}`，自身资源使用 `url_for('static', ..., v=asset_version)`。

| 路径与行号 | 共享 / 自身新增数 |
|---|---:|
| `project/modules_src/ai-summarizer/templates/index.html:8-13` | 4 / 2 |
| `project/modules_src/automation-workspace/templates/index.html:8-12` | 2 / 3 |
| `project/modules_src/automation-workspace/templates/verify.html:7-8` | 0 / 2 |
| `project/modules_src/feed-subscriptions/templates/index.html:4-8` | 6 / 2 |
| `project/modules_src/game-updates/templates/index.html:5-10` | 6 / 2 |
| `project/modules_src/genshin-events/templates/index.html:8-15` | 6 / 2 |
| `project/modules_src/genshin-notes/templates/index.html:4-8` | 6 / 2 |
| `project/modules_src/miyoushe-captcha/templates/index.html:8-10` | 1 / 2 |
| `project/modules_src/service-monitor/templates/index.html:8-13` | 4 / 2 |
| `project/modules_src/skland-account/templates/index.html:6-11` | 6 / 2 |
| `project/modules_src/skland-sign/templates/index.html:4-8` | 6 / 2 |
| `project/modules_src/starrail-codes/templates/index.html:8-15` | 6 / 2 |
| `project/modules_src/webpage-monitor/templates/index.html:4-8` | 6 / 2 |

共补 91 处，其中共享 64（含框架页 5）和插件自身 27。框架页另有原已版本化的 10 处。

| 测试与记录文件 | 函数或改动点 |
|---|---|
| `tests/test_manager.py:29` | `test_updates_lazy_catalog_snapshot_preserves_selection`：来源、禁用源、退役、多版本、无来源、空快照、不改输入。 |
| `tests/test_framework_fixes.py:21` | `test_inflight_status_cannot_repopulate_after_repair_update_or_removal`：并发修复、更新、卸载后重装。 |
| `tests/test_installation.py:185,193,227,246,267,282` | `installed_asset`、`test_asset_status_fingerprint_and_strict_tamper_check`、`test_asset_read_error_and_change_during_hash_are_not_cached`、`test_asset_cache_separates_manager_plugin_and_version`、`test_asset_status_without_reliable_identity_always_hashes`、`test_warm_asset_rejects_reparse_point_and_failed_lifecycle_discards_cache`。 |
| `tests/test_installation.py:367,382,387` | `test_modules_checks_environment_outside_hub_lock` 改 mock 状态入口；`test_matching_asset_link_is_not_ready_and_repair_keeps_source` 覆盖热缓存链接替换。 |
| `tests/test_dependencies.py:36,50-51,63` | `test_ready_rejects_reparse_marker_python_entry_and_node_directory` 同时检查状态路径与无运行时。 |
| `tests/test_presentation.py:13,36` | `test_poll_and_manual_check_each_use_one_catalog`、`test_conditional_poll_tracks_lifecycle_and_rechecks_assets`：次数、手动检查、ETag 与环境变化。 |
| `tests/test_runtime.py:82` | `test_warm_status_never_authorizes_install_update_prepare_or_start`：预热后严格入口、同摘要、恢复启动。 |
| `tests/test_static_assets.py:1,44,62,82,96` | 新增 `source_app`、`assert_assets`、`test_home_and_login`、`test_plugin_templates_from_source_factories`，真实源码工厂、HTMLParser、独立和挂载 URL，模拟引擎启动。 |
| `tests/ui/test_resilience_unit.mjs:3-5,14` | 新增 `versioned resilience initializes the matching request module before exporting`，隔离 ESM 查询串用例。 |
| `docs/DECISIONS.md:75`、`PROJECT_STATUS.md:6-9,21`、`docs/modules-performance.md:1` | D25、阶段交接及本记录。 |

## 回归摘要

串行执行 `.\scripts\run-regression.ps1 -Target <下表文件>`，仅看终端摘要。基线 8 个文件 118 通过；最终每个文件只统计最后一次结果，12 个文件 204 通过、0 失败、0 跳过。

| 目标 | 基线通过 | 最终通过 | 失败 / 跳过 | 最终秒数 |
|---|---:|---:|---:|---:|
| `tests/test_manager.py` | 27 | 28 | 0 / 0 | 5.50 |
| `tests/test_framework_fixes.py` | 8 | 9 | 0 / 0 | 2.05 |
| `tests/test_framework_recovery.py` | 4 | 4 | 0 / 0 | 3.61 |
| `tests/test_installation.py` | 15 | 20 | 0 / 0 | 3.73 |
| `tests/test_dependencies.py` | 18 | 18 | 0 / 0 | 2.08 |
| `tests/test_presentation.py` | 3 | 5 | 0 / 0 | 1.20 |
| `tests/test_scheduler_health.py` | 6 | 6 | 0 / 0 | 1.19 |
| `tests/test_runtime.py` | 37 | 38 | 0 / 0 | 9.86 |
| `tests/test_static_assets.py` | 新增 | 2 | 0 / 0 | 0.75 |
| `tests/test_audit_access.py` | 未跑 | 21 | 0 / 0 | 7.50 |
| `tests/test_skland.py` | 未跑 | 22 | 0 / 0 | 4.62 |
| `tests/test_mail_recovery.py` | 未跑 | 31 | 0 / 0 | 3.59 |

- `node --test tests/ui/test_resilience_unit.mjs`：初次 15 通过、1 失败，新增用例误假定经典脚本在 Node 中必按查询串产生新实例。改用临时 ESM 目录测试真实依赖 URL 后 16 通过，0 失败、0 跳过。
- `node --check project/static/vendor/lucide.min.js`：退出 0。`rg -n -o 'sourceMappingURL=\S+' project/static/vendor/lucide.min.js`：无匹配，退出 1。`Test-Path project/static/vendor/lucide.min.js.map`：False。
- `rg --files -uu project/static | Sort-Object`：14 个文件，含许可证。`rg -n '/static/|url_for\(' project/templates project/modules_src -g '*.html'`：未带版本变量的匹配只剩非静态退出表单。`rg -n 'asset_version|assetQuery|import.meta.url' project -g '*.html' -g '*.py' -g '*.js' -g '!**/vendor/**'`：覆盖 15 个模板、4 个上下文来源、2 个入口脚本。逐 URL 由渲染测试核对。
- 临时 `.tmp/bench_modules.py` 和本次合成数据已清理。回归封装自行维护日志与测试缓存，未清理其他已有 `.tmp/` 内容。

## 授权与限制

1. Gate 1：未执行包含发布副本检查的全量门禁。未访问发布副本，未绕过门禁。未验证浏览器真实加载、NAS、生产并发和真实模型性能。
2. Gate 2：仅源码修改。既有 ZIP、插件版本、目录、发布归档和生产均未更新；第二阶段另获授权后再做 12 个插件的版本递增、新包与目录重建及一致性验证，不覆盖旧 ZIP。测试仅使用隔离的合成包或已有测试夹具。
3. Gate 3：`project/modules_src/miyoushe-captcha/service.py:203,320,419` 的 `EngineProcess.start`、`Solver.solve`、`Solver.reconfigure`，以及 `engine/main.py:61` 预加载、`engine/predict.py:27,40,778` 会话与懒加载，均未增加执行前重验。框架激活通过不保证此后每次识别或加载前重验；未验证这些位置的防篡改拒绝。
4. Gate 4：同路径、设备、inode、长度和恢复后的 mtime 可使状态指纹不变。展示可能过期；严格 `ready` 不复用缓存，校验失败清除该插件状态缓存。无可靠身份或纳秒时间时回退完整读取。
5. Gate 5：版本统一取 `FRAMEWORK_VERSION`（仍为 `2.8.1`），同框架版本下既有版本化 URL 不变，插件独立升级不保证刷新缓存。未修改 CSP、认证、业务逻辑或雷池配置。
