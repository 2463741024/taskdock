import asyncio
import importlib.util
import json
import logging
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
        engine = Mock(model_dir=self.store.directory)
        with patch.object(api, "EngineProcess", return_value=engine):
            solver, app = api.create_service(self.store.directory)
        client = app.test_client()
        old = solver.store.settings()
        new = dict(old, timeout_seconds=60)
        with patch.object(solver.condition, "wait_for", return_value=False):
            self.assertEqual(client.post("/api/config", json=new).status_code, 503)
        self.assertTrue(solver.accepting)
        engine.stop.assert_not_called()
        self.assertEqual(solver.store.settings(), old)
        engine.start.side_effect = api.ModuleError("failed")
        self.assertEqual(client.post("/api/config", json=new).status_code, 503)
        self.assertFalse(solver.accepting)
        self.assertFalse(solver.status()["engine"]["running"])
        self.assertEqual(solver.store.settings(), old)
        engine.start.side_effect = lambda *_: self.assertEqual(solver.store.settings(), old)
        with patch.object(solver.store, "_write", side_effect=OSError):
            self.assertEqual(client.post("/api/config", json=new).status_code, 503)
        self.assertFalse(solver.accepting)
        self.assertEqual(solver.store.settings(), old)
        self.assertEqual(client.post("/api/config", json=new).status_code, 200)
        self.assertEqual(solver.store.settings(), new)
        self.assertTrue(solver.accepting)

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
        config = Mock(TMP_ROOT=root, MAX_CONCURRENCY=1, LOG_LEVEL="INFO", PREWARM=False)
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
