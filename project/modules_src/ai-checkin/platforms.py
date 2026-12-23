import hashlib
import hmac
import json
import re
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

from .platform_http import (AUTH_HOSTS, PlatformError, as_datetime, b64, business, first,
                            iso, jwt, numeric, obj, object_json, required_list, result, validate_url)


BEIJING = timezone(timedelta(hours=8))


def day_at(seconds=None):
    return datetime.fromtimestamp(time.time() if seconds is None else seconds, BEIJING).date().isoformat()


def epoch(value):
    date = as_datetime(value)
    return date.timestamp() if date else None


def is_live(value):
    deadline = epoch(value)
    return deadline is None or deadline > time.time()


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def confirm(state, amount, *, already=False):
    for attempt in range(3):
        if attempt:
            time.sleep(0.75)
        if state()["checked"]:
            return result("already" if already else "success", "平台已确认领取",
                          amount if not already and amount is not None and amount >= 0 else None)
    return result("pending", "领取已提交，等待平台确认")


def quota(parts, remaining=None, **extra):
    return dict(parts=parts, remaining=remaining, sampledAt=iso(), **extra)


def summed(parts):
    return sum(part["remaining"] for part in parts) if parts else None


def flag_state(value):
    if type(value) not in (bool, int) or value not in (False, True):
        raise PlatformError("FORMAT", "无法识别平台签到状态")
    return dict(checked=bool(value), claimable=not value)


def variant(ident, label, auth, claim):
    return dict(id=ident, label=label, onlineAuth=auth, canClaim=claim)


class Qoder:
    variants = [variant("cn", "Qoder 国内", True, False), variant("intl", "Qoder 国际", False, False)]

    def __init__(self, http):
        self.http = http

    def request(self, cred, path):
        base = "https://openapi.qoder.sh" if cred["variant"] == "intl" else "https://openapi.qoder.com.cn"
        return business(self.http.get_json(base + path, headers={
            "Authorization": "Bearer " + cred["token"], "Cosy-ClientType": "10",
            "Accept": "application/json", "User-Agent": "Qoder"}))

    def verify(self, cred):
        user = self.request(cred, "/api/v1/userinfo")
        uid = str(first(user.get("id"), user.get("userId"), user.get("uid"), ""))
        claims = jwt(cred["token"])
        if not uid or ("sub" in claims and str(claims["sub"]) != uid):
            raise PlatformError("IDENTITY_MISMATCH", "Qoder 授权与账号不一致")
        return dict(uid=uid, name=first(user.get("name"), user.get("nickname")),
                    expiresAt=iso(claims["exp"]) if numeric(claims.get("exp")) is not None else cred.get("expiresAt"))

    def quota(self, cred):
        data = self.request(cred, "/api/v2/quota/usage")
        parts = []
        for key, name in (("userQuota", "套餐额度"), ("addOnQuota", "附加额度"), ("orgResourcePackage", "组织资源包")):
            item = obj(data.get(key))
            remaining = numeric(item.get("remaining"))
            expires = iso(first(item.get("expiresAt"), data.get("expiresAt"))) if first(
                item.get("expiresAt"), data.get("expiresAt")) is not None else None
            if remaining is not None and is_live(expires):
                parts.append(dict(id=key, name=name, remaining=remaining, expiresAt=expires,
                                  total=numeric(item.get("total")), used=numeric(item.get("used"))))
        return quota(parts, summed(parts))

    def auth_start(self, _variant):
        verifier, nonce = secrets.token_urlsafe(32), str(uuid.uuid4())
        url = "https://qoder.cn/device/selectAccounts?" + urlencode(dict(
            challenge=b64(hashlib.sha256(verifier.encode()).digest()), challenge_method="S256",
            nonce=nonce, machine_id=str(uuid.uuid4())))
        return url, dict(verifier=verifier, nonce=nonce)

    def auth_poll(self, flow):
        response = self.http.response("https://openapi.qoder.com.cn/api/v1/deviceToken/poll?" +
                                      urlencode(flow | {"challenge_method": "S256"}))
        if response.status_code in (202, 404):
            return None
        if not response.is_success:
            raise PlatformError("AUTH_EXPIRED", "Qoder 授权已过期")
        data = object_json(response)
        if not isinstance(data.get("token"), str) or not data["token"]:
            raise PlatformError("FORMAT", "Qoder 授权响应缺少令牌")
        cred = dict(provider="qoder", variant="cn", token=data["token"])
        identity = self.verify(cred)
        if "user_id" in data and str(data["user_id"]) != identity["uid"]:
            raise PlatformError("IDENTITY_MISMATCH", "Qoder 授权身份不一致")
        return cred | identity | {"expiresAt": (iso(data["expires_at"]) if data.get("expires_at")
                                               else identity["expiresAt"])}


