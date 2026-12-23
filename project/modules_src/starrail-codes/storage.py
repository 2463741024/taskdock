import sqlite3
import uuid
from dataclasses import dataclass

from plugin_storage import Database


CODES_TABLE = """
CREATE TABLE IF NOT EXISTS codes (
    code_key TEXT PRIMARY KEY,
    code TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'miyoushe',
    to_get_time INTEGER,
    expire_at INTEGER,
    discovered_at INTEGER NOT NULL,
    claimed INTEGER NOT NULL DEFAULT 0
        CHECK (claimed IN (0, 1)),
    claimed_at INTEGER,
    notified_at INTEGER,
    notify_state TEXT NOT NULL DEFAULT ''
        CHECK (notify_state IN ('', 'sending', 'sent', 'uncertain', 'failed')),
    notify_key TEXT NOT NULL DEFAULT ''
);"""

CODES_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_codes_pending ON codes (notify_state, notified_at, expire_at);",
    "CREATE INDEX IF NOT EXISTS idx_codes_discovered ON codes (discovered_at DESC);",
    "CREATE INDEX IF NOT EXISTS idx_codes_notify_key ON codes (notify_key) WHERE notify_key <> '';",
)

SCHEMA = CODES_TABLE + "\n".join(CODES_INDEXES) + """

CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    auto_check INTEGER NOT NULL DEFAULT 1
        CHECK (auto_check IN (0, 1)),
    interval_hours INTEGER NOT NULL DEFAULT 6
        CHECK (interval_hours BETWEEN 1 AND 168),
    email_enabled INTEGER NOT NULL DEFAULT 1
        CHECK (email_enabled IN (0, 1)),
    last_checked_at INTEGER,
    next_check_at INTEGER,
    last_status TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    last_warning TEXT NOT NULL DEFAULT ''
);

INSERT OR IGNORE INTO settings (id) VALUES (1);
"""


@dataclass(frozen=True)
class CodeRecord:
    code: str
    title: str = ""
    source: str = "miyoushe"
    to_get_time: int | None = None
    expire_at: int | None = None


@dataclass(frozen=True)
class NotifyBatch:
    key: str
    codes: tuple[CodeRecord, ...]


