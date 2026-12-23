"""Interactive QR, SMS and Cookie login against the MiHoYo passport."""

import base64
import json
import re
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding

def bind(api):
    global APIError, APP_ID, MOBILE, PASSPORT, PASSPORT_SALT, UID, VERSION, X4, array, compact, cookie_header, data, obj, signature
    APIError = api.APIError
    APP_ID = api.APP_ID
    MOBILE = api.MOBILE
    PASSPORT = api.PASSPORT
    PASSPORT_SALT = api.PASSPORT_SALT
    UID = api.UID
    VERSION = api.VERSION
    X4 = api.X4
    array = api.array
    compact = api.compact
    cookie_header = api.cookie_header
    data = api.data
    obj = api.obj
    signature = api.signature

SMS_KEY = serialization.load_pem_public_key(b"""-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDDvekdPMHN3AYhm/vktJT+YJr7cI5DcsNKqdsx5DZX0gDuWFuIjzdwButrIYPNmRJ1G8ybDIF7oDW2eEpm5sMbL9zs
9ExXCdvqrn51qELbqj0XxtMTIpaCHFSI50PfPpTFV9Xt/hmyVwokoOXFlAEgCn+Q
CgGs52bFoYMtyi+xEQIDAQAB
-----END PUBLIC KEY-----""")


class HumanCheck(Exception):
    def __init__(self, raw):
        try:
            payload = json.loads(raw)
            config = json.loads(payload["data"])
            self.session = payload["session_id"]
            self.config = {"session_id": self.session, **{
                key: config[key] for key in ("gt", "challenge", "risk_type") if key in config
            }}
            if not isinstance(self.session, str) or ";" in self.session or not self.config.get("gt"):
                raise ValueError
            if not all(isinstance(value, str) and 0 < len(value) <= 512
                       for value in self.config.values()):
                raise ValueError
        except (ValueError, TypeError, KeyError):
            raise APIError("读取人机验证") from None

    def header(self, proof):
        keys = ("geetest_challenge", "geetest_validate", "geetest_seccode") if "challenge" in self.config else (
            "captcha_id", "lot_number", "pass_token", "gen_time", "captcha_output")
        if not isinstance(proof, dict) or not all(
            isinstance(proof.get(key), str) and 0 < len(proof[key]) <= 4096 for key in keys
        ):
            raise ValueError("请先完成人机验证")
        encoded = base64.b64encode(compact({key: proof[key] for key in keys}).encode()).decode()
        return f"{self.session};{encoded}"


def base_account(uid, mid, stoken, source):
    uid = str(uid)
    if not UID.fullmatch(uid) or not all(isinstance(value, str) and value for value in (mid, stoken)):
        raise ValueError("需要有效的 stuid、mid 和 stoken")
    cookie_header({"mid": mid, "stoken": stoken})
    return {"uid": uid, "mid": mid, "stoken": stoken, "source": source}


def from_cookie(text):
    values = {}
    for part in re.split(r"[;\r\n]+", text.strip()):
        key, sep, value = part.strip().partition("=")
        key = key.lower()
        if sep:
            value = value.strip()
            if key in values and value != values[key]:
                raise ValueError("Cookie 中有重复且不一致的字段")
            values[key] = value
    uids = {values[key] for key in ("stuid", "ltuid_v2", "account_id_v2") if values.get(key)}
    mids = {values[key] for key in ("mid", "ltmid_v2", "account_mid_v2") if values.get(key)}
    if len(uids) != 1 or len(mids) != 1:
        raise ValueError("Cookie 缺少账号 ID 或 MID，或同类字段不一致")
    return base_account(uids.pop(), mids.pop(), values.get("stoken"), "cookie")


