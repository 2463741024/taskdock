import threading
import time
from contextlib import contextmanager
from module_runtime import Addon, ModuleError
from .protocol import AuthError, Client
from .storage import Store
from .app import create_app


def create(context):
    store = Store(context.data)
    lock, stopping, maintenance = threading.Lock(), threading.Event(), threading.Event()
    idle = threading.Event()
    idle.set()
    transport = getattr(context.hub, "transport", None)

    @contextmanager
    def operation():
        with lock:
            if stopping.is_set() or maintenance.is_set():
                raise ModuleError("森空岛账号正在停止或更新")
            if not idle.is_set():
                raise ModuleError("森空岛账号操作正在执行")
            idle.clear()
        try:
            yield
        finally:
            idle.set()

    def load_token(token, note=None):
        if (not isinstance(token, str) or not 8 <= len(token) <= 4096
                or not token.isascii() or any(char.isspace() or ord(char) < 33 for char in token)):
            raise ValueError("请输入有效的森空岛 Token")
        if note is not None and (not isinstance(note, str) or len(note) > 40):
            raise ValueError("备注最多 40 字符")
        with operation():
            client = Client(transport)
            try:
                secret = client.login(token)
                ident, profile = client.profile(secret)
                store.save(ident, secret, profile, note)
                return ident
            finally:
                client.close()

    def refresh(ident):
        with operation():
            secret = store.secret(ident)
            client = Client(transport)
            try:
                secret = client.login(secret["access_token"])
                uid, profile = client.profile(secret)
                if uid != ident:
                    raise ValueError("刷新返回了不同账号，已拒绝保存")
                store.save(ident, secret, profile)
            except AuthError:
                store.invalidate(ident)
                raise
            finally:
                client.close()

    def request(ident, game, uid, server):
        with operation():
            profile = next((row for row in store.accounts() if row["id"] == ident), None)
            role = next((row for row in profile["roles"]
                         if (row["game"], row["uid"], row["server"]) == (game, uid, server)), None) if profile else None
            if not role:
                raise ValueError("角色不属于此账号，请刷新角色")
            secret, client = store.secret(ident), Client(transport)
            try:
                if time.time() - secret["refreshed"] > 1800:
                    secret = client.renew(secret)
                    store.save(ident, secret, {key: profile[key] for key in ("name", "roles")})
                recovered = set()
                while True:
                    try:
                        return client.attendance(secret, role)
                    except AuthError as exc:
                        # Each explicit auth rejection gets one recovery; transport failures never replay.
                        if exc.code not in (10000, 10002) or exc.code in recovered:
                            raise
                        recovered.add(exc.code)
                        secret = client.renew(secret, exc.code)
                        store.save(ident, secret, {key: profile[key] for key in ("name", "roles")})
            except AuthError:
                store.invalidate(ident)
                raise
            finally:
                client.close()

    def note(ident, value):
        with operation():
            store.note(ident, value)

    def remove(ident):
        with operation():
            store.remove(ident)

    def quiesce():
        with lock:
            stopping.set()

    def stop():
        quiesce()
        if not idle.wait(1):
            raise ModuleError("森空岛账号请求尚未结束，请稍后重试")

    @contextmanager
    def guard(minutes):
        with lock:
            acquired = idle.is_set() and not maintenance.is_set() and not stopping.is_set()
            if acquired:
                maintenance.set()
        try:
            yield "" if acquired else "森空岛授权请求正在执行"
        finally:
            if acquired:
                maintenance.clear()

    exports = {"accounts": store.accounts, "import_token": load_token,
               "refresh": refresh, "note": note, "remove": remove, "attendance": request}
    return Addon(wsgi=create_app(context, exports), exports=exports,
                 quiesce=quiesce, stop=stop, update_guard=guard)
