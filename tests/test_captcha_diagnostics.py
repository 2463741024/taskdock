import asyncio
import importlib.util
import json
import logging
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from starlette.concurrency import run_in_threadpool

from tests import PROJECT


def load(name):
    path = PROJECT / "modules_src/miyoushe-captcha" / name
    spec = importlib.util.spec_from_file_location("diagnostics_" + path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = load("service.py")
CHALLENGE = dict(kind="game", gt="fixture", challenge="sample")


class Diagnostics(unittest.TestCase):
    def setUp(self):
        self.store = api.Store(Path(self.enterContext(tempfile.TemporaryDirectory())))
        engine = SimpleNamespace(endpoint="http://engine.invalid", auth_headers=lambda: {},
                                 model_dir=self.store.directory)
        self.solver = api.Solver(self.store, engine)
        client = httpx.AsyncClient
        self.enterContext(patch.object(api.httpx, "AsyncClient", side_effect=lambda **kw:
            client(transport=httpx.MockTransport(self.respond), **kw)))

    async def respond(self, request):
        return self.response

    def test_health_invalid_and_untrusted_model_names(self):
        self.response = httpx.Response(200, json=[])
        self.assertFalse(self.solver.health()["ok"])
        self.response = httpx.Response(200, json=dict(ok=True, loaded_models=["private"]))
        self.assertEqual(self.solver.health()["loaded_models"], [])
        self.assertEqual(self.solver.active, 0)

    def failure(self, response, code):
        self.response = response
        with self.assertRaises(api.SolveError) as error:
            self.solver.solve(CHALLENGE)
        self.assertEqual(error.exception.code, code)
        self.assertNotIn("private", str(self.store.state()))
        self.assertEqual(self.solver.active, 0)

    def test_rejection_and_busy_neither_increment_nor_reset(self):
        self.failure(httpx.Response(503, text="private"), "engine_error")
        for status, code in [(200, "solve_rejected"), (400, "unsupported_challenge"),
                             (429, "busy"), (400, "invalid_request"), (503, "stopping")]:
            self.failure(httpx.Response(status, json=dict(ok=False, code=code, reason="private")), code)
            self.assertEqual(self.solver.consecutive_failures, 1)
        self.assertEqual(self.store.state()["rejected"], 1)
        self.failure(httpx.Response(502, json={"code": "upstream_error"}), "upstream_error")
        self.failure(httpx.Response(422, json={"code": "recognition_empty"}), "recognition_empty")
        self.assertTrue(self.solver._circuit()["open"])

    def test_invalid_payloads(self):
        for payload in ([], None, {"ok": False, "code": ["private"]},
                        {"ok": False, "code": "private", "reason": "private"}):
            self.solver.reset()
            self.failure(httpx.Response(200, json=payload), "invalid_response")
        self.failure(httpx.Response(429, text="private"), "busy")
        self.failure(httpx.Response(500, json={"code": "internal_error"}), "internal_error")

    def test_cancellation_closes_transport_and_never_records_late_success(self):
        closed = threading.Event()

        async def blocked(request):
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                return httpx.Response(200, json={"ok": True, "validate": "private"})
            finally:
                closed.set()

        self.respond = blocked
        settings = dict(self.store.settings(), timeout_seconds=.15)
        with patch.object(self.store, "settings", return_value=settings):
            self.failure(None, "timeout")
        self.assertTrue(closed.is_set())
        self.assertEqual(self.store.state()["success"], 0)
        self.solver.quiesce()

    def test_disconnected_worker_requires_confirmed_process_exit_before_drain(self):
        async def timeout(request):
            raise httpx.ReadTimeout("private")

        self.respond = timeout
        self.solver.engine.stop = Mock(side_effect=[api.ModuleError("未退出"), None])
        self.failure(None, "timeout")
        with self.assertRaisesRegex(api.ModuleError, "未退出"):
            self.solver.quiesce()
        self.assertTrue(self.solver.unconfirmed_work)
        self.assertFalse(self.solver.accepting)
        self.solver.quiesce()
        self.assertFalse(self.solver.unconfirmed_work)
        self.assertEqual(self.solver.engine.stop.call_count, 2)
        with self.assertRaises(api.ModuleError):
            self.solver.reconfigure(self.store.settings())

    def test_config_commits_only_after_ready_and_fails_closed(self):
        running = [False]
        starts = []
        stops = []

        class FakeEngine:
            endpoint = "http://engine.invalid"

            def __init__(self, model_dir):
                self.model_dir = model_dir
                self.timeout_seconds = 90
                self.min_pass_time = 4
                self.stop_error = None

            def auth_headers(self):
                return {}

            def running(self):
                return running[0]

            def start(self, timeout_seconds, min_pass_time, timeout=20):
                starts.append((timeout_seconds, min_pass_time, timeout))
                self.timeout_seconds = timeout_seconds
                self.min_pass_time = min_pass_time
                running[0] = True

            def stop(self):
                stops.append(True)
                if self.stop_error is not None:
                    raise self.stop_error
                running[0] = False

        engine = FakeEngine(self.store.directory)
        with patch.object(api, "EngineProcess", return_value=engine):
            solver, app = api.create_service(self.store.directory, idle_seconds=0)
        self.assertEqual(starts, [])
        self.assertFalse(solver.status()["engine"]["running"])

        client = app.test_client()
        old = solver.store.settings()
        new = dict(old, timeout_seconds=60, min_pass_time=6)

        # In-flight wait timeout leaves state intact without stopping or committing.
        with patch.object(solver.condition, "wait_for", return_value=False):
            self.assertEqual(client.post("/api/config", json=new).status_code, 503)
        self.assertTrue(solver.accepting)
        self.assertEqual(stops, [])
        self.assertEqual(solver.store.settings(), old)

        # Idle reconfigure updates config and engine params without starting or stopping.
        self.assertEqual(client.post("/api/config", json=new).status_code, 200)
        self.assertEqual(solver.store.settings(), new)
        self.assertEqual(engine.timeout_seconds, 60)
        self.assertEqual(engine.min_pass_time, 6)
        self.assertEqual(starts, [])
        self.assertEqual(stops, [])
        self.assertTrue(solver.accepting)

        # Trigger on-demand start, then verify running reconfigure stops engine and fails closed on errors.
        self.response = httpx.Response(200, json={"ok": True, "loaded_models": []})
        self.assertTrue(solver.health()["ok"])
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0][:2], (60, 6))
        self.assertTrue(solver.status()["engine"]["running"])

        newer = dict(new, timeout_seconds=45, min_pass_time=5)
        engine.stop_error = api.ModuleError("stop failed")
        self.assertEqual(client.post("/api/config", json=newer).status_code, 503)
        self.assertFalse(solver.accepting)
        self.assertFalse(solver.status()["engine"]["running"])
        self.assertTrue(solver.unconfirmed_work)
        self.assertEqual(solver.store.settings(), new)

        # Once stop recovers, a store write error still fails closed without committing dirty config.
        engine.stop_error = None
        with patch.object(solver.store, "_write", side_effect=OSError):
            self.assertEqual(client.post("/api/config", json=newer).status_code, 503)
        self.assertFalse(solver.accepting)
        self.assertFalse(running[0])
        self.assertEqual(solver.store.settings(), new)

        # Subsequent reconfigure commits cleanly without force-starting the engine.
        self.assertEqual(client.post("/api/config", json=newer).status_code, 200)
        self.assertEqual(solver.store.settings(), newer)
        self.assertEqual(engine.timeout_seconds, 45)
        self.assertEqual(engine.min_pass_time, 5)
        self.assertTrue(solver.accepting)
        self.assertEqual(len(starts), 1)

        # Next solve starts the engine on demand with the newly saved config.
        self.response = httpx.Response(200, json={"ok": True, "proof": {"challenge": "sample", "validate": "val"}})
        proof = solver.solve(CHALLENGE)
        self.assertEqual(proof["validate"], "val")
        self.assertEqual(len(starts), 2)
        self.assertEqual(starts[1][:2], (45, 5))

    def test_on_demand_startup_budget_failure_and_concurrency(self):
        starts = []
        started_event = threading.Event()
        release_start = threading.Event()
        running = [False]

        class ControlledEngine:
            endpoint = "http://engine.invalid"

            def __init__(self, model_dir):
                self.model_dir = model_dir
                self.start_error = None
                self.block_start = False

            def auth_headers(self):
                return {}

            def running(self):
                return running[0]

            def start(self, timeout_seconds, min_pass_time, timeout=20):
                starts.append((timeout_seconds, min_pass_time, timeout))
                if self.block_start:
                    started_event.set()
                    release_start.wait(timeout=2)
                if self.start_error is not None:
                    raise self.start_error
                running[0] = True

            def stop(self):
                running[0] = False

        engine = ControlledEngine(self.store.directory)
        with patch.object(api, "EngineProcess", return_value=engine):
            solver, _app = api.create_service(self.store.directory, idle_seconds=0)
        self.assertEqual(starts, [])
        self.assertFalse(solver.status()["engine"]["running"])

        # Startup failure converts ModuleError to SolveError("unavailable") and feeds circuit breaker.
        engine.start_error = api.ModuleError("runtime missing")
        with self.assertRaises(api.SolveError) as err:
            solver.solve(CHALLENGE)
        self.assertEqual(err.exception.code, "unavailable")
        self.assertEqual(solver.consecutive_failures, 1)
        self.assertFalse(solver.unconfirmed_work)
        self.assertEqual(solver.active, 0)

        # Startup timeout respects remaining D26 deadline budget.
        engine.start_error = None
        self.response = httpx.Response(200, json={"ok": True, "proof": {"challenge": "sample", "validate": "ok"}})
        short_settings = dict(self.store.settings(), timeout_seconds=1.5)
        with patch.object(solver.store, "settings", return_value=short_settings):
            solver.solve(CHALLENGE)
        self.assertLessEqual(starts[-1][2], 1.5)
        self.assertGreater(starts[-1][2], 0)

        # Concurrent solves serialize startup and invoke engine.start() only once.
        running[0] = False
        starts.clear()
        engine.block_start = True
        results = []
        errors = []

        def worker():
            try:
                results.append(solver.solve(CHALLENGE))
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        self.assertTrue(started_event.wait(timeout=2))
        t2.start()
        time.sleep(0.03)
        release_start.set()
        t1.join(timeout=2)
        t2.join(timeout=2)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(len(starts), 1)
        solver.stop()

    def test_idle_auto_sleep_defers_on_activity_and_cleans_up_on_quiesce_or_stop(self):
        stopped = threading.Event()
        starts = []
        stops = []
        running = [False]

        class IdleEngine:
            endpoint = "http://engine.invalid"

            def __init__(self, model_dir):
                self.model_dir = model_dir

            def auth_headers(self):
                return {}

            def running(self):
                return running[0]

            def start(self, timeout_seconds, min_pass_time, timeout=20):
                starts.append((timeout_seconds, min_pass_time, timeout))
                running[0] = True

            def stop(self):
                stops.append(time.monotonic())
                running[0] = False
                stopped.set()

        engine = IdleEngine(self.store.directory)
        solver = api.Solver(self.store, engine, idle_seconds=0.12)
        self.response = httpx.Response(200, json={"ok": True, "proof": {"challenge": "sample", "validate": "v1"}})

        # First solve starts engine; idle timer stops it after inactivity.
        solver.solve(CHALLENGE)
        self.assertEqual(len(starts), 1)
        self.assertTrue(running[0])
        self.assertTrue(stopped.wait(timeout=2.0))
        self.assertFalse(running[0])
        self.assertEqual(len(stops), 1)

        # New request after idle sleep restarts engine on demand; in-flight request prevents premature kill.
        stopped.clear()
        in_flight = threading.Event()
        release_flight = threading.Event()

        async def slow_respond(request):
            in_flight.set()
            await asyncio.to_thread(release_flight.wait, 2.0)
            return httpx.Response(200, json={"ok": True, "proof": {"challenge": "sample", "validate": "v2"}})

        original_respond = self.respond
        self.respond = slow_respond
        holder = []
        worker = threading.Thread(target=lambda: holder.append(solver.solve(CHALLENGE)))
        worker.start()
        self.assertTrue(in_flight.wait(timeout=2.0))
        time.sleep(0.18)
        self.assertTrue(running[0])
        self.assertEqual(len(stops), 1)
        release_flight.set()
        worker.join(timeout=2.0)
        self.assertEqual(holder[0]["validate"], "v2")
        self.assertEqual(len(starts), 2)

        # A follow-up request before idle expiry cancels/postpones the pending sleep timer.
        self.respond = original_respond
        self.response = httpx.Response(200, json={"ok": True, "loaded_models": []})
        time.sleep(0.04)
        self.assertTrue(running[0])
        self.assertTrue(solver.health()["ok"])
        self.assertEqual(len(starts), 2)
        self.assertEqual(len(stops), 1)
        self.assertTrue(stopped.wait(timeout=2.0))
        self.assertEqual(len(stops), 2)

        # quiesce() cancels any pending idle timer so it cannot fire later.
        stopped.clear()
        self.response = httpx.Response(200, json={"ok": True, "proof": {"challenge": "sample", "validate": "v3"}})
        solver_q = api.Solver(self.store, IdleEngine(self.store.directory), idle_seconds=0.10)
        solver_q.solve(CHALLENGE)
        self.assertIsNotNone(solver_q._idle_timer)
        solver_q.quiesce()
        self.assertIsNone(solver_q._idle_timer)
        time.sleep(0.16)
        self.assertFalse(stopped.is_set())

        # stop() cancels any pending idle timer and stops the engine immediately.
        stopped.clear()
        solver_s = api.Solver(self.store, IdleEngine(self.store.directory), idle_seconds=5.0)
        solver_s.solve(CHALLENGE)
        self.assertIsNotNone(solver_s._idle_timer)
        solver_s.stop()
        self.assertIsNone(solver_s._idle_timer)
        self.assertTrue(stopped.is_set())

        # TASKDOCK_CAPTCHA_IDLE_SECONDS <= 0 disables idle auto-sleep.
        stopped.clear()
        with patch.dict(os.environ, {"TASKDOCK_CAPTCHA_IDLE_SECONDS": "0"}):
            solver_no_idle = api.Solver(self.store, IdleEngine(self.store.directory))
        self.assertEqual(solver_no_idle.idle_seconds, 0.0)
        solver_no_idle.solve(CHALLENGE)
        self.assertIsNone(solver_no_idle._idle_timer)
        solver_no_idle.stop()

    def test_engine_process_disables_prewarm_and_keepalive_and_supports_timeout(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        engine_dir = root / "engine"
        model_dir = root / "models"
        engine_dir.mkdir()
        model_dir.mkdir()
        (engine_dir / "main.py").write_text("", encoding="utf-8")
        engine = api.EngineProcess(engine_dir, model_dir, 90, 4, runtime=sys.executable)

        fake_proc = Mock()
        fake_proc.poll.return_value = None
        seen = {}

        def fake_popen(cmd, cwd=None, env=None, start_new_session=None):
            seen["env"] = env
            return fake_proc

        def fake_wait_ready(timeout):
            seen["timeout"] = timeout
            return True

        with patch.dict(os.environ, {"PREWARM": "1", "KEEPALIVE_INTERVAL": "60"}), \
                patch.object(api.subprocess, "Popen", side_effect=fake_popen), \
                patch.object(engine, "_wait_ready", side_effect=fake_wait_ready):
            engine.start(75, 5, timeout=7.5)

        self.assertEqual(seen["env"]["PREWARM"], "0")
        self.assertEqual(seen["env"]["KEEPALIVE_INTERVAL"], "0")
        self.assertEqual(seen["env"]["MIN_PASS_TIME"], "5")
        self.assertEqual(seen["timeout"], 7.5)
        self.assertEqual(engine.timeout_seconds, 75)
        self.assertEqual(engine.min_pass_time, 5)
        engine.process = None

        # Readiness timeout cleans up subprocess without self-deadlock and raises ModuleError.
        failed_proc = Mock()
        failed_proc.poll.return_value = None
        failed_proc.pid = 999999
        with patch.object(api.subprocess, "Popen", return_value=failed_proc), \
                patch.object(engine, "_wait_ready", return_value=False), \
                patch.object(api.os, "killpg", side_effect=OSError, create=True):
            with self.assertRaises(api.ModuleError):
                engine.start(75, 5, timeout=0.05)
        failed_proc.terminate.assert_called_once_with()
        failed_proc.wait.assert_called_once_with(timeout=5)
        self.assertIsNone(engine.process)
        self.assertIsNone(engine.port)
        self.assertIsNone(engine.token)
        self.assertFalse(engine.running())

    def test_engine_default_config_and_lifespan_skip_prewarm_and_keepalive(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.dict(os.environ, {"TMP_ROOT": str(root), "MODEL_DIR": str(root)}, clear=False):
            os.environ.pop("PREWARM", None)
            os.environ.pop("KEEPALIVE_INTERVAL", None)
            cfg = load("engine/config.py")
        self.assertFalse(cfg.PREWARM)
        self.assertEqual(cfg.KEEPALIVE_INTERVAL, 0.0)

        predict = Mock(ModelNotAvailable=type("Unavailable", (Exception,), {}))
        for name in ("httpx", "httpcore"):
            logger = logging.getLogger(name)
            self.addCleanup(logger.setLevel, logger.level)
        with patch.dict(sys.modules, config=cfg, crop_image=Mock(), predict=predict):
            sys.modules["crack"] = load("engine/crack.py")
            engine = load("engine/main.py")

        session = AsyncMock()
        session.__aenter__.return_value = session
        prewarm_mock = AsyncMock()
        keepalive_mock = AsyncMock()

        async def run_lifespan():
            async with engine.lifespan(engine.app):
                await asyncio.sleep(0)

        with patch.object(engine, "create_session", return_value=session), \
                patch.object(engine, "prewarm", prewarm_mock), \
                patch.object(engine, "keepalive_loop", keepalive_mock):
            asyncio.run(run_lifespan())
        prewarm_mock.assert_not_awaited()
        keepalive_mock.assert_not_awaited()

        cfg.PREWARM = True
        cfg.KEEPALIVE_INTERVAL = 30.0
        with patch.object(engine, "create_session", return_value=session), \
                patch.object(engine, "prewarm", prewarm_mock), \
                patch.object(engine, "keepalive_loop", keepalive_mock):
            asyncio.run(run_lifespan())
        prewarm_mock.assert_awaited_once_with(session)
        keepalive_mock.assert_awaited_once_with(session, 30.0)

    def test_each_request_uses_remaining_budget_without_replay(self):
        config = SimpleNamespace(HTTP_TIMEOUT=110, CONNECT_TIMEOUT=10)
        with patch.dict(sys.modules, config=config):
            engine = load("engine/crack.py")
        client = engine.Crack.__new__(engine.Crack)
        client.session = AsyncMock()
        client.deadline = 30
        with patch.object(engine, "time") as clock:
            clock.monotonic.side_effect = [10, 14, 29.5, 30, 31]
            asyncio.run(run_in_threadpool(client._get, "https://example.invalid"))
            with self.assertRaises(TimeoutError):
                asyncio.run(run_in_threadpool(client._get, "https://example.invalid"))
            with self.assertRaises(TimeoutError):
                asyncio.run(run_in_threadpool(client._get, "https://example.invalid"))
        first, last = client.session.get.call_args_list
        self.assertEqual(first.kwargs["timeout"].connect, 10)
        self.assertEqual(first.kwargs["timeout"].read, 20)
        self.assertEqual(set(last.kwargs["timeout"].as_dict().values()), {.5})

    def test_total_budget_cancels_slow_body_before_worker_returns(self):
        config = SimpleNamespace(HTTP_TIMEOUT=110, CONNECT_TIMEOUT=10)
        with patch.dict(sys.modules, config=config):
            engine = load("engine/crack.py")
        client = engine.Crack.__new__(engine.Crack)
        finished = threading.Event()

        async def slow(*args, **kwargs):
            try:
                await asyncio.sleep(2)
                self.fail("late response")
            finally:
                finished.set()

        client.session = AsyncMock()
        client.session.get.side_effect = slow
        client.deadline = time.monotonic() + .15
        with self.assertRaises(TimeoutError):
            asyncio.run(run_in_threadpool(client._get, "https://example.invalid"))
        self.assertTrue(finished.is_set())
        client.session.get.assert_awaited_once()

    def test_transport_error_is_not_replayed_and_parse_errors_are_safe(self):
        with patch.dict(sys.modules, config=SimpleNamespace()):
            engine = load("engine/crack.py")
        client = engine.Crack.__new__(engine.Crack)
        client.session = AsyncMock()
        client.deadline = None
        client.session.get.side_effect = httpx.ReadTimeout("private")
        with self.assertRaises(httpx.ReadTimeout):
            asyncio.run(run_in_threadpool(client._get, "https://example.invalid"))
        client.session.get.assert_awaited_once()
        for raw in ("private", '{"private":1}'):
            with self.assertRaises(engine.UpstreamError) as error:
                engine.parse_data(raw)
            self.assertNotIn("private", str(error.exception))

    def test_engine_lifespan_and_single_submission_on_timeout(self):
        root = self.store.directory
        config = Mock(TMP_ROOT=root, MAX_CONCURRENCY=1, LOG_LEVEL="INFO",
                      PREWARM=False, KEEPALIVE_INTERVAL=0)
        predict = Mock(ModelNotAvailable=type("Unavailable", (Exception,), {}))
        for name in ("httpx", "httpcore"):
            logger = logging.getLogger(name)
            self.addCleanup(logger.setLevel, logger.level)
        with patch.dict(sys.modules, config=config, crop_image=Mock(), predict=predict):
            sys.modules["crack"] = load("engine/crack.py")
            engine = load("engine/main.py")
        session = AsyncMock()
        session.__aenter__.return_value = session
        payload = engine.SolveRequest(**CHALLENGE, deadline=time.monotonic() + 10)

        async def run():
            async with engine.lifespan(engine.app):
                request = SimpleNamespace(app=engine.app)
                return await engine.solve(payload, request)

        with patch.object(engine, "create_session", return_value=session), \
                patch.object(engine, "require_token"), patch.object(engine, "Crack") as factory, \
                patch.object(engine.random, "uniform", return_value=0), \
                patch.object(engine, "recognize", return_value=([1], "nine")):
            worker = factory.return_value.__enter__.return_value
            worker.get_pic.return_value = (None, None, "nine")
            worker.passtime_target_ms.return_value = worker.elapsed_since_pic_ms.return_value = 0
            worker.verify.side_effect = httpx.ReadTimeout("private")
            result = asyncio.run(run())
        self.assertEqual(result.status_code, 504)
        self.assertIs(factory.call_args.kwargs["session"], session)
        worker.verify.assert_called_once_with([1], deadline=payload.deadline)
        session.__aexit__.assert_awaited_once()
        self.assertTrue(engine.SEMAPHORE.acquire(blocking=False))
        engine.SEMAPHORE.release()

    def test_engine_classification_and_cleanup(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = Mock(TMP_ROOT=root, MAX_CONCURRENCY=1, LOG_LEVEL="INFO")
        predict = Mock(ModelNotAvailable=type("Unavailable", (Exception,), {}))
        for name in ("httpx", "httpcore"):
            logger = logging.getLogger(name)
            self.addCleanup(logger.setLevel, logger.level)
            logger.setLevel(logging.DEBUG)
        with patch.dict(sys.modules, config=config, crop_image=Mock(), predict=predict):
            sys.modules["crack"] = load("engine/crack.py")
            engine = load("engine/main.py")
        for name in ("httpx", "httpcore"):
            self.assertEqual(logging.getLogger(name).level, logging.WARNING)
        payload = engine.SolveRequest(**CHALLENGE, deadline=engine.time.monotonic() + 10)
        with patch.object(engine, "Crack") as factory, patch.object(engine.time, "sleep"):
            mock = factory.return_value.__enter__.return_value
            predict.predict_onnx_pdl.return_value = []
            for kind, failure, code in [
                ("other", None, "unsupported_challenge"),
                ("nine", None, "recognition_empty"),
                ("nine", engine.UpstreamError("private"), "upstream_error"),
                ("nine", httpx.ReadTimeout("private"), "timeout"),
                ("nine", ValueError("private"), "internal_error"),
            ]:
                mock.get_c_s.side_effect = failure
                mock.get_pic.return_value = (None, None, kind)
                result = engine.handle_solve(payload)
                self.assertEqual(json.loads(result.body)["code"], code)
                self.assertNotIn(b"private", result.body)
                self.assertEqual(list(root.iterdir()), [])
            self.assertEqual(factory.call_args.kwargs["deadline"], payload.deadline)
            payload.deadline = 0
            self.assertEqual(engine.handle_solve(payload).status_code, 504)
            mock.verify.assert_not_called()

    def test_engine_retries_on_recognition_empty_and_timeout_before_verify(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = Mock(TMP_ROOT=root, MAX_CONCURRENCY=1, LOG_LEVEL="INFO")
        predict = Mock(ModelNotAvailable=type("Unavailable", (Exception,), {}))
        for name in ("httpx", "httpcore"):
            logger = logging.getLogger(name)
            self.addCleanup(logger.setLevel, logger.level)
        with patch.dict(sys.modules, config=config, crop_image=Mock(), predict=predict):
            sys.modules["crack"] = load("engine/crack.py")
            engine = load("engine/main.py")
        payload = engine.SolveRequest(**CHALLENGE, deadline=time.monotonic() + 30)
        with patch.object(engine, "Crack") as factory, \
                patch.object(engine.time, "sleep"), \
                patch.object(engine.random, "uniform", return_value=0), \
                self.assertLogs("taskdock-captcha", level="WARNING") as logs:
            worker = factory.return_value.__enter__.return_value
            worker.get_pic.side_effect = [
                httpx.ReadTimeout("private"),
                (None, None, "nine"),
                (None, None, "nine"),
            ]
            worker.passtime_target_ms.return_value = worker.elapsed_since_pic_ms.return_value = 0
            worker.verify.return_value = json.dumps({"data": {"validate": "ok-val", "challenge": "sample"}})
            predict.predict_onnx_pdl.side_effect = [[], [[1, 2]]]
            result = engine.handle_solve(payload)
        self.assertIsInstance(result, dict)
        self.assertTrue(result["ok"])
        self.assertEqual(worker.get_pic.call_count, 3)
        worker.verify.assert_called_once()
        joined = "\n".join(logs.output)
        self.assertIn("stage=get_pic", joined)
        self.assertIn("exc=ReadTimeout", joined)
        self.assertIn("stage=recognize", joined)
        self.assertNotIn("private", joined)
        self.assertEqual(list(root.iterdir()), [])

    def test_engine_timeout_at_verify_logs_stage_without_retry(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = Mock(TMP_ROOT=root, MAX_CONCURRENCY=1, LOG_LEVEL="INFO")
        predict = Mock(ModelNotAvailable=type("Unavailable", (Exception,), {}))
        for name in ("httpx", "httpcore"):
            logger = logging.getLogger(name)
            self.addCleanup(logger.setLevel, logger.level)
        with patch.dict(sys.modules, config=config, crop_image=Mock(), predict=predict):
            sys.modules["crack"] = load("engine/crack.py")
            engine = load("engine/main.py")
        payload = engine.SolveRequest(**CHALLENGE, deadline=time.monotonic() + 30)
        with patch.object(engine, "Crack") as factory, \
                patch.object(engine.time, "sleep"), \
                patch.object(engine.random, "uniform", return_value=0), \
                self.assertLogs("taskdock-captcha", level="WARNING") as logs:
            worker = factory.return_value.__enter__.return_value
            worker.get_pic.return_value = (None, None, "nine")
            worker.passtime_target_ms.return_value = worker.elapsed_since_pic_ms.return_value = 0
            predict.predict_onnx_pdl.return_value = [[1, 2]]
            worker.verify.side_effect = httpx.ReadTimeout("private")
            result = engine.handle_solve(payload)
        self.assertEqual(result.status_code, 504)
        worker.verify.assert_called_once()
        joined = "\n".join(logs.output)
        self.assertIn("stage=verify", joined)
        self.assertIn("exc=ReadTimeout", joined)
        self.assertNotIn("private", joined)

    def test_predict_onnx_pdl_fallback_and_low_confidence(self):
        try:
            import numpy as np
            from PIL import Image
        except ImportError:
            self.skipTest("numpy and Pillow are required for ONNX prediction test")

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for idx in range(10):
            Image.new("RGB", (10, 10), (idx, idx, idx)).save(root / f"cropped_{idx}.jpg")

        config = SimpleNamespace(
            NINE_MODEL="dummy.onnx",
            CLICK_MODEL="click.onnx",
            YOLO_MODEL="yolo.onnx",
            DINO_MODEL="dino.onnx",
            DINO_HEAD_MODEL="head.onnx",
            MODEL_DIR=root,
        )
        fake_ort = SimpleNamespace(
            get_device=lambda: "CPU",
            InferenceSession=Mock(),
        )
        with patch.dict(sys.modules, config=config, crop_image=Mock(
            crop_image=Mock(), bytes_to_pil=Mock()), onnxruntime=fake_ort):
            predict_mod = load("engine/predict.py")

        # 4 classes: target top-1=0, top-2=1 (high enough softmax prob ~0.32)
        # sub-images 0..8: none has top-1==0 or top-2==0; sub-image 2 has top-1==1
        outputs_hit = np.full((10, 4), -5.0, dtype=np.float32)
        for i in range(9):
            outputs_hit[i, 2] = 2.0
            outputs_hit[i, 3] = 1.0
        outputs_hit[2, 1] = 3.0
        outputs_hit[9] = np.array([1.0, 0.5, -5.0, -5.0], dtype=np.float32)

        session = Mock()
        session.get_inputs.return_value = [SimpleNamespace(name="x")]
        session.run.return_value = [outputs_hit]
        with patch.object(predict_mod, "get_session", return_value=session):
            self.assertEqual(predict_mod.predict_onnx_pdl(root), [[1, 3]])

        # Low confidence: target logits uniform across 10 classes -> top-2 prob = 0.10 < 0.15
        outputs_low = np.zeros((10, 10), dtype=np.float32)
        for i in range(9):
            outputs_low[i, 2] = 5.0
            outputs_low[i, 3] = 4.0
        outputs_low[2, 1] = 5.0
        outputs_low[9, 0] = 0.01  # top-1=0, all others ~0.10 < 0.15
        session.run.return_value = [outputs_low]
        with patch.object(predict_mod, "get_session", return_value=session):
            self.assertEqual(predict_mod.predict_onnx_pdl(root), [])

    def test_keepalive_exponential_backoff_cap_throttle_and_recovery(self):
        with patch.dict(sys.modules, config=SimpleNamespace()):
            engine = load("engine/crack.py")

        sleeps = []
        # 2 urls per round: 10 full-failure rounds (20 raises), then 1 success round (2 returns)
        session = AsyncMock()
        session.get.side_effect = (
            [httpx.ConnectTimeout("private")] * 20
            + [SimpleNamespace(status_code=200), SimpleNamespace(status_code=200)]
            + [RuntimeError("stop-loop")]
        )

        async def fake_sleep(delay):
            sleeps.append(delay)
            if len(sleeps) > 11:
                raise asyncio.CancelledError

        with patch.object(engine.anyio, "sleep", side_effect=fake_sleep), \
                self.assertLogs(engine.logger, level="INFO") as logs:
            async def run():
                try:
                    await engine.keepalive_loop(session, 60.0)
                except (asyncio.CancelledError, RuntimeError):
                    pass
            asyncio.run(run())

        self.assertEqual(
            sleeps,
            [60.0, 120.0, 240.0, 480.0, 600.0, 600.0, 600.0, 600.0, 600.0, 600.0, 600.0, 60.0],
        )
        warnings = [m for m in logs.output if "WARNING" in m]
        # Rounds 1..4 (ramp to cap) + round 9 (capped_failures == 6) => 5 warnings total
        self.assertEqual(len(warnings), 5)
        self.assertIn("consecutive_failures=1", warnings[0])
        self.assertIn("next_retry_s=120", warnings[0])
        self.assertIn("consecutive_failures=9", warnings[-1])
        self.assertIn("next_retry_s=600", warnings[-1])
        self.assertNotIn("private", "\n".join(logs.output))
        infos = [m for m in logs.output if "INFO" in m]
        self.assertTrue(any("保活恢复" in m and "previous_failures=10" in m for m in infos))

    def test_keepalive_stops_promptly_during_backoff(self):
        with patch.dict(sys.modules, config=SimpleNamespace()):
            engine = load("engine/crack.py")

        session = AsyncMock()
        session.get.side_effect = httpx.ConnectTimeout("private")
        stop = None

        async def run_with_event():
            nonlocal stop
            stop = engine.anyio.Event()
            async with engine.anyio.create_task_group() as tg:
                tg.start_soon(engine.keepalive_loop, session, 600.0, stop)
                await engine.anyio.sleep(0.05)
                stop.set()

        t0 = time.monotonic()
        asyncio.run(run_with_event())
        self.assertLess(time.monotonic() - t0, 1.0)

        async def run_with_cancel():
            async with engine.anyio.create_task_group() as tg:
                tg.start_soon(engine.keepalive_loop, session, 600.0)
                await engine.anyio.sleep(0.05)
                tg.cancel_scope.cancel()

        t1 = time.monotonic()
        asyncio.run(run_with_cancel())
        self.assertLess(time.monotonic() - t1, 1.0)
