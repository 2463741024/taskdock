"""Read-only aggregation of plugin-owned schedules."""
import time

STATES = {
    "waiting": "等待执行", "retry": "等待重试", "running": "执行中",
    "completed": "已运行", "failed": "运行失败", "uncertain": "待核实", "skipped": "已跳过",
    "disabled": "自动任务已关闭", "unknown": "排期尚未就绪", "overdue": "逾期未运行",
}

def valid_timestamp(value):
    return value is None or (type(value) in (int, float) and 0 <= value <= 32_503_680_000)


def snapshot(context, now=None, *, capabilities=None):
    now = time.time() if now is None else now
    items, errors = [], []
    for capability, provider in sorted(context.optional_all("schedule.timeline.").items()):
        if capabilities is not None and capability not in capabilities:
            continue
        try:
            rows = provider()
            if not isinstance(rows, list) or len(rows) > 200:
                raise ValueError()
            validated = []
            for row in rows:
                if not isinstance(row, dict) or row.get("state") not in STATES:
                    raise ValueError()
                title, key = row.get("title"), row.get("key")
                if not isinstance(title, str) or not isinstance(key, str):
                    raise ValueError()
                due = row.get("planned_at")
                next_at = row.get("next_at")
                if not valid_timestamp(due) or not valid_timestamp(next_at):
                    raise ValueError()
                grace = row.get("grace_minutes", 15)
                if type(grace) not in (int, float) or not 0 <= grace <= 120:
                    raise ValueError()
                uncertain = False
                if "uncertain" in row:
                    uncertain = row["uncertain"]
                    if type(uncertain) is not bool:
                        raise ValueError()
                state = row["state"]
                if state == "failed" and uncertain:
                    state = "uncertain"
                # A pending retry or an explicit skip is not a missed first run.
                if state == "waiting" and due is not None and now > due + grace * 60:
                    state = "overdue"
                item = dict(key=capability + ":" + key[:120], title=title[:160],
                            planned_at=due, state=state, label=STATES[state])
                if state == "uncertain":
                    item["uncertain"] = True
                if "next_at" in row:
                    item["next_at"] = next_at
                validated.append(item)
            items.extend(validated)
        except Exception:
            errors.append(dict(provider=capability, message="任务计划暂不可用"))
    items.sort(key=lambda row: (row["planned_at"] is None, row["planned_at"] or 0, row["key"]))
    return dict(at=now, items=items, errors=errors,
                overdue=sum(row["state"] == "overdue" for row in items))
