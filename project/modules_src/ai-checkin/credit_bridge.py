import json
import logging
import re
import subprocess
import threading
import shutil
import tempfile
from pathlib import Path
from queue import Empty, Queue
from module_runtime import ModuleError


LOG = logging.getLogger("taskdock.ai-checkin.bridge")
STDERR_CATEGORIES = re.compile(
    rb"\b(ERR_MODULE_NOT_FOUND|MODULE_NOT_FOUND|ERR_DLOPEN_FAILED|ERR_UNKNOWN_BUILTIN_MODULE|"
    rb"ERR_UNKNOWN_FILE_EXTENSION|ERR_UNHANDLED_REJECTION|SQLITE_BUSY|SQLITE_CORRUPT|SQLITE_CANTOPEN|"
    rb"SyntaxError|TypeError|ReferenceError|RangeError|EACCES|ENOENT|ENOSPC)\b"
)


class CreditError(ModuleError):
    pass


class CreditBridge:
    def __init__(self, directory, script, *, reply_timeout=120):
        self.script = script
        self.directory = Path(directory).resolve() / "credit"
        legacy = self.directory.parent.parent / "automation-workspace" / "credit"
        self.directory.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        marker = self.directory.parent / ".credit-migrated"
        if not self.directory.exists():
            with tempfile.TemporaryDirectory(dir=self.directory.parent) as stage:
                staged = Path(stage) / "credit"
                if not marker.exists() and legacy.is_dir():
                    shutil.copytree(legacy, staged)
                else:
                    staged.mkdir(mode=0o700)
                staged.replace(self.directory)
        marker.touch(mode=0o600, exist_ok=True)
        self.reply_timeout = reply_timeout
        self.process = None
        self.worker = None
        self.diagnostics = None
        self.closed = False
        self.lock = threading.Lock()
        self.state = threading.Lock()

    def call(self, command, args=None):
        message = json.dumps({"command": command, "args": args or {}}) + "\n"
        with self.lock:
            if self.process and (self.worker or self.process.poll() is not None):
                self.discard(self.process)
            with self.state:
                if self.closed:
                    raise CreditError("AI 签到插件正在停止")
                try:
                    if self.process is None:
                        self.process = subprocess.Popen(
                            ["node", str(self.script), str(self.directory)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            encoding="utf-8", bufsize=1,
                        )
                        self.diagnostics = threading.Thread(target=self.drain_stderr,
                                                            args=(self.process.stderr.buffer,), daemon=True)
                        self.diagnostics.start()
                except OSError as exc:
                    raise CreditError("AI 签到服务无法启动，请检查镜像和数据卷权限") from exc
                process = self.process

            replies = Queue(maxsize=1)

            def exchange():
                try:
                    process.stdin.write(message)
                    process.stdin.flush()
                    replies.put(json.loads(process.stdout.readline()))
                except (OSError, ValueError):
                    replies.put(None)

            self.worker = threading.Thread(target=exchange, daemon=True)
            self.worker.start()
            try:
                reply = replies.get(timeout=self.reply_timeout)
            except Empty as exc:
                self.discard(process)
                raise CreditError("AI 签到服务响应超时，已结束工作进程") from exc
            self.worker.join()
            self.worker = None
            if isinstance(reply, dict) and isinstance(reply.get("error"), str):
                raise CreditError(reply["error"])
            if isinstance(reply, dict) and "result" in reply:
                return reply["result"]
            self.discard(process)
            LOG.warning("AI bridge connection failed (exit=%s)", process.returncode)
            raise CreditError("AI 签到服务连接中断或返回无效数据")

    @staticmethod
    def drain_stderr(source):
        categories = set()
        had_output, start_of_line = False, True
        try:
            while chunk := source.readline(4096):
                had_output = had_output or bool(chunk.strip())
                if start_of_line:
                    categories.update(match.decode("ascii") for match in STDERR_CATEGORIES.findall(chunk))
                start_of_line = chunk.endswith(b"\n")
        except OSError:
            pass
        if had_output:
            LOG.warning("AI bridge stderr summary: %s", ", ".join(sorted(categories)) or "unclassified")

    @staticmethod
    def end_process(process):
        if process.poll() is None:
            try:
                process.kill()
            except OSError as exc:
                if process.poll() is None:
                    raise CreditError("无法结束 AI 签到工作进程") from exc

    def discard(self, process):
        self.end_process(process)
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired as exc:
            raise CreditError("AI 签到工作进程尚未退出，请稍后重试停止") from exc
        if self.worker:
            self.worker.join(2)
            if self.worker.is_alive():
                raise CreditError("AI 签到工作进程连接尚未关闭，请稍后重试停止")
            self.worker = None
        if self.diagnostics:
            self.diagnostics.join(2)
            if self.diagnostics.is_alive():
                raise CreditError("AI 签到诊断连接尚未关闭，请稍后重试停止")
            self.diagnostics = None
        with self.state:
            self.process = None
        for pipe in (process.stdin, process.stdout, process.stderr):
            try:
                pipe.close()
            except OSError:
                pass

    def close(self):
        with self.state:
            self.closed = True
            process = self.process
        if not self.lock.acquire(blocking=False):
            if process:
                self.end_process(process)
            if not self.lock.acquire(timeout=6):
                raise CreditError("AI 签到连接尚未结束，请稍后重试停止")
        try:
            if self.process:
                self.discard(self.process)
        finally:
            self.lock.release()
