from module_runtime import Addon, ModuleError, UpdateReservation
from contextlib import contextmanager
import httpx
from . import passport, miyoushe
from .storage import Store

def masked(uid):
    return "尾号 " + uid[-4:]

def role_label(uid, role):
    biz, region, role_uid = role
    return f"{masked(uid)} · {miyoushe.GAMES[biz].name} · {region} · {masked(role_uid)}"

def create(context):
    passport.bind(miyoushe)
    store = Store(context.data)
    reservation = UpdateReservation(lambda _: "")

    @contextmanager
    def connect(*, transport=None):
        with reservation.lock:
            if reservation.reserved:
                raise ModuleError("插件任务正在运行或检查更新，请稍后再试")
            reservation.operations += 1
        try:
            with httpx.Client(timeout=12, trust_env=False, transport=transport) as http:
                yield miyoushe.Client(store.device, http)
        finally:
            with reservation.lock:
                reservation.operations -= 1

    return Addon(exports={"Passport": passport.Passport, "HumanCheck": passport.HumanCheck,
                          "from_cookie": passport.from_cookie, "connect": connect, "api": miyoushe,
                          "masked": masked, "role_label": role_label,
                          "accounts": store.accounts,
                          **{name: reservation.wrap(getattr(store, name)) for name in
                             ("save_account", "remove_account", "save_account_note")}},
                 update_guard=reservation.guard)
