import hashlib
import json
import math
import threading
import time
from contextlib import ExitStack, contextmanager
from module_runtime import ModuleError
from monitor_rules import matcher
from .fetch import Fetcher, extract
from .storage import Store


class Service:
    def __init__(self, context, fetcher=None):
        self.context, self.store = context, Store(context.data)
        self.fetcher = fetcher or getattr(context.hub, "webpage_fetcher", None) or Fetcher()
        self.operation = threading.Lock()
        self.stopping, self.wake, self.maintenance = threading.Event(), threading.Event(), threading.Event()
        self.worker, self.requested = None, None
        self.revision, self.error = 0, ""

    def start(self):
        self.worker = threading.Thread(target=self.schedule, name="webpage-monitor", daemon=True)
        self.worker.start()

    def change(self, action, data, ident=None):
        if not self.operation.acquire(blocking=False):
            raise ModuleError("正在检查网页，请完成后再编辑")
        try:
            if self.stopping.is_set() or self.maintenance.is_set() or self.requested:
                raise ModuleError("插件任务已排队、正在停止或更新")
            if action == "remove":
                self.store.remove(ident)
            else:
                self.store.save(data, ident)
            self.wake.set()
        finally:
            self.operation.release()

    def request_check(self, ident):
        if not self.operation.acquire(blocking=False):
            raise ModuleError("正在检查网页，请稍后再试")
        try:
            if self.stopping.is_set() or self.maintenance.is_set() or self.requested:
                raise ModuleError("插件任务已排队、正在停止或更新")
            if ident not in [row["id"] for row in self.store.monitors()]:
                raise ValueError("监控不存在")
            self.requested = ident
            self.wake.set()
        finally:
            self.operation.release()

    def check(self, ident=None, *, now=None, scheduled=False):
        if not self.operation.acquire(blocking=False):
            if scheduled:
                return False
            raise ModuleError("网页检查正在执行")
        try:
            if self.stopping.is_set() or self.maintenance.is_set():
                return False
            if scheduled:
                ident, self.requested = self.requested, None
            now = int(time.time()) if now is None else now
            for row in self.store.monitors():
                if self.stopping.is_set():
                    break
                if ident is not None and row["id"] != ident or ident is None and (not row["enabled"] or row["next_at"] > now):
                    continue
                try:
                    body, kind = self.fetcher.fetch(row["url"])
                    value = extract(body, kind, row["mode"], row["selector"], row["ignore"])
                    threshold = row["threshold"]
                    if threshold is None:
                        notify = matcher(row["include"], row["exclude"], row["pattern"])(value)
                        comparison = value
                    else:
                        number = json.loads(value)
                        if type(number) not in (int, float) or abs(number) > 1e100 or not math.isfinite(number):
                            raise ValueError("JSON 字段不是有效数值，保留原基线")
                        notify = (number > threshold["value"] if threshold["op"] == "above"
                                  else number < threshold["value"])
                        comparison = "outside" if notify else "inside"
                    state, history = self.store.success(row["id"], hashlib.sha256(comparison.encode()).hexdigest(), now,
                                                        value if row["save_text"] else None)
                except ValueError as exc:
                    self.store.failure(row["id"], now, str(exc))
                    continue
                except Exception:
                    self.store.failure(row["id"], now, "检查失败，请核对目标与监控设置")
                    continue
                if state == "changed" and notify and row["email"] and not self.stopping.is_set():
                    self.deliver(row, history)
            self.error = ""
            return True
        finally:
            self.revision += 1
            self.operation.release()

    def deliver(self, row, history):
        provider = self.context.optional("notification.mail.v1")
        if provider is None:
            self.store.mail(history, "unavailable")
            return
        self.store.mail(history, "sending")
        try:
            message = f"{row['name']}\n监控内容发生变化。"
            if row["email_diff"]:
                diff = self.store.mail_difference(history)
                if "before" in diff:
                    message += f"\n变更前：{diff['before']}\n变更后：{diff['after']}"
                elif diff:
                    message += "\n" + diff["note"]
            result = provider("[网页监控] " + row["name"], message + "\n\n" + row["url"])
            state = "sent" if result == "sent" else "disabled" if result == "disabled" else "uncertain"
        except Exception:
            state = "uncertain"
        self.store.mail(history, state)

    def schedule(self):
        while not self.stopping.is_set():
            self.wake.wait(2)
            self.wake.clear()
            if self.stopping.is_set():
                return
            try:
                self.check(scheduled=True)
            except Exception:
                self.error = "后台检查异常，请停用插件后重试"

    def status(self):
        return dict(monitors=self.store.monitors(), history=self.store.history(),
                    busy=self.operation.locked() or self.requested is not None,
                    revision=self.revision, error=self.error)

    def quiesce(self):
        self.stopping.set()
        self.wake.set()

    def stop(self):
        self.quiesce()
        if self.worker:
            self.worker.join(10)
            if self.worker.is_alive():
                raise ModuleError("网页请求尚未结束，请稍后重试停止")
        if not self.operation.acquire(timeout=1):
            raise ModuleError("网页检查尚未结束")
        self.operation.release()

    @contextmanager
    def update_guard(self, minutes):
        reason = "网页检查正在执行"
        with ExitStack() as reservation:
            if self.operation.acquire(blocking=False):
                try:
                    if not self.maintenance.is_set():
                        self.maintenance.set()
                        reservation.callback(self.maintenance.clear)
                        reason = "网页检查已排队" if self.requested else ""
                        # Polls can wait out a short update; still verify storage is readable.
                        self.store.monitors()
                except Exception:
                    reason = "无法核对网页检查排期，已延迟更新"
                finally:
                    self.operation.release()
            yield reason
