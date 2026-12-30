# TaskDock 项目状态

## 当前任务

- **项目身份锁**：`projects/TaskDock`｜入口：`projects/TaskDock/PROJECT_STATUS.md`
- **`miyoushe-captcha 1.1.8` 单插件补丁发版（2026-12-30）**：
  - [x] `engine/crack.py` 补齐 `keepalive_loop` 指数退避（上限 `600s`）、可中断等待、成功复位与告警降噪；合并前单 `engine/main.py`（`VERSION=1.0.3`）重试与阶段日志、`engine/predict.py` top-2 兜底与 `sub_count`/`nan_to_num` 防护；`tests/test_captcha_diagnostics.py` 新增退避与中断单测。
  - [x] 升版 `miyoushe-captcha` `1.1.7 → 1.1.8`（`runtime.assets` 模型清单与哈希未变），重打包 `miyoushe-captcha/1.1.8.zip`（40,302 字节，13 成员，SHA-256 `5b6d9d7d094c7fcda844df9be7f06d79b8576e30afae71c9fe1cb62f66ef4eae`，不含 `.onnx`）；框架版本保持 `2.8.8`，原地刷新 `taskdock-redeploy-2.8.8.tar.gz`（560,416 字节，SHA-256 `f5ba8ef76ea2f992fd3447a6e55fab5b43aad8be9a9b9654534925eb3dca9da6`）。
  - [ ] 待完成：一致性校验、双仓推送及 NAS 目录同步 / 控制台升级核验。
- **`codex-reset-watch 1.0.2` 单插件补丁发版（2026-12-26）**：
  - [x] `project/modules_src/codex-reset-watch/client.py` 增补 `scheduled_reset.scheduled_for` 解析，`tests/test_codex_reset_watch.py` 补充 `test_live_scheduled_for_sample_parsed_and_rendered`；插件版本 `1.0.1 → 1.0.2`，同步更新 `tests/test_runtime.py:445`。
  - [x] 重打包 `codex-reset-watch/1.0.2.zip`（15,025 字节，SHA-256 `f909f498e9e68f3aff5d95581382fec650abd388734db0f6635209567613f0bc`）；框架版本保持 `2.8.8`、其余 17 个维护插件版本不变、未触碰 NAS 容器；为满足 `check_publish_repo.py` 逐字节一致性门禁，经用户授权原地刷新 `taskdock-redeploy-2.8.8.tar.gz`（558,274 字节，SHA-256 `b30191ddd0687926a49006cf038d2f1b4a6fe9653b2578b75c729f99731a101b`）。
  - [x] 回归测试：`uv run` 全量首跑 `674 passed / 3 skipped`（仅 `test_fw_environment.py` 6 项因 overlay `pip` 路径隔离报错）；改用临时 `.tmp/release-venv`（`pip==26.3.1`）补跑 `test_fw_environment.py` + `test_codex_reset_watch.py` + `test_publish_consistency.py` 得 `34 passed, 11 subtests passed, 0 failed`；`check_publish_repo.py` `PASS`（`framework 2.8.8 | packages 18 | catalog rows 167`）；`project/app.py --help` 退出码 `0`。
  - [x] 发布仓 `2463741024/taskdock-modules` 已推送 `origin/main`（commit `d383a48`）；待用户在现有 NAS 控制台点「检查更新」升级 `codex-reset-watch` 至 `1.0.2`。
