import base64
import json
import math
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx
from module_runtime import ModuleError


API_HOSTS = frozenset("""
zcode.z.ai bigmodel.cn api.trae.cn api.trae.com.cn www.trae.cn
www.codebuddy.cn www.workbuddy.cn www.workbuddy.ai www.codebuddy.ai workbuddy.cc
copilot.tencent.com openapi.qoder.com.cn openapi.qoder.sh agent.minimax.cn
account.minimax.cn snap-access.cn-north-4.myhuaweicloud.com sts.cn-north-4.myhuaweicloud.com
""".split())
AUTH_HOSTS = frozenset("""
www.trae.cn qoder.cn www.codebuddy.cn www.workbuddy.cn copilot.tencent.com
account.minimax.cn codearts.huaweicloud.com
""".split())
MAX_BODY = 1_000_000


class PlatformError(ModuleError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def validate_url(url, hosts):
    try:
        target = urlsplit(url)
        valid = (target.scheme == "https" and target.hostname in hosts
                 and target.port in (None, 443) and target.username is None
                 and target.password is None and not target.fragment)
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise PlatformError("HOST_NOT_ALLOWED", "平台或授权地址不在允许范围")
    return target


class PlatformHTTP:
    def __init__(self, transport=None, stopping=None):
        self.transport = transport
        self.stopping = stopping
        self.deadline = None

    @contextmanager
    def operation(self, seconds):
        self.deadline = time.monotonic() + seconds
        try:
            yield
        finally:
            self.deadline = None

    def check_budget(self, deadline):
        if self.stopping is not None and self.stopping.is_set():
            raise PlatformError("INTERRUPTED", "AI 签到正在停止")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise PlatformError("NETWORK", "平台响应超时")
        return remaining

    def response(self, url, method="GET", *, headers=None, json=None, data=None,
                 content=None, reject_known=False):
        validate_url(url, API_HOSTS)
        deadline = time.monotonic() + 15
        if self.deadline is not None:
            deadline = min(deadline, self.deadline)
        timeout = min(5, self.check_budget(deadline))
        try:
            with httpx.Client(transport=self.transport, trust_env=False,
                              follow_redirects=False, timeout=timeout) as client:
                with client.stream(method, url, headers=headers, json=json,
                                   data=data, content=content) as response:
                    status = response.status_code
                    if reject_known and status in (401, 403, 429):
                        code, message = {
                            401: ("AUTH_EXPIRED", "授权已失效，请重新登录或导入"),
                            403: ("FORBIDDEN", "平台拒绝请求，请检查账号资格"),
                            429: ("RATE_LIMITED", "平台请求过于频繁，请稍后重试"),
                        }[status]
                        raise PlatformError(code, message)
                    if 300 <= status < 400:
                        raise PlatformError("NETWORK", "平台重定向，已停止请求")
                    supported = {"identity", *(
                        value.strip().lower() for value in client.headers["Accept-Encoding"].split(",")
                    )}
                    encodings = response.headers.get_list("Content-Encoding", split_commas=True)
                    if any(value.lower() not in supported for value in encodings):
                        raise PlatformError("FORMAT", "平台响应使用了不支持的压缩编码")
                    body = bytearray()
                    for chunk in response.iter_bytes(chunk_size=8192):
                        self.check_budget(deadline)
                        if len(body) + len(chunk) > MAX_BODY:
                            raise PlatformError("FORMAT", "平台响应超过大小限制")
                        body.extend(chunk)
            # iter_bytes() has already decoded the body. Discard its wire headers.
            response_headers = response.headers.copy()
            response_headers.pop("Content-Encoding", None)
            response_headers.pop("Content-Length", None)
            response_headers.pop("Transfer-Encoding", None)
            return httpx.Response(status, content=bytes(body), headers=response_headers)
        except PlatformError:
            raise
        except (httpx.HTTPError, TypeError, ValueError) as exc:
            raise PlatformError("NETWORK", "网络异常，请稍后查询确认") from exc

    def get_json(self, url, method="GET", **kwargs):
        response = self.response(url, method, reject_known=True, **kwargs)
        if not response.is_success:
            raise PlatformError("HTTP_ERROR", f"平台返回 HTTP {response.status_code}")
        return object_json(response)


def object_json(response):
    try:
        value = response.json()
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise PlatformError("FORMAT", "平台返回格式无法识别")
    return value


def business(raw):
    if raw.get("code", 0) not in (0, "0", 200, "200"):
        raise PlatformError("BUSINESS_REJECTED", "平台业务返回异常，请在官方客户端核对")
    data = raw.get("data", raw)
    if not isinstance(data, dict):
        raise PlatformError("FORMAT", "平台返回格式无法识别")
    return data


def obj(value):
    return value if isinstance(value, dict) else {}


def required_list(value):
    if not isinstance(value, list):
        raise PlatformError("FORMAT", "平台返回列表无法识别")
    return value


def first(*values):
    return next((value for value in values if value is not None), None)


def numeric(value):
    if type(value) not in (int, float, str) or value == "":
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def as_datetime(value):
    try:
        number = numeric(value)
        if number is not None:
            return datetime.fromtimestamp(number / 1000 if number > 10**12 else number, timezone.utc)
        if isinstance(value, str) and value:
            date = datetime.fromisoformat(value)
            return date.astimezone(timezone.utc) if date.tzinfo else date.replace(tzinfo=timezone.utc)
    except (OverflowError, OSError, ValueError):
        pass
    return None


def iso(value=None):
    date = datetime.now(timezone.utc) if value is None else as_datetime(value)
    return date.isoformat(timespec="milliseconds").replace("+00:00", "Z") if date else None


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64(data):
    return base64.b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True)


def jwt(token):
    try:
        return obj(json.loads(unb64(token.split(".")[1])))
    except (AttributeError, ValueError, IndexError):
        return {}


def result(status, message, amount=None):
    return dict(status=status, message=message, amount=amount)