class Trae:
    variants = [variant("default", "Trae 国内", False, True)]
    base = "https://api.trae.cn"
    check_path = "/trae/api/v2/ug/checkin_credits/"

    def __init__(self, http):
        self.http = http

    def request(self, cred, path, **body):
        claimed_uid = obj(jwt(cred["token"]).get("data")).get("id")
        if not cred.get("deviceId") or (claimed_uid is not None and str(claimed_uid) != cred["uid"]):
            raise PlatformError("IDENTITY_MISMATCH", "Trae 授权与设备或账号不一致")
        raw = self.http.get_json(self.base + path, "POST", headers={
            "Authorization": "Cloud-IDE-JWT " + cred["token"], "x-device-id": cred["deviceId"],
            "x-user-region": "CN", "x-lscbd-platform": "windows", "User-Agent": "Trae"},
            json={"req_source": 1} | body)
        if str(raw.get("code")) == "9095":
            raise PlatformError("DEVICE_ALREADY", "Trae 当前设备今日已签到，需核实该账号")
        return business(raw)

    def state(self, cred):
        data = self.request(cred, self.check_path + "status")
        return flag_state(first(data.get("checked_in"), data.get("today_checked_in"))) | {
            "reward": numeric(first(data.get("credits"), data.get("extra_credits")))}

    def verify(self, cred):
        self.state(cred)
        claims = jwt(cred["token"])
        return dict(uid=cred["uid"], name=cred.get("name"),
                    expiresAt=iso(claims["exp"]) if numeric(claims.get("exp")) is not None else cred.get("expiresAt"))

    def claim(self, cred, state, _journal):
        try:
            data = self.request(cred, self.check_path + "claim")
        except PlatformError as exc:
            if exc.code == "DEVICE_ALREADY":
                return result("pending", str(exc))
            raise
        amount = first(numeric(first(data.get("credits"), data.get("credit"), data.get("today_credit"))), state.get("reward"))
        return confirm(lambda: self.state(cred), amount)

    def quota(self, cred):
        data = self.request(cred, "/trae/api/v2/pay/ide_user_ent_usage", require_usage=True, req_source=2)
        parts, grants = [], {}
        for item in data.get("user_entitlement_pack_list") or []:
            base = obj(item.get("entitlement_base_info"))
            extra = obj(obj(base.get("product_extra")).get("package_extra"))
            total = numeric(obj(base.get("quota")).get("credits_limit"))
            used = numeric(obj(item.get("usage")).get("credits_amount"))
            expires = first(item.get("expire_time"), base.get("end_time"))
            if not is_live(expires):
                continue
            label = item.get("group_name") or item.get("display_desc") or "积分包"
            start = epoch(base.get("start_time"))
            if (extra.get("package_source_type") == 9 and start is not None and start <= time.time()
                    and total is not None and total >= 0
                    and any(re.search(r"签到|check.?in", str(value), re.I) for value in
                            (item.get("group_name"), item.get("display_desc"), extra.get("package_name")))):
                day = day_at(start)
                grants[day] = grants.get(day, 0) + total
            if total is not None and used is not None:
                parts.append(dict(id=str(first(item.get("id"), item.get("entitlement_pack_id"), base.get("id"), "")),
                                  name=str(label), total=total, used=used, remaining=max(0, total - used),
                                  expiresAt=iso(expires) if expires is not None else None))
        summary = obj(data.get("usage_summary"))
        total, used = numeric(summary.get("total_amount")), numeric(summary.get("consumed_amount"))
        extra = {"checkinGrants": [dict(day=day, amount=amount) for day, amount in sorted(grants.items())]} if grants else {}
        if day_at() in grants:
            extra["checkinIncome"] = dict(day=day_at(), amount=grants[day_at()])
        return quota(parts, max(0, total - used) if total is not None and used is not None else summed(parts), **extra)


