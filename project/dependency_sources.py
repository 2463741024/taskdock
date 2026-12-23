"""Validated package registries used by the plugin dependency installers."""
import http.client
import ipaddress
import socket
import ssl
import time
from urllib.parse import urlsplit
import httpx

REGISTRIES = {
    "python": {
        "official": ("官方 PyPI", "https://pypi.org/simple/"),
        "tsinghua": ("清华大学", "https://pypi.tuna.tsinghua.edu.cn/simple/"),
        "ustc": ("中国科学技术大学", "https://mirrors.ustc.edu.cn/pypi/simple/"),
        "aliyun": ("阿里云", "https://mirrors.aliyun.com/pypi/simple/"),
        "huawei": ("华为云", "https://mirrors.huaweicloud.com/repository/pypi/simple/"),
    },
    "npm": {
        "official": ("官方 npm", "https://registry.npmjs.org/"),
        "npmmirror": ("npmmirror", "https://registry.npmmirror.com/"),
        "huawei": ("华为云", "https://mirrors.huaweicloud.com/repository/npm/"),
    },
}


def defaults():
    return {kind: dict(source="official", custom="", fallback=True) for kind in REGISTRIES}


def validate(value):
    if not isinstance(value, dict) or set(value) != set(REGISTRIES):
        raise ValueError("依赖设置字段无效")
    result = {}
    for kind, options in REGISTRIES.items():
        spec = value[kind]
        if (not isinstance(spec, dict) or set(spec) != {"source", "custom", "fallback"}
                or not isinstance(spec["source"], str) or spec["source"] not in {*options, "custom"}
                or type(spec["fallback"]) is not bool or not isinstance(spec["custom"], str)):
            raise ValueError("依赖镜像源设置无效")
        custom = spec["custom"].strip()
        if custom:
            try:
                url = urlsplit(custom)
                valid = (len(custom) <= 1024 and url.scheme == "https" and url.hostname
                         and not url.username and not url.password and not url.query and not url.fragment
                         and not any(char.isspace() or ord(char) < 32 for char in custom)
                         and "\\" not in custom and url.port in (None, 443))
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("自定义镜像须为 HTTPS 地址，不可包含凭据、查询参数或非标准端口")
        if spec["source"] == "custom" and not custom:
            raise ValueError("请输入自定义镜像地址")
        result[kind] = {**spec, "custom": custom}
    return result


def registry(kind, spec):
    return spec["custom"] if spec["source"] == "custom" else REGISTRIES[kind][spec["source"]][1]


PRIVATE_MIRROR_NETWORKS = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))
TRANSLATION_NETWORKS = tuple(map(ipaddress.ip_network, ("64:ff9b::/96", "64:ff9b:1::/48", "2001::/32", "2002::/16")))


def mirror_address_allowed(value):
    if "%" in value:
        return False
    address = ipaddress.ip_address(value)
    address = getattr(address, "ipv4_mapped", None) or address
    if address.is_multicast or any(address in network for network in TRANSLATION_NETWORKS):
        return False
    if any(address in network for network in PRIVATE_MIRROR_NETWORKS):
        return True
    return address.is_global and not address.is_reserved and not getattr(address, "is_site_local", False)


def mirror_probe_addresses(host):
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if (not addresses or len(addresses) > 32
            or any(not mirror_address_allowed(address[0]) or (family == socket.AF_INET6 and address[3])
                   for family, _, _, _, address in addresses)):
        raise ValueError("镜像源解析到不支持的地址；仅允许公网或局域网 HTTPS 镜像")
    return addresses


def probe_custom_mirror(url, *, transport=None):
    parsed = urlsplit(url)
    host = parsed.hostname.encode("idna").decode("ascii")
    addresses = mirror_probe_addresses(host)
    if transport is not None:
        # Keep the explicit application test transport, without opening a socket.
        with httpx.Client(timeout=8, trust_env=False, transport=transport) as client:
            with client.stream("GET", url) as response:
                return response.status_code
    tls = ssl.create_default_context()
    deadline = time.monotonic() + 8
    for family, kind, proto, _, address in addresses:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        connection = http.client.HTTPSConnection(host, timeout=remaining, context=tls)
        try:
            # Dial the checked address, retaining the original TLS and HTTP host.
            with socket.socket(family, kind, proto) as raw:
                raw.settimeout(remaining)
                raw.connect(address)
                connection.sock = tls.wrap_socket(raw, server_hostname=host)
                connection.request("GET", parsed.path or "/", headers={"Connection": "close"})
                with connection.getresponse() as response:
                    return response.status
        except (OSError, http.client.HTTPException):
            continue
        finally:
            connection.close()
    raise OSError("Mirror probe failed")
