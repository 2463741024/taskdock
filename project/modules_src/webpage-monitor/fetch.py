import codecs
import http.client
import ipaddress
import json
import re
import socket
import time
from html.parser import HTMLParser
from urllib.parse import urlsplit, urlunsplit
from public_fetch import connect_validated

LIMIT = 1_000_000
TEXT_ENCODINGS = {"utf-8", "utf-8-sig", "gbk", "gb2312", "gb18030", "iso8859-1", "cp1252"}


def response_encoding(content_type):
    charset = re.search(r"""(?:^|;)\s*charset\s*=\s*(?:"([^"]*)"|'([^']*)'|([^;\s]+))""", content_type, re.I)
    if charset is None:
        return "utf-8-sig"
    value = next(item for item in charset.groups() if item is not None).strip()
    try:
        encoding = codecs.lookup(value).name
    except LookupError:
        encoding = None
    if encoding not in TEXT_ENCODINGS:
        raise ValueError("目标字符编码暂不支持")
    return encoding


def public_ip(value):
    address = ipaddress.ip_address(value)
    if (not address.is_global or address.is_multicast or address.is_reserved
            or address.is_loopback or address.is_link_local or "%" in str(value)):
        return False
    if address.version == 6:
        if address.ipv4_mapped or address.sixtofour or address.teredo:
            return False
        if address in ipaddress.ip_network("64:ff9b::/96") or address in ipaddress.ip_network("64:ff9b:1::/48"):
            return False
    return True


def url_value(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 2048 or not value.isascii():
        raise ValueError("请输入有效的 HTTP(S) 网址，中文路径请先进行 URL 编码")
    try:
        url = urlsplit(value)
        if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                or url.password is not None or "\\" in value or url.fragment
                or any(ord(char) <= 32 or ord(char) == 127 for char in value)
                or url.port not in (None, 443 if url.scheme == "https" else 80)):
            raise ValueError()
        host = url.hostname.encode("idna").decode()
        if not re.fullmatch(r"[a-zA-Z0-9.:-]+", host):
            raise ValueError()
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            if "." not in host or host.lower().endswith((".local", ".localhost", ".internal")):
                raise ValueError()
        else:
            if not public_ip(address):
                raise ValueError()
        return urlunsplit((url.scheme, url.netloc, url.path or "/", url.query, ""))
    except (ValueError, UnicodeError):
        raise ValueError("仅允许标准端口的公开 HTTP(S) 网址，不支持内网、凭据和片段") from None


class Fetcher:
    """Resolve once and connect to a validated numeric address, retaining TLS hostname validation."""
    def fetch(self, value):
        url = urlsplit(url_value(value))
        port = 443 if url.scheme == "https" else 80
        connection = None
        try:
            addresses = socket.getaddrinfo(url.hostname, port, type=socket.SOCK_STREAM)
            if not addresses or len(addresses) > 32:
                raise ValueError("目标地址解析结果无效")
            for family, kind, proto, _, address in addresses:
                if not public_ip(address[0]):
                    raise ValueError("目标解析包含非公网地址，已拒绝访问")
            connection = http.client.HTTPConnection(url.hostname, port, timeout=5)
            connect_validated(connection, addresses, url.hostname, tls=url.scheme == "https")
            connection.request("GET", urlunsplit(("", "", url.path or "/", url.query, "")),
                               headers={"User-Agent": "TaskDock-WebMonitor/1.0", "Accept-Encoding": "identity",
                                        "Accept": "text/html,text/plain,application/json", "Connection": "close"})
            response = connection.getresponse()
            if 300 <= response.status < 400:
                raise ValueError("目标返回跳转；请填写最终公开网址")
            if response.status != 200:
                raise ValueError(f"目标返回 HTTP {response.status}")
            if response.getheader("Content-Encoding", "identity").lower() not in ("", "identity"):
                raise ValueError("目标忽略未压缩请求，暂不支持该响应")
            kind = response.getheader("Content-Type", "").lower()
            if not (kind.startswith(("text/html", "text/plain", "application/json"))
                    or re.match(r"application/[\w.+-]+\+json(?:;|$)", kind)):
                raise ValueError("目标不是 HTML、文本或 JSON")
            length = response.getheader("Content-Length")
            if length and (not length.isdigit() or int(length) > LIMIT):
                raise ValueError("目标响应超过 1 MB 限制")
            parts, size, deadline = [], 0, time.monotonic() + 10
            while True:
                if time.monotonic() > deadline:
                    raise ValueError("读取目标超时")
                chunk = response.read1(min(16384, LIMIT + 1 - size))
                if not chunk:
                    break
                size += len(chunk)
                if size > LIMIT:
                    raise ValueError("目标响应超过 1 MB 限制")
                parts.append(chunk)
            if length and size != int(length):
                raise ValueError("目标响应不完整，原基线保留")
            return b"".join(parts).decode(response_encoding(kind)), kind
        except (OSError, http.client.HTTPException, UnicodeError):
            raise ValueError("目标连接或读取失败，请稍后再试") from None
        finally:
            if connection:
                connection.close()


def selector_parts(selector):
    if not isinstance(selector, str) or not 1 <= len(selector) <= 200:
        raise ValueError("CSS 区域选择器为 1 至 200 字符")
    parts = selector.split()
    if not 1 <= len(parts) <= 8:
        raise ValueError("CSS 选择器最多 8 层")
    result = []
    for part in parts:
        tag = re.match(r"^([a-zA-Z][\w-]*|\*)", part)
        rest = part[tag.end():] if tag else part
        tokens = re.findall(r"[#.][\w-]+|\[[\w-]+(?:=(?:\"[^\"\s]*\"|'[^'\s]*'|[\w-]+))?\]", rest)
        if "".join(tokens) != rest or not tag and not tokens:
            raise ValueError("仅支持标签、#id、.class、[属性=值] 及空格分隔的后代选择器")
        result.append((tag[0].lower() if tag else "*", tokens))
    return result


