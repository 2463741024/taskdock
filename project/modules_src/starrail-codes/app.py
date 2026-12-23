import secrets

from flask import (
    jsonify,
    render_template,
    request,
    session,
)
from werkzeug.exceptions import BadRequest, HTTPException

from module_runtime import ModuleError
from plugin_web import plugin_app


def create_app(service):
    app = plugin_app(
        __name__,
        service.context.hub,
        "taskdock_starrail_codes_session",
    )

    app.extensions["starrail_codes"] = service

    @app.errorhandler(ModuleError)
    def module_error(exc):
        return jsonify(error=str(exc)), 409

    @app.errorhandler(ValueError)
    def invalid(exc):
        return jsonify(error=str(exc)), 400

    @app.errorhandler(BadRequest)
    def bad_request(exc):
        return jsonify(error="JSON 请求格式错误"), 400

    @app.errorhandler(HTTPException)
    def http_error(exc):
        if request.path.startswith("/api/"):
            return jsonify(error=exc.description or "请求错误"), exc.code
        return exc

    @app.get("/")
    def home():
        session.setdefault("token", secrets.token_urlsafe(32))
        return render_template("index.html", token=session["token"])

    @app.get("/api/status")
    def status():
        return jsonify(service.status())

    @app.post("/api/check")
    def check():
        payload = request.get_json()

        if not isinstance(payload, dict) or payload:
            raise ValueError("手动检查请求应为空 JSON 对象")

        result = service.check_now()
        warning = result.get("warning", "")

        messages = {
            "sent": "检查完成，已合并发送一封邮件",
            "empty": "检查完成，没有待通知的有效兑换码",
            "retry": "检查完成，邮件未投递，已保留待重试",
            "failed": "检查完成，邮件发送失败，不会自动重试",
            "disabled": "检查完成，邮件服务尚未启用",
            "email_off": "检查完成，邮件通知已关闭",
        }
        message = messages.get(
            result["delivery"],
            "检查完成",
        )

        if warning:
            message = f"{message}；{warning}"

        return jsonify(
            message=message,
            warning=warning,
            result=result,
        )

    @app.post("/api/claim")
    def claim():
        result = service.set_claimed(request.get_json())

        return jsonify(
            message=(
                "已标记为领取"
                if result["claimed"]
                else "已取消领取标记"
            ),
            **result,
        )

    @app.post("/api/settings")
    def settings():
        config = service.save_settings(request.get_json())

        return jsonify(
            message="星铁兑换码设置已保存",
            settings=config,
        )

    return app
