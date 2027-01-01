import time
from math import isfinite
from threading import Lock

from module_runtime import Addon, UpdateReservation, attach_scheduler
from .platforms import day_at
from .service import CreditService

def create(context):
    bridge = CreditService(context.data, transport=getattr(getattr(context, "hub", None), "transport", None))
    cached = {}
    calls = Lock()
    snapshot = None

    def update_reason(minutes):
        if snapshot is None or time.monotonic() - snapshot[0] > 90:
            return "AI 签到排期尚未刷新，已延迟更新"
        summary = snapshot[1]
        if summary.get("day") != day_at():
            return "AI 签到排期尚未刷新，已延迟更新"
        for row in summary["items"]:
            if row["autoEnabled"] and row["canClaim"] and row["accountStatus"] == "active":
                due = row.get("nextRunAt")
                if (type(due) not in (int, float) or not isfinite(due)
                        or due / 1000 - time.time() <= minutes * 60):
                    return "AI 签到任务即将在保护窗口内执行"
        return ""

    reservation = UpdateReservation(update_reason)

    @reservation.wrap
    def call(command, args=None):
        nonlocal snapshot
        result = bridge.call(command, args)
        with calls:
            if command == "tick" and isinstance(result, dict):
                cached["daily"] = result
            elif (command == "daily" and isinstance(result, dict)
                  and result.get("day") == day_at()):
                cached["daily"] = result
            elif command == "status" and isinstance(result, dict):
                cached["daily"] = result.get("daily", {})
            if command in ("tick", "status") and isinstance(result, dict):
                summary = result if command == "tick" else result.get("daily")
                if isinstance(summary, dict) and isinstance(summary.get("items"), list):
                    if not bridge.lock.locked() or command == "tick":
                        snapshot = time.monotonic(), summary
            return result

    def timeline():
        summary = cached.get("daily", {})
        day = day_at()
        if summary.get("day") != day:
            return [dict(key=day, title="AI 签到", state="unknown", planned_at=None)]
        rows = []
        for item in summary.get("items", []):
            status = item.get("journalStatus")
            due = item.get("nextRunAt")
            today_due = due and day_at(due / 1000) == day
            uncertain = False
            if (not item.get("autoEnabled") or not item.get("canClaim")
                    or item.get("accountStatus") != "active"):
                state = "disabled"
            elif bridge.lock.locked():
                state = "running"
            elif status == "retryable" and today_due and not item.get("skippedToday"):
                state = "retry"
            elif status in ("confirmed", "already"):
                state = "completed"
            elif status == "pending":
                state, uncertain = "failed", True
            elif status in ("failed", "retryable"):
                state = "failed"
            elif item.get("skippedToday"):
                state = "skipped"
            else:
                state = "waiting" if due else "unknown"
            row = dict(key=str(item.get("id", "")),
                       title="AI 签到 · " + str(item.get("name") or item.get("provider") or "账号"),
                       state=state, planned_at=due / 1000 if today_due else None,
                       next_at=due / 1000 if due and state != "disabled" else None)
            if uncertain:
                row["uncertain"] = True
            rows.append(row)
        return rows

    def daily_report(day):
        idle = bool(bridge.lock.acquire(blocking=False))
        try:
            summary = call("daily", {"day": day})
        finally:
            if idle:
                bridge.lock.release()
        rows = summary.get("items", []) if summary.get("day") == day else []
        scheduled = [row for row in rows if row.get("autoEnabled") and row.get("canClaim", True)
                     and row.get("accountStatus") == "active" and not row.get("skippedToday")]
        attempted = [row for row in rows if row.get("journalStatus")]
        states = {"confirmed": "成功", "already": "已完成", "pending": "待核实",
                  "failed": "失败", "retryable": "失败", "idle": "跳过"}
        items = []
        for row in attempted:
            detail = row.get("message") or ""
            if row.get("amount") is not None:
                detail = f"今日奖励：{row['amount']}" + (f"\n{detail}" if detail else "")
            name = row.get("name") if row.get("name") != row["uid"] else ""
            items.append(dict(account_id=str(row.get("id", row["uid"])),
                              account_name=name or f"账号尾号 {row['uid'][-4:]}",
                              game=f"{row['provider']} / {row['variant']}",
                              status=states.get(row["journalStatus"], "待核实"), detail=detail))
        return dict(key="ai-checkin", title="AI 签到", order=200, expected=bool(scheduled),
                    completed=idle and all(row.get("journalStatus") for row in scheduled),
                    attempted=bool(attempted), items=items)

    addon = Addon(exports={"call": call}, stop=bridge.close, quiesce=bridge.stopping.set,
                 update_guard=reservation.guard,
                 tracked_operations=("check", "quota"),
                 update_guard_targets=("automation-workspace", "mail-delivery"),
                 capabilities={"signin.daily-report.ai.v1": daily_report,
                               "schedule.timeline.ai.v1": timeline,
                               "update.guard.ai.v1": True})
    return attach_scheduler(context, addon, "ai-checkin", lambda: call("tick"), 30)
