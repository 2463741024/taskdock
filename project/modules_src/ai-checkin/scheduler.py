import hashlib
import logging
import time
import uuid
from datetime import date, datetime, time as wall_time, timedelta

from .platform_http import PlatformError, iso
from .platforms import BEIJING, day_at, epoch
from .service import Journal, get_setting, put_setting, settings


LOG = logging.getLogger(__name__)


def slot(day, clock):
    return int(datetime.combine(date.fromisoformat(day), wall_time.fromisoformat(clock), BEIJING).timestamp() * 1000)


def jitter(key, minutes):
    number = int(hashlib.sha256(key.encode()).hexdigest()[:8], 16)
    return (number % (2 * minutes + 1) - minutes) * 60000


def daily_target(ident, day, config):
    target = slot(day, config["checkinTime"]) + jitter(f"{ident}:{day}", config["jitterMinutes"])
    return min(slot(day, "23:59"), max(slot(day, "00:00"), target))


def next_day(day):
    return (date.fromisoformat(day) + timedelta(days=1)).isoformat()


def compute_next(ident, day, config, now):
    target = daily_target(ident, day, config)
    return target if target >= now else (now if config["catchup"] else daily_target(ident, next_day(day), config))


def retry_at(failed, ident, minutes):
    day = day_at(failed / 1000)
    cutoff = slot(day, "22:00")
    if failed >= cutoff:
        return None
    delay = failed + 6 * 3600000
    base = cutoff if delay > slot(day, "22:30") else delay
    return min(slot(day, "23:59"), max(failed + 1000, base + jitter(f"{ident}:{day}:retry", minutes)))


def set_next(db, ident, due):
    db.execute("UPDATE accounts SET next_run_at=? WHERE id=?", (due, ident))


def choose_retry(db, ident, day, failed, config):
    new_due = retry_at(int(failed * 1000), ident, config["jitterMinutes"]) if (
        failed is not None and day_at(failed) == day) else None
    db.execute("INSERT OR IGNORE INTO signin_retry (account_id,day,due) VALUES (?,?,?)", (ident, day, new_due))
    return db.execute("SELECT due,used FROM signin_retry WHERE account_id=? AND day=?", (ident, day)).fetchone()


def account_tick(service, row, day, config):
    ident = row["id"]
    adapter, meta = service.meta(row["provider"], row["variant"])
    if adapter is None or meta is None:
        return
    backoff = service.quota_backoff.get(ident)
    if backoff is None or service.now() >= backoff["until"]:
        with service.storage.connection(readonly=True) as db:
            quota = db.execute("SELECT at FROM snapshots WHERE account_id=? ORDER BY at DESC LIMIT 1", (ident,)).fetchone()
        last = epoch(quota[0]) if quota else None
        if last is None or service.now() - last >= config["refreshMinutes"] * 60:
            try:
                service.quota(ident, "scheduler")
            except PlatformError:
                failures = (backoff["failures"] if backoff is not None else 0) + 1
                cap = min(3600, max(config["refreshMinutes"] * 60, 300))
                delay = min(cap, 60 * (2 ** min(failures - 1, 6)))
                service.quota_backoff[ident] = {"failures": failures, "until": service.now() + delay}
    now = int(service.now() * 1000)
    if day_at(now / 1000) != day or not row["auto_enabled"] or not meta["canClaim"]:
        return
    tomorrow = daily_target(ident, next_day(day), config)
    journal = Journal(service.storage, ident, day, service.now)
    prior = journal.row()
    with service.storage.connection() as db:
        due = row["next_run_at"]
        stale_retry = db.execute("SELECT 1 FROM signin_retry WHERE account_id=? AND day<? AND due=?",
                                 (ident, day, due)).fetchone()
        if stale_retry or due is None or due < slot(day, "00:00"):
            due = compute_next(ident, day, config, now)
            set_next(db, ident, due)
        if prior and prior["status"] == "retryable":
            retry = choose_retry(db, ident, day, epoch(prior["updated_at"]), config)
            if retry["used"]:
                message = "自动重试未确认完成，请查看记录后手动补签"
                if prior["message"] != message:
                    journal.record(db, "retryable", prior["amount"], message)
                set_next(db, ident, tomorrow)
                return
            if retry["due"] is None:
                set_next(db, ident, tomorrow)
                return
            due = retry["due"]
            set_next(db, ident, due)
            if now >= due:
                db.execute("UPDATE signin_retry SET used=1 WHERE account_id=? AND day=?", (ident, day))
                service.audit(db, "scheduler", "checkin.retry_claimed", ident, {"day": day})
        if now < due:
            return
    try:
        outcome = service.check(ident, "scheduler", day)
    except PlatformError as exc:
        if exc.code == "AUTH_EXPIRED":
            return
        row = journal.row()
        with service.storage.connection() as db:
            if row and row["status"] == "retryable":
                retry = choose_retry(db, ident, day, epoch(row["updated_at"]), config)
                set_next(db, ident, retry["due"] if not retry["used"] and retry["due"] is not None else tomorrow)
                return
        outcome = {"status": "pending" if row and row["status"] == "pending" else "idle"}
    if outcome["status"] == "failed":
        return
    with service.storage.connection() as db:
        if outcome["status"] == "pending":
            fail = service.account(db, ident)["fail_count"]
            if fail >= 5:
                db.execute("UPDATE accounts SET status='suspended' WHERE id=?", (ident,))
                return
            due = now + 60000 * (30 * 2**min(max(0, fail - 1), 3))
            set_next(db, ident, due if day_at(due / 1000) == day else tomorrow)
        else:
            set_next(db, ident, tomorrow)


def maintenance(service, config, day):
    now = service.now()
    if int(now * 1000) < slot(day, "03:00"):
        return
    with service.storage.connection() as db:
        if get_setting(db, "maintenance_state", {}).get("lastDay") != day:
            limit = day_at(now - config["snapshotRetentionDays"] * 86400)
            db.execute("DELETE FROM snapshots WHERE day<?", (limit,))
            db.execute("DELETE FROM audit WHERE at<?", (iso(now - config["auditRetentionDays"] * 86400),))
            put_setting(db, "maintenance_state", {"lastDay": day})
        backup = config["autoBackup"] and get_setting(db, "backup_state", {}).get("lastDay") != day
    if backup:
        name = service.storage.backup(f"{day}-{int(now)}-{uuid.uuid4().hex}",
                                      config["backupKeep"], config["backupIncludeKey"])
        with service.storage.connection() as db:
            put_setting(db, "backup_state", {"lastDay": day, "lastAt": iso(now)})
            service.audit(db, "scheduler", "backup.run", None, {"name": name})


def run_tick(service):
    day = day_at(service.now())
    deadline = time.monotonic() + 20
    with service.storage.connection(readonly=True) as db:
        config = settings(get_setting(db, "scheduler", {}))
        cursor = get_setting(db, "scheduler_cursor", {})
        last = cursor.get("id", 0) if cursor.get("day") == day else 0
        rows = db.execute("SELECT * FROM accounts WHERE status='active' ORDER BY id>? DESC,id LIMIT 8", (last,)).fetchall()
    for row in rows:
        if service.stopping.is_set() or day_at(service.now()) != day or time.monotonic() >= deadline:
            return
        with service.storage.connection() as db:
            put_setting(db, "scheduler_cursor", {"day": day, "id": row["id"]})
        try:
            account_tick(service, row, day, config)
        except Exception as exc:
            LOG.warning("AI 排期执行异常（%s）", type(exc).__name__)
    if not service.stopping.is_set() and day_at(service.now()) == day:
        maintenance(service, config, day)
