import threading
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime

from module_runtime import ModuleError
from .sources import Client, GAMES, PLATFORM_GAMES, TZ
from .storage import DEFAULT_LEAD_HOURS, MAX_AGE, Store

MAIL_RETRY_SECONDS = 300


def date_text(stamp):
    return datetime.fromtimestamp(stamp, TZ).strftime("%Y-%m-%d %H:%M") if stamp is not None else "时间待确认"


class Service:
    def __init__(self, context, client=None):
        self.context, self.store = context, Store(context.data)
        self.lock = threading.Lock()
        self.stopping, self.wake = threading.Event(), threading.Event()
        self.paused, self.queued, self.worker = False, False, None
        self.remaining, self.generation, self.completed = [], 0, 0
        self.client = client or Client(transport=getattr(context.hub, "transport", None), stopping=self.stopping)
        self.error, self.revision = "", 0
        self.mail_retry_at, self.mail_status = 0, ""

    def start(self):
        self.worker = threading.Thread(target=self.run, name="game-updates", daemon=True)
        self.worker.start()

    def change(self, value=None, *, platform=None):
        games = PLATFORM_GAMES[platform] if platform else GAMES
        if value is not None and platform and not value.keys() <= {*games, "email", "lead_hours", "recipients"}:
            raise ValueError("只能修改当前平台的游戏订阅")
        if not self.lock.acquire(blocking=False):
            raise ModuleError("正在检查公告或发送提醒，请完成后再试")
        try:
            if self.paused or self.stopping.is_set() or self.queued or self.remaining:
                raise ModuleError("任务已排队、正在停止或更新")
            if value is None:
                self.queued = True
                self.generation += 1
                config = self.store.settings()
                self.remaining = [game for game in games if config[game]]
            else:
                recipients = None
                if "recipients" in value:
                    value = dict(value)
                    raw = value.pop("recipients")
                    if raw == [] or isinstance(raw, str) and not raw.strip():
                        recipients = []
                    else:
                        validate = self.context.optional("notification.mail.validate-recipients.v1")
                        if validate is None:
                            raise ValueError("专用收件人需要启用邮件通知 1.3.6 或更新版本")
                        recipients = validate(raw)
                        if not recipients:
                            raise ValueError("请填写有效的收件地址，或清空名单以使用默认收件人")
                self.store.save_settings(value, partial=platform is not None, recipients=recipients)
                self.mail_retry_at, self.mail_status = 0, ""
            self.wake.set()
            return self.generation
        finally:
            self.lock.release()

    def tick(self, now=None):
        with self.lock:
            if self.paused or self.stopping.is_set():
                return
            now = int(time.time()) if now is None else now
            self.queued = False
            config, sources = self.store.settings(), self.store.sources()
            # Bound each tick to one source so stop/update never waits for all eight.
            candidates = self.remaining[:1] or sorted(
                (game for game in GAMES if config[game] and sources[game]["next_at"] <= now),
                key=lambda game: sources[game]["next_at"])
            if candidates:
                game = candidates[0]
                try:
                    items, warning = self.client.fetch(game)
                    if not self.stopping.is_set():
                        self.store.ingest(game, items, now, warning)
                except Exception as exc:
                    if not self.stopping.is_set():
                        from .sources import SourceError
                        self.store.source(game, now, error=str(exc) if isinstance(exc, SourceError)
                                          else "公告解析失败，保留已有排期")
                if game in self.remaining:
                    self.remaining.remove(game)
            if not self.remaining:
                self.completed = self.generation
            if not self.stopping.is_set():
                # Wall time after a slow fetch must be used for real sends.
                current = max(now, int(time.time())) if self.worker else now
                self.store.remind(current)
                self.deliver(current)
            self.revision += 1

    def deliver(self, now):
        config, sources = self.store.settings(), self.store.sources()
        recipients = self.store.recipients() if config["email"] else []
        provider = None
        event_provider = None
        decision = None
        if config["email"] and now >= self.mail_retry_at:
            event_provider = self.context.optional("notification.mail.event.v1")
            if event_provider:
                decision = self.context.optional("notification.mail.decision.v1")
            provider = (event_provider or self.context.optional("notification.mail.v3")
                        or self.context.optional("notification.mail.v2" if recipients else "notification.mail.v1"))
            self.mail_status = "" if provider else "邮件通道不可用，请启用邮件通知"
        for item in self.store.releases():
            if item["mail"] != "pending" or self.stopping.is_set():
                continue
            now = max(now, int(time.time())) if self.worker else now
            if (not config[item["game"]] or not config["email"] or item["start"] is None
                    or item["start"] <= now):
                self.store.mail_state(item["id"], "已取消")
                continue
            hours = item.get("lead_hours", DEFAULT_LEAD_HOURS)
            if now < item["start"] - hours * 3600:
                continue
            meta = sources[item["game"]]
            if (meta["error"] or now - meta["last_success"] > MAX_AGE
                    or now - item.get("verified_at", item["seen_at"]) > MAX_AGE):
                continue
            if provider is None:
                break
            if decision:
                verdict = decision("game-updates.release")
                if verdict == "deferred":
                    self.mail_status = "静默期结束后检查待发提醒"
                    break
                if verdict == "suppressed":
                    self.store.mail_state(item["id"], "已取消")
                    continue
            self.store.mail_state(item["id"], "sending")
            game = GAMES[item["game"]]
            body = (f"{game}\n{item['title']}\n\n"
                    f"版本更新：{date_text(item['start'])}（UTC+8）\n"
                    f"提醒时间：{date_text(now)}\n"
                    + (f"已不足设定的提前时间（{hours} 小时），现补充提醒。\n"
                       if item["late"] else f"更新前{hours}小时提醒\n")
                    + f"\n官方时间：{item['evidence']}\n{item['url']}\n")
            try:
                options = {"recipients": recipients} if recipients else {}
                args = (f"[游戏版本提醒] {game} 即将更新", body)
                reply = provider("game-updates.release", *args, **options) if event_provider else provider(*args, **options)
                state = {"sent": "已发送", "failed": "发送失败", "disabled": "pending", "retry": "pending",
                         "deferred": "pending", "suppressed": "已取消"}.get(reply, "待核实")
            except ModuleError:
                reply = "stopping"
                state = "pending"
            except Exception:
                reply = None
                state = "待核实"
            self.store.mail_state(item["id"], state)
            if reply == "failed":
                self.mail_status = "邮件发送失败，不会自动重试"
                break
            if state == "pending":
                if reply == "retry":
                    self.mail_retry_at = now + MAIL_RETRY_SECONDS
                    self.mail_status = "邮件未投递，将自动重试；请检查 SMTP 设置"
                elif reply == "disabled":
                    self.mail_status = "SMTP 尚未配置"
                elif reply == "deferred":
                    self.mail_status = "静默期结束后检查待发提醒"
                break

    def status(self, *, platform=None):
        keys = PLATFORM_GAMES[platform] if platform else GAMES
        config, hours = self.store.configuration()
        sources = self.store.sources()
        recipients = self.store.recipients()
        warning = self.mail_status if config["email"] else ""
        if (config["email"] and recipients and not self.context.optional("notification.mail.v3")
                and not self.context.optional("notification.mail.v2")):
            warning = "专用收件人暂不可用；请启用邮件通知 1.3.6 或更新版本"
        return dict(settings={key: config[key] for key in (*keys, "email")}, lead_hours=hours,
                    recipients=recipients, mail_warning=warning,
                    games={key: GAMES[key] for key in keys}, sources={key: sources[key] for key in keys},
                    releases=sorted((r for r in self.store.releases() if r["game"] in keys),
                                    key=lambda r: r["start"] or 0, reverse=True),
                    busy=self.lock.locked() or self.queued or bool(self.remaining), error=self.error,
                    sync_generation=self.generation, sync_completed=self.completed,
                    revision=self.revision, now=int(time.time()))

    def run(self):
        while not self.stopping.is_set():
            self.wake.wait(5)
            self.wake.clear()
            if self.stopping.is_set():
                return
            try:
                self.tick()
                self.error = ""
            except Exception:
                self.error = "后台任务异常，请重新检查公告"

    def quiesce(self):
        self.stopping.set()
        self.wake.set()

    def stop(self):
        self.quiesce()
        if self.worker:
            self.worker.join(10)
            if self.worker.is_alive():
                raise ModuleError("公告请求尚未结束，请稍后重试停止")
        if not self.lock.acquire(timeout=1):
            raise ModuleError("提醒任务尚未结束，请稍后重试停止")
        self.lock.release()

    @contextmanager
    def update_guard(self, minutes):
        reason = "正在检查公告、发送提醒或更新"
        with ExitStack() as reservation:
            if self.lock.acquire(blocking=False):
                try:
                    if not self.paused:
                        self.paused = True
                        reservation.callback(setattr, self, "paused", False)
                        now = time.time()
                        config, hours = self.store.configuration()
                        deadlines = [meta["next_at"] for game, meta in self.store.sources().items() if config[game]]
                        deadlines += [r["start"] - hours * 3600 for r in self.store.releases()
                                      if config[r["game"]] and r["state"] == "waiting" and r["start"]]
                        reason = ("公告检查或提醒即将执行" if self.queued or self.remaining or
                                  any(0 <= stamp - now <= minutes * 60 for stamp in deadlines) else "")
                except Exception:
                    reason = "无法核对版本提醒排期"
                finally:
                    self.lock.release()
            yield reason
