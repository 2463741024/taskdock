import hashlib
import json
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from plugin_storage import legacy_workspace_schedule


DEFAULTS = {"auto_sign": False, "sign_at": "09:30", "sign_jitter_minutes": 30,
            "timezone": "Asia/Shanghai"}


class Schedule:
    def __init__(self, store):
        self.store = store

    def migrate(self, directory):
        with self.store.connection() as db:
            row = db.execute("SELECT config FROM sign_schedule WHERE id=1").fetchone()
            current = json.loads(row[0]) if row else {}
            if "timezone" in current:
                return
            legacy, seed, _ = legacy_workspace_schedule(directory)
            inherited = {"timezone": legacy.get("timezone", DEFAULTS["timezone"])} if row else legacy
            settings = DEFAULTS | {key: inherited[key] for key in DEFAULTS if key in inherited} | current
            db.execute("""INSERT INTO sign_schedule VALUES (1, ?, ?)
                          ON CONFLICT(id) DO UPDATE SET config=excluded.config""",
                       (json.dumps(settings), seed or self.store.retry_id))

    def config(self):
        with self.store.connection() as db:
            row = db.execute("SELECT config FROM sign_schedule WHERE id=1").fetchone()
        return DEFAULTS | json.loads(row[0]) if row else DEFAULTS.copy()

    def save(self, value):
        value = {key: value[key] for key in DEFAULTS}
        with self.store.connection() as db:
            db.execute("""INSERT INTO sign_schedule VALUES (1, ?, ?)
                          ON CONFLICT(id) DO UPDATE SET config=excluded.config""",
                       (json.dumps(value), self.store.retry_id))

    def due(self, settings, day):
        zone = ZoneInfo(settings["timezone"])
        start = datetime.combine(day, time.fromisoformat(settings["sign_at"]), zone)
        end = datetime.combine(day, time(23, 59, 30), zone)
        with self.store.connection() as db:
            row = db.execute("SELECT seed FROM sign_schedule WHERE id=1").fetchone()
        seed = f"{row[0] if row else self.store.retry_id}:{day.isoformat()}"
        jitter = settings["sign_jitter_minutes"]
        number = int(hashlib.sha256(seed.encode()).hexdigest()[:8], 16)
        minutes = number % (2 * jitter + 1) - jitter
        return min(end, max(datetime.combine(day, time.min, zone), start + timedelta(minutes=minutes)))
