import argparse
import logging
import os
import secrets
import signal
from ipaddress import ip_address
from pathlib import Path

from flask import Flask, Response, abort, jsonify, redirect, render_template, request, session
from flask.sessions import SecureCookieSessionInterface
from werkzeug.wsgi import ClosingIterator
from werkzeug.exceptions import RequestEntityTooLarge

from lan_access import REMEMBER_SECONDS, SETUP_PORT, allowed_domains, enable_lan_access, trusted_hosts
from module_runtime import (Hub, Context, ModuleError, REPOSITORY, MAX_ARCHIVE,
                            normalize_display_meta, version_tuple)
from plugin_web import same_origin_write
from task_timeline import snapshot as timeline_snapshot
from dock_manager import DockManager, FRAMEWORK_VERSION
from framework_releases import FRAMEWORK_RELEASES
from dependency_sources import (REGISTRIES, defaults as dependency_defaults, probe_custom_mirror,
                                registry, validate as validate_dependencies)
import httpx


MAX_UPLOAD_REQUEST = MAX_ARCHIVE + 16 * 1024
WAITRESS_REQUEST_LIMITS = {
    "max_request_body_size": 1024 * 1024,
    "max_request_header_size": 32 * 1024,
}


def waitress_proxy_settings(raw, *, lan_host, allow_setup,
                            local_maintenance, public=False, scheme=""):
    if scheme not in ("", "https"):
        raise ValueError("TASKDOCK_TRUSTED_PROXY_SCHEME must be empty or https")
    if scheme and (not raw or not public):
        raise ValueError(
            "TASKDOCK_TRUSTED_PROXY_SCHEME requires TASKDOCK_TRUSTED_PROXY and TASKDOCK_ALLOWED_HOSTS"
        )
    if not raw:
        if public:
            raise ValueError("Public domains require TASKDOCK_TRUSTED_PROXY")
        return {}
    if not lan_host or allow_setup or local_maintenance:
        raise ValueError("TASKDOCK_TRUSTED_PROXY requires LAN login without local maintenance or browser setup")
    try:
        address = ip_address(raw)
        if address.is_unspecified or address.is_multicast or address.is_link_local or "%" in raw:
            raise ValueError()
    except ValueError:
        raise ValueError("TASKDOCK_TRUSTED_PROXY must be one explicit proxy IP address") from None
    headers = {"x-forwarded-for"}
    if public:
        headers.update({"x-forwarded-proto", "x-forwarded-host"})
    return {"trusted_proxy": str(address), "trusted_proxy_count": 1,
            "trusted_proxy_headers": headers, "clear_untrusted_proxy_headers": True}


def public_proxy_middleware(app, settings, domains, scheme):
    """Fill missing HTTPS scheme for trusted-proxy requests targeting public domains."""
    from waitress.proxy_headers import proxy_headers_middleware

    options = settings.copy()
    clear = options.pop("clear_untrusted_proxy_headers")
    proxy = options["trusted_proxy"]
    domains = frozenset(domains)
    marker = "taskdock.proxy_default_host"

    def public_host(environ):
        host = environ.get("HTTP_HOST", "").lower().removesuffix(":443")
        return host if host in domains else None

    def apply_scheme(environ, start_response):
        original = environ.pop(marker, None)
        if original is not None:
            if public_host(environ) != original:
                return Response(status=400)(environ, start_response)
            environ["wsgi.url_scheme"] = "https"
            environ["SERVER_PORT"] = "443"
            environ["HTTP_HOST"] = original
        return app(environ, start_response)

    translated = proxy_headers_middleware(
        apply_scheme, clear_untrusted=clear, **options)

    def identify_proxy(environ, start_response):
        environ.pop(marker, None)
        if (scheme == "https"
                and environ.get("REMOTE_ADDR") == proxy
                and "HTTP_X_FORWARDED_PROTO" not in environ):
            host = public_host(environ)
            if host is not None:
                environ[marker] = host
        return translated(environ, start_response)

    return identify_proxy


