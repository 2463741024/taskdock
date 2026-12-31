import json
import io
import re
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path

from module_runtime import (RETIRED_MODULES, ModuleError, decode_catalog, manifest,
                            normalize_display_meta)
from test_runtime import ROOT, create_app, plugin_headers


class NavigationTests(unittest.TestCase):
    def setUp(self):
        self.meta = dict(id="sample", title="Sample", version="1.0.0", api=1, requires=[])

    def test_old_manifest_remains_unchanged(self):
        self.assertEqual(manifest(self.meta), self.meta)

    def test_navigation_survives_catalog_validation(self):
        row = {**self.meta, "navigation": {"group": "new-platform", "group_title": " 平台 "},
               "sha256": "a" * 64}
        result = decode_catalog(json.dumps({"modules": [row]}))
        self.assertEqual(result[("sample", "1.0.0")]["navigation"],
                         {"group": "new-platform", "group_title": "平台"})

    def test_install_restart_and_api_preserve_navigation(self):
        navigation = {"group": "new-platform", "group_title": "平台"}
        package = io.BytesIO()
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr("module.json", json.dumps({**self.meta, "navigation": navigation}))
            archive.writestr("__init__.py", """
from flask import Flask
from module_runtime import Addon
def create(context):
    app = Flask(__name__)
    app.add_url_rule("/", view_func=lambda: "sample")
    return Addon(wsgi=app)
""")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for first in (True, False):
                app = create_app(root / "data", root / "catalog", background=False, bootstrap=False)
                hub = app.extensions["taskdock"]
                try:
                    if first:
                        meta = hub.import_package(package.getvalue())
                        hub.install("cache", meta["id"], meta["version"], meta["sha256"])
                        hub.change("sample", "start")
                    client = app.test_client()
                    result = client.get("/api/modules", headers=plugin_headers(client)).json
                    item = next(row for row in result["installed"] if row["id"] == "sample")
                    self.assertEqual(item["navigation"], navigation)
                    self.assertTrue(item["view"])
                finally:
                    hub.close()

    def test_invalid_navigation_is_rejected(self):
        for value in [None, [], {}, {"group": "ab"}, {"group": "../bad", "group_title": "平台"},
                      {"group": "ab", "group_title": ""},
                      {"group": "ab", "group_title": " "},
                      {"group": "ab", "group_title": "a" * 31},
                      {"group": "ab", "group_title": "a\nb"},
                      {"group": "ab", "group_title": "a\x7fb"},
                      {"group": "ab", "group_title": 123},
                      {"group": "ab", "group_title": "平台", "css": "red"}]:
            with self.subTest(value=value), self.assertRaises(ModuleError):
                manifest({**self.meta, "navigation": value})

    def test_display_metadata_survives_manifest_catalog_and_api(self):
        meta = {**self.meta, "icon": "refresh-cw", "nav_rank": 125}
        self.assertEqual(manifest(meta)["icon"], "refresh-cw")
        self.assertEqual(manifest(meta)["nav_rank"], 125)
        decoded = decode_catalog(json.dumps({"modules": [{**meta, "sha256": "a" * 64}]}))
        entry = decoded[("sample", "1.0.0")]
        self.assertEqual(entry["icon"], "refresh-cw")
        self.assertEqual(entry["nav_rank"], 125)
        package = io.BytesIO()
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr("module.json", json.dumps(meta))
            archive.writestr("__init__.py", """
from flask import Flask
from module_runtime import Addon
def create(context):
    app = Flask(__name__)
    app.add_url_rule("/", view_func=lambda: "sample")
    return Addon(wsgi=app)
""")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app = create_app(root / "data", root / "catalog", background=False, bootstrap=False)
            hub = app.extensions["taskdock"]
            try:
                installed = hub.import_package(package.getvalue())
                hub.install("cache", installed["id"], installed["version"], installed["sha256"])
                client = app.test_client()
                result = client.get("/api/modules", headers=plugin_headers(client)).json
                item = next(row for row in result["installed"] if row["id"] == "sample")
                self.assertEqual(item["icon"], "refresh-cw")
                self.assertEqual(item["nav_rank"], 125)
            finally:
                hub.close()

    def test_invalid_display_metadata_degrades_safely(self):
        for bad_icon in (None, 123, "", "Refresh-CW", "../bad", "a b", "a" * 41, "bad_icon"):
            with self.subTest(icon=bad_icon):
                result = manifest({**self.meta, "icon": bad_icon})
                self.assertNotIn("icon", result)
                self.assertEqual(normalize_display_meta({"icon": bad_icon}), {})
        for bad_rank in (None, True, False, 1.5, "10", -10_001, 100_001):
            with self.subTest(nav_rank=bad_rank):
                result = manifest({**self.meta, "nav_rank": bad_rank})
                self.assertNotIn("nav_rank", result)
                self.assertEqual(normalize_display_meta({"nav_rank": bad_rank}), {})

        # Verify /api/modules also filters corrupted display metadata from SQLite rows.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app = create_app(root / "data", root / "catalog", background=False, bootstrap=False)
            hub = app.extensions["taskdock"]
            try:
                corrupted = {**self.meta, "icon": "../evil", "nav_rank": True}
                with closing(hub.db()) as db, db:
                    db.execute(
                        "INSERT INTO modules VALUES (?, ?, ?, ?)",
                        ("sample", json.dumps(corrupted), "a" * 64, 0),
                    )
                client = app.test_client()
                result = client.get("/api/modules", headers=plugin_headers(client)).json
                item = next(row for row in result["installed"] if row["id"] == "sample")
                self.assertNotIn("icon", item)
                self.assertNotIn("nav_rank", item)
            finally:
                hub.close()

    def test_all_active_source_plugins_declare_valid_display_metadata(self):
        static = ROOT / "static"
        for path in (static / "app.js", *(static / "console").glob("*.js")):
            self.assertNotIn("codex-reset-watch", path.read_text(encoding="utf-8"), path.name)
        icon_pattern = re.compile(r"[a-z0-9-]{1,40}")
        for path in sorted((ROOT / "modules_src").glob("*/module.json")):
            raw = json.loads(path.read_text(encoding="utf-8"))
            if raw["id"] in RETIRED_MODULES:
                continue
            with self.subTest(module=raw["id"]):
                validated = manifest(raw)
                self.assertIn("icon", raw)
                self.assertRegex(raw["icon"], icon_pattern)
                self.assertEqual(validated["icon"], raw["icon"])
                if "nav_rank" in raw:
                    self.assertEqual(validated["nav_rank"], raw["nav_rank"])

    def test_frontend_metadata_precedence_and_fallback(self):
        app_source = (ROOT / "static/console/metadata.js").read_text(encoding="utf-8")
        self.assertIn("normalizeNavRank(item?.nav_rank)", app_source)
        self.assertIn("SAFE_ICON_NAME.test(item.icon)", app_source)
        self.assertIn("Object.hasOwn(MODULE_RANK, id)", app_source)
        self.assertIn("Object.hasOwn(LEGACY_PLUGIN_ICONS, id)", app_source)
