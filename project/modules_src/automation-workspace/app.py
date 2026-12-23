import base64
import io
import logging
import math
import re
import secrets
import signal
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import qrcode
from flask import Flask, jsonify, render_template, request, session

from .tasks import DEFAULTS, Store, Tasks
from module_runtime import FRAMEWORK_VERSION, ModuleError, version_tuple
from plugin_web import mail_test_gate, same_origin_write


FEATURE_MINIMUMS = {
    "miyoushe-account": "1.1.3",
    "miyoushe-sign": "1.3.6",
    "genshin-redeem": "1.1.8",
    "ai-checkin": "1.4.7",
    "mail-delivery": "1.3.12",
}


def create_app(directory, hub, *, transport=None):
    app = Flask(__name__)
    app.jinja_env.globals["asset_version"] = FRAMEWORK_VERSION
    app.config.update(
        SECRET_KEY=secrets.token_bytes(32),
        TRUSTED_HOSTS=getattr(hub, "trusted_hosts", ["localhost", "127.0.0.1", "[::1]"]),
        MAX_CONTENT_LENGTH=32768, SESSION_COOKIE_SAMESITE="Strict",
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_NAME="taskdock_workspace_session",
    )
    find_addon = getattr(hub, "running_addon", hub.active.get)
    def lookup(name):
        active = find_addon(name)
        if active and name in FEATURE_MINIMUMS:
            meta = hub.installed().get(name, {})
            minimum = FEATURE_MINIMUMS[name]
            if version_tuple(meta.get("version", "0.0.0")) < version_tuple(minimum):
                return None, minimum
        return (active.exports if active else None), None

    def available(name):
        return lookup(name)[0]

    def feature(name):
        active, minimum = lookup(name)
        if active is None:
            if minimum is not None:
                raise ModuleError(f"{name} 版本过低，请升级至 {minimum} 或更高版本")
            raise ModuleError("请先在插件管理中启动 " + name)
        return active

    store = Store(directory, available, hub.installed)

    @contextmanager
    def connect():
        with feature("miyoushe-account")["connect"](transport=transport) as client:
            yield client

    tasks = Tasks(store, connect, available)
    app.extensions["workspace"] = (store, tasks)
    flows = {}
    login_lock = threading.Lock()
    last_sms = float("-inf")

    @app.before_request
    def authorize():
        if not request.path.startswith("/api/"):
            return None
        if request.method not in ("GET", "HEAD", "OPTIONS") and not same_origin_write(
                request.headers, request.host_url.rstrip("/")):
            return jsonify(error="仅允许从当前页面发起修改"), 403
        token = session.get("token", "")
        supplied = request.headers.get("X-Local-Token", "")
        if not token or not secrets.compare_digest(token.encode(), supplied.encode()):
            return jsonify(error="请刷新本地页面，再试一次", code="plugin_session_expired"), 403
        if request.method == "POST" and not request.is_json:
            return jsonify(error="请求格式不正确"), 415
        return None

    @app.after_request
    def headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.path == "/verify":
            response.headers["Content-Security-Policy"] = "frame-ancestors 'self'; sandbox allow-scripts"
        else:
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; img-src 'self' data:; object-src 'none'; "
                "base-uri 'none'; frame-ancestors 'self'; form-action 'self'"
            )
        return response

    @app.errorhandler(ModuleError)
    @app.errorhandler(ValueError)
    def request_error(exc):
        return jsonify(error=str(exc)), 400

    @app.get("/")
    def home():
        if "token" not in session:
            session["token"] = secrets.token_urlsafe(32)
        return render_template("index.html", token=session["token"])

    @app.get("/verify")
    def verify():
        return render_template("verify.html")

    @app.get("/health")
    def health():
        return jsonify(ok=True)

    @app.get("/api/status")
    def status():
        config = store.settings()
        now = datetime.now(ZoneInfo("UTC"))
        today = now.astimezone(ZoneInfo(config.get("sign_timezone", config["timezone"]))).date()
        sign = available("miyoushe-sign")
        account_api = available("miyoushe-account")
        redemption = available("genshin-redeem") or {}
        scan_due = tasks.next_daily_scan(now) if config["auto_redeem"] else None
        sign_due = tasks.sign_due(today) if config["auto_sign"] else None
        games = account_api["api"].GAMES if account_api else {}
        game_order = {game: index for index, game in enumerate(games)}

        def account_roles(account):
            roles = sorted(
                (role for role in account.get("roles", []) if role[0] in games),
                key=lambda role: game_order[role[0]],
            )
            return [{"game": games[biz].name, "region": region, "tail": role_uid[-4:]}
                    for biz, region, role_uid in roles]

        return jsonify(
            accounts=[{"uid": account["uid"], "source": account["source"], "note": account["note"],
                       "roles": account_roles(account)}
                      for account in store.accounts()],
            settings={key: config[key] for key in DEFAULTS},
            sign_timezone=config.get("sign_timezone", config["timezone"]),
            scan_timezone=config.get("scan_timezone", config["timezone"]),
            activity=store.recent(), busy=tasks.lock.locked(),
            sign_scheduled_at=sign_due.strftime("%H:%M:%S") if sign_due else None,
            sign_retry_at=tasks.retry_due(today.isoformat()) if config["auto_sign"] else None,
            scan_scheduled_at=scan_due.isoformat() if scan_due is not None else None,
            saved_codes=store.saved_codes(),
            can_retry_uncertain=bool(redemption),
            features={name: available(name) is not None for name in
                      ("miyoushe-account", "miyoushe-sign", "genshin-redeem", "ai-checkin", "mail-delivery")},
            report=store.report(today.isoformat()),
            report_items=sign["report_items"](today.isoformat())
                         if sign and "report_items" in sign else None,
            statistics=store.statistics((today - timedelta(days=6)).isoformat()),
        )

    @app.get("/api/mail")
    def mail_status():
        value = store.mail()
        supported = available("mail-delivery") is not None
        return jsonify({key: item for key, item in value.items() if key != "password"}
                       | {"has_password": bool(value.get("password")),
                          "daily_format_supported": supported,
                          "delivery_policy_supported": supported,
                          "redeem_enabled": value.get("redeem_enabled", True)})

    @app.post("/api/mail")
    def mail_save():
        mail = feature("mail-delivery")
        store.save_mail(mail["settings"](json_body(), store.mail()))
        return jsonify(message="邮件设置已保存")

    @app.post("/api/mail/test")
    def mail_test():
        busy = "测试邮件正在发送或工作台正在维护，请稍后再试"
        if not mail_test_gate.lock.acquire(blocking=False):
            return jsonify(error=busy), 409
        try:
            if (mail_test_gate.in_flight or mail_test_gate.reserved.is_set()
                    or tasks.stopping.is_set() or tasks.maintenance.is_set()):
                return jsonify(error=busy), 409
            remaining = math.ceil(mail_test_gate.cooldown_until - time.monotonic())
            if remaining > 0:
                return (jsonify(error=f"请在 {remaining} 秒后再发送测试邮件", retry_after=remaining),
                        429, {"Retry-After": str(remaining)})
            mail_test_gate.in_flight = True
        finally:
            mail_test_gate.lock.release()

        attempted = False
        try:
            mail = feature("mail-delivery")
            try:
                attempted = True
                config = store.mail()
                if tasks.stopping.is_set() or tasks.maintenance.is_set():
                    attempted = False
                    return jsonify(error="工作台正在停止或维护，请稍后再试"), 409
                mail["send"](config, "[签到助手] SMTP 测试", "邮件发送配置验证成功。")
            except Exception as exc:
                return mail_test_failure(exc)
            return jsonify(message="测试邮件已发送")
        finally:
            with mail_test_gate.lock:
                if attempted:
                    mail_test_gate.cooldown_until = time.monotonic() + 30
                mail_test_gate.in_flight = False

    def mail_test_failure(exc):
        # Older providers may include SMTP text or addresses in the exception.
        code = getattr(exc, "code", None)
        accepted, total = getattr(exc, "accepted", None), getattr(exc, "total", None)
        if type(accepted) is int and type(total) is int and 0 < accepted < total <= 20:
            message = f"邮件部分投递：SMTP 已接收 {accepted}/{total} 个收件地址，不会自动重发"
        elif getattr(exc, "uncertain", False) is True:
            message = "邮件投递结果待核实，请检查收件箱"
        else:
            message = "SMTP 认证失败" if getattr(exc, "auth", False) is True else "测试邮件发送失败"
            if type(code) is int and 400 <= code < 600:
                message += f"（{code}）"
        return jsonify(error=message), 400

    @app.get("/api/credit")
    def credit_status():
        return jsonify(feature("ai-checkin")["call"]("status"))

    @app.post("/api/credit/<command>")
    def credit_action(command):
        args = json_body()
        if command in {"import", "authStart"}:
            params = {key: field(args, key, 20) for key in ("provider", "variant")}
            if command == "import":
                fields = args.get("fields")
                allowed = {"uid", "name", "token", "refreshToken", "domain", "enterpriseId", "deviceId",
                           "oauthToken", "deviceMid", "version", "accessKey", "secretKey", "securityToken"}
                if not isinstance(fields, dict) or fields.keys() - allowed:
                    raise ValueError("AI 平台凭据字段无效")
                params["fields"] = {key: field(fields, key, 12000) for key in fields}
            result = feature("ai-checkin")["call"](command, params)
            if command == "authStart":
                session["credit_flow"] = result["flowId"]
                return jsonify(url=result["url"], qr=qr_image(result["url"]))
            return jsonify(result)
        if command == "authPoll":
            flow_id = session.get("credit_flow")
            if not flow_id:
                raise ValueError("请先开始 AI 平台授权")
            result = feature("ai-checkin")["call"](command, {"flowId": flow_id})
            if result["status"] != "pending":
                session.pop("credit_flow", None)
            return jsonify(result)
        if command == "settings":
            sign_at = field(args, "checkinTime", 5)
            if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", sign_at):
                raise ValueError("请选择有效的 AI 签到时间")
            jitter, refresh, catchup = (args.get(key) for key in ("jitterMinutes", "refreshMinutes", "catchup"))
            if (type(jitter) is not int or not 0 <= jitter <= 120
                    or type(refresh) is not int or not 5 <= refresh <= 1440 or type(catchup) is not bool):
                raise ValueError("请检查 AI 签到抖动和额度刷新间隔")
            return jsonify(feature("ai-checkin")["call"](command, {"checkinTime": sign_at, "jitterMinutes": jitter,
                                                 "refreshMinutes": refresh, "catchup": catchup}))
        if command not in {"quota", "check", "auto", "resume", "remove"}:
            return jsonify(error="操作不存在"), 404
        ident = args.get("id")
        if type(ident) is not int or not 1 <= ident <= 2**31 - 1:
            raise ValueError("请先选择 AI 账号")
        params = {"id": ident}
        if command == "auto":
            if type(args.get("enabled")) is not bool:
                raise ValueError("请选择自动签到状态")
            params["enabled"] = args["enabled"]
        try:
            result = feature("ai-checkin")["call"](command, params)
        except ModuleError as exc:
            if command in {"check", "quota"}:
                store.note(f"AI 账号 #{ident} · {exc}")
            raise
        if command == "check":
            store.note(f"AI 账号 #{ident} · {result['message']}")
        if command == "remove" and result is None:
            return jsonify(ok=True, message="AI 账号已移除")
        return jsonify(result)

    @app.post("/api/settings")
    def settings():
        value = json_body()
        previous = {key: value for key, value in store.settings().items() if key in DEFAULTS}
        if not value or not value.keys() <= DEFAULTS.keys():
            raise ValueError("设置项目无效")
        value = previous | value
        if value.keys() != DEFAULTS.keys():
            raise ValueError("设置项目不完整")
        if (not isinstance(value["sign_at"], str)
                or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value["sign_at"])):
            raise ValueError("请选择 00:00 至 23:59 的签到时间")
        if type(value["scan_minutes"]) is not int or not 5 <= value["scan_minutes"] <= 1440:
            raise ValueError("兑换码检查间隔请设为 5 至 1440 分钟")
        if not isinstance(value["scan_at"], str) or not re.fullmatch(
                r"(?:(?:[01][0-9]|2[0-3]):[0-5][0-9])?", value["scan_at"]):
            raise ValueError("请选择 00:00 至 23:59 的兑换码检查时间")
        if type(value["sign_jitter_minutes"]) is not int or not 0 <= value["sign_jitter_minutes"] <= 120:
            raise ValueError("签到时间抖动请设为 0 至 120 分钟")
        if not all(type(value[key]) is bool for key in ("auto_sign", "auto_redeem", "github_codes")):
            raise ValueError("自动任务开关无效")
        try:
            ZoneInfo(field(value, "timezone", 100))
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("请输入有效的 IANA 时区，例如 Asia/Taipei") from None
        store.save_settings(value)
        return jsonify(message="设置已保存")

    @app.post("/api/tasks")
    def run_task():
        option = field(json_body(), "job", 10)
        jobs = {"sign": lambda: tasks.check(tasks.current_day(), force=True), "scan": tasks.scan,
                "history": tasks.history}
        if option not in jobs:
            raise ValueError("任务类型无效")
        if option == "sign":
            feature("miyoushe-sign")
            feature("miyoushe-account")
        else:
            feature("genshin-redeem")
        return launch(jobs[option], require_account=option == "sign")

    @app.post("/api/redeem")
    def redeem():
        feature("genshin-redeem")
        account_api = feature("miyoushe-account")["api"]
        args = json_body()
        retry_uncertain = args.get("retry_uncertain", False)
        if type(retry_uncertain) is not bool:
            raise ValueError("待核实兑换码的重试确认无效")
        uid = field(args, "uid", 24)
        biz = args.get("biz", "hk4e_cn")
        if biz != "hk4e_cn":
            raise ValueError("原神兑换码插件仅支持原神国服")
        codes = {}
        for code in re.split(r"[\s,，]+", field(args, "codes", 1024)):
            if not account_api.valid_code(biz, code):
                raise ValueError("兑换码格式不正确。原神支持中文码，可用逗号、空格或换行分隔")
            codes.setdefault(code.upper(), code)
        if not 1 <= len(codes) <= 20:
            raise ValueError("请填写 1 至 20 个兑换码")

        def job():
            account = next((item for item in store.accounts() if item["uid"] == uid), None)
            if account:
                # Only an explicit manual confirmation can select the alternate export.
                options = {"retry_uncertain": True} if retry_uncertain else {}
                tasks.redeem([account], {biz: list(codes.values())}, **options)
            else:
                store.note("原神兑换未执行，所选账号不可用")

        return launch(job)

    def launch(job, *, require_account=True):
        if require_account and not store.accounts():
            return jsonify(error="请先添加账号"), 400
        if not tasks.launch(job):
            return jsonify(error="已有任务正在运行，请稍后再试"), 409
        return jsonify(message="任务已开始，请查看运行记录"), 202

    @app.post("/api/account/note")
    def account_note():
        args = json_body()
        uid = field(args, "uid", 24)
        if not store.save_account_note(uid, args.get("note")):
            return jsonify(error="账号不存在"), 404
        return jsonify(message="账号备注已保存")

    @app.post("/api/account/remove")
    def remove():
        uid = field(json_body(), "uid", 24)
        if not tasks.lock.acquire(blocking=False):
            return jsonify(error="任务运行期间请稍后再移除账号"), 409
        try:
            if not store.remove_account(uid):
                return jsonify(error="账号不存在"), 404
        finally:
            tasks.lock.release()
        return jsonify(message="本地账号已移除")

    def begin(kind, duration):
        now = time.monotonic()
        for key in [key for key, flow in flows.items() if flow["until"] <= now]:
            del flows[key]
        token = session["token"]
        if token not in flows and len(flows) >= 24:
            raise ValueError("登录请求过多，请稍后再试")
        flow = {"kind": kind, "until": now + duration, "last_poll": float("-inf")}
        flows[token] = flow
        return flow

    def current(kind):
        flow = flows.get(session["token"])
        if not flow or flow["kind"] != kind or flow["until"] <= time.monotonic():
            raise ValueError("这次登录已过期，请重新发起")
        return flow

    def finish(client, account):
        account = feature("miyoushe-account")["Passport"](client).exchange(account)
        account["roles"] = client.roles(account)
        store.save_account(account)
        sign = available("miyoushe-sign")
        if sign and "reset_checked" in sign:
            sign["reset_checked"](account["uid"])
        flows.pop(session["token"], None)
        return jsonify(message="账号已添加")

    @app.post("/api/login/cookie")
    def cookie_login():
        account = feature("miyoushe-account")["from_cookie"](field(json_body(), "cookie", 12000))
        with login_lock, connect() as client:
            return finish(client, account)

    @app.post("/api/login/qr")
    def qr_login():
        with login_lock, connect() as client:
            flow = begin("qr", 150)
            url, flow["ticket"] = feature("miyoushe-account")["Passport"](client).create_qr()
            return jsonify(qr=qr_image(url), message="使用米游社 App 扫码并确认")

    @app.post("/api/login/qr/status")
    def qr_status():
        with login_lock, connect() as client:
            flow = current("qr")
            if "ticket" not in flow:
                raise ValueError("请重新生成二维码")
            now = time.monotonic()
            if now - flow["last_poll"] < 2:
                return jsonify(status="waiting")
            flow["last_poll"] = now
            if flow.get("account"):
                return finish(client, flow["account"])
            status, account = feature("miyoushe-account")["Passport"](client).poll_qr(flow["ticket"])
            if account:
                # Preserve confirmed credentials until finishing, even if the next upstream call fails.
                flow["account"] = account
            if flow.get("account"):
                return finish(client, flow["account"])
            return jsonify(status=status)

    def sms_operation(client, flow, mode, *, code=None, proof=None):
        otp = code if mode == "verify" else None
        check = flow.get("check")
        if proof is not None and not check:
            raise ValueError("当前没有待处理的人机验证")
        aigis = check.header(proof) if check else ""
        try:
            result = feature("miyoushe-account")["Passport"](client).sms(flow["phone"], code=otp, action=flow.get("action"), aigis=aigis)
        except feature("miyoushe-account")["HumanCheck"] as challenge:
            flow.update(check=challenge, mode=mode, code=code)
            return jsonify(challenge=challenge.config, message="请完成人机验证")
        flow.pop("check", None)
        flow.pop("code", None)
        if mode == "send":
            flow["action"] = result
            return jsonify(code_sent=True, message="请输入收到的短信验证码")
        return finish(client, result)

    @app.post("/api/login/sms")
    def sms_login():
        nonlocal last_sms
        phone = field(json_body(), "phone", 11)
        if not re.fullmatch(r"1[3-9][0-9]{9}", phone):
            raise ValueError("请输入 11 位中国大陆手机号")
        with login_lock, connect() as client:
            now = time.monotonic()
            if now - last_sms < 45:
                raise ValueError("请在 45 秒后再发送短信")
            last_sms = now
            flow = begin("sms", 300)
            flow["phone"] = phone
            return sms_operation(client, flow, "send")

    @app.post("/api/login/sms/verify")
    def verify_sms():
        code = field(json_body(), "code", 8)
        with login_lock, connect() as client:
            flow = current("sms")
            if not flow.get("action"):
                raise ValueError("请先发送短信验证码")
            if flow.get("attempts", 0) >= 5:
                raise ValueError("验证码尝试次数过多，请重新发送")
            flow["attempts"] = flow.get("attempts", 0) + 1
            return sms_operation(client, flow, "verify", code=code)

    @app.post("/api/login/sms/human")
    def verify_human():
        proof = json_body().get("proof")
        if not isinstance(proof, dict):
            raise ValueError("请先完成人机验证")
        with login_lock, connect() as client:
            flow = current("sms")
            if not flow.get("check") or flow.get("human_attempts", 0) >= 4:
                raise ValueError("人机验证已结束，请重新发送短信")
            flow["human_attempts"] = flow.get("human_attempts", 0) + 1
            return sms_operation(client, flow, flow["mode"], code=flow.get("code"), proof=proof)

    def credit_cycle(stop):
        def should_stop():
            return stop.is_set() or tasks.stopping.is_set() or tasks.maintenance.is_set()

        try:
            mail = available("mail-delivery")
        except Exception:
            logging.warning("邮件插件暂不可用")
            return
        if not mail or should_stop():
            return
        options = {"should_stop": should_stop} if mail.get("supports_stop_check") else {}
        try:
            if mail["send_codes"](**options) == "auth_failed":
                return
        except Exception:
            logging.warning("兑换码邮件处理异常")
        try:
            if not should_stop() and not tasks.lock.locked() and store.mail().get("enabled"):
                config = store.settings()
                now = datetime.now(ZoneInfo(config["timezone"]))
                if not should_stop():
                    mail["daily_reports"](now.date().isoformat(), **options)
        except Exception:
            logging.warning("日报处理异常")

    def schedule_credit(stop):
        while not stop.is_set():
            with tasks.scheduler_lock:
                run = not (tasks.credit_running or tasks.maintenance.is_set() or stop.is_set()
                           or tasks.stopping.is_set())
                if run:
                    tasks.credit_running = True
            if run:
                try:
                    credit_cycle(stop)
                finally:
                    with tasks.scheduler_lock:
                        tasks.credit_running = False
            stop.wait(30)

    app.extensions["schedule_credit"] = schedule_credit
    return app


def json_body():
    value = request.get_json(silent=True)
    if not isinstance(value, dict):
        raise ValueError("请求格式不正确")
    return value


def field(body, key, length):
    value = body.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > length:
        raise ValueError("请输入有效内容")
    return value.strip()


def qr_image(url):
    image = io.BytesIO()
    qrcode.make(url).save(image, format="PNG")
    return "data:image/png;base64," + base64.b64encode(image.getvalue()).decode()

