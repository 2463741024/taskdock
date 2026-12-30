import hashlib
import json
import math
import random
import re
import time
import logging
from pathlib import Path

import anyio
import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives import padding, serialization
from cryptography.hazmat.primitives.asymmetric.padding import PKCS1v15

import config

logger = logging.getLogger(__name__)

JSONP_RE = re.compile(r"^[^(]*\((.*)\)\s*;?\s*$", re.S)


class UpstreamError(RuntimeError):
    """上游返回非法内容或非预期结构。"""


def parse_jsonp(text: str) -> dict:
    """解析 geetest 的 JSONP 响应，兼容 `cb({...})`、`({...})` 与纯 JSON 三种形式。"""
    text = text.strip()
    match = JSONP_RE.match(text)
    payload = match.group(1) if match else text
    try:
        return json.loads(payload)
    except json.JSONDecodeError:
        raise UpstreamError("上游响应不是合法 JSON") from None


def parse_data(text: str) -> dict:
    """取出响应里的 data 字段，缺字段时同样按上游异常处理。"""
    payload = parse_jsonp(text)
    if not isinstance(payload, dict) or "data" not in payload:
        raise UpstreamError("上游响应缺少 data 字段")
    return payload["data"]


def create_session() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        http2=config.HTTP2,
        timeout=httpx.Timeout(config.HTTP_TIMEOUT, connect=config.CONNECT_TIMEOUT),
        headers={"User-Agent": config.USER_AGENT},
        limits=httpx.Limits(max_connections=64, max_keepalive_connections=16,
                            keepalive_expiry=config.KEEPALIVE_EXPIRY),
    )


async def prewarm(session) -> None:
    """后台预建到上游各域名的连接，把建连耗时从首个业务请求里挪走"""
    urls = [
        "https://api.geetest.com/gettype.php?gt=prewarm",
        "https://api.geevisit.com/get.php?gt=prewarm",
        "https://static.geetest.com/",
    ]
    for url in urls:
        start = time.monotonic()
        try:
            await session.get(url)
            logger.info(f"预热完成 {url.split('?')[0]} {int((time.monotonic() - start) * 1000)}ms")
        except Exception as exc:  # noqa: BLE001
            logger.warning("预热失败 %s: %s", url.split("?")[0], type(exc).__name__)


KEEPALIVE_MAX_INTERVAL = 600.0
KEEPALIVE_WARN_EVERY_AT_CAP = 6


async def keepalive_loop(session, interval: float, stop_event: anyio.Event | None = None) -> None:
    """定期轻请求，避免空闲连接被中间设备或连接池回收；整轮失败时指数退避并节流告警。"""
    urls = [
        "https://api.geetest.com/gettype.php?gt=keepalive",
        "https://api.geevisit.com/get.php?gt=keepalive",
    ]
    base_interval = float(interval)
    max_interval = max(base_interval, KEEPALIVE_MAX_INTERVAL)
    delay = base_interval
    consecutive_failures = 0
    capped_failures = 0
    while True:
        if stop_event is None:
            await anyio.sleep(delay)
        else:
            with anyio.move_on_after(delay):
                await stop_event.wait()
            if stop_event.is_set():
                return

        succeeded = 0
        errors = []
        for url in urls:
            endpoint = url.split("?")[0]
            try:
                await session.get(url)
                succeeded += 1
            except Exception as exc:  # noqa: BLE001
                errors.append((endpoint, type(exc).__name__))

        if succeeded > 0:
            if consecutive_failures > 0:
                logger.info(
                    "保活恢复 previous_failures=%d reset_interval=%.0fs",
                    consecutive_failures,
                    base_interval,
                )
            consecutive_failures = 0
            capped_failures = 0
            delay = base_interval
            for endpoint, exc_name in errors:
                logger.warning("保活失败 %s: %s", endpoint, exc_name)
            continue

        prev_delay = delay
        consecutive_failures += 1
        delay = min(base_interval * (2 ** min(consecutive_failures, 10)), max_interval)
        at_cap = delay >= max_interval
        if at_cap:
            capped_failures += 1
        summary = ", ".join(f"{ep}:{name}" for ep, name in errors)
        should_warn = (
            consecutive_failures == 1
            or delay > prev_delay
            or (at_cap and (capped_failures == 1 or capped_failures % KEEPALIVE_WARN_EVERY_AT_CAP == 0))
        )
        log = logger.warning if should_warn else logger.debug
        log(
            "保活整轮失败 consecutive_failures=%d next_retry_s=%.0f errors=[%s]",
            consecutive_failures,
            delay,
            summary,
        )


