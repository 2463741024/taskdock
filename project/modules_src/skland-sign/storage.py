import errno
import json
import os
import re
import uuid
from contextlib import contextmanager

from module_runtime import ModuleError
from plugin_storage import Database, private_file, safe_path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

DEFAULTS = dict(auto=False, time="08:00", jitter_minutes=30, arknights=True, endfield=True, email=False)
TARGET = "day=? AND account=? AND game=? AND uid=? AND server=?"
UNCERTAIN = "签到结果未能保存，请核实游戏签到状态；不会自动重试"


SCHEMA = """
CREATE TABLE IF NOT EXISTS config (id INTEGER PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS daily_run (day TEXT PRIMARY KEY, state TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS automatic_retry (day TEXT PRIMARY KEY, due REAL, used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS retry_target (
 day TEXT, account TEXT, game TEXT, uid TEXT, server TEXT, PRIMARY KEY(day,account,game,uid,server));
CREATE TABLE IF NOT EXISTS result (
 day TEXT, account TEXT, game TEXT, uid TEXT, server TEXT, at INTEGER,
 label TEXT, state TEXT, detail TEXT, mail TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(day,account,game,uid,server));
"""


class LeaseBusy(ModuleError):
    pass


class Store(Database):
    def __init__(self, directory):
        directory = safe_path(directory, directory)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = safe_path(directory, directory / "state.sqlite3")
        with self.lease():
            super().__init__(directory, SCHEMA, filename=self.path.name)
            self._recover()

    @contextmanager
    def lease(self):
        # Keep the same inode across owners. Closing the descriptor also releases a crashed owner's lock.
        with private_file(self.path.with_name(self.path.name + ".lock"), create=True) as fd:
            try:
                if os.name == "nt":
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                raise LeaseBusy("签到正在执行，请稍后再试") from exc
            try:
                yield
            finally:
                if os.name == "nt":
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)

    def _recover(self):
        with self.connection() as db:
            db.execute("INSERT OR IGNORE INTO config VALUES (2,?)", (str(uuid.uuid4()),))
            self.schedule_id = db.execute("SELECT value FROM config WHERE id=2").fetchone()[0]
            db.execute("""DELETE FROM retry_target WHERE (day,account,game,uid,server) IN
                          (SELECT day,account,game,uid,server FROM result WHERE state='running')""")
            db.execute("UPDATE result SET state='uncertain', detail='执行期间服务中断，请核实游戏签到状态' WHERE state='running'")
            db.execute("UPDATE result SET mail='uncertain' WHERE mail='sending'")
            db.execute("UPDATE daily_run SET state='interrupted' WHERE state='running'")

    def run_state(self, day, state=None):
        with self.connection() as db:
            if state is not None:
                db.execute("INSERT OR REPLACE INTO daily_run VALUES (?,?)", (day, state))
            row = db.execute("SELECT state FROM daily_run WHERE day=?", (day,)).fetchone()
            return row[0] if row else ""

    def interrupt(self, day):
        with self.connection() as db:
            db.execute("PRAGMA busy_timeout=100")
            self._interrupt(db, day)

    @staticmethod
    def _interrupt(db, day):
        db.execute("UPDATE daily_run SET state='interrupted' WHERE day=? AND state='running'", (day,))

    def day_results(self, day):
        with self.connection() as db:
            db.row_factory = __import__("sqlite3").Row
            return [dict(row) for row in db.execute(
                "SELECT * FROM result WHERE day=? ORDER BY account,game,uid,server", (day,))]

    def settings(self):
        with self.connection() as db:
            row = db.execute("SELECT value FROM config WHERE id=1").fetchone()
            jitter = db.execute("SELECT value FROM config WHERE id=3").fetchone()
        settings = {**DEFAULTS, **(json.loads(row[0]) if row else {})}
        if jitter:
            settings["jitter_minutes"] = json.loads(jitter[0])
        return settings

    def save_settings(self, value):
        if isinstance(value, dict):
            value = dict(value)
            value.setdefault("jitter_minutes", self.settings()["jitter_minutes"])
        if (not isinstance(value, dict) or set(value) != set(DEFAULTS)
                or any(type(value[key]) is not bool for key in ("auto", "arknights", "endfield", "email"))
                or type(value["jitter_minutes"]) is not int or not 0 <= value["jitter_minutes"] <= 120
                or not isinstance(value["time"], str)
                or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value["time"])):
            raise ValueError("签到设置无效")
        with self.connection() as db:
            # Keep the old settings payload readable by skland-sign 1.0.0.
            jitter = value.pop("jitter_minutes")
            db.execute("INSERT OR REPLACE INTO config VALUES (1,?)", (json.dumps(value),))
            db.execute("INSERT OR REPLACE INTO config VALUES (3,?)", (json.dumps(jitter),))

    def claim(self, day, account, role, now, label, retry=False, *, automatic_retry=False, consume_retry=False):
        key = (day, account, role["game"], role["uid"], role["server"])
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT state FROM result WHERE " + TARGET, key).fetchone()
            if automatic_retry:
                if not old or old[0] != "failed" or not db.execute(
                        "SELECT 1 FROM retry_target WHERE " + TARGET, key).fetchone():
                    return False
                if consume_retry and not db.execute(
                        "UPDATE automatic_retry SET used=1 WHERE day=? AND used=0 AND due<=?", (day, now)).rowcount:
                    return False
            elif old and (not retry or old[0] in ("success", "already", "running")):
                return False
            # Commit the retry allowance together with the first target's durable claim.
            db.execute("INSERT OR REPLACE INTO result VALUES (?,?,?,?,?,?,?,?,?,'')",
                       (*key, int(now), label, "running", ""))
            self._retry_target(db, key, False)
            db.execute("DELETE FROM result WHERE day < date(?, '-90 days')", (day,))
        return True

    def finish(self, key, state, detail, *, eligible=False, due=None):
        with self.connection() as db:
            db.execute("PRAGMA busy_timeout=250")
            if not db.execute("UPDATE result SET state=?,detail=? WHERE state='running' AND " + TARGET,
                              (state, detail, *key)).rowcount:
                return
            eligible = eligible and state == "failed" and due is not None
            self._retry_target(db, key, eligible)
            if eligible:
                self._plan_retry(db, key[0], due)

    def mark_uncertain(self, key):
        # A late exception may follow a successful commit. Never rewrite a terminal row.
        with self.connection() as db:
            db.execute("PRAGMA busy_timeout=100")
            if db.execute("UPDATE result SET state='uncertain',detail=? WHERE state='running' AND " + TARGET,
                          (UNCERTAIN, *key)).rowcount:
                self._retry_target(db, key, False)
            self._interrupt(db, key[0])

    @staticmethod
    def _retry_target(db, key, eligible):
        db.execute("DELETE FROM retry_target WHERE " + TARGET, key)
        if eligible:
            db.execute("INSERT INTO retry_target VALUES (?,?,?,?,?)", key)

    def retry_target(self, key, eligible=None):
        with self.connection() as db:
            if eligible is not None:
                self._retry_target(db, key, eligible)
            return db.execute("SELECT 1 FROM retry_target WHERE " + TARGET, key).fetchone() is not None

    def prune_retry_targets(self, day, enabled):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            targets = set(db.execute(
                "SELECT day,account,game,uid,server FROM retry_target WHERE day=?", (day,)))
            db.executemany("DELETE FROM retry_target WHERE " + TARGET, targets - enabled)
            return targets & enabled

    def retry_due(self, day):
        return self.retry_status(day)[0]

    def retry_status(self, day):
        with self.connection() as db:
            row = db.execute("""SELECT due, used, EXISTS (
                SELECT 1 FROM retry_target JOIN result USING(day, account, game, uid, server)
                WHERE day=? AND state='failed')
                FROM automatic_retry WHERE day=? AND due IS NOT NULL""", (day, day)).fetchone()
        if not row:
            return None, False
        due, used, has_targets = row
        return (due if has_targets and not used else None), bool(used)

    @staticmethod
    def _plan_retry(db, day, due):
        db.execute("""INSERT OR IGNORE INTO automatic_retry(day,due)
            SELECT ?,? WHERE EXISTS (SELECT 1 FROM retry_target WHERE day=?)""", (day, due, day))

    def plan_retry(self, day, due):
        with self.connection() as db:
            self._plan_retry(db, day, due)

    def mail(self, keys, state):
        with self.connection() as db:
            db.executemany("UPDATE result SET mail=? WHERE day=? AND account=? AND game=? AND uid=? AND server=?",
                           [(state, *key) for key in keys])

    def results(self):
        with self.connection() as db:
            db.row_factory = __import__("sqlite3").Row
            return [dict(row) for row in db.execute("SELECT * FROM result ORDER BY at DESC,account,game LIMIT 300")]
