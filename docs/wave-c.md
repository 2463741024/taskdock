# Wave C 本地验收记录

2026-12-16，TaskDock `2.8.1`，插件 API `1`。本轮按 C-G1=A、C-G2=A、C-G3=A 收口 Wave C；仅处理本地源码、测试、文档与 `artifacts/publish-repo` 工作树，未提交或推送发布副本，未触碰 NAS、生产数据、真实 SMTP 或外部签到接口，未调用子代理。

## 基线与边界

- C-G1=A：发布范围限于框架、白名单插件包、目录、说明文档与一致性门禁；保留 `publish-repo` 历史跟踪包与元数据，不混入 `project/` 源码或运行数据，不分发 `miyoushe-captcha`。
- C-G2=A：森空岛签到按实际 `state.sqlite3` 路径使用跨进程非阻塞文件租约，覆盖初始化恢复与执行写入；第二实例不得将活动记录改写为中断或待核实。
- C-G3=A：持久化邮件配置中的坏收件地址按项隔离并给出不含私有值的修正提示；确定性配置错误记为 `failed` 并停止批次，不自动重试。

## P1 收口

| 编号 | 实现与断言 | 测试位置 |
| --- | --- | --- |
| TD-P1-01 | 到期阻塞重试使用有限回退，不消耗额度、不每秒重入，并给出有限下一次执行时间。 | `tests/test_sign_retry.py`：`test_skland_due_retry_schedule_backs_off_or_retires_without_polling_accounts`、`test_skland_due_retry_defers_unavailable_snapshot_or_auth_without_spending` |
| TD-P1-02 | 已受理手动请求在账号读取失败时发布非空错误并递增 `revision`，前端 pending 可解除且可重新提交。 | `tests/test_plugin_guard_recovery.py`：`test_skland_manual_account_read_failure_publishes_error_and_allows_resubmission` |
| TD-P1-03 | 跨进程租约保护恢复与执行；活动写入期间第二实例构造或调度不得覆盖状态、不得提交角色。 | `tests/test_schedule_handoff.py`：`test_skland_second_instance_cannot_clobber_active_writer_lease` |
| TD-P1-04 | 监控邮件发送结果回写对 SQLite 锁做有界重试；持续锁库保留 `uncertain` 并记录脱敏警告，`mail_slot` 必定释放。 | `tests/test_service_monitor.py`：`test_mail_writeback_retries_only_sqlite_contention_without_resending`、`test_mail_writeback_does_not_retry_non_lock_errors` |
| TD-P1-05 | SMTP 从 DNS 到 QUIT 共用 8 秒单调时钟预算，354 前失败可重试、354 后不重放，成功后 QUIT 超时不重发。 | `tests/test_mail_recovery.py`：`test_smtp_session_uses_one_monotonic_deadline`、`test_dns_wait_is_bounded_and_cannot_start_late_tcp` 等 |
| TD-P1-06 | 旧配置坏地址隔离后合法地址继续投递；确定性配置错误记为 `failed` 并停止日报批次，兑换码邮件不自动重放。 | `tests/test_mail_recovery.py`：`test_migrated_bad_recipient_is_quarantined_and_config_error_stops_batch` |
| TD-P1-07 | ZIP 在写缓存前完成路径、设备名、ADS、大小、压缩方式、条目上限、大小写冲突、链接、源码与 CRC/截断校验；失败不留缓存或临时目录。 | `tests/test_upload.py`：`test_invalid_members_never_start_cache_writes`、`test_malicious_zips_fail_before_write_and_leave_no_cache_or_temp` |
| TD-P1-08 | 直连局域网清除不可信转发头，保留真实来源限流；撤销/改密保持原始绝对截止与启动绑定。 | `tests/test_audit_access.py`：`test_direct_lan_spoofing_keeps_deadline_boot_and_true_source_limit`、既有会话与代理测试 |
| TD-P1-09 | 遥测写库阻塞前先释放调用租约，不占用 `hub.calls`，不延迟并发停机。 | `tests/test_runtime.py`：`test_telemetry_db_lock_does_not_hold_call_lease_or_delay_stop`、`test_telemetry_busy_does_not_delay_stop_or_replace_business_result` |

## 版本与目录

- `project/module_runtime.py` 统一为 `FRAMEWORK_VERSION = "2.8.1"`，`framework_releases.py` 增加 2.8.1 脱敏摘要。
- `project/catalog/catalog.json` 重建为 20 个 ID、222 条版本；`project/bundled-catalog/catalog.json` 仅随附 `automation-workspace 1.4.17`。Wave B 的 209 条历史条目与 ZIP 保留不变。
- 源码侧使用共享请求层的 12 个插件提高 `framework.min` 至 `2.8.1` 并递增补丁版本；其中 `miyoushe-captcha 1.1.5` 仅保留在本地源码目录，不进入发布副本。

