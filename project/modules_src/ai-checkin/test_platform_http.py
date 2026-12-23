import gzip
import unittest
from importlib import import_module

import httpx


platform_http = import_module("modules_src.ai-checkin.platform_http")
URL = "https://api.trae.cn/checkin-test"


class PlatformHTTPTests(unittest.TestCase):
    def test_gzip_stream_is_decoded_once(self):
        decoded = b'{"ok":true}'
        compressed = gzip.compress(decoded)

        def transport(request):
            encodings = request.headers["Accept-Encoding"].split(",")
            self.assertIn("gzip", {item.strip() for item in encodings})
            return httpx.Response(
                200,
                headers={
                    "Content-Encoding": "gzip",
                    "Content-Length": str(len(compressed)),
                    "Content-Type": "application/json",
                },
                stream=httpx.ByteStream(compressed),
            )

        client = platform_http.PlatformHTTP(transport=httpx.MockTransport(transport))
        response = client.response(URL)
        self.assertEqual(response.json(), {"ok": True})
        self.assertNotIn("Content-Encoding", response.headers)
        self.assertEqual(response.headers["Content-Length"], str(len(decoded)))
        self.assertEqual(response.headers["Content-Type"], "application/json")

    def test_unknown_encoding_fails_before_returning_undecoded_bytes(self):
        transport = httpx.MockTransport(lambda request: httpx.Response(
            200,
            headers={"Content-Encoding": "unknown"},
            stream=httpx.ByteStream(b"unknown encoding"),
        ))
        client = platform_http.PlatformHTTP(transport=transport)
        with self.assertRaises(platform_http.PlatformError) as error:
            client.response(URL)
        self.assertEqual(error.exception.code, "FORMAT")

    def test_bad_gzip_keeps_cause_without_replaying_post(self):
        calls = []

        def transport(request):
            calls.append(request.method)
            return httpx.Response(
                200,
                headers={"Content-Encoding": "gzip"},
                stream=httpx.ByteStream(b"invalid gzip bytes"),
            )

        client = platform_http.PlatformHTTP(transport=httpx.MockTransport(transport))
        with self.assertRaises(platform_http.PlatformError) as error:
            client.get_json(URL, "POST", json={})
        self.assertEqual(error.exception.code, "NETWORK")
        self.assertIsInstance(error.exception.__cause__, httpx.DecodingError)
        self.assertEqual(calls, ["POST"])
