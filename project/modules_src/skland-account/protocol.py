"""Independent protocol adapter; only fixed official endpoints accept credentials."""
import hashlib
import hmac
import json
import time
from urllib.parse import urlsplit

import httpx
from .storage import label

BASE = "https://zonai.skland.com"
APP = "4ca99fa6b56cc2ba"
GAMES = {"arknights": "明日方舟", "endfield": "明日方舟：终末地"}


class AuthError(ValueError):
    kind = "auth"

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class RetryableError(ValueError):
    kind = "not_submitted"
    retryable = True


class AttendanceRejected(ValueError):
    kind = "rejected"

    def __init__(self, code):
        super().__init__(f"签到接口返回错误码 {code}；请核实后再试")
        self.code = code


class Client:
    def __init__(self, transport=None):
        self.http = httpx.Client(timeout=httpx.Timeout(6, connect=4), trust_env=False,
                                 follow_redirects=False, transport=transport,
                                 headers={"User-Agent": "Skland/1.32.1",
                                          "Accept": "application/json"})

    def close(self):
        self.http.close()

    def request(self, method, url, *, body=None, headers=None):
        content = json.dumps(body, ensure_ascii=False) if body is not None else None
        try:
            with self.http.stream(method, url, content=content,
                                  headers={"Content-Type": "application/json", **(headers or {})}) as response:
                if response.status_code in (401, 403):
                    raise AuthError("森空岛认证失效或请求受限，请重新导入 Token 后重试")
                response.raise_for_status()
                parts, size = [], 0
                deadline = time.monotonic() + 12
                for chunk in response.iter_bytes():
                    if time.monotonic() > deadline:
                        raise ValueError("森空岛响应读取超时；签到请求不自动重放")
                    size += len(chunk)
                    if size > 1_000_000:
                        raise ValueError("森空岛响应超过大小限制")
                    parts.append(chunk)
                value = json.loads(b"".join(parts))
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise RetryableError("森空岛连接尚未建立，请稍后重试") from None
        except (httpx.HTTPError, json.JSONDecodeError, UnicodeError):
            # Never return upstream exception text: it can contain authorization data.
            raise ValueError("森空岛连接失败或响应无效；签到请求不自动重放") from None
        if not isinstance(value, dict):
            raise ValueError("森空岛响应结构无效")
        key = "code" if "code" in value else "status"
        code = value.get(key)
        if type(code) is not int:
            raise ValueError("森空岛响应缺少状态码")
        if code in (10000, 10002):
            raise AuthError("森空岛认证失效，请刷新账号或重新导入 Token", code)
        return value, code

    def data(self, method, url, **kwargs):
        value, code = self.request(method, url, **kwargs)
        if code != 0:
            raise AuthError("森空岛授权失败，请核对 Token") if "auth" in url or "grant" in url else ValueError(
                f"森空岛接口返回错误码 {code}")
        data = value.get("data")
        if not isinstance(data, dict):
            raise ValueError("森空岛接口数据结构变化")
        return data

    def login(self, token):
        grant = self.data("POST", "https://as.hypergryph.com/user/oauth2/v2/grant",
                          body={"appCode": APP, "token": token, "type": 0})
        code = grant.get("code")
        if not isinstance(code, str) or not code:
            raise AuthError("森空岛未返回授权码")
        data = self.data("POST", BASE + "/api/v1/user/auth/generate_cred_by_code",
                         body={"code": code, "kind": 1})
        if any(not isinstance(data.get(key), str) or not data[key] for key in ("cred", "token")):
            raise AuthError("森空岛未返回有效凭据")
        return dict(access_token=token, cred=data["cred"], signing_key=data["token"], refreshed=time.time())

    def renew(self, secret, code=10000):
        if code == 10002:
            return self.login(secret["access_token"])
        try:
            data = self.data("GET", BASE + "/api/v1/auth/refresh", headers={"cred": secret["cred"]})
        except AuthError:
            return self.login(secret["access_token"])
        if not isinstance(data.get("token"), str) or not data["token"]:
            raise AuthError("森空岛未返回有效签名凭据")
        return dict(secret, signing_key=data["token"], refreshed=time.time())

    @staticmethod
    def signed(secret, path, body=None, timestamp=None):
        stamp = str(int(time.time()) - 1 if timestamp is None else timestamp)
        signed_headers = dict(platform="", timestamp=stamp, dId="", vName="")
        serialized = json.dumps(body, ensure_ascii=False) if body is not None else urlsplit(path).query
        message = (urlsplit(path).path + serialized + stamp
                   + json.dumps(signed_headers, separators=(",", ":")))
        mac = hmac.new(secret["signing_key"].encode(), message.encode(), hashlib.sha256).hexdigest()
        return dict(signed_headers, cred=secret["cred"],
                    sign=hashlib.md5(mac.encode()).hexdigest())

    def profile(self, secret):
        path = "/api/v1/user/teenager"
        user = self.data("GET", BASE + path, headers=self.signed(secret, path))
        teenager = user.get("teenager")
        ident = str(teenager.get("userId", "")) if isinstance(teenager, dict) else ""
        if not ident.isdigit() or len(ident) > 40:
            raise ValueError("森空岛未返回有效账号编号")
        path = "/api/v1/game/player/binding"
        data = self.data("GET", BASE + path, headers=self.signed(secret, path))
        if not isinstance(data.get("list"), list):
            raise ValueError("森空岛绑定角色结构变化")
        roles = []
        for app in data["list"]:
            if not isinstance(app, dict) or app.get("appCode") not in GAMES:
                continue
            game = app["appCode"]
            bindings = app.get("bindingList")
            if not isinstance(bindings, list):
                raise ValueError("森空岛绑定角色结构变化")
            for binding in bindings:
                if not isinstance(binding, dict):
                    raise ValueError("森空岛绑定角色结构变化")
                if binding.get("isDelete"):
                    continue
                entries = binding.get("roles", []) if game == "endfield" else [{
                    "roleId": binding.get("uid"), "serverId": binding.get("channelMasterId"),
                    "nickname": binding.get("nickName")}]
                if not isinstance(entries, list):
                    raise ValueError("森空岛终末地角色结构变化")
                for role in entries:
                    if not isinstance(role, dict):
                        raise ValueError("森空岛绑定角色结构变化")
                    uid, server = str(role.get("roleId", "")), str(role.get("serverId", ""))
                    if (not uid.isascii() or not server.isascii() or not uid.isdigit() or not server.isdigit()
                            or len(uid) > 40 or len(server) > 40 or role.get("isBanned")):
                        continue
                    item = dict(game=game, uid=uid, server=server, name=label(role.get("nickname")))
                    if item not in roles:
                        roles.append(item)
        if len(roles) > 100:
            raise ValueError("绑定角色数量超过限制")
        return ident, dict(name="森空岛 · 尾号 " + ident[-4:], roles=roles)

    def attendance(self, secret, role):
        game, uid, server = role["game"], role["uid"], role["server"]
        if game == "arknights":
            path, body = "/api/v1/game/attendance", {"uid": uid, "gameId": server}
            headers = self.signed(secret, path, body)
        else:
            path, body = "/web/v1/game/endfield/attendance", None
            headers = dict(self.signed(secret, path), **{"sk-game-role": f"3_{uid}_{server}"})
        value, code = self.request("POST", BASE + path, body=body, headers=headers)
        if code != 0:
            message = value.get("message")
            if isinstance(message, str) and message.strip("！!。 ") in ("请勿重复签到", "今日已签到", "今天已经签到"):
                return {"already": True, "data": {}}
            raise AttendanceRejected(code)
        if not isinstance(value.get("data"), dict):
            raise ValueError("签到响应不明确，请核实后再试")
        return {"already": False, "data": value["data"]}
