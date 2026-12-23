import hashlib
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from module_runtime import Hub
from plugin_environment import EnvironmentError


class ReleaseAssetsTest(unittest.TestCase):
    data = b"offline model"
    token = "mock_only_123"
    base = "https://api.github.com/repos/example/models"
    tag = base + "/releases/tags/miyoushe-captcha-models-v1"
    asset = base + "/releases/assets/42"
    signed = "https://objects.githubusercontent.com/model?sig=private_example"

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.requests = []
        self.hub = Hub(root / "data", root, transport=httpx.MockTransport(self.handle))
        self.addCleanup(self.hub.close)
        self.hub.manager = Mock()
        self.hub.manager.source.return_value = dict(enabled=True, repository="example/models",
                                                    branch="stable", token=self.token)
        self.item = dict(module="miyoushe-captcha", name="model.onnx", size=len(self.data),
                         sha256=hashlib.sha256(self.data).hexdigest())
        self.target = self.hub.environments.root / self.item["name"]
        self.target.parent.mkdir(parents=True, exist_ok=True)
        self.metadata = {"assets": [{"name": "other", "id": 1}, {"name": "model.onnx", "id": 42}]}

    def handle(self, request):
        self.requests.append(request)
        if str(request.url) == self.tag:
            return httpx.Response(200, json=self.metadata)
        return self.download(request)

    def download(self, request):
        if str(request.url) == self.asset:
            return httpx.Response(302, headers={"Location": self.signed})
        return httpx.Response(200, content=self.data)

    def fetch(self):
        self.hub.fetch_asset(self.item, self.target, "custom")

    def tearDown(self):
        self.assertEqual(list(self.target.parent.glob("*.tmp")), [])
        self.assertFalse(self.hub._asset_inflight)

    def test_release_redirect(self):
        with self.assertNoLogs("httpx", level="INFO"):
            self.fetch()
        self.hub.manager.source.assert_called_once_with("custom", private=True)
        self.assertEqual([str(r.url) for r in self.requests], [self.tag, self.asset, self.signed])
        meta, asset, redirect = self.requests
        self.assertEqual(meta.headers["Accept"], "application/vnd.github+json")
        self.assertEqual(meta.headers["X-GitHub-Api-Version"], "2022-11-28")
        for req in (meta, asset):
            self.assertEqual(req.headers["Authorization"], "Bearer " + self.token)
        for req in (asset, redirect):
            self.assertEqual(req.headers["Accept"], "application/octet-stream")
        self.assertNotIn("Authorization", redirect.headers)
        self.assertEqual(self.target.read_bytes(), self.data)
        self.assertEqual(hashlib.sha256(self.target.read_bytes()).hexdigest(), self.item["sha256"])

    def test_bad_redirect(self):
        for url in ("http://example.org/file", "https://user@example.org/file", "//other.example/file",
                    "https:///missing", "https://example.org:99999/file"):
            with self.subTest(url=url):
                self.requests.clear()
                self.download = lambda req: httpx.Response(302, headers={"Location": url})
                with self.assertRaises(EnvironmentError):
                    self.fetch()
                self.assertEqual(len(self.requests), 2)
                self.assertFalse(self.target.exists())

    def test_relative_redirect_limit(self):
        self.download = lambda req: httpx.Response(307, headers={"Location": "/again"})
        with self.assertRaises(EnvironmentError):
            self.fetch()
        self.assertEqual(len(self.requests), 5)
        for req in self.requests[2:]:
            self.assertEqual(str(req.url), "https://api.github.com/again")
            self.assertNotIn("Authorization", req.headers)

    def test_digest_mismatch(self):
        self.download = lambda req: httpx.Response(200, content=b"x" * len(self.data))
        with self.assertRaisesRegex(EnvironmentError, "SHA-256"):
            self.fetch()
        self.assertFalse(self.target.exists())

    def test_ready_target(self):
        self.target.write_bytes(self.data)
        self.fetch()
        self.assertEqual(self.requests, [])

    def test_local_preserves_old_until_verified(self):
        local = self.hub.catalog_root / "assets" / self.item["sha256"]
        local.parent.mkdir()
        self.target.write_bytes(b"old")
        local.write_bytes(self.data + b"x")
        with self.assertRaisesRegex(EnvironmentError, "超过"):
            self.fetch()
        self.assertEqual(self.target.read_bytes(), b"old")
        local.write_bytes(self.data)
        with patch.object(self.hub.installations, "check_cancelled", side_effect=ValueError("cancel")):
            with self.assertRaises(EnvironmentError):
                self.fetch()
        self.assertEqual(self.target.read_bytes(), b"old")
        self.fetch()
        self.assertEqual(self.target.read_bytes(), self.data)
        self.assertFalse(self.requests)

    def test_contents_fallback(self):
        for status in (404, 200):
            with self.subTest(status=status):
                self.requests.clear()
                self.hub.transport = httpx.MockTransport(self.fallback(status))
                self.fetch()
                meta, content = self.requests
                self.assertEqual(str(meta.url), self.tag)
                self.assertEqual(str(content.url), self.base + "/contents/assets/" + self.item["sha256"] + "?ref=stable")
                self.assertEqual(content.headers["Authorization"], "Bearer " + self.token)
                self.assertEqual(self.target.read_bytes(), self.data)
                self.target.unlink()

    def fallback(self, status):
        def respond(request):
            self.requests.append(request)
            if str(request.url) == self.tag:
                return httpx.Response(status, json={"assets": []})
            return httpx.Response(200, content=self.data)
        return respond

    def test_single_flight(self):
        entered, resume, waiting = threading.Event(), threading.Event(), threading.Event()

        def block(request):
            entered.set()
            if not resume.wait(5):
                raise TimeoutError
            return httpx.Response(200, content=self.data)

        self.download = block
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.fetch)
            try:
                self.assertTrue(entered.wait(5))
                for lock in (self.hub.lock, self.hub.operations, self.hub._asset_inflight_lock):
                    self.assertTrue(lock.acquire(blocking=False))
                    lock.release()
                flight, = self.hub._asset_inflight.values()
                event = flight["event"]
                wait = event.wait

                def observe(timeout=None):
                    waiting.set()
                    return wait(timeout)

                with patch.object(event, "wait", observe):
                    second = pool.submit(self.fetch)
                    self.assertTrue(waiting.wait(5))
            finally:
                resume.set()
            first.result(5)
            second.result(5)
        self.assertEqual([str(r.url) for r in self.requests], [self.tag, self.asset])
        self.assertEqual(self.target.read_bytes(), self.data)

    def test_redacted_failures(self):
        def broken_stream():
            yield b"x" * (1024 * 1024)
            raise httpx.ReadTimeout(self.signed + self.token)

        def respond(request):
            if str(request.url) == self.asset:
                return httpx.Response(302, headers={"Location": self.signed})
            if status:
                return httpx.Response(status, text=self.signed + self.token)
            return httpx.Response(200, content=broken_stream())

        self.item["size"] = 2 * 1024 * 1024
        self.download = respond
        for status in (401, 403, None):
            with self.subTest(status=status):
                with self.assertRaises(EnvironmentError) as error:
                    self.fetch()
                message = str(error.exception)
                if status:
                    self.assertIn(str(status), message)
                self.assertNotIn(self.token, message)
                self.assertNotIn("private_example", message)
                self.assertFalse(self.target.exists())