class Store:
    def __init__(self, directory):
        self.database = Database(
            directory,
            SCHEMA,
            filename="starrail_codes.db",
        )

        # A previous SMTP submission may already have been accepted.
        with self.database.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            # SQLite cannot extend the old notify_state CHECK in place.
            schema = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='codes'").fetchone()[0]
            if "'failed'" not in schema:
                db.execute("ALTER TABLE codes RENAME TO codes_v1")
                db.execute(CODES_TABLE)
                fields = ("code_key,code,title,source,to_get_time,expire_at,discovered_at,claimed,"
                          "claimed_at,notified_at,notify_state,notify_key")
                db.execute(f"INSERT INTO codes ({fields}) SELECT {fields} FROM codes_v1")
                db.execute("DROP TABLE codes_v1")
                for index in CODES_INDEXES:
                    db.execute(index)

            settings_columns = {
                row[1]
                for row in db.execute("PRAGMA table_info(settings)")
            }
            if "last_warning" not in settings_columns:
                db.execute(
                    "ALTER TABLE settings ADD COLUMN last_warning "
                    "TEXT NOT NULL DEFAULT ''"
                )

            recovered = db.execute(
                """
                UPDATE codes
                   SET notify_state = 'uncertain'
                 WHERE notify_state = 'sending'
                """
            ).rowcount

            if recovered:
                db.execute(
                    """
                    UPDATE settings
                       SET last_status = 'uncertain',
                           last_error = ?
                     WHERE id = 1
                    """,
                    (
                        f"上次停止时有 {recovered} 个兑换码的邮件"
                        "投递结果不明，请核实收件箱",
                    ),
                )

    @staticmethod
    def _settings(db):
        db.row_factory = sqlite3.Row
        row = db.execute(
            """
            SELECT auto_check, interval_hours, email_enabled,
                   last_checked_at, next_check_at,
                   last_status, last_error, last_warning
              FROM settings
             WHERE id = 1
            """
        ).fetchone()

        result = dict(row)
        result["auto_check"] = bool(result["auto_check"])
        result["email_enabled"] = bool(result["email_enabled"])
        return result

    def settings(self):
        with self.database.connection() as db:
            return self._settings(db)

    def save_settings(
        self,
        *,
        auto_check,
        interval_hours,
        email_enabled,
        now,
    ):
        if type(auto_check) is not bool:
            raise ValueError("自动检查设置无效")

        if type(email_enabled) is not bool:
            raise ValueError("邮件通知设置无效")

        if type(interval_hours) is not int or not 1 <= interval_hours <= 168:
            raise ValueError("检查间隔必须为 1 至 168 的整数")

        with self.database.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = self._settings(db)

            if not auto_check:
                next_check_at = None
            elif not previous["auto_check"]:
                next_check_at = now
            elif interval_hours != previous["interval_hours"]:
                last = previous["last_checked_at"]
                next_check_at = (
                    now if last is None
                    else max(now, last + interval_hours * 3600)
                )
            else:
                next_check_at = previous["next_check_at"]

            db.execute(
                """
                UPDATE settings
                   SET auto_check = ?,
                       interval_hours = ?,
                       email_enabled = ?,
                       next_check_at = ?
                 WHERE id = 1
                """,
                (
                    int(auto_check),
                    interval_hours,
                    int(email_enabled),
                    next_check_at,
                ),
            )

            return self._settings(db)

    @staticmethod
    def _record_check(db, now, status, error, warning=""):
        db.execute(
            """
            UPDATE settings
               SET last_checked_at = ?,
                   next_check_at =
                       CASE
                           WHEN auto_check = 1
                           THEN ? + interval_hours * 3600
                           ELSE NULL
                       END,
                   last_status = ?,
                   last_error = ?,
                   last_warning = ?
             WHERE id = 1
            """,
            (
                now,
                now,
                status,
                str(error or "")[:500],
                str(warning or "")[:500],
            ),
        )

    def record_failure(self, now, error):
        with self.database.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._record_check(db, now, "error", error, warning=error)

    def save_collection(self, records, now, *, warning=""):
        inserted = 0

        with self.database.connection() as db:
            db.execute("BEGIN IMMEDIATE")

            for item in records:
                code = item.code.strip()
                if not code:
                    continue

                key = code.upper()
                clean_title = " ".join((item.title or "").split())[:160]

                result = db.execute(
                    """
                    INSERT INTO codes (
                        code_key, code, title, source,
                        to_get_time, expire_at, discovered_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(code_key) DO NOTHING
                    """,
                    (
                        key,
                        code,
                        clean_title,
                        item.source,
                        item.to_get_time,
                        item.expire_at,
                        now,
                    ),
                )

                if result.rowcount:
                    inserted += 1
                    continue

                # Refresh metadata without resetting user or mail state.
                db.execute(
                    """
                    UPDATE codes
                       SET title = CASE
                               WHEN ? <> '' THEN ?
                               ELSE title
                           END,
                           source = ?,
                           to_get_time = COALESCE(?, to_get_time),
                           expire_at = COALESCE(?, expire_at)
                     WHERE code_key = ?
                    """,
                    (
                        clean_title,
                        clean_title,
                        item.source,
                        item.to_get_time,
                        item.expire_at,
                        key,
                    ),
                )

            # Commit collection and scheduling before invoking SMTP.
            self._record_check(db, now, "collected", "", warning)

        return inserted

    def set_status(self, status, error=""):
        with self.database.connection() as db:
            db.execute(
                """
                UPDATE settings
                   SET last_status = ?,
                       last_error = ?
                 WHERE id = 1
                """,
                (status, error[:500]),
            )

    def set_claimed(self, code, claimed, now):
        if not isinstance(code, str) or not code.strip():
            raise ValueError("兑换码不能为空")

        if type(claimed) is not bool:
            raise ValueError("领取状态必须为布尔值")

        key = code.strip().upper()

        with self.database.connection() as db:
            db.execute("BEGIN IMMEDIATE")

            result = db.execute(
                """
                UPDATE codes
                   SET claimed = ?,
                       claimed_at = CASE
                           WHEN ? = 0 THEN NULL
                           ELSE COALESCE(claimed_at, ?)
                       END
                 WHERE code_key = ?
                """,
                (
                    int(claimed),
                    int(claimed),
                    now,
                    key,
                ),
            )

            if result.rowcount != 1:
                raise ValueError("未找到此兑换码")

    def claim_unnotified_batch(self, now):
        with self.database.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.row_factory = sqlite3.Row

            rows = db.execute(
                """
                SELECT code_key, code, title, source,
                       to_get_time, expire_at
                  FROM codes
                 WHERE notified_at IS NULL
                   AND notify_state = ''
                   AND (expire_at IS NULL OR expire_at > ?)
                 ORDER BY discovered_at, code_key
                """,
                (now,),
            ).fetchall()

            if not rows:
                return None

            key = uuid.uuid4().hex

            db.execute(
                """
                UPDATE codes
                   SET notify_state = 'sending',
                       notify_key = ?
                 WHERE notified_at IS NULL
                   AND notify_state = ''
                   AND (expire_at IS NULL OR expire_at > ?)
                """,
                (key, now),
            )

            records = tuple(
                CodeRecord(
                    code=row["code"],
                    title=row["title"],
                    source=row["source"],
                    to_get_time=row["to_get_time"],
                    expire_at=row["expire_at"],
                )
                for row in rows
            )

            return NotifyBatch(key=key, codes=records)

    def finish_notify_batch(self, key, outcome, now, error=""):
        if not isinstance(key, str) or not key:
            raise ValueError("邮件批次标识无效")

        if outcome == "sent":
            state = "sent"
            notified_at = now
            retained_key = key
            status = "sent"
        elif outcome in ("retry", "disabled"):
            state = ""
            notified_at = None
            retained_key = ""
            status = outcome
        else:
            state = "failed" if outcome == "failed" else "uncertain"
            notified_at = None
            retained_key = key
            status = state

        with self.database.connection() as db:
            db.execute("BEGIN IMMEDIATE")

            result = db.execute(
                """
                UPDATE codes
                   SET notify_state = ?,
                       notified_at = ?,
                       notify_key = ?
                 WHERE notify_key = ?
                   AND notify_state = 'sending'
                   AND notified_at IS NULL
                """,
                (
                    state,
                    notified_at,
                    retained_key,
                    key,
                ),
            )

            if not result.rowcount:
                raise RuntimeError("邮件批次不存在或已完成")

            db.execute(
                """
                UPDATE settings
                   SET last_status = ?,
                       last_error = ?
                 WHERE id = 1
                """,
                (status, error[:500]),
            )

            return result.rowcount

    def snapshot(self, now):
        with self.database.connection() as db:
            db.execute("BEGIN")
            db.row_factory = sqlite3.Row
            settings = self._settings(db)

            rows = db.execute(
                """
                SELECT code_key, code, title, source,
                       to_get_time, expire_at, discovered_at,
                       claimed, claimed_at,
                       notified_at, notify_state
                  FROM codes
                 ORDER BY
                       CASE
                           WHEN expire_at IS NOT NULL
                            AND expire_at <= ?
                           THEN 1 ELSE 0
                       END,
                       discovered_at DESC,
                       code_key
                """,
                (now,),
            ).fetchall()

            codes = []

            for row in rows:
                item = dict(row)
                item["claimed"] = bool(item["claimed"])
                expiry = item["expire_at"]
                item["expired"] = expiry is not None and expiry <= now
                codes.append(item)

        summary = {
            "total": len(codes),
            "available": sum(
                not item["expired"] and not item["claimed"]
                for item in codes
            ),
            "claimed": sum(item["claimed"] for item in codes),
            "expired": sum(item["expired"] for item in codes),
            "pending": sum(
                not item["expired"]
                and item["notified_at"] is None
                and item["notify_state"] == ""
                for item in codes
            ),
            "uncertain": sum(
                item["notify_state"] == "uncertain"
                for item in codes
            ),
        }

        return {
            "settings": settings,
            "codes": codes,
            "summary": summary,
            "now": now,
        }
