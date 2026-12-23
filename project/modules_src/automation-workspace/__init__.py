import threading
import time
from contextlib import ExitStack, contextmanager

from module_runtime import Addon, ModuleError
from plugin_web import mail_test_gate
from .app import create_app

def create(context):
    app = create_app(context.data, context.hub)
    store, tasks = app.extensions["workspace"]
    stop = tasks.stopping
    workers = [threading.Thread(target=app.extensions["schedule_credit"], args=(stop,), daemon=True)]
    for worker in workers:
        worker.start()

    def shutdown():
        stop.set()
        deadline = time.monotonic() + 10
        for worker in workers:
            worker.join(max(0, deadline - time.monotonic()))
        if any(worker.is_alive() for worker in workers):
            raise ModuleError("工作台调度尚未结束，请稍后重试停止")
        if not tasks.lock.acquire(timeout=max(0, deadline - time.monotonic())):
            raise ModuleError("工作台仍有签到或兑换任务运行，请稍后重试停止")
        tasks.lock.release()

    @contextmanager
    def update_guard(_minutes):
        reason = "签到、兑换、AI 或邮件任务正在执行"
        with ExitStack() as guard:
            with ExitStack() as locks:
                for lock in (tasks.lock, tasks.scheduler_lock, mail_test_gate.lock):
                    if not lock.acquire(blocking=False):
                        break
                    locks.callback(lock.release)
                else:
                    if not (tasks.credit_running or tasks.maintenance.is_set() or stop.is_set()
                            or mail_test_gate.in_flight or mail_test_gate.reserved.is_set()):
                        tasks.maintenance.set()
                        guard.callback(tasks.maintenance.clear)
                        mail_test_gate.reserved.set()
                        guard.callback(mail_test_gate.reserved.clear)
                        reason = ""
            yield reason

    addon = Addon(
        wsgi=app,
        capabilities={"schedule.timeline.miyoushe.v1": tasks.timeline,
                      "workspace.activity.v1": store.note},
        exports={"store": store},
        stop=shutdown,
        update_guard=update_guard,
        update_guard_targets=("miyoushe-account", "miyoushe-sign", "genshin-redeem",
                              "ai-checkin", "mail-delivery", "capability:miyoushe.sign-verification.v1"),
    )
    addon.quiesce = stop.set
    return addon
