import hashlib
import math
import re
import threading
import time
from contextlib import contextmanager
from typing import Callable, NamedTuple
from urllib.parse import urlencode

from module_runtime import ModuleError
from .storage import Store

ENDPOINT = "https://api-takumi-record.mihoyo.com/game_record/app/genshin/api/dailyNote"
SAFE_X_RPC_HEADERS = frozenset((
    "x-rpc-aigis",
    "x-rpc-challenge",
    "x-rpc-seccode",
    "x-rpc-validate",
))
_SENSITIVE_VALUE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])"
    r"(cookie(?:_token)?(?:_v2)?|account_(?:id|mid)_v2|ltuid(?:_v2)?|ltmid(?:_v2)?|"
    r"ltoken(?:_v2)?|stoken|pass_token|captcha(?:_output|_token)?|lot_number|gen_time|"
    r"geetest_(?:challenge|validate|seccode)|token|password|passwd|secret|authorization|"
    r"auth|session(?:_id)?|ticket|uid|mid|challenge|validate|seccode|ds)"
    r"(\s*[\"']?\s*[:=]\s*[\"']?)([^\s,，;；&\"'}\]]+)"
)
_AUTH_SCHEME = re.compile(r"(?i)(?<![A-Za-z0-9_])(bearer|basic)\s+[A-Za-z0-9._~+/=-]+")
_LONG_VALUE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9._~+/=-]{24,}(?![A-Za-z0-9])")
_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9.-])")
_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_IDENTIFIER = re.compile(r"(?<!\d)\d{6,20}(?!\d)")


class GameNotes(NamedTuple):
    name: str
    resource: str
    endpoint: str
    regions: tuple
    query: Callable[[str, str], dict]
    sign: Callable
    parse: Callable[[object, dict, str], tuple]


def _notes_query(uid, region):
    return {"role_id": uid, "server": region}


def _signed(client, cookie, query):
    return client.signed(cookie, query=urlencode(sorted(query.items())))


def _parse_genshin(api, value, step):
    return value.get("current_resin"), value.get("max_resin"), value.get("resin_recovery_time")


def _parse_starrail(api, value, step):
    return value.get("current_stamina"), value.get("max_stamina"), value.get("stamina_recover_time")


def _parse_zzz(api, value, step):
    energy = api.obj(value.get("energy"), step)
    progress = api.obj(energy.get("progress", energy), step)
    return progress.get("current"), progress.get("max"), progress.get("restore", energy.get("restore"))


GAMES = {
    "hk4e_cn": GameNotes("原神", "树脂", ENDPOINT, ("cn_gf01", "cn_qd01"),
                         _notes_query, _signed, _parse_genshin),
    "hkrpg_cn": GameNotes(
        "崩坏：星穹铁道", "开拓力",
        "https://api-takumi-record.mihoyo.com/game_record/app/hkrpg/api/note",
        ("prod_gf_cn", "prod_qd_cn"), _notes_query, _signed, _parse_starrail),
    "nap_cn": GameNotes(
        "绝区零", "电量",
        "https://api-takumi-record.mihoyo.com/event/game_record_zzz/api/zzz/note",
        ("prod_gf_cn", "prod_qd_cn"), _notes_query, _signed, _parse_zzz),
}


def _status_code(value):
    return value if type(value) is int and 100 <= value <= 599 else None


def _retcode(value):
    return value if type(value) is int and -(2**63) <= value < 2**63 else None


class NotesError(ValueError):
    def __init__(self, message, retcode=None):
        super().__init__(message)
        self.retcode = _retcode(retcode)


TRANSIENT_BACKOFF = (300, 900, 3600, 21600)
VERIFICATION_COOLDOWN = 86400
TRANSIENT_CODES = frozenset((5003, -5003))
VERIFICATION_CODES = frozenset((1034, 10035))


def _exception_retcode(exc):
    value = exc.retcode if hasattr(exc, "retcode") else getattr(exc, "code", None)
    return _retcode(value)


