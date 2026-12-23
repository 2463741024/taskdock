import json
import logging
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from module_runtime import ModuleError
from plugin_storage import Database


LOG = logging.getLogger(__name__)
DEFAULTS = {"timezone": "Asia/Shanghai", "sign_at": "09:30", "scan_minutes": 15,
            "scan_at": "",
            "auto_sign": True, "auto_redeem": True, "github_codes": False,
            "sign_jitter_minutes": 30}


class Store:
    def __init__(self, directory, available, installed=None):
        self.available = available
        self.installed = installed or dict
        self.path = Path(directory) / "miyoushe.sqlite3"
        database = Database(directory, """
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS activity (id INTEGER PRIMARY KEY, at INTEGER NOT NULL, message TEXT NOT NULL);
        """, filename="miyoushe.sqlite3")
        # Retain the existing scheduler and activity database, without touching business rows.
        with database.connection() as db:
            row = db.execute("SELECT value FROM settings WHERE key IN ('device', 'scheduler_id') "
                             "ORDER BY key LIMIT 1").fetchone()
            self.device = json.loads(row[0]) if row else {"id": str(uuid.uuid4())}
            db.execute("INSERT OR IGNORE INTO settings VALUES ('scheduler_id', ?)", (json.dumps(self.device),))
        self.connection = database.connection

    def legacy_settings(self):
        with self.connection() as db:
            values = dict(db.execute("SELECT key, value FROM settings "
                                     "WHERE key IN ('schedule', 'sign_jitter_minutes', 'scan_at')"))
        schedule = {**DEFAULTS, **json.loads(values.get("schedule", "{}"))}
        for key in ("sign_jitter_minutes", "scan_at"):
            if key in values:
                schedule[key] = json.loads(values[key])
        return schedule

    def settings(self):
        schedule = self.legacy_settings()
        sign = self.available("miyoushe-sign") or {}
        scan = self.available("genshin-redeem") or {}
        if "sign_schedule_config_v1" in sign:
            fields = sign["sign_schedule_config_v1"]()
            schedule.update({key: value for key, value in fields.items() if key != "timezone"})
            schedule["sign_timezone"] = fields["timezone"]
        if "scan_schedule_config_v1" in scan:
            fields = scan["scan_schedule_config_v1"]()
            schedule.update({key: value for key, value in fields.items() if key != "timezone"})
            schedule["scan_timezone"] = fields["timezone"]
        return schedule

    def save_settings(self, settings):
        settings = {key: value for key, value in settings.items() if key in DEFAULTS}
        current = self.settings()
        installed = self.installed()
        saves = []
        for name, title, kind, keys in (
            ("miyoushe-sign", "米游社签到", "sign", ("auto_sign", "sign_at", "sign_jitter_minutes")),
            ("genshin-redeem", "原神兑换码", "scan", ("auto_redeem", "github_codes", "scan_minutes", "scan_at")),
        ):
            owner_zone = current.get(f"{kind}_timezone", current["timezone"])
            if not (any(key in settings and settings[key] != current[key] for key in keys)
                    or ("timezone" in settings and settings["timezone"] != owner_zone)):
                continue
            api = self.available(name)
            if name in installed and api is None:
                raise ModuleError(f"请先启动{title}插件，再修改其排期设置")
            if save := (api or {}).get(f"{kind}_schedule_save_v1"):
                fields = {key: settings.get(key, current[key]) for key in keys}
                saves.append((save, fields | {"timezone": settings.get("timezone", owner_zone)}))
        for save, fields in saves:
            save(fields)
        # Preserve the existing on-disk layout for cold-volume migration.
        extra = {key: settings.pop(key) for key in ("sign_jitter_minutes", "scan_at") if key in settings}
        with self.connection() as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES ('schedule', ?)", (json.dumps(settings),))
            db.executemany("INSERT OR REPLACE INTO settings VALUES (?, ?)",
                           ((key, json.dumps(value)) for key, value in extra.items()))

    def note(self, message):
        LOG.info("%s", message)
        with self.connection() as db:
            db.execute("INSERT INTO activity(at, message) VALUES (?, ?)", (int(time.time()), message))
            db.execute("DELETE FROM activity WHERE id <= (SELECT MAX(id) - 250 FROM activity)")

    def recent(self):
        with self.connection() as db:
            return db.execute("SELECT at, message FROM activity ORDER BY id DESC LIMIT 100").fetchall()


    OWNERS = {
        "accounts": "miyoushe-account",
        "save_account_note": "miyoushe-account",
        "save_account": "miyoushe-account",
        "remove_account": "miyoushe-account",
        "record_check": "miyoushe-sign",
        "previous_targets": "miyoushe-sign",
        "known_targets": "miyoushe-sign",
        "report": "miyoushe-sign",
        "batch_completed": "miyoushe-sign",
        "mark_batch": "miyoushe-sign",
        "checked": "miyoushe-sign",
        "set_checked": "miyoushe-sign",
        "redemption_result": "genshin-redeem",
        "set_redeemed": "genshin-redeem",
        "stage_code_update": "genshin-redeem",
        "saved_codes": "genshin-redeem",
        "save_code_history": "genshin-redeem",
        "code_expired": "genshin-redeem",
        "redeemable_codes": "genshin-redeem",
        "pending_code_updates": "genshin-redeem",
        "complete_code_update": "genshin-redeem",
        "mail": "mail-delivery",
        "save_mail": "mail-delivery",
        "claim_mail": "mail-delivery",
        "finish_mail": "mail-delivery",
        "claim_code_mail": "mail-delivery",
        "finish_code_mail": "mail-delivery",
    }

    def __getattr__(self, name):
        owner = self.OWNERS.get(name)
        if owner:
            api = self.available(owner)
            if api and name in api:
                return api[name]
            if name in {"accounts", "saved_codes", "report", "pending_code_updates"}:
                return lambda *args, **kwargs: []
            if name == "mail":
                return lambda: {}
            if name == "batch_completed":
                return lambda day: False
            raise ValueError("请先启动 " + owner)
        raise AttributeError(name)

    def statistics(self, first_day):
        sign, redeem = self.available("miyoushe-sign"), self.available("genshin-redeem")
        return {"checkins": sign["statistics"](first_day) if sign else [],
                "redeemed": redeem["redeemed_count"]() if redeem else 0}



