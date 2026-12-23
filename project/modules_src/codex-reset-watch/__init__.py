from module_runtime import Addon

from .app import create_app
from .service import Service


def create(context):
    service = Service(context)
    app = create_app(service)
    service.start()
    return Addon(
        wsgi=app,
        quiesce=service.quiesce,
        stop=service.stop,
        update_guard_targets=("mail-delivery",),
        update_guard=service.update_guard,
        exports={"status": service.status},
    )
