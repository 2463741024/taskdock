import json
import time
from datetime import date, datetime, time as wall_time, timedelta
from zoneinfo import ZoneInfo
from plugin_storage import legacy_workspace_schedule


DEFAULTS = {"auto_redeem": True, "github_codes": False, "scan_minutes": 15, "scan_at": "",
            "timezone": "Asia/Shanghai"}


def interval_key(config):
    return json.dumps({key: value for key, value in config.items() if key != "timezone"}, sort_keys=True)


class Schedule:
    def __init__(self, store):
        self.store = store
        with store.connection() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS scan_interval (
                id INTEGER PRIMARY KEY CHECK(id=1), config TEXT NOT NULL, next_at REAL NOT NULL)""")

    def migrate(self, directory):
        with self.store.connection() as db:
            row = db.execute("SELECT config, last_day FROM scan_schedule WHERE id=1").fetchone()
            current = json.loads(row[0]) if row else {}
            if "timezone" in current:
                return
            legacy, _, last_day = legacy_workspace_schedule(directory)
            inherited = {"timezone": legacy.get("timezone", DEFAULTS["timezone"])} if row else legacy
            settings = DEFAULTS | {key: inherited[key] for key in DEFAULTS if key in inherited} | current
            db.execute("""INSERT INTO scan_schedule VALUES (1, ?, ?)
                          ON CONFLICT(id) DO UPDATE SET config=excluded.config, last_day=excluded.last_day""",
                       (json.dumps(settings), max(last_day, row[1]) if row else last_day))

    def config(self):
        with self.store.connection() as db:
            row = db.execute("SELECT config FROM scan_schedule WHERE id=1").fetchone()
        return DEFAULTS | json.loads(row[0]) if row else DEFAULTS.copy()

    def save(self, value):
        value = {key: value[key] for key in DEFAULTS}
        with self.store.connection() as db:
            db.execute("""INSERT INTO scan_schedule VALUES (1, ?, '')
                          ON CONFLICT(id) DO UPDATE SET config=excluded.config""", (json.dumps(value),))

    def plan(self, now, monotonic, config=None):
        config = self.config() if config is None else config
        now = now.astimezone(ZoneInfo(config["timezone"]))
        if not config["auto_redeem"]:
            return None, None
        if not config["scan_at"]:
            with self.store.connection() as db:
                row = db.execute("SELECT next_at FROM scan_interval WHERE id=1 AND config=?",
                                 (interval_key(config),)).fetchone()
            return monotonic + max(0, row[0] - now.timestamp() if row else 0), None
        with self.store.connection() as db:
            row = db.execute("SELECT last_day FROM scan_schedule WHERE id=1").fetchone()
        day = now.date()
        if row and row[0] >= day.isoformat():
            day = date.fromisoformat(row[0]) + timedelta(days=1)
        due = datetime.combine(day, wall_time.fromisoformat(config["scan_at"]), now.tzinfo)
        return monotonic + due.timestamp() - now.timestamp(), due

    def run(self, scan):
        config = self.config()
        now = datetime.now(ZoneInfo(config["timezone"]))
        tick = time.monotonic()
        deadline, due = self.plan(now, tick, config)
        if deadline is None or deadline > tick:
            return
        if due is None:
            with self.store.connection() as db:
                config_key = interval_key(config)
                claim = db.execute("""INSERT INTO scan_interval VALUES (1, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET config=excluded.config, next_at=excluded.next_at
                    WHERE scan_interval.config<>excluded.config OR scan_interval.next_at<=?""",
                                   (config_key, now.timestamp() + 60 * config["scan_minutes"], now.timestamp()))
                if not claim.rowcount:
                    return
            return scan()
        # The plugin's exclusive update reservation serializes scheduled and manual scans.
        # Individual submissions record uncertainty independently of the schedule.
        result = scan()
        day = now.date().isoformat()
        with self.store.connection() as db:
            db.execute("""UPDATE scan_schedule SET last_day=?
                          WHERE id=1 AND last_day < ?""", (day, day))
        return result
