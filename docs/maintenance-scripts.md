# TaskDock 本地开发与维护

## 从 TaskDock 根目录运行

```powershell
python -m pip install -r project/requirements.txt
python -B -m unittest discover -s tests -t . -v
```

从 `2.4.1` 起，当前 AI 签到插件随 Python 回归验证，构建当前插件目录只需执行 `python -B project/scripts/build_catalog.py`。下面的 Node 命令用于历史桥接对照。

```powershell
npm --prefix project/module_build/ai run setup
npm --prefix project/module_build/ai test
npm --prefix project/module_build/ai run bundle
python -B project/scripts/build_catalog.py
```

浏览器回归使用本地演示实例。示例从根目录启动预览，在另一个终端执行测试。`TASKDOCK_PLAYWRIGHT` 指向本机可用的 Playwright 安装。

```powershell
python -B project/scripts/dev_server.py --demo --port 8776
```

```powershell
$env:TASKDOCK_UI_TEST_URL = 'http://127.0.0.1:8776'
node tests/ui/ui_scroll.cjs
```

测试脚本在 `tests/ui/`，截图和日志默认写入 `tests/output/`。常用入口还包括 `ui_smoke.cjs` 和 `ui_access.cjs`，运行前按脚本说明选择演示实例或登录预览。

脱敏审查包可直接导出到根目录的 `artifacts/reviews/`。使用尚不存在的批次名。

```powershell
python -B project/scripts/export_review_source.py artifacts/reviews/TaskDock-review-batch
```

## 发布与维护

本地离线升级包位于 [`artifacts/releases/`](../artifacts/releases/)。构建时指定 `--output` 的脚本可直接指向该目录。历史 NAS 部署脚本仍按当次记录的远端暂存目录及包名运行。

新版本从当前执行单核对待改文件、测试和回退要求。`2.1.17` 的运行验证分为本机 Python 回归、涉及界面时的 Edge 回归、涉及 AI 时的桥接构建和测试，以及发布前的隔离 Docker 验收。[2.1.17 执行单](review/taskdock_2_1_17_execution.md)

从 TaskDock 根目录构建并演练 `2.1.17` 本地离线包。演练从 `2.1.16` 存档及对应插件包创建合成数据，使用工作区 `build/` 下的独立副本。

```powershell
python -B project/scripts/build_offline_2_1_17.py --output artifacts/releases/taskdock-upgrade-2.1.17.tar.gz
python -B -m tests.check_offline_2_1_17
```

[2.1.17 离线包说明](offline-2.1.17.md)

从 TaskDock 根目录构建 `2.1.18` 框架包并运行冷副本演练。

```powershell
python -B project/scripts/build_offline_2_1_18.py --output artifacts/releases/taskdock-upgrade-2.1.18.tar.gz
python -B -m tests.check_offline_2_1_18
```

Edge 登录回归使用 `tests/ui/ui_access.cjs`。HTTP 走 `project/scripts/preview_access.py` 的默认实例。HTTPS 预览使用 `--https` 和 `https://127.0.0.1:<端口>`，复用同一测试入口。部署及会话恢复见 [2.1.18 离线升级说明](offline-2.1.18.md)。

构建 `2.2.0` 离线包前按上文重新编译 AI 并构建插件目录。

```powershell
python -B project/scripts/build_offline_2_2_0.py --output artifacts/releases/taskdock-upgrade-2.2.0.tar.gz
python -B -m tests.check_offline_2_2_0
```

调度及兼容组合测试见 [test_schedule_handoff.py](../tests/test_schedule_handoff.py)。网页监控和 RSS 的 Edge 回归使用 `tests/ui/ui_upgrade_1235.cjs`，预览参数为 `--demo --demo-new-modules --demo-upgrade`。

构建 `2.2.1` 修复包并验证从 `2.2.0` 冷卷升级与回退。

```powershell
python -B project/scripts/build_offline_2_2_1.py --output artifacts/releases/taskdock-upgrade-2.2.1.tar.gz
python -B -m tests.check_offline_2_2_0 --patch-release
```

```powershell
python -B project/scripts/build_offline_2_3_0.py --output artifacts/releases/taskdock-upgrade-2.3.0.tar.gz
python -B -m tests.check_offline_2_2_0 --ui-release
```

`2.3.0` 的界面验收使用 `ui_smoke.cjs`、`ui_scroll.cjs` 和 `ui_access.cjs`。[离线升级说明](offline-2.3.0.md)

离线升级包在大更新或集中升级时构建。单次补丁可在隔离源码副本构建测试插件目录，再进行 Python 和 Edge 回归。`2.3.1` 的源码升降级检查可在已构建测试目录的隔离副本运行 `python -B -m tests.check_offline_2_2_0 --policy-source`。

`2.3.4` 的工作台配套升级演练使用 `python -B -m tests.check_offline_2_2_0 --workbench-source`。在已构建测试目录的隔离源码副本执行，演练从 `2.3.0` 归档启动、升级到当前源码、加密卷恢复与原卷回退。

