"""MiYouShe Mainland China API client, based on TeyvatGuide v0.14.1."""

import hashlib
import json
import re
import secrets
import string
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from html import unescape
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx

BBS = "https://bbs-api.miyoushe.com"
PASSPORT = "https://passport-api.mihoyo.com/account"
LUNA = "https://api-takumi.mihoyo.com/event/luna"
LIVE = "https://api-takumi.mihoyo.com/event/miyolive"
LIVE_STATIC = "https://api-takumi-static.mihoyo.com/event/miyolive"
GENSHIN_FEED = "https://raw.githubusercontent.com/babalae/genshin-redeem-code/main/codes.json"
GENSHIN_PUBLISHERS = ("75276539", "75276550")
CHINA_ZONE = ZoneInfo("Asia/Shanghai")
LIVE_LOOKBACK = 5 * 86400
VERSION = "2.119.0"
MOBILE = f"Mozilla/5.0 (Linux; Android 12) Mobile miHoYoBBS/{VERSION}"
DESKTOP = f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) miHoYoBBS/{VERSION}"
APP_ID = "bll8iq97cem8"
X4 = "xV8v4Qu54lUKrEYFZkJhB8cuOh9Asafs"
X6 = "t0qEgfub6cvueAPgR5m9aQWWVciEer7v"
K2 = "24cf11fb14a84f0683e7cadf7c788ba2"
PASSPORT_SALT = "JwYDpKvLj6MrMqqYU6jTKF17KNO2PXoS"
CODE = re.compile(r"[A-Za-z0-9]{5,32}", re.ASCII)
HAN_CODE = re.compile(r"(?=.*[\u3400-\u4dbf\u4e00-\u9fff])[A-Za-z0-9\u3400-\u4dbf\u4e00-\u9fff]{3,32}")
IDENTIFIER = re.compile(r"[a-zA-Z0-9_-]{1,100}", re.ASCII)
UID = re.compile(r"[0-9]{1,24}", re.ASCII)
MAX_RESPONSE_BYTES = 1_000_000
RESPONSE_READ_SECONDS = 24


@dataclass(frozen=True)
class Game:
    name: str
    sign: str
    activity: str
    redeem_host: str = "api-takumi.mihoyo.com"
    regions: tuple = ()
    gid: int = 0
    streamer: str = ""


@dataclass(frozen=True)
class CollectedCode:
    value: str
    source: str
    expires_at: int | None = None
    title: str = ""
    content: str = ""
    published_at: int | None = None


GAME_ORDER = ("hk4e_cn", "hkrpg_cn", "nap_cn", "bh3_cn", "bh2_cn", "nxx_cn")
GAMES = {
    "hk4e_cn": Game("原神", "hk4e", "e202311201442471", "hk4e-api.mihoyo.com",
                    ("cn_gf01", "cn_qd01"), 2, "75276539"),
    "hkrpg_cn": Game("崩坏：星穹铁道", "hkrpg", "e202304121516551",
                     "public-operation-hkrpg.mihoyo.com",
                     ("prod_gf_cn", "prod_qd_cn"), 6, "288909600"),
    "nap_cn": Game("绝区零", "zzz", "e202406242138391", "public-operation-nap.mihoyo.com",
                   ("prod_gf_cn", "prod_qd_cn"), 8, "152039148"),
    "bh3_cn": Game("崩坏3", "bh3", "e202306201626331", regions=(
        "pc01", "android01", "ios01", "bb01", "hun01", "hun02", "yyb01")),
    "bh2_cn": Game("崩坏学园2", "bh2", "e202203291431091"),
    "nxx_cn": Game("未定事件簿", "nxx", "e202202251749321"),
}


from module_runtime import ModuleError