- **2.8.8 10 项 UI/交互打磨正式发版与纯云端上线（2026-12-25）**：
  - [x] R1：框架版本递增 `2.8.7 → 2.8.8`（静态资源 `?v=2.8.8`）；`codex-reset-watch` 因 `static/watch.css` 深色对比度修复递增 `1.0.0 → 1.0.1`，其余 17 个维护插件版本不变；同步更新 `project/framework_releases.py`、`tests/test_publish_consistency.py`、`tests/test_runtime.py`。
  - [x] R2：重建目录与候选包 `taskdock-redeploy-2.8.8.tar.gz`（59 个成员、558,271 字节、SHA-256 `157f8599beeb4c05d12ebf458e3775edc5b7af17fa5ab581ac318099625b7ffc`）及 `codex-reset-watch/1.0.1.zip`（15,018 字节、SHA-256 `d6827365b7b4f2faca197c47262c113059913295f3f5924bedbf4819da591f71`）；同步 `artifacts/publish-repo`（`catalog.json` 166 条、`CHANGELOG.md`、`README.md`）；无参全量 `scripts/run-regression.ps1` `PASS | passed 677 | failed 0 | skipped 2 | 451.75s`（`test_publish_consistency.py` 全绿）。
  - [x] R3：双仓推送：发布仓 `2463741024/taskdock-modules` commit `a3aecce`、源码仓 `2463741024/taskdock` commit `c119f4b`；GitHub Actions Run `51808498899` 首轮全绿（`test=success` 1m4s、`build-and-push=success` 47s）。
  - [x] R4：NAS（`N100`）匿名拉取 `ghcr.io/2463741024/taskdock:2.8.8`（ID `sha256:335c74303831fc2d79afc524978cf8c4b298638bcbce8f0185c28abfffc9c88b`，Digest `sha256:8642cacc5342dc06c271538d9b8a0630fad458c844439e1c0a19ccd6ed0f68e3`，`199,320,490` 字节）；停机 `umask 077` 冷备至 `/root/taskdock-backup-pre-2.8.8-20261225/taskdock-data-snapshot.tar.gz`（1.2G / `1,215,567,879` 字节，`chmod 600`，SHA-256 `bbebe244c61d076f5d0fd309c2ce595d710d86b721bfb75824aab12740712a31`），保留 `ghcr.io/2463741024/taskdock:2.8.7` 与 `compose-2.8.7-ghcr.override.yaml`；新建 `compose-2.8.8-ghcr.override.yaml` 平滑切换 `taskdock280`（8s `running healthy`）。
  - [x] R5：线上验收：容器内与 LAN `http://192.168.5.7:8081/health` 均返回 `200 {"degraded":false,"ok":true}`；`/access/login` `?v=2.8.8` 6/6（`?v=2.8.7` 为 0）；SQLite `PRAGMA quick_check` `SQLITE_TOTAL=17 BAD=0`；启动日志无报错；`infra-health -Target nas` `OK 51 WARN 0 FAIL 0 unassessed 0`（`EXIT=0`）；`ops-snapshot --target nas` `nas OK | version=2.8.8 | docker_ok=7/7 | used_pct:/=48 | used_pct:/vol1=71 | taskdock=True | http=401 | api_ms=0.45`。
- **2.8.7 停机确认修复与纯云端发版上线（2026-12-24）**：
  - [x] R1：`StopConfirmation` 120s TTL 收敛至 `DockManager.update()` 入口受理并原子核销；`check_live()` 移除重复 `expires` 检查，保留活跃实例/停止态/在途调用校验与准备后依赖集合重验（[D31](docs/DECISIONS.md)）；`tests/test_manager.py` 补齐 4 项离线单测；框架版本递增 `2.8.6 → 2.8.7`，18 个维护插件版本不变。
  - [x] R2：重新打包 `taskdock-redeploy-2.8.7.tar.gz`（59 个成员、557,126 字节、SHA-256 `d2f2892e54b44b9770617603ffd39b7d30cd0efccfa9b79d42bde1e68c0779ff`），同步 `artifacts/releases/` 与 `artifacts/publish-repo/framework/2.8.7/`；`test_publish_consistency.py` 11/11 通过；无参全量 `scripts/run-regression.ps1` `677 passed | 0 failed | 2 skipped | 141.95s`；DeepSeek 代码只读审计 `无明显漏洞`。
  - [x] R3：双仓推送：源码仓 `2463741024/taskdock` commit `33438ee`、发布仓 `2463741024/taskdock-modules` commit `2f7f4cb`；GitHub Actions Run `51378888997` 首轮全绿（`test=success`、`build-and-push=success`，2m4s）。
  - [x] R4：NAS（`N100`）零 `docker build` 匿名拉取 `ghcr.io/2463741024/taskdock:2.8.7`（10s，ID `sha256:ae43f54a98a6e13fbc00b1fc77d410b54b3d6b49f80b6d5b135b8eb12b9690e4`，Digest `sha256:15d38e7eaea66b376cc471106c19f1ba8016700d14996510f1e9dd36d8b25959`，`199,317,904` 字节）；停机 `umask 077` 冷备至 `/root/taskdock-backup-pre-2.8.7-20261223/taskdock-data-snapshot.tar.gz`（1.2G / `1,215,542,714` 字节，`chmod 600`，SHA-256 `10a6d228bd8c215fb13f332d5c0325b3e97369d79bbfa02ec2f1822feeebfb54`），保留 `ghcr.io/2463741024/taskdock:2.8.6`（`db98d2a3a545`）与 `compose-2.8.6-ghcr.override.yaml`；新建 `compose-2.8.7-ghcr.override.yaml` 平滑切换 `taskdock280`（6s `running healthy`）。
  - [x] R5：线上验收：容器内与 LAN `http://192.168.5.7:8081/health` 均返回 `200 {"degraded":false,"ok":true}`；`/access/login` `?v=2.8.7` 6/6（`?v=2.8.6` 为 0）；SQLite `PRAGMA quick_check` `sqlite_total=18 bad=0`；16 个插件（15 `running=1`，`genshin-notes 1.1.6` 维持 `running=0`，`miyoushe-captcha 1.1.7` 已 `running=1`），`dock_origins` `16/16 github`；启动日志无报错；`ops-snapshot --target nas` `nas OK | docker_ok=7/7 | used_pct:/=47 | used_pct:/vol1=74 | handshake_age_s=95 | taskdock=True | http=401 | api_ms=0.36`。
