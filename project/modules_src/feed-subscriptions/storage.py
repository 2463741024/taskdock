import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

from plugin_storage import Database
from monitor_rules import PatternTimeout, keywords, matcher, pattern_value
from .feeds import public_url

TZ = timezone(timedelta(hours=8))
SCHEMA = """
CREATE TABLE IF NOT EXISTS feed(id TEXT PRIMARY KEY, name TEXT, url TEXT UNIQUE, words TEXT,
    enabled INTEGER, minutes INTEGER, baseline INTEGER DEFAULT 0, checked INTEGER DEFAULT 0,
    next_at INTEGER DEFAULT 0, error TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS seen(feed TEXT, key TEXT, at INTEGER, PRIMARY KEY(feed,key));
CREATE TABLE IF NOT EXISTS entry(feed TEXT, key TEXT, title TEXT, link TEXT, at INTEGER, batch TEXT,
    PRIMARY KEY(feed,key));
CREATE INDEX IF NOT EXISTS entry_unbatched ON entry(at) WHERE batch IS NULL;
CREATE TABLE IF NOT EXISTS digest(day TEXT PRIMARY KEY, body TEXT, mail TEXT);
CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY, email INTEGER);
INSERT OR IGNORE INTO settings VALUES (1,0);
"""


def digest_cutoff(now):
    cutoff = datetime.fromtimestamp(now, TZ).replace(hour=20, minute=0, second=0, microsecond=0)
    return cutoff - timedelta(days=1) if cutoff.timestamp() > now else cutoff


