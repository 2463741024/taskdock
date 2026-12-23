import time
from functools import partial
from module_runtime import Addon

def create(context):
    sdk = context.require("automation-workspace")
    return Addon(exports={"redeem": partial(redeem, sdk), "consume": partial(consume, sdk)})

def consume(sdk, tasks, accounts, candidates, now):
    GAMES, redemption_text = sdk["games"], sdk["redemption_text"]
    processed = set()

    for ident, codes in tasks.store.pending_code_updates():
        outcomes = tasks.redeem(accounts, codes, scan_at=now)
        processed.update((biz, code.upper()) for biz, values in codes.items() for code in values)
        report = redemption_text(codes, outcomes, {biz: game.name for biz, game in GAMES.items()})
        tasks.store.complete_code_update(ident, report)
    retry_codes = {}
    for biz, codes in candidates.items():
        for candidate in codes:
            code = candidate.value
            key = biz, code.upper()
            if key not in processed and not tasks.store.code_expired(biz, code, now):
                retry_codes.setdefault(biz, []).append(code)
                processed.add(key)
    if retry_codes:
        tasks.redeem(accounts, retry_codes, scan_at=now)
    elif not processed:
        tasks.store.note("本轮未发现可兑换的新码")

def redeem(sdk, tasks, accounts, by_game, *, scan_at=None):
    APIError, masked, role_label = (sdk[key] for key in ("error", "masked", "role_label"))
    redeem_supported = sdk["redeem_supported"]
    FINAL_REDEMPTIONS, REDEEM_MESSAGES = sdk["final_redemptions"], sdk["redeem_messages"]
    results = []
    for account in accounts:
        label = masked(account["uid"])
        with tasks.connect() as client:
            try:
                roles = client.roles(account)
            except APIError as exc:
                tasks.store.note(f"{label} · {exc}")
                for biz, codes in by_game.items():
                    known_roles = [role for role in account.get("roles", [])
                                   if role[0] == biz and redeem_supported(role)]
                    targets = [role_label(account["uid"], role) for role in known_roles] or [label]
                    results.extend((biz, code, target, f"未尝试，{exc}")
                                   for code in codes for target in targets)
                continue
            found = set()
            for role in roles:
                biz = role[0]
                if not by_game.get(biz) or not redeem_supported(role):
                    continue
                found.add(biz)
                prefix = role_label(account["uid"], role)
                blocked = None
                for code in by_game[biz]:
                    saved = tasks.store.redemption_result(account, role, code)
                    if saved is not None:
                        previous_result = FINAL_REDEMPTIONS.get(saved, f"业务码 {saved}")
                        results.append((biz, code, prefix, f"{previous_result}（已有记录）"))
                        continue
                    if scan_at is not None and tasks.store.code_expired(biz, code, scan_at):
                        results.append((biz, code, prefix, "公告有效期已结束，未尝试兑换"))
                        continue
                    if blocked:
                        results.append((biz, code, prefix, f"本轮未尝试，{blocked}"))
                        continue
                    try:
                        retcode = client.redeem(account, role, code)
                    except APIError as exc:
                        tasks.store.note(f"{prefix} · {code} · {exc}")
                        results.append((biz, code, prefix, str(exc)))
                        blocked = str(exc)
                        continue
                    if retcode in FINAL_REDEMPTIONS:
                        tasks.store.set_redeemed(account, role, code, retcode)
                    message = FINAL_REDEMPTIONS.get(retcode) or REDEEM_MESSAGES.get(retcode, "兑换未完成")
                    detail = f"{message}（{retcode}）"
                    results.append((biz, code, prefix, detail))
                    tasks.store.note(f"{prefix} · {code} · {detail}")
                    if retcode in REDEEM_MESSAGES:
                        blocked = detail
                    else:
                        time.sleep(2)
            if not found:
                tasks.store.note(f"{label} · 没有对应的可兑换角色")
            for biz in by_game.keys() - found:
                results.extend((biz, code, label, "没有对应的可兑换角色") for code in by_game[biz])
    return results