class Node:
    def __init__(self, tag, attrs=(), parent=None):
        self.tag, self.attrs, self.parent, self.children = tag, dict(attrs), parent, []

    def content(self, ignored=frozenset()):
        if self in ignored:
            return ""
        return " ".join(child if isinstance(child, str) else child.content(ignored) for child in self.children)


class Document(HTMLParser):
    # Scope boundaries prevent inner lists or tables from closing outer items.
    PEER_GROUPS = (
        ({"li"}, {"ul", "ol", "menu"}),
        ({"dt", "dd"}, {"dl"}),
        ({"rt", "rp"}, {"ruby"}),
        ({"option"}, {"select", "datalist", "optgroup"}),
        ({"optgroup"}, {"select"}),
        ({"td", "th"}, {"tr", "table"}),
        ({"tr"}, {"table", "tbody", "thead", "tfoot"}),
        ({"tbody", "thead", "tfoot"}, {"table"}),
    )
    CLOSES_PARAGRAPH = frozenset("""
        address article aside blockquote details dialog div dl dt dd fieldset figcaption figure
        footer form h1 h2 h3 h4 h5 h6 header hgroup hr li main menu nav ol p pre search section table ul
    """.split())

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = self.current = Node("")
        self.nodes, self.depth = [], 0

    def close_in_scope(self, targets, boundaries):
        node = self.current
        while node.parent is not None and node.tag not in boundaries:
            if node.tag in targets:
                self.handle_endtag(node.tag)
                return
            node = node.parent

    def handle_starttag(self, tag, attrs):
        if tag == "body" or (self.current.tag == "head" and tag not in {
                "base", "link", "meta", "title", "style", "script", "noscript", "template"}):
            self.close_in_scope({"head"}, {"body", "template"})
        if tag in self.CLOSES_PARAGRAPH:
            self.close_in_scope({"p"}, {"button", "table", "td", "th", "template", "object"})
        for peers, boundaries in self.PEER_GROUPS:
            if tag in peers:
                self.close_in_scope(peers, boundaries)
                break
        if len(self.nodes) >= 20000 or self.depth >= 100:
            raise ValueError("网页结构超过解析限制")
        node = Node(tag, attrs, self.current)
        self.current.children.append(node)
        self.nodes.append(node)
        if tag not in ("area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"):
            self.current = node
            self.depth += 1

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        node = self.current
        while node.parent is not None:
            if node.tag == tag:
                self.current = node.parent
                self.depth = sum(1 for _ in self.ancestors(self.current))
                return
            node = node.parent

    def handle_data(self, value):
        if self.current.tag == "head" and value.strip(" \t\n\r\f"):
            self.handle_endtag("head")
        if not any(node.tag in ("script", "style", "template", "noscript", "head") for node in [self.current, *self.ancestors(self.current)]):
            self.current.children.append(value)

    @staticmethod
    def ancestors(node):
        while node.parent is not None:
            node = node.parent
            yield node


def matches(node, part):
    tag, tokens = part
    if tag != "*" and node.tag != tag:
        return False
    for token in tokens:
        if token[0] == "#" and node.attrs.get("id") != token[1:]:
            return False
        if token[0] == "." and token[1:] not in (node.attrs.get("class") or "").split():
            return False
        if token[0] == "[":
            name, sep, value = token[1:-1].partition("=")
            if name not in node.attrs or sep and node.attrs[name] != value.strip("\"'"):
                return False
    return True


def selected_nodes(document, parts):
    selected, included = [], set()
    for node in document.nodes:
        if not matches(node, parts[-1]):
            continue
        ancestors = iter(Document.ancestors(node))
        if all(any(matches(parent, part) for parent in ancestors) for part in reversed(parts[:-1])):
            if not any(parent in included for parent in Document.ancestors(node)):
                selected.append(node)
                included.add(node)
    return selected


def extract(body, kind, mode, selector, ignore=()):
    if mode == "json":
        try:
            value = json.loads(body)
            for key in selector.split(".") if selector else []:
                value = value[int(key)] if isinstance(value, list) and key.isdigit() else value[key]
            value = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (ValueError, KeyError, IndexError, TypeError, RecursionError):
            raise ValueError("JSON 无效或字段路径未找到") from None
        return value
    if "json" in kind:
        raise ValueError("目标为 JSON，请使用 JSON 字段模式")
    if ignore and "html" not in kind:
        raise ValueError("忽略区域只适用于 HTML 网页")
    if mode == "css" or "html" in kind:
        document = Document()
        document.feed(body)
        document.close()
        ignored = {node for rule in ignore for node in selected_nodes(document, selector_parts(rule))}
        if mode == "css":
            selected = [node for node in selected_nodes(document, selector_parts(selector))
                        if not any(parent in ignored for parent in Document.ancestors(node))]
            if not selected:
                raise ValueError("CSS 区域未找到，原基线保留")
            value = " ".join(node.content(ignored) for node in selected)
        else:
            value = document.root.content(ignored)
    else:
        value = body
    value = " ".join(value.split())
    if not value:
        raise ValueError("提取结果为空，原基线保留")
    return value
