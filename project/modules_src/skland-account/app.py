import secrets
from flask import jsonify, render_template, request, session
from module_runtime import ModuleError
from plugin_web import plugin_app


def create_app(context, api):
    app = plugin_app(__name__, context.hub, "taskdock_skland_account")

    @app.errorhandler(ValueError)
    @app.errorhandler(ModuleError)
    def invalid(exc):
        return jsonify(error=str(exc)), 400

    @app.get("/")
    def home():
        session.setdefault("token", secrets.token_urlsafe(32))
        return render_template("index.html", token=session["token"])

    @app.get("/api/accounts")
    def accounts():
        return jsonify(accounts=api["accounts"]())

    @app.post("/api/<action>")
    def change(action):
        data = request.get_json()
        if not isinstance(data, dict):
            raise ValueError("请求参数无效")
        if action == "import":
            note = data.get("note")
            api["import_token"](data.get("token"), None if isinstance(note, str) and not note.strip() else note)
        elif action in ("note", "refresh", "remove"):
            if not isinstance(data.get("id"), str) or len(data["id"]) > 40:
                raise ValueError("请选择账号")
            if action == "note":
                api["note"](data["id"], data.get("note"))
            else:
                api[action](data["id"])
        else:
            return jsonify(error="操作不存在"), 404
        return jsonify(message={"import": "账号已保存", "note": "备注已保存",
                                "refresh": "账号与角色已刷新", "remove": "账号已移除"}[action])

    return app
