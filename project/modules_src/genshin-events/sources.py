"""Public official sources only; announcement visibility dates are not event dates."""
import html
import json
import re
import time
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import urlencode

import httpx

TZ = timezone(timedelta(hours=8))
ANN_ROOT = "https://hk4e-api.mihoyo.com/common/hk4e_cn/announcement/api/"
OFFICIAL_NEWS = "https://ys.mihoyo.com/main/news"
LEGACY_ANNOUNCEMENT = "https://webstatic.mihoyo.com/hk4e/announcement/index.html"
ANN_QUERY = urlencode(dict(game="hk4e", game_biz="hk4e_cn", lang="zh-cn",
                          bundle_id="hk4e_cn", platform="pc", region="cn_gf01",
                          level=55, uid=100000000))
NEWS = "https://bbs-api-static.miyoushe.com/painter/wapi/getNewsList"
DETAIL = "https://bbs-api.miyoushe.com/post/wapi/getPostFull"
LABELS = ("整体活动时间", "活动持续时间", "活动时间", "祈愿时间", "开放时间", "领取时间", "持续时间")
STAMP = (r"(?P<y>\d{4})[/.\-年](?P<m>\d{1,2})[/.\-月](?P<d>\d{1,2})日?"
         r"\s*(?P<h>\d{1,2})[:：](?P<mi>\d{2})(?:[:：](?P<s>\d{2}))?")
VERSION_OPEN = re.compile(
    r"[0-9]{1,2}\.[0-9]{1,2}\s*版本\s*(?:期间\s*(?:持续)?\s*开放|更新后\s*"
    r"(?:(?P<permanent>永久开放)|(?:至|到)\s*[0-9]{1,2}\.(?:[0-9]{1,2}|[xX])\s*版本\s*结束前))"
    r"[。！!]?"
)


class SourceError(ValueError):
    pass


class TextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        if tag in ("p", "div", "br", "li", "tr", "h1", "h2", "h3"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        if tag in ("p", "div", "li", "tr"):
            self.parts.append("\n")

    def handle_data(self, text):
        if not self.skip:
            self.parts.append(text)


def plain(value):
    if not isinstance(value, str):
        return ""
    parser = TextParser()
    parser.feed(value[:1_000_000])
    # Official timestamp tags can be HTML-escaped inside another HTML document.
    parser2 = TextParser()
    parser2.feed(html.unescape("".join(parser.parts)))
    return "\n".join(line.strip() for line in "".join(parser2.parts).splitlines() if line.strip())


def title_text(value):
    text = re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", " ", plain(value))
    return " ".join(text.split())[:240]


def event_timing(text):
    for label in LABELS:
        match = re.search(r"(?:〓\s*)?" + label + r"(?:\s*〓)?\s*[:：]?", text)
        if not match:
            continue
        section = re.split(r"〓[^〓\n]+〓", text[match.end():], maxsplit=1)[0][:700]
        lines = section.strip().splitlines()
        relative = VERSION_OPEN.fullmatch(lines[0].strip()) if lines else None
        if relative:
            phase = "permanent" if relative["permanent"] else "version"
            return None, None, {"phase": phase, "text": re.sub(r"\s+", "", relative[0]).rstrip("。！!")}
        dates = list(re.finditer(STAMP, section))
        if len(dates) < 2:
            continue
        first, second = dates[:2]
        # Do not infer "after version update" or mix dates from different phases.
        if not re.fullmatch(r"\s*(?:~|～|至|到|[-—–])\s*",
                            section[first.end():second.start()]):
            continue
        try:
            values = []
            for date in (first, second):
                fields = {key: int(value or 0) for key, value in date.groupdict().items()}
                values.append(int(datetime(fields["y"], fields["m"], fields["d"], fields["h"],
                                           fields["mi"], fields["s"], tzinfo=TZ).timestamp()))
            if values[1] > values[0]:
                return values[0], values[1], None
        except (ValueError, OverflowError):
            pass
    return None, None, None


def event_range(content):
    return event_timing(plain(content))[:2]


def category(title, *, community=False):
    if "网页活动" in title or "H5活动" in title:
        return "web"
    if "祈愿" in title:
        return "gacha"
    if community or any(word in title for word in ("有奖", "抽奖", "征集", "话题", "同人")):
        return "community"
    if "活动" in title and not any(word in title for word in ("纪行", "礼包", "修复")):
        return "game"
    return None


def web_name(title):
    for match in re.finditer(r"[「《“]([^」》”]{2,60})[」》”]", title):
        if match[1] not in ("原神", "Genshin Impact"):
            return match[1]
    return None


class Client:
    def __init__(self, *, transport=None, stopping=None):
        self.transport = transport
        self.stopping = stopping
        self.deadline = 0

    def get(self, client, url, **params):
        if self.stopping and self.stopping.is_set():
            raise SourceError("插件正在停止")
        if self.deadline and time.monotonic() >= self.deadline:
            raise SourceError("本轮同步已达到时间上限")
        try:
            with client.stream("GET", url, params=params or None) as response:
                response.raise_for_status()
                parts, size = [], 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > 4_000_000 or (self.deadline and time.monotonic() >= self.deadline):
                        raise SourceError("官方响应过大或读取超时")
                    if self.stopping and self.stopping.is_set():
                        raise SourceError("插件正在停止")
                    parts.append(chunk)
                value = json.loads(b"".join(parts))
        except httpx.HTTPStatusError as exc:
            raise SourceError(f"官方接口 HTTP {exc.response.status_code}") from None
        except (httpx.HTTPError, ValueError) as exc:
            if isinstance(exc, SourceError):
                raise
            raise SourceError("官方接口连接失败或响应无效") from None
        if (not isinstance(value, dict) or value.get("retcode") != 0
                or not isinstance(value.get("data"), dict)):
            raise SourceError("官方接口业务响应异常")
        return value["data"]

    def fetch(self, source):
        self.deadline = time.monotonic() + 45
        with httpx.Client(timeout=httpx.Timeout(8, connect=4), follow_redirects=False,
                          transport=self.transport, trust_env=False,
                          headers={"User-Agent": "TaskDock-Events/1.0"}) as client:
            return self.game(client) if source == "game" else self.web(client)

    def game(self, client):
        data = self.get(client, ANN_ROOT + "getAnnList?" + ANN_QUERY)
        categories = data.get("list")
        if not isinstance(categories, list):
            raise SourceError("官方公告列表结构已变化")
        selected = next((item.get("list") for item in categories
                         if isinstance(item, dict) and item.get("type_id") == 1), None)
        if not isinstance(selected, list):
            raise SourceError("官方活动分类缺失")
        selected = list(selected)
        for section in categories:
            if (isinstance(section, dict) and section.get("type_id") not in (1, 2)
                    and isinstance(section.get("list"), list)):
                selected.extend(section["list"])
        warning, content = "", {}
        try:
            rows = self.get(client, ANN_ROOT + "getAnnContent?" + ANN_QUERY).get("list")
            if not isinstance(rows, list):
                raise SourceError("官方公告正文结构已变化")
            content = {str(row.get("ann_id")): row.get("content", "")
                       for row in rows if isinstance(row, dict)}
        except SourceError:
            warning = "公告正文暂不可用；未确认的活动时间不参与定时提醒"
        events, seen = [], set()
        for row in selected:
            if not isinstance(row, dict):
                raise SourceError("官方活动条目结构已变化")
            title = title_text(row.get("title", ""))
            if not title:
                raise SourceError("官方活动标题无效")
            kind = category(title)
            ident = str(row.get("ann_id", ""))
            if kind is None:
                continue
            if not ident.isdigit():
                raise SourceError("官方活动编号无效")
            if ident in seen:
                continue
            seen.add(ident)
            body = plain(content.get(ident, ""))
            start, end, timing = event_timing(body)
            events.append(dict(id="ann:" + ident, source="game", title=title, category=kind,
                               start=start, end=end, published=None, name=web_name(title),
                               time_checked=bool(body), announcement=body[:12000], timing=timing,
                               url=OFFICIAL_NEWS))
        return events, warning

    def web(self, client):
        data = self.get(client, NEWS, client_type=4, gids=2, type=2, page_size=20, last_id=0)
        rows = data.get("list")
        if not isinstance(rows, list):
            raise SourceError("米游社活动列表结构已变化")
        events, warning, detail_attempts = [], "", 0
        for row in rows:
            post = row.get("post") if isinstance(row, dict) else None
            if not isinstance(post, dict):
                raise SourceError("米游社活动条目结构已变化")
            title = title_text(post.get("subject", ""))
            kind = category(title, community=True)
            ident = str(post.get("post_id", ""))
            if not ident.isdigit() or not title:
                raise SourceError("米游社活动编号或标题无效")
            content = post.get("content") or ""
            if not content and kind == "web" and detail_attempts < 3:
                detail_attempts += 1
                try:
                    detail = self.get(client, DETAIL, post_id=ident)
                    full = detail.get("post")
                    if not isinstance(full, dict) or not isinstance(full.get("post"), dict):
                        raise SourceError("网页活动正文结构已变化")
                    content = full["post"].get("content") or ""
                except SourceError:
                    warning = "部分网页活动正文受限；保留官方链接，未确认时间不参与定时提醒"
            start, end, timing = event_timing(plain(content))
            published = post.get("created_at")
            events.append(dict(id="post:" + ident, source="web", title=title, category=kind,
                               start=start, end=end,
                               time_checked=bool(content), timing=timing,
                               published=published if type(published) is int else None,
                               name=web_name(title), url="https://www.miyoushe.com/ys/article/" + ident))
        return events, warning