class Tasks:
    def __init__(self, store, connect, available):
        self.available = available
        self.store = store
        self.connect = connect
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.maintenance = threading.Event()
        self.scheduler_lock = threading.Lock()
        self.credit_running = False
        self.next_due = None
        self.schedule_signature = None
        self.sign_running = False

    def timeline(self):
        settings, accounts, enabled, _, can_sign = self.schedule_config()
        now = datetime.now(ZoneInfo(settings.get("sign_timezone", settings["timezone"])))
        day = now.date().isoformat()
        retry = self.retry_due(day) if can_sign else None
        state = "waiting"
        if not can_sign or not settings["auto_sign"]:
            state = "disabled"
        elif self.sign_running:
            state = "running"
        elif retry is not None:
            state = "retry"
        elif self.store.batch_completed(day):
            state = "failed" if any(row[3] == "失败" for row in self.store.report(day)) else "completed"
        due = self.sign_due(now.date()) if can_sign else None
        upcoming = retry
        if state != "disabled" and upcoming is None:
            upcoming = self.sign_due(now.date() + timedelta(days=1)) if (
                state in ("completed", "failed")) else due
            upcoming = upcoming.timestamp() if upcoming is not None else None
        return [dict(key=day, title="米游社签到", state=state,
                     planned_at=retry if retry is not None else due.timestamp() if due else None,
                     next_at=upcoming if state != "disabled" else None)]

    def launch(self, job):
        if not self.lock.acquire(blocking=False):
            return False
        if self.stopping.is_set() or self.maintenance.is_set():
            self.lock.release()
            return False

        def work():
            try:
                job()
            except Exception as exc:
                self.store.note(f"任务异常（{type(exc).__name__}）")
            finally:
                self.lock.release()

        try:
            threading.Thread(target=work, daemon=True).start()
        except RuntimeError:
            self.lock.release()
            raise
        return True

    def sign_due(self, day):
        api = self.available("miyoushe-sign")
        return api["sign_schedule_due_v2"](day) if api else None

    def schedule_config(self):
        settings = self.store.settings()
        accounts = tuple(account["uid"] for account in self.store.accounts())
        account_enabled = bool(self.available("miyoushe-account"))
        can_scan = bool(self.available("genshin-redeem"))
        can_sign = bool(accounts and account_enabled and self.available("miyoushe-sign"))
        return settings, accounts, account_enabled, can_scan, can_sign

    def retry_due(self, day):
        api = self.available("miyoushe-sign")
        due = api.get("retry_due", lambda _: None)(day) if api else None
        return due

    def next_daily_scan(self, now):
        api = self.available("genshin-redeem")
        return api["scan_schedule_plan_v1"](now, time.monotonic())[1] if api else None

    def current_day(self):
        settings = self.store.settings()
        return datetime.now(ZoneInfo(settings.get("sign_timezone", settings["timezone"]))).date().isoformat()

    def check(self, day, *, force=False):
        active = self.available("miyoushe-sign")
        if active:
            self.sign_running = True
            try:
                return active["check_now_v1"](day, force=force)
            finally:
                self.sign_running = False

    def scan(self):
        genshin = self.available("genshin-redeem")
        if genshin:
            return genshin["scan_now_v1"](self.store.note)

    def history(self):
        genshin = self.available("genshin-redeem")
        if genshin:
            return genshin["history_now_v1"](self.store.note)

    def redeem(self, accounts, by_game, *, retry_uncertain=False):
        active = self.available("genshin-redeem")
        if active:
            return active["redeem_now_v1"](accounts, by_game, retry_uncertain=retry_uncertain,
                                           note=self.store.note)
