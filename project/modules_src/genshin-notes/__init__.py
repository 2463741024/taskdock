from module_runtime import Addon
from .app import create_app
from .service import Service


def create(context):
    service = Service(context)
    try:
        app = create_app(service)
        service.start()
        return Addon(wsgi=app, exports={"status": service.status},
                     stop=service.stop, quiesce=service.quiesce, update_guard=service.update_guard,
                     update_guard_targets=("mail-delivery",))
    except Exception:
        service.stop()
        raise
