import ctypes
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import stat
import subprocess
import sys
import sysconfig
import threading
import time
from importlib.metadata import Distribution
from pathlib import Path
from dependency_sources import defaults as dependency_defaults, registry, validate as validate_sources
from plugin_storage import checked_file, safe_path


class EnvironmentError(ValueError):
    pass


class _TerminalEnvironmentError(EnvironmentError):
    pass


PACKAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*(?:\[[A-Za-z0-9_,.-]+\])?(?:(?:==|>=|<=|~=|!=|>|<)[A-Za-z0-9.*+!-]+(?:,(?:==|>=|<=|~=|!=|>|<)[A-Za-z0-9.*+!-]+)*)?")
NODE_PACKAGE = re.compile(r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*")
ASSET_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)*")
DIGEST = re.compile(r"[a-f0-9]{64}")
MAX_ASSET = 500_000_000
_MIN_PIP = (26, 2)
PIP_REQUIREMENT = f"pip>={_MIN_PIP[0]}.{_MIN_PIP[1]},<{_MIN_PIP[0] + 1}"

# The launcher starts the tool only after it is attached to the job.
_WINDOWS_DEPENDENCY_LAUNCH = (
    "import subprocess, sys\n"
    "if sys.stdin.buffer.read(1) != b'1':\n"
    "    raise SystemExit(1)\n"
    "raise SystemExit(subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL, "
    "creationflags=subprocess.CREATE_NO_WINDOW))"
)
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000


class _WindowsJob:
    def __init__(self):
        from ctypes import wintypes

        class BasicLimits(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BasicLimits), ("IoInfo", ctypes.c_ulonglong * 6),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        api = self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
        api.CreateJobObjectW.restype = wintypes.HANDLE
        api.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int,
                                                ctypes.POINTER(ExtendedLimits), wintypes.DWORD)
        api.SetInformationJobObject.restype = wintypes.BOOL
        api.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        api.AssignProcessToJobObject.restype = wintypes.BOOL
        api.CloseHandle.argtypes = (wintypes.HANDLE,)
        api.CloseHandle.restype = wintypes.BOOL
        self.handle = api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not api.SetInformationJobObject(self.handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                           ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def assign(self, process):
        # Use Popen's process handle so a recycled PID cannot enter the job.
        if not self.api.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self):
        if not self.api.CloseHandle(self.handle):
            raise ctypes.WinError(ctypes.get_last_error())


def _dependency_exited(process):
    if os.name != "nt" and hasattr(os, "waitid"):
        try:
            # Leave the leader unreaped until signaling its group, avoiding PID reuse.
            return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
        except ChildProcessError:
            pass
    return process.poll() is not None


def require_supported_pip():
    # Check the framework interpreter's installed pip, excluding user packages.
    paths = sysconfig.get_paths()
    locations = list(dict.fromkeys((paths["purelib"], paths["platlib"])))
    installed = next(Distribution.discover(name="pip", path=locations), None)
    release = re.fullmatch(r"([0-9]+)\.([0-9]+)(?:\.[0-9]+)*(?:\.post[0-9]+)?(?:\+[a-z0-9.]+)?",
                           (installed.version or "") if installed else "")
    if not release or not _MIN_PIP <= tuple(map(int, release.groups())) < (_MIN_PIP[0] + 1, 0):
        raise EnvironmentError(f"框架 Python 需要 {PIP_REQUIREMENT}，请重新构建镜像或先升级框架的 Python 环境")