def prepare_proxy_application(app, proxy_settings, domains, scheme=""):
    """Wrap the WSGI app when trusted-proxy default HTTPS is enabled."""
    if scheme == "https":
        return (
            public_proxy_middleware(app, proxy_settings, domains, scheme),
            {"clear_untrusted_proxy_headers": False},
        )
    return app, dict(proxy_settings)


class RequestSessionInterface(SecureCookieSessionInterface):
    def get_cookie_secure(self, app):
        return super().get_cookie_secure(app) or request.is_secure


def create_app(data, catalog, *, transport=None, lan_host="", allow_setup=False,
               background=True, bootstrap=True, local_maintenance=False,
               secure_cookie=False, allowed_hosts=""):
    domains = allowed_domains(allowed_hosts)
    if domains and (not lan_host or allow_setup or local_maintenance or secure_cookie):
        raise ValueError("Public domains require mixed LAN/proxy mode")
    if local_maintenance and (lan_host or allow_setup):
        raise ValueError("Local maintenance cannot be combined with LAN access or setup")
    if secure_cookie and (not lan_host or allow_setup):
        raise ValueError("HTTPS cookie mode requires LAN access without the HTTP setup listener")
    app = Flask(__name__)
    app.session_interface = RequestSessionInterface()
    app.config.update(SECRET_KEY=secrets.token_bytes(32),
                      TRUSTED_HOSTS=trusted_hosts(lan_host) + domains,
                      SESSION_COOKIE_NAME="taskdock_session", SESSION_COOKIE_SAMESITE="Strict",
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SECURE=secure_cookie,
                      PERMANENT_SESSION_LIFETIME=REMEMBER_SECONDS, SESSION_REFRESH_EACH_REQUEST=False,
                      MAX_CONTENT_LENGTH=8192)
    if domains:
        @app.before_request
        def enforce_public_transport():
            host = request.host.lower()
            if request.is_secure:
                if host not in domains:
                    abort(400)
            elif host.partition(":")[0] in domains:
                abort(400)
    hub = Hub(data, catalog, transport=transport)
    hub.trusted_hosts = app.config["TRUSTED_HOSTS"]
    app.extensions["taskdock"] = hub
    manager = DockManager(hub)
    app.extensions["dock_manager"] = manager
    enable_lan_access(app, hub, allow_setup=allow_setup, host_configured=bool(lan_host),
                      local_maintenance=local_maintenance)
    if bootstrap:
        manager.bootstrap()
    manager.compatibility_check()
    if manager.settings()["restore"]:
        hub.start_saved()
    if background:
        manager.start()

    @app.after_request
    def security_headers(response):
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if request.path.startswith("/m/"):
            # Keep each plug-in's own CSP in force alongside the frame boundary.
            response.headers.add("Content-Security-Policy", "frame-ancestors 'self'")
            if response.headers.get("X-Frame-Options", "").upper() != "DENY":
                response.headers["X-Frame-Options"] = "SAMEORIGIN"
        else:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; frame-ancestors 'none'; form-action 'self'; "
                "object-src 'none'; base-uri 'none'"
            )
            response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.before_request
    def protect_browser_writes():
        if request.method in ("GET", "HEAD", "OPTIONS") or request.routing_exception is not None:
            return None
        if not same_origin_write(request.headers, request.host_url.rstrip("/")):
            return jsonify(error="请从当前 TaskDock 页面提交操作"), 403
        return None

    @app.errorhandler(ModuleError)
    def module_error(exc):
        return jsonify(error=str(exc)), 400

    @app.get("/")
    @app.get("/plugins")
    def home():
        if "token" not in session:
            session["token"] = secrets.token_urlsafe(32)
        if session.get("lan_owner") and "access_csrf" not in session:
            session["access_csrf"] = secrets.token_urlsafe(32)
        try:
            initial_theme = manager.settings().get("theme")
        except (ValueError, TypeError):
            initial_theme = "system"
        return render_template("index.html", token=session["token"], repository=REPOSITORY,
                               framework_version=FRAMEWORK_VERSION, max_archive=MAX_ARCHIVE,
                               initial_theme=initial_theme,
                               degraded=bool(hub.errors or hub.catalog_errors))

    @app.get("/health")
    def health():
        with hub.lock:
            return jsonify(ok=True, degraded=bool(hub.errors or hub.catalog_errors))

    @app.before_request
    def protect_api():
        if request.path.startswith("/api/"):
            sent = request.headers.get("X-TaskDock-Token", "").encode()
            expected = session.get("token", "").encode()
            if not expected or not secrets.compare_digest(sent, expected):
                return jsonify(error="请刷新控制台再试"), 403
            if request.path == "/api/packages/upload":
                request.max_content_length = MAX_UPLOAD_REQUEST

    @app.errorhandler(RequestEntityTooLarge)
    def upload_too_large(exc):
        message = f"插件 ZIP 最大 {MAX_ARCHIVE} 字节" if request.path == "/api/packages/upload" else "请求超过大小限制"
        return jsonify(error=message), 413

    @app.post("/api/packages/upload")
    def upload_package():
        files = request.files.getlist("file")
        if len(files) != 1 or len(request.files) != 1:
            raise ModuleError("请选择一个插件 ZIP 包")
        upload = files[0]
        if not upload.filename or not upload.filename.lower().endswith(".zip"):
            raise ModuleError("仅支持 ZIP 格式的插件包")
        raw = upload.stream.read(MAX_ARCHIVE + 1)
        if len(raw) > MAX_ARCHIVE:
            raise RequestEntityTooLarge()
        package = hub.import_package(raw)
        installed = hub.installed().get(package["id"], {}).get("version")
        relation = "install"
        if installed is not None:
            current, target = version_tuple(installed), version_tuple(package["version"])
            relation = "upgrade" if target > current else "downgrade" if target < current else "reinstall"
        return jsonify(package=package, installed_version=installed, relation=relation), 201

    @app.get("/api/scheduler-health")
    def scheduler_health():
        response = jsonify(hub.scheduler_health())
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/api/modules")
    def modules():
        catalog = hub.catalog()
        last_runs = hub.last_runs()
        installed = hub.installed()
        with hub.lock:
            descriptions = {(item["id"], item["sha256"]): item["description"]
                            for item in reversed(catalog) if "description" in item}
            entries = []
            for name, meta in installed.items():
                entry = {
                    **meta,
                    "id": name,
                    "active": name in hub.active,
                    "description": descriptions.get((name, meta["sha256"]), meta.get("description")),
                    "stopping": name in hub.stopping,
                    "view": bool(name in hub.active and name not in hub.stopping
                                 and hub.active[name].wsgi is not None),
                    "error": hub.errors.get(name),
                    "last_run": last_runs.get(name),
                }
                entry.pop("icon", None)
                entry.pop("nav_rank", None)
                entry.update(normalize_display_meta(meta))
                entries.append(entry)
            snapshot = dict(installed=entries, catalog=catalog, catalog_errors=dict(hub.catalog_errors),
                            degraded=bool(hub.errors or hub.catalog_errors))
        snapshot.update(source_status=manager.source_status(), origins=manager.origins(),
                        updates=manager.updates(catalog=catalog), pending=manager.pending())
        for entry in entries:
            entry["environment_ready"] = hub.environments.ready_for_status(entry)
        response = jsonify(snapshot)
        response.add_etag()
        return response.make_conditional(request)

    @app.route("/api/settings", methods=["GET", "POST"])
    def settings():
        return jsonify(manager.save_settings(request.get_json(silent=True))
                       if request.method == "POST" else manager.settings())

    @app.route("/api/dependencies", methods=["GET", "POST"])
    def dependencies():
        warning = None
        if request.method == "POST":
            value = manager.save_dependencies(request.get_json(silent=True))
        else:
            try:
                value = manager.dependency_settings()
            except ModuleError as exc:
                value, warning = dependency_defaults(), str(exc)
        return jsonify(settings=value, warning=warning, registries={kind: [{"id": key, "name": name, "url": url}
                       for key, (name, url) in options.items()] for kind, options in REGISTRIES.items()})

    @app.post("/api/dependencies/check")
    def check_dependency_source():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or not isinstance(payload.get("kind"), str) or payload["kind"] not in REGISTRIES:
            raise ModuleError("请选择依赖类型")
        kind = payload["kind"]
        try:
            spec = validate_dependencies({**dependency_defaults(), kind: payload.get("settings")})[kind]
            url = registry(kind, spec).rstrip("/") + ("/pip/" if kind == "python" else "/is-number")
            if spec["source"] == "custom":
                status = probe_custom_mirror(str(httpx.URL(url)), transport=transport)
            else:
                with httpx.Client(timeout=8, trust_env=False, transport=transport) as client:
                    with client.stream("GET", url) as reply:
                        status = reply.status_code
            if status != 200:
                raise ModuleError(f"镜像源检查失败（HTTP {status}）")
        except (httpx.HTTPError, httpx.InvalidURL, OSError):
            raise ModuleError("镜像源连接失败，请检查地址、证书或网络后重试") from None
        except ValueError as exc:
            raise ModuleError(str(exc)) from None
        return jsonify(message="镜像源连接检查完成，可访问包索引")

    @app.route("/api/installations", methods=["GET", "POST"])
    def installations():
        if request.method == "POST":
            data = request.get_json(silent=True)
            if not isinstance(data, dict) or data.get("action") != "cancel" or not isinstance(data.get("id"), str):
                raise ModuleError("安装任务操作无效")
            hub.installations.cancel(data["id"])
        return jsonify(job=hub.installations.snapshot(), environments=hub.environments.snapshot())

    @app.route("/api/sources", methods=["GET", "POST", "DELETE"])
    def sources():
        if request.method == "GET":
            return jsonify(sources=manager.sources())
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise ModuleError("请求格式无效")
        if request.method == "DELETE":
            ident = payload.get("id")
            if not isinstance(ident, str):
                raise ModuleError("未指定来源")
            manager.remove_source(ident)
            return jsonify(ok=True)
        return jsonify(manager.save_source(payload))

    @app.post("/api/plan")
    def plan():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or not isinstance(payload.get("id"), str):
            raise ModuleError("未指定模块")
        with hub.operations:
            return jsonify(plan=manager.plan(payload["id"], payload.get("action")))

    @app.get("/api/about")
    def about():
        status = manager.source_status()
        return jsonify(version=FRAMEWORK_VERSION, api=1, repository=REPOSITORY,
                       releases=FRAMEWORK_RELEASES,
                       events=manager.events(), last_check=status["last_check"], source_status=status)

    @app.get("/api/timeline")
    def timeline():
        return jsonify(timeline_snapshot(Context(hub.root, Path(__file__).parent, hub, ())))

    def stop_confirmation(data):
        stop = data.get("stop_update", False)
        if type(stop) is not bool or (not stop and "confirmation" in data):
            raise ModuleError("停机更新参数无效")
        if stop:
            if not all(isinstance(data.get(k), str) and data[k] for k in
                       ("id", "source", "version", "sha256", "confirmation")):
                raise ModuleError("停机更新确认信息不完整")
            return data["confirmation"]

    @app.post("/api/updates")
    def updates():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise ModuleError("请求格式无效")
        if payload.get("action") == "check":
            manager.refresh()
            return jsonify(updates=manager.updates(), errors=hub.catalog_errors)
        if payload.get("action") == "origin":
            manager.select_origin(payload.get("id"), payload.get("source"))
            return jsonify(ok=True)
        if payload.get("action") == "cancel":
            manager.cancel_pending(payload.get("id"))
            return jsonify(ok=True)
        candidate = manager.resolve_candidate(payload)
        candidate["manual"] = True
        return jsonify(manager.update(candidate, confirmation=stop_confirmation(payload)))

    @app.post("/api/modules")
    def edit_modules():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ModuleError("请求格式无效")
        action = data.get("action")
        confirmation = stop_confirmation(data)
        if confirmation and action != "install":
            raise ModuleError("停机确认仅适用于已安装插件的更新")
        if action == "refresh":
            hub.refresh_remote()
        elif action == "refresh-local":
            hub.refresh_local()
            with hub.lock:
                if "local" in hub.catalog_errors:
                    raise ModuleError(hub.catalog_errors["local"])
        elif action == "token":
            if not isinstance(data.get("token"), str):
                raise ModuleError("凭据格式无效")
            hub.save_token(data["token"].strip())
        elif action in ("install", "prepare", "start", "stop", "remove"):
            if not isinstance(data.get("id"), str):
                raise ModuleError("未指定模块")
            if action in ("install", "prepare") and data.get("background") is True:
                if action == "install":
                    candidate = manager.resolve_candidate(data)
                    candidate["manual"] = True
                else:
                    candidate = hub.installed().get(data["id"])
                    if candidate is None:
                        raise ModuleError("模块尚未安装")

                def perform():
                    hub.installations.check_cancelled()
                    if action == "prepare":
                        origin = manager.origins().get(data["id"])
                        hub.repair_package(candidate, origin or ("github" if manager.github_enabled() else "local"))
                        return {"ok": True}
                    if confirmation or data["id"] in hub.installed():
                        return manager.update(candidate, confirmation=confirmation)
                    hub.install(candidate["source"], candidate["id"], candidate["version"], candidate["sha256"],
                                first_install=True)
                    return {"ok": True}
                retry = {key: candidate[key] for key in ("source", "version", "sha256") if key in candidate}
                retry.update(id=data["id"], action=action, background=True)
                try:
                    ident = hub.installations.submit(data["id"], candidate["version"], perform, retry)
                except ValueError as exc:
                    raise ModuleError(str(exc)) from exc
                return jsonify(job=ident), 202
            if action == "prepare":
                raise ModuleError("环境修复需通过后台任务执行")
            if action == "install":
                if not all(isinstance(data.get(key), str) for key in ("source", "version")):
                    raise ModuleError("未指定模块版本")
                digest = data.get("sha256")
                if digest is not None and not isinstance(digest, str):
                    raise ModuleError("模块校验值无效")
                if confirmation or data["id"] in hub.installed():
                    candidate = manager.resolve_candidate(data)
                    candidate["manual"] = True
                    return jsonify(manager.update(candidate, confirmation=confirmation))
                hub.install(data["source"], data["id"], data["version"], digest, first_install=True)
            elif action in ("start", "stop"):
                expected = data.get("plan")
                if expected is None:
                    expected = manager.plan(data["id"], action)
                    if len(expected) > 1:
                        raise ModuleError("此操作涉及依赖模块，请先确认启停计划")
                manager.change_group(data["id"], action, expected)
            else:
                hub.change(data["id"], action)
                manager.cancel_pending(data["id"])
        else:
            raise ModuleError("操作无效")
        return jsonify(ok=True)

    module_methods = ["GET", "POST", "DELETE", "PUT", "PATCH", "OPTIONS"]

    @app.route("/m/<name>/", defaults={"path": ""}, methods=module_methods)
    @app.route("/m/<name>/<path:path>", methods=module_methods)
    def module_view(name, path):
        wsgi = hub.acquire_view(name)
        if wsgi is None:
            mode = request.headers.get("Sec-Fetch-Mode")
            page = mode == "navigate" or (mode is None and (
                request.accept_mimetypes.best == "text/html" or
                ("Accept" not in request.headers and path in ("", "verify"))))
            if request.method == "GET" and page and path != "api" and not path.startswith("api/"):
                return redirect("/")
            return jsonify(error="插件暂不可用，请检查插件运行状态", code="plugin_unavailable"), 503
        if request.method == "OPTIONS":
            # Keep Flask's preflight response for available plugins.
            hub.release_view(name)
            return app.make_default_options_response()
        environ = request.environ.copy()
        environ["SCRIPT_NAME"] += "/m/" + name
        environ["PATH_INFO"] = "/" + path
        released = False

        def release():
            nonlocal released
            if not released:
                released = True
                hub.release_view(name)

        def dispatch(environ, start_response):
            body = wsgi(environ, start_response)

            def close_body():
                if not released:
                    try:
                        close = getattr(body, "close", None)
                        if close:
                            close()
                    finally:
                        release()

            def stream():
                try:
                    yield from body
                finally:
                    close_body()

            return ClosingIterator(stream(), close_body)

        try:
            return Response.from_app(dispatch, environ)
        except BaseException:
            release()
            raise

    return app


