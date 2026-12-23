import json
import uuid
from plugin_storage import Database
from .miyoushe import nonce


class Store(Database):
    def __init__(self, directory):
        super().__init__(directory, """CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS account (uid TEXT PRIMARY KEY, credentials TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS account_note (uid TEXT PRIMARY KEY, note TEXT NOT NULL);""")

        self.migrate_legacy(("account", "account_note", "settings"), settings=("device",),
                            encrypted={"account": ("credentials",)})
        with self.connection() as db:
            device = {"id": str(uuid.uuid4()), "fp": "0000000000000", "name": nonce(12), "model": nonce()}
            db.execute("INSERT OR IGNORE INTO settings VALUES ('device', ?)", (json.dumps(device),))
            self.device = json.loads(db.execute("SELECT value FROM settings WHERE key='device'").fetchone()[0])

    def accounts(self):
        with self.connection() as db:
            return [dict(self.decrypt(row[0]), note=row[1] or "") for row in db.execute(
                "SELECT a.credentials, n.note FROM account a LEFT JOIN account_note n ON a.uid=n.uid ORDER BY a.uid")]

    def save_account_note(self, uid, note):
        if not isinstance(note, str) or len(note) > 40 or any(ord(char) < 32 or ord(char) == 127 for char in note):
            raise ValueError("备注最多 40 个字符，不可包含换行或控制字符")
        with self.connection() as db:
            if not db.execute("SELECT 1 FROM account WHERE uid=?", (uid,)).fetchone():
                return False
            db.execute("INSERT OR REPLACE INTO account_note VALUES (?, ?)", (uid, note.strip()))
        return True

    def save_account(self, account):
        with self.connection() as db:
            db.execute("INSERT OR REPLACE INTO account VALUES (?, ?)",
                       (account["uid"], self.encrypt(account)))

    def remove_account(self, uid):
        with self.connection() as db:
            removed = db.execute("DELETE FROM account WHERE uid=?", (uid,)).rowcount > 0
            db.execute("DELETE FROM account_note WHERE uid=?", (uid,))
            return removed