def _next_retry_at(retcode, failures, now):
    if retcode in VERIFICATION_CODES:
        return now + VERIFICATION_COOLDOWN
    if retcode in TRANSIENT_CODES:
        return now + TRANSIENT_BACKOFF[min(max(1, failures), len(TRANSIENT_BACKOFF)) - 1]
    return 0


def _safe_message(value):
    if not isinstance(value, str):
        return ""
    text = " ".join("".join(char if char.isprintable() else " " for char in value).split())
    text = _AUTH_SCHEME.sub(lambda match: f"{match.group(1)} [已脱敏]", text)
    text = _SENSITIVE_VALUE.sub(lambda match: f"{match.group(1)}=[已脱敏]", text)
    text = _EMAIL.sub("[已脱敏]", text)
    text = _PHONE.sub("[已脱敏]", text)
    text = _IDENTIFIER.sub("[已脱敏]", text)
    text = _LONG_VALUE.sub("[已脱敏]", text)
    return text[:177] + "..." if len(text) > 180 else text


def _safe_x_rpc_headers(headers):
    if not hasattr(headers, "items"):
        return ()
    return tuple(sorted({
        name.lower() for name in headers
        if isinstance(name, str) and name.lower() in SAFE_X_RPC_HEADERS
    }))


def _diagnostic(step, http_status, retcode, message, headers=()):
    meta = []
    status = _status_code(http_status)
    if status is not None:
        meta.append(f"HTTP {status}")
    code = _retcode(retcode)
    if code is not None:
        meta.append(f"retcode {code}")
    detail = _safe_message(message)
    text = step + (f"（{'，'.join(meta)}）" if meta else "") + (f"：{detail}" if detail else "")
    safe_headers = _safe_x_rpc_headers(headers)
    if safe_headers:
        # Presence is useful for diagnosis; values can contain verification material.
        text += "；响应头：" + "、".join(safe_headers)
    return text


def _code_message(name, code):
    if code == 10102:
        return f"请在米游社手动开启{name}实时便笺，再重新读取"
    if code in (1034, 10035):
        return ("需在米游社完成官方验证（人工验证），完成后可重试；"
                "签到验证码插件不能用于便笺，本插件不会自动验证或绕过")
    if code in (5003, -5003):
        return "接口校验未通过，请稍后重试或检查米游社登录状态"
    return ""


def read_notes(api, client, account, role):
    game, region, uid = role
    spec = GAMES.get(game)
    if spec is None or region not in spec.regions:
        raise NotesError("不支持该游戏或服务器的实时便笺")
    step = f"读取{spec.name}便笺"
    query = spec.query(uid, region)
    http_status, response_headers = None, {}
    try:
        cookie = {**api.web_cookie(account), "ltuid_v2": account["uid"],
                  "ltmid_v2": account["mid"], "ltoken_v2": account["ltoken"]}
        headers = spec.sign(client, cookie, query)
        result, response_headers = client.request(
            step, "GET", spec.endpoint, headers=headers, query=query)
        http_status = _status_code(getattr(result, "http_status", 200))
    except (ValueError, KeyError) as exc:
        code = _exception_retcode(exc)
        message = _code_message(spec.name, _retcode(code)) or "请求失败，请检查登录状态或稍后重试"
        raise NotesError(_diagnostic(
            step, getattr(exc, "http_status", http_status), code,
            message, response_headers), code) from None
    result_retcode = result.get("retcode") if isinstance(result, dict) else None
    if _retcode(result_retcode) is None:
        raise NotesError(f"{step}返回数据无效")
    if result_retcode != 0:
        message = _code_message(spec.name, result_retcode) or result.get("message", "")
        raise NotesError(_diagnostic(
            step, http_status, result_retcode, message, response_headers), result_retcode)
    try:
        value = api.data(result, step)
        current, maximum, seconds = spec.parse(api, value, step)
    except ValueError:
        raise NotesError(_diagnostic(step, http_status, result_retcode,
                                     "响应格式异常", response_headers), result_retcode) from None
    if isinstance(seconds, str) and seconds.isascii() and seconds.isdecimal() and len(seconds) <= 7:
        seconds = int(seconds)
    if (type(current) is not int or type(maximum) is not int or type(seconds) is not int
            or not 1 <= maximum <= 10000 or not 0 <= current <= maximum or not 0 <= seconds <= 7 * 86400
            or current < maximum and seconds == 0):
        raise NotesError(f"便笺返回的{spec.resource}数据无效", result_retcode)
    return current, maximum, seconds