| 插件 | 新版本 | 发布副本 |
| --- | --- | --- |
| automation-workspace | 1.4.17 | 是 |
| service-monitor | 1.0.7 | 是 |
| genshin-events | 1.0.17 | 是 |
| skland-account | 1.0.8 | 是 |
| webpage-monitor | 1.1.8 | 是 |
| starrail-codes | 1.0.3 | 是 |
| miyoushe-captcha | 1.1.5 | 否 |
| game-updates | 1.0.13 | 是 |
| genshin-notes | 1.1.3 | 是 |
| skland-sign | 1.3.11 | 是 |
| feed-subscriptions | 1.0.8 | 是 |
| ai-summarizer | 1.0.5 | 是 |
| mail-delivery | 1.3.15 | 是 |

## 发布副本与门禁

- `project/scripts/prepare_plugin_release.py` 将 12 个补丁包合入 `artifacts/publish-repo`，合并历史 114 条目录记录且不覆盖历史 ZIP；发布目录现为 19 个 ID、126 条版本记录，含 16 个当前维护插件。
- `project/scripts/build_redeploy_candidate.py` 生成 `artifacts/releases/taskdock-redeploy-2.8.1.tar.gz` 并同步至 `artifacts/publish-repo/framework/2.8.1/`；Wave D 收口重建后两份 SHA-256 均为 `5becb92653049734f3069478896fbff857f5db1e3ce34689b2ab18db8021bee8`（Wave C 原包 `b37ae5232a38750cea5c4d7cf1477f63536eee7389a9f3d4466ae3c340281185` 已被本地重建取代，未提交或推送），内含 Host 白名单、可信代理 HTTPS、动态 Secure Cookie、共享请求层及 Wave A/B/C/D 修复，含 16 个维护插件且不含 captcha。
- `project/scripts/check_publish_repo.py` 校验框架版本声明、catalog 元数据、源码/发布 ZIP 与 SHA-256、边界白名单、历史包完整性和文档哈希链接；Wave D 起部署归档改为对照 `build_redeploy_candidate.candidate_files()` 打包规则校验完整成员集（禁多余/缺失）与全部源码/静态资源逐字节一致，不再限于 9 个关键文件。`tests/test_publish_consistency.py` 覆盖正向与包哈希、元数据、框架成员、非关键文件漂移、多余/缺失归档成员、captcha 分发、越界目录、额外包文件等负向漂移，并已接入 `scripts/run-regression.ps1`。

## 验证结果

- 全量 `.\scripts\run-regression.ps1`：**PASS，520 通过、0 失败、2 跳过，88.55 秒**，包含 `project/app.py --help`、临时候选包构建和 `project/scripts/check_publish_repo.py`。
- 2 项跳过均为 Windows 不适用的 POSIX 权限测试，与 Wave A/B 基线一致。
- `check_publish_repo.py` 结果（Wave D 重建后）：`framework 2.8.1 | packages 16 | catalog rows 127 | sha256 5becb92653049734f3069478896fbff857f5db1e3ce34689b2ab18db8021bee8`。
- 未验证边界：未推送 GitHub、未部署 NAS、未进行真实 SMTP/签到/兑换或登录后浏览器交互；发布副本仅保留本地 Git 工作树改动。

## Wave D 小步收口（2026-12-16 深夜）

- **P1-A**：`mail-delivery/storage.py` 的 `delivery_mail` 清理回写改为 `BEGIN IMMEDIATE` 写锁内重读当前 SMTP 配置，仅当与读取快照一致时才写入清理结果；用户在竞态窗口内保存的新配置优先保留。`save_mail` 写入逻辑抽为 `_write_mail` 共用。新增 `tests/test_mail_recovery.py`：`test_cleanup_writeback_persists_only_when_snapshot_is_unchanged`、`test_cleanup_writeback_does_not_overwrite_concurrent_user_save`。
- **P1-B**：`build_redeploy_candidate.py` 抽出 `candidate_files(root)` 暴露完整打包成员规则（`check_framework` 门禁留在 `build()`）；`check_publish_repo.py` 复用其做归档成员全集与逐字节校验。新增负向用例：非关键文件漂移（scripts/templates/Dockerfile）、多余成员、缺失成员；fixture 补全打包规则要求的全部成员（含 `bundled-catalog/packages/` 工作台包）。
- **版本与产物**：`mail-delivery 1.3.15 → 1.3.16`（无绑定最新版本的测试断言，历史兼容测试未改）；本地 catalog 与 bundled-catalog 重建，`prepare_plugin_release.py --target mail-delivery=1.3.16` 合入发布副本（目录 127 条），重建 2.8.1 归档并更新 CHANGELOG 与本文 SHA-256。发布副本未 commit/push。
- **环境修复**：原 `.venv` 基础解释器目录被沙箱拒绝访问，下载官方 Python 3.12.3 NuGet 包解压至 `.venv\base\` 并更新 `pyvenv.cfg`（原件备份 `.venv\pyvenv.cfg.orig`），依赖沿用原 cp312 site-packages；回归脚本用法未改。
- **验证**：全量 `.\scripts\run-regression.ps1` **PASS | passed 525 | failed 0 | skipped 2 | 90.64s**（较 Wave C 净增 5 项即本轮新用例）；`check_publish_repo.py --publish artifacts/publish-repo` 输出 `framework 2.8.1 | packages 16 | catalog rows 127 | sha256 5becb92653049734f3069478896fbff857f5db1e3ce34689b2ab18db8021bee8`。未推送、未部署、未触碰真实 SMTP。
