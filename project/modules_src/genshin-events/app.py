import secrets

from flask import jsonify, render_template, request, session
from module_runtime import ModuleError
from plugin_web import plugin_app


def create_app(service):
    app = plugin_app(__name__, service.context.hub, "taskdock_events_session", images=True)
    app.extensions["genshin_events"] = service

    @app.errorhandler(ValueError)
    @app.errorhandler(ModuleError)
    def invalid(exc):
        return jsonify(error=str(exc)), 400

    @app.get("/")
    def home():
        session.setdefault("token", secrets.token_urlsafe(32))
        return render_template("index.html", token=session["token"])

    @app.get("/api/status")
    def status():
        return jsonify(service.status())

    @app.get("/api/announcement")
    def announcement():
        item = service.store.announcement(request.args.get("id", ""))
        if item is None:
            return jsonify(error="未找到此活动公告"), 404
        return jsonify(item)

    @app.post("/api/settings")
    def settings():
        service.save_settings(request.get_json())
        service.wake.set()
        return jsonify(message="活动通知设置已保存", recipients=service.store.recipients())

    @app.post("/api/sync")
    def sync():
        service.request_sync()
        return jsonify(message="已提交同步，完成后将显示各数据源结果"), 202

    @app.post("/api/retry")
    def retry():
        value = request.get_json()
        if not isinstance(value, dict) or value.get("confirm") is not True:
            raise ValueError("请先核实收件箱并确认重试")
        if not isinstance(value.get("event_id"), str) or value.get("kind") not in ("new", "start", "end"):
            raise ValueError("通知参数无效")
        if not service.store.settings()["email"]:
            raise ValueError("请先启用活动邮件通知")
        service.store.retry(value["event_id"], value["kind"])
        service.wake.set()
        return jsonify(message="通知已重新排队")

    return app
