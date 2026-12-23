"""Export a source-only TaskDock review folder and companion ZIP."""
import argparse
import hashlib
import json
import re
import runpy
import zipfile
from pathlib import Path
from build_layout_release import ARTIFACTS_DIR, source_path

ROOT = Path(__file__).resolve().parents[1]
ROOT_FILES = {
    ".dockerignore", ".gitignore", "Dockerfile", "Dockerfile.upgrade", "compose.yaml",
    "docs/PLUGIN_DEVELOPMENT.md", "requirements.txt",
    "app.py", "dependency_sources.py", "dock_manager.py", "framework_releases.py",
    "installation_tasks.py", "lan_access.py", "module_runtime.py", "plugin_environment.py",
    "plugin_storage.py", "plugin_web.py", "public_fetch.py", "monitor_rules.py", "task_timeline.py",
    "module_build/ai/package.json", "module_build/ai/package-lock.json", "module_build/ai/tsconfig.json",
    "module_build/ai/build.mjs",
    "static/vendor/LICENSE", "docs/review-development.md",
}
SOURCE_DIRS = (
    "modules_src", "module_build/ai/src",
    "templates", "static", "scripts", "tests", "docs/plugins",
)
SUFFIXES = {".py", ".ts", ".mts", ".cjs", ".mjs", ".js", ".html", ".css", ".json", ".svg", ".md"}
EXCLUDED_PARTS = {
    "node_modules", "dist", "__pycache__", "vendor", "miyoushe-captcha",
    "miyoushe-captcha.md", "bridge.mjs", "test_captcha.py", "test_captcha_engine.py",
    "verify_retry_live.py", "export_review_source.py",
}
IDENTITY = re.compile(
    r"2463741024|zxvnb|LAPTOP-B68IE0P0|Codex_workspace|Qoder_workspace|/vol1/1000|192\.168\.5\.\d{1,3}",
    re.IGNORECASE,
)
SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"
    r"|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|\bAIza[0-9A-Za-z_-]{35}\b|\bxox[baprs]-[A-Za-z0-9-]{10,}"
    r"|\bsk-(?:proj-)?[A-Za-z0-9_-]{24,}|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r"|https?://[^/\s:@]+:[^/\s@]+@",
)
EMAIL = re.compile(r"(?<![#/\w])[\w.+-]+@(?:[A-Za-z0-9-]+\.)+(?:com|cn|net|org|io|edu)\b")
TEST_URLS = re.compile(r"https?://user:(?:secret|pw|private|pass)@example\.com\b")
TEST_EMAILS = {"user@account.minimax.cn", "user@agent.minimax.cn"}
PUBLIC_DOC = """# TaskDock {version} 源码审查包

TaskDock 是面向个人和家庭服务器的 Docker 自托管自动化工作台。常见任务包括社区与游戏签到、
原神兑换码、活动和版本提醒、网页变化监控、RSS 订阅及邮件通知。

Python 框架管理登录、导航、插件安装和启停、依赖、兼容性及更新。自动化工作台负责汇总业务页面、
任务及日志，各业务插件持有自己的账号、排期或业务数据。必需依赖通过清单和 `context.require()` 声明，
可选功能通过 `context.optional()` 调用。插件与框架共享运行进程和权限，安装源属于信任边界。
AI 签到桥接使用 TypeScript，Python 侧管理桥接进程。

- [框架逐版本更新](CHANGELOG.md)
- [开发时间线、验证记录与审查问题](docs/review-development.md)
- [插件版本与依赖](PLUGIN_INVENTORY.md)
- [插件编写规范](docs/PLUGIN_DEVELOPMENT.md)

| 审查范围 | 入口 |
| --- | --- |
| 登录、会话、路由 | `app.py`、`lan_access.py`、`templates/` |
| 生命周期、包校验、更新与依赖 | `module_runtime.py`、`dock_manager.py`、`plugin_environment.py`、`installation_tasks.py` |
| 导航和公共界面 | `static/`、`templates/` |
| 插件业务与接口 | `modules_src/`、[插件规范](docs/PLUGIN_DEVELOPMENT.md)、`docs/plugins/` |
| AI 桥接实现及测试 | `module_build/ai/src/`、`tests/ai/` |
| 迁移与回归 | `scripts/migrate_plugin_data.py`、`scripts/offline_plugin_schedules.py`、`tests/` |

此包供静态代码审查。包含源码、配置模板、依赖锁文件、合成测试和开发说明。
排除生产配置、凭据、运行数据、私有验证码实现及模型、构建产物、安装包和 Git 历史。
私有仓库标识及局域网测试地址使用占位符。依赖生成模块包、第三方压缩前端库、
AI 桥接 bundle 或私有插件的集成测试需要完整开发环境。
"""
PLANNING_BRIEF = "docs/review/taskdock_gemini_upgrade_planning_brief.md"
PLANNING_INDEX = """## 包内资料

开发工作区的源码目录 `project/` 在这里对应压缩包的根目录。基线表中的验收结果为本地记录摘要。

| 用途 | 入口 |
| --- | --- |
| 包结构及审查范围 | [源码导览](README.md) |
| 版本变更及插件清单 | [框架更新记录](CHANGELOG.md) · [插件版本与依赖](PLUGIN_INVENTORY.md) |
| 生命周期、更新与停机 | [运行时](module_runtime.py) · [更新管理](dock_manager.py) |
| 数据归属、迁移与回退 | [数据库与迁移](plugin_storage.py) · [插件数据迁移](scripts/migrate_plugin_data.py) · [离线插件升级](scripts/upgrade_installed.py) · [加密卷备份](scripts/backup_volume.py) |
| 调度可靠性 | [兑换排期](modules_src/genshin-redeem/schedule.py) · [签到排期](modules_src/miyoushe-sign/schedule.py) · [AI 调度器](module_build/ai/src/scheduler.ts) |
| 可复查的验收定义 | [冷卷演练](tests/check_offline_2_2_0.py) · [自治调度回归](tests/test_schedule_handoff.py) · [时区迁移回归](tests/test_schedule_jitter.py) · [Edge 回归](tests/ui/ui_smoke.cjs) |
"""


