import socket
import unittest
from unittest.mock import MagicMock, patch

from test_feed_subscriptions import fetch
from test_webpage_monitor import Fetcher


class FetchFallback(unittest.TestCase):
    def test_fallback_uses_only_resolved_addresses_and_original_tls_name(self):
        addresses = [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:4700:4700::1111", 443, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443)),
        ]
        for run, protocol, kind in ((Fetcher().fetch, "HTTPConnection", "text/plain"),
                                    (fetch, "HTTPSConnection", "application/rss+xml")):
            for succeeds in (True, False):
                with self.subTest(protocol=protocol, succeeds=succeeds):
                    first, second, tls, conn = (MagicMock() for _ in range(4))
                    first.connect.side_effect = TimeoutError()
                    if not succeeds:
                        second.connect.side_effect = OSError()
                    response = conn.getresponse.return_value
                    response.status = 200
                    response.getheader.side_effect = lambda key, default=None: kind if key == "Content-Type" else default
                    response.read1.side_effect = [b"fixture", b""]

                    def close():
                        if conn.sock:
                            conn.sock.close()
                            conn.sock = None

                    conn.close.side_effect = close
                    with patch("socket.getaddrinfo", return_value=addresses), \
                            patch("socket.socket", side_effect=[first, second]), \
                            patch("ssl.create_default_context", return_value=tls), \
                            patch(f"http.client.{protocol}", return_value=conn):
                        if succeeds:
                            run("https://example.com/feed")
                            tls.wrap_socket.assert_called_once_with(second, server_hostname="example.com")
                        else:
                            with self.assertRaises(ValueError):
                                run("https://example.com/feed")
                            conn.request.assert_not_called()
                        first.connect.assert_called_once_with(addresses[0][4])
                        second.connect.assert_called_once_with(addresses[1][4])
                        self.assertLessEqual(first.settimeout.call_args.args[0], 2.5)
                        first.close.assert_called_once()
