import json
import logging
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass

from module_runtime import ModuleError
from plugin_storage import Database

from .client import SITE_URL, fetch_snapshot, format_utc8

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    interval INTEGER NOT NULL DEFAULT 10,
    enabled INTEGER NOT NULL DEFAULT 1,
    email INTEGER NOT NULL DEFAULT 1,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    snapshot_json TEXT,
    last_checked_at INTEGER,
    next_at INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    last_notified_key TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY,
    dedup_key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    expected_at_utc8 TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    mail TEXT NOT NULL
);
"""

DEFAULT_SETTINGS = {"interval": 10, "enabled": True, "email": True}
MIN_INTERVAL = 5
MAX_INTERVAL = 1440
MAX_IDLE_WAIT = 300
ERROR_WAIT = 5


@dataclass
class MailJob:
    notification_id: int
    dedup_key: str
    subject: str
    body: str
    sending: bool = False


def build_email(upcoming, snapshot):
    subject = "[TaskDock] Codex 普通全局重置预告：请尽快消耗剩余额度"
    expected_line = upcoming["expected_at_utc8"] or "待官方进一步公布"
    elapsed_line = snapshot.get("elapsed_text") or "暂无记录"
    avg_days = snapshot.get("avg_interval_days")
    if avg_days is not None:
        elapsed_line = f"{elapsed_line}（历史平均间隔约 {avg_days:.1f} 天）"
    lines = [
        "【重要提醒】检测到新的 Codex 普通全局重置预告，请尽快消耗当前剩余额度，避免重置覆盖拉满造成浪费。",
        "",
        f"预告类型：{upcoming['kind_label']}（{upcoming['reset_type_label']}）",
        f"预计重置时间（北京时间）：{expected_line}",
        f"距上次普通全局重置：{elapsed_line}",
    ]
    if upcoming.get("announced_at_utc8"):
        lines.append(f"预告发布时间（北京时间）：{upcoming['announced_at_utc8']}")
    if upcoming.get("text"):
        lines.append(f"原帖摘要：{upcoming['text']}")
    lines.append(f"原帖链接：{upcoming.get('source_url') or SITE_URL}")
    lines.append(f"监控来源：{SITE_URL}")

    recent = snapshot.get("recent_resets") or []
    if recent:
        lines.extend(["", "最近重置记录参考（北京时间）："])
        for item in recent[:5]:
            summary = f" - {item['text']}" if item.get("text") else ""
            lines.append(f"- {item['announced_at_utc8']} [{item['reset_type_label']}]{summary}")
    return subject, "\n".join(lines)


class Service:
    def __init__(self, context, *, fetcher=fetch_snapshot):
        self.context = context
        self.fetcher = fetcher
        self.db = Database(context.data, SCHEMA)
        with self.db.connection() as db:
            db.execute(
                "INSERT OR IGNORE INTO settings(id, interval, enabled, email, revision) VALUES (1, ?, ?, ?, 1)",
                (DEFAULT_SETTINGS["interval"], int(DEFAULT_SETTINGS["enabled"]), int(DEFAULT_SETTINGS["email"])),
            )
            db.execute("INSERT OR IGNORE INTO state(id, next_at, last_error, last_notified_key) VALUES (1, 0, '', '')")
        self.operation = threading.Lock()
        self.checking = False
        self.pending = False
        # The hub survives plugin unload and reload, unlike this module namespace.
        self.mail_slot = vars(context.hub).setdefault("_codex_reset_watch_mail_slot", threading.Lock())
        self.mail_worker = None
        self.stopping = threading.Event()
        self.wake = threading.Event()
        self.maintenance = threading.Event()
        self.worker = None
        self._last_tick_wait = None

    def start(self):
        self.worker = threading.Thread(target=self.schedule, name="codex-reset-watch", daemon=True)
        self.worker.start()

    @contextmanager
    def operation_db(self):
        try:
            with self.db.connection() as db:
                db.execute("PRAGMA busy_timeout=100")
                yield db
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise ModuleError("监控服务正忙，请稍后重试") from exc
            raise

    def status(self):
        with self.db.connection() as db:
            interval, enabled, email, revision = db.execute(
                "SELECT interval, enabled, email, revision FROM settings WHERE id=1"
            ).fetchone()
            snapshot_json, last_checked_at, next_at, last_error, last_notified_key = db.execute(
                "SELECT snapshot_json, last_checked_at, next_at, last_error, last_notified_key FROM state WHERE id=1"
            ).fetchone()
            rows = db.execute(
                """SELECT id, dedup_key, kind, expected_at_utc8, created_at, mail
                   FROM notifications ORDER BY id DESC LIMIT 20"""
            ).fetchall()
        snapshot = None
        if snapshot_json:
            try:
                snapshot = json.loads(snapshot_json)
            except ValueError:
                snapshot = None
        notifications = [
            {
                "id": row[0],
                "dedup_key": row[1],
                "kind": row[2],
                "kind_label": "定时倒计时" if row[2] == "scheduled_reset" else "重置预告",
                "expected_at_utc8": row[3],
                "created_at_ts": row[4],
                "created_at_utc8": format_utc8(row[4]),
                "mail": row[5],
            }
            for row in rows
        ]
        return {
            "settings": {
                "interval": interval,
                "enabled": bool(enabled),
                "email": bool(email),
                "revision": revision,
            },
            "snapshot": snapshot,
            "last_checked_at_ts": last_checked_at,
            "last_checked_at_utc8": format_utc8(last_checked_at) if last_checked_at else "",
            "next_at_ts": next_at or None,
            "next_at_utc8": format_utc8(next_at) if next_at else "",
            "last_error": last_error,
            "last_notified_key": last_notified_key,
            "notifications": notifications,
            "busy": self.checking or self.pending,
        }

    def change(self, action, data):
        if action not in ("save", "check"):
            raise ValueError("Unknown operation")
        if not self.operation.acquire(blocking=False):
            raise ModuleError("正在执行检查，请稍后重试")
        try:
            if self.stopping.is_set() or self.maintenance.is_set() or (action == "check" and self.pending):
                raise ModuleError("监控服务正忙，请稍后重试")
            with self.operation_db() as db:
                if action == "save":
                    interval = data.get("interval")
                    enabled = data.get("enabled")
                    email = data.get("email")
                    if (
                        set(data) != {"interval", "enabled", "email"}
                        or type(interval) is not int
                        or not MIN_INTERVAL <= interval <= MAX_INTERVAL
                        or type(enabled) is not bool
                        or type(email) is not bool
                    ):
                        raise ValueError("监控设置无效")
                    db.execute(
                        """UPDATE settings SET interval=?, enabled=?, email=?, revision=revision+1 WHERE id=1""",
                        (interval, int(enabled), int(email)),
                    )
                    db.execute("UPDATE state SET next_at=0 WHERE id=1")
                elif action == "check":
                    self.pending = True
            self.wake.set()
        finally:
            self.operation.release()

    def _wait_for_state(self, enabled, next_at, now):
        if self.stopping.is_set():
            return 0
        if self.maintenance.is_set():
            return MAX_IDLE_WAIT
        if self.pending:
            return 0
        if not enabled:
            return MAX_IDLE_WAIT
        return min(max(0, next_at - now), MAX_IDLE_WAIT)

    def next_wait_seconds(self, now=None):
        with self.operation:
            if self.stopping.is_set():
                return 0
            if self.maintenance.is_set():
                return MAX_IDLE_WAIT
            if self.checking:
                return ERROR_WAIT
            if self.pending:
                return 0
            with self.operation_db() as db:
                enabled, next_at = db.execute(
                    "SELECT s.enabled, st.next_at FROM settings s JOIN state st ON st.id=s.id WHERE s.id=1"
                ).fetchone()
            current = int(time.time()) if now is None else int(now)
            return self._wait_for_state(bool(enabled), next_at, current)

    def tick(self):
        with self.operation:
            if self.stopping.is_set():
                self._last_tick_wait = 0
                return False
            if self.maintenance.is_set():
                self._last_tick_wait = MAX_IDLE_WAIT
                return False
            if self.checking:
                self._last_tick_wait = ERROR_WAIT
                return False
            now = int(time.time())
            with self.operation_db() as db:
                interval, enabled, email, revision = db.execute(
                    "SELECT interval, enabled, email, revision FROM settings WHERE id=1"
                ).fetchone()
                (next_at,) = db.execute("SELECT next_at FROM state WHERE id=1").fetchone()
            manual = self.pending
            if manual:
                self.pending = False
            elif not enabled or next_at > now:
                self._last_tick_wait = self._wait_for_state(bool(enabled), next_at, now)
                return False
            self.checking = True

        # Network I/O strictly outside self.operation lock.
        snapshot = None
        error_text = ""
        try:
            snapshot = self.fetcher()
        except Exception as exc:
            error_text = f"拉取失败：{type(exc).__name__}"
            if str(exc):
                error_text = f"拉取失败：{str(exc)[:120]}"

        checked_at = int(time.time())
        job = None
        with self.operation:
            try:
                if self.stopping.is_set():
                    self._last_tick_wait = 0
                    return False
                if self.maintenance.is_set():
                    self._last_tick_wait = MAX_IDLE_WAIT
                    return False
                with self.operation_db() as db:
                    cur_interval, cur_enabled, cur_email, cur_revision = db.execute(
                        "SELECT interval, enabled, email, revision FROM settings WHERE id=1"
                    ).fetchone()
                    (last_notified_key,) = db.execute(
                        "SELECT last_notified_key FROM state WHERE id=1"
                    ).fetchone()
                    next_check = checked_at + cur_interval * 60
                    if error_text:
                        next_at = checked_at + min(cur_interval, MIN_INTERVAL) * 60
                        db.execute(
                            "UPDATE state SET last_checked_at=?, next_at=?, last_error=? WHERE id=1",
                            (checked_at, next_at, error_text),
                        )
                    else:
                        next_at = next_check
                        db.execute(
                            """UPDATE state SET snapshot_json=?, last_checked_at=?, next_at=?, last_error=''
                               WHERE id=1""",
                            (json.dumps(snapshot, ensure_ascii=False), checked_at, next_at),
                        )
                        upcoming = snapshot.get("upcoming")
                        should_notify = (
                            bool(cur_enabled or manual)
                            and bool(cur_email)
                            and upcoming is not None
                            and upcoming.get("reset_type") == "regular"
                            and upcoming["dedup_key"] != last_notified_key
                        )
                        if should_notify:
                            # Reserve hub mail slot while holding self.operation so update_guard cannot race in.
                            with self.mail_slot:
                                slot_free = getattr(self.context.hub, "_codex_reset_watch_job", None) is None
                                if slot_free:
                                    dedup_key = upcoming["dedup_key"]
                                    cursor = db.execute(
                                        """INSERT OR IGNORE INTO notifications(
                                               dedup_key, kind, expected_at_utc8, created_at, mail
                                           ) VALUES (?, ?, ?, ?, 'uncertain')""",
                                        (dedup_key, upcoming["kind"], upcoming.get("expected_at_utc8", ""), checked_at),
                                    )
                                    if cursor.rowcount:
                                        notification_id = cursor.lastrowid
                                        db.execute(
                                            "UPDATE state SET last_notified_key=? WHERE id=1",
                                            (dedup_key,),
                                        )
                                        db.execute("DELETE FROM notifications WHERE id <= ?", (notification_id - 200,))
                                        subject, body = build_email(upcoming, snapshot)
                                        job = MailJob(notification_id, dedup_key, subject, body)
                                        self.context.hub._codex_reset_watch_job = job
                    self._last_tick_wait = self._wait_for_state(bool(cur_enabled), next_at, checked_at)
            finally:
                self.checking = False

        if job is not None and not self.spawn_mail(job):
            with self.mail_slot:
                if getattr(self.context.hub, "_codex_reset_watch_job", None) is job:
                    self.context.hub._codex_reset_watch_job = None
            self.record_mail(job, "skipped")
        return True

    def spawn_mail(self, job):
        try:
            self.mail_worker = threading.Thread(
                target=self.deliver,
                args=(job,),
                name="codex-reset-watch-mail",
                daemon=True,
            )
            self.mail_worker.start()
            return True
        except RuntimeError:
            self.mail_worker = None
            return False

    def record_mail(self, job, result):
        with self.db.connection() as db:
            db.execute("PRAGMA busy_timeout=0")
            db.execute(
                "UPDATE notifications SET mail=? WHERE id=? AND dedup_key=? AND mail='uncertain'",
                (result, job.notification_id, job.dedup_key),
            )

    def finish_mail(self, job, result):
        for delay in (0, 0.05, 0.1, 0.2):
            if delay and self.stopping.wait(delay):
                return
            try:
                with self.operation:
                    if not self.stopping.is_set():
                        self.record_mail(job, result)
                return
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", 0)
                if (code & 0xFF) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    break
            except Exception:
                break
        logging.warning("Codex reset watch mail result could not be recorded; delivery remains uncertain")

    def deliver(self, job):
        try:
            send = self.context.optional("notification.mail.v1")
            with self.operation:
                if self.stopping.is_set() or self.maintenance.is_set():
                    return
                with self.operation_db() as db:
                    (email_enabled,) = db.execute("SELECT email FROM settings WHERE id=1").fetchone()
                if not email_enabled:
                    if not self.stopping.is_set():
                        self.record_mail(job, "skipped")
                    return
                with self.mail_slot:
                    if (
                        getattr(self.context.hub, "_codex_reset_watch_job", None) is not job
                        or job.sending
                        or self.stopping.is_set()
                    ):
                        return
                    job.sending = True
            result = self.send_mail(send, job.subject, job.body)
            if result != "uncertain":
                self.finish_mail(job, result)
        except Exception:
            logging.exception("Codex reset watch mail delivery failed unexpectedly")
        finally:
            with self.mail_slot:
                if getattr(self.context.hub, "_codex_reset_watch_job", None) is job:
                    self.context.hub._codex_reset_watch_job = None

    def send_mail(self, send, subject, body):
        if send is None:
            return "unavailable"
        try:
            result = send(subject, body)
        except ValueError as exc:
            if not getattr(exc, "uncertain", False) and isinstance(getattr(exc, "retryable", None), bool):
                return "failed"
            return "uncertain"
        except Exception:
            logging.exception("Codex reset watch SMTP provider raised unexpected error")
            return "uncertain"
        return result if result in ("sent", "disabled", "failed") else "uncertain"

    def schedule(self):
        while not self.stopping.is_set():
            self.wake.clear()
            self._last_tick_wait = None
            try:
                self.tick()
                wait = self._last_tick_wait if self._last_tick_wait is not None else self.next_wait_seconds()
            except Exception:
                logging.exception("Codex reset watch background tick failed")
                wait = ERROR_WAIT
            if self.stopping.is_set():
                break
            if wait > 0:
                self.wake.wait(wait)

    def quiesce(self):
        self.stopping.set()
        self.wake.set()

    def stop(self):
        self.quiesce()
        with self.operation:
            pass
        if self.worker is not None:
            self.worker.join(10)
            if self.worker.is_alive():
                raise ModuleError("Codex 重置监控检查仍在运行")

    @contextmanager
    def update_guard(self, minutes):
        reserved = False
        reason = "Codex 重置监控正在检查或等待执行"
        if self.operation.acquire(blocking=False):
            try:
                if (
                    not self.checking
                    and not self.pending
                    and not self.maintenance.is_set()
                    and not self.stopping.is_set()
                ):
                    with self.mail_slot:
                        busy = getattr(self.context.hub, "_codex_reset_watch_job", None) is not None
                    if busy:
                        reason = "Codex 重置监控邮件通知正在发送"
                    else:
                        self.maintenance.set()
                        reserved = True
            finally:
                self.operation.release()
        try:
            yield "" if reserved else reason
        finally:
            if reserved:
                self.maintenance.clear()
                self.wake.set()
