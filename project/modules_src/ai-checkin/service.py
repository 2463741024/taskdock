import json
import re
import time
import uuid
from datetime import date, timedelta
from threading import Event, Lock

from .platform_http import AUTH_HOSTS, PlatformError, PlatformHTTP, iso, jwt, numeric, obj, result, validate_url
from .platforms import day_at, providers
from .storage import Storage


DEFAULT_SETTINGS = dict(checkinTime="11:00", jitterMinutes=30, catchup=False, refreshMinutes=60,
                        snapshotRetentionDays=180, auditRetentionDays=90, autoBackup=True,
                        backupKeep=7, backupIncludeKey=False)
SETTINGS_BOUNDS = dict(jitterMinutes=(0, 120), refreshMinutes=(5, 1440), snapshotRetentionDays=(7, 3650),
                       auditRetentionDays=(7, 3650), backupKeep=(1, 90))
CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
RETRYABLE = {"NETWORK", "RATE_LIMITED", "HTTP_ERROR"}
REJECTED = {"BUSINESS_REJECTED", "FORBIDDEN", "IDENTITY_MISMATCH"}


def settings(values, *, strict=False):
    normalized = DEFAULT_SETTINGS | {key: values[key] for key in DEFAULT_SETTINGS if key in values}
    value = normalized["checkinTime"]
    if not isinstance(value, str) or not CLOCK.fullmatch(value):
        if strict:
            raise PlatformError("FORMAT", "签到时间须为 00:00 至 23:59")
        normalized["checkinTime"] = DEFAULT_SETTINGS["checkinTime"]
    for key, (minimum, maximum) in SETTINGS_BOUNDS.items():
        value = numeric(normalized[key])
        normalized[key] = min(maximum, max(minimum, int(value))) if value is not None else DEFAULT_SETTINGS[key]
    for key in ("catchup", "autoBackup", "backupIncludeKey"):
        normalized[key] = normalized[key] is True
    return normalized


def get_setting(db, name, default=None):
    row = db.execute("SELECT value_json FROM settings WHERE key=?", (name,)).fetchone()
    return json.loads(row[0]) if row else default


def put_setting(db, name, value):
    db.execute("""INSERT INTO settings VALUES (?,?) ON CONFLICT(key)
                  DO UPDATE SET value_json=excluded.value_json""", (name, json.dumps(value)))


def build_credential(provider, variant, fields):
    token = fields.get("token", "").strip()
    claims = jwt(token)
    uid = str(fields.get("uid") or claims.get("sub") or claims.get("user_id") or obj(claims.get("data")).get("id") or "").strip()
    if not uid or (provider != "codearts" and not token):
        raise PlatformError("FORMAT", "请提供账号标识和必要授权字段")
    cred = {key: fields.get(key) for key in ("name", "refreshToken", "domain", "enterpriseId", "deviceId")}
    cred.update(provider=provider, variant=variant, uid=uid, token=token,
                expiresAt=fields.get("expiresAt") or (iso(claims["exp"]) if numeric(claims.get("exp")) is not None else None))
    for name, required, optional in (
        ("codearts", ("accessKey", "secretKey"), ("securityToken",)),
        ("zcode", ("oauthToken", "deviceMid", "version"), ()),
    ):
        if provider == name:
            if any(not fields.get(key) for key in required):
                raise PlatformError("FORMAT", f"{name} 缺少必要授权字段")
            cred[name] = {key: fields.get(key) for key in (*required, *optional)}
    return cred


class Journal:
    def __init__(self, storage, account, day, now):
        self.storage, self.account, self.day, self.now = storage, account, day, now

    def row(self):
        with self.storage.connection(readonly=True) as db:
            return db.execute("SELECT * FROM checkin_journal WHERE account_id=? AND day=?",
                              (self.account, self.day)).fetchone()

    def get(self):
        row = self.row()
        return json.loads(row["detail_json"]) if row and row["detail_json"] else None

    def save(self, value):
        with self.storage.connection() as db:
            db.execute("UPDATE checkin_journal SET detail_json=?, updated_at=? WHERE account_id=? AND day=?",
                       (json.dumps(value), iso(self.now()), self.account, self.day))

    def record(self, db, status, amount, message):
        stamp = iso(self.now())
        db.execute("""INSERT INTO checkin_journal (account_id,day,status,amount,message,created_at,updated_at)
                      VALUES (?,?,?,?,?,?,?) ON CONFLICT(account_id,day) DO UPDATE SET
                      status=excluded.status, amount=excluded.amount, message=excluded.message,
                      updated_at=excluded.updated_at""", (self.account, self.day, status, amount, message, stamp, stamp))


