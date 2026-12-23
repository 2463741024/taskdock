import secrets
from flask import jsonify, render_template, request, session
from module_runtime import ModuleError
from plugin_web import plugin_app


def create_app(service):
    app = plugin_app(__name__, service.context.hub, "taskdock_webpage_monitor", images=True)
    app.extensions["webpage_monitor"] = service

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
            raise ValueError("请求参数无效")
        ident = data.get("id")
        if ident is not None and (not isinstance(ident, str) or len(ident) != 32):
            raise ValueError("请选择监控")
        if action in ("check", "remove") and ident is None:
            raise ValueError("请选择监控")
        if action == "save":
            service.change("save", data.get("config"), ident)
        elif action == "remove":
            service.change("remove", None, ident)
        elif action == "check":
            service.request_check(ident)
        else:
            return jsonify(error="操作不存在"), 404
        return jsonify(message={"save": "监控已保存", "remove": "监控已删除",
                                "check": "检查已提交，完成后将显示结果"}[action]), 202 if action == "check" else 200

    return app
