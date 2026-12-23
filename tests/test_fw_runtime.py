import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from module_runtime import Context, Hub, ModuleError
from status_mcp import read_status
from test_runtime import release


def wait_for(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


BLOCKING_START = """
import threading
from module_runtime import Addon

def create(context):
    entered, release = threading.Event(), threading.Event()
    holder, result = {}, {}

    def read():
        return "ready"

    def report():
        return "report-ready"

    def start():
        result["registered"] = context.hub._scheduler_register("sample", holder["addon"]) is not None
        entered.set()
        release.wait(5)

    addon = Addon(
        wsgi=object(),
        exports={"entered": entered, "release": release, "result": result, "read": read},
        capabilities={"fw.report.v1": report},
        start=start,
    )
    holder["addon"] = addon
    return addon
"""


FAILING_DRAIN = """
import threading
from module_runtime import Addon

def create(context):
    entered, allow_failure = threading.Event(), threading.Event()
    quiesced, closed = threading.Event(), threading.Event()

    def start():
        with context.hub.lock:
            context.hub.requests["sample"] = 1
            context.hub.calls["sample"] = 1
        entered.set()
        allow_failure.wait(5)
        raise RuntimeError("start failed")

    return Addon(
        exports={
            "entered": entered,
            "allow_failure": allow_failure,
            "quiesced": quiesced,
            "closed": closed,
        },
        start=start,
        quiesce=quiesced.set,
        stop=closed.set,
    )
"""


FAILING_START = """
import threading
from module_runtime import Addon

def create(context):
    stopped = threading.Event()

    def read():
        return "unexpected"

    def start():
        raise RuntimeError("start exploded")

    return Addon(
        wsgi=object(),
        exports={"read": read, "stopped": stopped},
        capabilities={"fw.report.v1": lambda: "unexpected"},
        start=start,
        stop=stopped.set,
    )
"""


class FW4RuntimeTests(unittest.TestCase):
    def test_starting_instance_is_unavailable_until_start_completes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release(root, "sample", "1.0.0", BLOCKING_START)
        hub = self.enterContext(closing(Hub(root / "data", root)))
        hub.install("local", "sample", "1.0.0")
        context = Context(root, root, hub, ())
        errors = []

        def start():
            try:
                hub.change("sample", "start")
            except BaseException as exc:
                errors.append(exc)

        starter = threading.Thread(target=start)
        starter.start()
        try:
            self.assertTrue(wait_for(lambda: "sample" in hub.starting))
            addon = hub.starting["sample"]
            self.assertTrue(addon.exports["entered"].wait(2))
            self.assertNotIn("sample", hub.active)
            self.assertIsNone(hub.running_addon("sample"))
            self.assertIsNone(hub.acquire_view("sample"))
            self.assertIsNone(context.optional("fw.report.v1"))
            self.assertEqual(context.optional_all("fw."), {})
            self.assertEqual(addon.exports["result"], {"registered": True})
            self.assertNotIn("sample", hub.scheduler_health())
            with self.assertRaises(ModuleError):
                addon.exports["read"]()
            plugin = next(item for item in read_status(hub)["plugins"] if item["id"] == "sample")
            self.assertFalse(plugin["active"])
            addon.exports["release"].set()
        finally:
            current = hub.starting.get("sample") or hub.active.get("sample")
            if current is not None:
                current.exports["release"].set()
            starter.join(3)

        self.assertFalse(starter.is_alive())
        self.assertEqual(errors, [])
        self.assertNotIn("sample", hub.starting)
        self.assertIn("sample", hub.active)
        self.assertIn("sample", hub.scheduler_health())
        self.assertIsNotNone(hub.acquire_view("sample"))
        hub.release_view("sample")
        self.assertEqual(hub.active["sample"].exports["read"](), "ready")
        self.assertEqual(context.optional("fw.report.v1")(), "report-ready")
        plugin = next(item for item in read_status(hub)["plugins"] if item["id"] == "sample")
        self.assertTrue(plugin["active"])

    def test_start_failure_drains_requests_and_calls_before_unload(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release(root, "sample", "1.0.0", FAILING_DRAIN)
        hub = self.enterContext(closing(Hub(root / "data", root)))
        hub.install("local", "sample", "1.0.0")
        errors = []

        def start():
            try:
                hub.change("sample", "start")
            except BaseException as exc:
                errors.append(exc)

        starter = threading.Thread(target=start)
        starter.start()
        addon = None
        try:
            self.assertTrue(wait_for(lambda: "sample" in hub.starting))
            addon = hub.starting["sample"]
            self.assertTrue(addon.exports["entered"].wait(2))
            addon.exports["allow_failure"].set()
            self.assertTrue(addon.exports["quiesced"].wait(2))
            time.sleep(0.05)
            self.assertTrue(starter.is_alive())
            namespace = hub.namespaces["sample"]
            self.assertIn(namespace, sys.modules)
            with hub.idle:
                hub.requests.pop("sample", None)
                hub.calls.pop("sample", None)
                hub.idle.notify_all()
            starter.join(3)
            self.assertTrue(addon.exports["closed"].is_set())
        finally:
            if addon is not None:
                addon.exports["allow_failure"].set()
            with hub.idle:
                hub.requests.pop("sample", None)
                hub.calls.pop("sample", None)
                hub.idle.notify_all()
            starter.join(3)

        self.assertFalse(starter.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ModuleError)
        self.assertIn("RuntimeError", str(errors[0]))
        self.assertNotIn("sample", hub.active)
        self.assertNotIn("sample", hub.starting)
        self.assertNotIn("sample", hub.stopping)
        self.assertNotIn("sample", hub.namespaces)
        self.assertNotIn(namespace, sys.modules)

    def test_start_failure_timeout_keeps_instance_retryable_for_stop(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release(root, "sample", "1.0.0", FAILING_START)
        hub = self.enterContext(closing(Hub(root / "data", root)))
        hub.install("local", "sample", "1.0.0")
        context = Context(root, root, hub, ())

        with patch.object(hub.idle, "wait_for", return_value=False):
            with self.assertRaises(ModuleError) as raised:
                hub.change("sample", "start")
        self.assertIn("TaskDock", str(raised.exception))
        self.assertNotIn("sample", hub.starting)
        self.assertIn("sample", hub.active)
        self.assertIn("sample", hub.stopping)
        addon = hub.active["sample"]
        namespace = hub.namespaces["sample"]
        self.assertIn(namespace, sys.modules)
        self.assertIsNone(hub.running_addon("sample"))
        self.assertIsNone(hub.acquire_view("sample"))
        self.assertIsNone(context.optional("fw.report.v1"))
        with self.assertRaises(ModuleError):
            addon.exports["read"]()
        plugin = next(item for item in read_status(hub)["plugins"] if item["id"] == "sample")
        self.assertFalse(plugin["active"])
        self.assertFalse(hub.installed()["sample"]["running"])
        self.assertFalse(addon.exports["stopped"].is_set())

        hub.change("sample", "stop")
        self.assertTrue(addon.exports["stopped"].is_set())
        self.assertNotIn("sample", hub.active)
        self.assertNotIn("sample", hub.stopping)
        self.assertNotIn("sample", hub.namespaces)
        self.assertNotIn(namespace, sys.modules)

    def test_failed_stop_after_start_error_keeps_namespace_until_retry(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        code = FAILING_START.replace("stop=stopped.set,", "stop=stop,").replace(
            "    def start():", """
    def stop():
        if not stopped.is_set():
            stopped.set()
            raise TimeoutError("still running")

    def start():""")
        release(root, "sample", "1.0.0", code)
        hub = self.enterContext(closing(Hub(root / "data", root)))
        hub.install("local", "sample", "1.0.0")
        with self.assertRaisesRegex(ModuleError, "TimeoutError"):
            hub.change("sample", "start")
        namespace = hub.namespaces["sample"]
        self.assertIn(namespace, sys.modules)
        self.assertIsNone(hub.acquire_view("sample"))
        self.assertIn("sample", hub.stopping)
        hub.change("sample", "stop")
        self.assertNotIn("sample", hub.active)
        self.assertNotIn(namespace, sys.modules)


if __name__ == "__main__":
    unittest.main()