class Service:
    def __init__(self, context, reader=None):
        self.context, self.store = context, Store(context.data)
        self.reader = reader or read_notes
        self.operation = threading.Lock()
        self.idle = threading.Condition(self.operation)
        self.stopping, self.wake = threading.Event(), threading.Event()
        self.busy, self.paused, self.requested, self.worker = False, False, False, None
        self.error = ""

    def status(self):
        with self.operation:
            busy = self.busy or self.paused or self.requested
            error = self.error
        now = time.time()
        config = self.store.settings()
        rows = [{**row, "uid": "尾号 " + row["uid"][-4:],
                 "game_name": GAMES[row["game"]].name, "resource": GAMES[row["game"]].resource,
                 "stale": bool(row["error"]) or
                 not row["at"] or now - row["at"] > config["interval"] * 60 + 300}
                for row in self.store.rows()]
        return dict(settings=config, notes=rows, error=error,
                    busy=busy, checked=self.store.checked())

    def change(self, action, value=None):
        with self.operation:
            if self.busy:
                raise ModuleError("正在读取便笺，请稍后再试")
            if self.stopping.is_set() or self.paused or self.requested:
                raise ModuleError("任务已排队、正在停止或更新")
            if action == "settings":
                self.store.save(value)
            elif action == "refresh":
                self.requested = True
            else:
                raise ValueError("操作不存在")
            self.wake.set()

    def sync(self, now=None):
        clock = (lambda: int(time.time())) if now is None else (lambda: now)
        started = clock()
        with self.operation:
            if self.busy or self.stopping.is_set() or self.paused:
                return
            config = self.store.settings()
            force, self.requested = self.requested, False
            if not force and (not config["auto"] or started < self.store.checked() + config["interval"] * 60):
                return
            self.busy = True
        try:
            account_api = self.context.require("miyoushe-account")
            accounts = account_api["accounts"]()
            poll_error = ""
            # Account identifiers are not credentials; remove samples for deleted accounts.
            retained = []
            fresh = set()
            for account in accounts:
                if self.stopping.is_set():
                    break
                label = (account.get("note") or account.get("name") or "账号尾号 " + account["uid"][-4:])[:80]
                owner = hashlib.sha256(account["uid"].encode()).hexdigest() + ":"
                try:
                    with account_api["connect"]() as client:
                        bound = client.roles(account)
                        roles = []
                        for game, spec in GAMES.items():
                            roles.extend([r for r in bound if r[0] == game and r[1] in spec.regions][:20])
                        for role in roles:
                            if self.stopping.is_set():
                                break
                            key = owner + hashlib.sha256((":".join(role)).encode()).hexdigest()
                            retained.append(key)
                            previous = self.store.retry(key)
                            if previous and previous["next_retry_at"] > started:
                                continue
                            try:
                                sample = self.reader(account_api["api"], client, account, role)
                            except (ModuleError, ValueError) as exc:
                                retcode = _exception_retcode(exc)
                                failures = (previous["failures"] if previous else 0) + 1
                                retry_at = _next_retry_at(retcode, failures, clock())
                                self.store.record(key, label, role[1], role[2], None, started,
                                                  str(exc)[:180] or "便笺读取失败", game=role[0],
                                                  retry=(retcode, failures, retry_at))
                            else:
                                self.store.record(key, label, role[1], role[2], sample, clock(), game=role[0])
                                fresh.add(key)
                except (ModuleError, ValueError):
                    # Failed role discovery must not remove previous samples or expose credentials.
                    for row in self.store.rows():
                        if row["key"].startswith(owner):
                            retained.append(row["key"])
                            self.store.record(row["key"], label, row["region"], row["uid"], None, started,
                                              "角色读取失败，数据已过期，请检查米游社登录状态",
                                              game=row["game"])
                    poll_error = "部分账号角色读取失败，请检查米游社登录状态"
            if not self.stopping.is_set():
                self.store.retain(retained)
                self.store.checked(started)
                self.deliver(clock(), config, fresh)
                with self.operation:
                    self.error = poll_error
        finally:
            with self.idle:
                self.busy = False
                self.wake.clear()
                self.idle.notify_all()

    def deliver(self, now, config, fresh):
        if not config["email"]:
            return
        send = self.context.optional("notification.mail.v1")
        if not send:
            return
        for row in self.store.rows():
            if self.stopping.is_set():
                return
            if (row["game"] != "hk4e_cn" or row["error"] or row["key"] not in fresh or row["mail"] != "pending"
                    or row["full_at"] - now > config["before_minutes"] * 60):
                continue
            if not self.store.claim(row["key"]):
                continue
            content = (f"原神：\n{row['label']} · 角色尾号 {row['uid'][-4:]}\n"
                       f"当前树脂 {row['current']}/{row['maximum']}\n"
                       f"预计 {max(0, row['full_at'] - now) // 60} 分钟后回满")
            try:
                reply = send("[原神便笺] 树脂回满提醒", content)
                state = "sent" if reply == "sent" else "pending" if reply == "disabled" else "uncertain"
            except ModuleError:
                state = "pending"
            except Exception:
                state = "uncertain"
            self.store.finish(row["key"], state)

    def start(self):
        self.worker = threading.Thread(target=self.schedule, daemon=True, name="genshin-notes")
        self.worker.start()

    def schedule(self):
        while not self.stopping.is_set():
            self.wake.wait(15)
            self.wake.clear()
            if self.stopping.is_set():
                return
            try:
                self.sync()
            except Exception:
                with self.operation:
                    if not self.stopping.is_set():
                        self.error = "便笺读取失败，请检查账号状态后重试"

    def quiesce(self):
        with self.operation:
            self.stopping.set()
            self.requested = False
            self.wake.set()

    def stop(self):
        self.quiesce()
        with self.operation:
            worker = self.worker
        if worker and worker is not threading.current_thread():
            worker.join(10)
            if worker.is_alive():
                raise ModuleError("便笺请求尚未完成，请稍后重试停止")
        with self.idle:
            if not self.idle.wait_for(lambda: not self.busy, timeout=10):
                raise ModuleError("便笺请求尚未完成，请稍后重试停止")

    @contextmanager
    def update_guard(self, minutes):
        reason = "便笺任务正在执行或更新"
        reserved = False
        with self.operation:
            if self.busy:
                reason = "便笺任务正在执行或更新"
            elif self.requested:
                self.paused = True
                reserved = True
                reason = "便笺检查已排队"
            elif self.paused:
                reason = "便笺更新保护已生效"
            elif self.stopping.is_set():
                reason = "便笺任务正在停止"
            else:
                self.paused = True
                reserved = True
                reason = ""
        try:
            if reserved and not reason:
                try:
                    config, now = self.store.settings(), time.time()
                    reason = ""
                    if (config["auto"] and config["email"]
                            and self.context.optional("notification.mail.v1")):
                        interval = config["interval"] * 60
                        first_poll = max(now, self.store.checked() + interval)
                        for row in self.store.rows():
                            if (row["game"] != "hk4e_cn" or row["error"]
                                    or row["mail"] != "pending" or row["full_at"] is None
                                    or row["current"] >= row["maximum"]):
                                continue
                            threshold = row["full_at"] - config["before_minutes"] * 60
                            # Mail follows a fresh poll, not a timer at the cached threshold.
                            due = first_poll + max(0, math.ceil((threshold - first_poll) / interval)) * interval
                            if due <= min(now + minutes * 60, row["full_at"] + interval):
                                reason = "树脂回满提醒即将在保护窗口内执行"
                                break
                except Exception:
                    reason = "无法核对便笺排期，已延迟更新"
            yield reason
        finally:
            if reserved:
                with self.operation:
                    self.paused = False
                    self.wake.set()
