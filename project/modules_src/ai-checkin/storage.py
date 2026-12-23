import gzip
import json
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from plugin_storage import prepare_database, private_secret

from .platform_http import PlatformError, b64, unb64


SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT NOT NULL, variant TEXT NOT NULL DEFAULT 'default',
    uid TEXT NOT NULL, name TEXT, secret_enc TEXT NOT NULL, auto_enabled INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active', expires_at TEXT, last_quota_json TEXT, last_checkin_day TEXT,
    fail_count INTEGER NOT NULL DEFAULT 0, next_run_at INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE(provider, variant, uid)
);
CREATE TABLE IF NOT EXISTS checkin_journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    day TEXT NOT NULL, status TEXT NOT NULL, amount REAL, message TEXT, detail_json TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(account_id, day)
);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER NOT NULL, provider TEXT NOT NULL, day TEXT NOT NULL,
    kind TEXT NOT NULL, amount REAL, message TEXT, at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER NOT NULL, at TEXT NOT NULL, day TEXT NOT NULL,
    quota_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
    account_id INTEGER, detail_json TEXT
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS signin_retry (
    account_id INTEGER REFERENCES accounts(id) ON DELETE CASCADE,
    day TEXT, due INTEGER, used INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(account_id, day)
);
CREATE INDEX IF NOT EXISTS idx_history_account_day ON history(account_id, day);
CREATE INDEX IF NOT EXISTS idx_snapshots_account ON snapshots(account_id, at);
CREATE INDEX IF NOT EXISTS idx_journal_account_day ON checkin_journal(account_id, day);
CREATE INDEX IF NOT EXISTS idx_ai_history_day ON history(kind, day);
"""


def aad(record):
    return ":".join(record[key] for key in ("provider", "variant", "uid")).encode()


class Storage:
    def __init__(self, directory):
        self.directory = Path(directory) / "credit"
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.directory / "creditdock.db"
        key = self.directory / "master.key"
        if not key.is_file() and self.path.is_file():
            with self.connection(readonly=True) as db:
                exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='accounts'").fetchone()
                if exists and db.execute("SELECT 1 FROM accounts LIMIT 1").fetchone():
                    raise PlatformError("FORMAT", "AI 数据库已有账号，请恢复对应的 master.key")
        self.key = private_secret(key, lambda: secrets.token_bytes(32), 33)
        if len(self.key) != 32:
            raise PlatformError("FORMAT", "AI 密钥文件无效，请恢复原密钥")
        self.cipher = AESGCM(self.key)
        prepare_database(self.path)
        self.validate_existing()
        with self.connection() as db:
            if db.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
                db.execute("PRAGMA journal_mode=DELETE")
            db.executescript(SCHEMA)

    def validate_existing(self):
        with closing(sqlite3.connect(":memory:")) as expected, self.connection(readonly=True) as db:
            expected.executescript(SCHEMA)
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            if "accounts" in tables and db.execute("SELECT 1 FROM accounts LIMIT 1").fetchone():
                if not {"checkin_journal", "history", "settings"} <= tables:
                    raise PlatformError("FORMAT", "AI 业务备份缺少签到记录或设置表")
            for (name,) in expected.execute("SELECT name FROM sqlite_schema WHERE type='table'"):
                if name not in tables or name == "sqlite_sequence":
                    continue
                required = {tuple(row)[1:4] + (row[5],) for row in expected.execute(f"PRAGMA table_info({name})")}
                actual = {tuple(row)[1:4] + (row[5],) for row in db.execute(f"PRAGMA table_info({name})")}
                if not required <= actual:
                    raise PlatformError("FORMAT", "AI 数据库结构不完整，请检查业务备份")
            if "accounts" in tables:
                for row in db.execute("SELECT provider,variant,uid,secret_enc FROM accounts"):
                    self.open(row)

    @contextmanager
    def connection(self, *, readonly=False):
        filename = self.path.resolve().as_uri() + "?mode=ro" if readonly else self.path
        with closing(sqlite3.connect(filename, uri=readonly, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            yield db

    def seal(self, cred):
        nonce = secrets.token_bytes(12)
        ciphertext = self.cipher.encrypt(nonce, json.dumps(cred, ensure_ascii=False).encode(), aad(cred))
        return ".".join(("v1", b64(nonce), b64(ciphertext[-16:]), b64(ciphertext[:-16])))

    def open(self, record):
        try:
            version, nonce, tag, payload = record["secret_enc"].split(".")
            if version != "v1":
                raise ValueError("Unknown envelope version")
            credential = json.loads(self.cipher.decrypt(unb64(nonce), unb64(payload) + unb64(tag), aad(record)))
            if not isinstance(credential, dict) or aad(credential) != aad(record):
                raise ValueError("Account identity mismatch")
        except (InvalidTag, ValueError, UnicodeError, TypeError, KeyError) as exc:
            raise PlatformError("FORMAT", "AI 凭据无法解密，请核对账号库与密钥") from exc
        return credential

    def backup(self, stem, keep, include_key):
        destination = self.directory / "backups"
        destination.mkdir(exist_ok=True, mode=0o700)
        name, key_name = f"creditmate-{stem}.db.gz", f"key-{stem}.txt"
        with tempfile.TemporaryDirectory(dir=destination) as directory:
            stage = Path(directory)
            snapshot = stage / "snapshot.db"
            prepare_database(snapshot)
            with self.connection(readonly=True) as source, closing(sqlite3.connect(snapshot)) as target:
                source.backup(target)
                if target.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise PlatformError("FORMAT", "AI 备份数据库完整性检查失败")
                target.execute("PRAGMA journal_mode=DELETE")
            compressed = stage / name
            prepare_database(compressed)
            with snapshot.open("rb") as source, compressed.open("wb") as raw:
                with gzip.GzipFile(fileobj=raw, mode="wb") as output:
                    shutil.copyfileobj(source, output)
                raw.flush()
                os.fsync(raw.fileno())
            with snapshot.open("rb") as original, gzip.open(compressed, "rb") as verified:
                while chunk := original.read(1024 * 1024):
                    if chunk != verified.read(len(chunk)):
                        raise PlatformError("FORMAT", "AI 备份内容校验失败")
                if verified.read(1):
                    raise PlatformError("FORMAT", "AI 备份内容校验失败")
            if include_key:
                staged_key = stage / key_name
                prepare_database(staged_key)
                with staged_key.open("wb") as stream:
                    stream.write(self.key)
                    stream.flush()
                    os.fsync(stream.fileno())
                staged_key.replace(destination / key_name)
            try:
                compressed.replace(destination / name)
            except OSError:
                if include_key:
                    (destination / key_name).unlink(missing_ok=True)
                raise
        older = sorted((file for file in destination.glob("creditmate-*.db.gz") if file.name != name),
                       key=lambda file: file.stat().st_mtime, reverse=True)
        for file in older[keep - 1:]:
            try:
                file.unlink()
                (destination / ("key-" + file.name.removeprefix("creditmate-").removesuffix(".db.gz") + ".txt")).unlink(missing_ok=True)
            except OSError:
                pass
        for key in destination.glob("key-*.txt"):
            if not re.fullmatch(r"key-\d{4}-\d{2}-\d{2}-\d+-[a-f0-9]{32}\.txt", key.name):
                continue
            paired = destination / ("creditmate-" + key.name.removeprefix("key-").removesuffix(".txt") + ".db.gz")
            if not paired.exists():
                try:
                    key.unlink()
                except OSError:
                    pass
        return name
