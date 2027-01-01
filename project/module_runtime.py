import base64
import copy
import hashlib
import importlib.util
import importlib.abc
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import zipfile
import zlib
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from urllib.parse import urljoin, urlsplit

import httpx
from plugin_environment import ASSET_NAME, EnvironmentError, EnvironmentManager, validate_runtime
from installation_tasks import InstallationTasks
from plugin_storage import (checked_file, connect_database, prepare_database, private_cipher, private_file,
                            safe_files, safe_path, write_private)

API = 1
FRAMEWORK_VERSION = "2.8.10"
RETIRED_MODULES = frozenset({"code-discovery", "code-redemption"})
MINIMUM_START_VERSIONS = {"automation-workspace": "1.4.9"}
REPOSITORY = "2463741024/taskdock-modules"
NAME = re.compile(r"[a-z][a-z0-9-]{1,39}")
ICON = re.compile(r"[a-z0-9-]{1,40}")
NAV_RANK_MIN = -10_000
NAV_RANK_MAX = 100_000
VERSION = re.compile(r"(0|[1-9][0-9]{0,5})(\.(0|[1-9][0-9]{0,5})){2}")
HASH = re.compile(r"[a-f0-9]{64}")
DEVICE = re.compile(r"(?:CON|NUL|AUX|PRN|COM[1-9]|LPT[1-9])(?:\..*)?", re.I)
MAX_ARCHIVE = 700_000
MAX_UNPACKED = 8_000_000
MAX_MANIFEST = 65_536
MAX_CATALOG_BYTES = 4_000_000
MAX_CATALOG_ROWS = 5000
LOG = logging.getLogger(__name__)


class ModuleError(ValueError):
    pass


class GitHubFileNotFound(ModuleError):
    pass


_SAFE_ERROR_TYPE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")


def _safe_error_type(exc):
    try:
        name = type(exc).__name__
    except Exception:
        return "Exception"
    return name if isinstance(name, str) and _SAFE_ERROR_TYPE.fullmatch(name) else "Exception"


def _scheduler_utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _new_scheduler_health():
    return {
        "scheduler_state": "idle",
        "last_outcome": None,
        "consecutive_errors": 0,
        "last_tick_at": None,
        "last_completed_at": None,
        "last_success_at": None,
        "running_since": None,
        "last_error_at": None,
        "last_error_type": None,
        "last_duration_ms": None,
    }


def package_entries(archive):
    entries = archive.infolist()
    if len(entries) > 200 or sum(part.file_size for part in entries) > MAX_UNPACKED:
        raise ModuleError("模块解包后超过大小限制")
    for part in entries:
        if part.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise ModuleError("插件 ZIP 仅支持 Stored 和 Deflate 压缩格式")
        if part.compress_type == zipfile.ZIP_STORED and part.compress_size != part.file_size:
            raise ModuleError("插件 ZIP 条目大小不一致")
    return entries


def read_package_entry(archive, part, write, limit):
    if part.file_size > limit:
        raise ModuleError("模块解包后超过大小限制")
    size = 0
    with archive.open(part) as source:
        while chunk := source.read(min(65536, limit - size + 1)):
            size += len(chunk)
            if size > limit:
                raise ModuleError("模块解包后超过大小限制")
            write(chunk)
    if size != part.file_size:
        raise ModuleError("插件 ZIP 条目大小不一致")
    return size


def package_manifest(archive):
    part = archive.getinfo("module.json")
    if part.file_size > MAX_MANIFEST:
        raise ModuleError("插件清单超过大小限制")
    output = io.BytesIO()
    read_package_entry(archive, part, output.write, MAX_MANIFEST)
    return json.loads(output.getvalue())