class Crack:
    def __init__(self, gt=None, challenge=None, *, session, deadline=None):
        self.deadline = deadline
        self.pic_path = None
        self.s = None
        self.c = None
        self.session = session
        self.gt = gt
        self.challenge = challenge
        self.aeskey = ''.join(f'{int((1 + random.random()) * 65536):04x}'[1:] for _ in range(4))
        public_key = '''-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDB45NNFhRGWzMFPn9I7k7IexS5
XviJR3E9Je7L/350x5d9AtwdlFH3ndXRwQwprLaptNb7fQoCebZxnhdyVl8Jr2J3
FZGSIa75GJnK4IwNaG10iyCjYDviMYymvCtZcGWSqSGdC/Bcn2UCOiHSMwgHJSrg
Bm1Zzu+l8nSOqAurgQIDAQAB
-----END PUBLIC KEY-----'''
        self.public_key = serialization.load_pem_public_key(public_key.encode())
        self.enc_key = self.public_key.encrypt(self.aeskey.encode(), PKCS1v15()).hex()
        with open(config.BASE_DIR / "mousepath.json", "r", encoding="utf-8") as f:
            self.mouse_path = json.loads(f.read())
        # 上游会校验解题耗时，过短会直接返回 duration short
        self.start_ms = int(time.time() * 1000)
        # 上游是从下发图片（get.php）开始计时的，拿图后要重新打点
        self.pic_ms = self.start_ms
        self.mouse_span_ms = self._path_span(self.mouse_path)

    @staticmethod
    def _path_span(path: list) -> int:
        """鼠标轨迹首末时间戳的间隔（毫秒）"""
        stamps = [item[3] for item in path if len(item) >= 4 and isinstance(item[3], (int, float))]
        return int(max(stamps) - min(stamps)) if stamps else 0

    def mark_pic_issued(self) -> None:
        """拿到题目图片后调用，作为解题计时起点"""
        self.pic_ms = int(time.time() * 1000)

    def elapsed_ms(self) -> int:
        return int(time.time() * 1000) - self.start_ms

    def elapsed_since_pic_ms(self) -> int:
        return int(time.time() * 1000) - self.pic_ms

    def passtime_target_ms(self) -> int:
        """目标解题耗时：轨迹时长与配置下限取大"""
        return max(self.mouse_span_ms, int(config.MIN_PASS_TIME * 1000))

    def passtime_ms(self) -> int:
        """上报的解题耗时：从拿到图片起算，不低于目标值"""
        return max(self.elapsed_since_pic_ms(), self.passtime_target_ms())

    def _get(self, url: str, **kwargs) -> httpx.Response:
        # Starlette workers wait for cancellation and transport cleanup on the app loop.
        return anyio.from_thread.run(self._request, url, kwargs)

    async def _request(self, url, kwargs):
        remaining = None
        if self.deadline is not None:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            kwargs["timeout"] = httpx.Timeout(min(config.HTTP_TIMEOUT, remaining),
                                              connect=min(config.CONNECT_TIMEOUT, remaining))
        # Some GETs submit state. A transport error cannot prove non-delivery.
        with anyio.fail_after(remaining):
            response = await self.session.get(url, **kwargs)
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise TimeoutError
        return response

    def close(self) -> None:
        """连接池由进程共享，单个请求结束时不做关闭"""

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False

    def get_type(self) -> dict:
        url = f"https://api.geetest.com/gettype.php?gt={self.gt}"
        res = self._get(url)
        data = parse_data(res.text)
        logger.debug("gettype response received")
        return data

    @staticmethod
    def encode(input_bytes: list):
        def get_char_from_index(index):
            char_table = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789()"
            return char_table[index] if 0 <= index < len(char_table) else "."

        def transform_value(value, bit_mask):
            result = 0
            for r in range(23, -1, -1):
                if (bit_mask >> r) & 1:
                    result = (result << 1) + ((value >> r) & 1)
            return result

        encoded_string = ""
        padding = ""
        input_length = len(input_bytes)
        for i in range(0, input_length, 3):
            chunk_length = min(3, input_length - i)
            chunk = input_bytes[i:i + chunk_length]
            if chunk_length == 3:
                value = (chunk[0] << 16) + (chunk[1] << 8) + chunk[2]
                encoded_string += get_char_from_index(transform_value(value, 7274496)) + get_char_from_index(
                    transform_value(value, 9483264)) + get_char_from_index(
                    transform_value(value, 19220)) + get_char_from_index(transform_value(value, 235))
            elif chunk_length == 2:
                value = (chunk[0] << 16) + (chunk[1] << 8)
                encoded_string += get_char_from_index(transform_value(value, 7274496)) + get_char_from_index(
                    transform_value(value, 9483264)) + get_char_from_index(transform_value(value, 19220))
                padding = "."
            elif chunk_length == 1:
                value = chunk[0] << 16
                encoded_string += get_char_from_index(transform_value(value, 7274496)) + get_char_from_index(
                    transform_value(value, 9483264))
                padding = ".."
        return encoded_string + padding

    @staticmethod
    def MD5(text: str):
        return hashlib.md5(text.encode()).hexdigest()

    @staticmethod
    def encode_mouse_path(path: list, c: list, s: str):
        def preprocess(path: list):
            def BFIQ(e):
                t = 32767
                if not isinstance(e, int):
                    return e
                else:
                    if t < e:
                        e = t
                    elif e < -t:
                        e = -t
                return round(e)

            def BGAB(e):
                t = ''
                n = 0
                len(e or [])
                while n < len(e) and not t:
                    if e[n]:
                        t = e[n][4]
                    n += 1
                if not t:
                    return e
                r = ''
                i = ['mouse', 'touch', 'pointer', 'MSPointer']
                for s in range(len(i)):
                    if t.startswith(i[s]):
                        r = i[s]
                _ = list(e)
                for a in range(len(_) - 1, -1, -1):
                    c = _[a]
                    l = c[0]
                    if l in ['move', 'down', 'up']:
                        value = c[4] or ''
                        if not value.startswith(r):
                            _.pop(a)
                return _

            t = 0
            n = 0
            r = []
            s = 0
            if len(path) <= 0:
                return []
            o = None
            _ = None
            a = BGAB(path)
            c = len(a)
            for l in range(0 if c < 300 else c - 300, c):
                u = a[l]
                h = u[0]
                if h in ['down', 'move', 'up', 'scroll']:
                    if not o:
                        o = u
                    _ = u
                    r.append([h, [u[1] - t, u[2] - n], BFIQ(u[3] - s if s else s)])
                    t = u[1]
                    n = u[2]
                    s = u[3]
                elif h in ['blur', 'focus', 'unload']:
                    r.append([h, BFIQ(u[1] - s if s else s)])
                    s = u[1]
            return r

        def process(prepared_path: list):
            h = {
                'move': 0,
                'down': 1,
                'up': 2,
                'scroll': 3,
                'focus': 4,
                'blur': 5,
                'unload': 6,
                'unknown': 7
            }

            def p(e, t):
                n = bin(e)[2:]
                r = ''
                i = len(n) + 1
                while i <= t:
                    i += 1
                    r += '0'
                return r + n

            def d(e):
                t = []
                n = len(e)
                r = 0
                while r < n:
                    i = e[r]
                    s = 0
                    while True:
                        if s >= 16:
                            break
                        o = r + s + 1
                        if o >= n:
                            break
                        if e[o] != i:
                            break
                        s += 1
                    r += 1 + s
                    _ = h[i]
                    if s != 0:
                        t.append(_ | 8)
                        t.append(s - 1)
                    else:
                        t.append(_)
                a = p(n | 32768, 16)
                c = ''
                for l in range(len(t)):
                    c += p(t[l], 4)
                return a + c

            def g(e, tt):
                def temp1(e1):
                    n = len(e)
                    r = 0
                    i = []
                    while r < n:
                        s = 1
                        o = e[r]
                        _ = abs(o)
                        while True:
                            if n <= r + s:
                                break
                            if e[r + s] != o:
                                break
                            if (_ >= 127) or (s >= 127):
                                break
                            s += 1
                        if s > 1:
                            i.append((49152 if o < 0 else 32768) | s << 7 | _)
                        else:
                            i.append(o)
                        r += s
                    return i

                e = temp1(e)

                r = []
                i = []

                def n(e, t):
                    return 0 if e == 0 else math.log(e) / math.log(t)

                for temp in e:
                    t = math.ceil(n(abs(temp) + 1, 16))
                    if t == 0:
                        t = 1
                    r.append(p(t - 1, 2))
                    i.append(p(abs(temp), t * 4))

                s = ''.join(r)
                o = ''.join(i)

                def temp2(t):
                    return t != 0 and t >> 15 != 1

                def temp3(e1):
                    n = []

                    def temp(e2):
                        if temp2(e2):
                            n.append(e2)

                    for r in range(len(e1)):
                        temp(e1[r])
                    return n

                def temp4(t):
                    if t < 0:
                        return '1'
                    else:
                        return '0'

                if tt:
                    n = []
                    e1 = temp3(e)
                    for r in range(len(e1)):
                        n.append(temp4(e1[r]))
                    n = ''.join(n)
                else:
                    n = ''
                return p(len(e) | 32768, 16) + s + o + n

            def u(e):
                t = ''
                n = len(e) // 6
                for r in range(n):
                    t += '()*,-./0123456789:?@ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdefghijklmnopqrstuvwxyz~'[
                        int(e[6 * r: 6 * (r + 1)], 2)]
                return t

            t = []
            n = []
            r = []
            i = []
            for a in range(len(prepared_path)):
                _ = prepared_path[a]
                a = len(_)
                t.append(_[0])
                n.append(_[1] if a == 2 else _[2])
                if a == 3:
                    r.append(_[1][0])
                    i.append(_[1][1])
            c = d(t) + g(n, False) + g(r, True) + g(i, True)
            l = len(c)
            if l % 6 != 0:
                c += p(0, 6 - l % 6)
            return u(c)

        def postprocess(e, t, n):
            i = 0
            s = e
            o = t[0]
            _ = t[2]
            a = t[4]
            while True:
                r = n[i:i + 2]
                if not r:
                    break
                i += 2
                c = int(r, 16)
                l = chr(c)
                u = (o * c * c + _ * c + a) % len(e)
                s = s[:u] + l + s[u:]
            return s

        return postprocess(process(preprocess(path)), c, s)

    def aes_encrypt(self, content: str):
        cipher = Cipher(algorithms.AES(self.aeskey.encode()), modes.CBC(b"0000000000000000"))
        encryptor = cipher.encryptor()
        padder = padding.PKCS7(128).padder()
        padded_data = padder.update(content.encode())
        padded_data += padder.finalize()
        ct = encryptor.update(padded_data) + encryptor.finalize()
        return ct

    def get_c_s(self):
        o = {
            "gt": self.gt,
            "challenge": self.challenge,
            "offline": False,
            "new_captcha": True,
            "product": "embed",
            "width": "300px",
            "https": True,
            "protocol": "https://",
        }
        o.update(self.get_type())
        o.update({
            "cc": 16,
            "ww": True,
            "i": "-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1!!-1"
        })
        o = json.dumps(o, separators=(',', ':'))
        ct = self.aes_encrypt(o)
        s = []
        for byte in ct:
            s.append(byte)
        i = self.encode(s)
        r = self.enc_key
        w = i + r
        params = {
            "gt": self.gt,
            "challenge": self.challenge,
            "lang": "zh-cn",
            "pt": 0,
            "client_type": "web",
            "callback": "geetest_" + str(int(round(time.time() * 1000))),
            "w": w
        }
        resp = self._get("https://api.geetest.com/get.php", params=params).text
        data = parse_data(resp)
        logger.debug("challenge parameters received")
        self.c = data["c"]
        self.s = data["s"]
        return data["c"], data["s"]

    def gettype(self):
        url = f"https://api.geetest.com/gettype.php?gt={self.gt}&callback=geetest_{str(int(round(time.time() * 1000)))}"
        return self._get(url).text

    def ajax(self):
        def transform(e, t, n):
            if not t or not n:
                return e
            o = 0
            i = list(e)
            s = t[0]
            a = t[2]
            b = t[4]
            while o < len(n):
                r = n[o:o + 2]
                o += 2
                c = int(r, 16)
                l = chr(c)
                u = (s * c * c + a * c + b) % len(i)
                i.insert(u, l)
            return ''.join(i)

        mouse_path = [
            ["move", 385, 313, 1724572150164, "pointermove"],
            ["move", 385, 315, 1724572150166, "pointermove"],
            ["move", 386, 315, 1724572150174, "pointermove"],
            ["move", 387, 315, 1724572150182, "pointermove"],
            ["move", 387, 316, 1724572150188, "pointermove"],
            ["move", 388, 316, 1724572150204, "pointermove"],
            ["move", 388, 317, 1724572150218, "pointermove"],
            ["down", 388, 317, 1724572150586, "pointerdown"],
            ["focus", 1724572150587],
            ["up", 388, 317, 1724572150632, "pointerup"]
        ]
        tt = transform(self.encode_mouse_path(mouse_path, self.c, self.s), self.c, self.s)
        rp = self.MD5(self.gt + self.challenge + self.s)
        payload_dict = {
            "lang": "zh-cn",
            "type": "fullpage",
            "tt": tt,  # 使用变量
            "light": "DIV_0",
            "s": "c7c3e21112fe4f741921cb3e4ff9f7cb",
            "h": "321f9af1e098233dbd03f250fd2b5e21",
            "hh": "39bd9cad9e425c3a8f51610fd506e3b3",
            "hi": "09eb21b3ae9542a9bc1e8b63b3d9a467",
            "vip_order": -1,
            "ct": -1,
            "ep": {
                "v": "9.2.0-guwyxh",
                "te": False,  # JSON 'false' 对应 Python 'False'
                "me": True,   # JSON 'true' 对应 Python 'True'
                "ven": "Google Inc. (Intel)",
                "ren": "ANGLE (Intel, Intel(R) Iris(R) Xe Graphics (0x0000A7A0) Direct3D11 vs_5_0 ps_5_0, D3D11)",
                "fp": [
                    "scroll",
                    0,
                    1602,
                    1724571628498,
                    None  # JSON 'null' 对应 Python 'None'
                ],
                "lp": [
                    "up",
                    386,
                    217,
                    1724571629854,
                    "pointerup"
                ],
                "em": {
                    "ph": 0,
                    "cp": 0,
                    "ek": "11",
                    "wd": 1,
                    "nt": 0,
                    "si": 0,
                    "sc": 0
                },
                "tm": {
                    "a": 1724571567311,
                    "b": 1724571567549,
                    "c": 1724571567562,
                    "d": 0,
                    "e": 0,
                    "f": 1724571567312,
                    "g": 1724571567312,
                    "h": 1724571567312,
                    "i": 1724571567317,
                    "j": 1724571567423,
                    "k": 1724571567330,
                    "l": 1724571567423,
                    "m": 1724571567545,
                    "n": 1724571567547,
                    "o": 1724571567569,
                    "p": 1724571568259,
                    "q": 1724571568259,
                    "r": 1724571568261,
                    "s": 1724571570378,
                    "t": 1724571570378,
                    "u": 1724571570380
                },
                "dnf": "dnf",
                "by": 0
            },
            "passtime": self.elapsed_ms(),
            "rp": rp,  # 使用变量
            "captcha_token":"2064329542",
            "tsfq":"xovrayel"
        }
        # r = "{" + temp1 + '"captcha_token":"1198034057","du6o":"eyjf7nne"}'
        r = json.dumps(payload_dict, separators=(',', ':'))
        ct = self.aes_encrypt(r)
        s = [byte for byte in ct]
        w = self.encode(s)
        params = {
            "gt": self.gt,
            "challenge": self.challenge,
            "lang": "zh-cn",
            "pt": 0,
            "client_type": "web",
            "callback": "geetest_" + str(int(round(time.time() * 1000))),
            "w": w
        }
        resp = self._get("https://api.geetest.com/ajax.php", params=params).text
        data = parse_data(resp)
        logger.debug("ajax status=%s",
                     str(data.get("status") or data.get("result") or "unknown")[:32])
        return data

    def get_pic(self, out_dir: Path | str):
        params = {
            "is_next": "true",
            "type": "click",
            "gt": self.gt,
            "challenge": self.challenge,
            "lang": "zh-cn",
            "https": "true",
            "protocol": "https://",
            "offline": "false",
            "product": "float",
            "api_server": "api.geevisit.com",
            "isPC": True,
            "autoReset": True,
            "width": "100%",
            "callback": "geetest_" + str(int(round(time.time() * 1000))),
        }
        resp = self._get("https://api.geevisit.com/get.php", params=params).text
        data = parse_data(resp)
        self.pic_path = data["pic"]
        pic_url = "https://" + data["resource_servers"][0][:-1] + data["pic"]

        pic_data = self._get(pic_url).content
        pic_name = data["pic"].split("/")[-1]
        pic_type = data["pic_type"]
        if "80/2023-12-04T12/icon" in pic_url:
            pic_type = "icon1"
        logger.debug("captcha image received type=%s", pic_type)
        with open(Path(out_dir) / pic_name, "wb") as f:
            f.write(pic_data)
        return pic_data, pic_name, pic_type

    def verify(self, points: list, *, deadline=None):
        u = self.enc_key
        o = {
            "lang": "zh-cn",
            "passtime": self.passtime_ms(),
            "a": ",".join(points),
            "pic": self.pic_path,
            "tt": self.encode_mouse_path(self.mouse_path, self.c, self.s),
            "ep": {
                "ca": [{"x": 524, "y": 209, "t": 0, "dt": 1819}, {"x": 558, "y": 299, "t": 0, "dt": 428},
                       {"x": 563, "y": 95, "t": 0, "dt": 952}, {"x": 670, "y": 407, "t": 3, "dt": 892}],
                "v": '3.1.0',
                "$_FB": False,
                "me": True,
                "tm": {"a": 1724585496403, "b": 1724585496605, "c": 1724585496613, "d": 0, "e": 0, "f": 1724585496404,
                       "g": 1724585496404, "h": 1724585496404, "i": 1724585496404, "j": 1724585496404, "k": 0,
                       "l": 1724585496413, "m": 1724585496601, "n": 1724585496603, "o": 1724585496618,
                       "p": 1724585496749, "q": 1724585496749, "r": 1724585496751, "s": 1724585498068,
                       "t": 1724585498068, "u": 1724585498069}
            },
            "h9s9": "1816378497",
        }
        o["rp"] = self.MD5(self.gt + self.challenge + str(o["passtime"]))
        o = json.dumps(o, separators=(',', ':'))
        ct = self.aes_encrypt(o)
        s = []
        for byte in ct:
            s.append(byte)
        p = self.encode(s)
        w = p + u
        params = {
            "gt": self.gt,
            "challenge": self.challenge,
            "lang": "zh-cn",
            "pt": 0,
            "client_type": "web",
            "w": w
        }
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError
        resp = self._get("https://api.geevisit.com/ajax.php", params=params).text
        return json.dumps(parse_jsonp(resp), ensure_ascii=False)
