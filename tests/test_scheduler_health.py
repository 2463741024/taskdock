import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from lan_access import set_password
from module_runtime import Addon, Hub, ModuleError, _safe_error_type, attach_scheduler
from test_runtime import WORKING, create_app, plugin_headers, release


def _wait_until(predicate, timeout=3.0, step=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


def _release_autonomous(root, name, version, *, mode_body):
    code = f"""
from module_runtime import Addon, ModuleError, attach_scheduler

def create(context):
    addon = Addon()
    def tick():
        {mode_body}
    return attach_scheduler(context, addon, {name!r}, tick, 0.02)
"""
    return release(root, name, version, code, schedule="autonomous-v1")


class SchedulerHealthTests(unittest.TestCase):
    def test_safe_error_type_sanitizes_unusual_and_crashing_metaclasses(self):
        Weird = type("Weird Error\nWith Spaces", (Exception,), {})
        TooLong = type("A" * 65, (Exception,), {})

        class CrashingMeta(type):
            @property
            def __name__(cls):
                raise RuntimeError("boom-on-name")

        CrashingExc = CrashingMeta("CrashingExc", (Exception,), {})
        self.assertEqual(_safe_error_type(TimeoutError("secret")), "TimeoutError")
        self.assertEqual(_safe_error_type(Weird("secret")), "Exception")
        self.assertEqual(_safe_error_type(TooLong("secret")), "Exception")
        self.assertEqual(_safe_error_type(CrashingExc("secret")), "Exception")

    def test_running_state_deferral_errors_sanitization_and_zero_sqlite_writes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        entered = threading.Event()
        proceed = threading.Event()
        gate = threading.Event()
        tick_done = threading.Event()
        state = {"mode": "block", "gated": False}

        hub = Hub(root / "data", root)
        self.addCleanup(hub.close)

        release(root, "passive-plugin", "1.0.0", WORKING)
        hub.refresh_local()
        hub.install("local", "passive-plugin", "1.0.0")
        hub.change("passive-plugin", "start")

        def dynamic_tick():
            if state["gated"]:
                gate.wait(3)
                gate.clear()
            mode = state["mode"]
            try:
                if mode == "block":
                    entered.set()
                    proceed.wait(3)
                elif mode == "defer":
                    raise ModuleError("token=should-not-appear-defer")
                elif mode == "error":
                    raise RuntimeError("smtp_password=super-secret /etc/passwd")
            finally:
                tick_done.set()

        hook_name = "_test_scheduler_health_hook"
        sys.modules[hook_name] = type(sys)(hook_name)
        sys.modules[hook_name].tick = dynamic_tick
        try:
            _release_autonomous(
                root,
                "auto-hook",
                "1.0.0",
                mode_body=f"import {hook_name}; {hook_name}.tick()",
            )
            hub.refresh_local()
            hub.install("local", "auto-hook", "1.0.0")
            hub.change("auto-hook", "start")

            self.assertTrue(entered.wait(2))
            running_snap = hub.scheduler_health()
            self.assertNotIn("passive-plugin", running_snap)
            record = running_snap["auto-hook"]
            self.assertEqual(record["scheduler_state"], "running")
            self.assertIsNotNone(record["running_since"])
            self.assertIsNotNone(record["last_tick_at"])
            self.assertTrue(record["running_since"].endswith("Z"))

            # Detached snapshot copy cannot mutate Hub internal state.
            running_snap["auto-hook"]["consecutive_errors"] = 999
            running_snap["injected"] = {"scheduler_state": "degraded"}
            fresh_snap = hub.scheduler_health()
            self.assertEqual(fresh_snap["auto-hook"]["consecutive_errors"], 0)
            self.assertNotIn("injected", fresh_snap)

            # Switch to synchronous per-tick gating for deterministic assertions.
            state["gated"] = True
            state["mode"] = "ok"
            tick_done.clear()
            proceed.set()
            self.assertTrue(tick_done.wait(2))
            self.assertTrue(
                _wait_until(
                    lambda: hub.scheduler_health()["auto-hook"]["scheduler_state"] == "idle"
                )
            )
            ok_rec = hub.scheduler_health()["auto-hook"]
            self.assertEqual(ok_rec["last_outcome"], "ok")
            self.assertEqual(ok_rec["consecutive_errors"], 0)
            self.assertIsNone(ok_rec["running_since"])
            self.assertIsNotNone(ok_rec["last_success_at"])
            self.assertIsInstance(ok_rec["last_duration_ms"], int)
            self.assertGreaterEqual(ok_rec["last_duration_ms"], 0)

            # Single ModuleError deferral -> deferred, consecutive_errors stays strictly 0.
            state["mode"] = "defer"
            tick_done.clear()
            gate.set()
            self.assertTrue(tick_done.wait(2))
            self.assertTrue(
                _wait_until(
                    lambda: hub.scheduler_health()["auto-hook"]["last_outcome"] == "deferred"
                    and hub.scheduler_health()["auto-hook"]["scheduler_state"] == "idle"
                )
            )
            defer_rec = hub.scheduler_health()["auto-hook"]
            self.assertEqual(defer_rec["consecutive_errors"], 0)
            self.assertIsNone(defer_rec["last_error_type"])

            # Two consecutive unexpected Exceptions -> degraded, consecutive_errors == 2, sanitized.
            state["mode"] = "error"
            for expected_count in (1, 2):
                tick_done.clear()
                gate.set()
                self.assertTrue(tick_done.wait(2))
                self.assertTrue(
                    _wait_until(
                        lambda c=expected_count: hub.scheduler_health()["auto-hook"]["consecutive_errors"] == c
                    )
                )
            err_rec = hub.scheduler_health()["auto-hook"]
            self.assertEqual(err_rec["scheduler_state"], "degraded")
            self.assertEqual(err_rec["last_outcome"], "error")
            self.assertEqual(err_rec["last_error_type"], "RuntimeError")
            self.assertIsNotNone(err_rec["last_error_at"])
            serialized = repr(err_rec)
            self.assertNotIn("super-secret", serialized)
            self.assertNotIn("/etc/passwd", serialized)

            # Defer while degraded preserves exact consecutive_errors == 2 (never increments).
            state["mode"] = "defer"
            tick_done.clear()
            gate.set()
            self.assertTrue(tick_done.wait(2))
            self.assertTrue(
                _wait_until(
                    lambda: hub.scheduler_health()["auto-hook"]["last_outcome"] == "deferred"
                    and hub.scheduler_health()["auto-hook"]["running_since"] is None
                )
            )
            defer_while_err = hub.scheduler_health()["auto-hook"]
            self.assertEqual(defer_while_err["scheduler_state"], "degraded")
            self.assertEqual(defer_while_err["consecutive_errors"], 2)

            # Verify zero SQLite calls during scheduler ticks and health snapshot reads.
            with patch.object(hub, "db", side_effect=AssertionError("health must not touch SQLite")):
                state["mode"] = "ok"
                tick_done.clear()
                gate.set()
                self.assertTrue(tick_done.wait(2))
                self.assertTrue(
                    _wait_until(
                        lambda: hub.scheduler_health()["auto-hook"]["scheduler_state"] == "idle"
                        and hub.scheduler_health()["auto-hook"]["consecutive_errors"] == 0
                    )
                )

            # Unblock gate for clean stop -> stopped.
            state["gated"] = False
            gate.set()
            hub.change("auto-hook", "stop")
            stopped_rec = hub.scheduler_health()["auto-hook"]
            self.assertEqual(stopped_rec["scheduler_state"], "stopped")
            self.assertIsNone(stopped_rec["running_since"])

            with closing(hub.db()) as db:
                tables = {
                    row[0]
                    for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }
            self.assertFalse(any("health" in t or "scheduler" in t for t in tables))

            # Remove clears in-memory health entry.
            hub.change("auto-hook", "remove")
            self.assertNotIn("auto-hook", hub.scheduler_health())
        finally:
            state["gated"] = False
            proceed.set()
            gate.set()
            sys.modules.pop(hook_name, None)

    def test_real_scheduler_loop_uses_monotonic_clock_despite_wall_clock_rollback(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        hub = Hub(root / "data", root)
        self.addCleanup(hub.close)
        addon = Addon()
        tick_done = threading.Event()
        mono_values = iter([100.0, 100.25])

        def run_once():
            tick_done.set()

        real_monotonic = time.monotonic

        def fake_monotonic():
            return next(mono_values, real_monotonic())

        with (
            patch("module_runtime.time.monotonic", side_effect=fake_monotonic),
            patch(
                "module_runtime._scheduler_utc_now",
                side_effect=[
                    "2026-12-12T10:00:00.000Z",
                    "2026-12-12T09:59:50.000Z",
                    "2026-12-12T09:59:51.000Z",
                ],
            ),
        ):
            with hub.lock:
                hub.active["clock-plugin"] = addon
            attach_scheduler(type("Ctx", (), {"hub": hub})(), addon, "clock-plugin", run_once, 0.01)
            addon.start()
            try:
                self.assertTrue(tick_done.wait(2))
                self.assertTrue(
                    _wait_until(
                        lambda: hub.scheduler_health().get("clock-plugin", {}).get("last_outcome") == "ok"
                    )
                )
            finally:
                addon.stop()
                with hub.lock:
                    hub.active.pop("clock-plugin", None)

        snap = hub.scheduler_health()["clock-plugin"]
        self.assertEqual(snap["last_duration_ms"], 250)
        self.assertEqual(snap["scheduler_state"], "stopped")

    def test_reload_token_isolates_delayed_old_instance_and_non_autonomous_switch_clears_record(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        hub = Hub(root / "data", root)
        self.addCleanup(hub.close)

        old_addon = object()
        new_addon = object()
        with hub.lock:
            hub.active["reloaded"] = old_addon
        old_health = hub._scheduler_register("reloaded", old_addon)

        with hub.lock:
            hub.active["reloaded"] = new_addon
        new_health = hub._scheduler_register("reloaded", new_addon)
        self.assertIsNot(old_health, new_health)

        hub._scheduler_observe("reloaded", old_health, "error", duration_ms=50, error_type="RuntimeError")
        hub._scheduler_observe("reloaded", old_health, "stopped")

        snap = hub.scheduler_health()["reloaded"]
        self.assertEqual(snap["scheduler_state"], "idle")
        self.assertEqual(snap["consecutive_errors"], 0)
        self.assertIsNone(snap["last_error_type"])
        with hub.lock:
            hub.active.pop("reloaded", None)

        # Switching an autonomous plugin to a non-autonomous version clears its stale health record.
        _release_autonomous(root, "switch-me", "1.0.0", mode_body="pass")
        release(root, "switch-me", "2.0.0", WORKING)
        hub.refresh_local()
        hub.install("local", "switch-me", "1.0.0")
        hub.change("switch-me", "start")
        self.assertIn("switch-me", hub.scheduler_health())

        hub.install("local", "switch-me", "2.0.0")
        self.assertNotIn("switch-me", hub.scheduler_health())

    def test_api_endpoint_auth_cache_control_and_modules_etag_isolation(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        gate = threading.Event()
        hook_name = "_test_api_scheduler_gate"
        sys.modules[hook_name] = type(sys)(hook_name)
        sys.modules[hook_name].wait = lambda: gate.wait(3)
        try:
            _release_autonomous(
                root,
                "api-auto",
                "1.0.0",
                mode_body=f"import {hook_name}; {hook_name}.wait()",
            )
            app = create_app(root / "data", root)
            self.addCleanup(app.extensions["taskdock"].close)
            hub = app.extensions["taskdock"]
            hub.refresh_local()
            hub.install("local", "api-auto", "1.0.0")
            hub.change("api-auto", "start")

            client = app.test_client()
            self.assertEqual(client.get("/api/scheduler-health").status_code, 403)

            headers = plugin_headers(client)
            self.assertEqual(
                client.post("/api/scheduler-health", headers={**headers, "Origin": "http://localhost"}).status_code,
                405,
            )

            res = client.get("/api/scheduler-health", headers=headers)
            self.assertEqual(res.status_code, 200)
            self.assertIn("no-store", res.headers.get("Cache-Control", ""))
            self.assertIsNone(res.headers.get("ETag"))
            payload = res.get_json()
            self.assertIn("api-auto", payload)
            self.assertIn(payload["api-auto"]["scheduler_state"], ("idle", "running"))

            mod1 = client.get("/api/modules", headers=headers)
            self.assertEqual(mod1.status_code, 200)
            etag = mod1.headers.get("ETag")
            self.assertTrue(etag)

            # Mutate scheduler health while the tick is gated so no race is possible.
            self.assertTrue(
                _wait_until(
                    lambda: hub.scheduler_health()["api-auto"]["scheduler_state"] == "running"
                )
            )
            with hub.lock:
                current_health = hub._scheduler_instances["api-auto"]
            hub._scheduler_observe("api-auto", current_health, "error", duration_ms=12, error_type="TimeoutError")

            res2 = client.get("/api/scheduler-health", headers=headers)
            self.assertEqual(res2.get_json()["api-auto"]["scheduler_state"], "degraded")

            mod2 = client.get("/api/modules", headers={**headers, "If-None-Match": etag})
            self.assertEqual(mod2.status_code, 304)
        finally:
            gate.set()
            sys.modules.pop(hook_name, None)

    def test_api_endpoint_requires_lan_login_when_lan_enabled(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        app = create_app(root / "data", root, lan_host="192.0.2.1", local_maintenance=False)
        self.addCleanup(app.extensions["taskdock"].close)
        set_password(root / "data" / "lan-password.hash", "fixture-only-passphrase")

        client = app.test_client()
        self.assertEqual(client.get("/api/scheduler-health").status_code, 401)
