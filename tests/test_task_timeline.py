import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from task_timeline import snapshot
from test_runtime import create_app


class Timeline(unittest.TestCase):
    def test_actual_due_grace_retry_skip_and_unknown(self):
        context = SimpleNamespace(optional_all=lambda prefix: {
            "schedule.timeline.test.v1": lambda: [
                dict(key="late", title="延迟", planned_at=100, state="waiting"),
                dict(key="grace", title="宽限", planned_at=1000, state="waiting"),
                dict(key="jitter", title="抖动后未到", planned_at=3000, state="waiting"),
                dict(key="retry", title="重试", planned_at=100, state="retry"),
                dict(key="skip", title="跳过", planned_at=100, state="skipped"),
                dict(key="done", title="已跑", planned_at=100, state="completed"),
                dict(key="no", title="无计划", planned_at=None, state="unknown"),
            ]})
        result = snapshot(context, now=1500)
        states = {row["title"]: row["state"] for row in result["items"]}
        self.assertEqual(result["overdue"], 1)
        self.assertEqual(states["延迟"], "overdue")
        self.assertEqual(states["宽限"], "waiting")
        self.assertEqual(states["抖动后未到"], "waiting")
        self.assertEqual(states["重试"], "retry")
        self.assertEqual(states["跳过"], "skipped")

    def test_bad_provider_isolated_and_exception_not_disclosed(self):
        def broken():
            raise ValueError("secret-value")
        context = SimpleNamespace(optional_all=lambda prefix: {
            "schedule.timeline.bad.v1": broken,
            "schedule.timeline.nan.v1": lambda: [
                dict(key="valid", title="Incomplete result", state="waiting", planned_at=1),
                dict(key="invalid", title="x", state="waiting", next_at=float("nan")),
            ],
            "schedule.timeline.good.v1": lambda: [dict(key="x", title="正常", state="disabled")],
        })
        result = snapshot(context, now=100)
        self.assertEqual(len(result["errors"]), 2)
        self.assertEqual(len(result["items"]), 1)
        self.assertNotIn("secret-value", str(result))

    def test_uncertain_normalization_and_validation(self):
        context = SimpleNamespace(optional_all=lambda prefix: {
            "schedule.timeline.ok.v1": lambda: [
                dict(key="compat", title="兼容待核实", planned_at=100, state="failed", uncertain=True),
                dict(key="direct", title="直接待核实", planned_at=200, state="uncertain"),
                dict(key="failed", title="普通失败", planned_at=300, state="failed"),
                dict(key="failed-false", title="显式非待核实", planned_at=400, state="failed", uncertain=False),
                dict(key="overdue", title="逾期任务", planned_at=100, state="waiting"),
            ],
            "schedule.timeline.bad-str.v1": lambda: [
                dict(key="bad", title="非法字符串", planned_at=100, state="failed", uncertain="yes"),
            ],
            "schedule.timeline.bad-int.v1": lambda: [
                dict(key="bad", title="非法整数", planned_at=100, state="failed", uncertain=1),
            ],
        })
        result = snapshot(context, now=1500)
        by_title = {row["title"]: row for row in result["items"]}
        self.assertEqual(len(result["errors"]), 2)
        self.assertEqual(result["overdue"], 1)
        for title in ("兼容待核实", "直接待核实"):
            self.assertEqual(by_title[title]["state"], "uncertain")
            self.assertEqual(by_title[title]["label"], "待核实")
            self.assertIs(by_title[title]["uncertain"], True)
        for title in ("普通失败", "显式非待核实"):
            self.assertEqual(by_title[title]["state"], "failed")
            self.assertEqual(by_title[title]["label"], "运行失败")
            self.assertNotIn("uncertain", by_title[title])
        self.assertEqual(by_title["逾期任务"]["state"], "overdue")
        self.assertNotIn("uncertain", by_title["逾期任务"])

    def test_api_uses_normal_auth_and_empty_optional_capabilities(self):
        with tempfile.TemporaryDirectory() as directory:
            app = create_app(Path(directory)/"data", Path(directory)/"catalog",
                             background=False, bootstrap=False)
            try:
                client = app.test_client()
                self.assertEqual(client.get("/api/timeline").status_code, 403)
                client.get("/")
                with client.session_transaction() as session:
                    token = session["token"]
                response = client.get("/api/timeline", headers={"X-TaskDock-Token":token})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json["items"], [])
            finally:
                app.extensions["taskdock"].close()