if __name__ == "__main__":
    from threading import Thread
    from waitress import create_server, serve

    parser = argparse.ArgumentParser()
    parser.add_argument("--setup", action="store_true", help="temporarily enable the loopback setup listener")
    parser.add_argument("--local-maintenance", action="store_true",
                        help="allow passwordless maintenance on a direct loopback listener only")
    parser.add_argument("--mcp-port", type=int,
                        help="enable the read-only MCP endpoint on this loopback port")
    args = parser.parse_args()
    lan_host = os.environ.get("TASKDOCK_LAN_HOST", "")
    https = os.environ.get("TASKDOCK_HTTPS", "0")
    if https not in ("0", "1"):
        parser.error("TASKDOCK_HTTPS must be 0 or 1")
    if https == "1" and (not lan_host or args.setup):
        parser.error("TASKDOCK_HTTPS=1 requires TASKDOCK_LAN_HOST and terminal password setup")
    if args.setup and not lan_host:
        parser.error("--setup requires TASKDOCK_LAN_HOST")
    if args.local_maintenance and lan_host:
        parser.error("--local-maintenance cannot be combined with TASKDOCK_LAN_HOST")
    if args.mcp_port is not None and not 1024 <= args.mcp_port <= 65535:
        parser.error("--mcp-port must be between 1024 and 65535")
    if args.mcp_port in (8080, SETUP_PORT):
        parser.error("--mcp-port must differ from the management and setup ports")
    allowed = os.environ.get("TASKDOCK_ALLOWED_HOSTS", "")
    scheme = os.environ.get("TASKDOCK_TRUSTED_PROXY_SCHEME", "")
    try:
        domains = allowed_domains(allowed)
        public = bool(domains)
        if public and https == "1":
            raise ValueError("Public proxy mode requires TASKDOCK_HTTPS=0")
        proxy_settings = waitress_proxy_settings(os.environ.get("TASKDOCK_TRUSTED_PROXY", ""),
                                               lan_host=lan_host, allow_setup=args.setup,
                                               local_maintenance=args.local_maintenance,
                                               public=public, scheme=scheme)
    except ValueError as exc:
        parser.error(str(exc))
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    app = create_app(Path("/data"), Path("/catalog"), lan_host=lan_host, allow_setup=args.setup,
                     local_maintenance=args.local_maintenance, secure_cookie=https == "1",
                     allowed_hosts=allowed)
    def shutdown(_signal, _frame):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, shutdown)
    mcp_server = None
    mcp_thread = None
    try:
        if args.mcp_port is not None:
            from status_mcp import MAX_BODY, create_mcp_app

            try:
                mcp_app = create_mcp_app(app.extensions["taskdock"], os.environ.get("TASKDOCK_MCP_TOKEN", ""))
            except ValueError as exc:
                parser.error(str(exc))
            mcp_server = create_server(mcp_app, host="127.0.0.1", port=args.mcp_port, threads=2,
                                       channel_timeout=15, max_request_body_size=MAX_BODY,
                                       max_request_header_size=8192)
            mcp_thread = Thread(target=mcp_server.run, name="taskdock-mcp", daemon=True)
            mcp_thread.start()
        listeners = f"0.0.0.0:8080 127.0.0.1:{SETUP_PORT}" if args.setup else "0.0.0.0:8080"
        if args.local_maintenance:
            listeners = "127.0.0.1:8080"
        application, server_proxy_settings = prepare_proxy_application(
            app, proxy_settings, domains, scheme)
        serve(application, listen=listeners, threads=8, url_scheme="https" if https == "1" else "http",
              **WAITRESS_REQUEST_LIMITS, **server_proxy_settings)
    finally:
        if mcp_server is not None:
            mcp_server.task_dispatcher.shutdown()
            mcp_server.close()
        if mcp_thread is not None:
            mcp_thread.join(timeout=1)
        app.extensions["dock_manager"].close()
        app.extensions["taskdock"].close()
