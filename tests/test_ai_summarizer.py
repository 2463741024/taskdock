import asyncio
import json
import os
import re
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

from test_skland import load_plugin

plugin = load_plugin("ai-summarizer", "test_ai_summarizer_plugin")
from test_ai_summarizer_plugin import create
from test_ai_summarizer_plugin import summary


class FixtureStream(httpx.AsyncByteStream):
    def __init__(self, body):
        self.body = body

    async def __aiter__(self):
        yield self.body


class SummaryTests(unittest.TestCase):
    @patch.dict(os.environ, {"TASKDOCK_AI_SUMMARIZER_LOCAL_MODELS": "qwen:3b, gemma:4b"})
    def setUp(self):
        self.configure_app()
        self.requests = []
        self.handler = lambda _: self.reply(b'{"done":true,"response":"Model output"}')
        client = httpx.AsyncClient

        def dispatch(request):
            self.requests.append(request)
            return self.handler(request)

        def fixture_client(**kwargs):
            self.assertIs(kwargs["trust_env"], False)
            self.assertIs(kwargs["follow_redirects"], False)
            return client(transport=httpx.MockTransport(dispatch), **kwargs)

        self.enterContext(patch.object(summary.httpx, "AsyncClient", side_effect=fixture_client))

    def configure_app(self):
        self.addon = create(SimpleNamespace(hub=SimpleNamespace()))
        self.client = self.addon.wsgi.test_client()
        homepage = self.client.get("/", environ_overrides={"SCRIPT_NAME": "/m/ai-summarizer"})
        self.assertEqual(homepage.status_code, 200)
        self.assertEqual(homepage.headers["Cache-Control"], "no-store")
        self.assertIn(b"/m/ai-summarizer/static/summary.js", homepage.data)
        self.headers = {"X-Local-Token": re.search(
            rb'name="local-token" content="([^"]+)"', homepage.data)[1].decode()}
        return homepage.get_data(as_text=True)

    @staticmethod
    def reply(body, status=200, **headers):
        return httpx.Response(status, stream=FixtureStream(body), headers=headers)

    def post(self, data, headers=None):
        return self.client.post("/api/summarize", json=data,
                                headers=self.headers if headers is None else headers)

    def opted_in(self):
        return self.post({"text": "Fixture source.", "use_ollama": True, "model": "qwen:3b"})

    def test_default_and_capability_are_pure(self):
        text = "One. Two!\nThree.\nFour."
        extract = self.addon.capabilities["text.summary.extract.v1"]
        self.assertEqual(extract(text), "One.\nTwo!\nThree.")
        self.assertEqual(len(extract("x" * summary.MAX_TEXT)), summary.MAX_SUMMARY)
        response = self.post({"text": text, "model": "qwen:3b"})
        self.assertEqual(response.json, {"summary": extract(text), "method": "extractive"})
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(self.post({"text": text, "model": "qwen:3b", "use_ollama": False}).json,
                         response.json)
        self.assertEqual(self.requests, [])

    @patch.dict(os.environ)
    def test_missing_or_malformed_allowlist_fails_closed(self):
        key = "TASKDOCK_AI_SUMMARIZER_LOCAL_MODELS"
        for config in (None, "", "qwen:3b,", "qwen:3b,qwen:cloud"):
            with self.subTest(config=config):
                if config is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = config
                homepage = self.configure_app()
                self.assertIn('aria-describedby="ollama-privacy" disabled', homepage)
                denied = self.opted_in()
                self.assertEqual(denied.status_code, 403)
                self.assertNotEqual(denied.json.get("code"), "plugin_session_expired")
                self.assertEqual(self.post({"text": "Fixture source."}).json["method"], "extractive")
                self.assertEqual(self.requests, [])

    def test_only_exact_approved_models_are_accepted_and_shown(self):
        homepage = self.client.get("/").get_data(as_text=True)
        self.assertIn('<option value="qwen:3b">', homepage)
        self.assertIn('<option value="gemma:4b">', homepage)
        self.assertIn("完整原文", homepage)
        self.assertIn("TaskDock 无法验证这些设置", homepage)
        for model in ("qwen", "Qwen:3b", "qwen:7b"):
            with self.subTest(model=model):
                denied = self.post({
                    "text": "Fixture source.", "use_ollama": True, "model": model,
                })
                self.assertEqual(denied.status_code, 403)
                self.assertNotEqual(denied.json.get("code"), "plugin_session_expired")
        self.assertEqual(self.requests, [])

    def test_explicit_consent_posts_only_to_fixed_loopback(self):
        self.assertEqual(self.opted_in().json, {"summary": "Model output", "method": "ollama"})
        request, = self.requests
        self.assertEqual(str(request.url), "http://127.0.0.1:11434/api/generate")
        self.assertEqual(request.method, "POST")
        payload = json.loads(request.content)
        self.assertEqual(payload["prompt"], "Fixture source.")
        self.assertEqual(payload["model"], "qwen:3b")
        self.assertIs(payload["stream"], False)
        self.assertEqual(payload["options"]["num_predict"], 384)

    def test_rejects_invalid_input_and_cross_origin_before_transport(self):
        payload = {"text": "Fixture source.", "use_ollama": True, "model": "qwen"}
        self.assertEqual(self.post(payload, {}).status_code, 403)
        self.assertEqual(self.post(payload, {**self.headers, "Origin": "https://example.test"}).status_code, 403)
        for key, value in [
            ("text", " "), ("text", "x" * 8001), ("text", "\ud800"), ("use_ollama", "true"),
            ("model", "example.test/remote"), ("model", "qwen:3b-cloud"),
        ]:
            with self.subTest(key=key, value=repr(value)[:60]):
                self.assertEqual(self.post({**payload, key: value}).status_code, 400)
        oversized = self.post({"text": "x" * 65536})
        self.assertEqual(oversized.status_code, 413)
        self.assertEqual(self.requests, [])

    def test_fallback_on_redirect_bad_response_or_transport_failure(self):
        def disconnect(request):
            raise httpx.ConnectError("fixture transport failure", request=request)

        for handler in (
            lambda _: self.reply(b"", 302, Location="https://example.test/"),
            lambda _: self.reply(b"x" * (summary.MAX_RESPONSE + 1)),
            lambda _: self.reply(b"invalid json"),
            lambda _: self.reply(b'{"done":false,"response":"partial"}'),
            lambda _: self.reply(b'{"done":true,"response":"\\ud800"}'),
            disconnect,
        ):
            self.requests.clear()
            self.handler = handler
            self.assertEqual(self.opted_in().json, {
                "summary": "Fixture source.", "method": "extractive", "reason": "ollama_unavailable",
            })
            self.assertEqual(len(self.requests), 1)

    def test_deadline_applies_to_whole_request(self):
        async def slow(*_args):
            await asyncio.Future()

        with patch.object(summary, "_generate", slow), patch.object(summary, "OLLAMA_DEADLINE", .01):
            self.assertEqual(self.opted_in().json["reason"], "ollama_unavailable")
        self.assertEqual(self.opted_in().json["method"], "ollama")
