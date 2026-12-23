from module_runtime import Addon, attach_scheduler

from .app import create_app
from .service import Service


def create(context):
    service = Service(context)

    addon = Addon(
        wsgi=create_app(service),
        exports={
            "check": service.check_now,
            "status": service.status,
        },
        quiesce=service.quiesce,
        stop=service.stop,
        update_guard=service.reservation.guard,
        update_guard_targets=(
            "miyoushe-account",
            "mail-delivery",
        ),
        tracked_operations=("check",),
    )

    return attach_scheduler(
        context,
        addon,
        "starrail-codes",
        service.scheduled_check,
        15,
    )