class CreditService:
    def __init__(self, directory, *, transport=None, now=time.time, adapters=None):
        self.storage = Storage(directory)
        self.now = now
        self.stopping = Event()
        self.http = PlatformHTTP(transport, self.stopping)
        self.adapters = providers(self.http) if adapters is None else adapters
        self.flows = {}
        self.quota_backoff = {}
        self.lock = Lock()

    def close(self):
        self.flows.clear()
        self.quota_backoff.clear()

    def meta(self, provider, variant):
        adapter = self.adapters.get(provider)
        meta = next((entry for entry in adapter.variants if entry["id"] == variant), None) if adapter else None
        return adapter, meta

    def require(self, provider, variant):
        adapter, meta = self.meta(provider, variant)
        if not meta:
            raise PlatformError("UNSUPPORTED", "不支持的平台档位")
        return adapter, meta

    def audit(self, db, actor, action, ident, detail):
        db.execute("INSERT INTO audit (at,actor,action,account_id,detail_json) VALUES (?,?,?,?,?)",
                   (iso(self.now()), actor, action, ident, json.dumps(detail, ensure_ascii=False)))

    def view(self, row):
        _, meta = self.meta(row["provider"], row["variant"])
        return dict(id=row["id"], provider=row["provider"], variant=row["variant"], uid=row["uid"], name=row["name"],
                    autoEnabled=bool(meta and row["auto_enabled"]), status=row["status"] if meta else "unsupported",
                    expiresAt=row["expires_at"], lastQuota=json.loads(row["last_quota_json"]) if row["last_quota_json"] else None,
                    lastCheckinDay=row["last_checkin_day"], failCount=row["fail_count"],
                    nextRunAt=row["next_run_at"] if meta else None, canClaim=bool(meta and meta["canClaim"]),
                    supported=bool(meta), onlineAuth=bool(meta and meta["onlineAuth"]),
                    createdAt=row["created_at"], updatedAt=row["updated_at"])

    @staticmethod
    def account(db, ident):
        row = db.execute("SELECT * FROM accounts WHERE id=?", (ident,)).fetchone()
        if not row:
            raise PlatformError("UNSUPPORTED", "账号不存在")
        return row

    def get_account(self, ident):
        with self.storage.connection(readonly=True) as db:
            return self.account(db, ident)

    def import_verified(self, cred, adapter):
        identity = adapter.verify(cred)
        if identity.get("uid") != cred["uid"]:
            raise PlatformError("IDENTITY_MISMATCH", "服务端身份与导入身份不一致")
        final = cred | {key: identity.get(key) or cred.get(key) for key in ("name", "expiresAt")}
        stamp = iso(self.now())
        with self.storage.connection() as db:
            row = db.execute("""INSERT INTO accounts (provider,variant,uid,name,secret_enc,expires_at,created_at,updated_at)
                      VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(provider,variant,uid) DO UPDATE SET
                      name=excluded.name, secret_enc=excluded.secret_enc, expires_at=excluded.expires_at,
                      status='active', fail_count=0, updated_at=excluded.updated_at RETURNING *""",
                       (final["provider"], final["variant"], final["uid"], final.get("name"),
                        self.storage.seal(final), final.get("expiresAt"), stamp, stamp)).fetchone()
            self.audit(db, "web", "account.import", row["id"], {"provider": row["provider"]})
        self.quota_backoff.pop(row["id"], None)
        return self.view(row)

    def quota(self, ident, actor="web"):
        row = self.get_account(ident)
        adapter, _ = self.require(row["provider"], row["variant"])
        quota = adapter.quota(self.storage.open(row))
        stamp, payload = iso(self.now()), json.dumps(quota, ensure_ascii=False)
        with self.storage.connection() as db:
            db.execute("INSERT INTO snapshots (account_id,at,day,quota_json) VALUES (?,?,?,?)",
                       (ident, stamp, day_at(self.now()), payload))
            db.execute("UPDATE accounts SET last_quota_json=?, updated_at=? WHERE id=?", (payload, stamp, ident))
            self.audit(db, actor, "quota.refresh", ident, {"remaining": quota["remaining"]})
        self.quota_backoff.pop(row["id"], None)
        return quota

    def check(self, ident, actor="web", expected_day=None):
        day = day_at(self.now())
        missed = result("no-activity", "已跨日，本轮签到未提交")
        if expected_day is not None and day != expected_day:
            return missed
        row = self.get_account(ident)
        adapter, meta = self.require(row["provider"], row["variant"])
        if not meta["canClaim"]:
            raise PlatformError("UNSUPPORTED", "该平台档位仅支持查询")
        cred = self.storage.open(row)
        journal = Journal(self.storage, ident, day, self.now)
        existing = journal.row()
        status = existing["status"] if existing else None
        submitted = status == "pending"
        try:
            if submitted:
                verify = getattr(adapter, "verify_pending", None)
                confirmed = verify(cred, journal) if verify else adapter.state(cred)["checked"]
                outcome = (result("success", "此前提交已确认到账", existing["amount"]) if confirmed
                           else result("pending", "此前提交尚未确认，本次仅核实", existing["amount"]))
            elif status in ("confirmed", "already"):
                return result("already", "本周期此前已领取", existing["amount"])
            elif status == "failed":
                return result("failed", "请先恢复账号再试")
            else:
                state = adapter.state(cred)
                if expected_day is not None and day_at(self.now()) != expected_day:
                    return missed
                if state["checked"]:
                    outcome = result("already", "平台显示本周期已领取")
                elif not state["claimable"]:
                    outcome = (result("needs-action", "需在官方客户端完成条件") if state.get("requiresManual")
                               else result("no-activity", "当前暂无可领取活动"))
                else:
                    with self.storage.connection() as db:
                        journal.record(db, "pending", None, "领取待确认")
                    submitted = True
                    outcome = adapter.claim(cred, state, journal)
        except PlatformError as exc:
            if not submitted and expected_day is not None and day_at(self.now()) != expected_day:
                return missed
            if exc.code in {"AUTH_EXPIRED", *REJECTED}:
                with self.storage.connection() as db:
                    db.execute("UPDATE accounts SET status=?, fail_count=fail_count+1, updated_at=? WHERE id=?",
                               ("expired" if exc.code == "AUTH_EXPIRED" else "suspended", iso(self.now()), ident))
                    error_state = "pending" if submitted else "failed"
                    journal.record(db, error_state, existing["amount"] if submitted and existing else None, str(exc))
                    self.audit(db, actor, "checkin.run", ident, dict(day=day, status=error_state, message=str(exc)))
                if exc.code == "AUTH_EXPIRED":
                    raise
                return result(error_state, str(exc))
            if not submitted:
                if exc.code in RETRYABLE:
                    with self.storage.connection() as db:
                        journal.record(db, "retryable", None, str(exc))
                        self.audit(db, actor, "checkin.run", ident, dict(day=day, status="retryable", message=str(exc)))
                raise
            with self.storage.connection() as db:
                db.execute("UPDATE accounts SET fail_count=fail_count+1, updated_at=? WHERE id=?", (iso(self.now()), ident))
            outcome = result("pending", "领取结果待核实，请在官方客户端确认",
                             existing["amount"] if existing else None)
        state = {"success": "confirmed", "already": "already", "failed": "failed", "pending": "pending",
                 "no-activity": "idle", "needs-action": "idle"}[outcome["status"]]
        with self.storage.connection() as db:
            stamp = iso(self.now())
            journal.record(db, state, outcome["amount"], outcome["message"])
            if state == "confirmed":
                db.execute("INSERT INTO history (account_id,provider,day,kind,amount,message,at) VALUES (?,?,?,'checkin',?,?,?)",
                           (ident, row["provider"], day, outcome["amount"], outcome["message"], stamp))
                db.execute("UPDATE accounts SET last_checkin_day=?, fail_count=0, status='active', updated_at=? WHERE id=?",
                           (day, stamp, ident))
            elif state == "already":
                db.execute("UPDATE accounts SET last_checkin_day=?, updated_at=? WHERE id=?", (day, stamp, ident))
            elif state == "failed":
                db.execute("UPDATE accounts SET status='suspended', fail_count=fail_count+1, updated_at=? WHERE id=?",
                           (stamp, ident))
            self.audit(db, actor, "checkin.run", ident, {"day": day} | outcome)
        return outcome

    def daily(self, db, day, accounts=None):
        seen = {row["account_id"]: row for row in db.execute(
            "SELECT account_id,status,amount,message FROM checkin_journal WHERE day=?", (day,))}
        items = []
        totals = dict(success=0, already=0, pending=0, failed=0, idle=0, notRun=0, income=0)
        groups = {None: "notRun", "confirmed": "success", "retryable": "failed"}
        if accounts is None:
            accounts = [self.view(row) for row in db.execute("SELECT * FROM accounts ORDER BY id")]
        for account in accounts:
            row = seen.get(account["id"])
            status, amount, message = (row["status"], row["amount"], row["message"]) if row else (None, None, None)
            due = account["nextRunAt"]
            items.append(dict(id=account["id"], name=account["name"] or account["uid"], uid=account["uid"],
                              provider=account["provider"], variant=account["variant"], autoEnabled=account["autoEnabled"],
                              accountStatus=account["status"], journalStatus=status, amount=amount, message=message,
                              remaining=(account["lastQuota"] or {}).get("remaining"), canClaim=account["canClaim"],
                              nextRunAt=due, skippedToday=bool(not status and due and day_at(due / 1000) > day)))
            group = groups.get(status, status)
            if group in totals:
                totals[group] += 1
            if status == "confirmed":
                totals["income"] += amount or 0
        return dict(day=day, items=items, totals=totals)

    def read(self, command, args):
        day = args.get("day", day_at(self.now())) if command == "daily" else day_at(self.now())
        try:
            if date.fromisoformat(day).isoformat() != day:
                raise ValueError()
        except (ValueError, TypeError) as exc:
            raise PlatformError("FORMAT", "日报日期无效") from exc
        with self.storage.connection(readonly=True) as db:
            db.execute("BEGIN")
            accounts = [self.view(row) for row in db.execute("SELECT * FROM accounts ORDER BY id")]
            daily = self.daily(db, day, accounts)
            if command == "daily":
                return daily
            days = [(date.fromisoformat(day) - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
            stats = {row["day"]: dict(row) for row in db.execute(
                "SELECT day, coalesce(sum(amount),0) amount, count(*) count FROM history "
                "WHERE kind='checkin' AND day>=? GROUP BY day", (days[0],))}
            history = [dict(id=row["id"], at=row["at"], actor=row["actor"], action=row["action"],
                            accountId=row["account_id"], detail=json.loads(row["detail_json"] or "null"))
                       for row in db.execute("SELECT * FROM audit WHERE action='checkin.run' ORDER BY id DESC LIMIT 80")]
            return dict(catalog=[dict(id=name, variants=adapter.variants) for name, adapter in self.adapters.items()],
                        accounts=accounts, daily=daily, history=history,
                        stats=[stats.get(item, dict(day=item, amount=0, count=0)) for item in days],
                        settings=settings(get_setting(db, "scheduler", {})))

    def auth(self, command, args):
        now = self.now()
        self.flows = {key: value for key, value in self.flows.items() if value["expires"] > now}
        if command == "authStart":
            if len(self.flows) >= 24:
                raise PlatformError("RATE_LIMITED", "等待授权的请求过多")
            adapter, meta = self.require(args["provider"], args["variant"])
            if not meta["onlineAuth"]:
                raise PlatformError("UNSUPPORTED", "该档位仅支持手动导入")
            url, data = adapter.auth_start(args["variant"])
            validate_url(url, AUTH_HOSTS)
            ident = str(uuid.uuid4())
            self.flows[ident] = dict(adapter=adapter, data=data, expires=self.now() + 300, next=0)
            return dict(flowId=ident, url=url, expiresIn=300)
        ident = args["flowId"]
        flow = self.flows.get(ident)
        if flow is None:
            return dict(status="expired")
        if now < flow["next"]:
            return dict(status="pending")
        flow["next"] = now + flow["data"].get("interval", 3)
        cred = flow["adapter"].auth_poll(flow["data"])
        if cred is None:
            flow["next"] = self.now() + flow["data"].get("interval", 3)
            return dict(status="pending")
        del self.flows[ident]
        return dict(status="ready", account=self.import_verified(cred, flow["adapter"]))

    def change(self, command, args):
        with self.storage.connection() as db:
            if command == "settings":
                before = settings(get_setting(db, "scheduler", {}))
                after = settings(before | args, strict=True)
                put_setting(db, "scheduler", after)
                if any(before[key] != after[key] for key in ("checkinTime", "jitterMinutes", "catchup")):
                    db.execute("""UPDATE accounts SET next_run_at=NULL WHERE id NOT IN
                                  (SELECT account_id FROM checkin_journal WHERE day=? AND status='pending')""",
                               (day_at(self.now()),))
                self.audit(db, "web", "settings.update", None, after)
                return after
            ident = args["id"]
            row = self.account(db, ident)
            stamp = iso(self.now())
            if command == "remove":
                db.execute("DELETE FROM accounts WHERE id=?", (ident,))
                self.audit(db, "web", "account.remove", ident, {})
                self.quota_backoff.pop(row["id"], None)
                return None
            if command == "resume":
                self.require(row["provider"], row["variant"])
                db.execute("UPDATE accounts SET status='active', fail_count=0, next_run_at=NULL, updated_at=? WHERE id=?",
                           (stamp, ident))
                db.execute("""UPDATE checkin_journal SET status='idle', updated_at=?
                              WHERE account_id=? AND day=? AND status='failed'""", (stamp, ident, day_at(self.now())))
                self.quota_backoff.pop(row["id"], None)
            if command == "auto":
                enabled = args["enabled"] is True
                if enabled and not self.require(row["provider"], row["variant"])[1]["canClaim"]:
                    raise PlatformError("UNSUPPORTED", "该平台档位仅支持查询")
                db.execute("""UPDATE accounts SET auto_enabled=?, updated_at=?,
                              next_run_at=CASE WHEN ? THEN next_run_at END WHERE id=?""",
                           (enabled, stamp, enabled, ident))
            self.audit(db, "web", "account." + command, ident, {})
            return self.view(self.account(db, ident))

    def call(self, command, args=None):
        from .scheduler import run_tick

        args = args or {}
        if command in ("status", "daily"):
            return self.read(command, args)
        if not self.lock.acquire(timeout=2):
            raise PlatformError("BUSY", "AI 任务正在执行，请稍后再试")
        try:
            if self.stopping.is_set():
                raise PlatformError("INTERRUPTED", "AI 签到正在停止")
            with self.http.operation(20 if command == "tick" else 90):
                return self.mutate(command, args, run_tick)
        finally:
            self.lock.release()

    def mutate(self, command, args, run_tick):
        if command == "tick":
            run_tick(self)
            return self.read("daily", {})
        if command == "import":
            adapter, _ = self.require(args["provider"], args["variant"])
            return self.import_verified(build_credential(args["provider"], args["variant"], args["fields"]), adapter)
        if command in ("authStart", "authPoll"):
            return self.auth(command, args)
        if command == "quota":
            return self.quota(args["id"])
        if command == "check":
            return self.check(args["id"])
        if command in ("settings", "auto", "resume", "remove"):
            return self.change(command, args)
        raise PlatformError("UNSUPPORTED", "未知的操作")