def validate_runtime(value):
    if not isinstance(value, dict) or set(value) - {"python", "node", "assets"}:
        raise EnvironmentError("插件环境声明无效")
    python, node, assets = (value.get(key, default) for key, default in
                            (("python", []), ("node", {}), ("assets", [])))
    if (not isinstance(python, list) or len(python) > 64 or
            any(not isinstance(item, str) or len(item) > 160 or not PACKAGE.fullmatch(item) for item in python)):
        raise EnvironmentError("Python 依赖须为包名与版本约束，不支持 URL、路径或安装选项")
    if (not isinstance(node, dict) or len(node) > 64 or any(
            not isinstance(key, str) or not NODE_PACKAGE.fullmatch(key) or
            not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?", version)
            for key, version in node.items())):
        raise EnvironmentError("Node 依赖须为包名和固定版本")
    if not isinstance(assets, list) or len(assets) > 32:
        raise EnvironmentError("插件资源声明无效")
    names = set()
    for item in assets:
        if (not isinstance(item, dict) or set(item) != {"name", "sha256", "size"} or
                not isinstance(item["name"], str) or len(item["name"]) > 100 or
                not ASSET_NAME.fullmatch(item["name"]) or
                item["name"].split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *[f"COM{i}" for i in range(10)], *[f"LPT{i}" for i in range(10)]} or
                item["name"].lower() in names or not isinstance(item["sha256"], str) or
                not DIGEST.fullmatch(item["sha256"]) or type(item["size"]) is not int or
                not 0 < item["size"] <= MAX_ASSET):
            raise EnvironmentError("插件资源须声明安全文件名、SHA-256 和有效大小")
        names.add(item["name"].lower())
    if sum(item["size"] for item in assets) > 1_000_000_000:
        raise EnvironmentError("插件资源合计超过大小限制")
    return {key: item for key, item in (("python", python), ("node", node), ("assets", assets)) if item}


def _child(parent, name):
    if not name or name in (".", "..") or "/" in name or "\\" in name or ":" in name:
        raise EnvironmentError("插件环境路径无效")
    return parent / name


def _remove_tree(root, directory):
    directory = safe_path(root, directory)
    if directory == root:
        raise EnvironmentError("插件环境路径无效")
    if directory.exists():
        shutil.rmtree(directory)


def _write_text(directory, name, text):
    with safe_path(directory, directory / name).open("x", encoding="utf-8") as stream:
        stream.write(text)


def _asset_stamp(info):
    return (getattr(info, "st_dev", None), getattr(info, "st_ino", None),
            info.st_size, getattr(info, "st_mtime_ns", None))


def _asset_ready(fd, item):
    digest = hashlib.sha256()
    remaining = item["size"]
    with open(fd, "rb", closefd=False) as stream:
        while remaining:
            chunk = stream.read(min(remaining, 1024 * 1024))
            if not chunk:
                return False
            digest.update(chunk)
            remaining -= len(chunk)
        return not stream.read(1) and digest.hexdigest() == item["sha256"]


def _python_entry_ready(directory, entry):
    try:
        entry = Path(entry).absolute()
        if ".." in entry.parts or "\0" in str(entry):
            return False
        if os.name == "nt" and any(
                ":" in part or part.endswith((" ", ".")) or Path(part).is_reserved()
                for part in entry.parts[1:]):
            return False
        safe_path(directory, entry.parent)
        info = os.lstat(entry)
        if not stat.S_ISLNK(info.st_mode):
            return safe_path(directory, entry).is_file()
        target = os.path.realpath(entry)
        return target == os.path.realpath(sys.executable) and os.path.isfile(target)
    except (OSError, TypeError, ValueError):
        return False


