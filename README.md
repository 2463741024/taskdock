# TaskDock

TaskDock 是通过 Docker 自托管的插件工作台。

| 目录 | 内容 |
| --- | --- |
| [`project/`](project/README.md) | 框架、插件源码、Docker 配置和维护脚本 |
| [`docs/`](docs/README.md) | 开发、部署、审查与交接文档 |
| [`tests/`](tests/) | Python、AI 和浏览器测试，结果保存到 `tests/output/` |
| `build/` | 本地构建工作区、依赖和编译产物 |
| `artifacts/` | 本地发布仓副本、离线升级包和脱敏审查快照 |

## 版本与交付

框架 `2.8.x` 使用插件 API `1`。本仓是私有源码仓；推送到 `main` 或推送 `v*` 标签时，[CI 工作流](.github/workflows/ci-and-image.yml)自动测试、构建并发布框架镜像到 GHCR。插件目录、插件包和重部署归档由独立发布仓 `artifacts/publish-repo/` 交付，不随开发分支同步。仓库分工见[决策 D30](docs/DECISIONS.md)，发布与部署进度见[当前任务](PROJECT_STATUS.md#当前任务)。

在 `project/` 下可[拉取镜像或本地构建](project/README.md#启动)。控制台由 [app.js](project/static/app.js) 加载 [project/static/console/](project/static/console/) 下的原生 ES Modules，按导航、总览、插件、安装、设置和元数据拆分，无需前端构建。

在仓库根目录运行 [`.\scripts\run-regression.ps1`](scripts/run-regression.ps1) 执行完整回归。开发分支离线检查、Node 单测和本机预览见[本地开发与维护](docs/maintenance-scripts.md)。
