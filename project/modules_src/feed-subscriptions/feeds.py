import hashlib
import http.client
import ipaddress
import re
import socket
import time
from contextlib import closing
from urllib.parse import urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree as ET
from public_fetch import connect_validated

LIMIT = 1_000_000
ATOM = "{http://www.w3.org/2005/Atom}"
XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"


def public_ip(value):
    ip = ipaddress.ip_address(value)
    if (not ip.is_global or ip.is_reserved or ip.is_multicast or ip.is_link_local
            or ip.is_loopback or "%" in str(value)):
        return False
    if ip.version == 6:
        return not (ip.ipv4_mapped or ip.sixtofour or ip.teredo
                    or ip in ipaddress.ip_network("64:ff9b::/96")
                    or ip in ipaddress.ip_network("64:ff9b:1::/48"))
    return True


def public_url(value, *, article=False):
    try:
        if (not isinstance(value, str) or not 1 <= len(value) <= 2048 or not value.isascii()
                or "\\" in value or any(ord(c) < 33 or ord(c) == 127 for c in value)):
            raise ValueError()
        u = urlsplit(value)
        if (u.scheme not in (("https", "http") if article else ("https",))
                or u.username is not None or u.password is not None or not u.hostname
                or u.port not in (None, 443 if u.scheme == "https" else 80)
                or (not article and u.fragment)):
            raise ValueError()
        host = u.hostname
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            if (not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host)
                    or host.endswith((".local", ".localhost", ".internal"))
                    or not re.search(r"\.[a-z][a-z0-9-]*$", host)):
                raise ValueError()
        else:
            if not public_ip(ip):
                raise ValueError()
        return urlunsplit((u.scheme, u.netloc, u.path or "/", u.query, u.fragment))
    except (ValueError, UnicodeError):
        raise ValueError("仅支持标准端口的公开 HTTPS 订阅地址，不可包含凭据或片段") from None


def fetch(value):
    url = urlsplit(public_url(value))
    try:
        addresses = socket.getaddrinfo(url.hostname, 443, type=socket.SOCK_STREAM)
        if not 1 <= len(addresses) <= 32 or not all(public_ip(row[4][0]) for row in addresses):
            raise ValueError("订阅源解析包含非公网地址")
        with closing(http.client.HTTPSConnection(url.hostname, timeout=5)) as conn:
            connect_validated(conn, addresses, url.hostname, tls=True)
            conn.request("GET", urlunsplit(("", "", url.path, url.query, "")), headers={
                "User-Agent": "TaskDock-Subscriptions/1.0", "Accept-Encoding": "identity",
                "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml", "Connection": "close"})
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError(f"订阅源返回 HTTP {response.status}；请填写最终公开地址")
            if response.getheader("Content-Encoding", "identity").lower() not in ("", "identity"):
                raise ValueError("不接受压缩响应")
            length = response.getheader("Content-Length")
            if length and (not re.fullmatch(r"[0-9]{1,9}", length) or int(length) > LIMIT):
                raise ValueError("订阅响应超过 1 MB 或长度无效")
            data, deadline = bytearray(), time.monotonic() + 10
            while len(data) <= LIMIT:
                if time.monotonic() > deadline:
                    raise ValueError("订阅读取超时")
                chunk = response.read1(min(16384, LIMIT + 1 - len(data)))
                if not chunk:
                    if length and len(data) != int(length):
                        raise ValueError("订阅响应不完整")
                    return bytes(data)
                data.extend(chunk)
            raise ValueError("订阅响应超过 1 MB")
    except (OSError, http.client.HTTPException):
        raise ValueError("订阅源连接或读取失败") from None


class LimitedTree(ET.TreeBuilder):
    def __init__(self):
        super().__init__()
        self.depth = self.count = 0

    def doctype(self, *args):
        raise ValueError("拒绝含有 DTD 或实体声明的订阅")

    def start(self, tag, attrs):
        self.depth += 1
        self.count += 1
        if self.depth > 48 or self.count > 12000 or len(attrs) > 64:
            raise ValueError("订阅结构超过限制")
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)


def read_sources(text, format):
    if not isinstance(text, str) or not text.strip() or len(text) > 65536:
        raise ValueError("导入内容为空或超过大小限制")
    if format == "opml":
        try:
            root = ET.fromstring(text, parser=ET.XMLParser(target=LimitedTree()))
        except (ET.ParseError, LookupError, UnicodeError):
            raise ValueError("无法读取 OPML") from None
        body = root.find("body")
        if root.tag != "opml" or body is None:
            raise ValueError("请选择有效的 OPML 文件")
        rows = [(outline.get("title") or outline.get("text"), outline.get("xmlUrl"))
                for outline in body.iter("outline") if "xmlUrl" in outline.attrib]
    elif format == "urls":
        rows = [(None, line.strip()) for line in text.splitlines() if line.strip()]
    else:
        raise ValueError("导入格式无效")
    if not 1 <= len(rows) <= 100:
        raise ValueError("每批须包含 1 至 100 个地址")
    sources = []
    for name, url in rows:
        url = public_url(url)
        title = " ".join((name or urlsplit(url).hostname).split())[:80] or urlsplit(url).hostname
        sources.append((title, url))
    return sources


def write_opml(rows):
    root = ET.Element("opml", version="2.0")
    ET.SubElement(ET.SubElement(root, "head"), "title").text = "TaskDock"
    body = ET.SubElement(root, "body")
    for row in rows:
        title = "".join(c for c in row["name"] if ord(c) >= 32 and ord(c) not in (0xfffe, 0xffff))
        ET.SubElement(body, "outline", type="rss", text=title, title=title, xmlUrl=row["url"])
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def parse(data, base):
    if not isinstance(data, bytes) or len(data) > LIMIT:
        raise ValueError("订阅响应超过 1 MB 或格式无效")
    try:
        root = ET.fromstring(data, parser=ET.XMLParser(target=LimitedTree()))
    except (ET.ParseError, LookupError, UnicodeError):
        raise ValueError("无法读取订阅 XML") from None
    atom = root.tag == ATOM + "feed"
    if not atom and (root.tag != "rss" or root.find("channel") is None):
        raise ValueError("不支持的订阅格式，请使用 RSS 2.0 或 Atom 1.0")
    prefix = ATOM if atom else ""
    channel = root if atom else root.find("channel")
    nodes = channel.findall(prefix + ("entry" if atom else "item"))
    if len(nodes) > 1000:
        raise ValueError("单个订阅最多接受 1000 个条目")
    result = {}
    for node in nodes:
        title_node = node.find(prefix + "title")
        title = " ".join("".join(title_node.itertext()).split())[:240] if title_node is not None else ""
        href = ""
        try:
            if atom:
                link = next((item for item in node.findall(ATOM + "link")
                             if item.get("rel", "alternate") == "alternate" and item.get("href")), None)
                if link is not None:
                    parent = urljoin(urljoin(base, root.get(XML_BASE, "")), node.get(XML_BASE, ""))
                    href = public_url(urljoin(urljoin(parent, link.get(XML_BASE, "")), link.get("href")), article=True)
            else:
                link = node.findtext("link", "").strip()
                if link:
                    href = public_url(urljoin(base, link), article=True)
        except ValueError:
            pass
        key = (node.findtext(prefix + ("id" if atom else "guid"), "").strip()
               or href or (title + "|" + node.findtext("pubDate", "") if title else ""))
        if not key:
            continue
        ident = hashlib.sha256(key.encode()).hexdigest()
        result.setdefault(ident, (title or "无标题条目", href))
    return result
