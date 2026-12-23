from module_runtime import Addon
from .app import create_app
from .service import Service


def create(context):
    service = Service(context)
    try:
        app = create_app(service)
        service.start()
        return Addon(wsgi=app, exports={"run": service.run, "status": service.status},
                     capabilities={"signin.daily-report.skland.v1": service.daily_report,
                                   "schedule.timeline.skland.v1": service.timeline},
                     quiesce=service.quiesce, stop=service.stop, update_guard=service.update_guard)
    except Exception:
        service.stop()
        raise
