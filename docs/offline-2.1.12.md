# TaskDock 2.1.12 离线升级

此归档只更新已安装的工作台 `1.3.4`、AI 签到 `1.4.3` 和网页监控 `1.1.3`。未安装的插件不补装，更新的版本不降级；不包含私有验证码模块、模型和运行数据。

```text
npm --prefix module_build/ai run bundle
python -B scripts/build_catalog.py
python -B scripts/build_offline_2_1_12.py --output ../artifacts/releases/taskdock-upgrade-2.1.12.tar.gz
```

核对归档 SHA-256 后，按 [2.1.11 离线流程](offline-2.1.11.md#升级与回退)的同样顺序执行：保留原镜像与配置，停机后复制原卷，在独立候选卷上执行 `scripts/offline_2_1_12.py snapshot/apply/verify`，再以新镜像启动。`--data`、`--catalog` 和 `--backup` 必须是容器内三个独立目录；`/catalog` 从归档只读挂载；`/release` 为只读发布目录。启动后再执行 `verify`，并在客户端确认健康检查和未登录保护。

回退使用原镜像、原 Compose 和未被修改的原卷，不把候选卷的业务写入合并回旧卷，不使用 `down -v`。
