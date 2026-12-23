from module_runtime import Addon

from .service import create_service


def create(context):
    solver, app = create_service(context.data, runtime=context.runtime_python, model_dir=context.runtime_assets)
    return Addon(
        exports={"solve": solver.solve, "health": solver.health, "settings": solver.store.public},
        capabilities={"miyoushe.sign-verification.v1": solver.solve},
        quiesce=solver.quiesce,
        stop=solver.stop,
        wsgi=app,
    )
