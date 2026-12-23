"""Read-only probe of public game announcement endpoints; no credentials."""
import importlib.util
import json
import sys
import re
from pathlib import Path

import httpx
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    folder = ROOT / "modules_src" / "game-updates"
    spec = importlib.util.spec_from_file_location("probe_updates", folder / "__init__.py",
                                                submodule_search_locations=[str(folder)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    from probe_updates.sources import Client, GAMES
    if "--bh3" in sys.argv:
        root = "https://act-api-takumi-static.mihoyo.com/content_v2_user/app/b9d5f96cd69047eb/getContentList"
        for key in ("iChannelId", "sChanId", "iChanId", "channel_id"):
            value = httpx.get(root, params={"sLangKey": "zh-cn", "iPageSize": 10, "iPage": 1, key: 693},
                              timeout=8).json()
            rows = (value.get("data") or {}).get("list", [])
            print(key, value.get("retcode"), json.dumps([(r.get("sChanId"), r.get("sTitle")) for r in rows[:4]]),
                  flush=True)
        return
    if "--config" in sys.argv:
        from urllib.parse import urljoin
        for url in ("https://www.bh3.com/news", "https://wd.mihoyo.com/"):
            response = httpx.get(url, timeout=8)
            scripts = re.findall(r'<script[^>]+src="([^"]+)"', response.content.decode("utf-8"))
            print(url, scripts, flush=True)
            for script in scripts:
                if "/_nuxt/" not in script:
                    continue
                try:
                    code = httpx.get(urljoin(url, script), timeout=5).content.decode("utf-8")
                    matches = re.findall(r".{0,70}(?:appKey|app_key|newApiBase|content_v2_user|getContentList|LATEST:|NEWS:).{0,160}", code)
                    print(script, json.dumps(matches, ensure_ascii=True)[:13000], flush=True)
                except httpx.HTTPError:
                    print(script, "unavailable", flush=True)
        return
    for game in sys.argv[1:] or GAMES:
        try:
            rows, warning = Client().fetch(game)
            print(json.dumps(dict(game=game, count=len(rows), warning=warning,
                                  records=[{k: row[k] for k in ("title", "start", "evidence", "url")}
                                           for row in rows[:3]],
                                  excerpts=[re.findall(r".{0,20}(?:维护|更新时间).{0,100}", row["body"])[:8]
                                            for row in rows[:3]]), ensure_ascii=True), flush=True)
        except Exception as exc:
            print(json.dumps(dict(game=game, error=str(exc)), ensure_ascii=True), flush=True)


if __name__ == "__main__":
    main()
