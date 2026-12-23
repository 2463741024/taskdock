import logging
import time
from datetime import datetime
from functools import partial
from sqlite3 import Error as SQLiteError
from threading import Lock
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from module_runtime import Addon, ModuleError, UpdateReservation, attach_scheduler
from .storage import Store
from .reports import redemption_text
from .schedule import Schedule

GENSHIN = "hk4e_cn"
REDEMPTION_INTERVAL = 60
COOLDOWN_RETCODE = -2016
FINAL_REDEMPTIONS = {
    0: "兑换成功，请查收游戏邮件", -2001: "兑换码已过期", -2003: "无效的兑换码",
    -2017: "该角色已兑换同类奖励", -2018: "该角色已兑换",
}
REDEEM_MESSAGES = {
    COOLDOWN_RETCODE: "兑换冷却中", -1071: "凭据已失效", -1033: "登录验证失败", -1035: "需要人工安全验证",
}
EXPIRED = "公告有效期已结束，未尝试兑换"
UNCERTAIN = "兑换结果待核实"


def create(context):
    account = context.require("miyoushe-account")
    api = account["api"]
    sdk = dict(api=api, error=api.APIError, games=api.GAMES,
               masked=account["masked"], role_label=account["role_label"],
               redeem_supported=api.redeem_supported, redemption_text=redemption_text,
               final_redemptions=FINAL_REDEMPTIONS, redeem_messages=REDEEM_MESSAGES,
               submission_locks={}, last_submission={})
    store = Store(context.data, sdk["games"])
    schedule = Schedule(store)
    schedule.migrate(context.data)

    def update_reason(minutes):
        tick = time.monotonic()
        due, daily = schedule.plan(datetime.now(ZoneInfo("UTC")), tick)
        return ("原神兑换码检查即将在保护窗口内执行"
                if daily is not None and due - tick <= minutes * 60 else "")

    reservation = UpdateReservation(update_reason, exclusive=True)

    def services(note=None):
        return SimpleNamespace(connect=lambda: account["connect"](),
                               store=SimpleNamespace(settings=schedule.config,
                                   note=note or logging.getLogger(__name__).info))

    def scan_now(note=None):
        return scan(sdk, store, services(note), account["accounts"](), int(time.time()))

    def redeem_now(accounts, by_game, *, retry_uncertain=False, note=None):
        operation = redeem_confirmed if retry_uncertain else redeem
        return operation(sdk, store, services(note), accounts, by_game)

    @reservation.wrap
    def scheduled_scan():
        def note(message):
            workspace = context.optional("workspace.activity.v1")
            if workspace:
                try:
                    workspace(message)
                    return
                except ModuleError:
                    pass
            logging.getLogger(__name__).info("%s", message)
        return schedule.run(lambda: scan_now(note))

    addon = Addon(capabilities={"genshin.reports.v1": store.ready_reports},
                 exports={"scan_now_v1": reservation.wrap(scan_now),
                          "history_now_v1": reservation.wrap(lambda note=None: history(store, services(note))),
                          "redeem_now_v1": reservation.wrap(redeem_now),
                          "scan_schedule_config_v1": schedule.config,
                          "scan_schedule_save_v1": reservation.wrap(schedule.save),
                          "scan_schedule_plan_v1": schedule.plan,
                          **{name: getattr(store, name) for name in
                             ("redemption_result", "set_redeemed", "stage_code_update", "saved_codes",
                              "save_code_history", "code_expired", "redeemable_codes",
                              "pending_code_updates", "complete_code_update", "ready_reports",
                              "redeemed_count")}},
                 update_guard=reservation.guard,
                 tracked_operations=("scan_now_v1", "history_now_v1", "redeem_now_v1"),
                 update_guard_targets=("automation-workspace", "mail-delivery"))
    return attach_scheduler(context, addon, "genshin-redeem", scheduled_scan, 10)


