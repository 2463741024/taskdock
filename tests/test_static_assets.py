import importlib
import tempfile
import unittest
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

from module_runtime import FRAMEWORK_VERSION
from test_runtime import ROOT, create_app


MODULES = ROOT / "modules_src"


class References(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = []

    def handle_starttag(self, tag, attrs):
        self.urls.extend(value for key, value in attrs if key in ("src", "href") and value)


def source_app(ident, directory):
    hub = SimpleNamespace(active={}, installed=lambda: {})
    if ident == "miyoushe-captcha":
        service = importlib.import_module(f"modules_src.{ident}.service")
        with patch.object(service.EngineProcess, "start"):
            return service.create_service(directory, model_dir=directory / "models")[1]
    factory = importlib.import_module(f"modules_src.{ident}.app").create_app
    if ident == "automation-workspace":
        return factory(directory, hub)
    if ident == "ai-summarizer":
        return factory(hub)
    context = SimpleNamespace(hub=hub)
    if ident == "skland-account":
        return factory(context, {})
    return factory(SimpleNamespace(context=context, status=lambda: {}))


class StaticAssets(unittest.TestCase):
    def assert_assets(self, response, shared, ident=None, local=(), mount=""):
        self.assertEqual(response.status_code, 200)
        parser = References()
        parser.feed(response.get_data(as_text=True))
        expected = [f"/static/{name}" for name in shared]
        expected.extend(f"{mount}/static/{name}" for name in local)
        actual = []
        for url in parser.urls:
            parts = urlsplit(url)
            if parts.scheme or parts.netloc or "/static/" not in parts.path:
                self.assertNotIn("v", dict(parse_qsl(parts.query, keep_blank_values=True)), url)
                continue
            self.assertEqual(parse_qsl(parts.query, keep_blank_values=True), [("v", FRAMEWORK_VERSION)], url)
            actual.append(parts.path)
        self.assertCountEqual(actual, expected)
        for name in shared:
            self.assertTrue((ROOT / "static" / name).is_file(), name)
        for name in local:
            self.assertTrue((MODULES / ident / "static" / name).is_file(), name)

    def test_home_and_login(self):
        common = ("taskdock.svg", "taskdock.svg", "ui.css", "vendor/lucide.min.js", "access.js")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            home = create_app(root / "home", root)
            with closing(home.extensions["taskdock"]):
                self.assert_assets(home.test_client().get("/"),
                                   common + ("taskdock.svg", "app.css", "app.js", "scrollbars.js"))
            with patch("lan_access.private_secret", return_value=bytes(32)), \
                    patch("lan_access._read_password", return_value="fixture"):
                login = create_app(root / "login", root, lan_host="192.0.2.1")
                with closing(login.extensions["taskdock"]):
                    self.assert_assets(login.test_client().get("/access/login"), common + ("access.css",))

    def assert_plugin_assets(self, response, ident, mount=""):
        self.assertEqual(response.status_code, 200)
        parser = References()
        parser.feed(response.get_data(as_text=True))
        shared_refs = []
        local_refs = []
        shared_root = (ROOT / "static").resolve()
        local_root = (MODULES / ident / "static").resolve()
        local_prefix = f"{mount.rstrip('/')}/static/" if mount else "/static/"
        for url in parser.urls:
            parts = urlsplit(url)
            if parts.scheme or parts.netloc or "/static/" not in parts.path:
                self.assertNotIn("v", dict(parse_qsl(parts.query, keep_blank_values=True)), url)
                continue
            self.assertEqual(parse_qsl(parts.query, keep_blank_values=True), [("v", FRAMEWORK_VERSION)], url)
            if mount and parts.path.startswith(local_prefix):
                name = parts.path[len(local_prefix):]
                target = (local_root / name).resolve()
                self.assertTrue(target.is_relative_to(local_root) and target.is_file(), f"{ident}: {name}")
                local_refs.append(name)
            elif parts.path.startswith("/static/"):
                name = parts.path[len("/static/"):]
                shared_path = (shared_root / name).resolve()
                local_path = (local_root / name).resolve()
                if mount:
                    self.assertTrue(shared_path.is_relative_to(shared_root) and shared_path.is_file(), name)
                    shared_refs.append(name)
                elif local_path.is_relative_to(local_root) and local_path.is_file():
                    local_refs.append(name)
                elif shared_path.is_relative_to(shared_root) and shared_path.is_file():
                    shared_refs.append(name)
                else:
                    self.fail(f"{ident}: missing static asset {name}")
            else:
                self.fail(f"{ident}: unexpected static path {parts.path}")
        self.assertTrue(local_refs, f"{ident}: expected at least one local static asset")
        self.assertEqual(len(local_refs), len(set(local_refs)), f"{ident}: duplicate local static assets")
        return shared_refs, local_refs

    def test_plugin_templates_from_source_factories(self):
        discovered = sorted(
            path.parent.parent.name + ("" if path.stem == "index" else "/" + path.stem)
            for path in MODULES.glob("*/templates/*.html")
        )
        self.assertIn("miyoushe-captcha", discovered)
        for page in discovered:
            ident, _, route = page.partition("/")
            with self.subTest(page=page), tempfile.TemporaryDirectory() as temp:
                app = source_app(ident, Path(temp))
                app.testing = True
                mounted_shared, mounted_local = self.assert_plugin_assets(
                    app.test_client().get("/" + route, environ_overrides={"SCRIPT_NAME": f"/m/{ident}"}),
                    ident,
                    f"/m/{ident}",
                )
                root_shared, root_local = self.assert_plugin_assets(
                    app.test_client().get("/" + route, environ_overrides={"SCRIPT_NAME": ""}),
                    ident,
                    "",
                )
                self.assertCountEqual(root_shared, mounted_shared)
                self.assertCountEqual(root_local, mounted_local)
                if route == "":
                    self.assertIn("request.js", mounted_shared)
