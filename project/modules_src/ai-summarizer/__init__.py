from module_runtime import Addon

from .app import create_app
from .summary import extract_summary


def create(context):
    return Addon(
        wsgi=create_app(context.hub),
        capabilities={"text.summary.extract.v1": extract_summary},
    )
