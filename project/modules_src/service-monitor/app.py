import secrets

from flask import jsonify, render_template, request, session
from module_runtime import ModuleError
from plugin_web import plugin_app


def create_app(service):
    app = plugin_app(__name__, service.context.hub, "taskdock_service_monitor")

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
        if action not in ("save", "remove", "check"):
            return jsonify(error="Unknown operation"), 404
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ValueError("Invalid request")
        service.change(action, data)
        return jsonify(ok=True), 202 if action == "check" else 200

    return app
