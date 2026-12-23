# TaskDock 2.1.11 离线升级

这批离线包只更新已安装的工作台 `1.3.3`、AI 签到 `1.4.2`、游戏版本提醒 `1.0.3` 和邮件 `1.3.4`。未安装的插件不补装，不降级更新的版本。可选的私有插件及其资源不进入归档，原卷中的已有副本保留。

## 打包

在项目目录依次重建 AI 桥接文件和插件目录，再运行专用归档入口。`--output` 必须指向尚不存在的文件，避免覆盖已验收归档。

```text
npm --prefix module_build/ai run bundle
python -B scripts/build_catalog.py
python -B scripts/build_offline_2_1_11.py --output ../artifacts/releases/taskdock-upgrade-2.1.11.tar.gz
```

记录输出的 SHA-256，传输后独立核对，再解压到新目录。归档不含数据；若非 root 容器无法读取挂载的发布目录，检查并修正仅该发布目录下的文件和子目录权限（常规文件 `0644`、子目录 `0755`），不要放宽数据卷或验证目录权限。历史 `2.1.10` 脚本只用于对应的历史源码。

## 升级与回退

1. 保留旧 Compose 配置与原镜像，记录原数据卷和版本。避开定时任务和手工安装；停止旧实例后完整复制旧卷到独立新卷，保留权限及 SQLite 辅助文件。原卷保持不变，迁移只写新卷。不要同时启动两套调度，也不要运行 `down -v`。
2. 用解压出的 `Dockerfile.upgrade` 构建新标签，`RUNTIME_IMAGE` 指向已核对的本机旧镜像，禁止拉取和网络访问。镜像依赖检查失败时停止，不绕过。
3. 从新镜像以离线模式运行维护命令，分别把候选卷、归档的 `catalog/` 和独立验证目录挂到下例的路径。`/data` 必须是候选卷，`/catalog` 使用只读挂载，`/backup` 必须与两个目录均独立。`snapshot` 是校验记录，不是原数据备份。

   ```text
   python -B /release/scripts/offline_2_1_11.py snapshot --data /data --catalog /catalog --backup /backup
   python -B /release/scripts/offline_2_1_11.py apply --data /data --catalog /catalog --backup /backup
   python -B /release/scripts/offline_2_1_11.py verify --data /data --catalog /catalog --backup /backup
   ```

   上例另需把解压根目录只读挂到 `/release`；使用具备候选卷合法写权限的容器用户运行。仅在出现 `OFFLINE_UPGRADE_VERIFIED` 且检查通过后启动候选实例。
4. 使用原有端口和认证模式启动新镜像与候选卷。核对 `/health`、未登录保护、原插件及其启用状态，并再运行 `verify`。不要用上线后的回归主动触发真实签到或邮件。
5. 回退时停止候选实例，验证其确实停止后，切回旧镜像、旧 Compose 配置与**原数据卷**。保留候选卷供排查，不把新写入合并回旧卷。回退后核对健康、登录和原插件状态。
