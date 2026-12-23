"""Check persisted TaskDock schedules from an OS read-only /data mount.

This is not an in-process drain; the old workbench's redemption scan deadline
and manual task lock are not persisted.
"""

import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import time
from contextlib import closing, contextmanager
from datetime import datetime, time as wall_time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path("/data")
CHINA = ZoneInfo("Asia/Shanghai")
MODULES = (
    "automation-workspace", "miyoushe-account", "miyoushe-sign", "skland-account", "skland-sign",
    "ai-checkin", "mail-delivery", "genshin-redeem", "game-updates", "genshin-events",
    "genshin-notes", "feed-subscriptions", "webpage-monitor",
)


@contextmanager
def reader(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        yield db


def plugin(name, filename="state.sqlite3"):
    return reader(ROOT / "data" / name / filename)


def one(db, sql, *params):
    row = db.execute(sql, params).fetchone()
    return row[0] if row else None


def defaults(row, *fallbacks):
    return tuple(default if value is None else value
                 for value, default in zip(row or (None,) * len(fallbacks), fallbacks))


def jittered(day, zone, start, jitter, identity):
    if type(jitter) is not int or not 0 <= jitter <= 120 or not identity:
        raise ValueError("invalid jitter settings")
    n = int(hashlib.sha256(f"{identity}:{day.isoformat()}".encode()).hexdigest()[:8], 16)
    target = datetime.combine(day, wall_time.fromisoformat(start), zone)
    target += timedelta(minutes=n % (2 * jitter + 1) - jitter)
    first = datetime.combine(day, wall_time.min, zone)
    last = datetime.combine(day, wall_time(23, 59, 59), zone)
    return min(last, max(first, target)).timestamp()


def retry_due(db, day):
    return one(db, """SELECT due FROM automatic_retry WHERE day=? AND used=0
                      AND EXISTS(SELECT 1 FROM retry_target WHERE day=?)""", day, day)


def stamp(value):
    return datetime.fromtimestamp(value, CHINA).isoformat(timespec="seconds")


class Snapshot:
    def __init__(self, now, enabled, minutes):
        self.now = now
        self.today = datetime.fromtimestamp(now, CHINA).date()
        self.enabled = enabled
        self.end = now + minutes * 60

    def due(self, value):
        if value is None:
            return None
        if not math.isfinite(value) or not 0 <= value <= 32_503_680_000:
            raise ValueError("invalid deadline")
        return {"at": stamp(value), "seconds_from_now": round(value - self.now),
                "due_or_within_guard": value <= self.end}

    def workbench(self):
        with plugin("automation-workspace", "miyoushe.sqlite3") as w:
            row = w.execute("""SELECT json_extract(value,'$.auto_sign'),json_extract(value,'$.auto_redeem'),
              json_extract(value,'$.scan_minutes'),json_extract(value,'$.timezone'),
              json_extract(value,'$.sign_at'),json_extract(value,'$.sign_jitter_minutes')
              FROM settings WHERE key='schedule'""").fetchone()
            auto, scan, scan_minutes, zone, clock, jitter = defaults(row, True, True, 15, "Asia/Shanghai", "09:30", 30)
            extra = one(w, "SELECT json_extract(value,'$') FROM settings WHERE key='sign_jitter_minutes'")
            if extra is not None:
                jitter = extra
            identity = one(w, """SELECT json_extract(value,'$.id') FROM settings
                                 WHERE key IN ('device','scheduler_id') ORDER BY key LIMIT 1""")
        result = {"redeem_scan_period_minutes": scan_minutes if scan and "genshin-redeem" in self.enabled else None}
        if not auto or not {"miyoushe-account", "miyoushe-sign"} <= self.enabled:
            return {**result, "auto_sign": False}
        with plugin("miyoushe-account") as accounts:
            if not one(accounts, "SELECT EXISTS(SELECT 1 FROM account)"):
                return {**result, "auto_sign": False}
        zone = ZoneInfo(zone)
        day = datetime.fromtimestamp(self.now, zone).date()
        with plugin("miyoushe-sign") as sign:
            retry = retry_due(sign, day.isoformat())
            complete = bool(one(sign, "SELECT EXISTS(SELECT 1 FROM completed_batch WHERE day=?)", day.isoformat()))
        day += timedelta(days=complete)
        due = retry if retry is not None else jittered(day, zone, clock, jitter, identity)
        return {**result, "auto_sign": True, "today_batch_complete": complete,
                "next_kind": "retry" if retry is not None else "daily", "next": self.due(due)}

    def skland(self):
        with plugin("skland-sign") as s:
            row = s.execute("""SELECT json_extract(value,'$.auto'),json_extract(value,'$.time'),
                                json_extract(value,'$.jitter_minutes') FROM config WHERE id=1""").fetchone()
            auto, clock, jitter = defaults(row, False, "08:00", 30)
            extra = one(s, "SELECT json_extract(value,'$') FROM config WHERE id=3")
            if extra is not None:
                jitter = extra
            identity = one(s, "SELECT value FROM config WHERE id=2")
            day = self.today.isoformat()
            state = one(s, "SELECT state FROM daily_run WHERE day=?", day)
            retry = retry_due(s, day)
            running = bool(one(s, """SELECT EXISTS(SELECT 1 FROM result WHERE state='running')
                                     OR EXISTS(SELECT 1 FROM daily_run WHERE state='running')"""))
        active = False
        if auto and "skland-account" in self.enabled:
            with plugin("skland-account") as accounts:
                active = bool(one(accounts, "SELECT EXISTS(SELECT 1 FROM account WHERE valid=1)"))
        day = self.today + timedelta(days=state in ("completed", "interrupted"))
        due = retry if retry is not None else jittered(day, CHINA, clock, jitter, identity) if active else None
        return {"auto_sign": active, "today_batch": state if state in ("completed", "interrupted", "running") else None,
                "running_marker": running, "next_kind": "retry" if retry is not None else "daily",
                "next": self.due(due if active else None)}

    def ai(self):
        day = self.today.isoformat()
        with plugin("ai-checkin", "credit/creditdock.db") as a:
            due, blank = a.execute("""SELECT MIN(next_run_at),COALESCE(SUM(next_run_at IS NULL),0)
                                      FROM accounts WHERE status='active' AND auto_enabled=1""").fetchone()
            retry = one(a, """SELECT MIN(r.due) FROM signin_retry r JOIN accounts a ON a.id=r.account_id
                              WHERE r.day=? AND r.used=0 AND a.status='active' AND a.auto_enabled=1""", day)
        return {"next": self.due(due / 1000 if due is not None else None),
                "next_retry": self.due(retry / 1000 if retry is not None else None),
                "unplanned_autos": int(blank)}

    def mail(self):
        with plugin("mail-delivery") as m:
            running = bool(one(m, """SELECT EXISTS(SELECT 1 FROM signin_delivery WHERE state='sending')
                           OR EXISTS(SELECT 1 FROM redemption_update WHERE delivery_state='sending')"""))
            sign = one(m, """SELECT MIN(CASE d.state WHEN 'queued' THEN ? ELSE d.attempted+1800 END)
                              FROM signin_delivery d JOIN signin_delivery main
                              ON main.day=d.day AND main.ident='main'
                              WHERE d.day<=? AND d.state IN ('queued','retry')
                              AND (d.ident='main' OR main.state='sent')""", self.now, self.today.isoformat())
            code = one(m, """SELECT MIN(CASE delivery_state WHEN 'queued' THEN ? ELSE attempted+1800 END)
                              FROM redemption_update WHERE sent=0 AND report IS NOT NULL
                              AND delivery_state IN ('queued','retry')""", self.now)
        return {"sending_marker": running, "next_signin_summary": self.due(sign), "next_redeem_report": self.due(code)}

    def game_updates(self):
        with plugin("game-updates") as g:
            hours = one(g, "SELECT json_extract(value,'$') FROM config WHERE key='lead_hours'")
            hours = 48 if hours is None else hours
            if type(hours) is not int or not 1 <= hours <= 168:
                raise ValueError("invalid game reminder lead time")
            poll = one(g, """SELECT MIN(COALESCE(json_extract(s.payload,'$.next_at'),?))
                             FROM config c,json_each(c.value) v
                             LEFT JOIN sources s ON s.game=v.key
                             WHERE c.key='settings' AND v.key<>'email' AND v.type='true'""", self.now)
            due = one(g, """SELECT MIN(json_extract(r.payload,'$.start')-?)
                            FROM releases r,config c,json_each(c.value) v
                            WHERE c.key='settings' AND v.type='true'
                              AND v.key=json_extract(r.payload,'$.game')
                              AND json_extract(r.payload,'$.state')='waiting'
                              AND json_extract(r.payload,'$.start')>?""", hours * 3600, self.now)
            running = bool(one(g, """SELECT EXISTS(SELECT 1 FROM releases
                                  WHERE json_extract(payload,'$.mail')='sending')"""))
        return {"next_poll": self.due(poll), "next_reminder": self.due(due), "sending_marker": running}

    def events(self):
        with plugin("genshin-events") as e:
            row = e.execute("""SELECT json_extract(value,'$.auto_sync'),json_extract(value,'$.notify_start'),
              json_extract(value,'$.notify_end'),json_extract(value,'$.end_hours'),json_extract(value,'$.email'),
              json_extract(value,'$.game'),json_extract(value,'$.web'),json_extract(value,'$.gacha'),
              json_extract(value,'$.community') FROM kv WHERE key='settings'""").fetchone()
            auto, starts, ends, hours, email, *categories = defaults(row, True, True, True, 24, False,
                                                                     True, True, False, False)
            plan = dict(zip(("game", "web", "gacha", "community"), categories))
            poll_due = []
            if auto:
                for key in ("source:game", "source:web"):
                    attempt = one(e, "SELECT json_extract(value,'$.last_attempt') FROM kv WHERE key=?", key)
                    if attempt is None:
                        poll_due.append(self.now)
                        continue
                    local = datetime.fromtimestamp(attempt, CHINA)
                    morning = local.replace(hour=9, minute=0, second=0, microsecond=0)
                    poll_due.append(next(slot for slot in (morning, morning.replace(hour=18),
                                                           morning + timedelta(days=1)) if slot > local).timestamp())
            start_due, end_due = [], []
            for category, start, end, first, started, ending in e.execute("""
                    SELECT json_extract(payload,'$.category'),json_extract(payload,'$.start'),
                      json_extract(payload,'$.end'),first_seen,
                      EXISTS(SELECT 1 FROM notice WHERE event_id=e.id AND kind='start'),
                      EXISTS(SELECT 1 FROM notice WHERE event_id=e.id AND kind='end')
                    FROM event e WHERE json_extract(payload,'$.end')>?""", (self.now,)):
                if not plan.get(category) or start is None:
                    continue
                if starts and not started and first < start and self.now < start + 900:
                    start_due.append(start)
                if ends and not ending and first < end - hours * 3600:
                    end_due.append(end - hours * 3600)
            running = bool(one(e, "SELECT EXISTS(SELECT 1 FROM notice WHERE state='sending')"))
            pending = bool(email and one(e, """SELECT EXISTS(SELECT 1 FROM notice n JOIN event e ON e.id=n.event_id
                              WHERE n.state='pending' AND COALESCE(json_extract(e.payload,'$.end'),?)>?
                                AND (n.kind<>'start' OR json_extract(e.payload,'$.start')+900>?)
                                AND (n.kind<>'new' OR n.at+86400>?))""",
                              self.now + 1, self.now, self.now, self.now))
        return {"next_poll": self.due(min(poll_due, default=None)), "next_start": self.due(min(start_due, default=None)),
                "next_end": self.due(min(end_due, default=None)), "sending_marker": running,
                "unexpired_mail_pending": pending}

    def notes(self):
        with plugin("genshin-notes") as n:
            row = n.execute("""SELECT json_extract(value,'$.auto'),json_extract(value,'$.email'),
                 json_extract(value,'$.interval'),json_extract(value,'$.before_minutes') FROM settings WHERE id=1""").fetchone()
            auto, email, interval, lead = defaults(row, False, False, 15, 30)
            last = one(n, "SELECT checked FROM meta WHERE id=1")
            reminder = one(n, """SELECT MIN(full_at) FROM notes
                                   WHERE mail='pending' AND error='' AND at>=?""", self.now - interval * 60 - 300)
            running = bool(one(n, "SELECT EXISTS(SELECT 1 FROM notes WHERE mail='sending')"))
        return {"next_poll": self.due((last or 0) + interval * 60 if auto else None),
                "next_reminder": self.due(max(0, reminder - lead * 60) if auto and email and reminder is not None else None),
                "sending_marker": running}

    def feed(self):
        cutoff = datetime.combine(self.today, wall_time(20), CHINA)
        offsets = (-1, 0) if cutoff.timestamp() > self.now else (0, 1)
        with plugin("feed-subscriptions") as f:
            poll = one(f, "SELECT MIN(next_at) FROM feed WHERE enabled=1")
            running = bool(one(f, "SELECT EXISTS(SELECT 1 FROM digest WHERE mail='发送中')"))
            for days in offsets:
                day = cutoff + timedelta(days=days)
                if one(f, """SELECT EXISTS(SELECT 1 FROM entry e JOIN feed f ON f.id=e.feed
                            WHERE e.batch IS NULL AND e.at<=?) AND NOT EXISTS(SELECT 1 FROM digest WHERE day=?)""",
                       day.timestamp(), day.date().isoformat()):
                    break
            else:
                day = None
        return {"next_poll": self.due(poll), "next_digest": self.due(day.timestamp() if day else None),
                "sending_marker": running}

    def webpage(self):
        with plugin("webpage-monitor") as w:
            poll = one(w, "SELECT MIN(next_at) FROM monitor WHERE json_extract(config,'$.enabled')=1")
            running = bool(one(w, "SELECT EXISTS(SELECT 1 FROM history WHERE mail='sending')"))
        return {"next_poll": self.due(poll), "sending_marker": running}


def main():
    if not os.statvfs(ROOT).f_flag & os.ST_RDONLY:
        raise RuntimeError("data mount is not read-only")
    src = Path("/app/module_runtime.py").read_text(encoding="utf-8")
    version = re.search(r"""^FRAMEWORK_VERSION\s*=\s*['"]([0-9.]+)['"]""", src, re.M).group(1)
    if version != (sys.argv[1] if len(sys.argv) == 2 else "2.1.9"):
        raise RuntimeError("wrong framework image")
    with reader(ROOT / "modules.sqlite3") as db:
        enabled = {name for (name,) in db.execute(
            "SELECT id FROM modules WHERE running=1 AND id IN (" + ",".join(["?"] * len(MODULES)) + ")", MODULES)}
        minutes = one(db, "SELECT json_extract(value,'$.guard') FROM dock_config WHERE key='settings'")
        minutes = 10 if minutes is None else minutes
        if type(minutes) is not int or not 1 <= minutes <= 120:
            raise RuntimeError("invalid guard window")
        updating = bool(one(db, "SELECT EXISTS(SELECT 1 FROM dock_update_recovery)"))
    now = time.time()
    view = Snapshot(now, enabled, minutes)
    checks, blocks, poll_windows = {}, ["framework:plugin_update"] if updating else [], []
    for name, fn in (
        ("automation-workspace", view.workbench), ("skland-sign", view.skland), ("ai-checkin", view.ai),
        ("mail-delivery", view.mail), ("game-updates", view.game_updates), ("genshin-events", view.events),
        ("genshin-notes", view.notes), ("feed-subscriptions", view.feed), ("webpage-monitor", view.webpage),
    ):
        if name not in enabled:
            checks[name] = {"enabled": False}
            continue
        try:
            fields = checks[name] = fn()
            for key, value in fields.items():
                if key == "next_poll" and value and value["due_or_within_guard"]:
                    poll_windows.append(name)
                elif ((isinstance(value, dict) and value.get("due_or_within_guard"))
                      or (key in ("running_marker", "sending_marker", "unplanned_autos", "unexpired_mail_pending")
                          and value)):
                    blocks.append(f"{name}:{key}")
        except Exception as exc:
            checks[name] = {"unknown": type(exc).__name__}
            blocks.append(f"{name}:unknown")
    print(json.dumps({"as_of": stamp(now), "framework_image": version, "guard_minutes": minutes,
                      "scheduled_or_persistent_blockers": blocks, "routine_poll_inside_window": poll_windows,
                      "checks": checks}, indent=2))
    return 2 if blocks or poll_windows else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        sys.exit(f"Unable to verify schedule safely: {type(error).__name__}")