class APIError(ModuleError):
    def __init__(self, step, code=None, *, retryable=None, request_not_sent=False,
                 http_status=None, retcode=None):
        self.step = step
        self.http_status = http_status
        self.retcode = retcode if retcode is not None else (
            code if type(code) is int and http_status is None else None)
        self.code = code
        self.retryable = code == 429 if retryable is None else retryable
        self.request_not_sent = request_not_sent
        detail = {
            -100: "凭据失效或不适用于此功能，请重新登录",
            -1071: "登录已失效，请重新登录",
            1034: "需人工验证，可在米游社完成",
            429: "请求过于频繁，请稍后再试",
        }.get(code, f"业务码 {code}" if isinstance(code, int) else code or "响应格式异常")
        super().__init__(f"{step}：{detail}")


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def nonce(length=6):
    return "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(length))


def valid_proof_value(value):
    return isinstance(value, str) and re.fullmatch(r"[\x21-\x7e]{1,4096}", value) is not None


def signature(salt, *, body="", query="", simple=False, passport=False):
    timestamp = int(time.time())
    random_text = nonce() if simple or passport else str(secrets.randbelow(100001) + 100000)
    payload = f"salt={salt}&t={timestamp}&r={random_text}"
    if not simple:
        payload += f"&b={body}&q={query}"
    digest = hashlib.md5(payload.encode(), usedforsecurity=False).hexdigest()
    return f"{timestamp},{random_text},{digest}"


def cookie_header(values):
    if any(not re.fullmatch(r"[\x21-\x3A\x3C-\x7E]+", value) for value in values.values()):
        raise ValueError("登录凭据格式无效")
    return "; ".join(f"{key}={values[key]}" for key in sorted(values))


def app_cookie(account):
    return {"stoken": account["stoken"], "stuid": account["uid"], "mid": account["mid"]}


def web_cookie(account):
    if not account.get("cookie_token"):
        raise APIError("账号凭据", -100, request_not_sent=True)
    return {"account_id_v2": account["uid"], "account_mid_v2": account["mid"],
            "cookie_token_v2": account["cookie_token"]}


def obj(value, step):
    if not isinstance(value, dict):
        raise APIError(step)
    return value


def array(value, step):
    if not isinstance(value, list):
        raise APIError(step)
    return value


def valid_code(biz, code):
    return bool(CODE.fullmatch(code) or (biz == "hk4e_cn" and HAN_CODE.fullmatch(code)))


class APIResult(dict):
    """Transport status stays outside the upstream payload."""


def data(result, step):
    if result["retcode"] != 0:
        raise APIError(step, result["retcode"], http_status=getattr(result, "http_status", None),
                       retcode=result["retcode"])
    return obj(result.get("data"), step)


def response_bytes(response, step, *, maximum=MAX_RESPONSE_BYTES, deadline):
    raw = bytearray()
    for chunk in response.iter_bytes():
        if time.monotonic() > deadline:
            raise APIError(step, "响应读取超时")
        if len(raw) + len(chunk) > maximum:
            raise APIError(step, "响应超过大小限制")
        raw.extend(chunk)
    return raw


