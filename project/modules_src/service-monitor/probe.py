import ipaddress
import json
import re
import socket
import ssl
import time
from contextlib import ExitStack
from dataclasses import dataclass
from urllib.parse import urlsplit


LIMIT = 30
TIMEOUT = 5
LAN = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))
TRANSITION = tuple(map(ipaddress.ip_network, ("2002::/16", "2001::/32", "64:ff9b::/96", "64:ff9b:1::/48")))
HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
PATH = re.compile(r"/[A-Za-z0-9._~/-]*")
STATUS = re.compile(rb"HTTP/1\.[01] ([1-5][0-9]{2})(?: [\x20-\x7e]*)?\r\n")


@dataclass(frozen=True)
class Endpoint:
    scheme: str
    host: str
    authority: str
    port: int
    path: str
    address: ipaddress.IPv4Address | ipaddress.IPv6Address


def approved_targets(raw):
    """Load exact URL-to-IP bindings from deployment configuration."""
    if len(raw) > 16384:
        raise ValueError("Invalid service monitor deployment allowlist")
    try:
        entries = json.loads(raw, object_pairs_hook=list)
        if not raw.lstrip().startswith("{") or len(entries) > LIMIT:
            raise ValueError
        targets = {}
        for url, ip in entries:
            if url in targets or not isinstance(ip, str) or "%" in ip or not re.fullmatch(r"[\x21-\x7e]{1,400}", url):
                raise ValueError
            address = ipaddress.ip_address(ip)
            if (address.is_multicast or address.is_reserved
                    or any(address in network for network in TRANSITION)
                    or getattr(address, "ipv4_mapped", None)
                    or not (address.is_global or any(address in network for network in LAN))):
                raise ValueError
            parts = urlsplit(url)
            host = parts.hostname or ""
            default_port = {"http": 80, "https": 443}[parts.scheme]
            port = default_port if parts.port is None else parts.port
            try:
                literal = ipaddress.ip_address(host)
            except ValueError:
                literal = None
            if literal is not None:
                if literal != address:
                    raise ValueError
            elif len(host) > 253 or not all(HOST.fullmatch(label) for label in host.split(".")):
                raise ValueError
            authority = f"[{host}]" if ":" in host else host
            path = parts.path
            if (not 1 <= port <= 65535 or not PATH.fullmatch(path) or "//" in path
                    or {".", ".."}.intersection(path.split("/"))
                    or url != f"{parts.scheme}://{parts.netloc}{path}"
                    or parts.netloc not in (authority, f"{authority}:{port}")):
                raise ValueError
            targets[url] = Endpoint(parts.scheme, host, parts.netloc, port, path, address)
        return targets
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ValueError("Invalid service monitor deployment allowlist") from None


def probe(endpoint, warning_days):
    expiry = status = None
    deadline = time.monotonic() + TIMEOUT

    def set_budget(stream):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        stream.settimeout(remaining)

    try:
        with ExitStack() as stack:
            address = endpoint.address
            family = socket.AF_INET if address.version == 4 else socket.AF_INET6
            stream = stack.enter_context(socket.socket(family, socket.SOCK_STREAM))
            set_budget(stream)
            stream.connect((str(address), endpoint.port))
            if endpoint.scheme == "https":
                tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                tls.load_default_certs()
                set_budget(stream)
                stream = stack.enter_context(tls.wrap_socket(stream, server_hostname=endpoint.host))
                expiry = int(ssl.cert_time_to_seconds(stream.getpeercert()["notAfter"]))
            set_budget(stream)
            stream.sendall(f"HEAD {endpoint.path} HTTP/1.1\r\nHost: {endpoint.authority}\r\nConnection: close\r\n\r\n".encode("ascii"))
            # Interim status lines and headers share the final status line's read budget.
            line = bytearray()
            interim_headers = False
            for _ in range(512):
                set_budget(stream)
                byte = stream.recv(1)
                if not byte:
                    break
                line.extend(byte)
                if byte != b"\n":
                    continue
                if interim_headers:
                    if not line.endswith(b"\r\n"):
                        break
                    interim_headers = line != b"\r\n"
                elif match := STATUS.fullmatch(line):
                    code = int(match[1])
                    if code >= 200:
                        status = code
                        break
                    interim_headers = True
                else:
                    break
                line.clear()
    except ssl.SSLCertVerificationError as exc:
        return ("tls_expired" if exc.verify_code == 10 else "tls_invalid"), None, None
    except ssl.SSLError:
        return "tls_error", None, expiry
    except TimeoutError:
        return "timeout", None, expiry
    except (OSError, ValueError, KeyError):
        return "unreachable", None, expiry
    if status is None:
        return "invalid_response", None, expiry
    if not 200 <= status < 300:
        return "http_error", status, expiry
    if expiry is not None and expiry - time.time() <= warning_days * 86400:
        return "tls_expiring", status, expiry
    return "healthy", status, expiry
