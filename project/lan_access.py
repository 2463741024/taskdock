import os
import re
import hashlib
import secrets
import threading
import time
from collections import deque
from contextlib import closing
from getpass import getpass
from ipaddress import IPv4Address, ip_address
from pathlib import Path
from module_runtime import FRAMEWORK_VERSION
from urllib.parse import urlsplit

from flask import abort, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash
from plugin_storage import private_file, private_secret, write_private


SETUP_PORT = 8082
LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")
ATTEMPT_WINDOW = 60
ADDRESS_FAILURE_LIMIT = 8
GLOBAL_FAILURE_LIMIT = 32
REMEMBER_SECONDS = 30 * 24 * 3600
BROWSER_SECONDS = 12 * 3600


def trusted_hosts(lan_host):
    if not lan_host:
        return list(LOCAL_HOSTS)
    address = IPv4Address(lan_host)
    if address.is_unspecified or address.is_multicast or address.is_loopback:
        raise ValueError("TASKDOCK_LAN_HOST must be the NAS IPv4 address")
    return [*LOCAL_HOSTS, str(address)]


_DOMAIN = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z]{2,63}"
)


def allowed_domains(raw):
    if not raw.strip(" "):
        return []
    domains = [item.strip(" ").lower() for item in raw.split(",")]
    if not raw.isascii() or any(
        len(name) > 253 or not _DOMAIN.fullmatch(name)
        for name in domains
    ):
        raise ValueError(
            "TASKDOCK_ALLOWED_HOSTS must contain exact DNS names"
        )
    return list(dict.fromkeys(domains))


def is_loopback(value):
    try:
        address = ip_address(value)
    except ValueError:
        return False
    return (getattr(address, "ipv4_mapped", None) or address).is_loopback


def valid_password(password, confirmation):
    return 12 <= len(password) <= 128 and password == confirmation


def set_password(password_file, password, *, replace=False):
    write_private(password_file, generate_password_hash(password).encode("utf-8"), replace=replace)


def _read_password(password_file):
    try:
        with private_file(password_file) as fd:
            encoded = os.read(fd, 4097).decode("utf-8")
    except FileNotFoundError:
        return None
    if not encoded or len(encoded) > 4096 or encoded.count("$") != 2:
        raise ValueError("Invalid management password file")
    return encoded


