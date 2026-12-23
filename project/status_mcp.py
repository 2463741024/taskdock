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
    "description": "Read TaskDock health, plugin states, and aggregate schedules.",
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
        degraded = bool(hub.errors or hub.catalog_errors)
    current = snapshot(Context(hub.root, Path(__file__).parent, hub, ()),
                       capabilities=PROVIDERS)
    unavailable = {row["provider"] for row in current["errors"]}
    schedules = {
        label: {"next_at": None, "states": {}, "available": source not in unavailable}
        for source, label in PROVIDERS.items()
    }
    for row in current["items"]:
        label = PROVIDERS[row["key"].split(":", 1)[0]]
        summary = schedules[label]
        state = row["state"]
        summary["states"][state] = summary["states"].get(state, 0) + 1
        at = row.get("next_at", row["planned_at"] if state in FUTURE_STATES else None)
        if at is not None and at >= current["at"]:
            if summary["next_at"] is None or at < summary["next_at"]:
                summary["next_at"] = at
    for summary in schedules.values():
        summary["available"] &= bool(summary["states"])
    return {"version": FRAMEWORK_VERSION, "health": {"ok": True, "degraded": degraded},
            "plugins": plugins, "plugins_truncated": len(installed) > len(plugins),
            "schedules": schedules}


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
