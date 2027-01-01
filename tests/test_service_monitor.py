import json
import socket
import sqlite3
import ssl
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from module_runtime import ModuleError
from test_skland import load_plugin

load_plugin("service-monitor", "test_service_monitor_plugin")
from test_service_monitor_plugin import probe as network
from test_service_monitor_plugin.app import create_app
from test_service_monitor_plugin.service import ERROR_WAIT, MAX_IDLE_WAIT, Service


URL = "https://nas.example.test:8443/health"
ADDRESS = "192.168.1.10"
ALLOWLIST = json.dumps({URL: ADDRESS})


UNSAFE = [
    (URL, "127.0.0.1"),
    (URL, "169.254.169.254"),
    (URL, "::ffff:c0a8:10a"),
    (URL, "ff02::1"),
    (URL, "64:ff9b::a00:1"),
    (URL + "?token=fixture", ADDRESS),
    (URL + "#fragment", ADDRESS),
    (URL.replace("nas.", "user:secret@nas."), ADDRESS),
    (URL + "/../other", ADDRESS),
    (URL + "%0d", ADDRESS),
    ("http://192.168.1.20/", ADDRESS),
]


REPLIES = [
    (b"HTTP/1.1 200 OK\r\n", ("tls_expiring", 200)),
    (b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1/\r\n", ("http_error", 302)),
    (b"HTTP/1.1 503 Service Unavailable\r\n", ("http_error", 503)),
    (b"x" * 513, ("invalid_response", None)),
]


def check_probe(reply, expected, reads=None):
    endpoint = network.approved_targets(ALLOWLIST)[URL]
    raw, secure, tls = MagicMock(), MagicMock(), Mock()
    raw.__enter__.return_value = raw
    secure.__enter__.return_value = secure
    secure.recv.side_effect = [bytes([byte]) for byte in reply] + [b""]
    secure.getpeercert.return_value = {"notAfter": "Dec 17 00:00:00 2026 GMT"}
    tls.wrap_socket.return_value = secure
    expiry = int(ssl.cert_time_to_seconds("Dec 17 00:00:00 2026 GMT"))
    with patch.object(network.socket, "socket", return_value=raw) as connector, \
         patch.object(network.socket, "getaddrinfo", side_effect=AssertionError("unexpected DNS")), \
         patch.object(network.ssl, "SSLContext", return_value=tls) as context, \
         patch.object(network.time, "time", return_value=expiry - 86400):
        assert network.probe(endpoint, 30) == (*expected, expiry)
    connector.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM)
    raw.connect.assert_called_once_with((ADDRESS, 8443))
    context.assert_called_once_with(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_default_certs.assert_called_once()
    tls.wrap_socket.assert_called_once_with(raw, server_hostname="nas.example.test")
    secure.sendall.assert_called_once_with(
        b"HEAD /health HTTP/1.1\r\nHost: nas.example.test:8443\r\nConnection: close\r\n\r\n")
    if reads is None:
        reads = min(512, len(reply.split(b"\r\n")[0]) + 2)
    assert secure.recv.call_count == reads


def check_expired():
    endpoint = network.approved_targets(ALLOWLIST)[URL]
    error = ssl.SSLCertVerificationError("fixture address")
    error.verify_code = 10
    tls = Mock()
    tls.wrap_socket.side_effect = error
    with patch.object(network.socket, "socket"), patch.object(network.ssl, "SSLContext", return_value=tls):
        assert network.probe(endpoint, 30) == ("tls_expired", None, None)
    tls.wrap_socket.assert_called_once()


def settings(**overrides):
    return dict(url=URL, enabled=False, email=False, interval=60, warning_days=30) | overrides


def make_service(directory, check=None, mail=None, allowlist=ALLOWLIST, hub=None):
    context = SimpleNamespace(data=directory, hub=hub or SimpleNamespace(), optional=Mock(return_value=mail))
    return Service(context, allowlist=allowlist, check_endpoint=check or Mock())


def check_schedule(case, tmp_path):
    check = Mock(return_value=("healthy", 200, None))
    service = make_service(tmp_path, check)
    service.change("save", settings())
    service.tick()
    check.assert_not_called()
    with case.assertRaisesRegex(ValueError, "deployment-approved"):
        service.change("check", {"url": URL + "/extra"})
    service.change("check", {"url": URL})
    with service.update_guard(10) as reason:
        assert reason
    service.tick()
    check.assert_called_once_with(network.approved_targets(ALLOWLIST)[URL], 30)
    service.change("save", settings(enabled=True))
    with service.update_guard(10) as reason:
        assert not reason
        service.tick()
        assert check.call_count == 1
    service.tick()
    service.tick()
    assert check.call_count == 2
    restarted = make_service(tmp_path, check, allowlist="{}")
    restarted.tick()
    assert check.call_count == 2
    assert restarted.status()["monitors"][0]["approved"] is False
    assert len(restarted.status()["history"]) == 2
    restarted.change("remove", {"url": URL})
    assert restarted.status()["history"] == []


def check_mail(tmp_path, delivery, expected):
    check = Mock(side_effect=[("tls_expiring", 200, 42), ("tls_expiring", 200, 42), ("healthy", 200, 99)])
    send = Mock(return_value=delivery, side_effect=RuntimeError("fixture secret") if delivery == "raise" else None)
    service = make_service(tmp_path, check, mail=send if delivery else None)
    service.change("save", settings(enabled=True, email=True))
    for _ in range(3):
        service.change("check", {"url": URL})
        service.tick()
        service.mail_worker.join(2)
        assert not service.mail_worker.is_alive()
    assert [item["mail"] for item in service.status()["history"]] == [expected, None, expected]
    assert service.context.optional.call_count == 2
    if delivery:
        assert send.call_count == 2
        assert all(URL not in str(call) and ADDRESS not in str(call) for call in send.call_args_list)


def check_web(tmp_path):
    service = make_service(tmp_path, Mock(return_value=("healthy", 200, 42)))
    client = create_app(service).test_client()
    page = client.get("/")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "<header><h1>服务监控</h1></header>" in html
    assert '<main class="monitor-layout">' in html
    for label in ("监控目标", "检查间隔（分钟）", "TLS 证书到期预警（天）", "最近检查", "HTTP 状态码"):
        assert label in html
    for headers in ({}, {"X-Local-Token": "stale"}):
        expired = client.get("/api/status", headers=headers)
        assert expired.status_code == 403
        assert expired.json["code"] == "plugin_session_expired"
        assert expired.json["error"]
    with client.session_transaction() as session:
        headers = {"X-Local-Token": session["token"]}
    for credentials in ({}, headers):
        denied = client.post("/api/save", json=settings(), headers=credentials | {"Origin": "https://other.test"})
        assert denied.status_code == 403
        assert denied.json.get("code") != "plugin_session_expired"
    assert client.post("/api/save", json=settings(url=URL + "/extra"), headers=headers).status_code == 400
    assert client.post("/api/save", json=settings(), headers=headers).status_code == 200
    assert client.post("/api/check", json={"url": URL}, headers=headers).status_code == 202
    service.tick()
    data = client.get("/api/status", headers=headers).get_json()
    assert data["history"][0]["expires_at"] == 42
    assert ADDRESS not in json.dumps(data)


class ServiceMonitorTests(unittest.TestCase):
    def test_unsafe_allowlist_entries(self):
        for url, address in UNSAFE:
            with self.subTest(url=url, address=address):
                with self.assertRaisesRegex(ValueError, "^Invalid service monitor deployment allowlist$"):
                    network.approved_targets(json.dumps({url: address}))

    def test_empty_and_duplicate_allowlist(self):
        self.assertEqual(network.approved_targets("{}"), {})
        with self.assertRaises(ValueError):
            network.approved_targets(f'{{"{URL}":"{ADDRESS}","{URL}":"{ADDRESS}"}}')

    def test_pinned_ip_tls_hostname_and_status_line(self):
        for reply, expected in REPLIES:
            with self.subTest(expected=expected):
                check_probe(reply, expected)

    def test_interim_responses_use_final_status_and_one_read_limit(self):
        interim = b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 103 Early Hints\r\nLink: </fixture>\r\n\r\n"
        for final, expected in [(b"HTTP/1.1 204 No Content\r\n", ("tls_expiring", 204)),
                                (b"HTTP/1.1 503 Service Unavailable\r\n", ("http_error", 503))]:
            with self.subTest(final=final):
                check_probe(interim + final + b"Unused: header\r\n\r\n", expected, len(interim + final))
        check_probe(interim, ("invalid_response", None), len(interim) + 1)
        check_probe(interim + b"HTTP/1.1 103 Early Hints\r\nX-Fixture: " + b"x" * 512
                    + b"\r\n\r\nHTTP/1.1 200 OK\r\n", ("invalid_response", None), 512)

    def test_interim_responses_do_not_renew_deadline(self):
        url = "http://fixture.example.test/health"
        endpoint = network.approved_targets(json.dumps({url: ADDRESS}))[url]
        stream = MagicMock()
        stream.__enter__.return_value = stream
        reply = iter(b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 103 Early Hints\r\nLink: </fixture>\r\n\r\n"
                     b"HTTP/1.1 200 OK\r\n")
        elapsed = 0

        def receive(_):
            nonlocal elapsed
            elapsed += 0.125
            return bytes([next(reply)])

        stream.recv.side_effect = receive
        with (patch.object(network.socket, "socket", return_value=stream),
              patch.object(network.time, "monotonic", side_effect=lambda: elapsed)):
            self.assertEqual(network.probe(endpoint, 30), ("timeout", None, None))
        self.assertEqual(stream.recv.call_count, 40)
        self.assertEqual(stream.settimeout.call_args.args, (0.125,))

    def test_expired_certificate(self):
        check_expired()

    def test_schedule_manual_maintenance_and_removed_approval(self):
        with tempfile.TemporaryDirectory() as directory:
            check_schedule(self, directory)

    def test_transition_mail(self):
        for delivery, expected in [(None, "unavailable"), ("sent", "sent"), ("raise", "uncertain"),
                                   ("failed", "failed"), ("fixture detail", "uncertain")]:
            with self.subTest(delivery=delivery), tempfile.TemporaryDirectory() as directory:
                check_mail(directory, delivery, expected)

    def test_v1_rejection_is_failed_without_replay_or_provider_details(self):
        mail = load_plugin("mail-delivery", "test_monitor_mail_provider").notifications
        for error, expected in [(mail.MailRejected(code=550), "failed"),
                                (mail.MailRejected(code=451), "failed"),
                                (mail.MailRejected(auth=True), "failed"),
                                (mail.MailUncertain(accepted=1, total=2), "uncertain"),
                                (ValueError("fixture detail"), "uncertain")]:
            with self.subTest(error=type(error).__name__, expected=expected), tempfile.TemporaryDirectory() as directory:
                send = Mock(side_effect=error)
                service = make_service(directory, Mock(return_value=("timeout", None, None)), send)
                service.change("save", settings(enabled=True, email=True))
                service.tick()
                service.mail_worker.join(2)
                service.change("check", {"url": URL})
                service.tick()
                service.context.optional.assert_called_once_with("notification.mail.v1")
                send.assert_called_once()
                status = service.status()
                self.assertEqual([row["mail"] for row in status["history"]], [None, expected])
                self.assertNotIn(str(error), json.dumps(status, ensure_ascii=False))

    def test_rebinding_resets_schedule_and_transition_baseline(self):
        with tempfile.TemporaryDirectory() as directory:
            check = Mock(side_effect=[("http_error", 503, None), ("healthy", 200, None)])
            send = Mock(return_value="sent")
            original = make_service(directory, check, send)
            original.change("save", settings(enabled=True, email=True))
            original.tick()
            original.mail_worker.join(2)
            self.assertFalse(original.mail_worker.is_alive())
            send.assert_called_once()
            send.reset_mock()
            saved = original.status()["monitors"][0]
            same = make_service(directory, check, send)
            self.assertEqual(same.status()["monitors"][0], saved)
            same.tick()
            self.assertEqual(check.call_count, 1)
            replacement = "192.168.1.11"
            rebound = make_service(directory, check, send, json.dumps({URL: replacement}))
            monitor = rebound.status()["monitors"][0]
            self.assertIsNone(monitor["state"])
            self.assertIsNone(monitor["next_at"])
            self.assertEqual(len(rebound.status()["history"]), 1)
            rebound.tick()
            self.assertEqual(str(check.call_args.args[0].address), replacement)
            self.assertEqual(rebound.status()["monitors"][0]["state"], "healthy")
            self.assertIsNone(rebound.status()["history"][0]["mail"])
            send.assert_not_called()

    def test_legacy_database_starts_with_unknown_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            with closing(sqlite3.connect(Path(directory) / "state.sqlite3")) as db, db:
                db.execute("""CREATE TABLE targets (url TEXT PRIMARY KEY, config TEXT NOT NULL,
                              next_at INTEGER NOT NULL DEFAULT 0, state TEXT)""")
                config = settings(enabled=True)
                del config["url"]
                db.execute("INSERT INTO targets VALUES (?, ?, ?, ?)",
                           (URL, json.dumps(config), 4_000_000_000, "healthy"))
            check = Mock(return_value=("http_error", 503, None))
            service = make_service(directory, check)
            service.tick()
            check.assert_called_once()
            self.assertEqual(service.status()["monitors"][0]["state"], "http_error")

    def test_blocked_mail_allows_checks_and_stop_without_stale_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            entered, release = threading.Event(), threading.Event()

            def send_mail(*_):
                entered.set()
                release.wait(10)
                return "sent"

            send = Mock(side_effect=send_mail)
            check = Mock(side_effect=[("http_error", 503, None), ("healthy", 200, None),
                                      ("timeout", None, None)])
            hub = SimpleNamespace()
            service = make_service(directory, check, send, hub=hub)
            service.change("save", settings(enabled=True, email=True))
            service.change("check", {"url": URL})
            service.tick()
            try:
                self.assertTrue(entered.wait(2))
                with service.update_guard(10) as reason:
                    self.assertIn("notification", reason)
                service.change("check", {"url": URL})
                service.tick()
                self.assertEqual([row["mail"] for row in service.status()["history"]],
                                 ["skipped", "uncertain"])
                service.start()
                service.stop()
                self.assertTrue(service.mail_worker.is_alive())
                restarted = make_service(directory, check, send, hub=hub)
                restarted.change("check", {"url": URL})
                restarted.tick()
                self.assertEqual(restarted.status()["history"][0]["mail"], "skipped")
            finally:
                release.set()
                service.stop()
                if service.mail_worker:
                    service.mail_worker.join(2)
            send.assert_called_once()
            self.assertEqual([row["mail"] for row in restarted.status()["history"]],
                             ["skipped", "skipped", "uncertain"])
            with restarted.update_guard(10) as reason:
                self.assertFalse(reason)

    def test_quiesce_during_provider_lookup_prevents_send(self):
        with tempfile.TemporaryDirectory() as directory:
            entered, release = threading.Event(), threading.Event()
            send = Mock(return_value="sent")

            def lookup(_):
                entered.set()
                release.wait(10)
                return send

            service = make_service(directory, Mock(return_value=("timeout", None, None)))
            service.context.optional.side_effect = lookup
            service.change("save", settings(enabled=True, email=True))
            service.start()
            try:
                self.assertTrue(entered.wait(2))
                service.stop()
            finally:
                release.set()
                service.stop()
                if service.mail_worker:
                    service.mail_worker.join(2)
            send.assert_not_called()
            self.assertEqual(service.status()["history"][0]["mail"], "uncertain")

    def test_lookup_requires_current_state_and_uninterrupted_transition(self):
        for rechecks, expected in [(("healthy",), ["skipped", "skipped"]),
                                   (("healthy", "timeout"), ["skipped", "skipped", "skipped"]),
                                   (("timeout",), [None, "sent"]),
                                   ((), ["skipped"])]:
            with self.subTest(rechecks=rechecks), tempfile.TemporaryDirectory() as directory:
                entered, resume = threading.Event(), threading.Event()
                send = Mock(return_value="sent")

                def lookup(_):
                    entered.set()
                    resume.wait(5)
                    return send

                check = Mock(side_effect=[(state, None, None) for state in ("timeout", *rechecks)])
                service = make_service(directory, check)
                service.context.optional.side_effect = lookup
                service.change("save", settings(enabled=True, email=True))
                service.tick()
                try:
                    self.assertTrue(entered.wait(2))
                    for _ in rechecks:
                        service.change("check", {"url": URL})
                        service.tick()
                    if not rechecks:
                        # A changed target alone must invalidate the original history row.
                        with service.db.connection() as db:
                            db.execute("UPDATE targets SET state='healthy' WHERE url=?", (URL,))
                finally:
                    resume.set()
                    service.mail_worker.join(2)
                self.assertFalse(service.mail_worker.is_alive())
                self.assertEqual(send.call_count, int("sent" in expected))
                self.assertEqual([row["mail"] for row in service.status()["history"]], expected)
                service.context.optional.assert_called_once()

    def test_quiesce_signals_before_waiting_for_operation(self):
        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(1) as pool:
            service = make_service(directory)
            with service.operation:
                stopped = pool.submit(service.quiesce)
                self.assertTrue(service.stopping.wait(1))
                self.assertTrue(service.wake.wait(1))
            stopped.result(timeout=1)

    def test_operation_does_not_wait_for_default_sqlite_timeout(self):
        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(1) as pool:
            service = make_service(directory)
            with service.db.connection() as db:
                db.execute("BEGIN EXCLUSIVE")
                for operation in (service.tick, lambda: service.change("save", settings())):
                    with self.assertRaises((sqlite3.OperationalError, ModuleError)):
                        pool.submit(operation).result(timeout=1)
                    self.assertFalse(service.operation.locked())

    def test_stop_after_eligibility_read_prevents_send(self):
        with tempfile.TemporaryDirectory() as directory:
            send = Mock(return_value="sent")
            service = make_service(directory, Mock(return_value=("timeout", None, None)), send)
            service.change("save", settings(enabled=True, email=True))
            connection = service.db.connection

            @contextmanager
            def stop_after_read():
                with connection() as db:
                    yield db
                if threading.current_thread() is service.mail_worker:
                    service.stopping.set()

            with patch.object(service.db, "connection", stop_after_read):
                service.tick()
                service.mail_worker.join(2)
            self.assertTrue(service.stopping.is_set())
            send.assert_not_called()
            self.assertEqual(service.status()["history"][0]["mail"], "uncertain")

    def test_disable_during_provider_lookup_prevents_send(self):
        for action in ("disable", "mute", "recreate", "rebind", "save"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as directory:
                entered, resume = threading.Event(), threading.Event()
                send = Mock(return_value="sent")

                def lookup(_):
                    entered.set()
                    resume.wait(5)
                    return send

                service = make_service(directory, Mock(return_value=("timeout", None, None)))
                service.context.optional.side_effect = lookup
                service.change("save", settings(enabled=True, email=True))
                service.tick()
                try:
                    self.assertTrue(entered.wait(2))
                    if action == "recreate":
                        service.change("remove", {"url": URL})
                    if action == "rebind":
                        make_service(directory, allowlist=json.dumps({URL: "192.168.1.11"}))
                    else:
                        service.change("save", settings(enabled=action != "disable", email=action != "mute"))
                finally:
                    resume.set()
                    service.mail_worker.join(2)
                send.assert_not_called()

    def test_disabled_manual_probe_cannot_send(self):
        with tempfile.TemporaryDirectory() as directory:
            send = Mock(return_value="sent")
            service = make_service(directory, Mock(return_value=("timeout", None, None)), send)
            service.change("save", settings(email=True))
            service.change("check", {"url": URL})
            service.tick()
            if service.mail_worker:
                service.mail_worker.join(2)
            send.assert_not_called()
            self.assertEqual(service.status()["history"][0]["state"], "timeout")

    def test_mail_writeback_retries_only_sqlite_contention_without_resending(self):
        for result in ("sent", "disabled"):
            for persistent in (False, True):
                with self.subTest(result=result, persistent=persistent), tempfile.TemporaryDirectory() as directory:
                    ready = threading.Event()
                    waits = []

                    def deliver(*_):
                        ready.wait(2)
                        blocker.execute("BEGIN IMMEDIATE")
                        return result

                    def backoff(delay):
                        waits.append((delay, service.operation.locked()))
                        if not persistent:
                            blocker.rollback()
                        return False

                    send = Mock(side_effect=deliver)
                    service = make_service(directory, Mock(return_value=("timeout", None, None)), send)
                    service.change("save", settings(enabled=True, email=True))
                    with closing(sqlite3.connect(service.db.path, check_same_thread=False)) as blocker, \
                            patch.object(service.stopping, "wait", side_effect=backoff), \
                            patch.object(service, "record_mail", wraps=service.record_mail) as write, \
                            patch("test_service_monitor_plugin.service.logging.warning") as warning:
                        service.tick()
                        ready.set()
                        service.mail_worker.join(2)
                        self.assertFalse(service.mail_worker.is_alive())
                    send.assert_called_once()
                    self.assertFalse(service.mail_slot.locked())
                    self.assertIsNone(service.context.hub._service_monitor_job)
                    self.assertEqual(write.call_count, 4 if persistent else 2)
                    self.assertEqual(waits, [(delay, False) for delay in ((.05, .1, .2) if persistent else (.05,))])
                    self.assertEqual(service.status()["history"][0]["mail"], "uncertain" if persistent else result)
                    if persistent:
                        warning.assert_called_once_with(
                            "Service monitor mail result could not be recorded; delivery remains uncertain")
                    else:
                        warning.assert_not_called()

    def test_mail_writeback_does_not_retry_non_lock_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            send = Mock(return_value="sent")
            service = make_service(directory, Mock(return_value=("timeout", None, None)), send)
            service.change("save", settings(enabled=True, email=True))
            with patch.object(service, "record_mail", side_effect=sqlite3.OperationalError("private")) as write, \
                    self.assertLogs(level="WARNING") as logs:
                service.tick()
                service.mail_worker.join(2)
            self.assertFalse(service.mail_worker.is_alive())
            write.assert_called_once()
            send.assert_called_once()
            self.assertNotIn("private", str(logs.output))
            self.assertEqual(service.status()["history"][0]["mail"], "uncertain")

    def test_smtp_completion_cannot_overwrite_recreated_target_with_reused_history_id(self):
        with tempfile.TemporaryDirectory() as directory:
            entered, resume = threading.Event(), threading.Event()

            def send(*_):
                entered.set()
                resume.wait(5)
                return "sent"

            service = make_service(directory, Mock(return_value=("timeout", None, None)), send)
            service.change("save", settings(enabled=True, email=True))
            service.tick()
            try:
                self.assertTrue(entered.wait(2))
                service.change("remove", {"url": URL})
                service.change("save", settings(enabled=True, email=True))
                service.tick()
                with service.db.connection() as db:
                    self.assertEqual(db.execute("SELECT id,mail FROM history").fetchall(), [(1, "skipped")])
                    db.execute("UPDATE history SET mail='uncertain'")
            finally:
                resume.set()
                service.mail_worker.join(2)
            self.assertEqual(service.status()["history"][0]["mail"], "uncertain")

    def test_probe_and_smtp_release_locks_and_discard_stale_results(self):
        with tempfile.TemporaryDirectory() as directory:
            checks = []

            def observe(*_):
                checks.append((service.operation.locked(), service.mail_slot.locked()))
                with closing(sqlite3.connect(service.db.path, timeout=0)) as db:
                    db.execute("BEGIN IMMEDIATE")
                return "sent"

            def probe(*args):
                observe()
                if len(checks) == 1:
                    service.change("save", settings(enabled=True, email=True))
                return "timeout", None, None

            service = make_service(directory, probe, observe)
            service.change("save", settings(enabled=True, email=True))
            service.tick()
            self.assertEqual(service.status()["history"], [])
            service.tick()
            service.mail_worker.join(2)
            self.assertEqual(checks, [(False, False)] * 3)
            self.assertEqual(service.status()["history"][0]["mail"], "sent")

    def test_web_factory_requires_local_token_and_checks_fixture(self):
        with tempfile.TemporaryDirectory() as directory:
            check_web(directory)

    def test_next_wait_seconds_bounds_multi_target_and_filters_unapproved(self):
        url_b = "https://nas-b.example.test:8443/health"
        url_c = "https://nas-c.example.test:8443/health"
        now = 10_000
        with tempfile.TemporaryDirectory() as directory:
            seed = make_service(
                directory,
                allowlist=json.dumps({URL: ADDRESS, url_b: "192.168.1.11", url_c: "192.168.1.12"}),
            )
            self.assertEqual(seed.next_wait_seconds(now=now), MAX_IDLE_WAIT)
            seed.change("save", settings(url=URL, enabled=False))
            seed.change("save", settings(url=url_c, enabled=True))
            self.assertEqual(seed.next_wait_seconds(now=now), 0)

            service = make_service(
                directory,
                allowlist=json.dumps({URL: ADDRESS, url_b: "192.168.1.11"}),
            )
            # url_c is no longer approved and URL is disabled -> MAX_IDLE_WAIT
            self.assertEqual(service.next_wait_seconds(now=now), MAX_IDLE_WAIT)

            service.change("save", settings(url=URL, enabled=True))
            service.change("save", settings(url=url_b, enabled=True))
            with service.db.connection() as db:
                db.execute("UPDATE targets SET next_at=? WHERE url=?", (now + 600, URL))
                db.execute("UPDATE targets SET next_at=? WHERE url=?", (now + 90, url_b))
            self.assertEqual(service.next_wait_seconds(now=now), 90)

            # Binding mismatch on url_b must be ignored, falling back to clamped URL (600 -> MAX_IDLE_WAIT)
            with service.db.connection() as db:
                db.execute("UPDATE targets SET binding='stale' WHERE url=?", (url_b,))
            self.assertEqual(service.next_wait_seconds(now=now), MAX_IDLE_WAIT)

            # Pending manual check returns 0; maintenance overrides to MAX_IDLE_WAIT; stopping overrides to 0
            service.change("check", {"url": URL})
            self.assertEqual(service.next_wait_seconds(now=now), 0)
            service.maintenance.set()
            self.assertEqual(service.next_wait_seconds(now=now), MAX_IDLE_WAIT)
            service.stopping.set()
            self.assertEqual(service.next_wait_seconds(now=now), 0)

    def test_schedule_sleeps_by_clamped_deadline_without_extra_db_queries(self):
        now = 20_000
        for delta, expected in [(600, MAX_IDLE_WAIT), (120, 120)]:
            with self.subTest(delta=delta), tempfile.TemporaryDirectory() as directory:
                check = Mock(return_value=("healthy", 200, None))
                service = make_service(directory, check)
                service.change("save", settings(enabled=True))
                with service.db.connection() as db:
                    db.execute("UPDATE targets SET next_at=? WHERE url=?", (now + delta, URL))
                waits = []

                def fake_wait(timeout=None):
                    waits.append(timeout)
                    service.stopping.set()
                    return True

                with patch("test_service_monitor_plugin.service.time.time", return_value=now), \
                        patch.object(service, "operation_db", wraps=service.operation_db) as op_db, \
                        patch.object(service.wake, "wait", side_effect=fake_wait):
                    service.schedule()
                self.assertEqual(waits, [expected])
                self.assertEqual(op_db.call_count, 1)
                check.assert_not_called()

    def test_manual_check_does_not_delay_other_due_target(self):
        url_b = "https://nas-b.example.test:8443/health"
        now = 30_000
        checked = []

        def fake_probe(endpoint, _warning_days):
            checked.append(endpoint.host)
            return ("healthy", 200, None)

        with tempfile.TemporaryDirectory() as directory:
            service = make_service(
                directory,
                check=fake_probe,
                allowlist=json.dumps({URL: ADDRESS, url_b: "192.168.1.11"}),
            )
            service.change("save", settings(url=URL, enabled=True, interval=60))
            service.change("save", settings(url=url_b, enabled=True, interval=60))
            with service.db.connection() as db:
                db.execute("UPDATE targets SET next_at=? WHERE url=?", (now + 600, URL))
                db.execute("UPDATE targets SET next_at=? WHERE url=?", (now - 10, url_b))
            service.change("check", {"url": URL})
            waits = []

            def fake_wait(timeout=None):
                waits.append(timeout)
                service.stopping.set()
                return True

            with patch("test_service_monitor_plugin.service.time.time", return_value=now), \
                    patch.object(service.wake, "wait", side_effect=fake_wait):
                service.schedule()
            self.assertEqual(checked, ["nas.example.test", "nas-b.example.test"])
            self.assertEqual(waits, [MAX_IDLE_WAIT])

    def test_schedule_wakes_immediately_and_preserves_concurrent_wake(self):
        with tempfile.TemporaryDirectory() as directory:
            probed = []
            service = make_service(
                directory,
                check=lambda ep, _days: (probed.append(ep.host) or ("healthy", 200, None)),
            )
            wait_cond = threading.Condition()
            waits = []
            real_wait = service.wake.wait

            def tracked_wait(timeout=None):
                with wait_cond:
                    waits.append(timeout)
                    wait_cond.notify_all()
                return real_wait(timeout)

            def wait_for_sleep(count):
                with wait_cond:
                    self.assertTrue(wait_cond.wait_for(lambda: len(waits) >= count, timeout=2))

            with patch.object(service.wake, "wait", side_effect=tracked_wait):
                service.start()
                try:
                    # Wait until idle worker enters MAX_IDLE_WAIT sleep
                    wait_for_sleep(1)
                    self.assertEqual(waits[-1], MAX_IDLE_WAIT)
                    # 1. save wakes an idle worker immediately
                    service.change("save", settings(enabled=True, interval=60))
                    wait_for_sleep(2)
                    self.assertEqual(len(probed), 1)
                    self.assertEqual(waits[-1], MAX_IDLE_WAIT)
                    # 2. manual check wakes immediately even when next_at is 60m away
                    service.change("check", {"url": URL})
                    wait_for_sleep(3)
                    self.assertEqual(len(probed), 2)
                    # 3. remove wakes worker and clears target
                    service.change("remove", {"url": URL})
                    wait_for_sleep(4)
                    self.assertEqual(service.status()["monitors"], [])
                    # 4. update_guard holds due target until release, then wakes immediately
                    with service.update_guard(5) as reason:
                        self.assertEqual(reason, "")
                        with service.db.connection() as db:
                            cfg = {k: v for k, v in settings(enabled=True, interval=60).items() if k != "url"}
                            db.execute(
                                "INSERT INTO targets(url, config, next_at, binding, revision) VALUES (?, ?, 0, ?, 'r1')",
                                (URL, json.dumps(cfg), service.bindings[URL]),
                            )
                        service.wake.set()
                        wait_for_sleep(5)
                        self.assertEqual(len(probed), 2)
                    wait_for_sleep(6)
                    self.assertEqual(len(probed), 3)
                finally:
                    service.stop()
            self.assertFalse(service.worker.is_alive())

        # Concurrent wake.set() arriving during tick() must not be swallowed by wake.clear()
        with tempfile.TemporaryDirectory() as directory:
            service = make_service(directory, check=Mock(return_value=("healthy", 200, None)))
            service.change("save", settings(enabled=True, interval=60))
            with service.db.connection() as db:
                db.execute("UPDATE targets SET next_at=? WHERE url=?", (4_000_000_000, URL))
            ticks = 0
            second_tick = threading.Event()
            real_tick = service.tick

            def tick_with_concurrent_wake():
                nonlocal ticks
                real_tick()
                ticks += 1
                if ticks == 1:
                    service.wake.set()
                else:
                    second_tick.set()
                    service.stopping.set()

            with patch.object(service, "tick", side_effect=tick_with_concurrent_wake):
                service.start()
                try:
                    self.assertTrue(second_tick.wait(2))
                finally:
                    service.stop()
            self.assertEqual(ticks, 2)

    def test_schedule_backs_off_on_tick_exception(self):
        with tempfile.TemporaryDirectory() as directory:
            service = make_service(directory)
            waits = []

            def fake_wait(timeout=None):
                waits.append(timeout)
                service.stopping.set()
                return True

            with patch.object(service, "tick", side_effect=RuntimeError("boom")), \
                    patch.object(service.wake, "wait", side_effect=fake_wait):
                service.schedule()
            self.assertEqual(waits, [ERROR_WAIT])
            self.assertEqual(service.error, "Background check failed")
