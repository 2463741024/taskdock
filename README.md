# TaskDock

TaskDock 是通过 Docker 自托管的插件工作台。

| 目录 | 内容 |
| --- | --- |
| [`project/`](project/README.md) | 框架、插件源码、Docker 配置和维护脚本 |
| [`docs/`](docs/README.md) | 开发、部署、审查与交接文档 |
| [`tests/`](tests/) | Python、AI 和浏览器测试，结果保存到 `tests/output/` |
| [`build/`](build/) | AI 构建工作区、依赖和编译产物 |
| [`artifacts/`](artifacts/README.md) | 离线升级包、历史仓库副本和脱敏审查快照 |

## 版本与交付

- **已发布**：框架源码与 GitHub 发布基线为 `2.8.0`，插件 API `1`，发布仓库本地 HEAD 为 `e6c094a`。见 [2026-12-12 部署与回退](docs/deploy-2.8.0-20261212.md)。
- **生产增量**：[2026-12-14 记录](docs/STATUS_HISTORY.md#当前任务)显示 NAS 已运行 `taskdock:2.8.0-20261214-proxy-scheme`。该代理增量未重新打包推送至 GitHub。
- **本地 2.8.1 候选**：[publish-repo](artifacts/publish-repo/README.md) 与 `artifacts/releases/taskdock-redeploy-2.8.1.tar.gz` 已重建，纳入代理增量、`starrail-codes 1.0.3`、方案 A 总览网格对齐及 Wave A/B/C 修复；未提交、未推送、未部署。验收见 [Wave C](docs/wave-c.md)。
- **待授权**：R25–R27 发布、NAS 部署与真实账号/SMTP/登录后浏览器观察仍保持原边界，详见[当前任务](PROJECT_STATUS.md#当前任务)。

在 `project/` 下[启动 Docker](project/README.md#启动)。Python、AI 和浏览器验证命令见[本地开发与维护](docs/maintenance-scripts.md)。
