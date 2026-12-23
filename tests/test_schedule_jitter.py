import hashlib
import json
import sys
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from module_runtime import Hub, ModuleError
from test_runtime import create_app, ROOT
from test_skland import ARK, Service, TZ, context, headers, load_plugin
from test_skland_sign.app import create_app as sign_app
from test_skland_sign.storage import DEFAULTS

load_plugin("automation-workspace", "test_jitter_workspace")
from test_jitter_workspace.tasks import Store


def offset(key, day, jitter):
    number = int(hashlib.sha256(f"{key}:{day}".encode()).hexdigest()[:8], 16)
    return number % (2 * jitter + 1) - jitter


class ScheduleJitter(unittest.TestCase):
    def test_stopped_schedule_owner_does_not_discard_workbench_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            available = {}
            saves = []
            installed = {"miyoushe-sign": {}, "genshin-redeem": {}}
            store = Store(temp, available.get, lambda: installed)
            available["miyoushe-sign"] = {"sign_schedule_save_v1": saves.append}
            with self.assertRaisesRegex(ModuleError, "请先启动原神兑换码"):
                store.save_settings(dict(store.settings(), auto_sign=False, scan_at="18:30"))
            self.assertEqual(saves, [])
            self.assertEqual(store.settings()["scan_at"], "")
            with self.assertRaisesRegex(ModuleError, "请先启动原神兑换码"):
                store.save_settings(dict(store.settings(), timezone="Asia/Taipei"))
            self.assertEqual(store.settings()["timezone"], "Asia/Shanghai")
            available["genshin-redeem"] = {"scan_schedule_save_v1": saves.append}
            store.save_settings(dict(store.settings(), scan_at="18:30"))
            self.assertEqual(saves[0]["scan_at"], "18:30")

    def test_late_sign_jitter_leaves_time_for_the_autonomous_poll(self):
        sign = load_plugin("miyoushe-sign", "test_sign_midnight_window")
        day = date(2026, 12, 1)
        retry_id = next(str(n) for n in range(120) if offset(str(n), day, 120) > 1)
        with tempfile.TemporaryDirectory() as temp:
            data = sign.Store(Path(temp), list, dict, lambda _: None, str, lambda *_: "")
            data.retry_id = retry_id
            settings = {"timezone": "Asia/Shanghai", "sign_at": "23:59", "sign_jitter_minutes": 120}
            target = sign.Schedule(data).due(settings, day)
            self.assertEqual(target, datetime(2026, 12, 1, 23, 59, 30, tzinfo=ZoneInfo("Asia/Shanghai")))
            self.assertLess(target + timedelta(seconds=10),
                            datetime(2026, 12, 2, tzinfo=target.tzinfo))

    def test_plugin_owned_settings_migrate_and_keep_daily_claim_on_restart(self):
        redeem = load_plugin("genshin-redeem", "test_owned_scan")
        sign = load_plugin("miyoushe-sign", "test_owned_sign")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            plugins = {}
            workbench = Store(root / "automation-workspace", plugins.get)
            workbench.save_settings(dict(workbench.settings(), scan_at="18:30", github_codes=True,
                                         sign_at="09:15", sign_jitter_minutes=61, timezone="Asia/Taipei"))
            day = date(2026, 11, 29)
            legacy_due = datetime(2026, 11, 29, 9, 15, tzinfo=TZ) + timedelta(
                minutes=offset(workbench.device["id"], day, 61))
            with workbench.connection() as db:
                db.execute("INSERT INTO settings VALUES ('last_daily_scan', ?)", (json.dumps(day.isoformat()),))
            calls = []
            account = dict(accounts=lambda: [], masked=lambda uid: uid, role_label=lambda *_: "",
                           api=SimpleNamespace(GAMES={}, APIError=RuntimeError,
                                               redeem_supported=lambda role: False))

            def create(plugin, name):
                with patch.object(plugin, "attach_scheduler", side_effect=lambda ctx, addon, key, run, interval:
                                  (scheduled.update({key: run}), addon)[1]):
                    return plugin.create(SimpleNamespace(data=root / name, require=lambda _: account,
                                                         optional=lambda _: None)).exports

            scheduled = {}
            plugins.update({"genshin-redeem": create(redeem, "genshin-redeem"),
                            "miyoushe-sign": create(sign, "miyoushe-sign")})
            scan_api, sign_api = plugins["genshin-redeem"], plugins["miyoushe-sign"]
            config = workbench.settings()
            self.assertEqual(sign_api["sign_schedule_due_v2"](day), legacy_due)
            self.assertEqual(sign_api["sign_schedule_config_v1"]()["sign_jitter_minutes"], 61)
            self.assertTrue(scan_api["scan_schedule_config_v1"]()["github_codes"])
            self.assertEqual({config["sign_timezone"], config["scan_timezone"]}, {"Asia/Taipei"})
            workbench.save_settings(dict(config, scan_at="18:45"))
            self.assertEqual(scan_api["scan_schedule_config_v1"]()["scan_at"], "18:45")

            zone = ZoneInfo(config["timezone"])
            due = datetime(2026, 11, 30, 18, 45, tzinfo=zone)
            self.assertEqual(scan_api["scan_schedule_plan_v1"](due - timedelta(days=1), 0)[1], due)

            class Clock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return due.astimezone(tz) + timedelta(minutes=5)

            with patch.object(sys.modules[redeem.Schedule.__module__], "datetime", Clock), \
                    patch.object(redeem, "scan", side_effect=lambda *args: calls.append(args)):
                with patch.object(redeem, "scan", side_effect=SystemExit):
                    with self.assertRaises(SystemExit):
                        scheduled["genshin-redeem"]()
                scheduled["genshin-redeem"]()
                with workbench.connection() as db:
                    db.execute("UPDATE settings SET value=? WHERE key='schedule'", (json.dumps({"timezone": "UTC"}),))
                restarted = create(redeem, "genshin-redeem")
                self.assertEqual(restarted["scan_schedule_config_v1"]()["timezone"], "Asia/Taipei")
                self.assertEqual(create(sign, "miyoushe-sign")["sign_schedule_config_v1"]()["timezone"], "Asia/Taipei")
                scheduled["genshin-redeem"]()
                self.assertEqual(len(calls), 1)
                with workbench.connection() as db:
                    self.assertEqual(db.execute("SELECT value FROM settings WHERE key='last_daily_scan'").fetchone()[0],
                                     json.dumps(day.isoformat()))
                restarted["scan_now_v1"]()
                self.assertEqual(len(calls), 2)
            with patch.object(sign, "run_check") as run_check:
                sign_api["check_now_v1"](day.isoformat())
                self.assertEqual(run_check.call_args.args[-1], day.isoformat())

    def test_sign_symmetric_jitter_restart_zero_and_day_bounds(self):
        sign = load_plugin("miyoushe-sign", "test_sign_jitter_bounds")
        day = date(2026, 11, 29)
        with tempfile.TemporaryDirectory() as temp:
            def new_store():
                return sign.Store(Path(temp), list, dict, lambda _: None, str, lambda *_: "")
            store = new_store()
            schedule = sign.Schedule(store)
            config = {"timezone": "Asia/Shanghai", "sign_at": "09:30", "sign_jitter_minutes": 120}
            baseline = datetime(2026, 11, 29, 9, 30, tzinfo=TZ)
            self.assertEqual(schedule.due(config, day),
                             baseline + timedelta(minutes=offset(store.retry_id, day, 120)))
            self.assertEqual(schedule.due(config, day), sign.Schedule(new_store()).due(config, day))
            seen = []
            for number in range(40):
                store.retry_id = str(number)
                due = schedule.due(config, day)
                seen.append((due - baseline).total_seconds())
                for hour in ("00:00", "23:59"):
                    bounded = schedule.due(dict(config, sign_at=hour), day)
                    self.assertEqual(bounded.date(), day)
                self.assertEqual(schedule.due(dict(config, sign_jitter_minutes=0), day), baseline)
            self.assertLess(min(seen), 0)
            self.assertGreater(max(seen), 0)
            self.assertLessEqual(max(map(abs, seen)), 120 * 60)

    def test_timezone_migration_preserves_existing_interval_cursor(self):
        redeem = load_plugin("genshin-redeem", "test_scan_interval_migration")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = Store(root / "automation-workspace", lambda _: None)
            workspace.save_settings(workspace.settings() | {"timezone": "UTC", "scan_minutes": 60})
            directory = root / "genshin-redeem"
            store = redeem.Store(directory, {})
            schedule = redeem.Schedule(store)
            config = {"auto_redeem": True, "github_codes": False, "scan_minutes": 20, "scan_at": ""}
            now = datetime(2026, 11, 29, 18, tzinfo=TZ)
            with store.connection() as db:
                db.execute("INSERT INTO scan_schedule VALUES (1, ?, '')", (json.dumps(config),))
                db.execute("INSERT INTO scan_interval VALUES (1, ?, ?)",
                           (json.dumps(config, sort_keys=True), now.timestamp() + 600))
            schedule.migrate(directory)
            self.assertEqual(schedule.config(), config | {"timezone": "UTC"})
            self.assertEqual(schedule.plan(now, 100), (700, None))

    @patch.dict("module_runtime.MINIMUM_START_VERSIONS", clear=True)
    def test_workbench_new_api_and_legacy_payload_preserve_setting(self):
        with tempfile.TemporaryDirectory() as temp:
            app = create_app(temp, ROOT / "catalog")
            hub = app.extensions["taskdock"]
            try:
                hub.install("local", "automation-workspace", "1.2.3")
                hub.change("automation-workspace", "start")
                store, _ = hub.active["automation-workspace"].wsgi.extensions["workspace"]
                client = app.test_client()
                prefix = "/m/automation-workspace/"
                import re
                token = re.search(rb'name="local-token" content="([^"]+)"', client.get(prefix).data)[1].decode()
                auth = {"X-Local-Token": token}
                config = dict(store.settings(), sign_jitter_minutes=120)
                self.assertEqual(client.post(prefix + "api/settings", json=config, headers=auth).status_code, 200)
                for invalid in (-1, 121, True, "30", 1.5):
                    self.assertEqual(client.post(prefix + "api/settings",
                        json=dict(config, sign_jitter_minutes=invalid), headers=auth).status_code, 400)
                del config["sign_jitter_minutes"]
                self.assertEqual(client.post(prefix + "api/settings", json=config, headers=auth).status_code, 200)
                self.assertEqual(store.settings()["sign_jitter_minutes"], 120)
            finally:
                hub.close()

    def test_skland_settings_legacy_roundtrip_and_seed_persistence(self):
        with tempfile.TemporaryDirectory() as temp:
            service = Service(context(temp))
            legacy = {key: value for key, value in DEFAULTS.items() if key != "jitter_minutes"}
            with service.store.connection() as db:
                db.execute("INSERT OR REPLACE INTO config VALUES (1,?)", (json.dumps(legacy),))
            self.assertEqual(service.store.settings()["jitter_minutes"], 30)
            client = sign_app(service).test_client()
            auth = headers(client)
            config = dict(DEFAULTS, jitter_minutes=120)
            self.assertEqual(client.post("/api/settings", json=config, headers=auth).status_code, 200)
            self.assertEqual(client.post("/api/settings", json=legacy, headers=auth).status_code, 200)
            for invalid in (-1, 121, True, "30", 1.5):
                self.assertEqual(client.post("/api/settings",
                    json=dict(config, jitter_minutes=invalid), headers=auth).status_code, 400)
            reopened = Service(context(temp))
            self.assertEqual(reopened.store.settings()["jitter_minutes"], 120)
            with reopened.store.connection() as db:
                original = json.loads(db.execute("SELECT value FROM config WHERE id=1").fetchone()[0])
            self.assertNotIn("jitter_minutes", original)
            self.assertEqual(set(original), set(legacy))
            self.assertEqual(reopened.store.schedule_id, service.store.schedule_id)
            now = datetime(2026, 11, 29, 1, tzinfo=TZ).timestamp()
            expected = datetime(2026, 11, 29, 8, tzinfo=TZ) + timedelta(
                minutes=offset(service.store.schedule_id, date(2026, 11, 29), 120))
            self.assertEqual(service.next_at(now), expected.timestamp())
            self.assertEqual(reopened.next_at(now), service.next_at(now))
            service.last_auto = "2026-11-29"
            self.assertEqual(datetime.fromtimestamp(service.next_at(now), TZ).date(), date(2026, 11, 30))
            for moment in ("00:00", "23:59"):
                service.last_auto = ""
                service.store.save_settings(dict(config, time=moment))
                self.assertEqual(datetime.fromtimestamp(service.next_at(now), TZ).date(), date(2026, 11, 29))
            service.store.save_settings(dict(config, jitter_minutes=0))
            self.assertEqual(service.next_at(now), datetime(2026, 11, 29, 8, tzinfo=TZ).timestamp())

    def test_skland_scheduled_jitter_guard_manual_and_restart_dedup(self):
        with tempfile.TemporaryDirectory() as temp:
            calls = []
            accounts = [dict(id="synthetic", name="测试账号", valid=True, roles=[ARK])]
            ctx = context(temp, accounts=accounts, attendance=lambda *args:
                          (calls.append(args), {"already": True, "data": {}})[1])
            service = Service(ctx)
            service.store.save_settings(dict(DEFAULTS, auto=True))
            now = datetime(2026, 11, 29, 1, tzinfo=TZ).timestamp()
            due = service.next_at(now)
            def tick(instance, at):
                waits = []
                instance.stopping.clear()
                def wait(_):
                    waits.append(1)
                    if len(waits) == 2:
                        instance.stopping.set()
                instance.wake = SimpleNamespace(wait=wait, clear=lambda: None)
                with patch.object(sys.modules[Service.__module__].time, "time", return_value=at):
                    instance.schedule()
                instance.stopping.clear()
            tick(service, due - 1)
            self.assertEqual(calls, [])
            with patch.object(sys.modules[Service.__module__].time, "time", return_value=due - 1), \
                    patch.object(service, "next_at", return_value=due):
                with service.update_guard(10) as reason:
                    self.assertIn("保护窗口", reason)
            tick(service, due)
            self.assertEqual(len(calls), 1)
            tick(Service(ctx), due + 1)
            self.assertEqual(len(calls), 1)
            service.run(now=due - 3600)
            self.assertEqual(len(calls), 1)
            service.run(now=datetime(2026, 11, 30, 0, tzinfo=TZ).timestamp())
            self.assertEqual(len(calls), 2)

    def test_skland_old_package_rollback_keeps_compatible_settings(self):
        with tempfile.TemporaryDirectory() as temp:
            hub = Hub(temp, ROOT / "catalog")
            try:
                hub.install("local", "skland-account", "1.0.2")
                hub.change("skland-account", "start")
                hub.install("local", "skland-sign", "1.0.1")
                hub.change("skland-sign", "start")
                service = hub.active["skland-sign"].wsgi.extensions["skland_sign"]
                service.save_settings(dict(DEFAULTS, jitter_minutes=73))
                hub.install("local", "skland-sign", "1.0.0")
                old = hub.active["skland-sign"].wsgi.extensions["skland_sign"]
                self.assertNotIn("jitter_minutes", old.store.settings())
                old.save_settings(dict(old.store.settings(), time="09:15"))
                hub.install("local", "skland-sign", "1.0.1")
                current = hub.active["skland-sign"].wsgi.extensions["skland_sign"]
                self.assertEqual(current.store.settings()["jitter_minutes"], 73)
                self.assertEqual(current.store.settings()["time"], "09:15")
            finally:
                hub.close()