- **方案 B：独立私有源码仓与 GHCR 自动构建上线（2026-12-23）**：
  - [x] B1：新建独立私有源码仓 `https://github.com/2463741024/taskdock`（`private: true`），`artifacts/publish-repo` 继续保持完全独立的嵌套发布仓（工作树干净 `## main...origin/main`），见 [D30](docs/DECISIONS.md)。
  - [x] B2：落地 `.gitignore`（严格隔离 `/artifacts/`、`.venv/`、`build/`、`tests/output/`、`*.onnx`、`/project/catalog/assets/` 约 176.5 MiB 无扩展名模型副本、数据库、凭据及 25 个 Windows ACL 不可读历史 ZIP）、`.dockerignore`、`.gitattributes`（防 CRLF 破坏字节校验）、`.github/workflows/ci-and-image.yml`（`test` + `linux/amd64` 镜像构建 + 容器冒烟 + `ghcr.io/2463741024/taskdock` 推送 + 保留最近 4 个版本自动清理）及 `tests/test_publish_consistency.py` CI 缺发布仓自动跳过守卫；`project/` 下业务源码与 `Dockerfile` 零改动，2.8.6 发布一致性完好。
  - [x] B3：本地无参全量 `scripts/run-regression.ps1` `PASS | passed 673 | failed 0 | skipped 2`；DeepSeek 只读审计发现 2 项 P1（冒烟兼容 `/access/login` 无配置 `503`、限制发布分支及校验 tag 版本一致）均已修复。
  - [x] B4：三次提交推送（`cb18fbc` → `bb4c19c` → `aa545c1`）后，GitHub Actions 运行 `51363901174` 全绿通过（`test=success`、`build-and-push=success`，含 `clean-startup-ok` 与推送至 `ghcr.io/2463741024/taskdock:{2.8.6,sha-aa545c130785,latest}`）；**本轮未修改或重启 NAS 生产容器**。
  - [x] B5（2026-12-23）：NAS（`N100`）已完成公开 GHCR 镜像免登录拉取与平滑切换上线：
    - 匿名拉取 `ghcr.io/2463741024/taskdock:2.8.6` 成功（无 `docker login`，15s 完成；首轮因包可见性尚未生效返回 `401`，用户确认设为 Public 后放行）；镜像 ID `sha256:db98d2a3a545702afe9fad07aaf663ca2f2ab3d4622c42f71298323f3b1b1358`，Digest `sha256:0a60d189eedfe84b3414e03a8d8dc0352a65a43d626b33868baf33d94b3fbb2a`，`amd64/linux`，`199,317,551` 字节，`User=10001:10001`、`WorkingDir=/app`、`Cmd=["python","app.py"]` 与 `Healthcheck` 均与本地 `taskdock:2.8.6-20261223` 一致。
    - 停机后 `umask 077` 冷备至 `/root/taskdock-backup-pre-2.8.6-ghcr-20261223/taskdock-data-snapshot.tar.gz`（872M / `913,454,022` 字节，`chmod 600`，SHA-256 `5e3469a8016c3c39c1a9f51921102ca3ee12ffe5b3850d7124a631d1a213f68b`）及 3 份前序 compose 文件；保留本地镜像 `taskdock:2.8.6-20261223`（`e1b2417b0315`）与 `compose-2.8.6-20261223.override.yaml` 作为回滚基线。
    - 新建 `/vol1/1000/Docker/TaskDock/compose-2.8.6-ghcr.override.yaml`（`pull_policy: missing`），在 `taskdock280` project 下原地切换，`6s` 进入 `Up (healthy)`。
    - 线上验收：容器内与 LAN `http://192.168.5.7:8081/health` 均返回 `{"degraded":false,"ok":true}`；`/access/login` 静态资源 6/6 `?v=2.8.6`（`?v=2.8.5` 为 0），`lucide.min.js?v=2.8.6` HTTP 200（`357,757` 字节，`sourceMappingURL=0`）；SQLite `PRAGMA quick_check` `total=17 bad=0`；已装 16 个插件（15 `running=1`，`genshin-notes 1.1.6` 维持停用 `running=0`，`miyoushe-captcha` 仍运行 `1.1.3`），`dock_origins` `16/16 github`；启动日志无新增报错，本地 ONNX 模型零重下直接就绪；`ops-snapshot --target nas` `nas OK | version=None | docker_ok=7/7 | used_pct:/=45 | used_pct:/vol1=74 | handshake_age_s=120 | taskdock=True | http=401 | api_ms=0.48`（`version=None` 为工具侧待适配 GHCR 纯 semver tag）。
    - `group/deepseek` 只读复核已完成（建议后续按需固定 `@sha256` digest、补齐 `gzip -t`/恢复演练、适配 `ops-snapshot` 版本解析）。
