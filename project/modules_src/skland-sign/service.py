import hashlib
import re
import threading
import time
from contextlib import ExitStack, contextmanager, suppress
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from module_runtime import ModuleError
from .storage import LeaseBusy, Store, UNCERTAIN

TZ = ZoneInfo("Asia/Shanghai")
RETRY_BACKOFF_SECONDS = 60
RUN_ERROR = "签到任务未完成，请检查账号模块并稍后重试"
GAMES = {"arknights": "明日方舟", "endfield": "明日方舟：终末地"}
STATES = {"success": "成功", "already": "已完成", "failed": "失败", "uncertain": "待核实", "running": "执行中"}


def text(value, maximum=100):
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", "", value)[:maximum] if isinstance(value, str) else ""


def rewards(game, data):
    items = []
    if game == "arknights":
        awards = data.get("awards", [])
        for award in awards[:20] if isinstance(awards, list) else []:
            if isinstance(award, dict) and isinstance(award.get("resource"), dict):
                items.append((award["resource"].get("name"), award.get("count")))
    else:
        mapping, ids = data.get("resourceInfoMap", {}), data.get("awardIds", [])
        for item in ids[:20] if isinstance(ids, list) else []:
            award = mapping.get(str(item.get("id")), {}) if isinstance(mapping, dict) and isinstance(item, dict) else {}
            if isinstance(award, dict):
                items.append((award.get("name"), award.get("count")))
    return "、".join(f"{text(name)} ×{count}" for name, count in items
                    if text(name) and type(count) is int and 0 <= count <= 1_000_000_000) or "签到已完成，奖励以游戏内为准"


def _classify_failure(error):
    message = str(error)
    kind = getattr(error, "kind", None)
    if kind == "auth" or message in ("账号认证已失效，请重新导入 Token", "森空岛认证失效，请刷新账号或重新导入 Token",
                   "森空岛授权失败，请核对 Token", "森空岛未返回有效凭据"):
        return "failed", "账号认证失败，请刷新账号或重新导入 Token", False
    if kind == "rejected" and type(getattr(error, "code", None)) is int:
        return "failed", f"签到接口返回错误码 {error.code}，本次请求已被拒绝", True
    match = re.fullmatch(r"签到接口返回错误码 ([0-9]{1,8})；请核实后再试", message)
    if match:
        return "failed", f"签到接口返回错误码 {match[1]}，本次请求已被拒绝", True
    if isinstance(error, ModuleError):
        return "failed", "账号模块暂不可用，本次签到未提交", True
    if getattr(error, "retryable", False):
        return "failed", "连接尚未建立，签到未提交", True
    return "uncertain", "请求未能确认完成，请核实游戏签到状态；不会自动重试", False


def failure(error):
    return _classify_failure(error)[:2]