class VerifiedPackage(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Keep relative imports, including lazy ones, on the same verified source snapshot."""

    def __init__(self, namespace, directory, sources):
        self.namespace = namespace
        self.directory = directory
        self.sources = sources

    def find_spec(self, fullname, path=None, target=None):
        if fullname == self.namespace:
            files = ["__init__.py"]
        elif fullname.startswith(self.namespace + "."):
            base = fullname[len(self.namespace) + 1:].replace(".", "/")
            files = [base + "/__init__.py", base + ".py"]
        else:
            return None
        for file in files:
            if file in self.sources:
                package = file == "__init__.py" or file.endswith("/__init__.py")
                return importlib.util.spec_from_file_location(
                    fullname, self.directory / file, loader=self,
                    submodule_search_locations=[] if package else None)
        raise ModuleNotFoundError(fullname, name=fullname)

    def exec_module(self, module):
        source = self.sources[Path(module.__file__).relative_to(self.directory).as_posix()]
        exec(compile(source, module.__file__, "exec", dont_inherit=True), module.__dict__)


@dataclass
class Addon:
    exports: dict = field(default_factory=dict)
    wsgi: object = None
    stop: object = None
    capabilities: dict = field(default_factory=dict)
    quiesce: object = None
    update_guard: object = None
    update_guard_targets: tuple = ()
    start: object = None
    tracked_operations: tuple | None = None


class UpdateReservation:
    """Reserve a plugin for update while its tasks and settings writes are idle."""
    def __init__(self, reason, *, exclusive=False):
        self.reason = reason
        self.exclusive = exclusive
        self.lock = threading.Lock()
        self.operations = 0
        self.reserved = False

    def wrap(self, operation):
        def invoke(*args, **kwargs):
            with self.lock:
                if self.reserved or (self.exclusive and self.operations):
                    raise ModuleError("插件任务正在运行或检查更新，请稍后再试")
                self.operations += 1
            try:
                return operation(*args, **kwargs)
            finally:
                with self.lock:
                    self.operations -= 1
        return invoke

    @contextmanager
    def guard(self, minutes):
        with self.lock:
            reserved = not self.operations and not self.reserved
            if reserved:
                self.reserved = True
        if not reserved:
            yield "插件仍有业务调用或更新检查正在执行"
            return
        try:
            yield self.reason(minutes)
        finally:
            with self.lock:
                self.reserved = False


def attach_scheduler(context, addon, name, run, interval):
    """Run only while this instance owns the installed plugin's scheduler."""
    logger = logging.getLogger("taskdock.schedule." + name)
    stopping = threading.Event()
    ready = threading.Event()
    health = None
    observe = None

    def loop():
        ready.wait()
        try:
            while not stopping.wait(interval):
                if context.hub.running_addon(name) is not addon:
                    continue
                if observe is not None:
                    observe(name, health, "running")
                started = time.monotonic()
                outcome = "ok"
                error_type = None
                try:
                    run()
                except ModuleError as exc:
                    outcome = "deferred"
                    error_type = _safe_error_type(exc)
                except Exception as exc:
                    outcome = "error"
                    error_type = _safe_error_type(exc)
                else:
                    outcome = "ok"
                duration_ms = max(0, int((time.monotonic() - started) * 1000))
                if observe is not None:
                    observe(name, health, outcome, duration_ms=duration_ms, error_type=error_type)
                if outcome == "deferred":
                    logger.info("定时任务延期（%s）", error_type)
                elif outcome == "error":
                    logger.warning("定时任务失败（%s）", error_type)
        finally:
            if observe is not None:
                observe(name, health, "stopped")

    worker = threading.Thread(target=loop, name="taskdock-schedule-" + name, daemon=True)
    previous_stop = addon.stop
    previous_quiesce = addon.quiesce
    quiesced = False

    def start():
        nonlocal health, observe
        hub = getattr(context, "hub", None)
        register = getattr(hub, "_scheduler_register", None)
        update = getattr(hub, "_scheduler_observe", None)
        worker.start()
        try:
            if callable(register) and callable(update):
                health = register(name, addon)
                if health is not None:
                    observe = update
        except BaseException:
            stopping.set()
            raise
        finally:
            ready.set()

    def quiesce():
        nonlocal quiesced
        stopping.set()
        if not quiesced:
            if previous_quiesce:
                previous_quiesce()
            quiesced = True

    def stop():
        quiesce()
        if worker.ident is not None:
            worker.join(10)
            if worker.is_alive():
                raise ModuleError("插件定时任务尚未结束，请稍后重试停止")
        if previous_stop:
            previous_stop()

    addon.capabilities[f"schedule.autonomous.{name}.v1"] = True
    addon.exports["schedule_autonomous_v1"] = True
    addon.quiesce = quiesce
    addon.stop = stop
    addon.start = start
    return addon


@dataclass(frozen=True)
class Context:
    data: Path
    directory: Path
    hub: object
    dependencies: tuple
    environment: object = None

    @property
    def runtime_python(self):
        return EnvironmentManager.python(self.environment) if self.environment else None

    @property
    def runtime_assets(self):
        return self.environment / "assets" if self.environment else None

    @property
    def runtime_node(self):
        return self.environment / "node" if self.environment else None

    def require(self, name):
        if name not in self.dependencies:
            raise ModuleError("模块未声明此依赖")
        addon = self.hub.running_addon(name)
        if addon is None:
            raise ModuleError(f"依赖 {name} 未运行")
        return addon.exports

    def optional(self, capability):
        with self.hub.lock:
            starting = getattr(self.hub, "starting", {})
            matches = [addon.capabilities[capability] for name, addon in self.hub.active.items()
                       if name not in starting and name not in self.hub.stopping
                       and capability in addon.capabilities]
        if len(matches) > 1:
            raise ModuleError(f"能力 {capability} 存在多个提供者，请保留一个")
        return matches[0] if matches else None

    def optional_all(self, prefix):
        """Discover distinct capabilities in a namespace; calls retain lifecycle guards."""
        with self.hub.lock:
            starting = getattr(self.hub, "starting", {})
            return {key: value for name, addon in self.hub.active.items()
                    if name not in starting and name not in self.hub.stopping
                    for key, value in addon.capabilities.items() if key.startswith(prefix)}


def normalize_display_meta(value):
    if not isinstance(value, dict):
        return {}
    display = {}
    icon = value.get("icon")
    if isinstance(icon, str) and ICON.fullmatch(icon):
        display["icon"] = icon
    rank = value.get("nav_rank")
    if type(rank) is int and NAV_RANK_MIN <= rank <= NAV_RANK_MAX:
        display["nav_rank"] = rank
    return display


def version_tuple(value):
    return tuple(map(int, value.split(".")))


def manifest(value):
    if not isinstance(value, dict):
        raise ModuleError("模块清单格式错误")
    key, version, title, requires = (value.get(k) for k in ("id", "version", "title", "requires"))
    if (not isinstance(key, str) or not NAME.fullmatch(key) or not isinstance(version, str)
            or not VERSION.fullmatch(version) or type(value.get("api")) is not int or value["api"] != API
            or not isinstance(title, str) or not 1 <= len(title) <= 80 or not isinstance(requires, list)
            or any(not isinstance(dep, str) or not NAME.fullmatch(dep) or dep == key for dep in requires)
            or len(requires) != len(set(requires))):
        raise ModuleError("模块清单无效或 API 版本不兼容")
    constraints = value.get("requires_versions", {})
    if not isinstance(constraints, dict):
        raise ModuleError("模块依赖版本范围无效")
    for dep, bounds in constraints.items():
        if (dep not in requires or not isinstance(bounds, dict) or not bounds
                or any(bound not in ("min", "max") or not isinstance(ver, str) or not VERSION.fullmatch(ver)
                       for bound, ver in bounds.items())
                or ("min" in bounds and "max" in bounds
                    and version_tuple(bounds["min"]) >= version_tuple(bounds["max"]))):
            raise ModuleError("模块依赖版本范围无效")
    validated = dict(id=key, title=title, version=version, api=API, requires=requires)
    if constraints:
        validated["requires_versions"] = constraints
    framework = value.get("framework", {})
    if (not isinstance(framework, dict) or any(key not in ("min", "max") or not isinstance(ver, str)
            or not VERSION.fullmatch(ver) for key, ver in framework.items())
            or ("min" in framework and "max" in framework
                and version_tuple(framework["min"]) >= version_tuple(framework["max"]))):
        raise ModuleError("框架版本范围无效")
    if framework:
        validated["framework"] = framework
    if "schedule" in value:
        schedule = value["schedule"]
        if (schedule not in ("autonomous-v1", "coordinator-v1")
                or (schedule == "coordinator-v1") != (key == "automation-workspace")):
            raise ModuleError("插件调度协议声明无效")
        validated["schedule"] = schedule
    conflicts = value.get("conflicts", [])
    if (not isinstance(conflicts, list) or any(not isinstance(dep, str) or not NAME.fullmatch(dep)
                                              or dep == key for dep in conflicts)):
        raise ModuleError("插件冲突声明无效")
    if conflicts:
        validated["conflicts"] = sorted(set(conflicts))
    if "navigation" in value:
        navigation = value["navigation"]
        if (not isinstance(navigation, dict)
                or set(navigation) != {"group", "group_title"}
                or not isinstance(navigation["group"], str)
                or not NAME.fullmatch(navigation["group"])
                or not isinstance(navigation["group_title"], str)
                or not 1 <= len(navigation["group_title"].strip()) <= 30
                or any(ord(char) < 32 or ord(char) == 127 for char in navigation["group_title"])):
            raise ModuleError("插件导航分组声明无效")
        validated["navigation"] = {
            "group": navigation["group"], "group_title": navigation["group_title"].strip()}
    validated.update(normalize_display_meta(value))
    if "runtime" in value:
        try:
            runtime = validate_runtime(value["runtime"])
        except EnvironmentError as exc:
            raise ModuleError(str(exc)) from exc
        if runtime:
            validated["runtime"] = runtime
    return validated


def check_framework(meta):
    manifest(meta)
    if meta["id"] in RETIRED_MODULES or meta.get("retired"):
        raise ModuleError("该插件已退役，请安装当前维护的插件")
    if (meta["id"] == "ai-checkin" and version_tuple(meta["version"]) < (1, 5, 0)
            and shutil.which("node") is None):
        raise ModuleError("当前环境没有 Node，请安装 Python 版 AI 签到（1.5.0 或更高版本）")
    if meta.get("runtime", {}).get("node") and shutil.which("npm") is None:
        raise ModuleError("当前环境没有 npm，无法安装声明 Node 依赖的插件")
    version = version_tuple(FRAMEWORK_VERSION)
    bounds = meta.get("framework", {})
    if (("min" in bounds and version < version_tuple(bounds["min"])) or
            ("max" in bounds and version >= version_tuple(bounds["max"]))):
        raise ModuleError("插件不适配当前框架，请升级插件或回退框架")


def check_dependency_versions(meta, modules):
    for dep, bounds in meta.get("requires_versions", {}).items():
        installed = modules[dep]["version"]
        version = version_tuple(installed)
        if (("min" in bounds and version < version_tuple(bounds["min"]))
                or ("max" in bounds and version >= version_tuple(bounds["max"]))):
            required = "，".join(f"{label} {bounds[key]}" for key, label in (("min", "≥"), ("max", "<"))
                                 if key in bounds)
            raise ModuleError(f"{meta['title']} 需要 {dep} {required}，当前版本为 {installed}")


def check_dependency_graph(modules, names):
    state = {}
    for name in names:
        pending = [(name, False)]
        while pending:
            key, done = pending.pop()
            if done:
                state[key] = 2
                continue
            if state.get(key) == 2:
                continue
            if state.get(key) == 1:
                raise ModuleError("模块存在循环依赖")
            if key not in modules:
                raise ModuleError("请先安装依赖 " + key)
            meta = modules[key]
            if any(dep not in modules for dep in meta["requires"]):
                raise ModuleError("请先安装依赖 " + "、".join(dep for dep in meta["requires"] if dep not in modules))
            check_dependency_versions(meta, modules)
            state[key] = 1
            pending.append((key, True))
            pending.extend((dep, False) for dep in meta["requires"])


def package_path(value):
    key, version = value.get("id"), value.get("version")
    if (not isinstance(key, str) or not NAME.fullmatch(key)
            or not isinstance(version, str) or not VERSION.fullmatch(version)):
        raise ModuleError("模块包路径参数无效")
    return f"packages/{key}/{version}.zip"


def legacy_package_path(value):
    package_path(value)
    return f"packages/{value['id']}-{value['version']}.zip"


def local_package(root, value):
    path = safe_path(root, Path(root) / package_path(value))
    if not path.exists():
        return safe_path(root, Path(root) / legacy_package_path(value))
    return path


def read_limited(path, limit):
    with checked_file(path) as fd, open(fd, "rb", closefd=False) as source:
        raw = source.read(limit + 1)
    if len(raw) > limit:
        raise ModuleError("本地模块文件超过大小限制")
    return raw


def decode_catalog(raw):
    try:
        if len(raw.encode("utf-8") if isinstance(raw, str) else raw) > MAX_CATALOG_BYTES:
            raise ValueError
        rows = json.loads(raw)["modules"]
        if not isinstance(rows, list) or len(rows) > MAX_CATALOG_ROWS:
            raise ValueError
        entries = {}
        for row in rows:
            meta = manifest(row)
            digest = row.get("sha256", "")
            if not isinstance(digest, str) or not HASH.fullmatch(digest):
                raise ValueError
            key = (meta["id"], meta["version"])
            if key in entries:
                raise ValueError
            entry = {**meta, "sha256": digest}
            description = row.get("description")
            if isinstance(description, str) and 0 < len(description.strip()) <= 240:
                entry["description"] = description.strip()
            if row.get("retired") is True:
                entry["retired"] = True
            entries[key] = entry
        return entries
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise ModuleError("模块仓库目录格式错误") from exc


_ASSET_REDIRECT_HOSTS = frozenset({"api.github.com", "github.com"})
_ASSET_LOG_STATE = threading.local()
_ASSET_LOG_FILTER_LOCK = threading.Lock()
_ASSET_LOG_FILTER_INSTALLED = False


class _AssetLogFilter(logging.Filter):
    def filter(self, record):
        return not getattr(_ASSET_LOG_STATE, "depth", 0)


def _install_asset_log_filter():
    global _ASSET_LOG_FILTER_INSTALLED
    if _ASSET_LOG_FILTER_INSTALLED:
        return
    with _ASSET_LOG_FILTER_LOCK:
        if not _ASSET_LOG_FILTER_INSTALLED:
            log_filter = _AssetLogFilter()
            for name in ("httpx", "httpcore.http11", "httpcore.http2"):
                logging.getLogger(name).addFilter(log_filter)
            _ASSET_LOG_FILTER_INSTALLED = True


def _asset_redirect(base, location):
    if not location or re.search(r"[\s\x00-\x1f\x7f\\]", location) or location.startswith("//"):
        raise EnvironmentError("插件资源重定向地址无效")
    parts = urlsplit(location)
    if parts.scheme and (parts.scheme != "https" or not parts.netloc):
        raise EnvironmentError("插件资源重定向地址无效")
    url = urljoin(str(base), location)
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if (parsed.scheme != "https" or not host or parsed.username is not None
            or parsed.port not in (None, 443) or parsed.netloc.endswith(":")
            or not re.fullmatch(r"[a-z0-9.-]+", host)
            or any(not label or label.startswith("-") or label.endswith("-") or len(label) > 63
                   for label in host.split("."))
            or not (host in _ASSET_REDIRECT_HOSTS or host.endswith(".githubusercontent.com"))):
        raise EnvironmentError("插件资源重定向地址无效")
    return url


@contextmanager
def _asset_client(transport):
    # HTTPX logs full URLs at INFO; HTTP Core can log signed response headers at DEBUG.
    _install_asset_log_filter()
    _ASSET_LOG_STATE.depth = getattr(_ASSET_LOG_STATE, "depth", 0) + 1
    try:
        with httpx.Client(timeout=httpx.Timeout(300.0, connect=20.0), transport=transport,
                          trust_env=False, follow_redirects=False) as client:
            yield client
    finally:
        _ASSET_LOG_STATE.depth -= 1


class Hub:
    def __init__(self, data, catalog, *, transport=None):
        self.root = safe_path(data, data)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.catalog_root = safe_path(catalog, catalog)
        self.lock = threading.RLock()
        self.operations = threading.RLock()
        self._asset_inflight_lock = threading.Lock()
        self._asset_inflight = {}
        self._scheduler_health_lock = threading.Lock()
        self._scheduler_instances = {}
        self._scheduler_revision = 0
        self.preparing = {}
        self.idle = threading.Condition(self.lock)
        self.active = {}
        self.starting = {}
        self.stopping = set()
        self.recovery_required = set()
        self.requests = {}
        self.calls = {}
        self._latest_call = {}
        self.namespaces = {}
        self.errors = {}
        self.transport = transport
        self.local = {}
        self.remote = {}
        self.catalog_errors = {}
        self.manager = None
        self.installations = InstallationTasks()
        self.environments = EnvironmentManager(self.root, self.fetch_asset, self.installations,
                                              lambda: self.manager.dependency_settings() if self.manager else None)
        self.bundled_root = Path(__file__).parent / "bundled-catalog"
        self.bundled = {}
        try:
            self.bundled = decode_catalog(read_limited(self.bundled_root / "catalog.json", MAX_CATALOG_BYTES))
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            self.catalog_errors["bundled"] = "随附插件目录无法读取或格式错误"
        self.cipher = private_cipher(self.root / "catalog.key")
        self.database = self.root / "modules.sqlite3"
        prepare_database(self.database)
        with closing(self.db()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS module_last_run (
                id TEXT PRIMARY KEY, at REAL NOT NULL, status TEXT NOT NULL, operation TEXT NOT NULL)
                """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS modules (
                  id TEXT PRIMARY KEY, manifest TEXT NOT NULL, digest TEXT NOT NULL,
                  running INTEGER NOT NULL DEFAULT 0)
                """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS cached_versions (
                  id TEXT NOT NULL, version TEXT NOT NULL, digest TEXT NOT NULL, manifest TEXT NOT NULL,
                  PRIMARY KEY (id, version, digest)
                )""")
            for key, meta, digest in db.execute("SELECT id, manifest, digest FROM modules").fetchall():
                db.execute("INSERT OR IGNORE INTO cached_versions VALUES (?, ?, ?, ?)",
                           (key, json.loads(meta)["version"], digest, meta))
        self.refresh_local()

    def db(self):
        return connect_database(self.database)

    def installed(self):
        with closing(self.db()) as db:
            return {key: dict(json.loads(meta), sha256=digest, running=bool(running))
                    for key, meta, digest, running in db.execute("SELECT * FROM modules")}

    def catalog(self):
        with self.lock:
            sources = [("bundled", self.bundled), ("local", self.local), ("github", self.remote)]
            if self.manager:
                sources.extend(self.manager.remote.items())
            rows = [dict(meta, source=source) for source, entries in sources for meta in entries.values()]
        return rows + self.cached_versions()

    def cached_versions(self):
        with closing(self.db()) as db:
            rows = db.execute("SELECT digest, manifest FROM cached_versions ORDER BY id, version, digest").fetchall()
        entries = [dict(json.loads(meta), sha256=digest, source="cache") for digest, meta in rows]
        available = []
        for entry in entries:
            try:
                if safe_path(self.root, self.location(entry) / "__init__.py").is_file():
                    available.append(entry)
            except (OSError, ValueError):
                continue
        return available

    def refresh_local(self):
        try:
            raw = read_limited(self.catalog_root / "catalog.json", MAX_CATALOG_BYTES)
            fresh = decode_catalog(raw)
        except FileNotFoundError:
            fresh = {}
        except (OSError, ValueError):
            with self.lock:
                self.catalog_errors["local"] = "本地插件目录无法读取或格式错误，可修复后刷新本地目录"
            return
        with self.lock:
            self.local = fresh
            self.catalog_errors.pop("local", None)

    @property
    def token_file(self):
        try:
            path = safe_path(self.root, self.root / "catalog.token")
            if path.exists() and not path.is_file():
                raise ValueError
            return path
        except (OSError, ValueError) as exc:
            raise ModuleError("插件源凭据路径无效") from exc

    def save_token(self, value):
        # The credential goes only to the fixed GitHub API host.
        if value and (len(value) > 512 or not re.fullmatch(r"[A-Za-z0-9_]+", value)):
            raise ModuleError("GitHub 凭据格式无效")
        write_private(self.token_file, self.cipher.encrypt(value.encode()), replace=True)
        with self.lock:
            self.remote = {}
            self.catalog_errors.pop("github", None)

    def _github_source(self, source):
        repository, branch, token = REPOSITORY, "main", None
        if self.manager:
            configured = self.manager.source(source, private=True)
            if not configured["enabled"]:
                raise ModuleError("插件源已停用，请启用来源或选择本机缓存")
            repository, branch = configured["repository"], configured["branch"]
            token = configured.get("token")
        if source == "github" and not token and self.token_file.exists():
            with private_file(self.token_file) as fd, open(fd, "rb", closefd=False) as stream:
                token = self.cipher.decrypt(stream.read(2048)).decode()
        return repository, branch, token

    def github_request(self, path, source):
        repository, branch, token = self._github_source(source)
        headers = {"Accept": "application/vnd.github.raw+json", "Cache-Control": "no-cache"}
        if token:
            headers["Authorization"] = "Bearer " + token
        url = f"https://api.github.com/repos/{repository}/contents/{path}"
        return url, headers, {"ref": branch}

    def github_file(self, path, source="github"):
        url, headers, params = self.github_request(path, source)
        limit = MAX_CATALOG_BYTES if path == "catalog.json" else MAX_ARCHIVE
        try:
            with httpx.Client(timeout=15, transport=self.transport, trust_env=False) as client:
                with client.stream("GET", url, headers=headers, params=params) as reply:
                    if reply.status_code != 200:
                        error = GitHubFileNotFound if reply.status_code == 404 else ModuleError
                        raise error(f"GitHub 仓库读取失败（HTTP {reply.status_code}），请核对仓库读取权限")
                    content = bytearray()
                    for chunk in reply.iter_bytes():
                        content.extend(chunk)
                        if len(content) > limit:
                            raise ModuleError("GitHub 文件超过大小限制")
                    return bytes(content)
        except httpx.RequestError as exc:
            raise ModuleError("无法连接 GitHub，已安装模块可继续使用") from exc

    def read_remote_catalog(self, source):
        try:
            return decode_catalog(self.github_file("catalog.json", source))
        except ModuleError:
            raise
        except Exception as exc:
            raise ModuleError("GitHub 目录读取失败，请检查网络及来源凭据") from exc

    def refresh_remote(self):
        try:
            source = self.manager.source("github") if self.manager else None
            fresh = self.read_remote_catalog("github")
            if self.manager:
                with self.operations:
                    if self.manager.source("github") != source:
                        raise ModuleError("插件源已变化，请重新刷新")
                    self.manager.record_source_success("github", fresh)
            else:
                with self.lock:
                    self.catalog_errors.pop("github", None)
                    self.remote = fresh
        except ModuleError as exc:
            with self.lock:
                self.catalog_errors["github"] = str(exc)
            raise
        if self.manager:
            self.manager.migrate_origins()

    def location(self, meta):
        package_path(meta)
        if not HASH.fullmatch(meta.get("sha256") or ""):
            raise ModuleError("模块包摘要无效")
        return self.root / "packages" / meta["id"] / f"{meta['version']}-{meta['sha256'][:16]}"

    def fetch_asset(self, item, target, source):
        if not isinstance(item.get("sha256"), str) or not HASH.fullmatch(item["sha256"]):
            raise EnvironmentError("插件资源摘要无效")
        try:
            target = safe_path(self.environments.root, target)
            key = os.path.normcase(str(target))
            with self._asset_inflight_lock:
                flight = self._asset_inflight.get(key)
                is_owner = flight is None
                if is_owner:
                    flight = {"event": threading.Event(), "error": None, "waiters": 1}
                    self._asset_inflight[key] = flight
                else:
                    flight["waiters"] += 1
            try:
                if is_owner:
                    try:
                        self._prepare_asset(item, target, source)
                    except BaseException as exc:
                        flight["error"] = exc
                        raise
                    finally:
                        flight["event"].set()
                else:
                    while not flight["event"].wait(0.25):
                        self.installations.check_cancelled()
                    if flight["error"] is not None:
                        raise flight["error"]
            finally:
                with self._asset_inflight_lock:
                    flight["waiters"] -= 1
                    if flight["waiters"] == 0 and self._asset_inflight.get(key) is flight:
                        del self._asset_inflight[key]
        except EnvironmentError:
            raise
        except Exception:
            raise EnvironmentError("插件资源不可读，请检查插件源与网络后重试") from None

    def _prepare_asset(self, item, target, source):
        root = self.environments.root
        if safe_path(root, target).exists():
            with checked_file(target) as fd, open(fd, "rb", closefd=False) as stream:
                if os.fstat(fd).st_size == item["size"]:
                    digest = hashlib.sha256()
                    while chunk := stream.read(1024 * 1024):
                        self.installations.check_cancelled()
                        digest.update(chunk)
                    if digest.hexdigest() == item["sha256"]:
                        return

        tmp = None
        try:
            digest = hashlib.sha256()
            size = 0
            with self._asset_chunks(item, source) as chunks:
                with tempfile.NamedTemporaryFile(dir=safe_path(root, target).parent, prefix=".asset-",
                                                 suffix=".tmp", delete=False) as output:
                    tmp = Path(output.name)
                    for chunk in chunks:
                        self.installations.check_cancelled()
                        size += len(chunk)
                        if size > item["size"]:
                            raise EnvironmentError("插件资源超过声明大小")
                        digest.update(chunk)
                        output.write(chunk)
                        self.installations.report(item.get("module", ""), "", completed=size, total=item["size"])
                    output.flush()
                    os.fsync(output.fileno())
            if size != item["size"] or digest.hexdigest() != item["sha256"]:
                raise EnvironmentError("插件资源 SHA-256 或大小校验失败")
            self.installations.check_cancelled()
            os.replace(safe_path(root, tmp), safe_path(root, target))
            tmp = None
        finally:
            if tmp is not None:
                safe_path(root, tmp).unlink(missing_ok=True)

    def _release_asset_id(self, client, base, headers, module, name):
        if not (isinstance(module, str) and NAME.fullmatch(module)
                and isinstance(name, str) and ASSET_NAME.fullmatch(name)):
            return None
        url = f"{base}/releases/tags/{module}-models-v1"
        with client.stream("GET", url, headers={**headers, "Accept": "application/vnd.github+json"}) as reply:
            if reply.status_code == 404:
                return None
            if reply.status_code != 200:
                raise EnvironmentError(f"插件资源查询失败（HTTP {reply.status_code}）")
            raw = bytearray()
            for chunk in reply.iter_bytes(65536):
                self.installations.check_cancelled()
                raw.extend(chunk)
                if len(raw) > MAX_CATALOG_BYTES:
                    raise EnvironmentError("插件资源清单过大")
        assets = json.loads(raw)["assets"]
        if not isinstance(assets, list):
            raise EnvironmentError("插件资源清单无效")
        for asset in assets:
            if asset.get("name") == name:
                if type(asset.get("id")) is not int or asset["id"] <= 0:
                    raise EnvironmentError("插件资源编号无效")
                return asset["id"]
        return None

    @contextmanager
    def _asset_chunks(self, item, source):
        path = "assets/" + item["sha256"]
        local = safe_path(self.catalog_root / "assets", self.catalog_root / path)
        if local.is_file():
            with checked_file(local) as fd, open(fd, "rb", closefd=False) as stream:
                yield iter(lambda: stream.read(1024 * 1024), b"")
            return
        if source in ("local", "bundled", "cache"):
            raise EnvironmentError("离线资源缺失，请将校验匹配的资源放入插件源 assets 目录")

        repository, branch, token = self._github_source(source)
        base = f"https://api.github.com/repos/{repository}"
        headers = {"X-GitHub-Api-Version": "2022-11-28"}
        if token:
            headers["Authorization"] = "Bearer " + token
        with _asset_client(self.transport) as client:
            api_headers = dict(headers)
            asset_id = self._release_asset_id(client, base, api_headers, item.get("module"), item.get("name"))
            using_release = asset_id is not None
            fell_back = False
            if not using_release:
                url = httpx.URL(f"{base}/contents/{path}", params={"ref": branch})
                headers.update({"Accept": "application/vnd.github.raw+json", "Cache-Control": "no-cache"})
            else:
                url = f"{base}/releases/assets/{asset_id}"
                headers["Accept"] = "application/octet-stream"
            for hop in range(4):
                self.installations.check_cancelled()
                with client.stream("GET", url, headers=headers) as reply:
                    if reply.status_code == 200:
                        yield reply.iter_bytes(1024 * 1024)
                        return
                    if (using_release and not fell_back and hop == 0
                            and reply.status_code in (404, 410)):
                        using_release = False
                        fell_back = True
                        url = httpx.URL(f"{base}/contents/{path}", params={"ref": branch})
                        headers = {**api_headers, "Accept": "application/vnd.github.raw+json",
                                   "Cache-Control": "no-cache"}
                        continue
                    if reply.status_code not in (301, 302, 303, 307, 308) or hop == 3:
                        raise EnvironmentError(f"插件资源读取失败（HTTP {reply.status_code}）")
                    url = _asset_redirect(reply.url, reply.headers.get("Location"))
                    headers = {"Accept": "application/octet-stream"}

    def check_recovery(self, name):
        if name in self.recovery_required:
            raise ModuleError("插件更新回退未完成，请重启 TaskDock 恢复后再操作")

    @contextmanager
    def preparation(self, name):
        owner = threading.get_ident()
        with self.operations:
            self.check_recovery(name)
            previous = self.preparing.get(name)
            if previous and previous[0] != owner:
                raise ModuleError("插件正在准备安装或更新，请稍后重试")
            self.preparing[name] = (owner, previous[1] + 1 if previous else 1)
            if not previous:
                self.environments.invalidate_assets(name)
        try:
            yield
        finally:
            with self.operations:
                _, count = self.preparing[name]
                if count == 1:
                    self.environments.invalidate_assets(name)
                    del self.preparing[name]
                else:
                    self.preparing[name] = (owner, count - 1)

    def stage_package(self, meta, source):
        with self.preparation(meta["id"]):
            self._stage_package(meta, source)

    def repair_package(self, meta, source):
        """Only an explicit stopped-plugin repair may replace an untrusted tree."""
        name = meta["id"]
        with self.preparation(name):
            with self.operations:
                if self.installed().get(name, {}).get("sha256") != meta["sha256"]:
                    raise ModuleError("插件版本已变化，请刷新后重试")
                if name in self.active or name in self.starting or name in self.stopping:
                    raise ModuleError("请先停止插件再修复环境")
                self.installations.check_cancelled()
                try:
                    self.verify_package(meta)
                except ModuleError:
                    try:
                        self._restore_tree(meta)
                    except (OSError, ValueError) as exc:
                        raise ModuleError("无法安全修复插件，请检查路径并重新导入原包") from exc
            self.stage_package(meta, source)

    def _restore_tree(self, meta):
        location = safe_path(self.root, self.location(meta))
        raw = self._original(meta)
        # Reject links anywhere in the tree before moving it into the cleanup area.
        for _ in safe_files(self.root, location):
            pass
        with tempfile.TemporaryDirectory(dir=location.parent) as tmp:
            staged, old = Path(tmp) / "package", Path(tmp) / "old"
            self.extract(staged, raw, manifest(meta))
            if location.exists():
                location.rename(old)
            try:
                staged.rename(location)
                self.verify_package(meta)
            except BaseException:
                if location.exists():
                    location.rename(staged)
                if old.exists():
                    old.rename(location)
                raise

    def _archive(self, meta):
        folder = self.location(meta).parent / "archives"
        return safe_path(self.root, folder / (meta["sha256"] + ".zip"))

    def _save_original(self, meta, raw):
        archive = self._archive(meta)
        archive.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_private(archive, raw, replace=True)

    def _original(self, meta):
        archive = self._archive(meta)
        if archive.exists():
            raw = read_limited(archive, MAX_ARCHIVE)
            if hashlib.sha256(raw).hexdigest() != meta["sha256"]:
                raise ModuleError("缓存原包 SHA-256 校验失败，请重新导入或安装")
            return raw
        # Legacy installs have only an extracted tree. Never bootstrap trust from it.
        for root in (self.catalog_root, self.bundled_root):
            try:
                raw = read_limited(local_package(root, meta), MAX_ARCHIVE)
            except (OSError, ValueError):
                continue
            if hashlib.sha256(raw).hexdigest() == meta["sha256"]:
                self._save_original(meta, raw)
                return raw
        raise ModuleError("缺少可验证的插件原包，请重新导入或安装")

    def verify_package(self, meta):
        return self._verify_tree(meta)

    def _verify_tree(self, meta, files=None):
        try:
            directory = safe_path(self.root, self.location(meta))
            if files is None:
                files = self._package_files(self._original(meta), manifest(meta), validate_source=False)
            directories = {parent.as_posix() for key in files for parent in PurePosixPath(key).parents}
            pending = [directory]
            seen = set()
            while pending:
                for child in pending.pop().iterdir():
                    safe_path(directory, child)
                    key = child.relative_to(directory).as_posix()
                    if child.is_dir() and key in directories:
                        pending.append(child)
                        continue
                    expected = files.get(key)
                    if (expected is None or not child.is_file() or child.lstat().st_size != len(expected)
                            or hashlib.sha256(read_limited(child, len(expected))).digest()
                            != hashlib.sha256(expected).digest()):
                        raise ModuleError("插件文件校验失败，存在多余或已修改的内容，请重新安装")
                    seen.add(key)
            if seen != files.keys():
                raise ModuleError("插件文件缺失，请重新安装")
            return {key: value for key, value in files.items() if key.endswith(".py")}
        except ModuleError:
            raise
        except (OSError, ValueError) as exc:
            raise ModuleError("插件缓存路径或文件无效，请重新导入或安装") from exc

    def load_package(self, meta, namespace):
        loader = VerifiedPackage(namespace, self.location(meta), self.verify_package(meta))
        plugin = importlib.util.module_from_spec(loader.find_spec(namespace))
        sys.meta_path.insert(0, loader)
        sys.modules[namespace] = plugin
        try:
            loader.exec_module(plugin)
            return plugin
        except BaseException:
            self.unload(namespace)
            raise

    def _cache_package(self, meta, raw, files=None):
        if len(raw) > MAX_ARCHIVE or hashlib.sha256(raw).hexdigest() != meta["sha256"]:
            raise ModuleError("模块包 SHA-256 校验失败")
        if files is None:
            files = self._package_files(raw, manifest(meta))
        location = safe_path(self.root, self.location(meta))
        location.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(dir=location.parent) as tmp:
            staged = Path(tmp) / "package"
            self._write_package(staged, files)
            self._save_original(meta, raw)
            if not location.exists():
                staged.rename(location)
        self._verify_tree(meta, files)

    def _stage_package(self, meta, source):
        self.installations.check_cancelled()
        self.installations.phase(meta["id"], "校验插件安装包")
        try:
            location = safe_path(self.root, self.location(meta))
        except (OSError, ValueError) as exc:
            raise ModuleError("插件缓存路径无效") from exc
        if location.exists():
            self.verify_package(meta)
        else:
            if source == "cache":
                raise ModuleError("缓存插件包缺失")
            path = package_path(meta)
            try:
                if source in ("local", "bundled"):
                    root = self.catalog_root if source == "local" else self.bundled_root
                    raw = read_limited(local_package(root, meta), MAX_ARCHIVE)
                else:
                    try:
                        raw = self.github_file(path, source)
                    except GitHubFileNotFound:
                        raw = self.github_file(legacy_package_path(meta), source)
            except ModuleError:
                raise
            except (OSError, ValueError) as exc:
                raise ModuleError("本地模块包不可读") from exc
            self._cache_package(meta, raw)
        try:
            self.environments.prepare(meta, source)
        except EnvironmentError as exc:
            raise ModuleError(str(exc)) from exc

    def import_package(self, raw):
        """Validate an administrator-supplied archive without executing plugin code."""
        if raw[:4] not in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
            raise ModuleError("插件包不是有效的 ZIP 文件")
        if len(raw) > MAX_ARCHIVE:
            raise ModuleError("插件包为空或超过 700000 字节限制")
        try:
            value, files = self._read_package(raw)
            meta = manifest(value)
            check_framework(meta)
            description = value.get("description")
            if isinstance(description, str) and 0 < len(description.strip()) <= 240:
                meta["description"] = description.strip()
            meta["sha256"] = hashlib.sha256(raw).hexdigest()
            with self.preparation(meta["id"]):
                self._cache_package(meta, raw, files)
                with closing(self.db()) as db, db:
                    stored = manifest(meta)
                    if "description" in meta:
                        stored["description"] = meta["description"]
                    db.execute("INSERT OR REPLACE INTO cached_versions VALUES (?, ?, ?, ?)",
                               (meta["id"], meta["version"], meta["sha256"], json.dumps(stored)))
            return dict(meta, source="cache")
        except ModuleError:
            raise
        except (zipfile.BadZipFile, zlib.error, KeyError, ValueError, RuntimeError, NotImplementedError, OSError) as exc:
            raise ModuleError("插件包内容无效，请上传包含根目录 module.json 和 __init__.py 的 ZIP") from exc

    @staticmethod
    def extract(target, raw, expected):
        Hub._write_package(target, Hub._package_files(raw, expected))

    @staticmethod
    def _write_package(target, files):
        for name, content in files.items():
            dest = target / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("xb") as output:
                output.write(content)

    @staticmethod
    def _package_files(raw, expected, *, validate_source=True):
        value, files = Hub._read_package(raw, validate_source=validate_source)
        if manifest(value) != expected:
            raise ModuleError("模块与仓库目录描述不一致")
        return files

    @staticmethod
    def _read_package(raw, *, validate_source=True):
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                entries = package_entries(archive)
                seen = set()
                files = {}
                total = 0
                for part in entries:
                    path = PurePosixPath(part.filename)
                    if (not path.parts or path.is_absolute() or ".." in path.parts
                            or str(path) != part.orig_filename
                            or not all(re.fullmatch(r"[A-Za-z0-9_.-]+", item)
                                       and not item.endswith(".") and not DEVICE.fullmatch(item)
                                       for item in path.parts)
                            or path.suffix not in {".py", ".json", ".html", ".css", ".js", ".mjs", ".txt"}
                            or part.is_dir() or str(path).casefold() in seen
                            or (part.external_attr >> 28) not in (0, 8)):
                        raise ModuleError("模块压缩包含非法路径或文件")
                    seen.add(str(path).casefold())
                    output = io.BytesIO()
                    limit = MAX_UNPACKED - total
                    if part.filename == "module.json":
                        if part.file_size > MAX_MANIFEST:
                            raise ModuleError("插件清单超过大小限制")
                        limit = min(limit, MAX_MANIFEST)
                    total += read_package_entry(archive, part, output.write, limit)
                    files[str(path)] = output.getvalue()
                    if validate_source and path.suffix == ".py":
                        compile(files[str(path)], str(path), "exec")
                if "__init__.py" not in files:
                    raise ModuleError("模块缺少入口")
                if any(str(parent).casefold() in seen for name in files for parent in PurePosixPath(name).parents):
                    raise ModuleError("模块压缩包含冲突路径")
                return json.loads(files["module.json"]), files
        except ModuleError:
            raise
        except (zipfile.BadZipFile, zlib.error, KeyError, SyntaxError, ValueError,
                EOFError, RuntimeError, NotImplementedError, OSError, OverflowError) as exc:
            raise ModuleError("模块包内容无效") from exc

    def verify_installation(self, meta):
        self.verify_package(meta)
        if not self.environments.ready(meta):
            raise ModuleError("插件安装包或独立环境尚未就绪，请重新准备")

    def install(self, source, name, version, digest=None, *, prepared=False, first_install=False):
        with self.preparation(name):
            meta = self.resolve_package(source, name, version, digest)
            check_framework(meta)
            with self.operations:
                current = self.installed().get(name)
                if current and current["sha256"] == meta["sha256"]:
                    self.verify_installation(meta)
                    return
                if current and first_install:
                    raise ModuleError("插件已安装，请刷新后重新检查更新")
            if not prepared:
                self.stage_package(meta, source)
            with self.operations:
                if self.resolve_package(source, name, version, meta["sha256"]) != meta:
                    raise ModuleError("插件目录已变化，请刷新后重试")
                self._commit_package(source, name, version, meta)

    def require_package_source(self, source):
        if not isinstance(source, str):
            raise ModuleError("插件源 ID 无效")
        if source in ("local", "bundled", "cache") or (source == "github" and not self.manager):
            return
        if not self.manager:
            raise ModuleError("插件源不存在")
        if not self.manager.source(source)["enabled"]:
            raise ModuleError("插件源已停用，请启用来源或选择本机缓存")

    def resolve_package(self, source, name, version, digest=None):
        with self.lock:
            self.require_package_source(source)
            if source == "cache":
                matches = [item for item in self.cached_versions()
                           if item["id"] == name and item["version"] == version
                           and (digest is None or digest == item["sha256"])]
                if len(matches) != 1:
                    raise ModuleError("本机缓存没有唯一匹配的版本，请刷新插件目录")
                return matches[0]
            entries = {"local": self.local, "bundled": self.bundled, "github": self.remote,
                       **(self.manager.remote if self.manager else {})}.get(source, {})
            meta = entries.get((name, version))
            if meta is None or (digest is not None and digest != meta["sha256"]):
                raise ModuleError("该版本不在模块目录中，请先刷新更新源")
            check_framework(meta)
            return dict(meta)

    def _commit_package(self, source, name, version, meta):
        with self.operations:
            self.check_recovery(name)
            if name in self.starting or name in self.stopping:
                raise ModuleError("模块正在停止，请完成停止后再切换版本")
            expected = manifest(meta)
            check_framework(expected)
            self.verify_installation(meta)
            modules = self.installed()
            if name in modules and modules[name]["sha256"] == meta["sha256"]:
                return
            candidate = {**modules, name: expected}
            check_dependency_graph(candidate, [name, *(key for key, item in modules.items()
                                                       if name in item["requires"])])
            if any((key in self.active or key in self.starting) and name in item["requires"]
                   for key, item in modules.items()):
                raise ModuleError("请先停止依赖此模块的运行中模块")
            self.installations.check_cancelled()
            self.installations.phase(name, "切换插件版本")
            self.installations.begin_commit()
            previous = modules.get(name)
            was_running = name in self.active
            desired_running = was_running or bool(previous and previous["running"])
            if was_running:
                self.verify_package(previous)
                self.deactivate(name)
            try:
                if was_running:
                    self.activate(meta)
                stored = dict(expected)
                if "description" in meta:
                    stored["description"] = meta["description"]
                if meta.get("retired"):
                    stored["retired"] = True
                serialized = json.dumps(stored)
                with closing(self.db()) as db, db:
                    db.execute("INSERT OR REPLACE INTO modules VALUES (?, ?, ?, ?)",
                               (name, serialized, meta["sha256"], desired_running))
                    db.execute("INSERT OR REPLACE INTO cached_versions VALUES (?, ?, ?, ?)",
                               (name, version, meta["sha256"], serialized))
                    if self.manager and source != "cache":
                        db.execute("INSERT OR REPLACE INTO dock_origins VALUES (?, ?)", (name, source))
                with self.lock:
                    self.errors.pop(name, None)
                    if expected.get("schedule") != "autonomous-v1":
                        if self._scheduler_instances.pop(name, None) is not None:
                            self._scheduler_revision += 1
            except Exception as exc:
                try:
                    self.deactivate(name)
                    if was_running:
                        self.activate(previous)
                except ModuleError as restore:
                    self.record_error(name, f"版本切换失败，旧版本恢复失败：{restore}")
                    raise ModuleError(self.errors[name]) from exc
                raise

    def activate(self, meta):
        with self.operations:
            self._activate(meta)

    def _activate(self, meta):
        check_framework(meta)
        name = meta["id"]
        self.check_recovery(name)
        minimum = MINIMUM_START_VERSIONS.get(name)
        if minimum and version_tuple(meta["version"]) < version_tuple(minimum):
            raise ModuleError(f"{meta['title']} 需要升级至 {minimum} 或更高版本才能启动")
        if name in self.stopping:
            raise ModuleError("模块正在停止，请完成停止后再启动")
        if name in self.active or name in self.starting:
            return
        installed = self.installed()
        conflicts = [key for key in (*self.active, *self.starting) if key in meta.get("conflicts", [])
                     or name in installed[key].get("conflicts", [])]
        if conflicts:
            raise ModuleError("已禁用冲突插件，请先停止：" + "、".join(conflicts))
        if any(self.running_addon(dep) is None for dep in meta["requires"]):
            raise ModuleError("请先启动依赖 " + "、".join(meta["requires"]))
        check_dependency_versions(meta, self.installed())
        if not self.environments.ready(meta):
            raise ModuleError("插件独立环境缺失或不兼容，请在插件管理修复环境后启动")
        package = self.location(meta)
        instance = hashlib.sha256(str(package).encode()).hexdigest()[:16]
        namespace = "taskdock_" + name.replace("-", "_") + "_" + instance
        addon = None
        try:
            data = safe_path(self.root, self.root / "data" / name)
            data.mkdir(parents=True, exist_ok=True, mode=0o700)
            plugin = self.load_package(meta, namespace)
            with self.lock:
                self.namespaces[name] = namespace
            environment = self.environments.directory(meta) if meta.get("runtime") else None
            created = plugin.create(Context(data, package, self, tuple(meta["requires"]), environment))
            if not isinstance(created, Addon):
                raise TypeError("create must return Addon")
            addon = created
            own_schedule = f"schedule.autonomous.{name}.v1"
            if ((meta.get("schedule") == "autonomous-v1") != (addon.capabilities.get(own_schedule) is True)
                    or (meta.get("schedule") == "coordinator-v1")
                    != (addon.capabilities.get("schedule.coordinator.v1") is True)):
                raise ModuleError("插件调度能力与清单不一致")
            collisions = {cap for current in (*self.active.values(), *self.starting.values())
                          for cap in current.capabilities if cap in addon.capabilities}
            if collisions:
                raise ModuleError("已禁用冲突插件，能力重复：" + "、".join(sorted(collisions)))
            addon.exports = {key: self.track_call(name, addon, value, key)
                             if callable(value) and not isinstance(value, type) else value
                             for key, value in addon.exports.items()}
            addon.capabilities = {
                key: self.track_call(name, addon, value, key) if callable(value) else value
                for key, value in addon.capabilities.items()
            }
            with self.lock:
                self.starting[name] = addon
                self.errors.pop(name, None)
            if addon.start:
                addon.start()
            with self.lock:
                self.starting.pop(name, None)
                self.active[name] = addon
                if name in self._scheduler_instances:
                    self._scheduler_revision += 1
        except BaseException as exc:
            cleanup_error = None
            if addon is not None:
                with self.lock:
                    if self.starting.get(name) is addon:
                        self.starting.pop(name, None)
                        if self._scheduler_instances.pop(name, None) is not None:
                            self._scheduler_revision += 1
                    self.active[name] = addon
                    self.stopping.add(name)
                    self.namespaces[name] = namespace
                try:
                    self._deactivate(name)
                except BaseException as error:
                    cleanup_error = error
                    LOG.warning("模块 %s 启动清理失败（%s）", name, type(error).__name__)
            else:
                with self.lock:
                    if self.namespaces.get(name) == namespace:
                        self.namespaces.pop(name, None)
                self.unload(namespace)
            LOG.warning("模块 %s 启动失败（%s）", name, type(exc).__name__)
            message = (str(exc) if isinstance(exc, ModuleError)
                       else f"{meta['title']} 启动失败（{type(exc).__name__}）")
            if cleanup_error is not None:
                message += "；启动清理失败：" + (
                    str(cleanup_error) if isinstance(cleanup_error, ModuleError)
                    else f"（{type(cleanup_error).__name__}）")
            raise ModuleError(message) from exc

    @staticmethod
    def unload(namespace):
        for finder in tuple(sys.meta_path):
            if isinstance(finder, VerifiedPackage) and finder.namespace == namespace:
                sys.meta_path.remove(finder)
        for key in tuple(sys.modules):
            if key == namespace or key.startswith(namespace + "."):
                sys.modules.pop(key, None)

    def _scheduler_register(self, name, addon):
        """Publish a fresh health record; object identity isolates reloads."""
        health = _new_scheduler_health()
        with self.lock:
            if ((self.active.get(name) is not addon and self.starting.get(name) is not addon)
                    or name in self.stopping):
                return None
            self._scheduler_instances[name] = health
            self._scheduler_revision += 1
        return health

    def _scheduler_observe(self, name, health, event, *, duration_ms=None, error_type=None):
        # Never acquire _scheduler_health_lock while holding self.lock or self.operations.
        with self.lock:
            if self._scheduler_instances.get(name) is not health:
                return
        now = _scheduler_utc_now()
        with self._scheduler_health_lock:
            if event == "running":
                health["scheduler_state"] = "running"
                health["last_tick_at"] = now
                health["running_since"] = now
                return
            if event == "stopped":
                health["scheduler_state"] = "stopped"
                health["running_since"] = None
                return
            if event not in ("ok", "deferred", "error"):
                return
            health["last_outcome"] = event
            health["last_completed_at"] = now
            health["last_duration_ms"] = duration_ms
            health["running_since"] = None
            if event == "error":
                health["consecutive_errors"] += 1
                health["last_error_at"] = now
                health["last_error_type"] = error_type
                health["scheduler_state"] = "degraded"
            elif event == "deferred":
                health["scheduler_state"] = "degraded" if health["consecutive_errors"] >= 1 else "idle"
            else:
                health["consecutive_errors"] = 0
                health["last_success_at"] = now
                health["scheduler_state"] = "idle"

    def scheduler_health(self):
        """Return a detached, in-memory snapshot of autonomous scheduler health."""
        while True:
            with self.lock:
                revision = self._scheduler_revision
                instances = {name: health for name, health in self._scheduler_instances.items()
                             if name not in self.starting}
            with self._scheduler_health_lock:
                snapshot = copy.deepcopy(instances)
            with self.lock:
                if revision == self._scheduler_revision:
                    return snapshot

    def last_runs(self):
        with closing(self.db()) as db:
            return {name: dict(at=at, status=status, operation=operation)
                    for name, at, status, operation in db.execute("SELECT * FROM module_last_run")}

    def track_call(self, name, addon, function, operation=""):
        def invoke(*args, **kwargs):
            with self.idle:
                if self.starting.get(name) is addon:
                    raise ModuleError("模块正在启动，请稍后重试")
                if name in self.stopping or self.active.get(name) is not addon:
                    raise ModuleError("模块已停止或正在停止")
                self.calls[name] = self.calls.get(name, 0) + 1
            # Read-only polling and scheduler ticks must not replace the last business call.
            command = args[0] if operation == "call" and args and isinstance(args[0], str) else operation
            tracked = addon.tracked_operations
            if tracked is None:
                tracked = ({"check", "quota"} if operation == "call" else
                           {"run", "check", "scan", "redeem", "history", "send", "verify", "execute"})
            record = command in tracked
            status = "调用完成"
            try:
                return function(*args, **kwargs)
            except BaseException:
                status = "调用异常"
                raise
            finally:
                with self.idle:
                    self.calls[name] -= 1
                    if not self.calls[name]:
                        del self.calls[name]
                        self.idle.notify_all()
                    if record:
                        self._latest_call[name] = marker = object()
                if record:
                    try:
                        self._record_call(name, addon, marker, time.time(), status, command[:80])
                    except Exception:
                        LOG.warning("无法记录模块运行状态")
        return invoke

    def _record_call(self, name, addon, marker, at, status, command):
        with self.lock:
            if self.active.get(name) is not addon or self._latest_call.get(name) is not marker:
                return
            with closing(self.db()) as db, db:
                db.execute("PRAGMA busy_timeout=0")
                db.execute("BEGIN IMMEDIATE")
                db.execute("INSERT OR REPLACE INTO module_last_run VALUES (?, ?, ?, ?)",
                           (name, at, status, command))

    def running_addon(self, name):
        with self.lock:
            return None if name in self.starting or name in self.stopping else self.active.get(name)

    def acquire_view(self, name):
        with self.lock:
            addon = self.running_addon(name)
            if addon is not None and addon.wsgi is not None:
                self.requests[name] = self.requests.get(name, 0) + 1
                return addon.wsgi

    def release_view(self, name):
        with self.idle:
            left = self.requests[name] - 1
            if left:
                self.requests[name] = left
            else:
                del self.requests[name]
                self.idle.notify_all()

    def record_error(self, name, error):
        with self.lock:
            self.errors[name] = str(error)

    def deactivate(self, name):
        with self.operations:
            self._deactivate(name)

    def _deactivate(self, name):
        with self.lock:
            addon = self.active.get(name)
            if addon is None:
                return
            self.stopping.add(name)
        try:
            if addon.quiesce:
                addon.quiesce()
            with self.idle:
                if not self.idle.wait_for(lambda: name not in self.requests and name not in self.calls, timeout=10):
                    raise ModuleError("仍有页面请求或业务调用运行，请稍后重试停止。若持续失败，请重启 TaskDock。")
            if addon.stop:
                addon.stop()
        except Exception as exc:
            message = str(exc) if isinstance(exc, ModuleError) else f"模块停止失败（{type(exc).__name__}）"
            self.record_error(name, message)
            raise ModuleError(message) from exc
        with self.lock:
            self.active.pop(name, None)
            self._latest_call.pop(name, None)
            self.stopping.discard(name)
            namespace = self.namespaces.pop(name, None)
            self.errors.pop(name, None)
        if namespace:
            self.unload(namespace)

    def change(self, name, action):
        with self.operations:
            if action != "stop":
                self.check_recovery(name)
            preparing = self.preparing.get(name)
            if action in ("start", "remove") and preparing and preparing[0] != threading.get_ident():
                raise ModuleError("插件正在准备安装或更新，请稍后重试")
            modules = self.installed()
            meta = modules.get(name)
            if meta is None:
                raise ModuleError("模块尚未安装")
            dependents = [key for key, item in modules.items() if name in item["requires"]]
            if action == "start":
                try:
                    self.activate(meta)
                except ModuleError as exc:
                    self.record_error(name, exc)
                    raise
            elif action == "stop":
                if any(key in self.active or key in self.starting for key in dependents):
                    raise ModuleError("请先停止依赖模块：" + "、".join(dependents))
                self.deactivate(name)
            elif action == "remove":
                if dependents:
                    raise ModuleError("请先卸载依赖模块：" + "、".join(dependents))
                self.deactivate(name)
                try:
                    self.environments.remove(name)
                except EnvironmentError as exc:
                    raise ModuleError(str(exc)) from exc
            else:
                raise ModuleError("未知模块操作")
            with closing(self.db()) as db, db:
                if action == "remove":
                    db.execute("DELETE FROM modules WHERE id=?", (name,))
                    db.execute("DELETE FROM cached_versions WHERE id=?", (name,))
                    db.execute("DELETE FROM module_last_run WHERE id=?", (name,))
                    if self.manager:
                        db.execute("DELETE FROM dock_origins WHERE id=?", (name,))
                        self.manager.set_local_pin(db, name, False)
                        db.execute("DELETE FROM dock_pending WHERE id=?", (name,))
                        db.execute("DELETE FROM dock_update_backoff WHERE id=?", (name,))
                        db.execute("DELETE FROM dock_config WHERE key=?", ("cancelled_update:" + name,))
                else:
                    db.execute("UPDATE modules SET running=? WHERE id=?", (action == "start", name))
            if action == "remove":
                with self.lock:
                    if self._scheduler_instances.pop(name, None) is not None:
                        self._scheduler_revision += 1
                package_dir = self.location(meta).parent
                try:
                    if safe_path(self.root, package_dir).exists():
                        shutil.rmtree(package_dir)
                except (OSError, ValueError) as exc:
                    raise ModuleError("插件已卸载，旧安装包清理失败，请检查文件权限") from exc
            with self.lock:
                self.errors.pop(name, None)

    def start_saved(self):
        with self.operations:
            pending = {key: val for key, val in self.installed().items() if val["running"]}
            while pending:
                ready = [key for key, val in pending.items() if all(dep not in pending for dep in val["requires"])]
                if not ready:
                    with closing(self.db()) as db, db:
                        db.executemany("UPDATE modules SET running=0 WHERE id=?", [(key,) for key in pending])
                    for key in pending:
                        self.record_error(key, "模块存在循环依赖或依赖链无法启动")
                    return
                for key in ready:
                    try:
                        self.activate(pending.pop(key))
                    except ModuleError as exc:
                        self.record_error(key, exc)
                        with closing(self.db()) as db, db:
                            db.execute("UPDATE modules SET running=0 WHERE id=?", (key,))
                        if self.manager:
                            self.manager.event(key, "已禁用", str(exc))

    def close(self):
        self.installations.close()
        if self.manager:
            self.manager.close()
        with self.operations:
            for name in reversed(list(self.active)):
                try:
                    self.deactivate(name)
                except ModuleError:
                    LOG.warning("退出时模块 %s 未能完成停止", name)
