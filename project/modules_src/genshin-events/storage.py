import json
import sqlite3
from datetime import datetime, timedelta

from plugin_storage import Database
from .sources import LEGACY_ANNOUNCEMENT, OFFICIAL_NEWS, TZ, event_timing

DEFAULTS = dict(auto_sync=True, game=True, web=True, gacha=False,
                community=False, notify_new=True, notify_start=True, notify_end=True,
                end_hours=24, email=False)
CATEGORIES = {"game": "游戏内活动", "web": "网页活动", "gacha": "祈愿", "community": "社区活动"}
KINDS = {"new": "新活动", "start": "活动开始", "end": "即将结束"}
MAX_AGE = 30 * 3600
SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS event (
    id TEXT PRIMARY KEY, payload TEXT NOT NULL, first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS alias (id TEXT PRIMARY KEY, event_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS notice (
    event_id TEXT NOT NULL, kind TEXT NOT NULL, at INTEGER NOT NULL,
    state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', PRIMARY KEY(event_id, kind));
"""


def next_check(stamp):
    moment = datetime.fromtimestamp(stamp, TZ)
    morning = moment.replace(hour=9, minute=0, second=0, microsecond=0)
    evening = morning.replace(hour=18)
    return int(next(slot for slot in (morning, evening, morning + timedelta(days=1))
                    if slot > moment).timestamp())


def event_payload(payload):
    item = json.loads(payload)
    if "timing" not in item and item["start"] is None and item.get("announcement"):
        item["timing"] = event_timing(item["announcement"])[2]
    return item


def display_event(payload):
    item = event_payload(payload)
    item.pop("timing_by_source", None)
    if item["url"].partition("?")[0] == LEGACY_ANNOUNCEMENT:
        item["url"] = OFFICIAL_NEWS
    return item


def merge_timing(item, event, source, now):
    evidence = dict(item.get("timing_by_source", {}))
    if "timing_by_source" not in item and (item.get("start") is not None or item.get("timing")):
        # Preserve legacy verification time until each possible source is checked.
        cached = {key: item.get(key) for key in ("start", "end", "timing", "verified_at")}
        evidence = {name: cached for name in item.get("sources", [item["source"]])}

    timing = event.get("timing")
    if "timing" not in event and event.get("announcement") and event["start"] is None:
        timing = event_timing(event["announcement"])[2]
    if event["start"] is not None or timing:
        evidence[source] = dict(start=event["start"], end=event["end"], timing=timing, verified_at=now)
    elif event.get("time_checked"):
        evidence.pop(source, None)

    def priority(entry):
        stamp = entry.get("verified_at") or 0
        return (now - stamp <= MAX_AGE, entry["start"] is not None, stamp)

    best = max(evidence.values(), key=priority, default=dict(start=None, end=None, timing=None, verified_at=None))
    return {**best, "timing_by_source": evidence}


class Store(Database):
    def __init__(self, directory):
        super().__init__(directory, SCHEMA)
        with self.connection() as db:
            db.execute("UPDATE notice SET state='uncertain', detail='发送期间进程退出，请核实收件箱后重试' "
                       "WHERE state='sending'")

    def read(self, key, default=None):
        with self.connection() as db:
            row = db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    @staticmethod
    def put(db, key, value):
        db.execute("INSERT OR REPLACE INTO kv VALUES (?, ?)",
                   (key, json.dumps(value, ensure_ascii=False)))

    def settings(self):
        saved = self.read("settings", {})
        return {key: saved.get(key, default) for key, default in DEFAULTS.items()}

    def recipients(self):
        value = self.read("mail_recipients")
        return self.decrypt(value) if value else []

    def save_settings(self, payload, *, recipients=None):
        if isinstance(payload, dict) and "interval_minutes" in payload:
            payload = {key: value for key, value in payload.items() if key != "interval_minutes"}
        if not isinstance(payload, dict) or set(payload) != set(DEFAULTS):
            raise ValueError("请完整提交活动通知设置")
        value = dict(payload)
        for key, default in DEFAULTS.items():
            if isinstance(default, bool) and type(value[key]) is not bool:
                raise ValueError("活动开关格式无效")
        if type(value["end_hours"]) is not int or not 1 <= value["end_hours"] <= 168:
            raise ValueError("结束提醒应提前 1 至 168 小时")
        with self.connection() as db:
            self.put(db, "settings", value)
            if recipients:
                self.put(db, "mail_recipients", self.encrypt(recipients))
            elif recipients is not None:
                db.execute("DELETE FROM kv WHERE key='mail_recipients'")
            for ident, kind, payload in db.execute(
                    "SELECT n.event_id,n.kind,e.payload FROM notice n "
                    "JOIN event e ON e.id=n.event_id WHERE n.state='pending'").fetchall():
                category = json.loads(payload)["category"]
                if not value["email"] or not value[category] or not value["notify_" + kind]:
                    db.execute("UPDATE notice SET state='skipped',detail='对应订阅已关闭' "
                               "WHERE event_id=? AND kind=?", (ident, kind))
        return value

    def sources(self):
        values = {name: self.read("source:" + name, {}) for name in ("game", "web")}
        for meta in values.values():
            if "last_attempt" in meta:
                meta["next_at"] = next_check(meta["last_attempt"])
        return values

    def failure(self, source, now, message):
        value = self.read("source:" + source, {})
        failures = min(value.get("failures", 0) + 1, 8)
        value.update(last_attempt=now, failures=failures, error=message,
                     next_at=next_check(now))
        with self.connection() as db:
            self.put(db, "source:" + source, value)

    def ingest(self, source, events, now, warning=""):
        config = self.settings()
        previous = self.read("source:" + source, {})
        with self.connection() as db:
            db.row_factory = sqlite3.Row
            for event in events:
                alias = db.execute("SELECT event_id FROM alias WHERE id=?", (event["id"],)).fetchone()
                old = db.execute("SELECT * FROM event WHERE id=?",
                                 (alias["event_id"] if alias else event["id"],)).fetchone()
                # Match the named web campaign across the two official channels only.
                if old is None and event["category"] == "web" and event["name"]:
                    for candidate in db.execute("SELECT * FROM event WHERE last_seen>=?", (now - 14 * 86400,)):
                        item = json.loads(candidate["payload"])
                        if (item["category"] == "web" and item.get("name") == event["name"]
                                and source not in item.get("sources", [])):
                            old = candidate
                            break
                item = event_payload(old["payload"]) if old else {}
                ident = old["id"] if old else event["id"]
                first = old["first_seen"] if old else now
                sources = sorted(set(item.get("sources", [])) | {source})
                merged = {**event, **merge_timing(item, event, source, now), "id": ident, "sources": sources}
                if not merged.get("announcement") and item.get("announcement"):
                    merged["announcement"] = item["announcement"]
                if source == "web" and item.get("source") == "game":
                    merged.update(source="game", title=item["title"])
                if (event["category"] == "web" and source == "game"
                        and item.get("url", "").startswith("https://www.miyoushe.com/ys/article/")):
                    merged["url"] = item["url"]
                db.execute("INSERT OR REPLACE INTO event VALUES (?, ?, ?, ?)",
                           (ident, json.dumps(merged, ensure_ascii=False), first, now))
                db.execute("INSERT OR REPLACE INTO alias VALUES (?, ?)", (event["id"], ident))
                if (not old and previous.get("initialized") and config["notify_new"]
                        and (event["published"] is None or now - 86400 <= event["published"] <= now + 300)
                        and config[event["category"]] and (merged["end"] is None or merged["end"] > now)):
                    self.enqueue(db, ident, "new", now, config)
            self.put(db, "source:" + source, dict(initialized=True, last_attempt=now,
                     last_success=now, failures=0, error="", warning=warning,
                     next_at=next_check(now)))

    @staticmethod
    def enqueue(db, ident, kind, now, config):
        db.execute("INSERT OR IGNORE INTO notice(event_id,kind,at,state) VALUES (?, ?, ?, ?)",
                   (ident, kind, now, "pending" if config["email"] else "local"))

    def events(self):
        with self.connection() as db:
            items = []
            for payload, first, last in db.execute(
                    "SELECT payload,first_seen,last_seen FROM event ORDER BY last_seen DESC LIMIT 500"):
                item = display_event(payload)
                item.pop("announcement", None)
                items.append(dict(item, first_seen=first, last_seen=last))
            return items

    def announcement(self, ident):
        with self.connection() as db:
            row = db.execute("SELECT payload FROM event WHERE id=?", (ident,)).fetchone()
        if row:
            item = display_event(row[0])
            return {key: item.get(key) for key in ("title", "announcement", "url")}

    def fresh(self, event, now, sources=None):
        sources = sources if sources is not None else self.sources()
        return any(now - sources.get(source, {}).get("last_success", 0) <= MAX_AGE
                   for source in event["sources"]) and now - event["last_seen"] <= MAX_AGE and (
                       event["start"] is None or now - (event.get("verified_at") or 0) <= MAX_AGE)

    def reminders(self, now):
        config = self.settings()
        sources = self.sources()
        for event in self.events():
            if (not config[event["category"]] or event["start"] is None
                    or not self.fresh(event, now, sources)):
                continue
            with self.connection() as db:
                if (config["notify_start"] and event["first_seen"] < event["start"]
                        and event["start"] <= now < min(event["start"] + 900, event["end"])):
                    self.enqueue(db, event["id"], "start", now, config)
                due = event["end"] - config["end_hours"] * 3600
                if config["notify_end"] and event["first_seen"] < due <= now < event["end"]:
                    self.enqueue(db, event["id"], "end", now, config)

    def notices(self):
        with self.connection() as db:
            return [dict(event_id=ident, kind=kind, at=at, state=state, detail=detail)
                    for ident, kind, at, state, detail in db.execute(
                        "SELECT * FROM notice ORDER BY at DESC, event_id LIMIT 200")]

    def pending(self):
        with self.connection() as db:
            return [dict(event_id=ident, kind=kind, at=at)
                    for ident, kind, at in db.execute(
                        "SELECT event_id,kind,at FROM notice WHERE state='pending' ORDER BY at")]

    def mark(self, ident, kind, state, detail=""):
        with self.connection() as db:
            db.execute("UPDATE notice SET state=?, detail=? WHERE event_id=? AND kind=?",
                       (state, detail, ident, kind))

    def claim(self, ident, kind):
        with self.connection() as db:
            return db.execute("UPDATE notice SET state='sending', detail='' "
                              "WHERE event_id=? AND kind=? AND state='pending'", (ident, kind)).rowcount == 1

    def retry(self, ident, kind):
        with self.connection() as db:
            if db.execute("UPDATE notice SET state='pending', detail='' "
                          "WHERE event_id=? AND kind=? AND state='uncertain'", (ident, kind)).rowcount != 1:
                raise ValueError("此通知无需重试，请刷新页面")