class MiniMax:
    variants = [variant("default", "MiniMax Code", True, True)]
    suffix = "?timezone_offset=28800&is_desktop=1&client=desktop"

    def __init__(self, http):
        self.http = http

    def request(self, cred, path, method="GET", **kwargs):
        raw = self.http.get_json("https://agent.minimax.cn" + path, method,
                                 headers={"Authorization": "Bearer " + cred["token"],
                                          "Content-Type": "application/json"}, **kwargs)
        if obj(raw.get("base_resp")).get("status_code") != 0:
            raise PlatformError("BUSINESS_REJECTED", "MiniMax 未确认操作，请检查授权或活动状态")
        return raw

    def verify(self, cred):
        data = self.request(cred, "/matrix/api/v1/user/profile")
        if not data.get("user_id"):
            raise PlatformError("FORMAT", "MiniMax 未返回账号标识")
        return dict(uid=str(data["user_id"]), name=data.get("user_name") or "MiniMax Code",
                    expiresAt=cred.get("expiresAt"))

    def quota(self, cred):
        data = self.request(cred, "/matrix/api/v1/commerce/get_membership_info", "POST", json={})
        remaining = numeric(first(obj(data.get("op_credit_summary")).get("total_remaining_amount"),
                                  data.get("total_remains_credit")))
        if remaining is None:
            raise PlatformError("FORMAT", "无法识别 MiniMax 积分余额")
        return quota([], remaining)

    def state(self, cred):
        raw = self.request(cred, "/minimax-cloud/api/v1/signin/status" + self.suffix)
        today = next((obj(day) for day in obj(raw.get("data")).get("days", [])
                      if obj(day).get("is_today") is True), {})
        status = today.get("status")
        if type(status) is not int or status not in (1, 2, 3, 4):
            raise PlatformError("FORMAT", "无法识别 MiniMax 今日签到状态")
        return dict(checked=status == 3, claimable=status == 2)

    def claim(self, cred, _state, _journal):
        raw = self.request(cred, "/minimax-cloud/api/v1/signin/claim" + self.suffix, "POST")
        data = obj(raw.get("data"))
        status = data.get("claim_result")
        if type(status) is not int or status not in (1, 2):
            return result("pending", "请求已提交，尚未获得明确领取结果")
        return confirm(lambda: self.state(cred), numeric(data.get("points")), already=status == 2)

    def form(self, path, fields):
        response = self.http.response("https://account.minimax.cn" + path, "POST", data=fields)
        return response, object_json(response)

    def auth_start(self, _variant):
        verifier = secrets.token_urlsafe(32)
        response, data = self.form("/oauth2/device/code", dict(
            client_id="mcode-public", scope="agent.default", audience="agent-backend",
            code_challenge=b64(hashlib.sha256(verifier.encode()).digest()), code_challenge_method="S256"))
        if not response.is_success or not data.get("device_code") or not data.get("verification_uri_complete"):
            raise PlatformError("AUTH_EXPIRED", "MiniMax 登录初始化失败")
        return data["verification_uri_complete"], dict(verifier=verifier, device_code=data["device_code"],
                                                        interval=max(3, numeric(data.get("interval")) or 3))

    def auth_poll(self, flow):
        response, data = self.form("/oauth2/token", dict(grant_type="urn:ietf:params:oauth:grant-type:device_code",
                                   client_id="mcode-public", device_code=flow["device_code"], code_verifier=flow["verifier"]))
        if response.status_code == 400 and data.get("error") in ("authorization_pending", "slow_down"):
            if data["error"] == "slow_down":
                flow["interval"] += 5
            return None
        if not response.is_success or not isinstance(data.get("access_token"), str) or not data["access_token"]:
            raise PlatformError("AUTH_EXPIRED", "MiniMax 授权失败或超时")
        cred = dict(provider="minimax", variant="default", token=data["access_token"],
                    refreshToken=data.get("refresh_token"),
                    expiresAt=iso(time.time() + (numeric(data.get("expires_in")) or 3600)))
        return cred | self.verify(cred)


