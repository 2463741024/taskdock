import sys
import tempfile
import threading
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

from module_runtime import ModuleError
from test_skland import ARK, Service, TZ, context, load_plugin
from test_skland_sign.storage import DEFAULTS

workspace = load_plugin("automation-workspace", "test_recovery_workspace")


class SchedulerRecovery(unittest.TestCase):
    def test_workbench_guard_does_not_query_plugin_schedules(self):
        with tempfile.TemporaryDirectory() as temp:
            hub = SimpleNamespace(active={}, installed=dict)
            # Exercise the real guard with idle workers and deterministic schedule data.
            with patch.object(threading.Thread, "start"):
                addon = workspace.create(SimpleNamespace(data=temp, hub=hub))
            _, tasks = addon.wsgi.extensions["workspace"]
            tasks.next_due = float("inf")
            tasks.schedule_signature = tasks.schedule_config()
            with patch.object(tasks, "schedule_config", side_effect=ModuleError("stopped")):
                with addon.update_guard(10) as reason:
                    self.assertFalse(reason)
                    self.assertFalse(tasks.lock.locked())
                    self.assertFalse(tasks.scheduler_lock.locked())
                    self.assertTrue(tasks.maintenance.is_set())
            self.assertFalse(tasks.maintenance.is_set())
            with addon.update_guard(10) as reason:
                self.assertEqual(reason, "")

    def test_skland_busy_poll_leaves_daily_run_due(self):
        with tempfile.TemporaryDirectory() as temp:
            attendance = Mock(return_value={"already": False, "data": {}})
            service = Service(context(temp, accounts=[dict(id="test", name="test", valid=True, roles=[ARK])],
                                      attendance=attendance))
            service.store.save_settings(dict(DEFAULTS, auto=True, jitter_minutes=0))
            moment = datetime(2026, 12, 1, 8, tzinfo=TZ)
            day = moment.date().isoformat()
            waits = 0

            def tick(_):
                nonlocal waits
                waits += 1
                if waits == 1:
                    service.operation.acquire()
                elif waits == 2:
                    service.operation.release()
                    self.assertEqual(service.store.run_state(day), "")
                    self.assertNotEqual(service.last_auto, day)
                elif waits == 4:
                    service.stopping.set()

            with (patch.object(service.wake, "wait", side_effect=tick),
                  patch.object(sys.modules[Service.__module__].time, "time", return_value=moment.timestamp())):
                service.schedule()
            attendance.assert_called_once()
            self.assertEqual(service.last_auto, day)
            self.assertEqual(service.store.run_state(day), "completed")