class Client:
    def __init__(self, device, http):
        self.device = device
        self.http = http

    def request(self, step, method, url, *, headers=None, query=None, body=None, submission=False):
        deadline = time.monotonic() + RESPONSE_READ_SECONDS
        try:
            # Construct a fresh request so Set-Cookie responses are never reused.
            request = httpx.Request(method, url, headers=headers, params=query,
                                    content=body.encode() if body is not None else None)
            with closing(self.http.send(request, stream=True, follow_redirects=False)) as response:
                status = response.status_code
                if not 200 <= status < 300:
                    temporary = status == 429 or (method == "GET" and status >= 500)
                    raise APIError(step, status if status == 429 else f"HTTP {status}",
                                   retryable=temporary and not submission, http_status=status)
                raw = response_bytes(response, step, deadline=deadline)
        except httpx.RequestError as exc:
            not_sent = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
            safe = not_sent or (method == "GET" and not submission)
            raise APIError(step, "网络连接失败", retryable=safe, request_not_sent=not_sent) from None
        try:
            result = json.loads(raw)
        except ValueError:
            raise APIError(step, http_status=status) from None
        if not isinstance(result, dict) or type(result.get("retcode")) is not int:
            raise APIError(step, http_status=status)
        result = APIResult(result)
        result.http_status = status
        return result, response.headers

    def protocol_headers(self):
        return {"x-rpc-device_id": self.device["id"], "x-rpc-device_fp": self.device["fp"],
                "x-rpc-app_version": VERSION}

    def signed(self, cookie, *, body="", query="", salt=X4, simple=False, app=False):
        return {**self.protocol_headers(), "Cookie": cookie_header(cookie),
                "x-rpc-client_type": "2" if app else "5",
                "x-requested-with": "com.mihoyo.hyperion", "Referer": "https://webstatic.mihoyo.com",
                "User-Agent": DESKTOP, "Content-Type": "application/json",
                "DS": signature(salt, body=body, query=query, simple=simple)}

    def roles(self, account):
        step = "获取绑定角色"
        response, _ = self.request(
            step, "GET", "https://api-takumi.miyoushe.com/binding/api/getUserGameRolesByStoken",
            headers=self.signed(app_cookie(account), salt=K2, simple=True, app=True))
        roles = []
        for item in array(data(response, step).get("list"), step):
            role = obj(item, step)
            biz = role.get("game_biz")
            if not isinstance(biz, str) or biz not in GAMES:
                continue
            uid, region = str(role.get("game_uid", "")), str(role.get("region", ""))
            if not UID.fullmatch(uid) or not IDENTIFIER.fullmatch(region):
                raise APIError(step)
            entry = (biz, region, uid)
            if entry not in roles:
                roles.append(entry)
        order = {biz: index for index, biz in enumerate(GAME_ORDER)}
        return sorted(roles, key=lambda role: order.get(role[0], len(order)))

    def community(self, account, *, verify=None):
        step = "米游币打卡"
        query = {"point_sn": "myb"}
        headers = self.signed(web_cookie(account), query="point_sn=myb")
        result, _ = self.request(step, "GET", f"{BBS}/apihub/wapi/getMissions",
                                 headers=headers, query=query)
        missions = data(result, step)
        items = array(missions.get("missions"), step) + array(missions.get("more_missions", []), step)
        mission = next((item for item in items if obj(item, step).get("mission_key")
                        == "continuous_sign"), None)
        if mission is None:
            return "今日任务列表没有打卡任务"
        headers = self.signed(web_cookie(account), query="point_sn=myb")
        result, _ = self.request(step, "GET", f"{BBS}/apihub/wapi/getUserMissionsState",
                                 headers=headers, query=query)
        states = array(data(result, step).get("states"), step)
        if type(mission.get("id")) is not int:
            raise APIError(step)
        if any(obj(item, step).get("mission_id") == mission["id"] and item.get("process") == 1
               for item in states):
            return "今日已打卡"
        body = compact({"gids": 2})
        headers = self.signed(app_cookie(account), body=body, salt=X6, app=True)
        headers.update({"Referer": "https://app.mihoyo.com", "User-Agent": MOBILE})
        result = self.sign_request(step, f"{BBS}/apihub/app/api/signIn", headers, body,
                                   verify=verify, kind="community", game="bbs_cn")
        if result["retcode"] != 0:
            raise APIError(step, result["retcode"])
        return "打卡成功"

    def sign_game(self, account, role, *, verify=None):
        biz, region, uid = role
        game = GAMES[biz]
        step = f"{game.name}签到"
        query = {"lang": "zh-cn", "act_id": game.activity, "region": region, "uid": uid}
        result, _ = self.request(
            step, "GET", f"{LUNA}/{game.sign}/info", query=query,
            headers={"x-rpc-signgame": game.sign, "Referer": "https://act.mihoyo.com",
                     "Cookie": cookie_header(web_cookie(account)), "User-Agent": MOBILE})
        info = data(result, step)
        if info.get("first_bind") is True:
            raise APIError(step, "请先在米游社手动签到一次")
        if info.get("is_sign") is True:
            return "今日已签到"
        if info.get("is_sign") is not False:
            raise APIError(step)
        body = compact(query)
        headers = self.signed(web_cookie(account), body=body, salt=X6, app=True)
        headers["x-rpc-signgame"] = game.sign
        result = self.sign_request(step, f"{LUNA}/{game.sign}/sign", headers, body,
                                   verify=verify, kind="game", game=biz)
        if result["retcode"] == -5003:
            return "今日已签到"
        reply = data(result, step)
        if reply.get("gt") or reply.get("challenge") or reply.get("success") == 1:
            raise APIError(step, 1034)
        return "签到成功"

    def sign_request(self, step, url, headers, body, *, verify, kind, game):
        result, _ = self.request(step, "POST", url, headers=headers, body=body)
        challenge = result.get("data")
        if not isinstance(challenge, dict):
            challenge = {}
        required = result["retcode"] == 1034 or (
            kind == "game" and (challenge.get("gt") or challenge.get("challenge") or challenge.get("success") == 1)
        )
        if not required or verify is None:
            return result

        if kind == "community":
            verification, _ = self.request(
                "米游币打卡验证",
                "GET",
                f"{BBS}/misc/api/createVerification",
                headers=headers,
                query={"is_high": "true"},
            )
            challenge = data(verification, "米游币打卡验证")

        proof = verify({
            "api": 1,
            "kind": kind,
            "game": game,
            "gt": challenge.get("gt") if isinstance(challenge.get("gt"), str) else None,
            "challenge": challenge.get("challenge")
            if isinstance(challenge.get("challenge"), str) else None,
        })
        challenge_value = proof.get("challenge") if isinstance(proof, dict) else None
        validate = proof.get("validate") if isinstance(proof, dict) else None
        if not valid_proof_value(challenge_value) or not valid_proof_value(validate):
            return result

        seccode = proof.get("seccode")
        if not valid_proof_value(seccode):
            seccode = validate + "|jordan"

        if kind == "community":
            proof_body = compact({
                "geetest_challenge": challenge_value,
                "geetest_seccode": seccode,
                "geetest_validate": validate,
            })
            verified, _ = self.request(
                "米游币打卡验证",
                "POST",
                f"{BBS}/misc/api/verifyVerification",
                headers=headers,
                body=proof_body,
            )
            verified_data = data(verified, "米游币打卡验证")
            retry_challenge = verified_data.get("challenge")
            if not valid_proof_value(retry_challenge):
                raise APIError("米游币打卡验证", "验证接口未返回挑战值")
            retry_headers = {
                **headers,
                "DS": signature(X6, body=body),
                "x-rpc-challenge": retry_challenge,
            }
        else:
            retry_headers = {
                **headers,
                "DS": signature(X6, body=body),
                "x-rpc-challenge": challenge_value,
                "x-rpc-validate": validate,
                "x-rpc-seccode": seccode,
            }
        result, _ = self.request(step, "POST", url, headers=retry_headers, body=body)
        return result

    def redeem(self, account, role, code):
        biz, region, uid = role
        game = GAMES[biz]
        if not valid_code(biz, code) or not redeem_supported(role):
            raise ValueError("兑换码或角色不受支持")
        if not account.get("ltoken"):
            raise APIError("兑换", -100, request_not_sent=True)
        credentials = {**app_cookie(account), **web_cookie(account),
                       "ltuid_v2": account["uid"], "ltmid_v2": account["mid"],
                       "ltoken_v2": account["ltoken"]}
        result, _ = self.request(
            "兑换", "GET", f"https://{game.redeem_host}/common/apicdkey/api/webExchangeCdkey",
            headers={"Cookie": cookie_header(credentials), "Referer": "https://webstatic.mihoyo.com/"},
            query={"cdkey": code, "game_biz": biz, "region": region, "uid": uid,
                   "lang": "zh-cn", "t": int(time.time() * 1000)},
            submission=True)
        return result["retcode"]

    def genshin_feed_codes(self, now, *, include_expired=False):
        step = "原神公开兑换码源"
        request = httpx.Request("GET", GENSHIN_FEED, headers={"Accept": "application/json"})
        deadline = time.monotonic() + RESPONSE_READ_SECONDS
        try:
            with closing(self.http.send(request, stream=True, follow_redirects=False)) as response:
                if response.status_code != 200:
                    raise APIError(step, f"HTTP {response.status_code}")
                raw = response_bytes(response, step, maximum=512_000, deadline=deadline)
        except httpx.RequestError:
            raise APIError(step, "网络连接失败") from None
        try:
            entries = array(json.loads(raw), step)
        except ValueError:
            raise APIError(step) from None

        china_now = datetime.fromtimestamp(now, CHINA_ZONE)
        codes = {}
        for row in entries:
            entry = obj(row, step)
            title = entry.get("title")
            if not isinstance(title, str) or not title.strip():
                raise APIError(step)
            if re.search(r"国际服|海外服|外服", title):
                continue
            expiry = entry.get("valid")
            released = entry.get("time")
            try:
                expires_at = None
                if expiry and date.fromisoformat(expiry) < china_now.date() and not include_expired:
                    continue
                if expiry:
                    expires_at = live_time((date.fromisoformat(expiry) + timedelta(days=1)).isoformat())
                published_at = None
                if released:
                    start = datetime.fromisoformat(released)
                    if start.tzinfo is None:
                        start = start.replace(tzinfo=china_now.tzinfo)
                    if start > china_now:
                        continue
                    published_at = int(start.timestamp())
            except (TypeError, ValueError):
                continue
            for value in array(entry.get("codes"), step):
                if isinstance(value, str):
                    code = value.strip()
                    if valid_code("hk4e_cn", code):
                        codes.setdefault(code.upper(), CollectedCode(
                            code, "github", expires_at, title.strip()[:160],
                            str(entry.get("content") or "")[:2000], published_at))
        return list(codes.values())

    def genshin_painter_acts(self, now):
        step = "原神官方前瞻动态"
        failures = []
        for uid in GENSHIN_PUBLISHERS:
            try:
                result, _ = self.request(step, "GET", f"{BBS}/painter/api/user_instant/list",
                                         query={"offset": 0, "size": 20, "uid": uid})
                posts = array(data(result, step).get("list"), step)
            except APIError as exc:
                failures.append(exc)
                continue
            acts = []
            for item in posts:
                wrapper = obj(item, step).get("post")
                post = wrapper.get("post") if isinstance(wrapper, dict) else None
                if not isinstance(post, dict) or "前瞻" not in str(post.get("subject", "")):
                    continue
                if not recent_post(post, now):
                    continue
                acts.extend(post_live_ids(post))
            if acts:
                return acts
        if len(failures) == len(GENSHIN_PUBLISHERS):
            raise failures[0]
        return []

    def live_codes(self, game, now):
        report = self.live_codes_report(game, now)
        if not report["codes"] and report["source_errors"]:
            raise APIError(f"{game.name}前瞻兑换码", report["source_errors"][0])
        return report["codes"]

    def live_codes_report(self, game, now):
        step = f"{game.name}前瞻兑换码"
        errors, successes = [], []
        is_genshin = game.gid == 2
        acts = {}

        def failed(source, exc):
            fields = []
            if isinstance(exc, APIError):
                if type(exc.http_status) is int:
                    fields.append(f"HTTP {exc.http_status}")
                if type(exc.retcode) is int:
                    fields.append(f"业务码 {exc.retcode}")
                if exc.code == "网络连接失败":
                    fields.append(exc.code)
            errors.append(source + "：" + (" ".join(fields) or "请求或解析失败"))

        def navigation():
            result, _ = self.request(step, "GET", f"{BBS}/apihub/api/home/new",
                                     headers={"x-rpc-client_type": "2"}, query={"gids": game.gid})
            for entry in array(data(result, step).get("navigator"), step):
                act = live_id(str(obj(entry, step).get("app_path") or ""))
                if act:
                    yield act

        def official():
            result, _ = self.request(step, "GET", f"{BBS}/post/wapi/userPost",
                                     headers={"Referer": "https://www.miyoushe.com/"},
                                     query={"uid": game.streamer, "size": 20})
            for item in array(data(result, step).get("list"), step):
                post = obj(obj(item, step).get("post"), step)
                if recent_post(post, now):
                    yield from post_live_ids(post)

        sources = [("首页导航", navigation), ("官方帖子", official)]
        if is_genshin:
            sources.insert(0, ("原神画报", lambda: self.genshin_painter_acts(now)))
        for source, discover in sources:
            try:
                found = False
                for act in discover():
                    acts[act] = None
                    found = True
                if not found:
                    successes.append(source)
            except Exception as exc:
                failed(source, exc)
        codes = {}
        for index, act in enumerate(list(acts)[:3], 1):
            source = f"活动{index}"
            try:
                for item in self._live_items(game, step, act, now):
                    codes.setdefault(item.value.upper(), item)
                successes.append(source)
            except Exception as exc:
                failed(source, exc)
        return dict(codes=list(codes.values()), source_errors=errors, successful_sources=successes)

    def _live_items(self, game, step, act, now):
        rows = self.live_code_rows(game, step, act, now)
        for row in rows:
            entry = obj(row, step)
            code = str(entry.get("code") or "").strip()
            ready_value = entry.get("to_get_time")
            ready = 0 if ready_value in (None, "", 0, "0") else live_time(ready_value)
            remain = str(entry.get("remain") or "0")
            expiry = next((parsed for key in ("expire_time", "expire", "end_time")
                           if (parsed := live_time(entry.get(key))) is not None), None)
            if (valid_code("hk4e_cn" if game.gid == 2 else "", code)
                    and ready is not None and ready <= now
                    and remain.isdecimal() and int(remain) == 0
                    and (expiry is None or expiry > now)):
                yield CollectedCode(code, "miyoushe", expiry)

    def live_code_rows(self, game, step, act, now):
        headers = {"x-rpc-act_id": act}
        result, _ = self.request(step, "GET", f"{LIVE}/index", headers=headers)
        if result["retcode"] != 0 and result.get("message") in ("活动已结束", "活动已关闭"):
            # Official posts can still link to a closed activity.
            return []
        details = data(result, step)
        streamer = details.get("streamer")
        if not isinstance(streamer, dict) or str(streamer.get("aid")) != game.streamer:
            return []
        live = obj(details.get("live"), step)
        start = live_time(live.get("start"))
        if start is not None and not now - LIVE_LOOKBACK <= start <= now:
            return []
        query = {"version": str(live.get("code_ver", "")), "time": now}
        if game.gid == 2:
            try:
                result, _ = self.request(step, "GET", f"{LIVE_STATIC}/refreshCode", headers=headers, query=query)
                return array(data(result, step).get("code_list"), step)
            except APIError:
                pass
        result, _ = self.request(step, "GET", f"{LIVE}/refreshCode", headers=headers, query=query)
        return array(data(result, step).get("code_list"), step)


