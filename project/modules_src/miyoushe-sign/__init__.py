import re
import logging
import time
from datetime import datetime
from functools import partial
from zoneinfo import ZoneInfo
from module_runtime import Addon, ModuleError, UpdateReservation, attach_scheduler
from .schedule import Schedule
from .storage import Store

VERIFICATION = "miyoushe.sign-verification.v1"

def create(context):
    account = context.require("miyoushe-account")

    def note(message):
        workspace = context.optional("workspace.activity.v1")
        if workspace:
            try:
                workspace(message)
                return
            except ModuleError:
                pass
        logging.getLogger(__name__).info("%s", message)

    store = Store(context.data, account["accounts"], lambda: schedule.config(), note,
                  account["masked"], account["role_label"], account["api"].GAMES)
    schedule = Schedule(store)
    schedule.migrate(context.data)

    def plan():
        config = schedule.config()
        if not config["auto_sign"]:
            return None
        now = datetime.now(ZoneInfo(config["timezone"]))
        day = now.date().isoformat()
        recovery = store.recovery_due(day)
        if not store.batch_completed(day):
            return day, recovery or schedule.due(config, now.date()).timestamp(), False
        retry = store.retry_due(day)
        if retry is not None:
            return day, max(retry, recovery or 0), True
        return None

    def update_reason(minutes):
        task = plan()
        if task and task[1] - time.time() <= minutes * 60 and account["accounts"]():
            return "米游社签到即将在保护窗口内执行"
        return ""

    reservation = UpdateReservation(update_reason, exclusive=True)

    @reservation.wrap
    def scheduled_check():
        task = plan()
        if task and task[1] <= time.time():
            check(context, store, account, task[0], automatic_retry=task[2])

    def daily_report(day):
        rows = store.report_items(day)
        for row in rows:
            if row["account_id"] == "_batch":
                row.update(account_name="本次任务", game="米游社")
        done = store.batch_completed(day)
        attempted = any(row["status"] != "未执行" for row in rows)
        return dict(key="miyoushe-sign", title="米游社签到", order=10,
                    expected=bool(schedule.config()["auto_sign"] and account["accounts"]()),
                    completed=done, attempted=attempted,
                    items=[row for row in rows if row["status"] != "未执行"])

    addon = Addon(capabilities={"signin.daily-report.miyoushe.v1": daily_report},
                 exports={"retry_due": store.retry_due,
                          "check_now_v1": reservation.wrap(partial(check, context, store, account)),
                          "sign_schedule_config_v1": schedule.config,
                          "sign_schedule_save_v1": reservation.wrap(schedule.save),
                          "sign_schedule_due_v2": lambda day: schedule.due(schedule.config(), day),
                          **{name: getattr(store, name) for name in
                             ("record_check", "previous_targets", "known_targets", "report", "report_items",
                              "batch_completed", "mark_batch", "checked", "set_checked",
                              "statistics", "reset_checked")}},
                 update_guard=reservation.guard,
                 tracked_operations=("check_now_v1",),
                 update_guard_targets=("automation-workspace", f"capability:{VERIFICATION}"))
    return attach_scheduler(context, addon, "miyoushe-sign", scheduled_check, 10)

def check(context, store, account_api, day, *, force=False, automatic_retry=False):
    if automatic_retry and store.retry_due(day) is None:
        return
    try:
        return run_check(context, store, account_api, day, force=force, automatic_retry=automatic_retry)
    except Exception:
        store.record_check(day, "_batch", "batch", "本次任务", "失败", "签到任务中断，已提交的目标不会自动重复执行")
        raise


