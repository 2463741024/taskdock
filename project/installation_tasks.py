import re
import threading
import time
import uuid
from collections import deque
from urllib.parse import urlsplit


def safe_log(value):
    value = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", "\n".join(str(value).splitlines()))

    def url(match):
        try:
            parsed = urlsplit(match[0])
            return parsed.scheme + "://" + (parsed.hostname or "source") + "/..."
        except ValueError:
            return "[source]"

    value = re.sub(r"https?://[^\s]+", url, value)
    value = re.sub(r'''(?im)((?:password|token|secret|cookie|authorization)["']?[ \t]*[:=][ \t]*).*$''',
                   r"\1[redacted]", value)
    value = re.sub(r"(?i)(bearer\s+)\S+",
                   r"\1[redacted]", value)
    return "".join(char for char in value if char >= " " or char == "\t")[:500]


class InstallationTasks:
    def __init__(self):
        self.lock = threading.Lock()
        self.current = None
        self.thread = None
        self.cancel_event = threading.Event()
        self.closed = False

    def snapshot(self):
        with self.lock:
            if self.current is None:
                return None
            return {key: list(value) if key == "logs" else value for key, value in self.current.items()}

    def report(self, name, message, *, completed=None, total=None):
        with self.lock:
            if not self.current or self.current["module"] != name or self.current["state"] not in ("running", "cancelling"):
                return
            if completed is not None:
                self.current.update(completed=completed, total=total)
            if message:
                self.current["logs"].append(dict(at=int(time.time()), text=safe_log(message)))

    def phase(self, name, message):
        with self.lock:
            if threading.current_thread() is not self.thread:
                return
            if self.current and self.current["module"] == name and self.current["state"] == "running":
                self.current.update(phase=message, completed=None, total=None)
        self.report(name, message)

    def submit(self, name, version, operation, request=None):
        def work():
            result = None
            message = "安装异常，请检查插件与运行环境后重试"
            succeeded = False
            try:
                self.check_cancelled()
                result = operation()
                succeeded = True
            except Exception as exc:
                if isinstance(exc, ValueError):
                    message = safe_log(exc)
            except BaseException:
                # The worker has no caller to receive a process-control exception.
                pass
            finally:
                with self.lock:
                    if self._cancellation_requested() or (isinstance(result, dict) and result.get("cancelled")):
                        state, phase, message = "cancelled", "已取消", "安装已取消"
                    elif succeeded and isinstance(result, dict) and result.get("delayed"):
                        # The API returns completed operations (including stop prompts) via result.
                        state, phase = "succeeded", "已延迟"
                        message = "更新已延迟：" + safe_log(result.get("reason", "等待重试"))
                    elif succeeded:
                        state, phase, message = "succeeded", "已完成", "任务已完成"
                    else:
                        state, phase = "failed", "安装失败"
                    self.current["logs"].append(dict(at=int(time.time()), text=message))
                    self.current.update(state=state, phase=phase, cancellable=False)
                    if state == "succeeded":
                        self.current["result"] = result
                    else:
                        self.current["error"] = message

        with self.lock:
            if self.closed:
                raise ValueError("框架正在关闭")
            if self.current and self.current["state"] in ("running", "cancelling"):
                raise ValueError("已有插件安装任务，请等待完成或取消后重试")
            ident = uuid.uuid4().hex
            previous = self.current, self.thread
            self.cancel_event.clear()
            self.current = dict(id=ident, module=name, version=version, state="running", phase="等待安装锁",
                                completed=None, total=None, logs=deque(maxlen=400), result=None, request=request,
                                cancellable=True)
            try:
                self.thread = threading.Thread(target=work, name="taskdock-install", daemon=True)
                self.thread.start()
            except RuntimeError as exc:
                self.current, self.thread = previous
                raise ValueError("无法启动安装任务，请稍后重试") from exc
        return ident

    def cancel(self, ident):
        with self.lock:
            if (self.current and self.current["id"] == ident and self.current["state"] == "running"
                    and self.current["cancellable"]):
                self.current["state"] = "cancelling"
                self.current["phase"] = "正在取消，等待当前步骤结束"
                self.cancel_event.set()

    def _cancellation_requested(self):
        return bool(threading.current_thread() is self.thread and self.current
                    and self.current["state"] == "cancelling" and self.current["cancellable"]
                    and self.cancel_event.is_set())

    def cancellation_requested(self):
        with self.lock:
            return self._cancellation_requested()

    def check_cancelled(self):
        if self.cancellation_requested():
            raise ValueError("安装已取消，未完成的环境将清理")

    def begin_commit(self):
        with self.lock:
            if (threading.current_thread() is self.thread and self.current
                    and self.current["state"] in ("running", "cancelling")):
                if self._cancellation_requested():
                    raise ValueError("安装已取消，旧版本保持不变")
                self.current["cancellable"] = False

    def close(self):
        with self.lock:
            self.closed = True
            job, thread = self.current, self.thread
            if job and job["cancellable"] and job["state"] in ("running", "cancelling"):
                job.update(state="cancelling", phase="正在取消，等待当前步骤结束")
                self.cancel_event.set()
        if thread and thread is not threading.current_thread():
            thread.join(25)