class WorkBuddy:
    variants = [variant("default", "WorkBuddy 国内", True, True),
                variant("intl", "WorkBuddy AI 国际", False, True)]
    cn_hosts = {"www.codebuddy.cn", "codebuddy.cn", "www.workbuddy.cn", "copilot.tencent.com"}
    intl_hosts = {"www.workbuddy.ai", "www.codebuddy.ai", "workbuddy.cc"}

    def __init__(self, http):
        self.http = http

    def host(self, cred):
        claims = jwt(cred["token"])
        if ("sub" in claims and str(claims["sub"]) != cred["uid"]) or not cred["token"]:
            raise PlatformError("IDENTITY_MISMATCH", "WorkBuddy 授权与账号不一致")
        if cred.get("expiresAt") and (epoch(cred["expiresAt"]) or 0) <= time.time():
            raise PlatformError("AUTH_EXPIRED", "WorkBuddy 授权已过期")
        if cred["variant"] == "intl":
            issuer = validate_url(claims.get("iss", ""), self.intl_hosts)
            host = cred.get("domain") or issuer.hostname
            if host not in self.intl_hosts or str(claims.get("sub", "")) != cred["uid"]:
                raise PlatformError("IDENTITY_MISMATCH", "WorkBuddy AI 授权或区域不一致")
            if (numeric(claims.get("exp")) or 0) <= time.time():
                raise PlatformError("AUTH_EXPIRED", "WorkBuddy AI 授权已过期")
        else:
            host = cred.get("domain") or "www.codebuddy.cn"
            if host not in self.cn_hosts:
                raise PlatformError("IDENTITY_MISMATCH", "WorkBuddy 区域不一致")
            if host == "codebuddy.cn":
                host = "www.codebuddy.cn"
        return host

    def request(self, cred, path, method="POST"):
        host = self.host(cred)
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + cred["token"],
                   "X-User-Id": cred["uid"], "X-Domain": cred.get("domain") or host, "X-Product": "SaaS"}
        if cred.get("enterpriseId"):
            enterprise = str(cred["enterpriseId"])
            headers.update({"X-Enterprise-Id": enterprise, "X-Tenant-Id": enterprise})
        target = "www.codebuddy.cn" if method == "GET" and cred["variant"] == "default" else host
        data = self.http.get_json(f"https://{target}{path}", method, headers=headers,
                                  json={} if method == "POST" else None)
        code = str(data.get("code", ""))
        if code == "12153" or cred["variant"] == "intl" and code in ("401", "40100"):
            raise PlatformError("AUTH_EXPIRED", "WorkBuddy 会话失效")
        if cred["variant"] == "intl" and (code != "0" or not isinstance(data.get("data"), dict)):
            raise PlatformError("BUSINESS_REJECTED", "WorkBuddy AI 未确认操作，请检查官方使用条件")
        return business(data)

    def verify(self, cred):
        data = self.request(cred, "/v2/plugin/login/account", "GET")
        if str(data.get("uid", "")) != cred["uid"]:
            raise PlatformError("IDENTITY_MISMATCH", "WorkBuddy 服务端账号身份不一致")
        expires = jwt(cred["token"]).get("exp") if cred["variant"] == "intl" else None
        return dict(uid=cred["uid"], name=first(data.get("nickname"), data.get("name"), cred.get("name")),
                    expiresAt=iso(expires) if expires is not None else cred.get("expiresAt"))

    def state(self, cred):
        if cred["variant"] == "intl":
            self.verify(cred)
            data = self.request(cred, "/billing/meter/checkin-activity-status")
            checked, active = data.get("today_checked_in"), data.get("active")
            if type(checked) is not bool or type(active) is not bool:
                raise PlatformError("FORMAT", "WorkBuddy AI 签到状态不明确")
            manual = not checked and (data.get("task_completed") is False or data.get("eligible") is False)
            return dict(checked=checked, claimable=active and not checked and not manual, requiresManual=manual)
        data = self.request(cred, "/v2/billing/meter/checkin-activity-status")
        if data.get("active") is False:
            return dict(checked=False, claimable=False)
        return flag_state(first(data.get("today_checked_in"), data.get("checked_in")))

    def claim(self, cred, _state, _journal):
        try:
            data = self.request(cred, "/v2/billing/meter/daily-checkin")
            amount = numeric(first(data.get("credits"), data.get("credit"), data.get("today_credit"),
                                   data.get("reward"), data.get("amount")))
            if cred["variant"] == "intl":
                return (result("success", "平台已确认领取", amount if amount is not None and amount >= 0 else None)
                        if self.state(cred)["checked"] else result("pending", "领取已提交，等待平台确认"))
            return confirm(lambda: self.state(cred), amount)
        except PlatformError as exc:
            if cred["variant"] != "intl" or exc.code in ("AUTH_EXPIRED", "IDENTITY_MISMATCH"):
                raise
            return result("pending", "平台领取结果未确认，请在官方客户端核实")

    def quota(self, cred):
        international = cred["variant"] == "intl"
        if international:
            self.verify(cred)
        data = self.request(cred, "/v2/billing/meter/get-user-resource")
        parts, incomplete = [], False
        for item in required_list(obj(obj(data.get("Response")).get("Data")).get("Accounts")):
            if not isinstance(item, dict):
                incomplete = True
                continue
            end, deduction = epoch(item.get("CycleEndTime")), epoch(item.get("DeductionEndTime"))
            recurring = end is not None and deduction is not None and deduction - end > 172800
            expires = end if recurring else deduction
            if expires is not None and expires <= time.time():
                continue
            kind = "CycleCapacity" if recurring else "Capacity"
            fields = {key: numeric(first(item.get(kind + suffix + "Precise"), item.get(kind + suffix)))
                      for key, suffix in (("remaining", "Remain"), ("total", "Size"), ("used", "Used"))}
            if fields["remaining"] is None or fields["remaining"] < 0:
                incomplete = True
                continue
            parts.append(dict(id=str(first(item.get("AccountId"), item.get("ResourceId"), item.get("PackageId"),
                                           f"untracked:{len(parts)}")),
                              name=str(first(item.get("PackageName"), item.get("SubProductName"), "积分包"))[:100],
                              expiresAt=iso(expires) if expires is not None else None,
                              **{key: value if value is not None and value >= 0 else None for key, value in fields.items()}))
        return quota(parts, None if international and incomplete else summed(parts))

    def auth_start(self, _variant):
        data = business(self.http.get_json("https://www.codebuddy.cn/v2/plugin/auth/state?platform=WorkBuddy",
                            "POST", headers={"X-No-Authorization": "true", "X-No-User-Id": "true"}, json={}))
        if not data.get("state") or not data.get("authUrl"):
            raise PlatformError("FORMAT", "平台未返回授权页面")
        return data["authUrl"], {"state": data["state"]}

    def auth_poll(self, flow):
        suffix = "?" + urlencode({"state": flow["state"]})
        raw = self.http.get_json("https://www.codebuddy.cn/v2/plugin/auth/token" + suffix,
                                 headers={"X-No-Authorization": "true"})
        if str(raw.get("code")) == "11217":
            return None
        data = business(raw)
        token = data.get("accessToken")
        if not isinstance(token, str) or not token:
            raise PlatformError("FORMAT", "授权响应缺少令牌")
        claims = jwt(token)
        raw = self.http.get_json("https://www.codebuddy.cn/v2/plugin/login/account" + suffix,
                                 headers={"Authorization": "Bearer " + token, "X-No-User-Id": "true"})
        if str(raw.get("code")) == "12151":
            return None
        user = business(raw)
        uid = str(user.get("uid") or "")
        if not uid or ("sub" in claims and str(claims["sub"]) != uid):
            raise PlatformError("IDENTITY_MISMATCH", "授权身份无法确认")
        return dict(provider="workbuddy", variant="default", uid=uid, token=token,
                    name=first(user.get("nickname"), user.get("name"), "WorkBuddy 账号"),
                    expiresAt=iso(claims["exp"]) if numeric(claims.get("exp")) is not None else None,
                    domain=data.get("domain") or "www.codebuddy.cn", enterpriseId=user.get("enterpriseId"),
                    refreshToken=data.get("refreshToken"))


