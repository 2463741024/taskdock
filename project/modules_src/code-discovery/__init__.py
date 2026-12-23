from functools import partial
from module_runtime import Addon

def create(context):
    return Addon(exports={"collect": partial(collect, context.require("automation-workspace"))})

def collect(sdk, tasks, now):
    GAMES, APIError = sdk["games"], sdk["error"]
    candidates = {}
    with tasks.connect() as client:
        for biz, game in GAMES.items():
            if game.gid:
                try:
                    live_codes = client.live_codes(game, now)
                    if live_codes:
                        candidates[biz] = live_codes
                except APIError as exc:
                    tasks.store.note(str(exc))
        if tasks.store.settings()["github_codes"]:
            try:
                feed_codes = client.genshin_feed_codes(now)
                if feed_codes:
                    candidates.setdefault("hk4e_cn", []).extend(feed_codes)
            except APIError as exc:
                tasks.store.note(str(exc))
    return candidates
