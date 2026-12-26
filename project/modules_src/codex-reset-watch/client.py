"""Read-only client and parser for codex-resets.com public v1 API."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from urllib.parse import urlsplit

import httpx

STATUS_URL = "https://codex-resets.com/api/v1/status"
RESETS_URL = "https://codex-resets.com/api/v1/resets"
SITE_URL = "https://codex-resets.com"
USER_AGENT = "TaskDock-CodexResetWatch/1.0"
MAX_RESPONSE_BYTES = 512 * 1024
DEFAULT_TIMEOUT = 10.0
MAX_RECENT_RESETS = 5
UTC8 = timezone(timedelta(hours=8))

TYPE_LABELS = {
    "regular": "普通全局",
    "banked": "备用重置",
}
COMPLETED_STATES = frozenset(
    {"completed", "done", "landed", "expired", "cancelled", "canceled", "inactive", "resolved"}
)


def safe_http_url(value):
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or len(text) > 500:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    if parts.username or parts.password:
        return ""
    return text


def parse_timestamp(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        # Guard against millisecond epochs.
        ts = float(value) / 1000.0 if abs(float(value)) > 1e12 else float(value)
        if ts < 0 or ts > 4102444800:  # 2100-01-01
            return None
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or len(raw) > 64:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    result = parsed.astimezone(timezone.utc)
    ts = result.timestamp()
    if ts < 0 or ts > 4102444800:  # 2100-01-01
        return None
    return result


def format_utc8(value):
    dt = value if isinstance(value, datetime) else parse_timestamp(value)
    if dt is None:
        return ""
    return dt.astimezone(UTC8).strftime("%Y-%m-%d %H:%M:%S UTC+8")


def format_elapsed_days_hours(seconds):
    total_seconds = max(0, int(seconds))
    total_hours = total_seconds // 3600
    days, hours = divmod(total_hours, 24)
    return f"{days} 天 {hours} 小时"


def normalize_reset_type(raw):
    if not isinstance(raw, str):
        return "unknown"
    text = raw.strip().lower()
    if not text:
        return "unknown"
    if "banked" in text:
        return "banked"
    if text in ("regular", "global", "standard"):
        return "regular"
    return text


def reset_type_label(reset_type):
    return TYPE_LABELS.get(reset_type, "其他")


def _clean_text(value, limit=280):
    if not isinstance(value, str):
        return ""
    compact = " ".join(value.split())
    return compact if len(compact) <= limit else compact[: limit - 1] + "…"


def _extract_source(item):
    source = item.get("source") if isinstance(item.get("source"), dict) else {}
    url = safe_http_url(source.get("url") or item.get("url"))
    author = _clean_text(source.get("author") or item.get("author"), limit=80)
    return url, author


def _parse_reset_item(item):
    if not isinstance(item, dict):
        return None
    raw_type = item.get("reset_type") or item.get("type") or item.get("kind")
    reset_type = normalize_reset_type(raw_type)
    announced_dt = parse_timestamp(
        item.get("announced_at") or item.get("reset_at") or item.get("created_at")
    )
    url, author = _extract_source(item)
    return {
        "id": _clean_text(str(item.get("id") or ""), limit=120),
        "reset_type": reset_type,
        "reset_type_label": reset_type_label(reset_type),
        "announced_at_ts": int(announced_dt.timestamp()) if announced_dt else None,
        "announced_at_utc8": format_utc8(announced_dt) if announced_dt else "",
        "text": _clean_text(item.get("text") or item.get("summary") or item.get("message"), limit=240),
        "source_url": url,
        "source_author": author,
    }


def _first_timestamp(mapping, keys):
    for key in keys:
        dt = parse_timestamp(mapping.get(key))
        if dt is not None:
            return dt
    return None


def _parse_upcoming_candidate(kind, payload):
    if not isinstance(payload, dict) or not payload:
        return None
    status = payload.get("status") or payload.get("state")
    if isinstance(status, str) and status.strip().lower() in COMPLETED_STATES:
        return None
    if payload.get("active") is False:
        return None
    raw_type = (
        payload.get("reset_type")
        or payload.get("type")
        or payload.get("kind")
        or payload.get("category")
    )
    if raw_type is not None:
        normalized_type = normalize_reset_type(raw_type)
        if normalized_type != "regular":
            return None
    else:
        normalized_type = "regular"

    expected_dt = _first_timestamp(
        payload,
        ("scheduled_for", "scheduled_at", "expected_at", "target_at", "reset_at", "starts_at", "eta", "window_end", "ends_at"),
    )
    announced_dt = _first_timestamp(
        payload,
        ("announced_at", "created_at", "started_at", "detected_at", "updated_at"),
    )
    text = _clean_text(
        payload.get("text")
        or payload.get("summary")
        or payload.get("message")
        or payload.get("title")
        or payload.get("reason")
        or payload.get("description"),
        limit=280,
    )
    url, author = _extract_source(payload)
    raw_id = payload.get("id") or payload.get("watch_id")
    if raw_id is None and isinstance(payload.get("source"), dict):
        raw_id = payload["source"].get("id")

    # Omit mutable container kind (active_watch vs scheduled_reset) so promotion does not duplicate mail.
    if raw_id not in (None, ""):
        dedup_key = f"reset:id:{_clean_text(str(raw_id), limit=120)}"
    elif expected_dt is not None:
        dedup_key = f"reset:expected:{int(expected_dt.timestamp())}"
    elif announced_dt is not None:
        dedup_key = f"reset:announced:{int(announced_dt.timestamp())}"
    else:
        digest = sha256(f"{normalized_type}|{text}|{url}".encode("utf-8")).hexdigest()[:16]
        dedup_key = f"reset:hash:{digest}"

    return {
        "kind": kind,
        "kind_label": "定时倒计时" if kind == "scheduled_reset" else "重置预告",
        "reset_type": normalized_type,
        "reset_type_label": reset_type_label(normalized_type),
        "expected_at_ts": int(expected_dt.timestamp()) if expected_dt else None,
        "expected_at_utc8": format_utc8(expected_dt) if expected_dt else "",
        "announced_at_ts": int(announced_dt.timestamp()) if announced_dt else None,
        "announced_at_utc8": format_utc8(announced_dt) if announced_dt else "",
        "text": text,
        "source_url": url or SITE_URL,
        "source_author": author,
        "dedup_key": dedup_key,
    }


def detect_upcoming_regular_reset(status_payload):
    data = status_payload.get("data") if isinstance(status_payload, dict) else None
    if not isinstance(data, dict):
        return None
    for kind in ("scheduled_reset", "active_watch"):
        candidate = _parse_upcoming_candidate(kind, data.get(kind))
        if candidate is not None:
            return candidate
    return None


def parse_snapshot(status_payload, resets_payload=None, *, now=None, limit=MAX_RECENT_RESETS):
    if not isinstance(status_payload, dict) or not isinstance(status_payload.get("data"), dict):
        raise ValueError("Invalid status response schema")
    data = status_payload["data"]
    stats = data.get("stats") if isinstance(data.get("stats"), dict) else {}
    now_dt = now if isinstance(now, datetime) else datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)

    recent_items = []
    if isinstance(resets_payload, dict) and isinstance(resets_payload.get("data"), list):
        for raw_item in resets_payload["data"]:
            parsed = _parse_reset_item(raw_item)
            if parsed is not None:
                recent_items.append(parsed)

    latest_parsed = _parse_reset_item(data.get("latest_reset"))
    if not recent_items and latest_parsed is not None:
        recent_items.append(latest_parsed)
    recent_items.sort(key=lambda item: item["announced_at_ts"] or -1, reverse=True)

    regular_candidates = [
        item["announced_at_ts"]
        for item in ([latest_parsed] if latest_parsed else []) + recent_items
        if item["reset_type"] == "regular" and item["announced_at_ts"] is not None
    ]
    last_regular_dt = (
        datetime.fromtimestamp(max(regular_candidates), tz=timezone.utc)
        if regular_candidates
        else parse_timestamp(stats.get("last_reset_at"))
    )

    elapsed_seconds = None
    elapsed_text = ""
    if last_regular_dt is not None:
        elapsed_seconds = max(0, int((now_dt - last_regular_dt).total_seconds()))
        elapsed_text = format_elapsed_days_hours(elapsed_seconds)

    avg_raw = stats.get("avg_interval_days")
    avg_interval_days = (
        round(float(avg_raw), 1)
        if isinstance(avg_raw, (int, float)) and not isinstance(avg_raw, bool) and avg_raw >= 0
        else None
    )
    total_raw = stats.get("total")
    total_resets = (
        int(total_raw)
        if isinstance(total_raw, int) and not isinstance(total_raw, bool) and total_raw >= 0
        else None
    )

    upcoming = detect_upcoming_regular_reset(status_payload)
    meta = status_payload.get("meta") if isinstance(status_payload.get("meta"), dict) else {}
    return {
        "has_upcoming": upcoming is not None,
        "upcoming": upcoming,
        "last_regular_at_ts": int(last_regular_dt.timestamp()) if last_regular_dt else None,
        "last_regular_at_utc8": format_utc8(last_regular_dt) if last_regular_dt else "",
        "elapsed_seconds": elapsed_seconds,
        "elapsed_text": elapsed_text,
        "avg_interval_days": avg_interval_days,
        "total_resets": total_resets,
        "recent_resets": recent_items[:limit],
        "api_generated_at_utc8": format_utc8(meta.get("generated_at")),
        "fetched_at_ts": int(now_dt.timestamp()),
        "fetched_at_utc8": format_utc8(now_dt),
    }


def _fetch_json(client, url):
    with client.stream("GET", url) as response:
        if response.status_code != 200:
            raise RuntimeError(f"HTTP {response.status_code}")
        chunks = []
        total = 0
        for chunk in response.iter_bytes():
            total += len(chunk)
            if total > MAX_RESPONSE_BYTES:
                raise ValueError("Response exceeds size limit")
            chunks.append(chunk)
    import json

    return json.loads(b"".join(chunks).decode("utf-8"))


def fetch_snapshot(*, timeout=DEFAULT_TIMEOUT, transport=None):
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    with httpx.Client(
        timeout=timeout,
        headers=headers,
        follow_redirects=False,
        transport=transport,
    ) as client:
        status_payload = _fetch_json(client, STATUS_URL)
        resets_payload = _fetch_json(client, RESETS_URL)
    return parse_snapshot(status_payload, resets_payload)