class Service:
    def __init__(self, context):
        self.context, self.store = context, Store(context.data)
        self.operation = threading.Lock()
        self.idle = threading.Event()
        self.idle.set()
        self.pending_uncertain = frozenset()
        self.retry_pause = ("", 0)
        self.stopping, self.wake, self.maintenance = threading.Event(), threading.Event(), threading.Event()
        self.worker, self.requested = None, None
        self.revision, self.error, self.delivery = 0, "", "邮件通知未开启"
        today = datetime.now(TZ).date().isoformat()
        self.last_auto = today if self.store.run_state(today) == "completed" else ""

    def start(self):
        self.worker = threading.Thread(target=self.schedule, name="skland-sign", daemon=True)
        self.worker.start()

    def _reserve(self):
        if not self.operation.acquire(blocking=False):
            return False
        try:
            if not self.idle.is_set() or self.stopping.is_set() or self.maintenance.is_set():
                return False
            self.idle.clear()
            return True
        finally:
            self.operation.release()

    def _reconcile(self):
        for key in self.pending_uncertain:
            try:
                self.store.mark_uncertain(key)
            except Exception as exc:
                raise ModuleError(UNCERTAIN) from exc
            self.pending_uncertain -= {key}

    def _finish(self, key, state, detail, eligible, supplied_now, config):
        due = None
        if eligible:
            failed_at = time.time() if supplied_now is None else supplied_now
            if datetime.fromtimestamp(failed_at, TZ).date().isoformat() == key[0]:
                due = self.retry_at(failed_at, config)
        self.store.finish(key, state, detail, eligible=due is not None, due=due)

    def _recover_finish(self, key):
        # Settle the role and its batch together, without replaying attendance.
        for _ in range(2):
            try:
                self.store.mark_uncertain(key)
                return
            except Exception:
                continue
        self.pending_uncertain |= {key}

    def _visible_results(self, rows):
        pending = self.pending_uncertain
        if pending:
            for row in rows:
                key = (row["day"], row["account"], row["game"], row["uid"], row["server"])
                if row["state"] == "running" and key in pending:
                    row.update(state="uncertain", detail=UNCERTAIN)
        return rows

    def request_run(self, retry=False):
        if not self._reserve():
            raise ModuleError("签到正在执行，请稍后再试")
        try:
            if self.requested is not None:
                raise ModuleError("签到正在执行、停止或更新，请稍后再试")
            with self.store.lease():
                self._reconcile()
                self.requested = retry
                self.wake.set()
        finally:
            self.idle.set()

    def save_settings(self, payload):
        if not self._reserve():
            raise ModuleError("签到正在执行，请稍后保存")
        try:
            with self.store.lease():
                self._reconcile()
                self.store.save_settings(payload)
            if not payload["email"]:
                self.delivery = "邮件通知未开启"
            self.wake.set()
        finally:
            self.idle.set()

    def _retry_targets(self, day, accounts, config):
        # Validate the whole snapshot before retiring any targets. Invalid auth can recover.
        if not isinstance(accounts, list):
            raise ModuleError("账号列表暂不可用")
        enabled = set()
        for account in accounts:
            if (not isinstance(account, dict) or not isinstance(account.get("id"), str) or not account["id"]
                    or not isinstance(account.get("roles"), list) or type(account.get("valid")) is not bool):
                raise ModuleError("账号资料暂不可用")
            for role in account["roles"]:
                if not isinstance(role, dict) or not all(
                        isinstance(role.get(field), str) and role[field] for field in ("game", "uid", "server")):
                    raise ModuleError("角色资料暂不可用")
                if config.get(role["game"]):
                    enabled.add((day, account["id"], role["game"], role["uid"], role["server"]))
        return self.store.prune_retry_targets(day, enabled)

    def run(self, *, retry=False, now=None, scheduled=False):
        if not self._reserve():
            if scheduled or self.stopping.is_set() or self.maintenance.is_set():
                return False
            raise ModuleError("签到正在执行")
        try:
            with self.store.lease():
                return self._run_reserved(retry, now, scheduled)
        except LeaseBusy:
            if scheduled:
                return False
            raise
        finally:
            self.idle.set()

    def _run_reserved(self, retry, now, scheduled):
        supplied_now = now
        consumed_manual = False
        started = auto_batch = automatic_retry = retry_claimed = False
        finishing_key = None
        try:
            self._reconcile()
            now = time.time() if now is None else now
            moment = datetime.fromtimestamp(now, TZ)
            day = moment.date().isoformat()
            config = self.store.settings()
            if scheduled:
                if self.requested is not None:
                    retry, self.requested = self.requested, None
                    consumed_manual = True
                else:
                    if not config["auto"]:
                        return False
                    due, automatic_retry = self._next_run(moment, config, self.store.run_state(day))
                    if due > now:
                        return False
                    auto_batch = not automatic_retry
            account_api = self.context.require("skland-account")
            accounts = account_api["accounts"]()
            attendance = account_api["attendance"]
            if automatic_retry:
                targets = self._retry_targets(day, accounts, config)
                self.retry_pause = ("", 0)
            started = True
            if not automatic_retry:
                self.store.run_state(day, "running")
            for account in accounts:
                for role in account["roles"]:
                    if self.stopping.is_set():
                        if not automatic_retry:
                            self.store.interrupt(day)
                        return
                    if not config.get(role["game"], False):
                        continue
                    key = (day, account["id"], role["game"], role["uid"], role["server"])
                    if automatic_retry and (key not in targets or not account["valid"]):
                        continue
                    label = text(account.get("note") or account["name"], 80)
                    if not self.store.claim(day, account["id"], role, now, label, retry,
                                            automatic_retry=automatic_retry,
                                            consume_retry=automatic_retry and not retry_claimed):
                        continue
                    retry_claimed = automatic_retry
                    eligible = False
                    if not account["valid"]:
                        state, detail = "failed", "账号认证失效，请重新导入 Token"
                    else:
                        try:
                            value = attendance(account["id"], role["game"], role["uid"], role["server"])
                            state = "already" if value["already"] else "success"
                            detail = "今日已签到" if value["already"] else rewards(role["game"], value["data"])
                        except Exception as exc:
                            # Translate only known local error formats; never persist arbitrary exception text.
                            state, detail, eligible = _classify_failure(exc)
                    finishing_key = key
                    self._finish(key, state, detail, eligible and not automatic_retry, supplied_now, config)
                    finishing_key = None
            if automatic_retry and targets and not retry_claimed:
                self.retry_pause = (day, now + RETRY_BACKOFF_SECONDS)
                return False
            if not automatic_retry:
                self.store.run_state(day, "completed")
                if auto_batch:
                    self.last_auto = day
            self.delivery = "结果已交给统一签到日报" if config["email"] else "邮件通知未开启"
            self.error = ""
            return True
        except BaseException:
            if consumed_manual:
                self.error = RUN_ERROR
            if finishing_key is not None:
                self._recover_finish(finishing_key)
            elif automatic_retry and not started:
                self.retry_pause = (day, now + RETRY_BACKOFF_SECONDS)
            elif started and not automatic_retry:
                with suppress(Exception):
                    self.store.interrupt(day)
            raise
        finally:
            if started or consumed_manual:
                self.revision += 1

    def daily_report(self, day):
        if not self._reserve():
            return dict(key="skland-sign", title="森空岛签到", order=20,
                        expected=bool(self.store.settings()["email"]), completed=False,
                        attempted=False, items=[])
        try:
            return self._daily_report(day)
        finally:
            self.idle.set()

    def _daily_report(self, day):
        config = self.store.settings()
        state = self.store.run_state(day)
        accounts = self.context.require("skland-account")["accounts"]()
        eligible = any(config.get(role["game"]) for account in accounts for role in account["roles"])
        rows = self._visible_results(self.store.day_results(day))
        legacy_complete = not state and bool(rows) and all(row["state"] != "running" for row in rows)
        already_delivered = bool(rows) and all(row["mail"] in ("sent", "sending", "uncertain") for row in rows)
        rows = [row for row in rows if row["mail"] not in ("sent", "sending", "uncertain")]
        # Reports include all today's rows, not the page's 300-row display window.
        items = [dict(account_id=row["account"], account_name=row["label"],
                      game=GAMES[row["game"]], status=STATES[row["state"]], detail=row["detail"])
                 for row in rows]
        if state == "interrupted":
            items.append(dict(account_id="_batch", account_name="本次任务", game="森空岛",
                              status="待核实", detail="任务中断，请核实游戏签到状态"))
        return dict(key="skland-sign", title="森空岛签到", order=20,
                    expected=bool(config["email"] and (config["auto"] and eligible or self.requested is not None)
                                  and not already_delivered),
                    completed=(state in ("completed", "interrupted") or legacy_complete) and self.requested is None,
                    attempted=bool(config["email"] and not already_delivered and (items or state == "completed")),
                    items=items if config["email"] else [])

    def retry_at(self, now, config):
        moment = datetime.fromtimestamp(now, TZ)
        if moment.hour >= 22:
            return None
        base = moment + timedelta(hours=6)
        if base > moment.replace(hour=22, minute=30, second=0, microsecond=0):
            base = moment.replace(hour=22, minute=0, second=0, microsecond=0)
        jitter = config["jitter_minutes"]
        seed = f"{self.store.schedule_id}:{moment.date().isoformat()}:retry"
        number = int(hashlib.sha256(seed.encode()).hexdigest()[:8], 16)
        due = base + timedelta(minutes=number % (2 * jitter + 1) - jitter)
        return min(moment.replace(hour=23, minute=59, second=59),
                   max(moment + timedelta(seconds=1), due)).timestamp()

    def next_at(self, now=None):
        moment = datetime.now(TZ) if now is None else datetime.fromtimestamp(now, TZ)
        due, _ = self._next_run(moment, self.store.settings(), self.store.run_state(moment.date().isoformat()))
        return due

    def _next_run(self, moment, config, state):
        day = moment.date()
        batch_done = state == "completed" or (state != "interrupted" and self.last_auto == day.isoformat())
        daily = day + timedelta(days=1) if batch_done else day
        batch_due = self.daily_due(daily, config)
        if state in ("completed", "interrupted") and batch_due > moment.timestamp():
            retry_due = self.store.retry_due(day.isoformat())
            paused_day, resume = self.retry_pause
            if retry_due is not None and paused_day == day.isoformat():
                retry_due = max(retry_due, resume)
            if retry_due is not None and retry_due < batch_due:
                return retry_due, True
        # An already due ordinary batch finishes unvisited roles before retrying failed ones.
        return batch_due, False

    def daily_due(self, day, config):
        hour, minute = map(int, config["time"].split(":"))
        start = datetime(day.year, day.month, day.day, tzinfo=TZ)
        seed = f"{self.store.schedule_id}:{day.isoformat()}"
        number = int(hashlib.sha256(seed.encode()).hexdigest()[:8], 16)
        jitter = config["jitter_minutes"]
        offset = number % (2 * jitter + 1) - jitter
        due = start + timedelta(hours=hour, minutes=minute + offset)
        due = min(start + timedelta(days=1, seconds=-1), max(start, due))
        return due.timestamp()

    def timeline(self):
        config = self.store.settings()
        moment = datetime.now(TZ)
        day = moment.date()
        records = self.store.day_results(day.isoformat())
        run_state = self.store.run_state(day.isoformat())
        upcoming, retry = self._next_run(moment, config, run_state)
        eligible = any(config.get(role["game"]) for account in
                       self.context.require("skland-account")["accounts"]() for role in account["roles"])
        state, uncertain = "waiting", False
        if any(key[0] == day.isoformat() for key in self.pending_uncertain):
            state, uncertain = "failed", True
        elif not config["auto"] or not eligible:
            state = "disabled"
        elif not self.idle.is_set() or self.requested is not None:
            state = "running"
        elif retry:
            state = "retry"
        elif run_state == "interrupted":
            state = "waiting"
        elif run_state == "completed" or records:
            if any(row["state"] == "failed" for row in records):
                state = "failed"
            elif any(row["state"] == "uncertain" for row in records):
                state, uncertain = "failed", True
            else:
                state = "completed"
        due = self.daily_due(day, config)
        row = dict(key=day.isoformat(), title="森空岛签到", state=state,
                   planned_at=upcoming if retry else due,
                   next_at=upcoming if state != "disabled" else None)
        if uncertain:
            row["uncertain"] = True
        return [row]

    def schedule(self):
        # A new worker probes immediately; backoff never changes the persisted plan.
        self.retry_pause = ("", 0)
        while not self.stopping.is_set():
            self.wake.wait(1)
            self.wake.clear()
            if self.stopping.is_set():
                return
            if self.maintenance.is_set():
                continue
            try:
                if self.requested is None and not self.pending_uncertain:
                    config = self.store.settings()
                    if not config["auto"]:
                        continue
                    now = time.time()
                    moment = datetime.fromtimestamp(now, TZ)
                    due, _ = self._next_run(moment, config, self.store.run_state(moment.date().isoformat()))
                    if due > now:
                        continue
                self.run(scheduled=True)
            except Exception:
                self.error = RUN_ERROR

    def status(self):
        config = self.store.settings()
        return dict(settings=config, results=[{key: row[key] for key in ("day", "game", "at", "label", "state", "detail", "mail")}
                                              for row in self._visible_results(self.store.results())],
                    busy=not self.idle.is_set() or self.requested is not None,
                    revision=self.revision, error=UNCERTAIN if self.pending_uncertain else self.error,
                    delivery="由统一签到日报发送" if config["email"] else "邮件通知未开启",
                    retry_at=self.store.retry_due(datetime.now(TZ).date().isoformat()) if config["auto"] else None,
                    next_at=self.next_at() if config["auto"] else None)

    def quiesce(self):
        self.stopping.set()
        self.wake.set()

    def stop(self):
        self.quiesce()
        if self.worker:
            self.worker.join(10)
            if self.worker.is_alive():
                raise ModuleError("森空岛签到请求尚未结束，请重试停止")
        if not self.operation.acquire(timeout=1):
            raise ModuleError("森空岛签到任务尚未结束")
        self.operation.release()
        if not self.idle.wait(1):
            raise ModuleError("森空岛签到任务尚未结束")
        if self.pending_uncertain:
            with self.store.lease():
                self._reconcile()

    @contextmanager
    def update_guard(self, minutes):
        reason = "森空岛签到正在执行"
        with ExitStack() as reservation:
            if self.operation.acquire(blocking=False):
                try:
                    if self.idle.is_set() and not self.maintenance.is_set() and not self.stopping.is_set():
                        self.maintenance.set()
                        reservation.callback(self.maintenance.clear)
                        reason = UNCERTAIN if self.pending_uncertain else (
                            "森空岛签到已排队" if self.requested is not None else "")
                        if self.store.settings()["auto"] and self.next_at() - time.time() <= minutes * 60:
                            reason = "森空岛签到即将在保护窗口内执行"
                except Exception:
                    reason = "无法核对森空岛签到排期，已延迟更新"
                finally:
                    self.operation.release()
            yield reason