def selection():
    paths = set(ROOT_FILES)
    for directory in SOURCE_DIRS:
        base = source_path(directory)
        for parent, folders, files in base.walk():
            folders[:] = [name for name in folders if name not in EXCLUDED_PARTS and name != "output"]
            for filename in files:
                source = parent / filename
                name = Path(directory) / source.relative_to(base)
                if source.suffix not in SUFFIXES or filename in EXCLUDED_PARTS:
                    continue
                if filename.startswith(("deploy_", "nas_", "test_captcha")):
                    continue
                paths.add(name.as_posix())
    return sorted(paths)


def sanitized(name):
    source = source_path(name)
    if source.resolve() != source:
        raise ValueError(f"Linked source is not allowed: {name}")
    text = source.read_text(encoding="utf-8-sig")
    text = re.sub(r"(?i)2463741024|zxvnb", "example-owner", text)
    text = re.sub(r"\b192\.168\.5\.(\d{1,3})\b", r"192.0.2.\1", text)
    test = name.startswith(("tests/", "module_build/ai/tests/"))
    screened = TEST_URLS.sub("", text) if test else text
    if IDENTITY.search(text) or SECRET.search(screened):
        raise ValueError(f"Inspect sensitive-looking text before export: {name}")
    allowed_addresses = TEST_EMAILS if test else set()
    if name == "modules_src/automation-workspace/templates/index.html":
        allowed_addresses = {"admin@example.com", "alerts@example.com"}
    if set(EMAIL.findall(screened)) - allowed_addresses:
        raise ValueError(f"Inspect email address before export: {name}")
    return text


def export(output, *, upgrade_planning=False):
    album = output.parent / (output.name + ".zip")
    reviews = ARTIFACTS_DIR / "reviews"
    if output.exists() or album.exists() or output == ROOT or not (
            output.is_relative_to(ROOT) or output.parent == reviews):
        raise ValueError("Choose a new folder inside the project or under artifacts/reviews")
    documents = {name: sanitized(name) for name in selection()}
    version = re.search(r'^FRAMEWORK_VERSION = "([^"]+)"$', documents["module_runtime.py"], re.M)[1]
    releases = runpy.run_path(str(ROOT / "framework_releases.py"))["FRAMEWORK_RELEASES"]
    if releases[0]["version"] != version:
        raise ValueError("Framework version and release history differ")
    changelog = ["# 框架更新记录", ""]
    for release in releases:
        changelog.extend((f"## {release['version']}", "", *(f"- {line}" for line in release["changes"]), ""))
    inventory = [
        "# 插件版本与依赖", "",
        "版本从这份源码快照的清单读取。兼容旧版的历史插件也列在表中。", "",
        "| 插件 | ID | 源码版本 | 框架最低版本 | 必需插件 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for name, text in documents.items():
        if name.startswith("modules_src/") and name.endswith("/module.json"):
            module = json.loads(text)
            requires = ", ".join(f"`{item}`" for item in module.get("requires", []))
            minimum = module.get("framework", {}).get("min", "")
            inventory.append(f"| {module['title']} | `{module['id']}` | {module['version']} | {minimum} | {requires} |")
    documents.update({
        "README.md": PUBLIC_DOC.format(version=version),
        "CHANGELOG.md": "\n".join(changelog),
        "PLUGIN_INVENTORY.md": "\n".join(inventory) + "\n",
    })
    if upgrade_planning:
        brief = sanitized(PLANNING_BRIEF)
        heading, separator, _ = brief.partition("\n## 资料索引\n")
        if not separator or f"框架 `{version}`" not in heading:
            raise ValueError("Upgrade planning brief structure or framework version differs")
        documents["UPGRADE_PLANNING_BRIEF.md"] = heading.rstrip() + "\n\n" + PLANNING_INDEX
        title, rest = documents["README.md"].split("\n\n", 1)
        documents["README.md"] = (
            f"{title}\n\n请先阅读 [升级规划任务书](UPGRADE_PLANNING_BRIEF.md)。\n\n{rest}"
        )
    entries = {name: text.encode("utf-8") for name, text in documents.items()}
    output.mkdir(parents=True)
    for name, payload in entries.items():
        destination = output / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(payload)
    with zipfile.ZipFile(album, "x", compression=zipfile.ZIP_DEFLATED) as bundle:
        for name in sorted(entries):
            bundle.write(output / name, f"{output.name}/{name}")
    with zipfile.ZipFile(album) as bundle:
        expected = {f"{output.name}/{name}": payload for name, payload in entries.items()}
        if (set(bundle.namelist()) != set(expected) or bundle.testzip() is not None
                or any(bundle.read(name) != payload for name, payload in expected.items())):
            raise ValueError("Review ZIP did not round-trip")
    with album.open("rb") as artifact:
        print(f"{len(entries)} files, {album.stat().st_size} bytes, SHA-256 {hashlib.file_digest(artifact, 'sha256').hexdigest()}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--upgrade-planning", action="store_true",
                        help="Include the matching Gemini upgrade planning brief")
    args = parser.parse_args()
    export(args.output.resolve(), upgrade_planning=args.upgrade_planning)