def live_time(value):
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    text = str(value).strip()
    if text.isascii() and text.isdecimal():
        if len(text) == 10:
            return int(text)
        if len(text) == 13:
            return int(text) // 1000
        return None
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=CHINA_ZONE)
        return int(parsed.timestamp())
    except (ValueError, OverflowError, OSError):
        return None


def recent_post(post, now):
    created = live_time(post.get("created_at"))
    return created is not None and now - LIVE_LOOKBACK <= created <= now + 60


def post_live_ids(post):
    for key in ("structured_content", "content"):
        value = unescape(str(post.get(key) or "")).replace("\\/", "/")
        for link in re.findall(r'https://webstatic\.(?:mihoyo|miyoushe)\.com/bbs/event/live/[^\s"<\\]+', value):
            act = live_id(link)
            if act:
                yield act

def redeem_supported(role):
    biz, region, _ = role
    game = GAMES[biz]
    return not game.regions or region in game.regions


def live_id(url):
    try:
        link = urlsplit(url)
    except ValueError:
        return None
    if (link.scheme == "https" and link.hostname in {"webstatic.mihoyo.com", "webstatic.miyoushe.com"}
            and link.path.startswith("/bbs/event/live/")):
        act = parse_qs(link.query).get("act_id", [""])[0]
        if IDENTIFIER.fullmatch(act):
            return act
    return None
