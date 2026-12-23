import re
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from module_runtime import Hub
from test_runtime import ROOT


@patch.dict("module_runtime.MINIMUM_START_VERSIONS", clear=True)
class AccountNotes(unittest.TestCase):
    def test_old_business_plugin_is_not_called_by_new_workbench(self):
        with tempfile.TemporaryDirectory() as temp:
            hub = Hub(Path(temp), ROOT / "catalog")
            try:
                hub.install("local", "automation-workspace", "1.2.1")
                hub.change("automation-workspace", "start")
                app = hub.active["automation-workspace"].wsgi
                store, _ = app.extensions["workspace"]
                store.save_settings(dict(store.settings(), auto_sign=False, auto_redeem=False))
                hub.install("local", "genshin-redeem", "1.0.2")
                hub.change("genshin-redeem", "start")
                client = app.test_client()
                token = re.search(rb'name="local-token" content="([^"]+)"', client.get("/").data)[1].decode()
                headers = {"X-Local-Token": token}
                status = client.get("/api/status", headers=headers)
                self.assertEqual(status.status_code, 200)
                self.assertFalse(status.json["features"]["genshin-redeem"])
                self.assertEqual(status.json["statistics"]["redeemed"], 0)
                status = client.get("/api/status", headers=headers)
                self.assertTrue(any("请升级插件" in message for _, message in status.json["activity"]))
                result = client.post("/api/tasks", headers=headers, json={"job": "history"})
                self.assertEqual(result.status_code, 400)
                self.assertIn("请升级至", result.json["error"])
            finally:
                hub.close()

    def test_note_api_persistence_relogin_validation_and_removal(self):
        with tempfile.TemporaryDirectory() as temp:
            hub = Hub(Path(temp), ROOT / "catalog")
            try:
                hub.install("local", "automation-workspace", "1.2.1")
                hub.change("automation-workspace", "start")
                hub.install("local", "miyoushe-account", "1.1.0")
                hub.change("miyoushe-account", "start")
                app = hub.active["automation-workspace"].wsgi
                store, _ = app.extensions["workspace"]
                account = {"uid": "10000", "source": "qr", "stoken": "private-test-token"}
                store.save_account(account)
                client = app.test_client()
                token = re.search(rb'name="local-token" content="([^"]+)"', client.get("/").data)[1].decode()
                headers = {"X-Local-Token": token}
                url = "/api/account/note"
                self.assertEqual(client.post(url, json={"uid": "10000", "note": "主号"}).status_code, 403)
                result = client.post(url, headers=headers, json={"uid": "10000", "note": " 主号 "})
                self.assertEqual(result.status_code, 200)
                store.save_account(dict(account, source="cookie"))
                hub.change("miyoushe-account", "stop")
                hub.change("miyoushe-account", "start")
                self.assertEqual(store.accounts()[0]["note"], "主号")
                state = client.get("/api/status", headers=headers).json
                self.assertEqual(state["accounts"], [{"uid": "10000", "source": "cookie", "note": "主号"}])
                self.assertNotIn("private-test-token", str(state))
                for invalid in (None, 1, "x" * 41, "a\nb"):
                    self.assertEqual(client.post(url, headers=headers,
                                     json={"uid": "10000", "note": invalid}).status_code, 400)
                self.assertEqual(store.accounts()[0]["note"], "主号")
                self.assertEqual(client.post(url, headers=headers,
                                 json={"uid": "missing", "note": "备注"}).status_code, 404)
                self.assertEqual(client.post(url, headers=headers,
                                 json={"uid": "10000", "note": ""}).status_code, 200)
                self.assertEqual(store.accounts()[0]["note"], "")
                store.save_account_note("10000", "旧备注")
                store.remove_account("10000")
                store.save_account(account)
                self.assertEqual(store.accounts()[0]["note"], "")
            finally:
                hub.close()
