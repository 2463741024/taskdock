import secrets
import threading
from urllib.parse import urlsplit

from flask import Flask, jsonify, request, session

from module_runtime import FRAMEWORK_VERSION


class MailTestGate:
    def __init__(self):
        self.lock = threading.Lock()
        self.in_flight = False
        self.cooldown_until = 0.0
        self.reserved = threading.Event()


# Plugin namespaces are unloaded on stop; the test-send limit lasts for the process.
mail_test_gate = MailTestGate()


def same_origin_write(headers, expected):
    site = headers.get("Sec-Fetch-Site")
    if site in ("same-site", "cross-site"):
        return False
    origin = headers.get("Origin")
    if origin is not None:
        return origin == expected or (origin == "null" and site == "same-origin")
    referrer = headers.get("Referer")
    if referrer:
        try:
            url = urlsplit(referrer)
            return f"{url.scheme}://{url.netloc}" == expected
        except ValueError:
            return False
    return True


def plugin_app(import_name, hub, cookie_name, *, images=False, max_content_length=16384):
    app = Flask(import_name)
    app.jinja_env.globals["asset_version"] = FRAMEWORK_VERSION
    app.config.update(SECRET_KEY=secrets.token_bytes(32), MAX_CONTENT_LENGTH=max_content_length,
                      SESSION_COOKIE_NAME=cookie_name, SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Strict",
                      TRUSTED_HOSTS=getattr(hub, "trusted_hosts", ["localhost", "127.0.0.1", "[::1]"]))

    @app.before_request
    def protect():
        if not request.path.startswith("/api/"):
            return None
        if request.method not in ("GET", "HEAD", "OPTIONS") and not same_origin_write(
                request.headers, request.host_url.rstrip("/")):
            return jsonify(error="仅允许从当前页面发起修改"), 403
        token = session.get("token")
        if not token or not secrets.compare_digest(
                token.encode(), request.headers.get("X-Local-Token", "").encode()):
            return jsonify(error="请刷新页面后重试", code="plugin_session_expired"), 403
        if request.method == "POST" and not request.is_json:
            return jsonify(error="请求格式不正确"), 415
        return None

    @app.after_request
    def headers(response):
        csp = ["default-src 'self'", "object-src 'none'", "base-uri 'none'",
               "frame-ancestors 'self'", "form-action 'self'"]
        if images:
            csp.append("img-src 'self' data:")
        response.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                                 "Referrer-Policy": "no-referrer", "X-Frame-Options": "SAMEORIGIN",
                                 "Content-Security-Policy": "; ".join(csp)})
        return response

    return app
