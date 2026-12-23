import json
import re
from plugin_storage import Database


def label(value, maximum=80):
    if not isinstance(value, str):
        return ""
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", "", value)[:maximum].strip()


class Store(Database):
    def __init__(self, directory):
        super().__init__(directory, """
CREATE TABLE IF NOT EXISTS account (
 id TEXT PRIMARY KEY, secret TEXT NOT NULL, profile TEXT NOT NULL,
 note TEXT NOT NULL DEFAULT '', valid INTEGER NOT NULL DEFAULT 1);
""")

    def accounts(self):
        with self.connection() as db:
            return [dict(json.loads(profile), id=ident, note=note, valid=bool(valid))
                    for ident, profile, note, valid in db.execute(
                        "SELECT id,profile,note,valid FROM account ORDER BY id")]

    def secret(self, ident):
        with self.connection() as db:
            row = db.execute("SELECT secret,valid FROM account WHERE id=?", (ident,)).fetchone()
        if not row:
            raise ValueError("账号不存在")
        if not row[1]:
            raise ValueError("账号认证已失效，请重新导入 Token")
        return self.decrypt(row[0])

    def save(self, ident, secret, profile, note=None):
        with self.connection() as db:
            old = db.execute("SELECT note FROM account WHERE id=?", (ident,)).fetchone()
            if not old and db.execute("SELECT count(*) FROM account").fetchone()[0] >= 20:
                raise ValueError("最多保存 20 个森空岛账号")
            db.execute("INSERT OR REPLACE INTO account VALUES (?,?,?,?,1)",
                       (ident, self.encrypt(secret), json.dumps(profile, ensure_ascii=False),
                        label(note, 40) if note is not None else old[0] if old else ""))

    def note(self, ident, value):
        if not isinstance(value, str) or len(value) > 40 or label(value, 40) != value.strip():
            raise ValueError("备注最多 40 字符，不可含控制字符")
        with self.connection() as db:
            if not db.execute("UPDATE account SET note=? WHERE id=?", (value.strip(), ident)).rowcount:
                raise ValueError("账号不存在")

    def invalidate(self, ident):
        with self.connection() as db:
            db.execute("UPDATE account SET valid=0 WHERE id=?", (ident,))

    def remove(self, ident):
        with self.connection() as db:
            if not db.execute("DELETE FROM account WHERE id=?", (ident,)).rowcount:
                raise ValueError("账号不存在")