def history(store, tasks):
    now = int(time.time())
    with tasks.connect() as client:
        codes = client.genshin_feed_codes(now, include_expired=True)
    store.save_code_history(codes, now)
    tasks.store.note(f"已同步 {len(codes)} 个原神国服历史兑换码")


def collect(sdk, tasks, now):
    game = sdk["games"][GENSHIN]
    api_error = sdk["error"]
    codes = []
    with tasks.connect() as client:
        try:
            codes.extend(client.live_codes(game, now))
        except api_error as exc:
            tasks.store.note(str(exc))
        if tasks.store.settings()["github_codes"]:
            try:
                codes.extend(client.genshin_feed_codes(now))
            except api_error as exc:
                tasks.store.note(str(exc))
    return codes


def scan(sdk, store, tasks, accounts, now):
    candidates = collect(sdk, tasks, now)
    store.stage_code_update({GENSHIN: candidates}, now)
    if not accounts:
        tasks.store.note("已保存原神兑换码" if candidates else "本轮未发现可保存的原神兑换码")
        return

    processed = set()
    game_names = {GENSHIN: sdk["games"][GENSHIN].name}
    for ident, by_game in store.pending_code_updates(GENSHIN):
        outcomes = redeem(sdk, store, tasks, accounts, by_game, scan_at=now)
        processed.update(code.upper() for code in by_game[GENSHIN])
        report = sdk["redemption_text"](by_game, outcomes, game_names)
        store.complete_code_update(ident, report, game=GENSHIN)

    retry_codes = {}
    for code in store.redeemable_codes(GENSHIN, now):
        key = code.upper()
        if key not in processed:
            retry_codes.setdefault(key, code)
    if retry_codes:
        redeem(sdk, store, tasks, accounts, {GENSHIN: list(retry_codes.values())}, scan_at=now)
    elif not processed:
        tasks.store.note("本轮未发现可兑换的原神新码")


def redeem(sdk, store, tasks, accounts, by_game, *, scan_at=None):
    return _redeem(sdk, store, tasks, accounts, by_game, manual=scan_at is None)


def redeem_confirmed(sdk, store, tasks, accounts, by_game):
    return _redeem(sdk, store, tasks, accounts, by_game, manual=True, allow_uncertain=True)


def submit(sdk, store, client, account, role, code, claim):
    api_error = sdk["error"]
    finals, rejections = sdk["final_redemptions"], sdk["redeem_messages"]
    finish = partial(store.finish_redemption_attempt, account, role, code)
    try:
        # A slow earlier exchange or the durable claim itself may cross the deadline.
        if claim.expires_at is not None and claim.expires_at <= int(time.time()):
            finish(uncertain=claim.was_uncertain)
            return EXPIRED, "continue"
        try:
            sdk["last_submission"][str(account["uid"])] = time.monotonic()
            retcode = client.redeem(account, role, code)
        except api_error as exc:
            if getattr(exc, "request_not_sent", False) is not True:
                finish(uncertain=True)
                return f"{UNCERTAIN}：{exc}", "stop"
            finish(uncertain=claim.was_uncertain)
            detail = f"{exc}（上次结果仍待核实）" if claim.was_uncertain else str(exc)
            return detail, "stop"
        if retcode in finals:
            store.set_redeemed(account, role, code, retcode)
            return f"{finals[retcode]}（{retcode}）", "continue"
        if retcode in rejections:
            if retcode == COOLDOWN_RETCODE:
                sdk["last_submission"][str(account["uid"])] = time.monotonic()
            finish(uncertain=claim.was_uncertain)
            detail = f"{rejections[retcode]}（{retcode}）"
            if claim.was_uncertain:
                detail = f"{detail}，上次结果仍待核实"
            return detail, "cooldown" if retcode == COOLDOWN_RETCODE else "stop"
        finish(uncertain=True)
        return f"{UNCERTAIN}（业务码 {retcode}）", "continue"
    except Exception:
        try:
            finish(uncertain=True)
        except SQLiteError:
            # An unavailable database still holds the committed sending claim.
            pass
        raise


