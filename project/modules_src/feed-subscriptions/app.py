import secrets

from flask import Response, jsonify, render_template, request, session
from module_runtime import ModuleError
from plugin_web import plugin_app
from datetime import datetime
from .storage import TZ
from .feeds import write_opml


def create_app(service):
    app = plugin_app(__name__, service.context.hub, "taskdock_feeds")
    @app.before_request
    def import_size():
        if request.endpoint == "change" and request.view_args.get("action") == "import":
            request.max_content_length = 256 * 1024
    app.extensions["feed_subscriptions"] = service

    @app.errorhandler(ValueError)
    @app.errorhandler(ModuleError)
    def invalid(exc):
        return jsonify(error=str(exc)), 400

    @app.get("/")
    def home():
        session.setdefault("token", secrets.token_urlsafe(32))
        return render_template("index.html", token=session["token"], **service.status())

    @app.template_filter("stamp")
    def stamp(ts):
        return datetime.fromtimestamp(ts, TZ).strftime("%m-%d %H:%M") if ts else "尚未同步"

    @app.get("/api/status")
    def status():
        return jsonify(service.status())

    @app.get("/api/export/<format>")
    def export(format):
        rows = service.store.feeds()
        if format == "opml":
            content, suffix, mime = write_opml(rows), "opml", "text/x-opml"
        elif format == "urls":
            content, suffix, mime = "".join(row["url"] + "\n" for row in rows), "txt", "text/plain"
        else:
            return jsonify(error="导出格式无效"), 404
        return Response(content, mimetype=mime, headers={
            "Content-Disposition": f'attachment; filename="taskdock-feeds.{suffix}"'})

    @app.post("/api/<action>")
    def change(action):
        data = request.get_json()
        if not isinstance(data, dict):
            raise ValueError("请求格式无效")
        result = service.change(action, data)
        if action == "import":
            return jsonify(result)
        return jsonify(message={"sync": "已提交同步", "save": "订阅已保存", "remove": "订阅已删除",
                                "email": "摘要设置已保存"}[action]), 202 if action == "sync" else 200

    return app
