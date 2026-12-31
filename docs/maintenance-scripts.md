# TaskDock 本地开发与维护

以下 PowerShell 命令从源码仓根目录执行，使用已准备好的 `.venv` 和 Node.js。框架镜像与独立发布仓的分工见[决策 D30](DECISIONS.md)。

## 回归与预览

完整回归运行 `.\scripts\run-regression.ps1`，包括发布仓一致性检查。局部修改用 `.\scripts\run-regression.ps1 -Target tests/test_package_layout.py`，复跑上次失败项用 `.\scripts\run-regression.ps1 -LastFailed`。

开发分支不刷新发布仓时，以下离线检查只排除真实发布仓比对，保留合成夹具和控制台单测：

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q --tb=short --ignore=tests/output -o cache_dir=.tmp/pytest-cache -k "not test_current_publish_repository_is_consistent" tests
.\.venv\Scripts\python.exe -X utf8 -B project/app.py --help
node --test tests/ui/test_resilience_unit.mjs tests/ui/test_stop_update.mjs
```

本机预览使用临时数据，按需选择一个入口：

```powershell
.\.venv\Scripts\python.exe -B project/scripts/dev_server.py --demo --port 8767
.\.venv\Scripts\python.exe -B project/scripts/preview_access.py --ready --port 8891
```

前者预览演示控制台，后者预览已初始化的登录页。测试首次设置时去掉 `--ready`，测试临时 TLS 时使用 `--https`。

## 打包与发布核对

| 场景 | 命令 | 边界 |
| --- | --- | --- |
| 验证重部署候选 | `.\.venv\Scripts\python.exe -B project/scripts/build_redeploy_candidate.py .tmp/candidate.tar.gz` | 使用现有插件包并与源码比对。父目录须存在，输出文件须不存在。 |
| 重建插件目录 | `.\.venv\Scripts\python.exe -B project/scripts/build_catalog.py` | 写入 `project/catalog/`，只在隔离副本或发版时运行。插件内容变更先升版，再构建目录和候选包。 |
| 核对独立发布仓 | `.\.venv\Scripts\python.exe -B project/scripts/check_publish_repo.py` | 默认比对 `artifacts/publish-repo/`。仅在发布副本就绪时核对，不会代为同步或推送。 |

## 数据维护与审查

- `.\.venv\Scripts\python.exe -B project/scripts/backup_volume.py --help`：优先从停写卷执行 `export --data <源卷> --output <备份文件>`。用 `check --backup <备份文件>` 核验，再用 `restore --backup <备份文件> --output <新卷>` 恢复到不存在的路径。重复指定 `--plugin` 只导出选中的业务数据，不能替代整卷备份。
- `.\.venv\Scripts\python.exe -B project/scripts/upgrade_installed.py --help`：在维护容器内通过 `--data` 和 `--catalog` 指定卷和目录。默认预备已安装插件的新版环境；只有主容器已停止且整卷备份已核验后，才可加 `--apply` 切换版本。
- `.\.venv\Scripts\python.exe -B project/scripts/export_review_source.py artifacts/reviews/TaskDock-review-batch`：导出脱敏源码目录和同名 ZIP，使用未占用的批次名。外发前另行复核内容和授权。

## 历史脚本

已清理 `2.1.x` 至 `2.3.x` 无现役调用方的一次性脚本和旧 Dockerfile。考据时可从 Git 历史提取对应版本；仍由测试或打包链引用的文件保留在原路径。
