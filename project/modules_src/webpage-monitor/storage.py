import json
import math
import re
import sqlite3
import uuid
from plugin_storage import Database
from monitor_rules import keywords, pattern_value
from .fetch import selector_parts, url_value

FLAGS = {"save_text": False, "email_diff": False}
RULES = {"include": [], "exclude": [], "pattern": "", "ignore": [], "threshold": None}
SNAPSHOT_LIMIT = 1024
EXCERPT_LIMIT = 120


def difference(before, after):
    start = next((i for i, (a, b) in enumerate(zip(before, after)) if a != b), min(len(before), len(after)))
    if before == after:
        return {"note": "变化位于保存片段之外"}
    left = max(0, start - 18)
    def excerpt(value):
        return ("…" if left else "") + value[left:left + EXCERPT_LIMIT] + ("…" if len(value) > left + EXCERPT_LIMIT else "")
    return {"before": excerpt(before), "after": excerpt(after)}


def validate(data):
    if not isinstance(data, dict) or set(data) - FLAGS.keys() - RULES.keys() != {"name", "url", "mode", "selector", "interval", "enabled", "email"}:
        raise ValueError("监控设置字段无效")
    data = {**FLAGS, **RULES, **data}
    if (any(type(data[key]) is not bool for key in FLAGS)
            or data["save_text"] and (data["mode"] not in ("css", "json") or not data["selector"])
            or data["email_diff"] and not (data["save_text"] and data["email"])):
        raise ValueError("文字对照需指定区域或字段，邮件摘要还需启用变化邮件")
    name = data["name"]
    if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 80
            or re.search(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", name)):
        raise ValueError("名称为 1 至 80 字符，不可含控制字符")
    if (data["mode"] not in ("text", "css", "json") or type(data["interval"]) is not int
            or not 5 <= data["interval"] <= 10080 or type(data["enabled"]) is not bool or type(data["email"]) is not bool
            or not isinstance(data["selector"], str) or len(data["selector"]) > 200):
        raise ValueError("监控模式或间隔无效（5 至 10080 分钟）")
    if data["mode"] == "css":
        selector_parts(data["selector"])
    elif data["mode"] == "json":
        if data["selector"] and not re.fullmatch(r"[\w-]+(?:\.[\w-]+)*", data["selector"]):
            raise ValueError("JSON 路径使用点分隔的字段名或数组下标，留空为整个 JSON")
    elif data["selector"]:
        raise ValueError("全文模式无需选择器")
    data["include"], data["exclude"] = keywords(data["include"]), keywords(data["exclude"])
    data["pattern"] = pattern_value(data["pattern"])
    ignore = data["ignore"]
    if not isinstance(ignore, list) or len(ignore) > 8 or (ignore and data["mode"] == "json"):
        raise ValueError("只可为 HTML 网页指定最多 8 个忽略区域")
    for rule in ignore:
        selector_parts(rule)
    threshold = data["threshold"]
    if threshold is not None:
        if (not isinstance(threshold, dict) or set(threshold) != {"op", "value"}
                or threshold["op"] not in ("above", "below")
                or type(threshold["value"]) not in (float, int)
                or abs(threshold["value"]) > 1e100 or not math.isfinite(threshold["value"])
                or data["mode"] != "json" or not data["selector"]
                or data["include"] or data["exclude"] or data["pattern"]):
            raise ValueError("数值阈值需要指定 JSON 数值字段，不能同时使用文本规则")
    return dict(data, name=name.strip(), url=url_value(data["url"]))


class Store(Database):
    def __init__(self, directory):
        super().__init__(directory, """
CREATE TABLE IF NOT EXISTS monitor (
 id TEXT PRIMARY KEY, config TEXT, digest TEXT NOT NULL DEFAULT '',
 checked INTEGER NOT NULL DEFAULT 0, next_at INTEGER NOT NULL DEFAULT 0,
 failures INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS history (
 id INTEGER PRIMARY KEY, monitor TEXT, at INTEGER, state TEXT, detail TEXT, mail TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS snippet (
 monitor TEXT PRIMARY KEY, current TEXT NOT NULL, previous TEXT, history_id INTEGER);
""")
        with self.connection() as db:
            db.execute("UPDATE history SET mail='uncertain' WHERE mail='sending'")

    def monitors(self):
        with self.connection() as db:
            rows = db.execute("SELECT * FROM monitor ORDER BY rowid").fetchall()
        return [dict(id=row[0], **{**FLAGS, **RULES, **json.loads(row[1])}, baseline=bool(row[2]), checked=row[3],
                     next_at=row[4], failures=row[5], error=row[6]) for row in rows]

    def save(self, data, ident=None):
        config = validate(data)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if ident is None:
                if db.execute("SELECT count(*) FROM monitor").fetchone()[0] >= 30:
                    raise ValueError("最多添加 30 个监控")
                ident = uuid.uuid4().hex
                db.execute("INSERT INTO monitor (id,config) VALUES (?,?)", (ident, json.dumps(config)))
            else:
                old = db.execute("SELECT config FROM monitor WHERE id=?", (ident,)).fetchone()
                if not old:
                    raise ValueError("监控不存在")
                old = json.loads(old[0])
                old = {**RULES, **old}
                reset = any(old[key] != config[key] for key in ("url", "mode", "selector", "ignore", "threshold"))
                db.execute("UPDATE monitor SET config=?, next_at=0, failures=0,error='' WHERE id=?",
                           (json.dumps(config), ident))
                if reset:
                    db.execute("UPDATE monitor SET digest='',checked=0 WHERE id=?", (ident,))
                if reset or not config["save_text"]:
                    db.execute("DELETE FROM snippet WHERE monitor=?", (ident,))
        return ident

    def remove(self, ident):
        with self.connection() as db:
            if not db.execute("DELETE FROM monitor WHERE id=?", (ident,)).rowcount:
                raise ValueError("监控不存在")
            db.execute("DELETE FROM history WHERE monitor=?", (ident,))
            db.execute("DELETE FROM snippet WHERE monitor=?", (ident,))

    def success(self, ident, digest, now, text=None):
        with self.connection() as db:
            old = db.execute("SELECT digest,config FROM monitor WHERE id=?", (ident,)).fetchone()
            if not old:
                raise ValueError("监控不存在")
            config = json.loads(old[1])
            state = "baseline" if not old[0] else "unchanged" if old[0] == digest else "changed"
            db.execute("UPDATE monitor SET digest=?,checked=?,next_at=?,failures=0,error='' WHERE id=?",
                       (digest, now, now + config["interval"] * 60, ident))
            detail = {"baseline": "已建立基线，不发送通知", "unchanged": "内容无变化", "changed": "监控内容已变化"}[state]
            cursor = db.execute("INSERT INTO history (monitor,at,state,detail) VALUES (?,?,?,?)",
                                (ident, now, state, detail))
            if config.get("save_text") and text is not None:
                current = text[:SNAPSHOT_LIMIT]
                if state == "changed":
                    db.execute("UPDATE snippet SET previous=current,current=?,history_id=? WHERE monitor=?",
                               (current, cursor.lastrowid, ident))
                db.execute("INSERT OR IGNORE INTO snippet(monitor,current) VALUES (?,?)", (ident, current))
            self.prune(db)
            return state, cursor.lastrowid

    def failure(self, ident, now, detail):
        with self.connection() as db:
            row = db.execute("SELECT failures,config FROM monitor WHERE id=?", (ident,)).fetchone()
            if not row:
                return
            failures = min(row[0] + 1, 20)
            interval = min(json.loads(row[1])["interval"] * 60 * 2 ** min(failures, 8), 604800)
            db.execute("UPDATE monitor SET checked=?,next_at=?,failures=?,error=? WHERE id=?",
                       (now, now + interval, failures, detail, ident))
            db.execute("INSERT INTO history (monitor,at,state,detail) VALUES (?,?,'failed',?)", (ident, now, detail))
            self.prune(db)

    @staticmethod
    def prune(db):
        db.execute("DELETE FROM history WHERE id NOT IN (SELECT id FROM history ORDER BY id DESC LIMIT 1000)")

    def mail(self, ident, state):
        with self.connection() as db:
            db.execute("UPDATE history SET mail=? WHERE id=?", (state, ident))

    def history(self):
        with self.connection() as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("""SELECT h.*,s.previous,s.current FROM history h LEFT JOIN snippet s
                              ON s.monitor=h.monitor AND s.history_id=h.id ORDER BY h.id DESC LIMIT 200""")
            result = []
            for row in rows:
                item = dict(row)
                before, after = item.pop("previous"), item.pop("current")
                if before is not None:
                    item["diff"] = difference(before, after)
                result.append(item)
            return result

    def mail_difference(self, history):
        with self.connection() as db:
            row = db.execute("SELECT previous,current FROM snippet WHERE history_id=?", (history,)).fetchone()
            return difference(*row) if row and row[0] is not None else {}
