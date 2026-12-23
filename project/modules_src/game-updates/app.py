import secrets

from flask import jsonify, render_template, request, session
from module_runtime import ModuleError
from plugin_web import plugin_app
from .sources import PLATFORM_GAMES
from .storage import MAX_LEAD_HOURS


def create_app(service):
    app = plugin_app(__name__, service.context.hub, "taskdock_game_updates", images=True)
    app.json.sort_keys = False
    app.extensions["game_updates"] = service

    @app.errorhandler(ValueError)
    @app.errorhandler(ModuleError)
    def invalid(exc):
        return jsonify(error=str(exc)), 400

    def platform():
        value = request.args.get("platform")
        if value is not None and value not in PLATFORM_GAMES:
            raise ValueError("未知游戏平台")
        return value

    @app.get("/")
    def home():
        scope = platform()
        session.setdefault("token", secrets.token_urlsafe(32))
        return render_template("index.html", token=session["token"], platform=scope,
                               max_lead_hours=MAX_LEAD_HOURS)

    @app.get("/api/status")
    def status():
        return jsonify(service.status(platform=platform()))

    @app.post("/api/settings")
    def settings():
        payload = request.get_json()
        if not isinstance(payload, dict):
            raise ValueError("设置格式无效")
        service.change(payload, platform=platform())
        return jsonify(message="游戏通知设置已保存", recipients=service.store.recipients())

    @app.post("/api/sync")
    def sync():
        generation = service.change(platform=platform())
        return jsonify(message="已提交公告检查，完成情况将显示在各游戏旁", generation=generation), 202

    return app
