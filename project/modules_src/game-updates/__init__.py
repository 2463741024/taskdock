from module_runtime import Addon

from .app import create_app
from .service import Service


def create(context):
    service = Service(context)
    app = create_app(service)
    service.start()
    return Addon(wsgi=app, exports={"status": service.status}, quiesce=service.quiesce,
                 stop=service.stop, update_guard=service.update_guard)