def enable_lan_access(app, hub, *, allow_setup=False, host_configured=True, local_maintenance=False):
    password_file = hub.root / "lan-password.hash"
    boot_id = secrets.token_hex(16)
    if host_configured:
        key = private_secret(hub.root / "session.key", lambda: secrets.token_bytes(32), 33)
        if len(key) != 32:
            raise ValueError("Invalid TaskDock session signing key")
        app.secret_key = key
        with closing(hub.db()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS access_sessions (
                id TEXT PRIMARY KEY, expires_at INTEGER NOT NULL, generation TEXT NOT NULL, boot TEXT
            )""")
    lock = threading.Lock()
    attempts = deque()
    last_diagnostic = {}

    def direct_loopback():
        return is_loopback(request.remote_addr) and not any(
            key == "Forwarded" or key.startswith("X-Forwarded-") or key == "Via"
            for key in request.headers.keys())

    def unavailable():
        if not host_configured:
            reason = "请配置 TASKDOCK_LAN_HOST 为部署设备的 IPv4 地址，再重启 TaskDock。"
            code = "lan_host_required"
        else:
            reason = "请在部署设备上通过终端创建管理密码。"
            code = "password_required"
        with lock:
            now = time.monotonic()
            if now - last_diagnostic.get(code, float("-inf")) >= 60:
                app.logger.warning("TaskDock management unavailable: %s", code)
                last_diagnostic[code] = now
        if request.path.startswith("/api/") or (request.path.startswith("/m/") and "/api/" in request.path):
            return jsonify(error=reason, code=code), 503
        return form("pending", reason, 503)

    def attempt_window():
        now = time.monotonic()
        try:
            address = ip_address(request.remote_addr)
            address = str(getattr(address, "ipv4_mapped", None) or address)
        except ValueError:
            address = "unknown"
        while attempts and attempts[0][0] <= now - ATTEMPT_WINDOW:
            attempts.popleft()
        blocked = (len(attempts) >= GLOBAL_FAILURE_LIMIT
                   or sum(client == address for _, client in attempts) >= ADDRESS_FAILURE_LIMIT)
        return now, address, blocked

    def clear_attempts(address):
        remaining = [attempt for attempt in attempts if attempt[1] != address]
        attempts.clear()
        attempts.extend(remaining)

    def password_hash(*, required=False):
        try:
            encoded = _read_password(password_file)
        except (ValueError, OSError):
            abort(503)
        if required and encoded is None:
            abort(503)
        return encoded

    def generation(encoded):
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def session_id():
        token = session.get("access_id")
        return hashlib.sha256(token.encode()).hexdigest() if isinstance(token, str) else None

    def active_session(db, encoded):
        if not encoded or not session.get("lan_owner"):
            return None
        return db.execute("""SELECT expires_at, boot FROM access_sessions
            WHERE id=? AND generation=? AND expires_at>? AND (boot IS NULL OR boot=?)""",
                          (session_id(), generation(encoded), time.time(), boot_id)).fetchone()

    def authenticated(encoded):
        if not session.get("lan_owner"):
            return False
        with closing(hub.db()) as db:
            valid = active_session(db, encoded) is not None
        if session.get("lan_owner") and not valid:
            session.clear()
        return valid

    def issue(db, encoded, expires_at, boot):
        token = secrets.token_urlsafe(32)
        db.execute("DELETE FROM access_sessions WHERE expires_at<=? OR generation<>?",
                   (time.time(), generation(encoded)))
        db.execute("INSERT INTO access_sessions VALUES (?, ?, ?, ?)",
                   (hashlib.sha256(token.encode()).hexdigest(), expires_at, generation(encoded), boot))
        return token

    def sign_in(token, remember):
        session.clear()
        session.permanent = remember
        session["lan_owner"] = True
        session["access_id"] = token

    def local_setup():
        if not allow_setup or request.environ.get("SERVER_PORT") != str(SETUP_PORT):
            return False
        host = urlsplit(request.host_url).hostname
        return direct_loopback() and (host == "localhost" or is_loopback(host))

    def valid_form():
        saved = session.get("access_csrf", "")
        sent = request.form.get("csrf", "")
        return bool(saved) and secrets.compare_digest(saved.encode(), sent.encode())

    def form(mode, error=None, status=200):
        if "access_csrf" not in session:
            session["access_csrf"] = secrets.token_urlsafe(32)
        return render_template("access.html", mode=mode, error=error, asset_version=FRAMEWORK_VERSION), status

    @app.before_request
    def protect_lan():
        if request.routing_exception is not None:
            raise request.routing_exception
        if request.endpoint in ("health", "static", "access_setup"):
            return None
        if local_maintenance and direct_loopback():
            if request.endpoint in ("access_password", "access_revoke", "access_login", "access_logout"):
                abort(404)
            return None
        if not host_configured:
            return unavailable()
        if request.endpoint == "access_login":
            return None
        encoded = password_hash()
        if encoded is None:
            if local_setup() and not request.path.startswith(("/api/", "/m/")):
                return redirect(url_for("access_setup"))
            return unavailable()
        if not authenticated(encoded):
            if request.path.startswith("/api/") or (request.path.startswith("/m/") and "/api/" in request.path):
                return jsonify(error="请先登录 TaskDock", code="login_required"), 401
            return redirect(url_for("access_login"))
        return None

    @app.route("/access/setup", methods=["GET", "POST"])
    def access_setup():
        if not local_setup():
            abort(404)
        if password_hash() is not None:
            return redirect(url_for("access_login"))
        if request.method == "POST":
            if not valid_form():
                return form("setup", "页面已过期，请刷新重试", 400)
            password = request.form.get("password", "")
            if not valid_password(password, request.form.get("confirm")):
                return form("setup", "请输入 12 至 128 个字符，两次输入应一致", 400)
            with lock, closing(hub.db()) as db, db:
                try:
                    set_password(password_file, password)
                except FileExistsError:
                    return redirect(url_for("access_login"))
                except (ValueError, OSError):
                    abort(503)
                token = issue(db, password_hash(required=True), int(time.time()) + BROWSER_SECONDS, boot_id)
            sign_in(token, False)
            return redirect(url_for("home"))
        return form("setup")

    @app.route("/access/login", methods=["GET", "POST"])
    def access_login():
        encoded = password_hash()
        if authenticated(encoded):
            return redirect(url_for("home"))
        if encoded is None:
            return unavailable()
        if request.method == "POST":
            if not valid_form():
                return form("login", "页面已过期，请刷新重试", 400)
            password = request.form.get("password", "")
            remember = request.form.get("remember") == "1"
            with lock, closing(hub.db()) as db, db:
                now, address, blocked = attempt_window()
                if blocked:
                    return form("login", "尝试过多，请稍后重试", 429)
                db.execute("BEGIN IMMEDIATE")
                encoded = password_hash()
                if not encoded or not 12 <= len(password) <= 128 or not check_password_hash(encoded, password):
                    attempts.append((now, address))
                    return form("login", "密码不正确", 401)
                clear_attempts(address)
                expires_at = int(time.time()) + (REMEMBER_SECONDS if remember else BROWSER_SECONDS)
                token = issue(db, encoded, expires_at, None if remember else boot_id)
            sign_in(token, remember)
            return redirect(url_for("home"))
        return form("login")

    @app.post("/access/logout")
    def access_logout():
        if not valid_form():
            abort(400)
        with closing(hub.db()) as db, db:
            db.execute("DELETE FROM access_sessions WHERE id=?", (session_id(),))
        session.clear()
        return redirect(url_for("access_login"))

    @app.post("/api/access/revoke")
    def access_revoke():
        with lock, closing(hub.db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            encoded = password_hash()
            current = active_session(db, encoded)
            if current is None:
                return jsonify(error="请先登录 TaskDock"), 401
            db.execute("DELETE FROM access_sessions")
            token = issue(db, encoded, *current)
        session["access_id"] = token
        return jsonify(ok=True)

    @app.post("/api/access/password")
    def access_password():
        payload = request.get_json(silent=True)
        fields = ("current_password", "new_password", "confirm_password")
        if not isinstance(payload, dict) or any(not isinstance(payload.get(key), str) for key in fields):
            return jsonify(error="请填写当前密码及两次新密码"), 400
        current, password, confirmation = (payload[key] for key in fields)
        if not valid_password(password, confirmation):
            return jsonify(error="新密码须为 12 至 128 个字符，且两次输入一致"), 400
        with lock, closing(hub.db()) as db, db:
            now, address, blocked = attempt_window()
            if blocked:
                return jsonify(error="尝试过多，请稍后重试"), 429
            db.execute("BEGIN IMMEDIATE")
            encoded = password_hash()
            active = active_session(db, encoded)
            if active is None:
                return jsonify(error="请先登录 TaskDock"), 401
            if not 12 <= len(current) <= 128 or not check_password_hash(encoded, current):
                attempts.append((now, address))
                return jsonify(error="当前密码不正确"), 401
            if current == password:
                return jsonify(error="新密码不能与当前密码相同"), 400
            try:
                set_password(password_file, password, replace=True)
            except (ValueError, OSError):
                return jsonify(error="密码保存失败，请稍后重试"), 503
            clear_attempts(address)
            token = issue(db, password_hash(required=True), *active)
        session["access_id"] = token
        return jsonify(ok=True)


def setup_password_cli(destination):
    try:
        if _read_password(destination) is not None:
            raise SystemExit("管理密码已设置")
        password = getpass("设置管理密码（12 至 128 个字符）：")
        if not valid_password(password, getpass("再次输入管理密码：")):
            raise SystemExit("密码长度不符或两次输入不同")
        set_password(destination, password)
    except FileExistsError:
        raise SystemExit("管理密码已设置") from None
    except (ValueError, OSError):
        raise SystemExit("管理密码文件不可用") from None
    print("管理密码设置完成")


if __name__ == "__main__":
    setup_password_cli(Path("/data/lan-password.hash"))
