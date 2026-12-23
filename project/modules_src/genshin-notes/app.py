import secrets
from flask import jsonify, render_template, request, session
from module_runtime import ModuleError
from plugin_web import plugin_app


def create_app(service):
    app = plugin_app(__name__, service.context.hub, "taskdock_notes", max_content_length=8192)
    app.extensions["genshin_notes"] = service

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

    @app.post("/api/<action>")
    def change(action):
        data = request.get_json()
        if not isinstance(data, dict):
            raise ValueError("请求格式无效")
        service.change(action, data)
        return jsonify(message="设置已保存" if action == "settings" else "已提交便笺刷新"), 202 if action == "refresh" else 200

    return app