- **2.8.6 正式发版与 NAS 上线（2026-12-23）**：
  - [x] R1：框架版本递增 `2.8.5 → 2.8.6`（静态资源统一 `?v=2.8.6`），全部 18 个维护插件（含 `miyoushe-captcha 1.1.7`）版本不变；同步更新 `project/framework_releases.py`、`artifacts/publish-repo/CHANGELOG.md` 与 `README.md`（记录 `module_runtime.py:Hub.fetch_asset()` 优先 Release Assets 并回退 Contents API、302 跨域重定向剥离 `Authorization` 与域名/端口白名单、`fsync` 原子落盘、并发单飞去重与无锁 I/O）。
  - [x] R2：重新打包 `taskdock-redeploy-2.8.6.tar.gz`（共 59 个归档成员、18 个维护插件、556,998 字节、SHA-256 `5fbf090872d647c50283e9d4674062f81a1bf1df708c7c688a923fd5d12db01f`，不含 `.onnx`），同步至 `artifacts/releases/` 与 `artifacts/publish-repo/framework/2.8.6/`。
  - [x] R3：`check_publish_repo.py` 通过（`framework 2.8.6 | packages 18 | catalog rows 165`）；无参全量 `scripts/run-regression.ps1` `PASS | passed 673 | failed 0 | skipped 2 | 99.84s`（退出码 0）。
  - [x] R4：根目录无 `.git`；`artifacts/publish-repo` 仅 3 个预期文件变更（`CHANGELOG.md`、`README.md`、新增 `framework/2.8.6/taskdock-redeploy-2.8.6.tar.gz`），已提交并推送 `origin/main`（`80078830fb1bd08d2fb8e8a3d59aa8c40dbdbb59`）。
  - [x] R5：NAS（`N100`）已 `umask 077` 备份至 `/root/taskdock-backup-pre-2.8.6-20261223/taskdock-data-snapshot.tar.gz`（872M，`chmod 600`，SHA-256 `b6ae3e901df45af99185815b3e4d8a189aeee7c95db38ca872865af01d17485b`）及 3 份前序 compose 文件；保留 `taskdock:2.8.5-20261223`（`bddf18e85faf`）与 `compose-2.8.5-20261223.override.yaml`；在 `taskdock280` project 下构建并切换至 `taskdock:2.8.6-20261223`（`e1b2417b0315`，5s `Up (healthy)`）。
  - [x] R6：线上验收：容器内及 LAN `http://192.168.5.7:8081/health` 均返回 `{"degraded":false,"ok":true}`；`/access/login` 静态资源 `?v=2.8.6` 6/6（`?v=2.8.5` 为 0），`lucide.min.js?v=2.8.6` `sourceMappingURL=0`；SQLite `PRAGMA quick_check` `total=17 bad=0`；已装插件 16 个（15 `running=1`，`genshin-notes` 维持停用 `running=0`），`dock_origins` 16/16 `github`；启动日志无新增报错，验证码识别器与本地 ONNX 模型零重下直接就绪；`ops-snapshot --target nas` `nas OK | version=2.8.6-20261223 | docker_ok=7/7 | used_pct:/=43 | used_pct:/vol1=74 | handshake_age_s=88 | taskdock=True | http=401 | api_ms=8.07`。
  - [ ] 待手动收尾：若尚未在控制台升级，登录控制台点击「检查更新」将 `miyoushe-captcha` 升级至 `1.1.7`。

## 既有发布与待办

