# 米游社验证码

插件 ID `miyoushe-captcha`，版本 `1.1.7`，框架 `>=2.8.1,<3.0.0`，API 1，无硬依赖。插件为[米游社签到](miyoushe-sign.md)注册 `miyoushe.sign-verification.v1` 可选能力。

## 已有功能

- 插件启动时拉起随包识别器源码，进程只监听容器内随机 `127.0.0.1` 端口。每次启动生成独立内部令牌，健康检查和识别请求都必须携带该令牌。插件停止时等待在途识别结束，再终止整个识别器进程组。
- 识别器支持九宫格、图标点选及项目内三组 ONNX 模型，运行时按题型懒加载，空闲模型不常驻内存。
- 页面可设置自动验证开关、15 至 120 秒总超时、2 至 15 秒最短验证耗时、1 至 10 次连续失败熔断和 30 至 3600 秒恢复时间。保存后立即重启识别进程并应用新参数。
- 页面展示最近成功、失败、耗时、健康状态和熔断状态。记录不含 `gt`、`challenge`、`validate`、`seccode`、Cookie 或账号信息。
- 连接失败、处理超时、模型缺失、题型不支持、极验拒绝和内部错误均转换为中文原因。

## 开放接口

插件注册能力 `miyoushe.sign-verification.v1`，并导出 `solve(challenge)`、`health()` 和 `settings()`。

`solve` 接收签到模块提供的字典：

```python
{
    "api": 1,
    "kind": "community" | "game",
    "game": "bbs_cn" | "hk4e_cn" | "hkrpg_cn" | "nap_cn" | "bh3_cn",
    "gt": "挑战编号",
    "challenge": "挑战值",
}
```

成功返回包含 `challenge` 和 `validate` 的字典。如果没有提供 `seccode`，签到模块按 `validate + "|jordan"` 生成游戏签到所需值。自动验证关闭时返回 `None`。识别器不可用、超时、熔断或结果无效时抛出带中文原因的 `SolveError`，由签到记录展示。

插件页面挂载于 `/m/miyoushe-captcha/`。页面接口只接受同源请求，配置和运行状态保存在 `/data/data/miyoushe-captcha/`。

## 运行时与模型

自框架 2.8.5 起，私有仓库恢复分发插件源码 ZIP，包含识别器 Python 源码和 `mousepath.json`。插件 ZIP、仓库和部署包均不含 ONNX 权重。新环境安装前须另备 `module.json` 中 `runtime.assets` 声明的 5 个模型文件，放入本地 `catalog/assets/<sha256>`；缺少资源时无法完成安装。框架按清单校验资源并准备独立 Python venv。

| 模型 | 用途 |
| --- | --- |
| `PP-HGNetV2-B4.onnx` | 九宫格分类 |
| `d-fine-n.onnx` | 常规图标点选 |
| `yolo11n.onnx`、`dinov3-small.onnx`、`atten.onnx` | 组合点选流程 |

模型位于 `/data/environments/miyoushe-captcha/<version-sha16>/assets/`，解释器位于同目录的 `python/bin/python`。资源从 `catalog/assets/<sha256>` 或已配置插件源读取并校验；依赖来自 PyPI。插件安装页面展示阶段、下载进度与脱敏日志，支持提交前取消及失败重试。卸载清理环境和模型，保留账号配置。更新依赖和模型只需发布新版插件，无需重建框架镜像。

从 `1.0.2` 迁移时须先升级框架，再安装 `1.1.7` 以准备新环境。新镜像不再包含 `/opt/taskdock-captcha/`，旧版识别插件不可依赖该路径继续运行；迁移期间签到保留失败及人工处理回退。旧版本的独立环境保留供回退，升级不会修改其中的依赖版本。

## 修改与升级

入口为 `modules_src/miyoushe-captcha/`。识别器源码在 `engine/`，页面和配置在根目录。修改推理接口时保持 `miyoushe-captcha` 与签到插件的单次重试契约，补充成功、超时、模型缺失、上游失败、熔断和停用测试。发布插件时递增 `module.json` 版本，运行 `python scripts/build_catalog.py`。

`test_nine-main` 原目录没有 LICENSE，其 README 声明仅供学习交流并禁止商业用途。模型和第三方代码继续受原作者条款约束。未经相应授权，不公开分发包含模型或第三方源码的镜像。