class Passport:
    def __init__(self, client):
        self.client = client

    def headers(self, kind):
        device = self.client.device
        return {**self.client.protocol_headers(), "x-rpc-app_id": APP_ID,
                "x-rpc-client_type": kind, "x-rpc-device_name": device["name"],
                "x-rpc-device_model": device["model"], "User-Agent": MOBILE,
                "Content-Type": "application/json"}

    def qr(self, endpoint, body):
        headers = {**self.headers("3"), "x-rpc-game_biz": "bbs_cn",
                   "x-rpc-sdk_version": VERSION, "x-rpc-account_version": VERSION,
                   "User-Agent": f"Mozilla/5.0 miHoYoBBS/{VERSION} Capture/2.2.0",
                   "Accept": "*/*", "Accept-Language": "zh-cn", "DS": signature(X4, body=body)}
        step = "米游社扫码登录"
        result, _ = self.client.request(step, "POST", f"{PASSPORT}/ma-cn-passport/app/{endpoint}",
                                        headers=headers, body=body)
        return data(result, step)

    def create_qr(self):
        result = self.qr("createQRLogin", "{}")
        url, ticket = result.get("url"), result.get("ticket")
        if not isinstance(ticket, str) or not ticket or not isinstance(url, str) or len(url) > 2048:
            raise APIError("生成二维码")
        link = urlsplit(url)
        host = link.hostname or ""
        if link.scheme != "https" or not (
            host.endswith(".mihoyo.com") or host.endswith(".miyoushe.com")
        ):
            raise APIError("生成二维码")
        return url, ticket

    def poll_qr(self, ticket):
        result = self.qr("queryQRLoginStatus", compact({"ticket": ticket}))
        status = result.get("status")
        if status in ("Init", "Created", "Scanned"):
            return status, None
        if status != "Confirmed" or result.get("need_realperson"):
            raise ValueError("扫码状态已结束，或需要先在米游社完成实名验证")
        step = "读取扫码凭据"
        tokens = array(result.get("tokens"), step)
        stoken = next((item.get("token") for item in tokens
                       if obj(item, step).get("token_type") == 1), None)
        user = obj(result.get("user_info"), step)
        return status, base_account(user.get("aid"), user.get("mid"), stoken, "qr")

    def sms(self, phone, *, code=None, action=None, aigis=""):
        if not re.fullmatch(r"1[3-9][0-9]{9}", phone):
            raise ValueError("请输入中国大陆手机号，无需输入 +86")
        body = {}
        for field, value in (("area_code", "+86"), ("mobile", phone)):
            encrypted = SMS_KEY.encrypt(value.encode(), padding.PKCS1v15())
            body[field] = base64.b64encode(encrypted).decode()
        headers = {**self.headers("2"), "x-rpc-aigis": aigis}
        if code is None:
            step, endpoint = "发送短信验证码", "ma-cn-verifier/verifier/createLoginCaptcha"
            headers.update({"Referer": "https://user.miyoushe.com/", "x-rpc-game_biz": "hk4e_cn"})
        else:
            if not re.fullmatch(r"[0-9]{4,8}", code):
                raise ValueError("请输入短信中的数字验证码")
            step, endpoint = "短信登录", "ma-cn-passport/app/loginByMobileCaptcha"
            body.update(captcha=code, action_type=action)
        result, response_headers = self.client.request(
            step, "POST", f"{PASSPORT}/{endpoint}", headers=headers, body=compact(body))
        if result["retcode"] != 0 and response_headers.get("x-rpc-aigis"):
            raise HumanCheck(response_headers["x-rpc-aigis"])
        reply = data(result, step)
        if code is None:
            action = reply.get("action_type")
            if not isinstance(action, str) or not action:
                raise APIError(step)
            return action
        user, token = obj(reply.get("user_info"), step), obj(reply.get("token"), step)
        if reply.get("need_realperson"):
            raise ValueError("请先在米游社完成实名验证")
        return base_account(user.get("aid"), user.get("mid"), token.get("token"), "sms")

    def exchange(self, account):
        step = "刷新通行证凭据"
        headers = {**self.headers("2"), "Accept": "application/json", "x-rpc-game_biz": "bbs_cn",
                   "x-rpc-sys_version": "12", "x-rpc-sdk_version": "2.44.0",
                   "x-rpc-account_version": "2.44.0", "x-rpc-lifecycle_id": self.client.device["id"]}
        renewed = account.copy()
        for target, key in ((2, "ltoken"), (4, "cookie_token")):
            body = compact({"dst_token_type": target,
                            "src_token": {"token": account["stoken"], "token_type": 1},
                            "mid": account["mid"]})
            body = re.sub(r"[<>&='\u2028\u2029]", lambda m: f"\\u{ord(m[0]):04x}", body)
            headers["DS"] = signature(PASSPORT_SALT, body=body, passport=True)
            result, _ = self.client.request(
                step, "POST", f"{PASSPORT}/ma-cn-session/app/exchange", headers=headers, body=body)
            reply = data(result, step)
            user = obj(reply.get("user_info") or {}, step)
            if user.get("aid") is not None and str(user["aid"]) != account["uid"]:
                raise ValueError("Cookie 的账号 ID 与登录凭据不一致")
            token = obj(reply.get("token"), step).get("token")
            if not isinstance(token, str) or not token:
                raise APIError(step)
            cookie_header({key: token})
            renewed[key] = token
        return renewed
