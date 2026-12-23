import threading
import time
from contextlib import ExitStack, contextmanager

from module_runtime import ModuleError
from .feeds import fetch, parse, read_sources
from .storage import Store


class Service:
    def __init__(self, context, reader=None):
        self.context, self.store = context, Store(context.data)
        self.reader = reader or fetch
        self.lock = threading.Lock()
        self.wake, self.stopping = threading.Event(), threading.Event()
        self.paused, self.queued, self.worker = False, None, None
        self.error = ""

    def start(self):
        self.worker = threading.Thread(target=self.run, name="feed-subscriptions", daemon=True)
        self.worker.start()

    def status(self):
        return {**self.store.records(), "feeds": self.store.feeds(), "busy": self.lock.locked() or bool(self.queued),
                "error": self.error}

    def change(self, action, data):
        if not self.lock.acquire(blocking=False):
            raise ModuleError("正在同步或发送摘要，请稍后再试")
        try:
            if self.paused or self.stopping.is_set() or self.queued:
                raise ModuleError("任务已排队、正在停止或更新")
            if action == "save":
                self.store.save(data)
            elif action == "import":
                sources = read_sources(data.get("text"), data.get("format"))
                added = self.store.import_sources(sources)
                return dict(added=added, skipped=len(sources) - added,
                            message=f"已导入 {added} 个，跳过 {len(sources) - added} 个重复地址")
            elif action == "email":
                self.store.email(data.get("enabled"))
            elif action in ("remove", "sync"):
                ident = data.get("id")
                if not isinstance(ident, str) or ident not in {r["id"] for r in self.store.feeds()}:
                    raise ValueError("订阅不存在")
                if action == "remove":
                    self.store.remove(ident)
                else:
                    self.queued = ident
            else:
                raise ValueError("未知操作")
            self.wake.set()
        finally:
            self.lock.release()

    def tick(self, now=None):
        with self.lock:
            if self.paused or self.stopping.is_set():
                return
            now = int(time.time()) if now is None else now
            requested, self.queued = self.queued, None
            rows = self.store.feeds()
            candidates = ([r for r in rows if r["id"] == requested] if requested else
                          sorted((r for r in rows if r["enabled"] and r["next_at"] <= now),
                                 key=lambda row: row["next_at"]))
            if candidates:
                row = candidates[0]
                try:
                    entries = parse(self.reader(row["url"]), row["url"])
                    self.store.record(row, entries, now)
                except ValueError as exc:
                    self.store.failure(row, now, str(exc)[:200])
                except Exception:
                    self.store.failure(row, now, "订阅读取失败")
            mail = self.store.daily(now)
            if mail:
                day, body = mail
                try:
                    send = self.context.optional("notification.mail.v1")
                    if not send:
                        state = "通道不可用"
                    else:
                        reply = send("[订阅摘要] " + day, body)
                        state = {"sent": "已发送", "disabled": "邮件未配置"}.get(reply, "待核实")
                except Exception:
                    state = "待核实"
                self.store.delivered(day, state)

    def run(self):
        while not self.stopping.is_set():
            self.wake.wait(10)
            self.wake.clear()
            if self.stopping.is_set():
                break
            try:
                self.tick()
                self.error = ""
            except Exception:
                self.error = "后台任务异常，请查看订阅状态"

    def quiesce(self):
        self.stopping.set()
        self.wake.set()

    def stop(self):
        self.quiesce()
        if self.worker:
            self.worker.join(10)
            if self.worker.is_alive():
                raise ModuleError("订阅请求尚未完成，请稍后重试停止")

    @contextmanager
    def update_guard(self, minutes):
        reason = "正在同步订阅、发送摘要或更新"
        with ExitStack() as reservation:
            if self.lock.acquire(blocking=False):
                try:
                    if not self.paused:
                        self.paused = True
                        reservation.callback(setattr, self, "paused", False)
                        reason = "订阅检查已排队" if self.queued else ""
                        self.store.feeds()
                        if not reason and self.store.digest_due(time.time(), minutes * 60):
                            reason = "订阅摘要即将生成或尚未生成"
                except Exception:
                    reason = "无法核对订阅排期，已延迟更新"
                finally:
                    self.lock.release()
            yield reason
