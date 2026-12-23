import tempfile
import threading
import time
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from test_skland import load_plugin, headers

load_plugin("genshin-notes", "test_notes_plugin")
from dock_manager import DockManager
from module_runtime import Addon, ModuleError
from test_notes_plugin import create
from test_notes_plugin.service import Service, read_notes, ENDPOINT
from test_notes_plugin.storage import Store
from test_notes_plugin.app import create_app


class Notes(unittest.TestCase):
    def service(self, directory, mail=None):
        account = {"uid":"100000", "note":"主号", "name":"name", "ltoken":"do-not-copy"}
        self.accounts = [account]
        self.role_error = False
        def roles(_):
            if self.role_error:
                raise ValueError("private-value")
            return [("hk4e_cn","cn_gf01","123456789")]
        @contextmanager
        def connect():
            yield SimpleNamespace(roles=roles)
        api = dict(accounts=lambda:self.accounts, connect=connect, api=SimpleNamespace())
        self.sample = (190,200,600)
        ctx=SimpleNamespace(data=Path(directory),hub=SimpleNamespace(),
                            require=lambda _:api,optional=lambda _:mail)
        return Service(ctx, reader=lambda *args:self.sample)

    def refresh(self, service, now):
        service.change("refresh")
        service.sync(now)

    def test_stop_waits_for_direct_refresh_without_holding_operation(self):
        with tempfile.TemporaryDirectory() as directory:
            service = self.service(directory)
            entered, release = threading.Event(), threading.Event()
            def reader(*args):
                entered.set()
                release.wait(3)
                return self.sample
            service.reader = reader
            sync = threading.Thread(target=self.refresh, args=(service, 1000))
            stopped = threading.Event()
            stop = threading.Thread(target=lambda: (service.stop(), stopped.set()))
            sync.start()
            try:
                self.assertTrue(entered.wait(2))
                stop.start()
                self.assertTrue(service.stopping.wait(2))
                self.assertTrue(service.status()["busy"])
                self.assertFalse(stopped.is_set())
            finally:
                release.set()
                sync.join(3)
                stop.join(3)
            self.assertTrue(stopped.is_set())
            self.assertFalse(service.busy)

    def test_defaults_read_owner_accounts_and_no_credentials_in_database(self):
        with tempfile.TemporaryDirectory() as directory:
            service=self.service(directory)
            self.assertFalse(service.store.settings()["auto"])
            self.assertFalse(service.store.settings()["email"])
            self.refresh(service,1000)
            row=service.status()["notes"][0]
            self.assertEqual(row["label"],"主号")
            self.assertEqual(row["full_at"],1600)
            self.assertNotIn("123456789",str(row))
            self.assertNotIn("do-not-copy",Path(service.store.path).read_bytes().decode(errors="ignore"))
            self.role_error=True
            self.refresh(service,1100)
            self.assertTrue(service.status()["notes"][0]["stale"])
            self.assertNotIn("private-value",str(service.status()))
            self.accounts=[]
            self.refresh(service,1200)
            self.assertEqual(service.store.rows(),[])

    def test_one_email_per_observed_consumption_cycle_and_uncertain_not_replayed(self):
        with tempfile.TemporaryDirectory() as directory:
            calls=[]
            def mail(*args):
                calls.append(args)
                raise TimeoutError()
            service=self.service(directory,mail)
            service.store.save(dict(auto=False,email=True,interval=15,before_minutes=30))
            self.refresh(service,1000)
            self.refresh(service,1010)
            self.assertEqual(len(calls),1)
            self.assertEqual(service.store.rows()[0]["mail"],"uncertain")
            self.sample=(10,200,90000)
            self.refresh(service,1100)
            self.assertEqual(service.store.rows()[0]["mail"],"pending")
            self.sample=(199,200,60)
            self.refresh(service,1200)
            self.assertEqual(len(calls),2)

    def test_api_form_and_readonly_endpoint(self):
        class Client:
            def signed(self,cookie,**kwargs):
                self.cookie,self.query=cookie,kwargs
                return {}
            def request(self,*args,**kwargs):
                self.args=args
                return {"retcode":0,"data":{"current_resin":199,"max_resin":200,"resin_recovery_time":"480"}},{}
        api=SimpleNamespace(web_cookie=lambda _:dict(cookie_token_v2="test"),data=lambda result,_:result["data"])
        client=Client()
        account=dict(uid="1",mid="m",ltoken="t")
        self.assertEqual(read_notes(api,client,account,("hk4e_cn","cn_gf01","1234")),(199,200,480))
        self.assertEqual(client.args[1:3],("GET",ENDPOINT))
        self.assertEqual(client.query["query"],"role_id=1234&server=cn_gf01")
        with tempfile.TemporaryDirectory() as directory:
            service=self.service(directory)
            http=create_app(service).test_client()
            self.assertEqual(http.get("/api/status").status_code,403)
            auth=headers(http)
            self.assertEqual(http.get("/").status_code,200)
            self.assertEqual(http.post("/api/settings",json=dict(auto=False,email=False,interval=1,before_minutes=30),headers=auth).status_code,400)
            self.assertEqual(http.post("/api/refresh",json={},headers=auth).status_code,202)

    def test_mail_delivery_update_uses_service_guard_through_manager(self):
        with tempfile.TemporaryDirectory() as directory:
            context = self.service(directory, lambda *_: "sent").context
            with patch.object(Service, "start"):
                addon = create(context)
            try:
                service = addon.wsgi.extensions["genshin_notes"]
                service.store.save(dict(auto=True, email=True, interval=15, before_minutes=30))
                service.store.record(
                    "genshin", "主号", "cn_gf01", "123456789", (190, 200, 600), int(time.time()))

                current = dict(id="mail-delivery", version="1.0.0", api=1, title="mail",
                               requires=[], sha256="a" * 64)
                candidate = {**current, "version": "1.1.0", "source": "local", "sha256": "b" * 64}
                installed = {
                    "mail-delivery": current,
                    "miyoushe-account": dict(
                        id="miyoushe-account", version="1.1.3", api=1, title="account",
                        requires=[], sha256="c" * 64),
                    "genshin-notes": dict(
                        id="genshin-notes", version="1.1.3", api=1, title="notes",
                        requires=["miyoushe-account"], sha256="d" * 64),
                }
                manager = object.__new__(DockManager)
                manager.hub = SimpleNamespace(
                    installed=lambda: installed,
                    active={"mail-delivery": Addon(), "genshin-notes": addon},
                    stopping=set(), calls={}, requests={})
                manager.settings = lambda: {"guard": 10}
                manager.plan = lambda name, action: [{"id": "mail-delivery"}]

                _, running, guards, snapshot, reason = manager.update_protection(candidate, False)
                self.assertEqual(running, ["mail-delivery"])
                self.assertEqual(reason, "")
                self.assertEqual(addon.update_guard_targets, ("mail-delivery",))
                guard = dict(guards)["genshin-notes"].update_guard
                self.assertIs(guard.__self__, service)

                with ExitStack() as stack:
                    guard_reason = stack.enter_context(guard(snapshot[0])) or ""
                    self.assertIn("树脂回满提醒", guard_reason)
                    self.assertTrue(service.paused)
                    with self.assertRaisesRegex(ModuleError, "停止或更新"):
                        service.change("refresh")
                self.assertFalse(service.paused)
            finally:
                addon.stop()
