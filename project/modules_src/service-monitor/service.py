import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256

from module_runtime import ModuleError
from plugin_storage import Database

from .probe import approved_targets, probe

MAX_IDLE_WAIT = 300
ERROR_WAIT = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS targets (
    url TEXT PRIMARY KEY, config TEXT NOT NULL, next_at INTEGER NOT NULL DEFAULT 0,
    state TEXT, binding TEXT
);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY, url TEXT NOT NULL REFERENCES targets(url) ON DELETE CASCADE,
    checked_at INTEGER NOT NULL, state TEXT NOT NULL, http_status INTEGER,
    expires_at INTEGER, mail TEXT
);
"""


@dataclass
class Notification:
    url: str
    binding: str
    revision: str
    history_id: int
    state: str
    sending: bool = False


class Service:
    def __init__(self, context, *, allowlist=None, check_endpoint=probe):
        self.context = context
        raw = os.environ.get("TASKDOCK_SERVICE_MONITOR_TARGETS", "{}") if allowlist is None else allowlist
        self.targets = approved_targets(raw)
        self.check_endpoint = check_endpoint
        self.db = Database(context.data, SCHEMA)
        self.bindings = {
            url: sha256(endpoint.address.packed).hexdigest()
            for url, endpoint in self.targets.items()
        }
        with self.db.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            columns = {column[1] for column in db.execute("PRAGMA table_info(targets)")}
            if "binding" not in columns:
                db.execute("ALTER TABLE targets ADD COLUMN binding TEXT")
            if "revision" not in columns:
                db.execute("ALTER TABLE targets ADD COLUMN revision TEXT NOT NULL DEFAULT ''")
            for (url,) in db.execute("SELECT url FROM targets").fetchall():
                binding = self.bindings.get(url)
                db.execute("""UPDATE targets SET binding=?, revision=?, state=NULL, next_at=0
                              WHERE url=? AND (binding IS NOT ? OR binding IS NULL)""",
                           (binding, uuid.uuid4().hex, url, binding))
        self.operation = threading.Lock()
        self.checking = False
        # The hub survives plugin unload and reload, unlike this module namespace.
        self.mail_slot = vars(context.hub).setdefault("_service_monitor_mail_slot", threading.Lock())
        self.mail_worker = None
        self.stopping = threading.Event()
        self.wake = threading.Event()
        self.maintenance = threading.Event()
        self.pending = None
        self.worker = None
        self.error = ""
        self._last_tick_wait = None

    def start(self):
        self.worker = threading.Thread(target=self.schedule, name="service-monitor", daemon=True)
        self.worker.start()

    @contextmanager
    def operation_db(self):
        # Never spend the shutdown budget waiting for SQLite while holding operation.
        try:
            with self.db.connection() as db:
                db.execute("PRAGMA busy_timeout=100")
                yield db
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise ModuleError("The monitor is busy") from exc
            raise

    def status(self):
        with self.db.connection() as db:
            monitors = [
                dict(url=url, **json.loads(config), next_at=next_at or None, state=state,
                     approved=url in self.targets)
                for url, config, next_at, state in db.execute(
                    "SELECT url, config, next_at, state FROM targets ORDER BY url")
            ]
            cursor = db.execute("""SELECT url, checked_at, state, http_status, expires_at, mail
                                   FROM history ORDER BY id DESC LIMIT 200""")
            columns = [column[0] for column in cursor.description]
            history = [dict(zip(columns, row)) for row in cursor]
        return dict(approved=sorted(self.targets), monitors=monitors, history=history,
                    busy=self.checking or self.pending is not None, error=self.error)

    def change(self, action, data):
        url = data.get("url")
        if not isinstance(url, str) or len(url) > 400:
            raise ValueError("Select a target")
        if not self.operation.acquire(blocking=False):
            raise ModuleError("A check is running")
        try:
            if self.stopping.is_set() or self.maintenance.is_set() or (action == "check" and self.pending is not None):
                raise ModuleError("The monitor is busy")
            if action != "remove" and url not in self.targets:
                raise ValueError("Target is not deployment-approved")
            with self.operation_db() as db:
                if action == "save":
                    config = {key: data.get(key) for key in ("interval", "warning_days", "enabled", "email")}
                    if (set(data) != {"url", *config} or type(config["interval"]) is not int
                            or not 5 <= config["interval"] <= 10080
                            or type(config["warning_days"]) is not int or not 1 <= config["warning_days"] <= 90
                            or type(config["enabled"]) is not bool or type(config["email"]) is not bool):
                        raise ValueError("Invalid monitor settings")
                    db.execute("""INSERT INTO targets(url, config, binding, revision) VALUES (?, ?, ?, ?)
                                  ON CONFLICT(url) DO UPDATE SET config=excluded.config,
                                  binding=excluded.binding, revision=excluded.revision,
                                  next_at=CASE WHEN targets.config=excluded.config THEN next_at ELSE 0 END""",
                               (url, json.dumps(config), self.bindings[url], uuid.uuid4().hex))
                elif action == "remove":
                    db.execute("DELETE FROM targets WHERE url=?", (url,))
                    if self.pending == url:
                        self.pending = None
                elif action == "check":
                    if not db.execute("SELECT 1 FROM targets WHERE url=?", (url,)).fetchone():
                        raise ValueError("Save the target before checking")
                    self.pending = url
            self.wake.set()
        finally:
            self.operation.release()

    def _wait_for_rows(self, rows, now):
        if self.stopping.is_set():
            return 0
        if self.maintenance.is_set():
            return MAX_IDLE_WAIT
        if self.pending is not None:
            return 0
        earliest = None
        for url, config, next_at, binding in rows:
            if url not in self.targets or self.bindings.get(url) != binding:
                continue
            if not json.loads(config).get("enabled"):
                continue
            earliest = next_at if earliest is None else min(earliest, next_at)
        if earliest is None:
            return MAX_IDLE_WAIT
        return min(max(0, earliest - now), MAX_IDLE_WAIT)

    def next_wait_seconds(self, now=None):
        with self.operation:
            if self.stopping.is_set():
                return 0
            if self.maintenance.is_set():
                return MAX_IDLE_WAIT
            if self.checking:
                return ERROR_WAIT
            if self.pending is not None:
                return 0
            with self.operation_db() as db:
                rows = db.execute("SELECT url, config, next_at, binding FROM targets").fetchall()
            current = int(time.time()) if now is None else int(now)
            return self._wait_for_rows(rows, current)

    def tick(self):
        with self.operation:
            if self.stopping.is_set():
                self._last_tick_wait = 0
                return
            if self.maintenance.is_set():
                self._last_tick_wait = MAX_IDLE_WAIT
                return
            if self.checking:
                self._last_tick_wait = ERROR_WAIT
                return
            now = int(time.time())
            with self.operation_db() as db:
                rows = db.execute("""SELECT url, config, next_at, state, binding, revision
                                     FROM targets ORDER BY next_at, url""").fetchall()
            manual, self.pending = self.pending, None
            due = []
            for url, config, next_at, previous, binding, revision in rows:
                endpoint = self.targets.get(url)
                if endpoint is None or self.bindings[url] != binding:
                    continue
                settings = json.loads(config)
                if manual is not None:
                    if manual != url:
                        continue
                elif not settings["enabled"] or next_at > now:
                    continue
                due.append((url, config, previous, binding, revision, endpoint, settings))
            if not due:
                self.error = ""
                self._last_tick_wait = self._wait_for_rows(
                    [(url, config, next_at, binding) for url, config, next_at, _, binding, _ in rows],
                    now,
                )
                return
            self.checking = True
        try:
            for url, config, previous, binding, revision, endpoint, settings in due:
                if self.stopping.is_set():
                    break
                result = self.check_endpoint(endpoint, settings["warning_days"])
                with self.operation:
                    if self.stopping.is_set() or self.maintenance.is_set():
                        break
                    if self.targets.get(url) == endpoint and self.bindings.get(url) == binding:
                        self.record(url, config, previous, binding, revision, result)
            self.error = ""
        finally:
            with self.operation:
                self.checking = False

    def record(self, url, config, previous, binding, revision, result):
        settings = json.loads(config)
        state, status, expiry = result
        checked = int(time.time())
        notify = (settings["enabled"] is True and settings["email"] is True
                  and state != previous and (previous is not None or state != "healthy"))
        with self.operation_db() as db:
            if not db.execute("""UPDATE targets SET state=?, next_at=?
                                 WHERE url=? AND binding=? AND revision=? AND config=? AND state IS ?""",
                              (state, checked + settings["interval"] * 60, url,
                               binding, revision, config, previous)).rowcount:
                return
            history_id = db.execute(
                """INSERT INTO history(url, checked_at, state, http_status, expires_at, mail)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (url, checked, state, status, expiry, "uncertain" if notify else None)).lastrowid
            db.execute("DELETE FROM history WHERE id <= ?", (history_id - 1000,))
        if notify:
            job = Notification(url, binding, revision, history_id, state)
            if not self.start_mail(job):
                self.record_mail(job, "skipped")

    def start_mail(self, job):
        with self.mail_slot:
            if getattr(self.context.hub, "_service_monitor_job", None) is not None:
                return False
            self.context.hub._service_monitor_job = job
        try:
            self.mail_worker = threading.Thread(
                target=self.deliver, args=(job,), name="service-monitor-mail", daemon=True)
            self.mail_worker.start()
            return True
        except RuntimeError:
            self.mail_worker = None
            with self.mail_slot:
                self.context.hub._service_monitor_job = None
            return False

    def record_mail(self, job, result):
        with self.db.connection() as db:
            # Mail bookkeeping must not hold up quiesce on a locked database.
            db.execute("PRAGMA busy_timeout=0")
            db.execute("""UPDATE history SET mail=? WHERE id=? AND url=? AND state=? AND mail='uncertain'
                          AND EXISTS (SELECT 1 FROM targets WHERE url=? AND binding=? AND revision=?)""",
                       (result, job.history_id, job.url, job.state, job.url, job.binding, job.revision))

    def finish_mail(self, job, result):
        # The provider has already returned. Only retry the conditional local write.
        for delay in (0, .05, .1, .2):
            if delay and self.stopping.wait(delay):
                return
            try:
                with self.operation:
                    if not self.stopping.is_set():
                        self.record_mail(job, result)
                return
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", 0)
                if (code & 0xff) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    break
            except Exception:
                break
        logging.warning("Service monitor mail result could not be recorded; delivery remains uncertain")

    def deliver(self, job):
        try:
            send = self.context.optional("notification.mail.v1")
            with self.operation:
                if (self.stopping.is_set() or self.maintenance.is_set() or job.url not in self.targets
                        or self.bindings.get(job.url) != job.binding):
                    return
                with self.operation_db() as db:
                    # Same-state checks preserve the transition; leaving and returning does not.
                    row = db.execute("""SELECT t.config FROM targets t JOIN history h ON h.url=t.url
                                        WHERE t.url=? AND t.binding=? AND t.revision=? AND h.id=?
                                        AND h.state=? AND h.mail='uncertain' AND t.state=h.state
                                        AND NOT EXISTS (
                                            SELECT 1 FROM history newer WHERE newer.url=h.url
                                            AND newer.id>h.id AND newer.state<>h.state)""",
                                     (job.url, job.binding, job.revision, job.history_id, job.state)).fetchone()
                config = json.loads(row[0]) if row else {}
                if config.get("enabled") is not True or config.get("email") is not True:
                    if not self.stopping.is_set():
                        self.record_mail(job, "skipped")
                    return
                with self.mail_slot:
                    if self.context.hub._service_monitor_job is not job or job.sending or self.stopping.is_set():
                        return
                    job.sending = True
            result = self.send_mail(send, job.state)
            if result != "uncertain":
                self.finish_mail(job, result)
        except Exception:
            # The history already records an unresolved attempt.
            pass
        finally:
            with self.mail_slot:
                if self.context.hub._service_monitor_job is job:
                    self.context.hub._service_monitor_job = None

    def send_mail(self, send, state):
        if send is None:
            return "unavailable"
        try:
            result = send("[TaskDock] Service monitor status changed",
                          f"Status: {state.replace('_', ' ')}. View the target in TaskDock.")
        except ValueError as exc:
            # v1 MailRejected exposes a boolean retryable flag; neither case is replayed here.
            if not getattr(exc, "uncertain", False) and isinstance(getattr(exc, "retryable", None), bool):
                return "failed"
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
                self.error = "Background check failed"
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
        # Drain local commits already in progress, never provider lookup or SMTP.
        with self.operation:
            pass
        if self.worker is not None:
            self.worker.join(10)
            if self.worker.is_alive():
                raise ModuleError("A service check is still running")

    @contextmanager
    def update_guard(self, minutes):
        reserved = False
        reason = "A service check is running or queued"
        if self.operation.acquire(blocking=False):
            try:
                if not self.checking and self.pending is None and not self.maintenance.is_set() and not self.stopping.is_set():
                    with self.mail_slot:
                        busy = getattr(self.context.hub, "_service_monitor_job", None) is not None
                    if busy:
                        reason = "A service monitor notification is still running"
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