def run_check(context, store, account_api, day, *, force=False, automatic_retry=False):
    APIError = account_api["api"].APIError
    masked, role_label = (account_api[key] for key in ("masked", "role_label"))
    verification_error = ""

    def verify(challenge):
        nonlocal verification_error
        verification_error = ""
        try:
            handler = context.optional(VERIFICATION)
            if handler is None:
                verification_error = "验证码插件未安装或未运行"
                return None
            proof = handler(challenge)
            if proof is None:
                verification_error = "验证码插件未返回结果，可能已关闭自动验证"
            elif not isinstance(proof, dict) or not all(
                isinstance(proof.get(key), str)
                and re.fullmatch(r"[\x21-\x7e]{1,4096}", proof[key])
                for key in ("challenge", "validate")
            ):
                verification_error = "验证码插件返回的结果格式无效"
                proof = None
            return proof
        except Exception as exc:
            reason = " ".join(str(exc).split())[:160] or type(exc).__name__
            verification_error = f"验证码插件调用失败：{reason}"
            store.note(f"签到{verification_error}")
            return None
    accounts = account_api["accounts"]()
    retry_started = False
    if automatic_retry:
        targets = store.retry_targets(day)
        active = {acc["uid"] for acc in accounts}
        store.discard_retries(day, {(uid, target) for uid, target in targets if uid not in active})

    def claim(uid, target, label):
        nonlocal retry_started
        if not store.claim_target(day, uid, target, label, force=force, automatic_retry=automatic_retry,
                                  consume_retry=automatic_retry and not retry_started):
            return False
        if automatic_retry and not retry_started:
            retry_started = True
            store.note("开始自动重试签到失败项（今日最后一次自动补跑）")
        return True

    for account in accounts:
        account_id = account["uid"]
        if automatic_retry:
            pending = {target for uid, target in targets if uid == account_id}
            if not pending:
                continue
        elif not force and store.checked(account_id, day):
            continue
        label = masked(account_id)
        with account_api["connect"]() as client:
            failed = False
            if claim(account_id, "community", f"{label} · 社区"):
                eligible = False
                try:
                    detail = client.community(account, verify=verify)
                    state = {"打卡成功": "成功", "今日已打卡": "已完成"}.get(detail, "跳过")
                except APIError as exc:
                    hint = "，社区打卡可尝试改用短信登录" if exc.code == -100 and account["source"] == "qr" else ""
                    automatic = f"（自动验证：{verification_error}）" if exc.code == 1034 and verification_error else ""
                    state, detail = "失败", f"{exc}{hint}{automatic}"
                    eligible = getattr(exc, "retryable", False)
                    failed = True
                store.record_check(day, account_id, "community", f"{label} · 社区", state, detail,
                                   eligible=eligible and not automatic_retry)
            if not (automatic_retry or force) and store.target_state(day, account_id, "roles"):
                continue
            try:
                roles = client.roles(account)
            except APIError as exc:
                if automatic_retry:
                    if not getattr(exc, "retryable", False):
                        store.discard_retries(day, {(account_id, t) for t in pending if t != "community"})
                    continue
                known = store.known_targets(account, day)
                for target, name in known or [("roles", f"{label} · 游戏角色")]:
                    old = store.target_state(day, account_id, target)
                    if old:
                        continue
                    store.record_check(day, account_id, target, name, "失败", str(exc),
                                       eligible=getattr(exc, "retryable", False))
                continue
            if automatic_retry:
                missing = pending - {"community", "roles"} - {":".join(role) for role in roles}
                store.discard_retries(day, {(account_id, target) for target in missing})
            if not roles:
                store.record_check(day, account_id, "roles", f"{label} · 游戏角色",
                                        "跳过", "没有受支持的国服角色")
            for role in roles:
                target = ":".join(role)
                prefix = role_label(account_id, role)
                if not claim(account_id, target, prefix):
                    continue
                eligible = False
                try:
                    detail = client.sign_game(account, role, verify=verify)
                    state = "成功" if detail == "签到成功" else "已完成"
                except APIError as exc:
                    automatic = f"（自动验证：{verification_error}）" if exc.code == 1034 and verification_error else ""
                    state, detail = "失败", f"{exc}{automatic}"
                    eligible = getattr(exc, "retryable", False)
                    failed = True
                store.record_check(day, account_id, target, prefix, state, detail,
                                   eligible=eligible and not automatic_retry)
            if roles:
                store.clear_unknown_roles(day, account_id)
            if not failed and not any(row[3] == "失败" for row in store.report(day) if row[0] == account_id):
                store.set_checked(account_id, day)
    if automatic_retry and not retry_started and store.retry_due(day) is not None:
        store.record_check(day, "_batch", "batch", "本次任务", "失败", "暂未找到可补跑目标，稍后再试")
    elif accounts or automatic_retry:
        store.clear_batch_error(day)
        if accounts:
            store.mark_batch(day)
