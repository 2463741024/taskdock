import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from flask import Request
from module_runtime import FRAMEWORK_VERSION, Hub
from status_mcp import MAX_BODY, PROTOCOL_VERSIONS, TOOL_NAME, create_mcp_app, read_status
from test_runtime import create_app, release
from test_skland import load_plugin


class StatusMcpTests(unittest.TestCase):
    def setUp(self):
        work = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(work)
        release(root, "sample", "1.0.0", """
import time
from module_runtime import Addon

def create(context):
    def schedule():
        return [dict(key="private-id", title="private-account", state="completed",
                     planned_at=time.time() - 3600, next_at=time.time() + 3600)]

    return Addon(exports={"check": lambda: None},
                 capabilities={"schedule.timeline.ai.v1": schedule})
""")
        self.main = create_app(root / "data", root, background=False, bootstrap=False)
        self.hub = self.main.extensions["taskdock"]
        self.addCleanup(self.hub.close)
        self.hub.install("local", "sample", "1.0.0")
        self.hub.change("sample", "start")
        self.hub.active["sample"].exports["check"]()
        self.token = "mcp-fixture-" + "x" * 32
        self.client = create_mcp_app(self.hub, self.token).test_client()
        self.auth = {"Authorization": "Bearer " + self.token}

    def rpc(self, method, params=None, **options):
        payload = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            payload["params"] = params
        options.setdefault("headers", self.auth)
        return self.client.post("/mcp", json=payload, **options)

    def test_access_is_independent_of_management_and_not_browser_accessible(self):
        self.assertEqual(self.main.test_client().post("/mcp").status_code, 404)
        self.assertEqual(self.rpc("ping", headers={}).status_code, 401)
        self.assertEqual(self.rpc("ping", headers={"X-TaskDock-Token": self.token}).status_code, 401)
        self.assertEqual(self.rpc("ping", headers={**self.auth, "Origin": "null"}).status_code, 403)
        self.assertEqual(self.rpc("ping", headers={**self.auth, "Host": "evil.invalid"}).status_code, 400)
        self.assertEqual(self.rpc("ping", environ_overrides={"REMOTE_ADDR": "192.0.2.3"}).status_code, 403)
        self.assertEqual(self.client.get("/mcp", headers=self.auth).status_code, 405)

    def test_protocol_and_input_limits(self):
        for version in PROTOCOL_VERSIONS:
            initialized = self.rpc("initialize", {"protocolVersion": version, "capabilities": {},
                                                  "clientInfo": {"name": "fixture", "version": "1"}}).json["result"]
            self.assertEqual(initialized["protocolVersion"], version)
            self.assertEqual(initialized["serverInfo"]["version"], FRAMEWORK_VERSION)
        invalid = self.rpc("initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(invalid.json["error"]["code"], -32602)
        for body, expected in (("{", -32700), ("null", -32600)):
            response = self.client.post("/mcp", data=body, headers=self.auth, content_type="application/json")
            self.assertEqual(response.json["error"]["code"], expected)
        listed = self.rpc("tools/list").json["result"]["tools"]
        self.assertEqual([row["name"] for row in listed], [TOOL_NAME])
        notice = self.client.post("/mcp", headers=self.auth,
                                  json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(notice.status_code, 202)
        self.assertEqual(self.rpc("tools/call", {"name": "run_job"}).json["error"]["code"], -32602)
        unknown = self.rpc("tools/call", {"name": TOOL_NAME, "arguments": {"url": "fixture"}})
        self.assertEqual(unknown.json["error"]["code"], -32602)
        bad_version = self.rpc("ping", headers={**self.auth, "MCP-Protocol-Version": "invalid"})
        self.assertEqual(bad_version.status_code, 400)
        self.assertEqual(self.client.post("/mcp", data="{}", headers=self.auth).status_code, 415)
        oversized = self.client.post("/mcp", data=" " * (MAX_BODY + 1), headers=self.auth,
                                     content_type="application/json")
        self.assertEqual(oversized.status_code, 413)

    def test_json_decoder_recursion_is_reported_as_a_parse_error(self):
        with patch.object(Request, "get_json", side_effect=RecursionError) as decode:
            response = self.rpc("ping")
        decode.assert_called_once_with()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json, {"jsonrpc": "2.0", "id": None,
                                         "error": {"code": -32700, "message": "Parse error"}})
        self.assertEqual(self.rpc("ping").json["result"], {})

    def test_old_workspace_dependencies_do_not_write_or_prune_activity(self):
        workspace = load_plugin("automation-workspace", "test_status_workspace")
        with tempfile.TemporaryDirectory() as directory:
            app = workspace.create_app(directory, self.hub)
            store, tasks = app.extensions["workspace"]
            with store.connection() as db:
                activity = [(index, index, f"existing row {index}") for index in range(1, 252)]
                db.executemany("INSERT INTO activity VALUES (?, ?, ?)", activity)
            old = {name: {"version": "1.0.0", "running": True}
                   for name in ("miyoushe-account", "miyoushe-sign", "genshin-redeem", "ai-checkin")}
            installed = self.hub.installed() | old
            addon = SimpleNamespace(exports={}, capabilities={})
            with (patch.dict(self.hub.active["sample"].capabilities,
                             {"schedule.timeline.miyoushe.v1": tasks.timeline}),
                  patch.dict(self.hub.active, {name: addon for name in old}),
                  patch.object(self.hub, "installed", return_value=installed)):
                status = self.rpc("tools/call", {"name": TOOL_NAME}).json["result"]["structuredContent"]
                self.assertEqual(status["schedules"]["miyoushe"]["states"], {"disabled": 1})
                client = self.main.test_client()
                with client.session_transaction() as session:
                    session["token"] = "timeline-fixture"
                timeline = client.get("/api/timeline", headers={"X-TaskDock-Token": "timeline-fixture"})
                self.assertEqual(timeline.status_code, 200)
                self.assertFalse(timeline.json["errors"])
                row, = [row for row in timeline.json["items"]
                        if row["key"].startswith("schedule.timeline.miyoushe.v1:")]
                self.assertEqual(row["state"], "disabled")
                client = app.test_client()
                with client.session_transaction() as session:
                    session["token"] = "workspace-fixture"
                headers = {"X-Local-Token": "workspace-fixture"}
                response = client.get("/api/status", headers=headers)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(all(not response.json["features"][name] for name in old))
                credit = client.get("/api/credit", headers=headers)
                self.assertEqual(credit.status_code, 400)
                self.assertIn("1.4.7", credit.json["error"])
            with store.connection() as db:
                self.assertEqual(db.execute("SELECT * FROM activity ORDER BY id").fetchall(), activity)

    def test_scheduler_degradation_and_recovery(self):
        record = self.hub._scheduler_register("sample", self.hub.active["sample"])
        self.hub._scheduler_observe("sample", record, "error", duration_ms=12, error_type="TimeoutError")
        status = read_status(self.hub)
        self.assertEqual(status["schedulers"]["sample"], record)
        self.assertEqual(record["last_error_type"], "TimeoutError")
        self.assertEqual(record["scheduler_state"], "degraded")
        self.assertTrue(status["health"]["degraded"])
        self.assertEqual(status["health"]["degraded_schedulers"], 1)
        self.assertEqual(status["health"]["max_consecutive_errors"], 1)

        self.hub._scheduler_observe("sample", record, "ok")
        health = read_status(self.hub)["health"]
        self.assertFalse(health["degraded"])
        self.assertEqual(health["degraded_schedulers"], 0)
        self.assertEqual(health["max_consecutive_errors"], 0)

    def test_scheduler_limit_does_not_hide_health_or_expose_extra_fields(self):
        record = self.hub._scheduler_register("sample", self.hub.active["sample"])
        records = {f"task-{i:03}": dict(record, detail="private") for i in reversed(range(101))}
        records["task-100"].update(scheduler_state="degraded", consecutive_errors=7)
        with patch.object(self.hub, "scheduler_health", return_value=records):
            status = read_status(self.hub)
        self.assertEqual(list(status["schedulers"]), sorted(records)[:100])
        self.assertNotIn("private", json.dumps(status))
        self.assertEqual(status["health"]["degraded_schedulers"], 1)
        self.assertEqual(status["health"]["max_consecutive_errors"], 7)

    def test_dynamic_timeline_counts_overdue_without_disclosing_items(self):
        due = time.time() - 3600
        row = dict(key="private:key", title="private title", state="waiting", planned_at=due)
        capabilities = {
            "schedule.timeline.custom.v1": lambda: [row, dict(row, key="private-2", next_at=due + 7200)],
            "schedule.timeline.ai.checkin.v2": lambda: [row],
            "schedule.timeline.custom.v2": lambda: [],
        }
        with patch.dict(self.hub.active["sample"].capabilities, capabilities):
            result = self.rpc("tools/call", {"name": TOOL_NAME}).json["result"]
        self.assertNotIn("private", json.dumps(result))
        status = result["structuredContent"]
        self.assertTrue(status["health"]["degraded"])
        self.assertEqual(status["health"]["overdue_tasks"], 3)
        schedules = status["schedules"]
        self.assertEqual(schedules["custom"], {"states": {"overdue": 2}, "available": True,
                                                "next_at": due + 7200})
        self.assertFalse(schedules["custom-2"]["available"])
        self.assertEqual(schedules["ai-checkin"]["states"], {"completed": 1})
        self.assertEqual(schedules["ai-checkin-2"]["states"], {"overdue": 1})

    def test_only_enabled_degraded_sources_count_as_paused(self):
        for enabled in (True, False):
            source = self.hub.manager.save_source(dict(name="private source", enabled=enabled,
                                                       repository="private/repo", branch="private-branch"))
            self.hub.catalog_errors[source["id"]] = "private failure"
        result = self.rpc("tools/call", {"name": TOOL_NAME}).json["result"]
        self.assertNotIn("private", json.dumps(result))
        health = result["structuredContent"]["health"]
        self.assertTrue(health["degraded"])
        self.assertEqual(health["paused_sources"], 1)

    def test_bare_hub_has_no_paused_sources(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        hub = Hub(root / "data", root)
        self.addCleanup(hub.close)
        status = read_status(hub)
        self.assertEqual(status["health"]["paused_sources"], 0)
        self.assertEqual(status["health"]["max_consecutive_errors"], 0)
        self.assertEqual(set(status["schedules"]), {"miyoushe", "ai-checkin", "skland"})

    def test_status_omits_private_fields_and_does_not_update_runs(self):
        initial_runs = self.hub.last_runs()
        result = self.rpc("tools/call", {"name": TOOL_NAME}).json["result"]
        status = result["structuredContent"]
        self.assertEqual(status, json.loads(result["content"][0]["text"]))
        self.assertNotIn("private", str(status))
        self.assertEqual(status["plugins"][0]["last_run"]["status"], "completed")
        self.assertTrue(status["plugins"][0]["enabled"])
        self.assertGreater(status["schedules"]["ai-checkin"]["next_at"], time.time())
        self.assertEqual(status["schedules"]["ai-checkin"]["states"], {"completed": 1})
        self.assertFalse(status["schedules"]["skland"]["available"])
        self.assertEqual(self.hub.last_runs(), initial_runs)