def claim_and_submit(sdk, store, client, account, role, code, *, allow_uncertain, blocked, note):
    uid = str(account["uid"])
    with sdk["submission_locks"].setdefault(uid, Lock()):
        for attempt in range(2):
            previous = sdk["last_submission"].get(uid)
            wait = 0 if previous is None else previous + REDEMPTION_INTERVAL - time.monotonic()
            claim = store.claim_redemption(account, role, code, int(time.time()),
                                           allow_uncertain=allow_uncertain, blocked=blocked, defer=wait > 0)
            if claim.state == "deferred":
                time.sleep(wait)
                claim = store.claim_redemption(account, role, code, int(time.time()),
                                               allow_uncertain=allow_uncertain)
            if claim.state != "claimed":
                return claim, None, False
            detail, outcome = submit(sdk, store, client, account, role, code, claim)
            if outcome != "cooldown":
                return claim, detail, outcome == "stop"
            if attempt == 0:
                note(f"{detail}，将在 60 秒后重试一次")
        return claim, f"{detail}，重试后仍处于冷却", False


def _redeem(sdk, store, tasks, accounts, by_game, *, manual, allow_uncertain=False):
    if by_game.keys() != {GENSHIN}:
        raise ModuleError("原神兑换码插件仅支持原神国服")
    APIError, masked, role_label = (sdk[key] for key in ("error", "masked", "role_label"))
    redeem_supported, finals = sdk["redeem_supported"], sdk["final_redemptions"]
    results = []
    for account in accounts:
        label = masked(account["uid"])
        with tasks.connect() as client:
            try:
                roles = client.roles(account)
            except APIError as exc:
                tasks.store.note(f"{label} · {exc}")
                for biz, codes in by_game.items():
                    known_roles = [role for role in account.get("roles", [])
                                   if role[0] == biz and redeem_supported(role)]
                    targets = [role_label(account["uid"], role) for role in known_roles] or [label]
                    results.extend((biz, code, target, f"未尝试，{exc}")
                                   for code in codes for target in targets)
                continue
            found = set()
            for role in roles:
                biz = role[0]
                if not by_game.get(biz) or not redeem_supported(role):
                    continue
                found.add(biz)
                prefix = role_label(account["uid"], role)
                blocked = None
                seen = set()
                for code in by_game[biz]:
                    key = code.upper()
                    if key in seen:
                        continue
                    seen.add(key)
                    claim, detail, stop_role = claim_and_submit(
                        sdk, store, client, account, role, code,
                        allow_uncertain=allow_uncertain, blocked=blocked is not None,
                        note=lambda message: tasks.store.note(f"{prefix} · {code} · {message}"))
                    if claim.state == "complete":
                        previous_result = finals.get(claim.retcode, f"业务码 {claim.retcode}")
                        results.append((biz, code, prefix, f"{previous_result}（已有记录）"))
                        continue
                    if claim.state == "blocked":
                        results.append((biz, code, prefix, f"本轮未尝试，{blocked}"))
                        continue
                    if claim.state != "claimed":
                        detail = {"expired": EXPIRED, "sending": "该角色的兑换正在提交，未重复发送",
                                  "uncertain": f"{UNCERTAIN}，未重复提交"}[claim.state]
                        results.append((biz, code, prefix, detail))
                        if manual:
                            tasks.store.note(f"{prefix} · {code} · {detail}")
                        continue
                    results.append((biz, code, prefix, detail))
                    tasks.store.note(f"{prefix} · {code} · {detail}")
                    if stop_role:
                        blocked = detail
            if not found:
                tasks.store.note(f"{label} · 没有对应的可兑换角色")
            for biz in by_game.keys() - found:
                results.extend((biz, code, label, "没有对应的可兑换角色") for code in by_game[biz])
    return results
