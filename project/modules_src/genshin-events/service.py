import threading
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime

from module_runtime import ModuleError
from .sources import Client, SourceError, TZ
from .storage import CATEGORIES, KINDS, MAX_AGE, Store

MAIL_RETRY_SECONDS = 300


def date_text(stamp):
    return datetime.fromtimestamp(stamp, TZ).strftime("%Y-%m-%d %H:%M") if stamp is not None else "时间待确认"


class Service:
    def __init__(self, context, *, client=None):
        self.context = context
        self.store = Store(context.data)
        self.stopping = threading.Event()
        self.wake = threading.Event()
        self.maintenance = threading.Event()
        self.operation = threading.Lock()
        self.client = client or Client(stopping=self.stopping,
                                       transport=getattr(context.hub, "transport", None))
        self.worker = None
        self.requested = False
        self.delivery = "尚未检查邮件通道"
        self.mail_retry_at = 0
        self.error = ""
        self.revision = 0

    def start(self):
        self.worker = threading.Thread(target=self.schedule, name="genshin-events", daemon=True)
        self.worker.start()

    def request_sync(self):
        if not self.operation.acquire(blocking=False):
            raise ModuleError("正在同步或发送通知，请稍后再试")
        try:
            if self.stopping.is_set() or self.maintenance.is_set():
                raise ModuleError("插件正在停止或更新，请稍后再试")
            if self.requested:
                raise ModuleError("正在同步或发送通知，请稍后再试")
            self.requested = True
            self.wake.set()
        finally:
            self.operation.release()

    def save_settings(self, payload):
        if not self.operation.acquire(blocking=False):
            raise ModuleError("正在同步或发送通知，请完成后再保存设置")
        try:
            if self.stopping.is_set() or self.maintenance.is_set():
                raise ModuleError("插件正在停止或更新，请稍后再试")
            recipients = None
            if isinstance(payload, dict) and "recipients" in payload:
                payload = dict(payload)
                raw = payload.pop("recipients")
                if raw == [] or isinstance(raw, str) and not raw.strip():
                    recipients = []
                else:
                    validate = self.context.optional("notification.mail.validate-recipients.v1")
                    if validate is None:
                        raise ValueError("专用收件人需要启用邮件通知 1.3.6 或更新版本")
                    recipients = validate(raw)
                    if not recipients:
                        raise ValueError("请填写有效的收件地址，或清空名单以使用默认收件人")
            settings = self.store.save_settings(payload, recipients=recipients)
            self.mail_retry_at = 0
            return settings
        finally:
            self.operation.release()

    def sync(self, *, force=False, now=None, scheduled=False):
        if not self.operation.acquire(blocking=False):
            raise ModuleError("活动任务正在运行")
        started = False
        try:
            if self.stopping.is_set() or self.maintenance.is_set():
                return
            started = True
            now = int(time.time()) if now is None else now
            config = self.store.settings()
            sources = self.store.sources()
            if scheduled:
                force, self.requested = self.requested, False
            for source, meta in sources.items():
                if self.stopping.is_set():
                    break
                if not force and (not config["auto_sync"] or meta.get("next_at", 0) > now):
                    continue
                try:
                    events, warning = self.client.fetch(source)
                    self.store.ingest(source, events, now, warning)
                except SourceError as exc:
                    if not self.stopping.is_set():
                        self.store.failure(source, now, str(exc))
            if not self.stopping.is_set():
                current = max(now, int(time.time())) if self.worker else now
                self.store.reminders(current)
                self.deliver(current)
        finally:
            if started:
                self.revision += 1
            self.operation.release()

    def deliver(self, now):
        config = self.store.settings()
        if not config["email"]:
            self.delivery = "仅记录站内通知"
            return
        if now < self.mail_retry_at:
            return
        recipients = self.store.recipients()
        event_provider = self.context.optional("notification.mail.event.v1")
        decision = self.context.optional("notification.mail.decision.v1") if event_provider else None
        provider = (event_provider or self.context.optional("notification.mail.v3")
                    or self.context.optional("notification.mail.v2" if recipients else "notification.mail.v1"))
        if provider is None:
            version = "1.3.6" if recipients else "1.2.0"
            self.delivery = f"邮件通道不可用；请安装并启用邮件通知 {version} 或更高版本"
            return
        self.delivery = "邮件通道已连接"
        events = {event["id"]: event for event in self.store.events()}
        sources = self.store.sources()
        attempts = 0
        for notice in self.store.pending():
            if self.stopping.is_set():
                break
            now = max(now, int(time.time())) if self.worker else now
            event = events.get(notice["event_id"])
            kind, ident = notice["kind"], notice["event_id"]
            end = event.get("end") if event else None
            expired = end is not None and end <= now
            if (not event or expired or kind == "new" and now - notice["at"] > 86400
                    or not config[event["category"]]
                    or not config["notify_" + kind]):
                self.store.mark(ident, kind, "skipped", "已过期或对应订阅已关闭")
                continue
            if kind != "new":
                bound = event.get(kind)
                if bound is None:
                    self.store.mark(ident, kind, "pending", "活动时间待确认")
                    continue
                due = bound if kind == "start" else bound - config["end_hours"] * 3600
                if now < due:
                    continue
                if kind == "start" and now >= due + 900:
                    self.store.mark(ident, kind, "skipped", "开始提醒时机已过")
                    continue
            if not self.store.fresh(event, now, sources):
                self.delivery = "数据已过期，待同步成功后发送"
                continue
            if attempts >= 10:
                break
            if decision:
                verdict = decision("genshin-events." + kind)
                if verdict == "deferred":
                    self.delivery = "静默期结束后检查待发提醒"
                    break
                if verdict == "suppressed":
                    self.store.mark(ident, kind, "skipped", "通知策略已过滤")
                    continue
            if not self.store.claim(ident, kind):
                continue
            attempts += 1
            subject = f"[原神活动] {KINDS[kind]}：{event['title']}"
            timing = event.get("timing")
            duration = (f"开放时间：{timing['text']}\n" if timing else
                        f"开始：{date_text(event.get('start'))}\n结束：{date_text(event.get('end'))}\n时区：UTC+8\n")
            content = (f"{event['title']}\n{CATEGORIES[event['category']]}\n\n"
                       f"{duration}\n{event['url']}\n")
            try:
                options = {"recipients": recipients} if recipients else {}
                result = (provider("genshin-events." + kind, subject, content, **options)
                          if event_provider else provider(subject, content, **options))
                if result == "suppressed":
                    self.store.mark(ident, kind, "skipped", "通知策略已过滤")
                    continue
                if result == "deferred":
                    self.delivery = "静默期结束后检查待发提醒"
                    self.store.mark(ident, kind, "pending", self.delivery)
                    break
                if result == "failed":
                    self.delivery = "邮件发送失败，不会自动重试"
                    self.store.mark(ident, kind, "failed", self.delivery)
                    break
                if result == "retry":
                    self.delivery = "邮件未投递，将自动重试；请检查 SMTP 设置"
                    self.store.mark(ident, kind, "pending", self.delivery)
                    self.mail_retry_at = now + MAIL_RETRY_SECONDS
                    break
                if result == "disabled":
                    self.store.mark(ident, kind, "pending", "SMTP 尚未配置")
                    self.delivery = "SMTP 尚未配置"
                    break
                if result != "sent":
                    raise ValueError("邮件提供者返回未知状态")
            except ModuleError:
                self.store.mark(ident, kind, "pending", "邮件通道正在停止，稍后重试")
                self.delivery = "邮件通道正在停止"
                break
            except Exception:
                # SMTP may have accepted a message before a timeout; never silently send it twice.
                self.store.mark(ident, kind, "uncertain", "发送结果不明确，请核实收件箱后手动重试")
                self.delivery = "邮件发送异常，请查看通知记录"
                continue
            self.store.mark(ident, kind, "sent")

    def schedule(self):
        first = True
        while not self.stopping.is_set():
            self.wake.wait(1 if first else 30)
            first = False
            self.wake.clear()
            if self.stopping.is_set():
                return
            try:
                self.sync(scheduled=True)
                self.error = ""
            except Exception:
                self.error = "后台任务异常，请重新同步；持续失败时停用插件后重试"

    def status(self):
        now = int(time.time())
        config = self.store.settings()
        sources = self.store.sources()
        sources = {name: {**meta, "stale": now - meta.get("last_success", 0) > MAX_AGE}
                   for name, meta in sources.items()}
        events = [{**event, "stale": not self.store.fresh(event, now, sources)}
                  for event in self.store.events() if config[event["category"]]]
        events.sort(key=lambda item: (item.get("end") is not None and item["end"] <= now,
                                     item.get("start") is None, item.get("start") or 0))
        return dict(settings=config, recipients=self.store.recipients(), sources=sources, events=events,
                    notices=self.store.notices(), busy=self.operation.locked() or self.requested,
                    delivery=self.delivery, error=self.error, now=now, revision=self.revision)

    def quiesce(self):
        self.stopping.set()
        self.wake.set()

    def stop(self):
        self.quiesce()
        if self.worker:
            self.worker.join(10)
            if self.worker.is_alive():
                raise ModuleError("活动请求尚未结束，请稍后重试停止")
        if not self.operation.acquire(timeout=1):
            raise ModuleError("活动任务尚未结束，请稍后重试停止")
        self.operation.release()

    def update_reason(self, minutes):
        if self.requested:
            return "活动同步已排队"
        config, now = self.store.settings(), time.time()
        for event in self.store.events():
            if not config[event["category"]]:
                continue
            deadlines = []
            if config["notify_start"] and event.get("start") is not None:
                deadlines.append(event["start"])
            if config["notify_end"] and event.get("end") is not None:
                deadlines.append(event["end"] - config["end_hours"] * 3600)
            if any(0 <= due - now <= minutes * 60 for due in deadlines):
                return "活动提醒即将在保护窗口内执行"
        return ""

    @contextmanager
    def update_guard(self, minutes):
        reason = "活动同步或通知发送正在执行"
        with ExitStack() as reservation:
            if self.operation.acquire(blocking=False):
                try:
                    if not self.maintenance.is_set():
                        self.maintenance.set()
                        reservation.callback(self.maintenance.clear)
                        reason = self.update_reason(minutes)
                except Exception:
                    reason = "无法核对活动排期，已延迟更新"
                finally:
                    self.operation.release()
            yield reason
