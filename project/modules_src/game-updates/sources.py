"""Public, fixed official sources. Never derive maintenance time from publish time."""
import html
import json
import re
import time
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

import httpx

TZ = timezone(timedelta(hours=8))
GAMES = {
    "hk4e": "原神", "hkrpg": "崩坏：星穹铁道", "nap": "绝区零",
    "bh3": "崩坏3", "bh2": "崩坏学园2", "nxx": "未定事件簿",
    "arknights": "明日方舟", "endfield": "明日方舟：终末地",
}
PLATFORM_GAMES = {
    "miyoushe": ("hk4e", "hkrpg", "nap", "bh3", "bh2", "nxx"),
    "skland": ("arknights", "endfield"),
}
GIDS = {"bh3": 1, "hk4e": 2, "bh2": 3, "nxx": 4, "hkrpg": 6, "nap": 8}
ANN = {
    "hk4e": ("https://hk4e-api.mihoyo.com/common/hk4e_cn/announcement/api/", "cn_gf01"),
    "hkrpg": ("https://hkrpg-api.mihoyo.com/common/hkrpg_cn/announcement/api/", "prod_gf_cn"),
}
NEWS = "https://bbs-api-static.miyoushe.com/painter/wapi/getNewsList"
HG = {"arknights": "https://ak.hypergryph.com/news",
      "endfield": "https://endfield.hypergryph.com/zh-cn/news"}
OFFICIAL = {"hk4e": "https://ys.mihoyo.com/main/news", "hkrpg": "https://sr.mihoyo.com/news"}
CMS = {
    "bh3": ("https://act-api-takumi-static.mihoyo.com/content_v2_user/app/b9d5f96cd69047eb/", 693,
            "https://www.bh3.com/news/"),
    "nap": ("https://api-takumi-static.mihoyo.com/content_v2_user/app/706fd13a87294881/", 279,
            "https://zzz.mihoyo.com/news/"),
}
FULL_DATE = (r"(?P<y>20\d{2})[年/.\-](?P<m>\d{1,2})[月/.\-](?P<d>\d{1,2})日?"
             r"\s*(?:[（(][^）)\n]{1,10}[）)]\s*)?(?P<h>\d{1,2})[:：](?P<mi>\d{2})")


class SourceError(ValueError):
    pass


class Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        if tag in ("br", "p", "div", "li"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        if tag in ("p", "div", "li"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def plain(value):
    parser = Text()
    parser.feed(value if isinstance(value, str) else "")
    parser.close()
    second = Text()
    second.feed(html.unescape("".join(parser.parts)))
    second.close()
    return "\n".join(line.strip() for line in "".join(second.parts).splitlines() if line.strip())


def clean(value):
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", " ", plain(value))[:240].strip()


def candidate(title):
    if any(word in title.lower() for word in
           ("测试", "beta", "工具", "启动器", "修复", "结束", "完成", "补偿",
            "云·", "云・", "云游戏", "优化", "已知问题", "纪行", "勋礼", "商店", "资源包")):
        return False
    if any(word in title for word in ("预下载", "预更新")) and "更新通知" not in title:
        return False
    return bool(re.search(r"版本.{0,40}(?:更新|维护)(?:公告|说明|通知|时间|停机|停服)|版本更新", title))


def partial_time(text, published):
    if not isinstance(published, (int, float)):
        return None
    match = re.search(r"(?P<m>\d{1,2})月(?P<d>\d{1,2})日\s*"
                      r"(?:[（(][^）)\n]{1,10}[）)]\s*)?(?P<h>\d{1,2})[:：](?P<mi>\d{2})", text)
    if not match:
        return None
    base = datetime.fromtimestamp(published, TZ)
    dates = []
    for year in (base.year - 1, base.year, base.year + 1):
        try:
            date = datetime(year, *map(int, match.groups()), tzinfo=TZ)
            if -86400 <= date.timestamp() - published <= 90 * 86400:
                dates.append(date)
        except ValueError:
            pass
    return int(dates[0].timestamp()) if len(dates) == 1 else None


def timing(body, title="", published=None):
    """Only explicit maintenance clauses, never activity/preload/reward dates."""
    text = plain(body)
    for label in re.finditer(r"(?:更新|停服|停机)?维护时间|更新时间|停服时间", text):
        section = text[label.end():label.end() + 240]
        match = re.search(FULL_DATE, section)
        if not match:
            first = section.strip("〓:： \n】]【[").splitlines()[0] if section.strip("〓:： \n】]【[") else ""
            value = partial_time(first, published)
            if value is not None and re.match(r"\d{1,2}月\d{1,2}日", first):
                return value, first[:160]
        if not match or section[:match.start()].strip("〓:： \n】]【["):
            continue
        try:
            fields = {k: int(v) for k, v in match.groupdict().items()}
            start = int(datetime(fields["y"], fields["m"], fields["d"], fields["h"],
                                 fields["mi"], tzinfo=TZ).timestamp())
            line = section[:match.end() + 60].strip("〓:： \n】]【[").splitlines()[0]
            return start, line
        except ValueError:
            continue
    # An official title can contain the exact maintenance date but omit its year.
    # Bind that year to the official publication timestamp, not the local clock.
    value = partial_time(title, published)
    if value is not None:
        return value, clean(title)
    return None, ""


def record(game, ident, title, body, url, published=None):
    title = clean(title)
    if not candidate(title):
        return None
    version = re.search(r"(?<![\d.])(\d{1,2}\.\d{1,2}(?:\.\d{1,2})?)\s*版本", title)
    start, evidence = timing(body, title, published)
    key = version[1] if version else "post-" + str(ident)
    return dict(id=game + ":" + key, game=game, version=version[1] if version else "",
                title=title, start=start, evidence=evidence, url=url, official_id=str(ident),
                published=published, body=plain(body)[:12000])


def flight(text):
    chunks = re.findall(r"self\.__next_f\.push\((\[.*?\])\)</script>", text)
    parts = []
    for chunk in chunks:
        value = json.loads(chunk)
        if len(value) > 1 and isinstance(value[1], str):
            parts.append(value[1])
    if not parts:
        raise SourceError("官网新闻结构已变化")
    return "".join(parts)


def object_after(text, key):
    match = re.search(re.escape('"' + key + '"') + r"\s*:\s*", text)
    if not match:
        raise SourceError("官网新闻字段缺失")
    try:
        return json.JSONDecoder().raw_decode(text[match.end():])[0]
    except ValueError:
        raise SourceError("官网新闻数据无效") from None


def article_body(text):
    data = object_after(text, "data")
    if isinstance(data, str) and re.fullmatch(r"\$[0-9a-f]+", data):
        match = re.search(r"(?:^|\n)" + data[1:] + r":T([0-9a-f]+),", text)
        if not match:
            raise SourceError("官网正文引用无效")
        try:
            size = int(match[1], 16)
            return text[match.end():].encode("utf-8")[:size].decode("utf-8")
        except (ValueError, UnicodeError):
            raise SourceError("官网正文长度无效") from None
    if isinstance(data, str):
        return data
    raise SourceError("官网正文结构已变化")


class Client:
    def __init__(self, *, transport=None, stopping=None):
        self.transport, self.stopping, self.deadline = transport, stopping, 0

    def get(self, client, url, **params):
        if self.stopping and self.stopping.is_set():
            raise SourceError("插件正在停止")
        if time.monotonic() > self.deadline:
            raise SourceError("本轮公告检查已超时")
        try:
            with client.stream("GET", url, params=params or None) as response:
                response.raise_for_status()
                data, size = [], 0
                for chunk in response.iter_bytes():
                    if self.stopping and self.stopping.is_set():
                        raise SourceError("插件正在停止")
                    size += len(chunk)
                    if size > 4_000_000 or time.monotonic() > self.deadline:
                        raise SourceError("官方响应过大或读取超时")
                    data.append(chunk)
            return b"".join(data).decode("utf-8")
        except (httpx.HTTPError, UnicodeError):
            raise SourceError("官方来源暂不可用") from None

    def api(self, client, url, **params):
        try:
            value = json.loads(self.get(client, url, **params))
            if value.get("retcode") != 0 or not isinstance(value.get("data"), dict):
                raise ValueError()
            return value["data"]
        except (ValueError, AttributeError):
            raise SourceError("官方公告接口响应无效") from None

    def fetch(self, game):
        self.deadline = time.monotonic() + 40
        with httpx.Client(timeout=httpx.Timeout(8, connect=4), follow_redirects=False,
                          transport=self.transport, trust_env=False,
                          headers={"User-Agent": "TaskDock-GameUpdates/1.0"}) as client:
            if game in ANN:
                return self.announcements(client, game)
            if game in HG:
                return self.hypergryph(client, game)
            if game in CMS:
                return self.content_site(client, game)
            return self.community(client, game)

    def content_site(self, client, game):
        root, channel, page = CMS[game]
        rows = self.api(client, root + "getContentList", sLangKey="zh-cn",
                        iChanId=channel, iPageSize=50, iPage=1).get("list")
        if not isinstance(rows, list):
            raise SourceError("官网公告结构已变化")
        result = []
        for row in rows:
            ident = str(row.get("iInfoId", ""))
            if not ident.isdigit():
                continue
            try:
                published = int(datetime.strptime(row["dtStartTime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ).timestamp())
            except (KeyError, ValueError, TypeError):
                published = None
            item = record(game, ident, row.get("sTitle"), row.get("sContent", ""), page + ident, published)
            if item:
                result.append(item)
        return result, ""

    def announcements(self, client, game):
        root, region = ANN[game]
        params = dict(game=game, game_biz=game + "_cn", lang="zh-cn", bundle_id=game + "_cn",
                      platform="pc", region=region, level=60, uid=100000000)
        data = self.api(client, root + "getAnnList", **params)
        sections = data.get("list")
        if not isinstance(sections, list):
            raise SourceError("官方公告列表结构已变化")
        contents, warning = {}, ""
        try:
            rows = self.api(client, root + "getAnnContent", **params).get("list")
            if not isinstance(rows, list):
                raise SourceError("官方公告正文结构已变化")
            contents = {str(row["ann_id"]): row.get("content", "") for row in rows}
        except SourceError:
            warning = "公告正文暂不可用；未确认时间不发送提醒"
        result = []
        for section in sections:
            for row in section.get("list", []):
                ident = str(row.get("ann_id", ""))
                item = record(game, ident, row.get("title"), contents.get(ident, ""), OFFICIAL[game])
                if item:
                    result.append(item)
        return result, warning

    def community(self, client, game):
        rows = self.api(client, NEWS, gids=GIDS[game], type=1, page_size=50,
                        last_id=0, client_type=4).get("list")
        if not isinstance(rows, list):
            raise SourceError("米游社公告结构已变化")
        result = []
        for row in rows:
            post = row.get("post", row)
            ident = str(post.get("post_id", ""))
            if not ident.isdigit():
                continue
            published = post.get("created_at")
            if not isinstance(published, (int, float)):
                published = None
            item = record(game, ident, post.get("subject", post.get("title", "")),
                          post.get("content", ""), "https://www.miyoushe.com/" +
                          {"bh3": "bh3", "bh2": "bh2", "nxx": "wd", "nap": "zzz"}[game] +
                          "/article/" + ident, published)
            if item:
                result.append(item)
        return result, ("部分公告正文未公开；仅使用明确的维护时间，不推算版本日期"
                        if any(item["start"] is None for item in result) else "")

    def hypergryph(self, client, game):
        root = HG[game]
        decoded = flight(self.get(client, root))
        rows = (object_after(decoded, "initialData").get("LATEST", {}).get("list")
                if game == "arknights" else object_after(decoded, "bulletins"))
        if not isinstance(rows, list):
            raise SourceError("官网公告列表结构已变化")
        result = []
        for row in rows:
            title, ident = clean(row.get("title")), str(row.get("cid", ""))
            if not candidate(title) or not ident.isdigit():
                continue
            url = root + "/" + ident
            detail = flight(self.get(client, url))
            # News bodies are JSON strings in the official server-rendered payload.
            body = article_body(detail)
            item = record(game, ident, title, body, url, row.get("displayTime"))
            if item:
                result.append(item)
            if len(result) >= 8:
                break
        return result, ""
