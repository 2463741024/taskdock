"""Loopback-only, stateless MCP status endpoint."""

import re
import secrets
from pathlib import Path

from flask import Flask, jsonify, request
from werkzeug.exceptions import BadRequest

from module_runtime import Context, FRAMEWORK_VERSION
from task_timeline import snapshot


PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
MAX_BODY = 8192
TOOL_NAME = "taskdock_status"
TOOL = {
    "name": TOOL_NAME,
    "description": "Read TaskDock plugin and scheduler health, aggregate schedules, overdue counts, and paused source counts.",
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    "annotations": {"readOnlyHint": True, "openWorldHint": False},
}
PROVIDERS = {
    "schedule.timeline.miyoushe.v1": "miyoushe",
    "schedule.timeline.ai.v1": "ai-checkin",
    "schedule.timeline.skland.v1": "skland",
}
LAST_STATUS = {"调用完成": "completed", "调用异常": "failed"}
FUTURE_STATES = {"waiting", "retry"}
TIMELINE_PREFIX = "schedule.timeline."
SCHEDULER_FIELDS = (
    "scheduler_state", "last_outcome", "consecutive_errors", "last_tick_at",
    "last_completed_at", "last_success_at", "running_since", "last_error_at",
    "last_error_type", "last_duration_ms",
)


def _schedule_summaries(context, current):
    # Empty providers have no rows in the snapshot. Discover names without calling them again.
    sources = set(context.optional_all(TIMELINE_PREFIX))
    sources.update(row["key"].partition(":")[0] for row in current["items"])
    sources.update(row["provider"] for row in current["errors"])
    labels = PROVIDERS.copy()
    used = set(labels.values())
    for source in sorted(sources - PROVIDERS.keys()):
        name = re.sub(r"\.v[0-9]+$", "", source.removeprefix(TIMELINE_PREFIX))
        base = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-_") or "provider"
        label = base
        suffix = 2
        while label in used:
            label = f"{base}-{suffix}"
            suffix += 1
        labels[source] = label
        used.add(label)

    schedules = {label: {"next_at": None, "states": {}, "available": False}
                 for label in labels.values()}
    for row in current["items"]:
        summary = schedules[labels[row["key"].partition(":")[0]]]
        summary["available"] = True
        state = row["state"]
        summary["states"][state] = summary["states"].get(state, 0) + 1
        at = row.get("next_at", row["planned_at"] if state in FUTURE_STATES else None)
        if at is not None and at >= current["at"]:
            if summary["next_at"] is None or at < summary["next_at"]:
                summary["next_at"] = at
    return schedules


def read_status(hub):
    with hub.lock:
        last_runs = hub.last_runs()
        installed = hub.installed()
        plugins = []
        for name, meta in sorted(installed.items())[:100]:
            item = {
                "id": name, "version": meta["version"], "enabled": meta["running"],
                "active": name in hub.active and name not in hub.stopping,
            }
            last = last_runs.get(name)
            if last and last["status"] in LAST_STATUS:
                item["last_run"] = {"at": last["at"], "status": LAST_STATUS[last["status"]]}
            plugins.append(item)
        hub_degraded = bool(hub.errors or hub.catalog_errors)

    # scheduler_health takes its own lock and must run outside hub.lock.
    records = hub.scheduler_health()
    schedulers = {
        name: {field: records[name][field] for field in SCHEDULER_FIELDS}
        for name in sorted(records)[:100]
    }
    degraded_schedulers = sum(row["scheduler_state"] == "degraded" for row in records.values())
    manager = hub.manager
    sources = manager.source_status()["sources"] if manager is not None else ()
    paused_sources = sum(row["enabled"] and row["degraded"] for row in sources)
    context = Context(hub.root, Path(__file__).parent, hub, ())
    current = snapshot(context)
    health = {
        "ok": True,
        "degraded": bool(hub_degraded or degraded_schedulers or current["overdue"] or paused_sources),
        "degraded_schedulers": degraded_schedulers,
        "max_consecutive_errors": max((row["consecutive_errors"] for row in records.values()), default=0),
        "overdue_tasks": current["overdue"],
        "paused_sources": paused_sources,
    }
    return {"version": FRAMEWORK_VERSION, "health": health,
            "plugins": plugins, "plugins_truncated": len(installed) > len(plugins),
            "schedulers": schedulers, "schedules": _schedule_summaries(context, current)}


def create_mcp_app(hub, token):
    if not re.fullmatch(r"[A-Za-z0-9._~-]{32,256}", token):
        raise ValueError("TASKDOCK_MCP_TOKEN must be an independent URL-safe value of 32 to 256 characters")
    expected = ("Bearer " + token).encode("ascii")
    app = Flask(__name__, static_folder=None)
    app.config.update(TRUSTED_HOSTS=["127.0.0.1", "localhost"], MAX_CONTENT_LENGTH=MAX_BODY)

    @app.after_request
    def headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    def error(code, message, ident=None, http_status=200):
        return jsonify(jsonrpc="2.0", id=ident, error={"code": code, "message": message}), http_status

    @app.route("/mcp", methods=["GET", "DELETE", "POST"], provide_automatic_options=False)
    def endpoint():
        if request.remote_addr != "127.0.0.1" or "Origin" in request.headers:
            return "", 403
        authorization = request.headers.get("Authorization", "").encode("utf-8")
        if not secrets.compare_digest(expected, authorization):
            return "", 401, {"WWW-Authenticate": "Bearer"}
        if request.method != "POST":
            return "", 405, {"Allow": "POST"}
        if request.mimetype != "application/json":
            return error(-32600, "Expected application/json", http_status=415)
        version = request.headers.get("MCP-Protocol-Version")
        if version is not None and version not in PROTOCOL_VERSIONS:
            return error(-32600, "Unsupported protocol version", http_status=400)
        try:
            payload = request.get_json()
        except (BadRequest, RecursionError):
            return error(-32700, "Parse error", http_status=400)
        if (not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0"
                or not isinstance(payload.get("method"), str)):
            return error(-32600, "Invalid Request", http_status=400)
        ident = payload.get("id")
        if "id" not in payload:
            return "", 202
        if type(ident) not in (str, int):
            return error(-32600, "Invalid Request", http_status=400)
        method = payload["method"]
        params = payload.get("params", {})
        if not isinstance(params, dict):
            return error(-32602, "Invalid params", ident)
        if method == "initialize":
            requested = params.get("protocolVersion")
            client = params.get("clientInfo")
            if (not isinstance(requested, str) or not requested
                    or not isinstance(params.get("capabilities"), dict)
                    or not isinstance(client, dict)
                    or any(not isinstance(client.get(key), str) or not client[key]
                           for key in ("name", "version"))):
                return error(-32602, "Invalid initialization parameters", ident)
            result = {
                "protocolVersion": requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "taskdock-status", "version": FRAMEWORK_VERSION},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [TOOL]}
        elif method == "tools/call":
            if params.get("name") != TOOL_NAME or params.get("arguments", {}) != {}:
                return error(-32602, "Unknown tool or invalid arguments", ident)
            try:
                status = read_status(hub)
            except Exception:
                result = {"isError": True, "content": [{"type": "text", "text": "TaskDock status unavailable"}]}
            else:
                result = {"structuredContent": status,
                          "content": [{"type": "text", "text": app.json.dumps(status)}]}
        else:
            return error(-32601, "Method not found", ident)
        return jsonify(jsonrpc="2.0", id=ident, result=result)

    return app