def sign_codearts(cred, url, method, body="", now=None):
    key = obj(cred.get("codearts"))
    if not key.get("accessKey") or not key.get("secretKey"):
        raise PlatformError("AUTH_EXPIRED", "码道授权不完整，请重新导入 AK/SK")
    target = urlsplit(url)
    now = now or datetime.now(timezone.utc)
    headers = {"content-type": "application/json", "host": target.netloc,
               "x-sdk-date": now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
               "app-id": "CodeAgent3.0", "agent-type": "PromptCenter", "plugin-name": "codemate_vscode",
               "plugin-version": "26.9.902", "ide-name": "VSCode", "ide-version": "26.9.902",
               "x-ot-client-type": "IDE"}
    if key.get("securityToken"):
        headers["x-security-token"] = key["securityToken"]
    names = ";".join(sorted(headers))
    uri = "/".join(quote(unquote(part), safe="") for part in target.path.split("/"))
    uri = uri if uri.endswith("/") else uri + "/"
    query = "&".join(f"{quote(k, safe='')}={quote(v, safe='')}"
                     for k, v in sorted(parse_qsl(target.query, keep_blank_values=True)))
    canonical_headers = "".join(f"{k}:{headers[k].strip()}\n" for k in sorted(headers))
    canonical = "\n".join((method, uri, query, canonical_headers, names, digest(body)))
    signature = hmac.new(key["secretKey"].encode(),
                         "\n".join(("SDK-HMAC-SHA256", headers["x-sdk-date"], digest(canonical))).encode(),
                         hashlib.sha256).hexdigest()
    return headers | {"Authorization": f"SDK-HMAC-SHA256 Access={key['accessKey']}, SignedHeaders={names}, Signature={signature}"}