class EnvironmentManager:
    def __init__(self, root, fetch_asset, tasks, sources=None):
        self.data_root = Path(root).absolute()
        self.root = self.data_root / "environments"
        self.fetch_asset = fetch_asset
        self.tasks = tasks
        self.lock = threading.Lock()
        self.states = {}
        self.sources = sources or (lambda: None)
        self._asset_cache = {}
        self._asset_cache_lock = threading.Lock()

    def directory(self, meta):
        return _child(_child(self.root, meta["id"]), meta["version"] + "-" + meta["sha256"][:16])

    @staticmethod
    def python(directory):
        return directory / "python" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

    def signature(self, meta):
        value = [validate_runtime(meta.get("runtime", {})), sys.version_info[:2], platform.system(), platform.machine()]
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

    def invalidate_assets(self, name):
        # The per-plugin dict is also its generation: never reattach a detached dict.
        with self._asset_cache_lock:
            self._asset_cache.pop(name, None)

    def _check_asset(self, name, directory, item, cache):
        path = safe_path(directory, directory / "assets" / item["name"])
        key = os.path.normcase(path)
        with checked_file(path) as fd:
            before = _asset_stamp(os.fstat(fd))
            dev, ino, size, mtime = before
            if size != item["size"]:
                return False
            fingerprint = (*before, item["sha256"])
            reusable = cache is not None and all((dev, ino, mtime))
            if cache is not None:
                with self._asset_cache_lock:
                    if reusable and self._asset_cache.get(name) is cache and cache.get(key) == fingerprint:
                        return True
                    cache.pop(key, None)
            if not _asset_ready(fd, item) or _asset_stamp(os.fstat(fd)) != before:
                return False
            if _asset_stamp(os.lstat(safe_path(directory, path))) != before:
                return False
        if reusable:
            with self._asset_cache_lock:
                if self._asset_cache.get(name) is cache:
                    cache[key] = fingerprint
        return True

    def ready(self, meta):
        return self._ready(meta, allow_asset_cache=False)

    def ready_for_status(self, meta):
        return self._ready(meta, allow_asset_cache=True)

    def _ready(self, meta, *, allow_asset_cache):
        if not meta.get("runtime"):
            return True
        spec = meta["runtime"]
        cache = None
        if allow_asset_cache and isinstance(spec, dict) and spec.get("assets"):
            with self._asset_cache_lock:
                cache = self._asset_cache.setdefault(meta["id"], {})
        ready = False
        try:
            directory = safe_path(self.root, self.directory(meta))
            marker = safe_path(directory, directory / "ready.json")
            if not marker.is_file() or marker.stat().st_size > 1024:
                return False
            with checked_file(marker) as fd, open(fd, "rb", closefd=False) as stream:
                raw = stream.read(1025)
            if len(raw) > 1024 or json.loads(raw) != self.signature(meta):
                return False
            if spec.get("python") and not _python_entry_ready(directory, self.python(directory)):
                return False
            if spec.get("node") and not safe_path(directory, directory / "node/node_modules").is_dir():
                return False
            ready = all(self._check_asset(meta["id"], directory, item, cache) for item in spec.get("assets", []))
            return ready
        except (OSError, ValueError):
            return False
        finally:
            if not ready:
                self.invalidate_assets(meta["id"])

    def state(self, name, phase):
        with self.lock:
            self.states[name] = phase
        self.tasks.phase(name, phase)

    def snapshot(self):
        with self.lock:
            return dict(self.states)

    def run(self, command, directory, name):
        # Package-manager output may contain credentials from host configuration.
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith(("PIP_", "_PIP_", "NPM_CONFIG_", "npm_config_", "PYTHON"))}
        environment.update(PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK="1",
                           PYTHONNOUSERSITE="1", npm_config_userconfig=os.devnull,
                           npm_config_fetch_retries="2")
        self.tasks.check_cancelled()
        windows = os.name == "nt"
        process = reader = job = None
        job_assigned = False
        output_enabled = threading.Event()
        output_enabled.set()

        def read():
            try:
                while line := process.stdout.readline(4096):
                    if output_enabled.is_set() and line.strip():
                        self.tasks.report(name, line.strip())
            finally:
                process.stdout.close()

        try:
            if windows:
                try:
                    job = _WindowsJob()
                except OSError as exc:
                    raise _TerminalEnvironmentError("无法隔离依赖安装进程，请检查 Windows 进程限制后重试") from exc
                command = [sys.executable, "-I", "-S", "-c", _WINDOWS_DEPENDENCY_LAUNCH, *command]
            process = subprocess.Popen(command, cwd=directory, env=environment,
                                       stdin=subprocess.PIPE if windows else subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                       encoding="utf-8", errors="replace", start_new_session=not windows,
                                       creationflags=subprocess.CREATE_NO_WINDOW if windows else 0)
            if job:
                with process.stdin:
                    try:
                        job.assign(process)
                    except OSError as exc:
                        raise _TerminalEnvironmentError("无法隔离依赖安装进程，请检查 Windows 进程限制后重试") from exc
                    job_assigned = True
                    process.stdin.write("1")
            output = threading.Thread(target=read, daemon=True)
            output.start()
            reader = output
            deadline = time.monotonic() + 1800
            while not _dependency_exited(process):
                self.tasks.check_cancelled()
                if time.monotonic() >= deadline:
                    raise EnvironmentError("依赖安装超时，请检查网络后重试")
                time.sleep(0.2)
        except OSError as exc:
            raise _TerminalEnvironmentError("依赖安装未完成，请检查网络、磁盘空间及运行工具后重试") from exc
        finally:
            try:
                if job:
                    job.close()
                if process:
                    if windows:
                        if not job_assigned and process.poll() is None:
                            process.kill()
                    elif process.returncode is None:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    process.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise _TerminalEnvironmentError("未能结束依赖安装进程，请检查运行环境后重试") from exc
            finally:
                if reader:
                    # Never close stdout here while the reader may hold its IO lock.
                    reader.join(2)
                elif process:
                    process.stdout.close()
                output_enabled.clear()
        if process.returncode:
            raise EnvironmentError("依赖安装失败，请检查声明的版本、网络及平台兼容性后重试")

    @staticmethod
    def _dependency_urls(kind, sources):
        spec = sources[kind]
        selected = registry(kind, spec)
        official = registry(kind, dependency_defaults()[kind])
        return [selected] + ([official] if spec["fallback"] and selected != official else [])

    def install_dependencies(self, kind, command, directory, name, sources):
        urls = self._dependency_urls(kind, sources)
        for index, url in enumerate(urls):
            self.tasks.check_cancelled()
            directory = safe_path(self.data_root, directory)
            if index:
                self.tasks.report(name, "镜像安装失败，正在回退官方源（" + kind + "）")
                if kind == "npm":
                    _remove_tree(directory, directory / "node_modules")
                    safe_path(directory, directory / "package-lock.json").unlink(missing_ok=True)
            option = ["--index-url", url] if kind == "python" else ["--registry=" + url]
            try:
                self.run([*command, *option], directory, name)
                return
            except _TerminalEnvironmentError:
                raise
            except EnvironmentError:
                self.tasks.check_cancelled()
                if index == len(urls) - 1:
                    raise

    def _prepare_python(self, packages, directory, name, sources):
        urls = self._dependency_urls("python", sources)
        constraints = safe_path(directory, directory / "python-constraints.txt")
        _write_text(directory, constraints.name, PIP_REQUIREMENT + "\n")
        options = ["--copies"] if os.name == "posix" else []
        for index, url in enumerate(urls):
            self.tasks.check_cancelled()
            if index:
                self.tasks.report(name, "镜像安装失败，正在回退官方源（python）")
                try:
                    _remove_tree(directory, directory / "python")
                except (OSError, ValueError) as exc:
                    raise EnvironmentError("Python 环境清理失败，已停止镜像回退") from exc
            try:
                venv = safe_path(directory, directory / "python")
                self.run([sys.executable, "-I", "-m", "venv", "--without-pip", *options, str(venv)],
                         directory, name)
                if not _python_entry_ready(directory, self.python(directory)):
                    raise _TerminalEnvironmentError("插件 Python 入口无效")
                command = [sys.executable, "-I", "-m", "pip", "--python", str(venv),
                           "--require-virtualenv", "install", "--no-input", "--no-cache-dir", "--only-binary=:all:",
                           "--only-final=pip", "--progress-bar", "off", "--constraint", str(constraints),
                           *packages]
                single_source = {
                    **sources,
                    "python": {"source": "custom", "custom": url, "fallback": False},
                }
                self.install_dependencies("python", command, directory, name, single_source)
                if not _python_entry_ready(directory, self.python(directory)):
                    raise _TerminalEnvironmentError("插件 Python 入口无效")
                safe_path(directory, constraints).unlink()
                return
            except _TerminalEnvironmentError:
                raise
            except EnvironmentError:
                self.tasks.check_cancelled()
                if index == len(urls) - 1:
                    raise
        raise AssertionError("Python mirror attempts exhausted unexpectedly")

    def prepare(self, meta, source):
        self.invalidate_assets(meta["id"])
        try:
            self._prepare(meta, source)
        finally:
            self.invalidate_assets(meta["id"])

    def _prepare(self, meta, source):
        spec = validate_runtime(meta.get("runtime", {}))
        if not spec or self.ready(meta):
            return
        self.tasks.check_cancelled()
        self.state(meta["id"], "准备独立环境")
        created = False
        try:
            sources = validate_sources(self.sources() or dependency_defaults())
            directory = self.directory(meta)
            _remove_tree(self.root, directory)
            safe_path(self.root, directory).mkdir(parents=True, mode=0o700)
            created = True
            if spec.get("python"):
                self.state(meta["id"], "安装 Python 依赖")
                require_supported_pip()
                self._prepare_python(spec["python"], directory, meta["id"], sources)
            if spec.get("node"):
                self.state(meta["id"], "安装 Node 依赖")
                npm = shutil.which("npm")
                if not npm:
                    raise EnvironmentError("Node 包管理器不可用，请升级框架镜像")
                command = [npm]
                if os.name == "nt":
                    node_binary = shutil.which("node")
                    cli = Path(npm).parent / "node_modules/npm/bin/npm-cli.js"
                    if not node_binary or not cli.is_file():
                        raise EnvironmentError("Node 包管理器不可用，请修复 Node 安装")
                    command = [node_binary, str(cli)]
                node = safe_path(directory, directory / "node")
                node.mkdir()
                _write_text(node, "package.json", json.dumps(dict(private=True, dependencies=spec["node"])))
                self.install_dependencies("npm", [*command, "install", "--omit=dev", "--ignore-scripts",
                                          "--no-audit", "--no-fund"], node, meta["id"], sources)
                if not safe_path(directory, node / "node_modules").is_dir():
                    raise EnvironmentError("插件 Node 依赖目录无效")
            assets = safe_path(directory, directory / "assets")
            assets.mkdir()
            for item in spec.get("assets", []):
                self.tasks.check_cancelled()
                self.state(meta["id"], "准备资源：" + item["name"])
                target = safe_path(assets, assets / item["name"])
                self.fetch_asset({**item, "module": meta["id"]}, target, source)
                if not safe_path(assets, target).is_file():
                    raise EnvironmentError("插件资源文件无效")
            self.tasks.check_cancelled()
            _write_text(directory, "ready.json", json.dumps(self.signature(meta)))
        except Exception as exc:
            if created:
                try:
                    _remove_tree(self.root, directory)
                except (OSError, ValueError):
                    # The original path may now point outside the environment.
                    pass
            self.state(meta["id"], "环境准备失败")
            if isinstance(exc, EnvironmentError):
                raise
            raise EnvironmentError("插件环境准备失败，原版本保持不变，请检查资源源后重试") from exc
        self.state(meta["id"], "环境已就绪")

    def remove(self, name):
        self.invalidate_assets(name)
        try:
            _remove_tree(self.root, _child(self.root, name))
        except (OSError, ValueError) as exc:
            raise EnvironmentError("独立环境路径无效或仍被占用，已保留插件记录，请重试卸载") from exc
        finally:
            self.invalidate_assets(name)
        with self.lock:
            self.states.pop(name, None)
