import sys
import unittest
from unittest.mock import patch

import httpx

from test_skland import load_plugin


account = load_plugin("miyoushe-account", "test_audit_account")
api = account.miyoushe


class Stream(httpx.SyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.yielded = 0
        self.closed = False

    def __iter__(self):
        for chunk in self.chunks:
            self.yielded += 1
            yield chunk

    def close(self):
        self.closed = True


class BusinessResponseBounds(unittest.TestCase):
    def test_normal_response_and_headers_are_preserved(self):
        stream = Stream([b'{"retcode":0,', b'"data":{"ok":true}}'])
        with httpx.Client(transport=httpx.MockTransport(
                lambda _: httpx.Response(200, stream=stream, headers={"X-Synthetic": "yes"}))) as http:
            result, headers = api.Client({}, http).request("test", "GET", "https://example.test/")
        self.assertEqual(result, {"retcode": 0, "data": {"ok": True}})
        self.assertEqual(headers["X-Synthetic"], "yes")
        self.assertTrue(stream.closed)

    def test_oversized_response_closes_stream_without_consuming_remainder(self):
        stream = Stream([b" " * api.MAX_RESPONSE_BYTES, b"x", b"must not be read"])
        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=stream))) as http:
            with self.assertRaisesRegex(api.APIError, "大小限制") as caught:
                api.Client({}, http).request("test", "POST", "https://example.test/")
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(stream.yielded, 2)
        self.assertTrue(stream.closed)

    def test_total_read_deadline_preserves_no_replay_after_submission(self):
        for method in ("GET", "POST"):
            with self.subTest(method=method):
                stream = Stream([b'{"retcode":0}'])
                with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=stream))) as http:
                    with patch.object(sys.modules[api.__name__].time, "monotonic", side_effect=[0, 25]):
                        with self.assertRaisesRegex(api.APIError, "读取超时") as caught:
                            api.Client({}, http).request("test", method, "https://example.test/")
                self.assertFalse(caught.exception.retryable)
                self.assertTrue(stream.closed)

    def test_public_code_feed_has_the_same_total_read_budget(self):
        stream = Stream([b"[]"])
        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=stream))) as http:
            with patch.object(sys.modules[api.__name__].time, "monotonic", side_effect=[0, 25]):
                with self.assertRaisesRegex(api.APIError, "读取超时"):
                    api.Client({}, http).genshin_feed_codes(0)
        self.assertTrue(stream.closed)

    def test_redemption_get_distinguishes_unsent_requests_from_unknown_results(self):
        credentials = dict(uid="101", mid="synthetic-mid", stoken="synthetic-app",
                           cookie_token="synthetic-web", ltoken="synthetic-login")
        role = ("hk4e_cn", "cn_gf01", "201")
        cases = ((httpx.ConnectTimeout, True), (httpx.PoolTimeout, True), (httpx.ConnectError, True),
                 (httpx.ReadTimeout, False), (httpx.WriteError, False), (429, False), (503, False))
        for result, not_sent in cases:
            with self.subTest(result=result):
                def respond(request):
                    self.assertEqual(request.method, "GET")
                    if isinstance(result, int):
                        return httpx.Response(result)
                    raise result("synthetic transport failure", request=request)

                with httpx.Client(transport=httpx.MockTransport(respond)) as http:
                    with self.assertRaises(api.APIError) as caught:
                        api.Client({}, http).redeem(credentials, role, "ABCDE")
                self.assertIs(caught.exception.request_not_sent, not_sent)
                self.assertIs(caught.exception.retryable, not_sent)

        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(429))) as http:
            with self.assertRaises(api.APIError) as caught:
                api.Client({}, http).request("test", "POST", "https://example.test/")
        self.assertTrue(caught.exception.retryable)
        self.assertFalse(caught.exception.request_not_sent)
