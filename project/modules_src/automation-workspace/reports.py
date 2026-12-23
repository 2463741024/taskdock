def redemption_text(codes, outcomes, game_names):
    per_code = {}
    for biz, code, role, result in outcomes:
        per_code.setdefault((biz, code), []).append(f"- {role}：{result}")
    lines = ["自动兑换结果", ""]
    for biz, values in codes.items():
        for code in values:
            lines.append(f"{game_names[biz]} · {code}")
            lines.extend(per_code.get((biz, code), ["- 没有兑换结果"]))
            lines.append("")
    return "\n".join(lines)
