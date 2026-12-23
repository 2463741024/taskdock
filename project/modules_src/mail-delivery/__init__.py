from module_runtime import Addon, ModuleError, UpdateReservation
import logging
import threading
import time
from datetime import date
from . import notifications
from .storage import Store

def create(context):
    stopping = threading.Event()
    reservation = UpdateReservation(lambda _: "")

    def protected(operation):
        @reservation.wrap
        def run(*args, **kwargs):
            if stopping.is_set():
                raise ModuleError("邮件插件正在停止")
            return operation(*args, **kwargs)
        return run

    def note(message):
        try:
            workspace = context.optional("workspace.activity.v1")
            if workspace:
                workspace(message)
                return
        except Exception:
            pass
        logging.getLogger(__name__).info("%s", message)

    store = Store(context.data, note)
    daily = notifications.DailyMail(store)

    def collect(day, providers):
        reports = []
        for key, provider in providers.items():
            try:
                value = provider(day)
                if not isinstance(value, dict) or not isinstance(value.get("items"), list):
                    raise ValueError("Invalid daily report")
                reports.append(value)
            except Exception:
                # An unavailable provider is not a declaration that today's job was skipped.
                note("签到日报提供者暂不可用，暂缓汇总")
                reports.append(dict(key=key, title=key, order=0, expected=True,
                                    completed=False, attempted=False, items=[]))
        if len({row["key"] for row in reports}) != len(reports):
            raise ValueError("签到日报提供者标识重复")
        return reports

    def daily_reports(day, *, should_stop=None):
        def halted():
            return stopping.is_set() or (should_stop and should_stop())

        config = store.delivery_mail()
        if halted() or not config.get("enabled") or not config.get("host"):
            return
        providers = context.optional_all("signin.daily-report.")
        previous = store.collection_rollover(day, providers, int(time.time()))
        result = daily.send_reports(day, collect(day, providers), should_stop=halted)
        if result in ("auth_failed", "config_failed"):
            return result
        if previous and not halted():
            old_day, keys = previous
            try:
                previous_providers = {key: providers[key] for key in keys if key in providers}
                rows = collect(old_day, previous_providers)
                complete = len(previous_providers) == len(keys) and not any(
                    row["expected"] and not row["completed"] for row in rows)
                # Give temporarily disabled participants one full business day to return.
                if not complete and (date.fromisoformat(day) - date.fromisoformat(old_day)).days >= 2:
                    rows = [row for row in rows if row["completed"] or not row["expected"]]
                    complete = True
                store.queue_daily(old_day, rows, int(time.time()), rollover=True, final=complete)
                return daily.send_reports(old_day, [], should_stop=halted)
            except Exception:
                logging.warning("上个业务日的签到报告暂时无法读取")

    def send_codes(*, should_stop=None):
        def halted():
            return stopping.is_set() or (should_stop and should_stop())

        if halted():
            return
        store.maintain(int(time.time()))
        reports = context.optional("genshin.reports.v1")
        if reports:
            for ident, report in reports():
                if halted():
                    return
                store.enqueue_report(ident, report)
        return notifications.send_redemption_mail(store, should_stop=halted)

    def send(*args, **kwargs):
        return notifications.send_mail(*args, **kwargs)

    def notify(subject, content, *, recipients=None):
        if (not isinstance(subject, str) or not 1 <= len(subject) <= 300
                or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in subject)
                or not isinstance(content, str) or not 1 <= len(content) <= 50000):
            raise ValueError("通知邮件内容无效")
        config = store.delivery_mail()
        if not config.get("host"):
            return "disabled"
        if recipients is not None:
            config = {**config, "recipients": notifications.recipient_addresses(recipients)}
        try:
            send(config, subject, content)
        except notifications.MailUncertain as exc:
            note("通知邮件：" + exc.safe_message())
            raise
        return "sent"

    def validate_recipients(value):
        return notifications.recipient_addresses(value, required=False)

    def notify_with_retry(subject, content, *, recipients=None):
        try:
            return notify(subject, content, recipients=recipients)
        except notifications.MailRejected as exc:
            return "retry" if exc.retryable else "failed"

    def event_decision(event):
        if event not in notifications.EVENTS[2:]:
            raise ValueError("通知事件无效")
        return notifications.delivery_mode(store.delivery_mail(), event, important=event != "genshin-events.new")

    def notify_event(event, subject, content, *, recipients=None):
        mode = event_decision(event)
        if mode != "send":
            return mode
        return notify_with_retry(subject, content, recipients=recipients)

    def stop():
        stopping.set()
        store.prepare_rollback()

    return Addon(quiesce=stopping.set, stop=stop, update_guard=reservation.guard,
                 capabilities={"notification.mail.v1": protected(lambda subject, content: notify(subject, content)),
                              "notification.mail.v2": protected(notify),
                              "notification.mail.v3": protected(notify_with_retry),
                              "notification.mail.event.v1": protected(notify_event),
                              "notification.mail.decision.v1": event_decision,
                              "notification.mail.validate-recipients.v1": validate_recipients}, exports={
        "settings": notifications.smtp_settings,
        "send": protected(send),
        "mail": store.mail, "save_mail": protected(store.save_mail),
        "claim_mail": protected(store.claim_mail), "finish_mail": protected(store.finish_mail),
        "claim_code_mail": protected(store.claim_code_mail), "finish_code_mail": protected(store.finish_code_mail),
        "supports_stop_check": True,
        "send_codes": protected(send_codes),
        "daily_reports": protected(daily_reports),
    })