`2.3.5` 使用 `python -B -m tests.check_offline_2_2_0 --decoupled-source` 验证时区迁移和配套插件启动。从 `2.3.0` 归档建立合成卷，升级后验证加密恢复，再回到原卷。部署时在停机副本一并切换框架和配套插件，旧工作台无法在 `2.3.5` 启动。

## 2.4.1 技术栈验收

当前 AI 签到使用 `project/modules_src/ai-checkin/` 下的 Python 服务、存储、调度和平台适配。`tests/test_ai_python.py` 覆盖提交待核实、重试中断、读写并行、密钥及备份、日界和 HTTP 限制。真实平台协议与 Linux 镜像在最终集中验收时检查。

在停写的数据卷上运行 `backup_volume.py export --data <源卷> --output <备份文件> --plugin <插件ID>`。重复传入 `--plugin` 可选多个业务目录。`check` 验证归档，`restore --backup <备份文件> --output <新卷路径>` 恢复到尚不存在的目标。选取模式只包含相应 `data/<插件ID>` 目录及其中的业务库与密钥，应用配置和插件安装由新实例建立。需要拆分历史工作台中的凭据、记录或排期时，部署前在离线副本明确归属并核对导入结果。

Windows 合成样本中，三个并发客户端各请求两个接口 24 次。`/api/modules` 和 `/api/timeline` 的 P95 分别为 28.12 ms 和 15.62 ms，采样经 Flask 测试客户端执行。SQLite 同盘 40 次提交和备份分别用时 DELETE 54.01 ms、WAL 13.00 ms。选择继续使用 Flask/Waitress 和现有轮询，宿主页隐藏时暂停轮询并在返回时刷新。WAL 的 NAS 卷与并发收益留待目标环境验证。`uv` 的本机离线试跑缺少可解析的 `httpx` wheel，当前构建继续使用 pip。[本机采样日志](../build/2.4.1-validation/technology-baseline.log)

## 重部署候选

在隔离源码副本先运行 `python -B project/scripts/build_catalog.py`，然后调用 `python -B project/scripts/build_redeploy_candidate.py <候选归档路径>`。构建时逐文件比对源码与插件包。候选归档用于全新部署，包含完整镜像构建入口、配套插件和停写备份工具。增量更新使用对应版本的独立升级包，私有验证码插件单独处理。Linux 验收使用新数据卷，模拟恢复业务数据后再启用自动任务。

2026-12-08 的 `2.7.0` 候选包已纳入复审五项修复。后续插件源码变更仍须递增版本、重建目录后再打包，构建器会拒绝以不同内容重建已有版本。[候选包与验收](optional-updates-2.7.0.md#2026-12-08-本地候选验收)

导出和恢复在目标所在文件系统内暂存后发布，目标路径须尚未存在。冷卷若有非空 SQLite 回滚日志，工具在私有副本中完成回滚后再生成快照。发布失败时按提示核对文件系统支持或更换本地卷。

下表的 `scripts/` 命令在 `project/` 执行。插件发布工作副本位于 `artifacts/publish-repo/`。

## 常用入口

| 用途 | 入口 | 约束 |
| --- | --- | --- |
| 构建插件目录及随附包 | `python scripts/build_catalog.py` | AI 先按 `module_build/ai/package.json` 构建；已有版本内容不可覆盖。 |
| 核对并准备待发布的插件 | `python scripts/prepare_plugin_release.py --help` | 仓库提交与推送是独立步骤；参照当版发布记录。 |
| 离线准备或切换已安装插件 | `python scripts/upgrade_installed.py --help` | `--apply` 只能在停止服务、备份并验证数据卷之后执行。 |
| 检查冷卷与发布包 | `python scripts/audit_maintenance.py --help` | 默认发布目标是历史 `2.1.10`；新版本不得直接复用这些目标。 |
| 构建和验收 2.1.12 离线升级 | `python scripts/build_offline_2_1_12.py --help`、`python scripts/offline_2_1_12.py --help` | 发布和回退按[当版部署记录](deploy-2.1.12-20261203.md)，勿对运行中的原卷应用离线迁移。 |
| 多收件人配套插件升级及回退 | `scripts/deploy_mail_recipients.sh`、`python scripts/offline_mail_recipients.py --help` | 仅适用于[该次四插件发布](mail-recipients-release-20261204.md)，保留旧卷，不构建或变更框架镜像。 |
| 本地测试 | `python scripts/dev_server.py --demo`、`python scripts/preview_access.py` | 仅使用本机回环与合成数据；对应浏览器脚本为 `ui_*.cjs`。 |
| 生成供第三方审查的脱敏源码 | `python scripts/export_review_source.py --help` | 单独核对导出内容；不要将运行数据或凭据加入副本。 |

## 历史脚本

`build_*_release.py`、`*_maintenance.py`、`offline_2_1_11.py` 等仍保留在原路径，供历史部署与回退文档引用。它们可能包含固定插件版本或历史数据假设，不是新版通用入口；执行前先核对对应的 `docs/` 记录和目标版本。
