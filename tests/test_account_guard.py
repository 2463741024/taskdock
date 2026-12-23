import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from module_runtime import ModuleError, UpdateReservation
from test_skland import load_plugin


account_plugin = load_plugin("miyoushe-account", "test_account_guard_plugin")
ACCOUNT = {"uid": "10000", "source": "cookie", "stoken": "synthetic-token"}


def transport():
    return httpx.MockTransport(lambda request: httpx.Response(200, json={"retcode": 0, "data": {}}))


class AccountUpdateReservation(unittest.TestCase):
    def addon(self, directory):
        return account_plugin.create(SimpleNamespace(data=Path(directory)))

    def test_connect_holds_real_reservation_for_whole_context_and_releases_on_error(self):
        with tempfile.TemporaryDirectory() as temp:
            addon = self.addon(temp)
            self.assertIsInstance(getattr(addon.update_guard, "__self__", None), UpdateReservation)
            with addon.update_guard(0) as reason:
                self.assertEqual(reason, "")
            with addon.exports["connect"](transport=transport()) as client:
                self.assertTrue(hasattr(client, "request"))
                with addon.update_guard(0) as reason:
                    self.assertTrue(reason)
            with addon.update_guard(0) as reason:
                self.assertEqual(reason, "")
            with self.assertRaisesRegex(RuntimeError, "fixture"):
                with addon.exports["connect"](transport=transport()):
                    raise RuntimeError("fixture")
            with addon.update_guard(0) as reason:
                self.assertEqual(reason, "")

    def test_reservation_rejects_new_writes_and_connect_then_releases(self):
        with tempfile.TemporaryDirectory() as temp:
            addon = self.addon(temp)
            addon.exports["save_account"](ACCOUNT)
            with addon.update_guard(0) as reason:
                self.assertEqual(reason, "")
                self.assertEqual(len(addon.exports["accounts"]()), 1)
                for operation in (
                    lambda: addon.exports["save_account"](ACCOUNT),
                    lambda: addon.exports["save_account_note"]("10000", "主号"),
                    lambda: addon.exports["remove_account"]("10000"),
                ):
                    with self.assertRaises(ModuleError):
                        operation()
                with self.assertRaises(ModuleError):
                    with addon.exports["connect"](transport=transport()):
                        pass
            self.assertTrue(addon.exports["save_account_note"]("10000", "主号"))
            self.assertTrue(addon.exports["remove_account"]("10000"))
            with self.assertRaises(KeyError):
                addon.exports["save_account"]({})
            with addon.update_guard(0) as reason:
                self.assertEqual(reason, "")

    def test_in_flight_write_defers_update_and_exception_releases_reservation(self):
        entered = threading.Event()
        release = threading.Event()

        def slow_save(_store, _account):
            entered.set()
            if not release.wait(2):
                raise RuntimeError("fixture timeout")
            raise RuntimeError("fixture failure")

        with tempfile.TemporaryDirectory() as temp, \
                patch.object(account_plugin.Store, "save_account", slow_save):
            addon = self.addon(temp)
            failures = []
            writer = threading.Thread(
                target=lambda: self._capture(failures, addon.exports["save_account"], ACCOUNT))
            writer.start()
            try:
                self.assertTrue(entered.wait(2))
                with addon.update_guard(0) as reason:
                    self.assertTrue(reason)
            finally:
                release.set()
                writer.join(3)
            self.assertFalse(writer.is_alive())
            self.assertEqual(len(failures), 1)
            self.assertIsInstance(failures[0], RuntimeError)
            with addon.update_guard(0) as reason:
                self.assertEqual(reason, "")

    @staticmethod
    def _capture(failures, operation, *args):
        try:
            operation(*args)
        except Exception as exc:
            failures.append(exc)


if __name__ == "__main__":
    unittest.main()
