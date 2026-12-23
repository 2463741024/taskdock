import secrets
from flask import jsonify, render_template, request, session
from module_runtime import ModuleError
from plugin_web import plugin_app


def create_app(service):
    app = plugin_app(__name__, service.context.hub, "taskdock_skland_sign", images=True)
    app.extensions["skland_sign"] = service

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

    @app.post("/api/settings")
    def settings():
        service.save_settings(request.get_json())
        return jsonify(message="签到设置已保存")

    @app.post("/api/run")
    def run():
        value = request.get_json()
        if not isinstance(value, dict) or type(value.get("retry", False)) is not bool:
            raise ValueError("请求参数无效")
        service.request_run(value.get("retry", False))
        return jsonify(message="已提交签到任务"), 202

    return app