class CodeArts:
    variants = [variant("agent", "CodeArts Agent/IDE", False, True)]

    def __init__(self, http):
        self.http = http

    def request(self, cred, path, data=None, *, identity=False):
        base = "https://sts.cn-north-4.myhuaweicloud.com" if identity else "https://snap-access.cn-north-4.myhuaweicloud.com"
        url = base + path
        method = "GET" if data is None else "POST"
        body = "" if data is None else json.dumps(data, separators=(",", ":"), ensure_ascii=False)
        return business(self.http.get_json(url, method, headers=sign_codearts(cred, url, method, body),
                                           content=body.encode() if body else None))

    @staticmethod
    def eligible(campaign):
        extra = obj(campaign.get("extra"))
        start = epoch(extra.get("startTime"))
        return (campaign.get("type") == "USER_LOGIN" and campaign.get("campaignId")
                and extra.get("triggerMode") in (None, "", "MANUAL_CLAIM")
                and (start is None or start <= time.time()) and is_live(extra.get("endTime")))

    def verify(self, cred):
        data = self.request(cred, "/v5/caller-identity", identity=True)
        user = obj(data.get("user"))
        uid = first(user.get("id"), data.get("principal_id"))
        if not isinstance(uid, str) or not uid.strip() or uid != cred["uid"]:
            raise PlatformError("IDENTITY_MISMATCH", "码道授权与账号不一致")
        return dict(uid=uid, name=user.get("name") or "华为云码道", expiresAt=cred.get("expiresAt"))

    def state(self, cred):
        data = self.request(cred, "/v1/ops/delivery?channel=IDE")
        campaigns = [item for item in required_list(data.get("items")) if self.eligible(obj(item))]
        return dict(campaigns=campaigns, checked=bool(campaigns) and all(
            item.get("status") in ("CONFIRMED", "CONSUMED") for item in campaigns),
            claimable=any(item.get("status") == "ELIGIBLE" and item.get("claimable") is True for item in campaigns))

    def claim(self, cred, state, journal):
        submitted, targets = {}, set()
        day = day_at()
        attempts = {}
        for campaign in state["campaigns"]:
            if day_at() != day:
                break
            if not self.eligible(campaign):
                continue
            ident = campaign["campaignId"]
            if campaign.get("status") == "ELIGIBLE" and campaign.get("claimable") is True:
                attempts[str(ident)] = False
                journal.save({"day": day, "confirmAttempts": attempts})
                data = self.request(cred, "/v1/ops/claim", dict(
                    campaignId=ident, channel="IDE", idempotentKey=digest(f"{cred['uid']}:{day}:{ident}")))
                amount = numeric(first(data.get("amount"), data.get("benefitAmount")))
                submitted[str(ident)] = amount if amount is not None and amount >= 0 else None
            elif campaign.get("status") != "CLAIMED":
                continue
            targets.add(str(ident))
            attempts[str(ident)] = True
            journal.save({"day": day, "confirmAttempts": attempts})
            self.request(cred, "/v1/ops/confirm", {"campaignId": ident})
        if not targets:
            return result("no-activity", "当前没有可领取的每日活动")
        after = self.state(cred)
        granted = [item for item in after["campaigns"] if item.get("status") in ("CONFIRMED", "CONSUMED")]
        if targets - {str(item["campaignId"]) for item in granted}:
            return result("pending", "领取已提交，尚待平台确认")
        if after["claimable"] or not submitted:
            return result("already", "已确认此前领取结果")
        for ident, amount in submitted.items():
            if amount is None:
                matches = [item for item in granted if str(item["campaignId"]) == ident]
                if len(matches) == 1 and matches[0].get("benefitUnit") == "CREDIT":
                    value = numeric(matches[0].get("benefitAmount"))
                    submitted[ident] = value if value is not None and value >= 0 else None
        amount = sum(submitted.values()) if all(value is not None for value in submitted.values()) else None
        return result("success", "平台已确认领取", amount)

    def verify_pending(self, cred, journal):
        record = obj(journal.get())
        attempts = obj(record.get("confirmAttempts"))
        state = self.state(cred)
        if not attempts:
            return state["checked"]
        refreshed = False
        if record.get("day") == day_at():
            for campaign in state["campaigns"]:
                ident = str(campaign["campaignId"])
                if attempts.get(ident) is False and campaign.get("status") == "CLAIMED":
                    attempts[ident] = True
                    journal.save(record)
                    self.request(cred, "/v1/ops/confirm", {"campaignId": campaign["campaignId"]})
                    refreshed = True
        if refreshed:
            state = self.state(cred)
        return attempts.keys() <= {str(item["campaignId"]) for item in state["campaigns"]
                                  if item.get("status") in ("CONFIRMED", "CONSUMED")}

    def quota(self, cred):
        data = self.request(cred, "/snap-manager/v1/statistics/plugin")
        metric = next((item for item in required_list(data.get("metrics"))
                       if obj(item).get("name") == "usageTotalPackageCredit"), None)
        if metric is None:
            return quota([])
        total, used = numeric(metric.get("package_credit_amount")), numeric(metric.get("package_credit_used"))
        remaining = numeric(metric.get("package_credit_remain"))
        if remaining is None and total is not None and used is not None:
            remaining = max(0, total - used)
        if remaining is None:
            raise PlatformError("FORMAT", "码道未返回积分余额")
        return quota([], remaining)


