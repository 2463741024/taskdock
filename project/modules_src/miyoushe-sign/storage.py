import hashlib
import time
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from plugin_storage import Database

GAME_ORDER = ("hk4e_cn", "hkrpg_cn", "nap_cn", "bh3_cn", "bh2_cn", "nxx_cn")


class Store(Database):
    def __init__(self, directory, accounts, settings, note, masked, role_label, games=None):
        super().__init__(directory, """CREATE TABLE IF NOT EXISTS checked (uid TEXT PRIMARY KEY, day TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS check_result (
                    day TEXT NOT NULL, account TEXT NOT NULL, target TEXT NOT NULL, label TEXT NOT NULL,
                    status TEXT NOT NULL, detail TEXT NOT NULL,
                    PRIMARY KEY (day, account, target)
                );
CREATE TABLE IF NOT EXISTS check_result_time (
                    day TEXT NOT NULL, account TEXT NOT NULL, target TEXT NOT NULL, at INTEGER NOT NULL,
                    PRIMARY KEY (day, account, target)
                );
CREATE TABLE IF NOT EXISTS completed_batch (day TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS retry_target (
 day TEXT, account TEXT, target TEXT, PRIMARY KEY(day,account,target));
CREATE TABLE IF NOT EXISTS automatic_retry (
 day TEXT PRIMARY KEY, due REAL, used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS retry_identity (id INTEGER PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sign_schedule (
 id INTEGER PRIMARY KEY CHECK(id=1), config TEXT NOT NULL, seed TEXT NOT NULL);""")

        self.accounts, self.settings, self.note = accounts, settings, note
        self.masked, self.role_label = masked, role_label
        self.games = games or {}
        with self.connection() as db:
            db.execute("INSERT OR IGNORE INTO retry_identity VALUES (1,?)", (str(uuid.uuid4()),))
            self.retry_id = db.execute("SELECT value FROM retry_identity WHERE id=1").fetchone()[0]
        self.migrate_legacy(("checked", "check_result", "completed_batch"))

    @staticmethod
    def _record(db, key, label, status, detail):
        saved = db.execute("""
            INSERT INTO check_result(day, account, target, label, status, detail)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(day, account, target) DO UPDATE
                SET status=excluded.status, detail=excluded.detail, label=excluded.label
                WHERE check_result.status != '成功'
            """, (*key, label, status, detail))
        if saved.rowcount:
            db.execute("INSERT OR REPLACE INTO check_result_time VALUES (?, ?, ?, ?)",
                       (*key, int(time.time())))
        return bool(saved.rowcount)

    def record_check(self, day, account, target, label, status, detail, *, eligible=False):
        key = (day, account, target)
        plan = self._retry_plan(day) if eligible and status == "失败" else None
        with self.connection() as db:
            if not self._record(db, key, label, status, detail):
                return
            self._retry_target(db, key, plan is not None)
            planned = plan and self._plan_retry(db, day, plan[0])
        if planned:
            self._note_plan(*plan)
        self.note(f"{label} · {status} · {detail}")

    @staticmethod
    def _retry_target(db, key, eligible):
        db.execute("DELETE FROM retry_target WHERE day=? AND account=? AND target=?", key)
        if eligible:
            db.execute("""INSERT INTO retry_target SELECT day,account,target FROM check_result
                WHERE day=? AND account=? AND target=? AND status='失败'""", key)

    def retry_target(self, day, account, target, eligible=None):
        with self.connection() as db:
            if eligible is not None:
                self._retry_target(db, (day, account, target), eligible)
            return db.execute("SELECT 1 FROM retry_target WHERE day=? AND account=? AND target=?",
                              (day, account, target)).fetchone() is not None

    def claim_target(self, day, account, target, label, *, force=False, automatic_retry=False,
                     consume_retry=False):
        key = (day, account, target)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT status FROM check_result WHERE day=? AND account=? AND target=?",
                             key).fetchone()
            if automatic_retry:
                # An earlier role lookup failure can stand for newly discovered game targets.
                source = target if old or target == "community" else "roles"
                if not db.execute("""SELECT 1 FROM retry_target JOIN check_result USING(day,account,target)
                        WHERE day=? AND account=? AND target=? AND status='失败'""",
                                  (day, account, source)).fetchone():
                    return False
                if consume_retry and not self._claim_retry(db, day):
                    return False
            elif old and (not force or old[0] in ("成功", "已完成", "待核实")):
                return False
            self._record(db, key, label, "待核实", "签到正在执行，若服务中断请核实结果")
            self._retry_target(db, key, False)
        return True

    def recovery_due(self, day):
        with self.connection() as db:
            row = db.execute("""SELECT at FROM check_result_time WHERE day=?
                                AND account='_batch' AND target='batch'""", (day,)).fetchone()
        return row[0] + 60 if row else None

    def target_state(self, day, account, target):
        with self.connection() as db:
            row = db.execute("SELECT status FROM check_result WHERE day=? AND account=? AND target=?",
                             (day, account, target)).fetchone()
            return row[0] if row else ""

    def _retry_plan(self, day, now=None):
        config = self.settings()
        moment = datetime.fromtimestamp(time.time() if now is None else now, ZoneInfo(config.get("timezone", "Asia/Shanghai")))
        due = None
        if moment.hour < 22:
            base = moment + timedelta(hours=6)
            if base > moment.replace(hour=22, minute=30, second=0, microsecond=0):
                base = moment.replace(hour=22, minute=0, second=0, microsecond=0)
            jitter = config.get("sign_jitter_minutes", 30)
            seed = f"{self.retry_id}:{day}:retry"
            offset = int(hashlib.sha256(seed.encode()).hexdigest()[:8], 16) % (2 * jitter + 1) - jitter
            due = min(moment.replace(hour=23, minute=59, second=59),
                      max(moment + timedelta(seconds=1), base + timedelta(minutes=offset))).timestamp()
        return due, moment, config.get("auto_sign")

    @staticmethod
    def _plan_retry(db, day, due):
        return db.execute("""INSERT OR IGNORE INTO automatic_retry(day,due)
            SELECT ?,? WHERE EXISTS (SELECT 1 FROM retry_target WHERE day=?)""", (day, due, day)).rowcount

    def plan_retry(self, day, now=None):
        plan = self._retry_plan(day, now)
        with self.connection() as db:
            saved = self._plan_retry(db, day, plan[0])
        if saved:
            self._note_plan(*plan)

    def _note_plan(self, due, moment, auto_sign):
        if auto_sign:
            if due is None:
                self.note("签到失败时间已过22:00，等待次日正常任务")
            else:
                planned = datetime.fromtimestamp(due, moment.tzinfo).strftime("%H:%M:%S")
                self.note(f"签到失败项将在 {planned} 自动重试一次")

    def retry_due(self, day):
        with self.connection() as db:
            row = db.execute("""SELECT due FROM automatic_retry WHERE day=? AND used=0
                AND EXISTS (SELECT 1 FROM retry_target JOIN check_result USING(day,account,target)
                            WHERE day=? AND status='失败')""", (day, day)).fetchone()
            return row[0] if row else None

    def retry_targets(self, day):
        with self.connection() as db:
            return set(db.execute("""SELECT account,target FROM retry_target JOIN check_result
                USING(day,account,target) WHERE day=? AND status='失败'""", (day,)))

    def discard_retries(self, day, targets):
        if targets:
            with self.connection() as db:
                db.executemany("DELETE FROM retry_target WHERE day=? AND account=? AND target=?",
                               ((day, uid, target) for uid, target in targets))

    def claim_retry(self, day):
        with self.connection() as db:
            return self._claim_retry(db, day)

    @staticmethod
    def _claim_retry(db, day):
        return bool(db.execute("UPDATE automatic_retry SET used=1 WHERE day=? AND used=0 AND due IS NOT NULL",
                               (day,)).rowcount)

    def previous_targets(self, uid, day):
        with self.connection() as db:
            return db.execute("""
                SELECT DISTINCT target, label FROM check_result
                WHERE account=? AND day=(SELECT MAX(day) FROM check_result
                    WHERE account=? AND day<? AND target GLOB '*:*') AND target GLOB '*:*'
                ORDER BY target
                """, (uid, uid, day)).fetchall()

    def known_targets(self, account, day):
        return self.previous_targets(account["uid"], day) or [
            (":".join(role), self.role_label(account["uid"], role)) for role in account.get("roles", [])
        ]

    def report(self, day):
        with self.connection() as db:
            rows = db.execute("""
                SELECT account, target, label, status, detail FROM check_result
                WHERE day=? ORDER BY account, (target <> 'community'), target
                """, (day,)).fetchall()
        indexed = {(row[0], row[1]) for row in rows}
        expected = self.settings()["auto_sign"]
        for acc in self.accounts():
            uid = acc["uid"]
            if (uid, "community") not in indexed:
                state = "等待执行" if expected else "自动签到未开启"
                rows.append((uid, "community", f"{self.masked(uid)} · 社区", "未执行", state))
                targets = self.known_targets(acc, day)
                for target, label in targets or [("roles", f"{self.masked(uid)} · 游戏角色")]:
                    if (uid, target) not in indexed:
                        rows.append((uid, target, label, "未执行", state))
        order = {biz: index for index, biz in enumerate(GAME_ORDER)}

        def report_order(row):
            account, target = row[0], row[1]
            group = -1 if target == "community" else order.get(
                target.split(":", 1)[0], len(order))
            return account, group, target

        return sorted(rows, key=report_order)

    def batch_completed(self, day):
        with self.connection() as db:
            return db.execute("SELECT 1 FROM completed_batch WHERE day=?", (day,)).fetchone() is not None

    def report_items(self, day):
        accounts = {account["uid"]: account for account in self.accounts()}
        with self.connection() as db:
            times = {(uid, target): at for uid, target, at in db.execute(
                "SELECT account, target, at FROM check_result_time WHERE day=?", (day,))}
        items = []
        for uid, target, label, status, detail in self.report(day):
            account = accounts.get(uid, {})
            name = account.get("note") or account.get("nickname")
            if not name or name in (uid, f"账号 {uid}"):
                name = self.masked(uid)
            game = self.games.get(target.split(":", 1)[0])
            game_name = ("米游社" if target == "community" else
                         game.name if game else "游戏角色")
            items.append({"account_id": uid, "account_name": name, "target": target,
                          "game": game_name, "at": times.get((uid, target)),
                          "status": status, "detail": detail})
        return items

    def mark_batch(self, day):
        with self.connection() as db:
            db.execute("INSERT OR IGNORE INTO completed_batch VALUES (?)", (day,))

    def clear_batch_error(self, day):
        with self.connection() as db:
            db.execute("DELETE FROM check_result WHERE day=? AND account='_batch'", (day,))
            db.execute("DELETE FROM check_result_time WHERE day=? AND account='_batch'", (day,))

    def checked(self, uid, day):
        with self.connection() as db:
            return db.execute("SELECT day FROM checked WHERE uid=?", (uid,)).fetchone() == (day,)

    def set_checked(self, uid, day):
        with self.connection() as db:
            db.execute("INSERT OR REPLACE INTO checked VALUES (?, ?)", (uid, day))

    def statistics(self, first_day):
        with self.connection() as db:
            return db.execute("""
                SELECT day, status, COUNT(*) FROM check_result WHERE day>=?
                GROUP BY day, status ORDER BY day
            """, (first_day,)).fetchall()

    def clear_unknown_roles(self, day, account):
        with self.connection() as db:
            self._retry_target(db, (day, account, "roles"), False)
            db.execute("DELETE FROM check_result WHERE day=? AND account=? AND target='roles'",
                       (day, account))
            db.execute("DELETE FROM check_result_time WHERE day=? AND account=? AND target='roles'",
                       (day, account))

    def reset_checked(self, uid):
        with self.connection() as db:
            db.execute("DELETE FROM checked WHERE uid=?", (uid,))

