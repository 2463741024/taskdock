import json
import time
from datetime import datetime, timedelta

from plugin_storage import Database
from .sources import GAMES, TZ

DEFAULT_LEAD_HOURS = 48
MAX_LEAD_HOURS = 168
LEAD = DEFAULT_LEAD_HOURS * 3600
MAX_AGE = 2 * 86400
STATES = {"waiting": "等待提醒", "unknown": "时间待确认", "baseline": "首次同步不补发",
          "cancelled": "已取消", "expired": "更新已开始", "notified": "已提醒",
          "withdrawn": "官方公告已移除", "duplicate": "已合并同次提醒"}


def next_check(now):
    local = datetime.fromtimestamp(now, TZ)
    for day in (0, 1):
        for hour in (9, 18):
            stamp = int((local + timedelta(days=day)).replace(
                hour=hour, minute=0, second=0, microsecond=0).timestamp())
            if stamp > now:
                return stamp


class Store(Database):
    def __init__(self, directory):
        super().__init__(directory, """
            CREATE TABLE IF NOT EXISTS config (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS releases (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS sources (game TEXT PRIMARY KEY, payload TEXT NOT NULL);
        """)
        # A crash after handing mail to the provider must not cause silent replay.
        with self.connection() as db:
            for ident, raw in db.execute("SELECT id,payload FROM releases").fetchall():
                item = json.loads(raw)
                if item.get("mail") == "sending":
                    item["mail"] = "待核实"
                    self.put_release(db, item)

    @staticmethod
    def read_config(db):
        values = dict(db.execute("SELECT key,value FROM config WHERE key IN ('settings','lead_hours')"))
        switches = {**dict.fromkeys(GAMES, False), "email": False, **json.loads(values.get("settings", "{}"))}
        return switches, int(values.get("lead_hours", DEFAULT_LEAD_HOURS))

    def configuration(self):
        with self.connection() as db:
            return self.read_config(db)

    def settings(self):
        return self.configuration()[0]

    def recipients(self):
        with self.connection() as db:
            row = db.execute("SELECT value FROM config WHERE key='mail_recipients'").fetchone()
        return self.decrypt(row[0]) if row else []

    @staticmethod
    def put_release(db, item):
        db.execute("INSERT OR REPLACE INTO releases VALUES (?,?)", (item["id"], json.dumps(item)))

    def save_settings(self, value, *, partial=False, now=None, recipients=None):
        if not isinstance(value, dict) or (not value and recipients is None):
            raise ValueError("请为每款游戏和邮件通知选择有效的开关")
        switches = {key: enabled for key, enabled in value.items() if key != "lead_hours"}
        allowed = {*GAMES, "email"}
        if (not switches.keys() <= allowed or (not partial and switches.keys() != allowed)
                or any(type(v) is not bool for v in switches.values())):
            raise ValueError("请为每款游戏和邮件通知选择有效的开关")
        if "lead_hours" in value and (type(value["lead_hours"]) is not int
                                      or not 1 <= value["lead_hours"] <= MAX_LEAD_HOURS):
            raise ValueError(f"提前提醒时间须为 1 至 {MAX_LEAD_HOURS} 的整数小时")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if recipients:
                db.execute("INSERT OR REPLACE INTO config VALUES ('mail_recipients',?)",
                           (self.encrypt(recipients),))
            elif recipients is not None:
                db.execute("DELETE FROM config WHERE key='mail_recipients'")
            now = int(time.time()) if now is None else now
            config, previous_hours = self.read_config(db)
            hours = value.get("lead_hours", previous_hours)
            lead_changed = hours != previous_hours
            if lead_changed:
                db.execute("INSERT OR REPLACE INTO config VALUES ('lead_hours',?)", (str(hours),))
            config.update(switches)
            if switches:
                db.execute("INSERT OR REPLACE INTO config VALUES ('settings',?)", (json.dumps(config),))
            sources = {game: json.loads(raw) for game, raw in db.execute("SELECT game,payload FROM sources")}
            for _, raw in db.execute("SELECT id,payload FROM releases").fetchall():
                item = json.loads(raw)
                game = item["game"]
                if not (lead_changed or game in switches or switches.get("email") is False and item["mail"] == "pending"):
                    continue
                if not config[game] and item["state"] in ("waiting", "unknown"):
                    item["state"] = "cancelled"
                elif config[game] and item["state"] == "cancelled":
                    item["state"] = "waiting" if item["start"] is not None else "unknown"
                meta = sources.get(game)
                verified = item.get("verified_at", item["seen_at"])
                if (lead_changed and config[game] and item["state"] == "baseline" and not item["notified_at"]
                        and item["start"] is not None and item["start"] - hours * 3600 > now
                        and meta and not meta["error"] and meta["last_success"] == item["seen_at"]
                        and 0 <= now - verified <= MAX_AGE):
                    item["state"] = "waiting"
                if (not config[game] or not config["email"]) and item["mail"] == "pending":
                    item["mail"] = "已取消"
                self.put_release(db, item)

    def releases(self):
        with self.connection() as db:
            return [json.loads(row[0]) for row in db.execute("SELECT payload FROM releases")]

    def sources(self):
        with self.connection() as db:
            saved = {row[0]: json.loads(row[1]) for row in db.execute("SELECT game,payload FROM sources")}
        return {game: saved.get(game, dict(last_success=0, next_at=0, error="", warning=""))
                for game in GAMES}

    def source(self, game, now, *, error="", warning=""):
        meta = self.sources()[game]
        meta.update(next_at=next_check(now), error=error, warning=warning, checked_at=now)
        if not error:
            meta["last_success"] = now
        with self.connection() as db:
            db.execute("INSERT OR REPLACE INTO sources VALUES (?,?)", (game, json.dumps(meta)))

    def ingest(self, game, items, now, warning=""):
        config, hours = self.configuration()
        lead, meta = hours * 3600, self.sources()[game]
        baseline = not meta["last_success"]
        with self.connection() as db:
            existing = {row[0]: json.loads(row[1]) for row in db.execute("SELECT id,payload FROM releases")}
            # One version may have several official posts; prefer explicit time evidence.
            chosen = {}
            for item in items:
                previous = chosen.get(item["id"])
                if (previous is None or item["start"] is not None and (
                        previous["start"] is None or (item.get("published") or 0) > (previous.get("published") or 0))):
                    chosen[item["id"]] = item
            for ident, item in chosen.items():
                if item["game"] != game:
                    raise ValueError("公告所属游戏不一致")
                old = existing.get(ident)
                item["verified_at"] = now if item["start"] is not None else 0
                if old:
                    if item["start"] is None and warning:
                        for field in ("start", "evidence", "body"):
                            item[field] = old[field]
                        item["verified_at"] = old.get("verified_at", old["seen_at"])
                    item.update(state=old["state"], mail=old["mail"], notified_at=old["notified_at"],
                                late=old["late"])
                    if item["state"] == "baseline" and item["start"] is not None and item["start"] - lead > now:
                        item["state"] = "waiting"
                    if "lead_hours" in old:
                        item["lead_hours"] = old["lead_hours"]
                    if item["state"] not in ("notified", "baseline"):
                        item["state"] = "waiting" if item["start"] is not None else "unknown"
                else:
                    state = "unknown" if item["start"] is None else "waiting"
                    if baseline and item["start"] is not None and item["start"] - lead <= now:
                        state = "baseline"
                    item.update(state=state, mail="", notified_at=None, late=False)
                if not config[game] and item["state"] in ("waiting", "unknown"):
                    item["state"] = "cancelled"
                item["seen_at"] = now
                self.put_release(db, item)
            # Keep recent evidence and sent records; bound growing history.
            for item in existing.values():
                if item["game"] == game and item["id"] not in chosen:
                    if item["state"] in ("waiting", "unknown"):
                        item["state"] = "withdrawn"
                    if item["mail"] == "pending":
                        item["mail"] = "已取消"
                    self.put_release(db, item)
                if (item.get("start") or item["seen_at"]) < now - 366 * 86400:
                    db.execute("DELETE FROM releases WHERE id=?", (item["id"],))
        self.source(game, now, warning=warning)

    def remind(self, now):
        config, hours = self.configuration()
        lead, sources = hours * 3600, self.sources()
        releases = self.releases()
        notified = {(r["game"], r["start"]) for r in releases if r["notified_at"]}
        with self.connection() as db:
            for item in releases:
                if item["state"] != "waiting" or not config[item["game"]] or item["start"] is None:
                    continue
                if item["start"] <= now:
                    item["state"] = "expired"
                elif now >= item["start"] - lead:
                    meta = sources[item["game"]]
                    if (meta["error"] or now - meta["last_success"] > MAX_AGE
                            or now - item.get("verified_at", item["seen_at"]) > MAX_AGE):
                        continue
                    key = item["game"], item["start"]
                    if key in notified:
                        item["state"] = "duplicate"
                    else:
                        item.update(state="notified", notified_at=now,
                                    late=now > item["start"] - lead + 120, lead_hours=hours,
                                    mail="pending" if config["email"] else "未启用")
                        notified.add(key)
                else:
                    continue
                self.put_release(db, item)

    def mail_state(self, ident, state):
        with self.connection() as db:
            row = db.execute("SELECT payload FROM releases WHERE id=?", (ident,)).fetchone()
            item = json.loads(row[0])
            item["mail"] = state
            self.put_release(db, item)