class Store(Database):
    def __init__(self, directory):
        super().__init__(directory, SCHEMA)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if "rules" not in {column[1] for column in db.execute("PRAGMA table_info(feed)")}:
                db.execute("ALTER TABLE feed ADD COLUMN rules TEXT NOT NULL DEFAULT '{}'")
            db.execute("UPDATE digest SET mail='待核实' WHERE mail='发送中'")

    def feeds(self):
        with self.connection() as db:
            db.row_factory = sqlite3.Row
            return [{**{key: row[key] for key in row.keys() if key != "rules"},
                     "words": json.loads(row["words"]), "enabled": bool(row["enabled"]),
                     "exclude": json.loads(row["rules"]).get("exclude", []),
                     "pattern": json.loads(row["rules"]).get("pattern", "")}
                    for row in db.execute("SELECT * FROM feed ORDER BY name,id")]

    def save(self, data):
        name, url, words = data.get("name"), public_url(data.get("url")), data.get("words")
        ident, enabled, minutes = data.get("id"), data.get("enabled"), data.get("minutes")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
            raise ValueError("名称须为 1 至 80 字")
        words = json.dumps(keywords(words), ensure_ascii=False)
        rules = json.dumps({"exclude": keywords(data.get("exclude", [])),
                            "pattern": pattern_value(data.get("pattern", ""))}, ensure_ascii=False)
        if type(enabled) is not bool or type(minutes) is not int or not 15 <= minutes <= 1440:
            raise ValueError("检查间隔须为 15 至 1440 分钟，并指定自动同步开关")
        if ident is not None and not isinstance(ident, str):
            raise ValueError("订阅编号无效")
        try:
            with self.connection() as db:
                if ident is None:
                    if db.execute("SELECT COUNT(*) FROM feed").fetchone()[0] >= 30:
                        raise ValueError("最多可添加 30 个订阅")
                    ident = uuid.uuid4().hex
                    db.execute("INSERT INTO feed(id,name,url,words,enabled,minutes,rules) VALUES(?,?,?,?,?,?,?)",
                               (ident, name.strip(), url, words, enabled, minutes, rules))
                else:
                    old = db.execute("SELECT url,checked FROM feed WHERE id=?", (ident,)).fetchone()
                    if not old:
                        raise ValueError("订阅不存在")
                    if old[0] != url:
                        self.clear(db, ident)
                        db.execute("UPDATE feed SET baseline=0,checked=0,error='' WHERE id=?", (ident,))
                    db.execute("UPDATE feed SET name=?,url=?,words=?,enabled=?,minutes=?,rules=?,next_at=? WHERE id=?",
                               (name.strip(), url, words, enabled, minutes, rules,
                                old[1] + minutes * 60 if old[0] == url and old[1] else 0, ident))
        except sqlite3.IntegrityError:
            raise ValueError("这个网址已订阅") from None
        return ident

    def import_sources(self, sources):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            known = {row[0] for row in db.execute("SELECT url FROM feed")}
            added = 0
            for name, url in sources:
                if url in known:
                    continue
                if len(known) >= 30:
                    raise ValueError("导入后订阅总数将超过 30 个")
                db.execute("INSERT INTO feed(id,name,url,words,enabled,minutes) VALUES(?,?,?,'[]',0,60)",
                           (uuid.uuid4().hex, name, url))
                known.add(url)
                added += 1
        return added

    @staticmethod
    def clear(db, ident):
        db.execute("DELETE FROM seen WHERE feed=?", (ident,))
        db.execute("DELETE FROM entry WHERE feed=?", (ident,))

    def remove(self, ident):
        with self.connection() as db:
            if not db.execute("DELETE FROM feed WHERE id=?", (ident,)).rowcount:
                raise ValueError("订阅不存在")
            self.clear(db, ident)

    def record(self, row, entries, now):
        accepts = matcher(row["words"], row.get("exclude", []), row.get("pattern", ""), timeout=0.003)
        timeouts = 0
        with self.connection() as db:
            for key, (title, link) in entries.items():
                if db.execute("UPDATE seen SET at=? WHERE feed=? AND key=?", (now, row["id"], key)).rowcount:
                    continue
                try:
                    matched = row["baseline"] and accepts(title)
                except PatternTimeout:
                    timeouts += 1
                    continue
                db.execute("INSERT INTO seen VALUES(?,?,?)", (row["id"], key, now))
                if matched:
                    db.execute("INSERT OR IGNORE INTO entry VALUES(?,?,?,?,?,NULL)", (row["id"], key, title, link, now))
            db.execute("DELETE FROM seen WHERE feed=? AND at<?", (row["id"], now - 90 * 86400))
            error = f"{timeouts} 条标题正则匹配超时，待下次重试" if timeouts else ""
            db.execute("UPDATE feed SET baseline=1,checked=?,next_at=?,error=? WHERE id=?",
                       (now, now + row["minutes"] * 60, error, row["id"]))

    def failure(self, row, now, error):
        with self.connection() as db:
            db.execute("UPDATE feed SET checked=?,next_at=?,error=? WHERE id=?",
                       (now, now + row["minutes"] * 60, error, row["id"]))

    def records(self):
        with self.connection() as db:
            db.row_factory = sqlite3.Row
            items = db.execute("SELECT f.name,e.title,e.link,e.at FROM entry e JOIN feed f ON e.feed=f.id "
                               "ORDER BY e.at DESC,e.rowid LIMIT 100")
            return dict(entries=[dict(x) for x in items], digests=[dict(x) for x in db.execute(
                "SELECT * FROM digest ORDER BY day DESC LIMIT 30")],
                        email=bool(db.execute("SELECT email FROM settings WHERE id=1").fetchone()[0]))

    def email(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("邮件设置无效")
        with self.connection() as db:
            db.execute("UPDATE settings SET email=? WHERE id=1", (enabled,))

    def digest_due(self, now, within_seconds):
        cutoff = digest_cutoff(now)
        upcoming = cutoff + timedelta(days=1)
        candidates = (cutoff, upcoming) if upcoming.timestamp() <= now + within_seconds else (cutoff,)
        with self.connection() as db:
            return any(db.execute(
                """SELECT NOT EXISTS(SELECT 1 FROM digest WHERE day=?)
                      AND EXISTS(SELECT 1 FROM entry WHERE batch IS NULL AND at<=?)""",
                (stamp.date().isoformat(), int(stamp.timestamp()))).fetchone()[0]
                for stamp in candidates)

    def daily(self, now):
        cutoff = digest_cutoff(now)
        day, until = cutoff.date().isoformat(), int(cutoff.timestamp())
        with self.connection() as db:
            if db.execute("SELECT 1 FROM digest WHERE day=?", (day,)).fetchone():
                return
            sql = " FROM entry e JOIN feed f ON e.feed=f.id WHERE e.batch IS NULL AND e.at<=?"
            rows = db.execute("SELECT f.name,e.title,e.link" + sql + " ORDER BY e.at DESC,e.rowid LIMIT 30",
                              (until,)).fetchall()
            if not rows:
                return
            count = db.execute("SELECT count(*)" + sql, (until,)).fetchone()[0]
            body = f"{day} · 共 {count} 条新内容\n\n" + "\n\n".join(
                f"{name} · {title}" + ("\n" + link if link else "") for name, title, link in rows)
            if count > len(rows):
                body += "\n\n仅列出最近 30 条。"
            send = db.execute("SELECT email FROM settings WHERE id=1").fetchone()[0]
            db.execute("INSERT INTO digest VALUES(?,?,?)", (day, body, "发送中" if send else "仅站内"))
            db.execute("UPDATE entry SET batch=? WHERE batch IS NULL AND at<=?", (day, until))
            db.execute("DELETE FROM entry WHERE batch IS NOT NULL AND at<?", (now - 45 * 86400,))
            db.execute("DELETE FROM digest WHERE day < ?", ((cutoff.date() - timedelta(days=60)).isoformat(),))
            if send:
                return day, body

    def delivered(self, day, state):
        with self.connection() as db:
            db.execute("UPDATE digest SET mail=? WHERE day=?", (state, day))
