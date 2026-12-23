import re
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urljoin
from waitress.proxy_headers import proxy_headers_middleware

from app import (create_app, prepare_proxy_application, same_origin_write,
                 waitress_proxy_settings)
from lan_access import (ATTEMPT_WINDOW, BROWSER_SECONDS, REMEMBER_SECONDS, SETUP_PORT,
                        allowed_domains, is_loopback, set_password)
from test_runtime import release


PLUGIN = """
from flask import Flask
from module_runtime import Addon

def create(context):
    app = Flask(__name__)

    @app.get('/')
    def page():
        return 'fixture'

    @app.get('/policy')
    def policy():
        return 'fixture', 200, {'Content-Security-Policy': "object-src 'none'"}

    @app.post('/echo')
    def echo():
        return {'ok': True}

    return Addon(wsgi=app)
"""


class AccessAudit(unittest.TestCase):
    PROXY_LAN_HOST = "192.168.5.7"
    LAN_BASE = f"http://{PROXY_LAN_HOST}:8081"

    def test_proxy_trust_is_explicit_and_keeps_host_and_scheme_outside_forwarded_headers(self):
        args = {"lan_host": "192.0.2.1", "allow_setup": False, "local_maintenance": False}
        self.assertEqual(waitress_proxy_settings("", **args), {})
        settings = waitress_proxy_settings("192.0.2.2", **args)
        self.assertEqual(settings["trusted_proxy"], "192.0.2.2")
        self.assertEqual(settings["trusted_proxy_count"], 1)
        self.assertEqual(settings["trusted_proxy_headers"], {"x-forwarded-for"})
        for invalid in ("*", "192.0.2.0/24", "0.0.0.0", "224.0.0.1"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                waitress_proxy_settings(invalid, **args)
        with self.assertRaises(ValueError):
            waitress_proxy_settings("127.0.0.1", **{**args, "allow_setup": True})

    def make_app(self, root, **kwargs):
        app = create_app(root / "data", root, bootstrap=False, background=False, **kwargs)
        self.addCleanup(app.extensions["taskdock"].close)
        return app

    def login(self, client, *, remember=False, base="http://localhost", **request):
        form = client.get("/access/login", base_url=base, **request)
        self.assertEqual(form.status_code, 200)
        csrf = re.search(rb'name="csrf" value="([^"]+)"', form.data)[1].decode()
        fields = {"csrf": csrf, "password": "fixture-only-passphrase"}
        if remember:
            fields["remember"] = "1"
        reply = client.post("/access/login", data=fields, base_url=base, **request)
        self.assertEqual(reply.status_code, 302)
        return reply.headers["Set-Cookie"]

    def test_opt_in_persists_across_recreation_and_expiration_is_absolute(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        app = self.make_app(root, lan_host="192.0.2.1")
        password_file = root / "data" / "lan-password.hash"
        if not password_file.exists():
            set_password(password_file, "fixture-only-passphrase")
        now = 1800000000
        for remember in (False, True):
            with self.subTest(remember=remember):
                client = app.test_client()
                with patch("lan_access.time.time", return_value=now):
                    cookie_header = self.login(client, remember=remember)
                self.assertEqual("Expires=" in cookie_header, remember)
                self.assertNotIn("Secure", cookie_header)
                self.assertIn("HttpOnly", cookie_header)
                self.assertIn("SameSite=Strict", cookie_header)
                cookie = client.get_cookie("taskdock_session").value
                ttl = REMEMBER_SECONDS if remember else BROWSER_SECONDS
                with patch("lan_access.time.time", return_value=now + ttl - 1):
                    self.assertEqual(client.get("/plugins").status_code, 200)
                    # Reading a page does not extend the original deadline.
                    self.assertEqual(client.get("/plugins").headers.getlist("Set-Cookie"), [])
                with patch("lan_access.time.time", return_value=now + ttl):
                    self.assertEqual(client.get("/api/settings").status_code, 401)
                restart = self.make_app(root, lan_host="192.0.2.1").test_client()
                restart.set_cookie("taskdock_session", cookie)
                with patch("lan_access.time.time", return_value=now + 60):
                    self.assertEqual(restart.get("/plugins").status_code, 200 if remember else 302)

    def test_secure_mode_parallel_sessions_revocation_and_logout(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        app = self.make_app(root, lan_host="192.0.2.1", secure_cookie=True)
        password_file = root / "data" / "lan-password.hash"
        if not password_file.exists():
            set_password(password_file, "fixture-only-passphrase")
        base = "https://localhost"
        caller, other = app.test_client(), app.test_client()
        self.assertIn("; Secure;", self.login(caller, base=base, remember=True))
        self.login(other, base=base, remember=True)
        old_cookie = caller.get_cookie("taskdock_session").value
        page = caller.get("/plugins", base_url=base)
        api_token = re.search(rb'name="taskdock-token" content="([^"]+)"', page.data)[1].decode()
        headers = {"X-TaskDock-Token": api_token, "Origin": base}
        self.assertEqual(caller.post("/api/access/revoke", base_url=base).status_code, 403)
        self.assertEqual(caller.post("/api/access/revoke", headers={**headers, "Origin": "https://other.test"},
                                     base_url=base).status_code, 403)
        self.assertEqual(caller.post("/api/access/revoke", headers=headers, base_url=base).status_code, 200)
        self.assertEqual(caller.get("/api/settings", headers=headers, base_url=base).status_code, 200)
        self.assertEqual(other.get("/api/settings", base_url=base).status_code, 401)
        replay = app.test_client()
        replay.set_cookie("taskdock_session", old_cookie)
        self.assertEqual(replay.get("/api/settings", base_url=base).status_code, 401)
        current_cookie = caller.get_cookie("taskdock_session").value
        csrf = re.search(rb'name="csrf"\s+value="([^"]+)"', page.data)[1].decode()
        self.assertEqual(caller.post("/access/logout", data={"csrf": csrf}, base_url=base).status_code, 302)
        replay.set_cookie("taskdock_session", current_cookie)
        self.assertEqual(replay.get("/api/settings", base_url=base).status_code, 401)

    def test_unconfigured_deployment_and_explicit_local_maintenance(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        app = self.make_app(root)
        client = app.test_client()
        with self.assertLogs(app.logger, level="WARNING") as diagnostics:
            for peer in ("127.0.0.1", "172.20.0.5", "192.0.2.9"):
                environ = {"REMOTE_ADDR": peer}
                page = client.get("/plugins", environ_overrides=environ)
                self.assertEqual(page.status_code, 503)
                self.assertIn(b"TASKDOCK_LAN_HOST", page.data)
                self.assertEqual(client.get("/api/modules", environ_overrides=environ).json["code"],
                                 "lan_host_required")
            self.assertEqual(client.get("/health").status_code, 200)
        self.assertEqual(len(diagnostics.output), 1)
        self.assertNotIn("172.20.0.5", diagnostics.output[0])
        local = self.make_app(root / "other", local_maintenance=True).test_client()
        self.assertEqual(local.get("/plugins").status_code, 200)
        self.assertEqual(local.get("/plugins", environ_overrides={"REMOTE_ADDR": "172.20.0.5"}).status_code, 503)
        self.assertEqual(local.get("/plugins", headers={"Forwarded": "for=192.0.2.9"}).status_code, 503)

    def test_browser_setup_is_disabled_by_default_even_on_loopback(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        app = self.make_app(root, lan_host="192.0.2.1")
        client = app.test_client()
        address = f"http://127.0.0.1:{SETUP_PORT}"
        self.assertEqual(client.get("/access/setup", base_url=address).status_code, 404)
        self.assertEqual(client.get("/access/login", base_url=address).status_code, 503)

    def test_explicit_setup_works_over_the_loopback_listener(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        app = self.make_app(root, lan_host="192.0.2.1", allow_setup=True)
        client = app.test_client()
        for host in ("localhost", "127.0.0.1"):
            with self.subTest(host=host):
                url = f"http://{host}:{SETUP_PORT}"
                environ = {"REMOTE_ADDR": "127.0.0.1", "SERVER_PORT": str(SETUP_PORT)}
                self.assertEqual(client.get("/access/setup", base_url=url,
                                            environ_overrides=environ).status_code, 200)
        self.assertTrue(is_loopback("::1"))
        self.assertTrue(is_loopback("::ffff:127.0.0.1"))
        self.assertFalse(is_loopback("192.0.2.1"))
        self.assertFalse(is_loopback(None))

    def test_framework_and_mounted_plugin_have_distinct_frame_boundaries(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release(root, "fixture", "1.0.0", PLUGIN)
        app = self.make_app(root, local_maintenance=True)
        hub = app.extensions["taskdock"]
        hub.install("local", "fixture", "1.0.0")
        hub.change("fixture", "start")
        client = app.test_client()
        with client.get("/plugins") as shell:
            self.assertIn("frame-ancestors 'none'", shell.headers["Content-Security-Policy"])
            self.assertEqual(shell.headers["X-Frame-Options"], "DENY")
        with client.get("/m/fixture/") as default:
            self.assertEqual(default.headers["Content-Security-Policy"], "frame-ancestors 'self'")
            self.assertEqual(default.headers["X-Frame-Options"], "SAMEORIGIN")
        with client.get("/m/fixture/policy") as specific:
            self.assertEqual(specific.headers.getlist("Content-Security-Policy"),
                             ["object-src 'none'", "frame-ancestors 'self'"])
        origin = "http://localhost"
        with client.post("/m/fixture/echo", headers={"Origin": origin, "Sec-Fetch-Site": "same-origin"}) as reply:
            self.assertEqual(reply.json, {"ok": True})

    def test_same_origin_browser_metadata_and_headless_client_compatibility(self):
        target = "http://localhost:8081"
        self.assertTrue(same_origin_write({"Sec-Fetch-Site": "same-origin", "Origin": "null"}, target))
        self.assertTrue(same_origin_write({"Origin": target}, target))
        self.assertTrue(same_origin_write({"Referer": target + "/plugins"}, target))
        self.assertTrue(same_origin_write({}, target))
        self.assertFalse(same_origin_write({"Sec-Fetch-Site": "same-site"}, target))
        self.assertFalse(same_origin_write({"Sec-Fetch-Site": "cross-site"}, target))
        self.assertFalse(same_origin_write({"Origin": "null"}, target))
        self.assertFalse(same_origin_write({"Origin": "http://localhost:8080"}, target))
        self.assertFalse(same_origin_write({"Referer": "http://localhost:8080/"}, target))

    def test_allowed_domains(self):
        self.assertEqual(allowed_domains(""), [])
        self.assertEqual(allowed_domains("   "), [])
        self.assertEqual(allowed_domains("TaskDock.Example.COM"),
                         ["taskdock.example.com"])
        self.assertEqual(
            allowed_domains(" A.example.com, b.EXAMPLE.com ,a.example.com "),
            ["a.example.com", "b.example.com"])

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for bad in ("*", "*.example.com", ".example.com", "a..com",
                    "a.com.", "a.com,", ",a.com", "a.com,,b.com",
                    "https://a.com", "a.com:443", "a.com/path",
                    "a_b.com", "-a.com", "a-.com", "a b.com",
                    "127.0.0.1", "[::1]", "localhost", "a.com\r\n",
                    "a" * 64 + ".com", ("a" * 63 + ".") * 4 + "com"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.make_app(root, lan_host="192.0.2.1", allowed_hosts=bad)

        for combo in (
            dict(lan_host="", allowed_hosts="taskdock.example.com"),
            dict(lan_host="192.0.2.1", allowed_hosts="taskdock.example.com", secure_cookie=True),
            dict(lan_host="192.0.2.1", allowed_hosts="taskdock.example.com", allow_setup=True),
            dict(lan_host="", allowed_hosts="taskdock.example.com", local_maintenance=True),
        ):
            with self.subTest(combo=combo), self.assertRaises(ValueError):
                self.make_app(root, **combo)

    def test_public_https_and_direct_lan(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        domain = "taskdock.example.com"
        public = "https://" + domain
        lan = "http://192.168.5.7:8081"
        app = self.make_app(root, lan_host="192.168.5.7", allowed_hosts=domain)
        password_file = root / "data" / "lan-password.hash"
        if not password_file.exists():
            set_password(password_file, "fixture-only-passphrase")

        args = dict(lan_host="192.168.5.7", allow_setup=False,
                    local_maintenance=False, public=True)
        with self.assertRaises(ValueError):
            waitress_proxy_settings("", **args)
        settings = waitress_proxy_settings("127.0.0.1", **args)
        self.assertEqual(settings["trusted_proxy_headers"], {
            "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto"})
        clear = settings.pop("clear_untrusted_proxy_headers")
        app.wsgi_app = proxy_headers_middleware(
            app.wsgi_app, clear_untrusted=clear, **settings)

        forwarded = {"X-Forwarded-Proto": "https",
                     "X-Forwarded-Host": domain,
                     "X-Forwarded-For": "198.51.100.3"}

        for secure in (True, False):
            with self.subTest(secure=secure):
                client = app.test_client()
                origin = public if secure else lan
                base = "http://" + domain if secure else lan
                peer = "127.0.0.1" if secure else "192.168.5.10"
                headers = dict(forwarded) if secure else {}
                headers["Origin"] = origin
                kw = dict(base_url=base, headers=headers,
                          environ_overrides={"REMOTE_ADDR": peer})

                form = client.get("/access/login", **kw)
                self.assertEqual(form.status_code, 200)
                self.assertEqual("Secure" in form.headers["Set-Cookie"], secure)
                csrf = re.search(rb'name="csrf" value="([^"]+)"', form.data)[1].decode()
                reply = client.post("/access/login", **kw, data={
                    "csrf": csrf, "password": "fixture-only-passphrase",
                    "remember": "1"})
                self.assertEqual(reply.status_code, 302)
                self.assertIn(urljoin(origin, reply.location),
                              (origin + "/", origin + "/plugins"))
                cookie = reply.headers["Set-Cookie"]
                self.assertEqual("; Secure" in cookie, secure)
                self.assertIn("Expires=", cookie)
                self.assertIn("HttpOnly", cookie)
                self.assertIn("SameSite=Strict", cookie)
                self.assertNotIn("Domain=", cookie)

                page = client.get("/plugins", **kw)
                self.assertEqual(page.status_code, 200)
                token = re.search(
                    rb'name="taskdock-token" content="([^"]+)"', page.data)[1].decode()
                headers["X-TaskDock-Token"] = token
                headers["Origin"] = lan if secure else public
                self.assertEqual(client.post("/api/access/revoke", **kw).status_code, 403)
                headers["Origin"] = origin
                self.assertEqual(client.post("/api/access/revoke", **kw).status_code, 200)

        self.assertEqual(app.permanent_session_lifetime.total_seconds(), 30 * 86400)

        client = app.test_client()
        trusted = {"REMOTE_ADDR": "127.0.0.1"}
        untrusted = {"REMOTE_ADDR": "192.168.5.10"}
        backend = "http://127.0.0.1:8081"

        for base, headers, peer in (
            ("http://evil.example.com", {}, untrusted),
            ("http://" + domain, {}, untrusted),
            ("http://" + domain, forwarded, untrusted),
            (backend, {**forwarded, "X-Forwarded-Host": "evil.example.com"}, trusted),
            (backend, {**forwarded, "X-Forwarded-Proto": "http"}, trusted),
            (backend, {**forwarded, "X-Forwarded-Host": domain + ":8081"}, trusted),
        ):
            with self.subTest(base=base, peer=peer):
                response = client.get("/access/login", base_url=base,
                                      headers=headers, environ_overrides=peer)
                self.assertEqual(response.status_code, 400)

        direct = client.get("/access/login", base_url=lan,
                            headers=forwarded, environ_overrides=untrusted)
        self.assertEqual(direct.status_code, 200)
        self.assertNotIn("; Secure", direct.headers["Set-Cookie"])

        redirect = client.get("/m/fixture", base_url=backend,
                              headers=forwarded, environ_overrides=trusted)
        self.assertEqual(redirect.status_code, 308)
        self.assertEqual(redirect.location, public + "/m/fixture/")

    def make_proxy_app(self, root, *, proxy="127.0.0.1", domain="taskdock.example.com",
                       scheme="https", capture=None):
        lan_host = self.PROXY_LAN_HOST
        app = self.make_app(root, lan_host=lan_host, allowed_hosts=domain)
        password_file = root / "data" / "lan-password.hash"
        if not password_file.exists():
            set_password(password_file, "fixture-only-passphrase")
        domains = allowed_domains(domain)
        settings = waitress_proxy_settings(
            proxy, lan_host=lan_host, allow_setup=False,
            local_maintenance=False, public=bool(domains), scheme=scheme)
        inner = app.wsgi_app
        if capture is not None:
            def inspect_wsgi(environ, start_response):
                capture.clear()
                capture.update(environ)
                return inner(environ, start_response)
            target = inspect_wsgi
        else:
            target = inner
        wrapped, _ = prepare_proxy_application(target, settings, domains, scheme)
        app.wsgi_app = wrapped
        return app

    def only_access_session(self, app):
        with closing(app.extensions["taskdock"].db()) as db:
            rows = db.execute("SELECT id, generation, expires_at, boot FROM access_sessions").fetchall()
        self.assertEqual(len(rows), 1)
        return rows[0]

    def rotated_lan_session(self, root, remember, clock):
        app = self.make_proxy_app(root)
        client = app.test_client()
        peer = {"REMOTE_ADDR": "192.168.5.10"}
        request = dict(base_url=self.LAN_BASE, environ_overrides=peer)
        started = 1800000000
        clock.time.return_value = started
        clock.monotonic.return_value = 1000
        self.login(client, base=self.LAN_BASE, remember=remember, environ_overrides=peer)
        initial, generation, deadline, boot = self.only_access_session(app)
        self.assertTrue(initial)
        self.assertTrue(generation)
        self.assertEqual(deadline, started + (REMEMBER_SECONDS if remember else BROWSER_SECONDS))
        if remember:
            self.assertIsNone(boot)
        else:
            self.assertTrue(boot)

        page = client.get("/plugins", **request)
        self.assertEqual(page.status_code, 200)
        token = re.search(rb'name="taskdock-token" content="([^"]+)"', page.data)[1].decode()
        headers = {"Origin": self.LAN_BASE, "X-TaskDock-Token": token}
        replacement = "replacement-test-passphrase"
        change = dict(current_password="fixture-only-passphrase",
                      new_password=replacement, confirm_password=replacement)
        ids = {initial}
        for elapsed, action, payload in ((60, "revoke", None), (120, "password", change)):
            clock.time.return_value = started + elapsed
            other = app.test_client()
            self.login(other, base=self.LAN_BASE, remember=not remember, environ_overrides=peer)
            old = client.get_cookie("taskdock_session", domain=self.PROXY_LAN_HOST).value
            reply = client.post("/api/access/" + action, headers=headers, json=payload, **request)
            self.assertEqual(reply.status_code, 200)
            current, updated, expires_at, binding = self.only_access_session(app)
            self.assertTrue(current)
            self.assertNotIn(current, ids)
            ids.add(current)
            self.assertTrue(updated)
            if action == "revoke":
                self.assertEqual(updated, generation)
            else:
                self.assertNotEqual(updated, generation)
            self.assertEqual((expires_at, binding), (deadline, boot))
            self.assertEqual(client.get("/api/settings", headers=headers, **request).status_code, 200)
            replay = app.test_client()
            replay.set_cookie("taskdock_session", old, domain=self.PROXY_LAN_HOST)
            for invalid in (replay, other):
                self.assertEqual(invalid.get("/api/settings", headers=headers, **request).status_code, 401)
        return client, request, headers, deadline

    def test_lan_rotated_session_restart_binding(self):
        for remember in (False, True):
            with self.subTest(remember=remember), patch("lan_access.time") as clock:
                root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                client, request, headers, _ = self.rotated_lan_session(root, remember, clock)
                saved = client.get_cookie("taskdock_session", domain=self.PROXY_LAN_HOST).value
                clock.time.return_value += 1
                restart = self.make_proxy_app(root).test_client()
                restart.set_cookie("taskdock_session", saved, domain=self.PROXY_LAN_HOST)
                reply = restart.get("/api/settings", headers=headers, **request)
                self.assertEqual(reply.status_code, 200 if remember else 401)

    def test_lan_rotated_session_original_absolute_expiry(self):
        for remember in (False, True):
            with self.subTest(remember=remember), patch("lan_access.time") as clock:
                root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                client, request, headers, deadline = self.rotated_lan_session(root, remember, clock)
                clock.time.return_value = deadline - 1
                reply = client.get("/api/settings", headers=headers, **request)
                self.assertEqual(reply.status_code, 200)
                self.assertNotIn("Set-Cookie", reply.headers)
                clock.time.return_value = deadline
                self.assertEqual(client.get("/api/settings", headers=headers, **request).status_code, 401)

    def test_direct_lan_spoofing_keeps_deadline_boot_and_true_source_limit(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        seen = {}
        app = self.make_proxy_app(root, capture=seen)
        hub = app.extensions["taskdock"]
        cookie_domain = self.PROXY_LAN_HOST
        base = self.LAN_BASE
        origin = base
        environ = {"REMOTE_ADDR": "192.168.5.10"}
        forged = {
            "X-Forwarded-For": "127.0.0.1",
            "X-Forwarded-Host": "taskdock.example.com",
            "X-Forwarded-Proto": "https",
        }

        def assert_true_source():
            self.assertEqual(seen["REMOTE_ADDR"], "192.168.5.10")
            for key in (
                "HTTP_X_FORWARDED_FOR",
                "HTTP_X_FORWARDED_HOST",
                "HTTP_X_FORWARDED_PROTO",
            ):
                self.assertNotIn(key, seen)

        def session_row():
            with closing(hub.db()) as db:
                return db.execute(
                    "SELECT id, expires_at, generation, boot "
                    "FROM access_sessions"
                ).fetchone()

        now = 1800000000
        client = app.test_client()
        with patch("lan_access.time.time", return_value=now):
            form = client.get(
                "/access/login", base_url=base, headers=forged,
                environ_overrides=environ)
            self.assertEqual(form.status_code, 200)
            assert_true_source()
            csrf = re.search(
                rb'name="csrf" value="([^"]+)"', form.data)[1].decode()
            reply = client.post(
                "/access/login", base_url=base, headers=forged,
                environ_overrides=environ,
                data={"csrf": csrf, "password": "fixture-only-passphrase"})
        self.assertEqual(reply.status_code, 302)
        self.assertNotIn("; Secure", reply.headers["Set-Cookie"])

        before = session_row()
        self.assertEqual(before[1], now + BROWSER_SECONDS)
        self.assertIsNotNone(before[3])

        with patch("lan_access.time.time", return_value=now + 60):
            page = client.get(
                "/plugins", base_url=base, headers=forged,
                environ_overrides=environ)
        self.assertEqual(page.status_code, 200)
        assert_true_source()
        token = re.search(
            rb'name="taskdock-token" content="([^"]+)"', page.data
        )[1].decode()
        headers = {**forged, "Origin": origin, "X-TaskDock-Token": token}

        with patch("lan_access.time.time", return_value=now + 60):
            reply = client.post(
                "/api/access/revoke", base_url=base, headers=headers,
                environ_overrides=environ)
        self.assertEqual(reply.status_code, 200)
        assert_true_source()
        revoked = session_row()
        self.assertNotEqual(revoked[0], before[0])
        self.assertEqual(revoked[1], before[1])
        self.assertEqual(revoked[2], before[2])
        self.assertEqual(revoked[3], before[3])

        old_cookie = client.get_cookie(
            "taskdock_session", domain=cookie_domain).value
        with patch("lan_access.time.time", return_value=now + 120):
            reply = client.post(
                "/api/access/password",
                base_url=base,
                headers=headers,
                environ_overrides=environ,
                json={
                    "current_password": "fixture-only-passphrase",
                    "new_password": "fixture-updated-passphrase",
                    "confirm_password": "fixture-updated-passphrase",
                },
            )
        self.assertEqual(reply.status_code, 200)
        assert_true_source()
        changed = session_row()
        self.assertNotEqual(changed[0], revoked[0])
        self.assertEqual(changed[1], before[1])
        self.assertNotEqual(changed[2], revoked[2])
        self.assertEqual(changed[3], before[3])

        stale = app.test_client()
        stale.set_cookie(
            "taskdock_session", old_cookie, domain=cookie_domain)
        with patch("lan_access.time.time", return_value=now + 121):
            self.assertEqual(
                stale.get(
                    "/api/settings", base_url=base, headers=headers,
                    environ_overrides=environ).status_code,
                401,
            )

        current_cookie = client.get_cookie(
            "taskdock_session", domain=cookie_domain).value
        with patch("lan_access.time.time", return_value=now + BROWSER_SECONDS - 1):
            self.assertEqual(
                client.get(
                    "/api/settings", base_url=base, headers=headers,
                    environ_overrides=environ).status_code,
                200,
            )
        with patch("lan_access.time.time", return_value=now + BROWSER_SECONDS):
            self.assertEqual(
                client.get(
                    "/api/settings", base_url=base, headers=headers,
                    environ_overrides=environ).status_code,
                401,
            )

        restarted = self.make_proxy_app(root).test_client()
        restarted.set_cookie(
            "taskdock_session", current_cookie, domain=cookie_domain)
        with patch("lan_access.time.time", return_value=now + 121):
            self.assertEqual(
                restarted.get(
                    "/api/settings", base_url=base, headers=headers,
                    environ_overrides=environ).status_code,
                401,
            )

        limited = app.test_client()
        form = limited.get(
            "/access/login", base_url=base, headers=forged,
            environ_overrides=environ)
        csrf = re.search(
            rb'name="csrf" value="([^"]+)"', form.data)[1].decode()
        for index in range(8):
            attack = {
                **forged,
                "Origin": origin,
                "X-Forwarded-For": f"198.51.100.{index + 1}",
            }
            reply = limited.post(
                "/access/login",
                base_url=base,
                headers=attack,
                environ_overrides=environ,
                data={"csrf": csrf, "password": "fixture-wrong-passphrase"},
            )
            self.assertEqual(reply.status_code, 401)
            assert_true_source()

        attack = {
            **forged,
            "Origin": origin,
            "X-Forwarded-For": "198.51.100.200",
        }
        reply = limited.post(
            "/access/login",
            base_url=base,
            headers=attack,
            environ_overrides=environ,
            data={"csrf": csrf, "password": "fixture-wrong-passphrase"},
        )
        self.assertEqual(reply.status_code, 429)
        assert_true_source()

    def test_lan_login_forwarding_and_address_failure_window(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        seen = {}
        app = self.make_proxy_app(root, capture=seen)
        domain = "taskdock.example.com"
        peer = "192.168.5.10"
        other = "192.168.5.11"

        def attempt(address, forwarded, expected, *, trusted=False):
            client = app.test_client()
            base = "http://" + domain if trusted else self.LAN_BASE
            headers = {"Origin": "https://" + domain if trusted else base,
                       "X-Forwarded-Host": domain, "X-Forwarded-Proto": "https",
                       "X-Forwarded-For": forwarded}
            request = dict(base_url=base, headers=headers, environ_overrides={"REMOTE_ADDR": address})
            form = client.get("/access/login", **request)
            self.assertEqual(form.status_code, 200)
            self.assertEqual("; Secure" in form.headers["Set-Cookie"], trusted)
            csrf = re.search(rb'name="csrf" value="([^"]+)"', form.data)[1].decode()
            password = "wrong-test-passphrase" if expected == 401 else "fixture-only-passphrase"
            reply = client.post("/access/login", data={"csrf": csrf, "password": password}, **request)
            self.assertEqual(reply.status_code, expected)
            self.assertEqual(seen["REMOTE_ADDR"], forwarded if trusted else address)
            self.assertEqual(seen["wsgi.url_scheme"], "https" if trusted else "http")
            if expected == 302:
                self.assertEqual("; Secure" in reply.headers["Set-Cookie"], trusted)

        with patch("lan_access.time") as clock:
            clock.time.return_value = 1800000000
            clock.monotonic.return_value = 1000
            for number in range(1, 9):
                with self.subTest(failure=number):
                    attempt(peer, f"198.51.100.{number}", 401)
            # Advancing wall time alone must not release the address's failure window.
            clock.time.return_value += 2 * ATTEMPT_WINDOW
            clock.monotonic.return_value += ATTEMPT_WINDOW - 1
            attempt(peer, other, 429)
            attempt(other, peer, 302)
            attempt("127.0.0.1", peer, 429, trusted=True)
            attempt("127.0.0.1", "198.51.100.9", 302, trusted=True)
            clock.monotonic.return_value += 1
            attempt(peer, other, 302)

    def test_trusted_proxy_scheme_validation(self):
        args = dict(lan_host="192.168.5.7", allow_setup=False,
                    local_maintenance=False, public=True)
        base = waitress_proxy_settings("127.0.0.1", **args)
        self.assertEqual(base, waitress_proxy_settings("127.0.0.1", **args, scheme=""))
        enabled = waitress_proxy_settings("127.0.0.1", **args, scheme="https")
        self.assertEqual(enabled, base)
        self.assertEqual(enabled["trusted_proxy_count"], 1)
        self.assertTrue(enabled["clear_untrusted_proxy_headers"])
        self.assertEqual(enabled["trusted_proxy_headers"], {
            "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto"})
        for bad in ("http", "HTTPS", "ftp", "auto", " ", " https "):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                waitress_proxy_settings("127.0.0.1", **args, scheme=bad)
        for combo in (
            dict(raw="", public=True, scheme="https"),
            dict(raw="127.0.0.1", public=False, scheme="https"),
            dict(raw="*", public=True, scheme="https"),
            dict(raw="192.0.2.0/24", public=True, scheme="https"),
            dict(raw="127.0.0.1", lan_host="", public=True, scheme="https"),
            dict(raw="127.0.0.1", allow_setup=True, public=True, scheme="https"),
            dict(raw="127.0.0.1", local_maintenance=True, public=True, scheme="https"),
        ):
            params = {**args, **combo}
            raw = params.pop("raw")
            with self.subTest(combo=combo), self.assertRaises(ValueError):
                waitress_proxy_settings(raw, **params)

    def test_public_proxy_scheme_fallback(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release(root, "fixture", "1.0.0", PLUGIN)
        seen = {}
        app = self.make_proxy_app(root, capture=seen)
        app.extensions["taskdock"].install("local", "fixture", "1.0.0")
        app.extensions["taskdock"].change("fixture", "start")
        client = app.test_client()
        domain = "taskdock.example.com"

        for headers, expected_peer in (
            ({"X-Forwarded-For": "198.51.100.3"}, "198.51.100.3"),
            ({}, "127.0.0.1"),
        ):
            with self.subTest(headers=headers):
                form = app.test_client().get(
                    "/access/login", base_url="http://" + domain,
                    headers=headers, environ_overrides={"REMOTE_ADDR": "127.0.0.1"})
                self.assertEqual(form.status_code, 200)
                self.assertIn("; Secure", form.headers["Set-Cookie"])
                self.assertEqual(seen["wsgi.url_scheme"], "https")
                self.assertEqual(seen["SERVER_PORT"], "443")
                self.assertEqual(seen["REMOTE_ADDR"], expected_peer)
                self.assertNotIn("taskdock.proxy_default_host", seen)

        redirect = client.get("/m/fixture", base_url="http://" + domain,
                              headers={"X-Forwarded-For": "198.51.100.3"},
                              environ_overrides={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(redirect.status_code, 308)
        self.assertEqual(redirect.location, f"https://{domain}/m/fixture/")

    def test_public_proxy_scheme_respects_explicit_proto(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        app = self.make_proxy_app(root)
        client = app.test_client()
        base = "http://taskdock.example.com"
        peer = {"REMOTE_ADDR": "127.0.0.1"}

        for proto, expected_status, expect_secure in (
            (None, 200, True),
            ("https", 200, True),
            ("http", 400, False),
            ("", 400, False),
            ("ftp", 400, False),
            ("https,http", 400, False),
        ):
            with self.subTest(proto=proto):
                env = dict(peer)
                if proto is not None:
                    env["HTTP_X_FORWARDED_PROTO"] = proto
                reply = app.test_client().get("/access/login", base_url=base, environ_overrides=env)
                self.assertEqual(reply.status_code, expected_status)
                if expected_status == 200:
                    self.assertEqual("; Secure" in reply.headers["Set-Cookie"], expect_secure)
                else:
                    self.assertNotIn("Set-Cookie", reply.headers)

    def test_public_proxy_scheme_never_trusts_direct_clients(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        seen = {}
        app = self.make_proxy_app(root, capture=seen)
        client = app.test_client()
        domain = "taskdock.example.com"
        spoofed = {
            "X-Forwarded-For": "127.0.0.1",
            "X-Forwarded-Host": domain,
            "X-Forwarded-Proto": "https",
        }

        for peer_ip in ("192.168.5.10", "127.0.0.10"):
            for host, headers in (
                (domain, {}),
                (domain, {"X-Forwarded-For": "127.0.0.1"}),
                (domain, {"X-Forwarded-Proto": "https"}),
                (domain, spoofed),
                (domain + ":443", {}),
            ):
                with self.subTest(peer=peer_ip, host=host, headers=headers):
                    reply = client.get("/access/login", base_url="http://" + domain,
                                       headers=headers,
                                       environ_overrides={"REMOTE_ADDR": peer_ip, "HTTP_HOST": host})
                    self.assertEqual(reply.status_code, 400)

        lan_reply = client.get("/access/login", base_url="http://192.168.5.7:8081",
                               headers=spoofed, environ_overrides={"REMOTE_ADDR": "192.168.5.10"})
        self.assertEqual(lan_reply.status_code, 200)
        self.assertNotIn("; Secure", lan_reply.headers["Set-Cookie"])
        self.assertEqual(seen["REMOTE_ADDR"], "192.168.5.10")
        self.assertEqual(seen["wsgi.url_scheme"], "http")
        self.assertNotIn("HTTP_X_FORWARDED_PROTO", seen)
        self.assertNotIn("HTTP_X_FORWARDED_HOST", seen)
        self.assertNotIn("HTTP_X_FORWARDED_FOR", seen)

    def test_public_proxy_scheme_host_boundaries(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        seen = {}
        app = self.make_proxy_app(root, capture=seen)
        client = app.test_client()
        domain = "taskdock.example.com"
        peer = {"REMOTE_ADDR": "127.0.0.1"}

        for raw_host, xfh, expected_status, expected_scheme in (
            (domain, None, 200, "https"),
            ("TaskDock.Example.COM", None, 200, "https"),
            (domain + ":443", None, 200, "https"),
            (domain + ":80", None, 400, None),
            (domain + ":8081", None, 400, None),
            (domain + ":8443", None, 400, None),
            ("evil.example.com", None, 400, None),
            ("sub." + domain, None, 400, None),
            ("192.168.5.7:8081", None, 200, "http"),
            ("192.168.5.7:8081", domain, 400, None),
            (domain, "192.168.5.7:8081", 400, None),
            (domain, domain, 200, "https"),
            (domain, "evil.example.com", 400, None),
        ):
            with self.subTest(raw_host=raw_host, xfh=xfh):
                headers = {"X-Forwarded-Host": xfh} if xfh else {}
                reply = app.test_client().get(
                    "/access/login", base_url="http://" + domain,
                    headers=headers,
                    environ_overrides={**peer, "HTTP_HOST": raw_host})
                self.assertEqual(reply.status_code, expected_status)
                if expected_status == 200:
                    self.assertEqual(seen["wsgi.url_scheme"], expected_scheme)
                    self.assertEqual("; Secure" in reply.headers["Set-Cookie"], expected_scheme == "https")
                    if raw_host == "192.168.5.7:8081":
                        self.assertEqual(seen["HTTP_HOST"], "192.168.5.7:8081")

    def test_public_proxy_scheme_login_and_same_origin(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        app = self.make_proxy_app(root)
        domain = "taskdock.example.com"
        public = "https://" + domain
        lan = "http://192.168.5.7:8081"
        now = 1800000000

        self.assertEqual(REMEMBER_SECONDS, 30 * 86400)
        self.assertEqual(app.permanent_session_lifetime.total_seconds(), 30 * 86400)

        scenarios = (
            ("waf", "127.0.0.1", "http://" + domain, public, domain, True),
            ("lan", "192.168.5.10", lan, lan, "192.168.5.7", False),
            ("proxy-lan", "127.0.0.1", lan, lan, "192.168.5.7", False),
        )
        for name, peer_ip, base, origin, cookie_domain, secure in scenarios:
            with self.subTest(scenario=name):
                client = app.test_client()
                env = {"REMOTE_ADDR": peer_ip}
                headers = {"Origin": origin}
                with patch("lan_access.time.time", return_value=now):
                    form = client.get("/access/login", base_url=base, environ_overrides=env)
                    self.assertEqual(form.status_code, 200)
                    csrf = re.search(rb'name="csrf" value="([^"]+)"', form.data)[1].decode()
                    reply = client.post("/access/login", base_url=base, headers=headers,
                                        environ_overrides=env,
                                        data={"csrf": csrf, "password": "fixture-only-passphrase", "remember": "1"})
                self.assertEqual(reply.status_code, 302)
                self.assertIn(urljoin(origin, reply.location), (origin + "/", origin + "/plugins"))
                cookie = reply.headers["Set-Cookie"]
                self.assertEqual("; Secure" in cookie, secure)
                self.assertIn("Expires=", cookie)
                self.assertIn("HttpOnly", cookie)
                self.assertIn("SameSite=Strict", cookie)
                self.assertNotIn("Domain=", cookie)

                saved = client.get_cookie("taskdock_session", domain=cookie_domain).value
                restart = self.make_proxy_app(root).test_client()
                restart.set_cookie("taskdock_session", saved, domain=cookie_domain)
                with patch("lan_access.time.time", return_value=now + 60):
                    self.assertEqual(restart.get("/plugins", base_url=base,
                                                 environ_overrides=env).status_code, 200)

                with patch("lan_access.time.time", return_value=now + REMEMBER_SECONDS - 1):
                    page = client.get("/plugins", base_url=base, environ_overrides=env)
                    self.assertEqual(page.status_code, 200)
                    self.assertEqual(client.get("/plugins", base_url=base, environ_overrides=env).headers.getlist("Set-Cookie"), [])
                    token = re.search(rb'name="taskdock-token" content="([^"]+)"', page.data)[1].decode()
                    bad_origin = "http://" + domain if secure else public
                    self.assertEqual(client.post("/api/access/revoke", base_url=base,
                                                 headers={"X-TaskDock-Token": token, "Origin": bad_origin},
                                                 environ_overrides=env).status_code, 403)
                    self.assertEqual(client.post("/api/access/revoke", base_url=base,
                                                 headers={"X-TaskDock-Token": token, "Origin": origin},
                                                 environ_overrides=env).status_code, 200)

                with patch("lan_access.time.time", return_value=now + REMEMBER_SECONDS):
                    self.assertEqual(client.get("/api/settings", base_url=base,
                                                environ_overrides=env).status_code, 401)

    def test_proxy_application_server_wiring(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        app = self.make_app(root, lan_host="192.168.5.7", allowed_hosts="taskdock.example.com")
        settings = waitress_proxy_settings(
            "127.0.0.1", lan_host="192.168.5.7", allow_setup=False,
            local_maintenance=False, public=True, scheme="https")
        snapshot = dict(settings)

        application, options = prepare_proxy_application(
            app, settings, ["taskdock.example.com"], "https")
        self.assertIsNot(application, app)
        self.assertEqual(options, {"clear_untrusted_proxy_headers": False})
        self.assertEqual(settings, snapshot)

        passthrough_app, passthrough_options = prepare_proxy_application(
            app, settings, ["taskdock.example.com"], "")
        self.assertIs(passthrough_app, app)
        self.assertEqual(passthrough_options, settings)
        self.assertIsNot(passthrough_options, settings)