- **2.8.5 正式发版与 NAS 上线（2026-12-23）**：
  - [x] R1：历史本地来源按公开目录迁移，保留显式本地选择和本地专属插件；拉取失败标明降级。见 [D28](docs/DECISIONS.md)。
  - [x] R2：上传校验 ZIP 魔数，区分新装、升级、重装、降级，复用停机确认与运行态恢复。五组定向 `unittest` 共 112 项通过，退出码 0。
  - [x] R3：缺少来源记录时仍尊重显式本地锁定；来源状态与刷新成功记录在运行态锁外读写数据库，写入由 `hub.operations` 串行化。
  - [x] R4：Step 0 确认 `2463741024/taskdock-modules` 为私有仓库（匿名 API/Web 均返回 `404`，已认证 `git ls-remote origin HEAD` 成功；本机 `gh` 未登录）；按 [D29](docs/DECISIONS.md) 恢复分发 `miyoushe-captcha 1.1.7` 源码包（38,625 字节，13 文件，SHA-256 `1f6b6a6a7e13aac76dc0399bed6639f6b460fe77229f69fe3a4916b6d2bce974`），不含 ONNX 权重。部署包 `taskdock-redeploy-2.8.5.tar.gz` 共 59 个成员、18 个维护插件、554,688 字节，SHA-256 `eb382b664d1cb9519de7f725a2672d7909dd573d6b805a63ca742914aa512269`；[发布记录与校验值](artifacts/publish-repo/CHANGELOG.md#285--2026-12-23) 已同步。
  - [x] R5：`check_publish_repo.py` 通过（165 条）；全量 `scripts/run-regression.ps1` 664 通过、0 失败、2 跳过（102.44s），退出码 0；`artifacts/publish-repo` 仅 6 个预期变更文件，根目录无 `.git`，已推送 `origin/main`（`15ac9fb806825107ed89bdfd0705620593d18546`）。
  - [x] R6：NAS（`N100`）已 `umask 077` 备份至 `/root/taskdock-backup-pre-2.8.5-20261223/taskdock-data-snapshot.tar.gz`（872M，`chmod 600`，SHA-256 `c427f51057eb728a9b20537b045f5ff66efebbbb27c007c7e01f779ee5ade14f`）及 3 份前序 compose 文件；保留 `taskdock:2.8.4-20261222` 与 `compose-2.8.4-20261222.override.yaml`；在 `taskdock280` project 下切换至 `taskdock:2.8.5-20261223`（`bddf18e85faf`，6s `Up (healthy)`）。
  - [x] R7：线上验收：容器内及 LAN `http://192.168.5.7:8081/health` 均返回 `{"degraded":false,"ok":true}`；`/access/login` 静态资源 `?v=2.8.5` 6/6（`?v=2.8.4` 为 0），`lucide.min.js?v=2.8.5` `sourceMappingURL=0`；SQLite `PRAGMA quick_check` `total=17 bad=0`；已装插件 16 个（15 `running=1`，`genshin-notes` 维持停用 `running=0`），`dock_origins` 16/16 已迁移为 `github`；`ops-snapshot --target nas` `nas OK | version=2.8.5-20261223 | docker_ok=7/7 | used_pct:/=42 | used_pct:/vol1=73 | taskdock=True | http=401 | api_ms=0.43`。
  - [ ] 待手动收尾：登录控制台点击「检查更新」，将 `miyoushe-captcha` 从 `1.1.3` 一键升级至 `1.1.7`。

## 既有发布与待办

- **2.8.4 正式发版与 NAS 上线（2026-12-22）**：
  - [x] R1：`tests/test_starrail_codes.py` 动态包改为 `test_sr_codes`，同步 3 处导入及 19 处 `patch()` 引用。修复前 unittest 复现导入错误，修复后专项 18 项通过。
  - [x] R2：框架 `2.8.3 → 2.8.4`，静态资源随版本更新为 `?v=2.8.4`；16 个公开插件递增补丁，新增 `codex-reset-watch 1.0.0`。工作台和米游社签到要求框架 2.8.4，按能力保护可选提供者。两退役插件不变。本地专属插件 `miyoushe-captcha 1.1.7` 仅源码和 `local_sources`，未打包，见 [D27](docs/DECISIONS.md)。
  - [x] R3：`artifacts/publish-repo` 已同步并推送 `origin/main`（`98c9919`，目录 147 → 164 条，25 文件变更）。部署包 `framework/2.8.4/taskdock-redeploy-2.8.4.tar.gz` 共 58 个成员、17 个公开插件、514,210 字节，SHA-256 `de6c233f1e28865648da97782e14370bc928591f32122191886447a514774a06`。已移除发布副本的私有插件文档与索引，本轮归档及内嵌包无私有 ID；历史 6 个框架包和 10 个插件 ZIP 中的既有 ID 引用未改写。
  - [x] R4：无参 `scripts/run-regression.ps1` 返回 `PASS | passed 652 | failed 0 | skipped 2 | 149.69s`；进程内设置 `PYTHONPATH=project`，`unittest discover -s tests -p "test_*.py"` 返回 `Ran 654 tests in 137.267s`、`OK (skipped=2)`。两项包一致性专项及发布一致性脚本通过。
  - [x] R5：NAS（`N100`）已 `umask 077` 备份至 `/root/taskdock-backup-pre-2.8.4-20261222/taskdock-data-snapshot.tar.gz`（871M，`chmod 600`，`tar` 退出 0）及 3 份旧 compose 文件；保留 `taskdock:2.8.3-20261220` 与 `compose-2.8.3-20261220.override.yaml` 不删除；构建并切换至 `taskdock:2.8.4-20261222`（`33be75b37091`，6s `Up (healthy)`）。
  - [x] R6：线上验收：容器内及 LAN `http://192.168.5.7:8081/health` 均返回 `{"degraded":false,"ok":true}`；`/access/login` 静态资源 6/6 `?v=2.8.4`（`?v=2.8.3` 为 0），`/static/vendor/lucide.min.js?v=2.8.4` `sourceMappingURL=0`；SQLite `PRAGMA quick_check` `total=16, bad=0`；已装插件 `15/15 running=1`；`ops-snapshot --target nas` `nas OK | version=2.8.4-20261222 | docker_ok=7/7 | used_pct:/=40 | used_pct:/vol1=73 | taskdock=True | http=401 | api_ms=0.41`。
  - [ ] 待手动收尾：登录控制台点击「检查更新」升级已装公开插件并安装配置 `codex-reset-watch 1.0.0`；`miyoushe-captcha` NAS 仍运行 `1.1.3`（本地源码 `1.1.7` 未进发布源，如需升级须私有方式单独同步）。

## 历史阶段

- **2.8.3 正式发版与 NAS 上线（2026-12-20）**：已完成 5 项框架 P1 修复（FW-1~FW-5）与 6 个插件修复（PL-1~PL-6）的版本递增、重打包、同步 `artifacts/publish-repo`、全量无参回归全绿、GitHub 推送（`3b41080`）与 NAS 冷备切换上线。
  - [x] 框架 `2.8.2 → 2.8.3`；6 个改动插件递增并合入 `publish-repo`（目录 141 → 147 条）：`miyoushe-account 1.1.6`、`mail-delivery 1.3.17`、`miyoushe-sign 1.3.9`、`ai-checkin 1.5.6`、`starrail-codes 1.0.5`、`genshin-notes 1.1.5`；其余未改动插件及本地专属 `miyoushe-captcha` 未改动。
  - [x] 全量无参回归 `PASS | passed 628 | failed 0 | skipped 2 | 84.30s`；`PASS publish consistency | framework 2.8.3 | packages 16 | catalog rows 147 | sha256 8759fc24de35e5ab029ebe5a81c38b1c35dcbad5c299d41c30cf4571a87a20fc`（497,873 bytes）。
  - [x] GitHub `artifacts/publish-repo` 已推送 `origin/main`（`3b41080`，仅 3 修改 + 7 新增预期文件，根目录无 `.git`）。
  - [x] NAS（`N100`）已冷备 `/root/taskdock-backup-pre-2.8.3-20261220/taskdock-data-snapshot.tar.gz`（`umask 077`，`chmod 600`，871M，`tar` 退出 0），保留 `taskdock:2.8.2-20261219`（`3a3e6f030c7e`）与 `compose-2.8.2-20261219.override.yaml`；切换至 `taskdock:2.8.3-20261220`（`e360d133fca1`，`Up (healthy)`）。
  - [x] 线上验收：容器内及 LAN `http://192.168.5.7:8081/health` 均返回 `{"degraded":false,"ok":true}`；`/access/login` 静态资源 6/6 `?v=2.8.3`（`OLD_282=0`），`lucide.min.js` `sourceMappingURL=0`；SQLite `PRAGMA quick_check` `total=16, bad=0`；已装插件 `15/15 running=1`；Linux `renameat2`（`RENAME_NOREPLACE`）隔离冒烟 `PASS`（`mode=0o600`, `nlink=1`, `FileExistsError` 不覆盖无残留）；`health.ps1 -Target nas` `OK 38 WARN 1 FAIL 0`（既有 `/vol1 75%` WARN）。
  - [ ] 待观察：登录控制台点击「检查更新」升级运行态的 6 个插件包；复核登录后 `/api/modules` HTTP 端到端热态耗时；观察自然轮询日志与 `CHANGELOG.md` 日期（UTC `2026-12-19` / 本地 `2026-12-20`）不影响运行。
- **2.8.2 历史发版与上线（2026-12-19）**：已完成版本递增、15 个插件重打包（`miyoushe-captcha 1.1.6` 仅本地目录，不进发布源）、同步 `artifacts/publish-repo`、全量无参回归全绿、GitHub 推送（`6048d63`）与 NAS 切换上线。
  - [x] 框架 `2.8.1 → 2.8.2`；14 个可分发改动插件递增并合入 `publish-repo`（目录 127 → 141 条），4 个未改动插件保持原版本（`mail-delivery 1.3.16`、`genshin-redeem 1.1.10`、`code-discovery 1.0.0`、`code-redemption 1.0.0`）。
  - [x] 回归期间抓出并修复 `genshin-notes/service.py` 更新守卫回归（`elif self.requested:` 补回 `self.paused = True; reserved = True` 并保护 `reason`、`else:` 显式置 `reason = ""`），同步更新 `tests/test_runtime.py` 与 `tests/test_ui_resilience.py` 断言。
  - [x] 全量无参回归 `PASS | passed 587 | failed 0 | skipped 2 | 76.92s`；`PASS publish consistency | framework 2.8.2 | packages 16 | catalog rows 141 | sha256 7753cde2373e5326989e85ec7a93329531d4b4e4d5fc1ddfa7307267cdef5e9e`。
  - [x] GitHub `artifacts/publish-repo` 已推送 `origin/main`（`6048d63`，同时推齐此前领先的 `2.8.1` 提交 `13a70bf`）。
  - [x] NAS（`N100`）已保留 `taskdock:2.8.1-20261216` 与 `/root/taskdock-backup-pre-2.8.2-20261219`（`umask 077` 快照 871M），切换至 `taskdock:2.8.2-20261219`（`3a3e6f030c7e`，`Up (healthy)`，17/17 SQLite `quick_check` `ok`，`/access/login` 全静态资源 `?v=2.8.2`，`lucide.min.js` `sourceMappingURL=0`）。
  - [ ] 待观察：登录控制台执行「检查更新」升级运行态插件包；复核登录后 `/api/modules` HTTP 端到端热态耗时；观察自然轮询日志中的 `#1` / `#6` 诊断输出。
- **阶段完成**：[R1–R24、D-1、D-2](docs/STATUS_HISTORY.md#当前任务)；[Wave A R32–R40](docs/wave-a.md)；[Wave B R41–R46](docs/wave-b.md)；[Wave C TD-P1-01–09 与 2.8.1 发布副本](docs/wave-c.md)；[Wave D 两项 P1 小步收口](docs/wave-c.md#wave-d-小步收口2026-12-16-深夜)。
- **Wave C 结果**：九项 P1 全部落盘并转绿；框架升至 `2.8.1`，源码目录 20 个 ID、222 条版本；本地发布副本 19 个 ID、126 条版本、16 个当前维护插件与 12 个新增补丁包，不含 `miyoushe-captcha` 分发包。
- **Wave D 结果**：P1-A 邮件清理回写改为写锁内条件写入（用户并发保存优先）；P1-B 发布门禁升级为归档完整成员集与全部源码/静态资源逐字节校验。`mail-delivery 1.3.16` 合入发布副本（目录 127 条），2.8.1 归档本地重建；源码目录 20 个 ID、223 条版本。
- **待授权发布**：
  - [ ] R25：代理增量已纳入本地 `2.8.1` 发布副本，待授权推送 GitHub。
  - [ ] R26：`starrail-codes 1.0.3` 已纳入本地发布副本，待授权推送与部署。
  - [ ] R27：方案 A 总览网格对齐已纳入本地候选，待授权推送与部署。
  - [ ] R28：观察真实账号自然签到及兑换结果。
  - [ ] R29：观察 SMTP 实际投递。
  - [ ] R30：观察 D-1 自治调度健康面板，区分调用状态与业务结果。
  - [ ] R31：获准后补登录后的浏览器交互验证。
- **Wave D 边界**：当时仅更新本地源码、测试、文档与 `artifacts/publish-repo` 工作树；未提交、推送或部署，未触碰 NAS、真实 SMTP 或外部签到。根目录未初始化 Git，发布副本未执行 commit/push。
- **版本与产物**：框架 `2.8.1`、插件 API `1`；候选包 `artifacts/releases/taskdock-redeploy-2.8.1.tar.gz` 与发布副本同包 SHA-256 为 `5f331a4da111c385892bc69a6bf9efab91826ae62554de2f0658aa0d433c8268`（含 Linux venv symlink 兼容修复重建，取代原 `5becb926…`）。
- **已验证**：2026-12-16 全量回归 `PASS | passed 529 | failed 0 | skipped 2`（含 Linux venv 软链兼容 4 项新增单测、应用入口、候选用例与发布一致性门禁 `framework 2.8.1 | packages 16 | catalog rows 127`）；2 项跳过为 Windows 不适用的 POSIX 权限测试。见 [Wave C/D 验收](docs/wave-c.md#验证结果)。
- **环境备注**：原 `.venv` 基础解释器目录被沙箱拒绝访问；已用官方 Python 3.12.3 NuGet 包修复至 `.venv\base\`（`pyvenv.cfg` 原件备份 `.venv\pyvenv.cfg.orig`），依赖沿用原 site-packages，回归脚本未改。
- **定位**：`project/module_runtime.py`、`project/modules_src/`、`project/scripts/check_publish_repo.py`、`artifacts/publish-repo/`；[D18、D21–D24](docs/DECISIONS.md)。

## 维护入口

- [完整状态历史](docs/STATUS_HISTORY.md) · [开发与发布历史](docs/DEVELOPMENT_HISTORY.md) · [架构决策](docs/DECISIONS.md)
- [2026-12-12 部署与回退基线](docs/deploy-2.8.0-20261212.md) · [12 月 14 日后续生产增量](docs/STATUS_HISTORY.md#当前任务)
- [源码与启动](project/README.md) · [维护命令](docs/maintenance-scripts.md) · [回归脚本](scripts/run-regression.ps1) · [发布仓库](artifacts/publish-repo/README.md)

## Wave A 已验要求

以下为 [Wave A 本地验收](docs/wave-a.md) 的历史阶段记录。

  - [x] R32 TD-P0-01：完整原包与解压树校验、离线回退、显式修复。
  - [x] R33 TD-P0-07：资源摘要、认证与数据路径安全。
  - [x] R34 TD-P0-04：监控探测和发信前复核。
  - [x] R35 TD-P0-05：邮件更新预约，调用忙时延期。
  - [x] R36 TD-P0-06：SMTP 分类、认证短路、消费者终态。
  - [x] R37 TD4-01：有限重试、过期、防重和降级兼容。
  - [x] R38 TD4-02：单次 SMTP 会话共用 8 秒。
  - [x] R39 TD-P0-02：森空岛安全失败、重试目标和排期原子提交。
  - [x] R40 TD-P0-03：签到写失败进程内隔离与收敛。
- **当时计划**：Wave A 本地验收结束。框架 2.8.1 与发布统一留至 Wave C，未获新授权前不得访问发布副本。
- **边界**：保留原插件启停状态。此前上线授权不延续；不得主动触发真实业务、发信或访问生产。Gate 3-A 仅覆盖本批直接调用链。
- **已提交／已发布**：据此前记录，发布仓库本地 `main` 为 `e6c094a`；当前框架仍为 `2.8.0`，插件 API `1`。本轮仅本地 8 个插件补丁及目录重建，未提交或发布。
- **已生效**：据 2026-12-14 记录，NAS 镜像 `taskdock:2.8.0-20261214-proxy-scheme`，可回退至 `taskdock:2.8.0-20261212`。
- **定位**：`project/app.py`、`project/lan_access.py`、`project/compose.yaml`；仅记录 `TASKDOCK_ALLOWED_HOSTS`、`TASKDOCK_TRUSTED_PROXY`、`TASKDOCK_TRUSTED_PROXY_SCHEME`。
- **已验证**：2026-12-16 全量回归 PASS，492 通过、0 失败、2 项 POSIX 权限测试在 Windows 跳过；应用入口、候选包构建、异构双审和主流程复核完成。见 [验收记录](docs/wave-a.md) 与 [D16–D20](docs/DECISIONS.md)。
- **阻塞**：统一发布与真实环境操作待授权；历史验收不证明当前自然业务结果。

## 数量口径

| 依据 | 范围与结果 |
| --- | --- |
| [2.8.0 发布记录](artifacts/publish-repo/CHANGELOG.md#280--2026-12-12) | 包内维护插件 15 个，其中本次同步更新 11 个。 |
| [12 月 12 日生产验收快照](docs/deploy-2.8.0-20261212.md) | 安装 15 个，启用 14 个，`ai-summarizer` 停用。另有 15 个 SQLite 库通过 `quick_check`。 |
| 2026-12-15 本地目录核对 | [发布目录](artifacts/publish-repo/catalog.json)历史 18 个 ID、114 条版本记录；[源码目录](project/catalog/catalog.json)历史 20 个 ID、189 条版本记录。 |
| 2026-12-16 Wave A | [本地目录](project/catalog/catalog.json) 20 个 ID、197 条版本记录；未核对发布副本。 |
| 2026-12-16 Wave B | [本地目录](project/catalog/catalog.json) 20 个 ID、209 条版本记录；[随附目录](project/bundled-catalog/catalog.json) 仅工作台 1.4.16。 |
| 2026-12-16 Wave C | [本地目录](project/catalog/catalog.json) 20 个 ID、222 条版本记录；[随附目录](project/bundled-catalog/catalog.json) 仅工作台 1.4.17；[发布目录](artifacts/publish-repo/catalog.json) 19 个 ID、126 条版本记录。 |
| 2026-12-16 Wave D | [本地目录](project/catalog/catalog.json) 20 个 ID、223 条版本记录（mail-delivery 1.3.16）；[发布目录](artifacts/publish-repo/catalog.json) 19 个 ID、127 条版本记录；随附目录不变。 |

## 更新规则

按四类事件更新：需求或禁改范围变化；关键取舍或排障结论落定；独立阶段验收完成；临近压缩、切换会话或限额中断前补齐未落盘状态。禁止逐轮追加。保留完整编号与证据链接，维护入口标题须在前 30 行。凭据仅由用户在对应界面输入，文档只记入口和验证状态。
