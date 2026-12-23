import json
import sqlite3
from plugin_storage import Database

DEFAULTS = dict(auto=False, email=False, interval=15, before_minutes=30)
NOTE_COLUMNS = "key,label,region,uid,current,maximum,full_at,at,error,mail"
NOTE_SCHEMA = """key TEXT PRIMARY KEY, label TEXT, region TEXT, uid TEXT,
 current INTEGER, maximum INTEGER, full_at INTEGER, at INTEGER, error TEXT DEFAULT '',
 mail TEXT DEFAULT 'pending'"""


def validate(value):
    if not isinstance(value, dict) or set(value) != set(DEFAULTS):
        raise ValueError("便笺设置格式无效")
    if any(type(value[key]) is not bool for key in ("auto", "email")):
        raise ValueError("开关值无效")
    if type(value["interval"]) is not int or not 15 <= value["interval"] <= 1440:
        raise ValueError("检查间隔须为 15 至 1440 分钟")
    if type(value["before_minutes"]) is not int or not 0 <= value["before_minutes"] <= 360:
        raise ValueError("提前提醒须为 0 至 360 分钟")
    return dict(value)


class Store(Database):
    def __init__(self, directory):
        super().__init__(directory, f"""
CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS notes({NOTE_SCHEMA});
CREATE TABLE IF NOT EXISTS other_notes({NOTE_SCHEMA}, game TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS note_retries(
 key TEXT PRIMARY KEY, retcode INTEGER, failures INTEGER NOT NULL DEFAULT 0,
 next_retry_at INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS meta(id INTEGER PRIMARY KEY, checked INTEGER DEFAULT 0);
INSERT OR IGNORE INTO meta(id) VALUES (1);
""")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if "game" in {column[1] for column in db.execute("PRAGMA table_info(notes)")}:
                # Restore the exact legacy column layout for positional writes after rollback.
                db.execute("ALTER TABLE notes RENAME TO candidate_notes")
                db.execute(f"CREATE TABLE notes({NOTE_SCHEMA})")
                db.execute(f"""INSERT INTO notes({NOTE_COLUMNS})
                    SELECT {NOTE_COLUMNS} FROM candidate_notes WHERE game='hk4e_cn'""")
                db.execute(f"""INSERT INTO other_notes({NOTE_COLUMNS},game)
                    SELECT {NOTE_COLUMNS},game FROM candidate_notes WHERE game!='hk4e_cn'""")
                db.execute("DROP TABLE candidate_notes")
            db.execute("UPDATE notes SET mail='uncertain' WHERE mail='sending'")

    def settings(self):
        with self.connection() as db:
            row = db.execute("SELECT value FROM settings WHERE id=1").fetchone()
        return {**DEFAULTS, **json.loads(row[0])} if row else dict(DEFAULTS)

    def save(self, value):
        value = validate(value)
        with self.connection() as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES(1,?)", (json.dumps(value),))

    def rows(self):
        with self.connection() as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(f"""
                SELECT {NOTE_COLUMNS}, 'hk4e_cn' AS game FROM notes
                UNION ALL SELECT {NOTE_COLUMNS}, game FROM other_notes ORDER BY label,region,uid
            """)]

    def checked(self, now=None):
        with self.connection() as db:
            if now is not None:
                db.execute("UPDATE meta SET checked=? WHERE id=1", (now,))
            return db.execute("SELECT checked FROM meta WHERE id=1").fetchone()[0]

    def retain(self, keys):
        keys = set(keys)
        with self.connection() as db:
            for table in ("notes", "other_notes", "note_retries"):
                if not keys:
                    db.execute(f"DELETE FROM {table}")
                    continue
                expired = [row for row in db.execute(f"SELECT key FROM {table}") if row[0] not in keys]
                db.executemany(f"DELETE FROM {table} WHERE key=?", expired)

    def record(self, key, label, region, uid, sample, now, error="", *, game="hk4e_cn", retry=None):
        table = "notes" if game == "hk4e_cn" else "other_notes"
        game_column, game_placeholder, game_value = ("", "", ()) if table == "notes" else (",game", ",?", (game,))
        with self.connection() as db:
            # A role-discovery error has no sample and must preserve any cooldown.
            if not error or retry is not None:
                db.execute("""INSERT INTO note_retries(key,retcode,failures,next_retry_at)
                    VALUES(?,?,?,?)
                    ON CONFLICT(key) DO UPDATE SET retcode=excluded.retcode,
                        failures=excluded.failures, next_retry_at=excluded.next_retry_at""",
                           (key, *(retry or (0, 0, 0))))
            if error:
                db.execute(f"""INSERT INTO {table}(key,label,region,uid,error{game_column})
                    VALUES(?,?,?,?,?{game_placeholder})
                    ON CONFLICT(key) DO UPDATE SET label=excluded.label,error=excluded.error""",
                           (key, label, region, uid, error, *game_value))
                return
            current, maximum, seconds = sample
            old = db.execute(f"SELECT current,maximum,mail FROM {table} WHERE key=?", (key,)).fetchone()
            full_at = now + seconds
            # Only observed consumption begins another reminder cycle; clock drift does not.
            mail = old[2] if old and old[0] is not None and current >= old[0] and maximum == old[1] else "pending"
            db.execute(f"""INSERT OR REPLACE INTO {table} ({NOTE_COLUMNS}{game_column})
                VALUES(?,?,?,?,?,?,?,?,?,?{game_placeholder})""",
                       (key, label, region, uid, current, maximum, full_at, now, "", mail, *game_value))

    def claim(self, key):
        with self.connection() as db:
            return bool(db.execute("UPDATE notes SET mail='sending' WHERE key=? AND mail='pending'", (key,)).rowcount)

    def finish(self, key, state):
        with self.connection() as db:
            db.execute("UPDATE notes SET mail=? WHERE key=?", (state, key))

    def retry(self, key):
        with self.connection() as db:
            db.row_factory = sqlite3.Row
            row = db.execute("""SELECT key,retcode,failures,next_retry_at
                FROM note_retries WHERE key=?""", (key,)).fetchone()
        return dict(row) if row else None