class ZCode:
    variants = [variant("default", "ZCode 智谱国内", False, True)]
    origin = "https://zcode.z.ai"
    identity_url = "https://bigmodel.cn/api/biz/customer/getCustomerInfo"

    def __init__(self, http):
        self.http = http

    @staticmethod
    def session(cred):
        auth = obj(cred.get("zcode"))
        if (cred.get("provider") != "zcode" or not cred.get("token") or not auth.get("oauthToken")
                or not auth.get("deviceMid") or not re.fullmatch(r"\d+\.\d+\.\d+(?:\.\d+)?", str(auth.get("version", "")))):
            raise PlatformError("FORMAT", "ZCode 会话格式无效，请重新导入")
        if not is_live(cred.get("expiresAt")):
            raise PlatformError("AUTH_EXPIRED", "ZCode 授权已过期")
        claims = jwt(cred["token"])
        ident = first(claims.get("user_id"), claims.get("sub"))
        if ident is not None and str(ident) != cred["uid"]:
            raise PlatformError("IDENTITY_MISMATCH", "ZCode 业务授权与登录身份不一致")
        return auth

    @staticmethod
    def envelope(raw):
        if type(raw.get("code")) is not int or raw["code"] != 0 or not isinstance(raw.get("data"), dict):
            raise PlatformError("FORMAT", "ZCode 活动响应未通过验证")
        return raw["data"]

    def request(self, cred, path, body=None):
        session = self.session(cred)
        return self.envelope(self.http.get_json(self.origin + path, "GET" if body is None else "POST", headers={
            "Authorization": "Bearer " + cred["token"], "Content-Type": "application/json",
            "X-Device-Mid": session["deviceMid"], "X-ZCode-App-Version": session["version"],
            "X-Platform": "windows", "X-Client-Language": "zh-CN"}, json=body))

    def verify(self, cred):
        session = self.session(cred)
        raw = self.http.get_json(self.identity_url, headers={"Authorization": session["oauthToken"],
                                                              "Content-Type": "application/json"})
        data = obj(raw.get("data"))
        if raw.get("code") not in (0, "0", 200, "200") or data.get("customerNumber") != cred["uid"]:
            raise PlatformError("IDENTITY_MISMATCH", "ZCode 国内身份查询不匹配")
        expires = jwt(cred["token"]).get("exp")
        return dict(uid=cred["uid"], name=first(cred.get("name"), data.get("customerName")),
                    expiresAt=iso(expires) if expires is not None else cred.get("expiresAt"))

    def balance(self, cred):
        data = self.request(cred, "/api/v1/zcode-plan/billing/balance?app_version=" + self.session(cred)["version"])
        required_list(data.get("plans"))
        required_list(data.get("balances"))
        return data

    @staticmethod
    def plan_key(ident, pairs):
        return digest(json.dumps([ident, sorted(pairs)], ensure_ascii=False, separators=(",", ":")))

    @staticmethod
    def pairs(entitlements, *, validate=False):
        if not isinstance(entitlements, list) or not 1 <= len(entitlements) <= 32:
            return None
        parts = []
        for item in entitlements:
            item = obj(item)
            key, start = item.get("entitlement_id"), item.get("effective_at")
            if not isinstance(key, str) or not 1 <= len(key) <= 256 or type(start) is not int or not 0 < start <= 2**53 - 1:
                return None
            if validate:
                amount = item.get("grant_units")
                if (item.get("meter") != "model_usage" or item.get("unit_type") != "token"
                        or item.get("period") != "one_time" or type(amount) not in (int, float)
                        or numeric(amount) is None or amount < 0 or start > time.time()):
                    return None
            parts.append((key, start))
        return parts if len({key for key, _ in parts}) == len(parts) else None

    def discover(self, cred):
        self.verify(cred)
        preview = self.request(cred, "/api/v1/zcode-plan/billing/preview?platform=windows&app_version=" +
                               self.session(cred)["version"])
        marketing = self.request(cred, "/api/v1/marketing/touch?seq=0")
        marketing_ids = set()

        def visit(item, depth):
            if depth > 10 or not isinstance(item, (dict, list)):
                return
            if isinstance(item, dict) and item.get("type") == "claim_zcode_plan":
                plan_id = obj(item.get("args")).get("plan_id")
                if isinstance(plan_id, str):
                    marketing_ids.add(plan_id)
            for value in list(item.values() if isinstance(item, dict) else item)[:64]:
                visit(value, depth + 1)

        for item in required_list(marketing.get("deliveries"))[:100]:
            visit(item, 0)
        plans, manual = {}, False
        for item in required_list(preview.get("plans"))[:100]:
            item = obj(item)
            ident, name = item.get("plan_id"), item.get("name", "")
            pairs = self.pairs(item.get("entitlements"), validate=True)
            if (not isinstance(ident, str) or not 1 <= len(ident) <= 256 or not pairs
                    or not isinstance(name, str) or len(name) > 200
                    or any(item.get(key) is not None for key in (
                        "price", "amount", "payment", "subscription", "invitation_code", "conditions"))
                    or item.get("requires_captcha") is True or item.get("claimable") is False):
                manual = True
                continue
            key = self.plan_key(ident, pairs)
            if ident in plans and plans[ident] != key:
                raise PlatformError("FORMAT", "ZCode 活动周期冲突")
            plans[ident] = key
        return plans, manual or bool(marketing_ids - plans.keys())

    def correlate(self, plans, entry):
        candidates = []
        for item in plans:
            item = obj(item)
            instance = item.get("user_plan_id")
            if (item.get("plan_id") != entry["planId"] or item.get("status") != "active"
                    or not isinstance(instance, str) or not 1 <= len(instance) <= 256
                    or instance in entry.get("beforeUserPlanIds", [])):
                continue
            if entry.get("userPlanId"):
                if instance == entry["userPlanId"]:
                    candidates.append(instance)
                continue
            if not entry.get("submittedAt") or "beforeUserPlanIds" not in entry:
                continue
            anchor = entry.get("beforeServerTime", entry["submittedAt"] / 1000)
            starts = item.get("starts_at")
            if type(starts) not in (int, float) or not anchor - 5 <= starts <= anchor + 120:
                continue
            pairs = self.pairs(item.get("entitlements"))
            if pairs and self.plan_key(item["plan_id"], pairs) == entry["key"]:
                candidates.append(instance)
        return candidates[0] if len(candidates) == 1 else None

    @staticmethod
    def log(journal, cred):
        log = journal.get()
        if log is None:
            return dict(version=1, uid=cred["uid"], entries=[])
        if (obj(log).get("version") != 1 or log.get("uid") != cred["uid"]
                or not isinstance(log.get("entries"), list)):
            raise PlatformError("IDENTITY_MISMATCH", "ZCode 提交记录身份不一致")
        return log

    def resolve(self, log, plans, journal):
        for entry in log["entries"]:
            if not entry["resolved"] and (match := self.correlate(plans, entry)):
                entry.update(userPlanId=match, resolved=True)
                journal.save(log)
        return bool(log["entries"]) and all(entry["resolved"] for entry in log["entries"])

    def state(self, cred):
        plans, manual = self.discover(cred)
        return dict(checked=False, claimable=bool(plans), requiresManual=manual)

    def verify_pending(self, cred, journal):
        log = self.log(journal, cred)
        if not log["entries"]:
            return False
        return self.resolve(log, self.balance(cred)["plans"], journal)

    def claim(self, cred, _state, journal):
        self.verify(cred)
        log = self.log(journal, cred)
        current = self.balance(cred)["plans"]
        if log["entries"] and not self.resolve(log, current, journal):
            return result("pending", "ZCode 原领取结果待核实")
        plans, manual = self.discover(cred)
        day, submitted = day_at(), False
        for ident, key in plans.items():
            if day_at() != day:
                break
            if any(entry["key"] == key or entry["planId"] == ident for entry in log["entries"]):
                continue
            if any(obj(item).get("plan_id") == ident for item in current):
                continue
            config = self.envelope(self.http.get_json(self.origin + "/api/v1/client/configs"))
            if obj(obj(config.get("configs")).get("captcha")).get("enabled") is not False:
                manual = True
                continue
            latest, _ = self.discover(cred)
            if latest.get(ident) != key:
                manual = True
                continue
            before = self.balance(cred)
            if any(obj(item).get("plan_id") == ident for item in before["plans"]):
                continue
            ids = [instance_id for item in before["plans"]
                   if isinstance(instance_id := obj(item).get("user_plan_id"), str) and instance_id]
            if len(set(ids)) != len(ids):
                raise PlatformError("FORMAT", "ZCode 权益实例重复")
            if day_at() != day:
                break
            entry = dict(key=key, planId=ident, day=day, resolved=False,
                         submittedAt=int(time.time() * 1000), beforeUserPlanIds=ids)
            anchor = before.get("server_time")
            if type(anchor) in (int, float) and numeric(anchor) is not None and anchor > 0:
                entry["beforeServerTime"] = anchor
            log["entries"].append(entry)
            journal.save(log)
            try:
                receipt = obj(self.request(cred, "/api/v1/zcode-plan/billing/claim", {"plan_id": ident}).get("plan"))
                if receipt.get("plan_id") == ident and isinstance(receipt.get("user_plan_id"), str):
                    entry["userPlanId"] = receipt["user_plan_id"]
                    journal.save(log)
                after = self.balance(cred)
                if not entry.get("userPlanId") or not self.correlate(after["plans"], entry):
                    return result("pending", "ZCode 领取已提交，等待官方权益确认")
                entry["resolved"] = True
                journal.save(log)
                submitted = True
            except PlatformError:
                return result("pending", "ZCode 领取回执未确认，请在官方客户端核实")
        if submitted:
            return result("success", "ZCode 已确认活动权益，金额未知")
        if manual:
            return result("needs-action", "ZCode 活动条件或验证码需在官方客户端处理")
        return result("already" if plans else "no-activity", "本轮无新的可领取活动")

    def quota(self, cred):
        self.verify(cred)
        parts = []
        for index, raw in enumerate(self.balance(cred)["balances"][:32]):
            item = obj(raw)
            values = {name: numeric(item.get(name + "_units")) for name in ("total", "used")}
            remaining = numeric(first(item.get("remaining_units"), item.get("available_units")))
            if remaining is None or remaining < 0:
                continue
            end = numeric(first(item.get("expires_at"), item.get("period_end")))
            unit = "Token" if item.get("unit_type") == "token" else "单位待核实"
            parts.append(dict(id=f"zcode-{index}", name=f"{str(item.get('show_name') or '活动额度')[:70]}（{unit}）",
                              expiresAt=iso(end) if end and 0 < end < 253402300799 else None,
                              remaining=remaining, **{k: v if v is not None and v >= 0 else None for k, v in values.items()}))
        return quota(parts)


def providers(http):
    return {name: adapter(http) for name, adapter in (
        ("qoder", Qoder), ("zcode", ZCode), ("minimax", MiniMax), ("trae", Trae),
        ("workbuddy", WorkBuddy), ("codearts", CodeArts))}
