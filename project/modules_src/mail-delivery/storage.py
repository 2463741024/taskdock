import json
import logging
import sqlite3
import threading
import time
from plugin_storage import Database


MAX_ATTEMPTS = 5
TTL = 48 * 3600
RETENTION = 30 * 86400
QUEUES = (("signin_delivery", "state", "content"), ("redemption_update", "delivery_state", "report"))
TERMINAL = ("sent", "uncertain", "suppressed", "failed", "expired")
DAILY_SCHEMA = """CREATE TABLE IF NOT EXISTS signin_delivery (
 day TEXT, ident TEXT, state TEXT NOT NULL, attempted INTEGER NOT NULL DEFAULT 0,
 providers TEXT NOT NULL, content TEXT NOT NULL, PRIMARY KEY(day,ident));"""


class Store(Database):
    def __init__(self, directory, note):
        super().__init__(directory, DAILY_SCHEMA + """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS daily_mail (
                    day TEXT PRIMARY KEY, attempted INTEGER NOT NULL, sent INTEGER NOT NULL DEFAULT 0
                );
CREATE TABLE IF NOT EXISTS redemption_update (
                    id INTEGER PRIMARY KEY, codes TEXT NOT NULL, report TEXT,
                    attempted INTEGER NOT NULL DEFAULT 0, sent INTEGER NOT NULL DEFAULT 0
                );
CREATE TABLE IF NOT EXISTS signin_collection (
 day TEXT PRIMARY KEY, providers TEXT NOT NULL, next_check INTEGER NOT NULL DEFAULT 0);""")

        self.note = note
        self._pending_results = set()
        self._results_lock = threading.Lock()
        self.migrate_legacy(("settings", "daily_mail", "redemption_update"), settings=("smtp",),
                            encrypted={"settings": ("value",)})
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if "delivery_state" not in {row[1] for row in db.execute("PRAGMA table_info(redemption_update)")}:
                db.execute("ALTER TABLE redemption_update ADD COLUMN delivery_state TEXT NOT NULL DEFAULT 'queued'")
            db.execute("DELETE FROM redemption_update WHERE report IS NULL AND sent=0 AND attempted=0 "
                       "AND delivery_state='queued'")
            db.execute("UPDATE redemption_update SET delivery_state='sent' WHERE sent=1 AND delivery_state<>'sent'")
            now = int(time.time())
            uncertain = 0
            for table, state, _ in QUEUES:
                columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                for field in ("created_at", "attempts", "next_attempt_at", "terminal_at"):
                    if field not in columns:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {field} INTEGER NOT NULL DEFAULT 0")
                if table == "signin_delivery" and db.execute("PRAGMA table_info(signin_budget)").fetchone():
                    db.execute("""UPDATE signin_delivery AS d SET created_at=b.created_at,
                        attempts=b.attempts+(d.attempted>b.attempted),
                        next_attempt_at=CASE WHEN d.attempted=b.attempted AND d.state=b.state
                            THEN b.next_attempt_at ELSE 0 END, terminal_at=b.terminal_at
                        FROM signin_budget AS b WHERE d.day=b.day AND d.ident=b.ident""")
                    db.execute("DROP TABLE signin_budget")
                # Only explicitly retryable legacy failures can be replayed.
                uncertain += db.execute(f"""UPDATE {table} SET {state}='uncertain', next_attempt_at=0
                    WHERE {state}='sending' OR ({state}='queued' AND (attempted>0 OR attempts>0))
                       OR {state} NOT IN ('queued','retry','sent','uncertain','suppressed','failed','expired')""").rowcount
                db.execute(f"""UPDATE {table} SET created_at=CASE WHEN attempted>0 THEN attempted ELSE ? END
                               WHERE created_at=0""", (now,))
                db.execute(f"UPDATE {table} SET attempts=1 WHERE attempts=0 AND (attempted>0 OR {state}='retry')")
                db.execute(f"""UPDATE {table} SET next_attempt_at=attempted+1800
                               WHERE next_attempt_at=0 AND {state}='retry'""")
                db.execute(f"""UPDATE {table} SET terminal_at=CASE WHEN attempted>0 THEN attempted ELSE ? END
                    WHERE terminal_at=0 AND {state} IN ('sent','uncertain','suppressed','failed','expired')""", (now,))
        if uncertain:
            self.note(f"{uncertain} 条先前尝试的邮件投递待核实，请检查收件箱，不自动重发")

    def prepare_rollback(self):
        self.flush_results()
        # 1.3.13 inserts six positional values. Keep only retry metadata aside
        # while stopped; the legacy writer remains authoritative for delivery state.
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA table_info(signin_budget)").fetchone():
                return
            db.execute("""CREATE TABLE signin_budget AS SELECT day,ident,state,attempted,
                          created_at,attempts,next_attempt_at,terminal_at FROM signin_delivery""")
            db.execute("ALTER TABLE signin_delivery RENAME TO extended_delivery")
            db.execute(DAILY_SCHEMA)
            db.execute("""INSERT INTO signin_delivery(day,ident,state,attempted,providers,content)
                          SELECT day,ident,state,attempted,providers,content FROM extended_delivery""")
            db.execute("DROP TABLE extended_delivery")

    @staticmethod
    def _maintain(db, now, queue):
        table, state, body = queue
        db.execute(f"""UPDATE {table} SET {state}=CASE WHEN created_at<=? THEN 'expired' ELSE 'failed' END,
                       next_attempt_at=0, terminal_at=?
                       WHERE {state} IN ('queued','retry') AND (created_at<=? OR attempts>=?)""",
                   (now - TTL, now, now - TTL, MAX_ATTEMPTS))
        # Keep the delivery key (and main's provider list) even after payload erasure.
        db.execute(f"""UPDATE {table} SET {body}='' WHERE {body}<>'' AND terminal_at<=?
                       AND {state} IN ('sent','uncertain','suppressed','failed','expired')""", (now - RETENTION,))

    def maintain(self, now):
        self.flush_results()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            for queue in QUEUES:
                self._maintain(db, now, queue)

    def collection_rollover(self, day, providers, now):
        """Remember active providers and claim the oldest prior day ready for recheck."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT INTO signin_collection(day,providers) VALUES (?,?)
                ON CONFLICT(day) DO UPDATE SET providers=excluded.providers
                WHERE providers<>excluded.providers""", (day, json.dumps(sorted(providers))))
            previous = db.execute("SELECT day,providers FROM signin_collection WHERE day<? AND next_check<=? "
                                  "ORDER BY day LIMIT 1", (day, now)).fetchone()
            if previous:
                previous_day, keys = previous
                db.execute("UPDATE signin_collection SET next_check=? WHERE day=?", (now + 300, previous_day))
                return previous_day, json.loads(keys)

    def queue_daily(self, day, reports, now, *, rollover=False, final=False):
        completed = [row for row in reports if row["completed"] and row["attempted"]]
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if rollover:
                if not db.execute("SELECT 1 FROM signin_collection WHERE day=?", (day,)).fetchone():
                    return
                if final:
                    db.execute("DELETE FROM signin_collection WHERE day=?", (day,))
            main = db.execute("SELECT providers FROM signin_delivery WHERE day=? AND ident='main'",
                              (day,)).fetchone()
            legacy = db.execute("SELECT sent,attempted FROM daily_mail WHERE day=?", (day,)).fetchone()
            if main is None and legacy and any(legacy):
                # Older daily mail covered only MiYouShe and AI, never newly added providers.
                providers = json.dumps(["miyoushe-sign", "ai-checkin"])
                db.execute("""INSERT INTO signin_delivery(day,ident,state,attempted,providers,content,
                           created_at,attempts,terminal_at) VALUES (?,'main',?,?,?,?,?,1,?)""",
                           (day, "sent" if legacy[0] else "uncertain", now, providers, self.encrypt([]), now, now))
                main = (providers,)
            if main is None:
                if (not completed or (rollover and not final)
                        or any(row["expected"] and not row["completed"] for row in reports)):
                    return
                db.execute("""INSERT INTO signin_delivery(day,ident,state,providers,content,created_at)
                           VALUES (?,'main','queued',?,?,?)""",
                           (day, json.dumps([row["key"] for row in completed]), self.encrypt(completed), now))
            else:
                included = set(json.loads(main[0]))
                for row in completed:
                    if row["key"] not in included:
                        db.execute("""INSERT OR IGNORE INTO signin_delivery(day,ident,state,providers,content,created_at)
                                   VALUES (?,?,'queued',?,?,?)""",
                                   (day, row["key"], json.dumps([row["key"]]), self.encrypt([row]), now))

    def claim_daily(self, day, now, *, should_stop=None):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._maintain(db, now, QUEUES[0])
            row = db.execute("""SELECT d.day,d.ident,d.content FROM signin_delivery AS d
                JOIN signin_delivery AS main ON main.day=d.day AND main.ident='main'
                WHERE d.day<=? AND d.state IN ('queued','retry') AND d.next_attempt_at<=?
                  AND (d.ident='main' OR main.state IN ('sent','uncertain','suppressed','failed','expired'))
                ORDER BY (d.day=?) DESC, d.attempted,d.day,d.ident LIMIT 1""",
                             (day, now, day)).fetchone()
            if row and not (should_stop and should_stop()):
                db.execute("UPDATE signin_delivery SET state='sending',attempted=?,attempts=attempts+1,"
                           "next_attempt_at=0 WHERE day=? AND ident=?",
                           (now, row[0], row[1]))
                return row[0], row[1], self.decrypt(row[2])

    def save_result(self, key, state, claimed_at):
        # Keep only the claim identity and outcome, never a message or SMTP callback.
        receipt = (key, state, claimed_at)
        for delay in (0, 0.03, 0.09):
            if delay:
                time.sleep(delay)
            try:
                return self._write_result(*receipt)
            except sqlite3.Error:
                with self._results_lock:
                    self._pending_results.add(receipt)
        logging.warning("邮件投递结果暂未写回，将在维护时重试记录")
        return "deferred"

    def _write_result(self, key, state, claimed_at):
        finish = self.finish_daily if len(key) == 2 else self.finish_code_mail
        saved = finish(*key, state, claimed_at=claimed_at)
        # No matching claim also settles a receipt (e.g. commit succeeded before an error).
        with self._results_lock:
            self._pending_results.discard((key, state, claimed_at))
        return saved

    def flush_results(self):
        with self._results_lock:
            pending = tuple(self._pending_results)
        for receipt in pending:
            try:
                self._write_result(*receipt)
            except sqlite3.Error:
                break

    def _finish(self, queue, key, state, now, claimed_at):
        table, column, _ = queue
        daily = table == "signin_delivery"
        where = ("day=? AND ident=?" if daily else "id=?") + f" AND {column}='sending'"
        if claimed_at is not None:
            where += " AND attempted=?"
            key += (claimed_at,)
        now = int(time.time()) if now is None else now
        with self.connection() as db:
            db.execute("PRAGMA busy_timeout=100")
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(f"SELECT attempts,created_at FROM {table} WHERE {where}", key).fetchone()
            if not row:
                return
            attempts, created = row
            due = 0
            if state == "retry":
                if created + TTL <= now:
                    state = "expired"
                elif attempts >= MAX_ATTEMPTS:
                    state = "failed"
                else:
                    due = now + min(1800 * 2 ** (attempts - 1), 21600)
            elif state not in TERMINAL:
                state = "uncertain"
            sent = "" if daily else ",sent=1" if state == "sent" else ",sent=0"
            db.execute(f"UPDATE {table} SET {column}=?,next_attempt_at=?,terminal_at=?{sent} WHERE {where}",
                       (state, due, 0 if due else now, *key))
            if daily and key[1] == "main" and state == "sent":
                db.execute("INSERT OR REPLACE INTO daily_mail(day,attempted,sent) VALUES (?,0,1)", (key[0],))
            return state

    def finish_daily(self, day, ident, state, *, now=None, claimed_at=None):
        return self._finish(QUEUES[0], (day, ident), state, now, claimed_at)

    def enqueue_report(self, ident, report, *, now=None):
        with self.connection() as db:
            db.execute("INSERT OR IGNORE INTO redemption_update(id,codes,report,created_at) VALUES (?, '{}', ?, ?)",
                       (ident, report, int(time.time()) if now is None else now))

    def mail(self):
        with self.connection() as db:
            row = db.execute("SELECT value FROM settings WHERE key='smtp'").fetchone()
        return self.decrypt(row[0]) if row else {}

    def delivery_mail(self):
        from . import notifications

        config = self.mail()
        cleaned, changed = notifications.sanitize_persisted_settings(config, self.note)
        if not changed:
            return cleaned
        # The note above may write workbench logs and widen the race window, so
        # re-read under the write lock: a concurrent user save must win over cleanup.
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM settings WHERE key='smtp'").fetchone()
            current = self.decrypt(row[0]) if row else {}
            if current != config:
                return current
            self._write_mail(db, cleaned)
        return cleaned

    def _write_mail(self, db, value):
        db.execute("INSERT OR REPLACE INTO settings VALUES ('smtp', ?)", (self.encrypt(value),))
        if not value.get("enabled") or not value.get("host"):
            db.execute("DELETE FROM signin_collection")

    def save_mail(self, value):
        with self.connection() as db:
            self._write_mail(db, value)

    def claim_mail(self, day, now):
        with self.connection() as db:
            return db.execute("""
                INSERT INTO daily_mail(day, attempted) VALUES (?, ?)
                ON CONFLICT(day) DO UPDATE SET attempted=excluded.attempted
                WHERE daily_mail.sent=0 AND daily_mail.attempted <= excluded.attempted - 1800
                """, (day, now)).rowcount > 0

    def finish_mail(self, day):
        with self.connection() as db:
            db.execute("UPDATE daily_mail SET sent=1 WHERE day=?", (day,))

    def claim_code_mail(self, now, *, should_stop=None):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._maintain(db, now, QUEUES[1])
            if should_stop and should_stop():
                return
            return db.execute("""
                UPDATE redemption_update SET attempted=?,delivery_state='sending',attempts=attempts+1,next_attempt_at=0
                WHERE id=(SELECT id FROM redemption_update
                          WHERE report IS NOT NULL AND sent=0
                            AND delivery_state IN ('queued','retry') AND next_attempt_at<=?
                          ORDER BY id LIMIT 1)
                RETURNING id, report
                """, (now, now)).fetchone()

    def finish_code_mail(self, ident, state="sent", *, now=None, claimed_at=None):
        return self._finish(QUEUES[1], (ident,), state, now, claimed_at)

