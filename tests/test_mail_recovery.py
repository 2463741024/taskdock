import json
import re
import smtplib
import socket
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet

from module_runtime import Hub, ModuleError
from test_daily_aggregation import CONFIG, DailyMail, MailUncertain, Store, plugin, report
from test_runtime import ROOT


DAY = "2026-12-01"
TOMORROW = "2026-12-02"
LATE = int(datetime.fromisoformat(DAY + "T23:50:00+08:00").timestamp())


@patch.dict("module_runtime.MINIMUM_START_VERSIONS", clear=True)
class MailRecovery(unittest.TestCase):
    def test_quiet_hours_keep_daily_and_redemption_queued_until_open(self):
        with tempfile.TemporaryDirectory() as data:
            store = Store(Path(data), lambda _: None)
            policy = {"quiet_start": "22:00", "quiet_end": "07:00"}
            store.save_mail(plugin.notifications.smtp_settings({**CONFIG, "delivery": policy}))
            store.enqueue_report(1, "fixture")
            daily = DailyMail(store)
            delivery = Mock(return_value={})
            with patch("smtplib.SMTP_SSL") as smtp:
                smtp.side_effect = lambda *_args, **_kwargs: Mock(send_message=delivery)
                with patch.object(plugin.notifications.time, "time", return_value=LATE):
                    daily.send_reports(DAY, [report("fixture")])
                    plugin.notifications.send_redemption_mail(store)
                delivery.assert_not_called()
                opened = datetime.fromisoformat(TOMORROW + "T07:00:00+08:00").timestamp()
                with patch.object(plugin.notifications.time, "time", return_value=opened):
                    for _ in range(2):
                        daily.send_reports(TOMORROW, [])
                        plugin.notifications.send_redemption_mail(store)
                self.assertEqual(delivery.call_count, 2,
                                 [call.args[0]["Subject"] for call in delivery.call_args_list])

    def test_daily_priority_suppresses_routine_report_but_delivers_late_exception(self):
        with tempfile.TemporaryDirectory() as data:
            store = Store(Path(data), lambda _: None)
            store.save_mail(plugin.notifications.smtp_settings({
                **CONFIG, "delivery": {"events": {"signin.daily": "important"}},
            }))
            daily = DailyMail(store)
            with patch("smtplib.SMTP_SSL") as smtp:
                connection = smtp.return_value
                connection.send_message.return_value = {}
                daily.send_reports(DAY, [report("first")])
                connection.send_message.assert_not_called()
                failure = report("late")
                failure["items"][0]["status"] = "失败"
                daily.send_reports(DAY, [report("first"), failure])
                connection.send_message.assert_called_once()

    def test_opt_in_html_daily_escapes_business_text_and_keeps_plain_alternative(self):
        with tempfile.TemporaryDirectory() as data:
            store = Store(Path(data), lambda _: None)
            settings = plugin.notifications.smtp_settings({**CONFIG, "daily_format": "html"})
            store.save_mail(settings)
            source = report("fixture")
            source["items"][0]["game"] = "<script>fixture</script>"
            with patch("smtplib.SMTP_SSL") as smtp:
                connection = smtp.return_value
                connection.send_message.return_value = {}
                DailyMail(store).send_reports(DAY, [source])
                message = connection.send_message.call_args.args[0]
                self.assertIn("<script>fixture</script>", message.get_body(("plain",)).get_content())
                html = message.get_body(("html",)).get_content()
                self.assertIn("&lt;script&gt;fixture&lt;/script&gt;", html)
                self.assertNotIn("<script>", html)

    def test_recipient_settings_normalize_and_preserve_legacy_contract(self):
        settings = plugin.notifications.smtp_settings
        legacy = settings(CONFIG)
        self.assertEqual(legacy["recipient"], CONFIG["recipient"])
        self.assertNotIn("recipients", legacy)
        names = ["test@example.invalid", "second@example.invalid", "third@example.invalid", "last@example.invalid"]
        config = settings({**CONFIG, "recipient": "test@example.invalid；second@example.invalid\n"
                          "third@example.invalid，test@EXAMPLE.invalid; last@example.invalid"})
        self.assertEqual(config["recipients"], names)
        self.assertEqual(config["recipient"], names[0])
        self.assertEqual(settings({**CONFIG, "port": 587}, config)["recipients"], names)
        self.assertNotIn("recipients", settings({**CONFIG, "recipients": [names[0]]}, config))
        for invalid in ("", "not-an-address", "a@example.invalid\nBcc:x@example.invalid",
                        "a@example.invalid\x00", "Name <a@example.invalid>", "a@bad..invalid",
                        [f"r{i}@example.invalid" for i in range(21)]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                settings({**CONFIG, "recipients": invalid})

    def test_migrated_bad_recipient_is_quarantined_and_config_error_stops_batch(self):
        legacy = self.directory / "automation-workspace"
        target = self.directory / "mail-delivery"
        legacy.mkdir(parents=True)
        old_key = Fernet.generate_key()
        (legacy / "master.key").write_bytes(old_key)

        valid = "fixture-valid@example.invalid"
        invalid = "fixture-invalid"
        config = {
            "enabled": True,
            "redeem_enabled": True,
            "host": "smtp.fixture.invalid",
            "security": "tls",
            "port": 465,
            "username": "fixture-account",
            "password": "fixture-password",
            "sender": "fixture-sender@example.invalid",
            "recipient": valid,
            "recipients": [valid, invalid],
        }
        with closing(sqlite3.connect(legacy / "miyoushe.sqlite3")) as old, old:
            old.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            old.execute(
                "INSERT INTO settings VALUES ('smtp', ?)",
                (Fernet(old_key).encrypt(json.dumps(config).encode()).decode(),),
            )

        store = Store(target, self.notes.append)
        self.assertEqual(store.mail(), config)
        store.enqueue_report(1, "fixture-code-1")

        connection = Mock()
        connection.getreply.return_value = (250, b"ok")
        connection.send_message.return_value = {}
        with patch("smtplib.SMTP_SSL", return_value=connection), patch.object(
                plugin.notifications.time, "time", return_value=LATE):
            DailyMail(store).send_reports(DAY, [report("base")])
            plugin.notifications.send_redemption_mail(store)

        self.assertEqual(connection.send_message.call_count, 2)
        for call in connection.send_message.call_args_list:
            self.assertEqual(call.kwargs["to_addrs"], [valid])

        store.queue_daily(
            DAY,
            [report("base"), report("late-a"), report("late-b")],
            LATE,
        )
        store.enqueue_report(2, "fixture-code-2")
        store.save_mail({**config, "security": "invalid"})

        with patch("smtplib.SMTP_SSL") as tls, patch("smtplib.SMTP") as plain, \
                patch.object(plugin.notifications, "send_mail",
                             wraps=plugin.notifications.send_mail) as attempts, \
                patch.object(plugin.notifications.time, "time", return_value=LATE):
            DailyMail(store).send_reports(
                DAY,
                [report("base"), report("late-a"), report("late-b")],
            )
            plugin.notifications.send_redemption_mail(store)

        tls.assert_not_called()
        plain.assert_not_called()
        self.assertEqual(attempts.call_count, 2)
        self.assertEqual(
            sum("签到结果" in call.args[1] for call in attempts.call_args_list), 1)
        self.assertEqual(
            sum("兑换码" in call.args[1] for call in attempts.call_args_list), 1)

        with store.connection() as db:
            supplements = dict(db.execute(
                "SELECT ident, state FROM signin_delivery "
                "WHERE day=? AND ident<>'main'", (DAY,)))
            redemptions = dict(db.execute(
                "SELECT id, delivery_state FROM redemption_update ORDER BY id"))
        self.assertEqual(sorted(supplements.values()), ["failed", "queued"])
        self.assertEqual(redemptions, {1: "sent", 2: "failed"})
        persisted = store.mail()
        self.assertEqual(persisted["recipient"], valid)
        self.assertNotIn("recipients", persisted)

        notes = "\n".join(self.notes)
        self.assertIn("收件地址", notes)
        self.assertTrue(
            any(word in notes for word in ("邮件设置", "重新保存", "修正")),
            notes,
        )
        for private in (
            config["host"], config["username"], config["password"],
            config["sender"], valid, invalid,
        ):
            self.assertNotIn(private, notes)

    def test_cleanup_writeback_persists_only_when_snapshot_is_unchanged(self):
        store = self.open()
        store.save_mail({**CONFIG, "recipients": [CONFIG["recipient"], "not-an-address"]})
        cleaned = store.delivery_mail()
        self.assertEqual(cleaned["recipient"], CONFIG["recipient"])
        self.assertNotIn("recipients", cleaned)
        self.assertEqual(store.mail(), cleaned)

    def test_cleanup_writeback_does_not_overwrite_concurrent_user_save(self):
        store = self.open()
        store.save_mail({**CONFIG, "recipients": [CONFIG["recipient"], "not-an-address"]})
        updated = plugin.notifications.smtp_settings({
            **CONFIG, "username": "fixture-user", "recipients": ["fresh@example.invalid"],
        })
        original_note = store.note

        def racing_note(message):
            # The workbench log write is the observed race window: the user saves
            # a new SMTP config after the cleanup snapshot was read.
            original_note(message)
            store.save_mail(updated)

        store.note = racing_note
        self.assertEqual(store.delivery_mail(), updated)
        self.assertEqual(store.mail(), updated)
        self.assertEqual(store.mail()["username"], "fixture-user")

    def test_real_envelope_for_multi_recipient_and_partial_or_total_refusal(self):
        recipients = ["first@example.invalid", "second@example.invalid"]
        for rejected in (0, 1, 2):
            with self.subTest(rejected=rejected):
                client = smtplib.SMTP(local_hostname="taskdock.test")
                client.connect = Mock(return_value=(220, b"ready"))
                client.helo_resp = b"ready"
                commands, recipients_seen, bodies = [], [], []

                def send(value):
                    if isinstance(value, bytes):
                        commands.append("body")
                        bodies.append(value)
                    else:
                        commands.append(value.split(None, 1)[0].lower())
                        if commands[-1] == "rcpt":
                            recipients_seen.append(value.partition("<")[2].partition(">")[0])

                def reply():
                    command = commands[-1]
                    if command == "rcpt" and len(recipients_seen) > len(recipients) - rejected:
                        return 550, b"private recipient information"
                    return (354 if command == "data" else 250, b"ok")

                client.send, client.getreply = send, reply
                config = {**CONFIG, "recipient": recipients[0], "recipients": recipients}
                with patch("smtplib.SMTP_SSL", return_value=client):
                    if rejected:
                        with self.assertRaises(ValueError) as failure:
                            plugin.notifications.send_mail(config, "subject", "body")
                        self.assertEqual(isinstance(failure.exception, MailUncertain), rejected == 1)
                        self.assertNotIn("private", str(failure.exception))
                        if rejected == 1:
                            self.assertIn("1/2", str(failure.exception))
                    else:
                        self.assertIsNone(plugin.notifications.send_mail(config, "subject", "body"))
                self.assertEqual(recipients_seen, recipients)
                self.assertEqual(len(bodies), int(rejected < 2))
                if bodies:
                    self.assertIn(b"To: undisclosed-recipients:;", bodies[0])
                    for address in recipients:
                        self.assertNotIn(address.encode(), bodies[0])

    def test_smtp_disconnect_on_each_side_of_data_acceptance(self):
        # Run the stdlib envelope and message serialization against scripted replies.
        for stage in ("mail", "rcpt", "data", "body"):
            with self.subTest(stage=stage):
                client = smtplib.SMTP(local_hostname="taskdock.test")
                client.connect = Mock(return_value=(220, b"ready"))
                client.helo_resp = b"ready"
                commands = []
                def send(value):
                    prefix = value.split(None, 1)[0]
                    commands.append(prefix.lower() if isinstance(prefix, str) else "body")
                def reply():
                    command = commands[-1]
                    if command == stage:
                        raise smtplib.SMTPServerDisconnected()
                    return (354 if command == "data" else 250, b"ok")
                client.send = send
                client.getreply = reply
                with patch("smtplib.SMTP_SSL", return_value=client):
                    with self.assertRaises(ValueError) as failure:
                        plugin.notifications.send_mail(CONFIG, "subject", "body")
                self.assertEqual(isinstance(failure.exception, MailUncertain), stage == "body")

    def test_invalid_encryption_fails_before_any_connection(self):
        with patch("smtplib.SMTP") as smtp, patch("smtplib.SMTP_SSL") as tls:
            for value in ("ssl", "TLS", "", None, []):
                with self.subTest(value=value), self.assertRaises(plugin.notifications.MailRejected):
                    plugin.notifications.send_mail({**CONFIG, "security": value}, "subject", "body")
            config = dict(CONFIG)
            del config["security"]
            with self.assertRaises(plugin.notifications.MailRejected):
                plugin.notifications.send_mail(config, "subject", "body")
            smtp.assert_not_called()
            tls.assert_not_called()

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.notes = []

    def open(self):
        return Store(self.directory, self.notes.append)

    def test_result_write_retry_never_resubmits_after_lock_or_late_exception(self):
        for daily in (True, False):
            for committed in (False, True):
                with self.subTest(daily=daily, committed=committed), tempfile.TemporaryDirectory() as temp:
                    store = Store(Path(temp), self.notes.append)
                    store.save_mail(CONFIG)
                    if daily:
                        deliver = lambda: DailyMail(store).send_reports(DAY, [report("first")])
                        query = "SELECT state, attempts FROM signin_delivery"
                    else:
                        store.enqueue_report(1, "fixture")
                        deliver = lambda: plugin.notifications.send_redemption_mail(store)
                        query = "SELECT delivery_state, attempts FROM redemption_update"
                    original = store._finish

                    def fail_once(*args):
                        if writer.call_count == 1:
                            if committed:
                                original(*args)
                            raise sqlite3.OperationalError("locked")
                        return original(*args)

                    with patch.object(store, "_finish", side_effect=fail_once) as writer, \
                            patch.object(plugin.notifications, "send_mail") as smtp:
                        deliver()
                        store.maintain(int(plugin.time.time()))
                        deliver()
                        smtp.assert_called_once()
                        self.assertEqual(writer.call_count, 2)
                    with store.connection() as db:
                        self.assertEqual(db.execute(query).fetchone(), ("sent", 1))

    @patch("time.time", return_value=LATE)
    def test_locked_results_recover_before_supplement_or_become_uncertain_on_restart(self, clock):
        for restart in (False, True):
            with self.subTest(restart=restart), tempfile.TemporaryDirectory() as temp:
                store = Store(Path(temp), self.notes.append)
                store.save_mail(CONFIG)
                store.enqueue_report(1, "fixture")
                reports = [report("first"), report("late")]
                with patch.object(plugin.notifications, "send_mail") as smtp:
                    with patch.object(store, "finish_daily", side_effect=sqlite3.OperationalError()) as daily, \
                            patch.object(store, "finish_code_mail", side_effect=sqlite3.OperationalError()):
                        DailyMail(store).send_reports(DAY, reports[:1])
                        self.assertLessEqual(daily.call_count, 3)
                        plugin.notifications.send_redemption_mail(store)
                        DailyMail(store).send_reports(DAY, reports)
                        store.maintain(LATE)
                        self.assertEqual(smtp.call_count, 2)
                        with store.connection() as db:
                            self.assertEqual(dict(db.execute("SELECT ident,state FROM signin_delivery")),
                                             {"main": "sending", "late": "queued"})
                    if restart:
                        store = Store(Path(temp), self.notes.append)
                    store.maintain(LATE + 10)
                    expected = "uncertain" if restart else "sent"
                    with store.connection() as db:
                        self.assertEqual(db.execute("SELECT delivery_state,sent FROM redemption_update").fetchone(),
                                         (expected, int(not restart)))
                        self.assertEqual(dict(db.execute("SELECT ident,state FROM signin_delivery")),
                                         {"main": expected, "late": "queued"})
                    for _ in range(2):
                        DailyMail(store).send_reports(DAY, reports)
                        plugin.notifications.send_redemption_mail(store)
                    self.assertEqual(smtp.call_count, 3)
                    self.assertIn("first", smtp.call_args_list[0].args[2])
                    self.assertEqual("fixture", smtp.call_args_list[1].args[2])
                    self.assertIn("late", smtp.call_args_list[2].args[2])
                    self.assertNotIn("first", smtp.call_args_list[2].args[2])

    def addon(self, providers=None):
        context = SimpleNamespace(data=self.directory, optional_all=lambda _: providers or {},
                                  optional={"workspace.activity.v1": self.notes.append}.get)
        addon = plugin.create(context)
        addon.exports["save_mail"](CONFIG)
        return addon

    def test_smtp_permanent_rejection_is_not_retried(self):
        addon = self.addon()
        notify = addon.capabilities["notification.mail.v3"]
        addresses = [CONFIG["recipient"], "second@example.invalid"]
        private = b"private@example.invalid"
        for codes, expected in [([450, 451], "retry"), ([550, 551], "failed"), ([450, 550], "failed")]:
            with self.subTest(codes=codes), patch("smtplib.SMTP_SSL") as smtp:
                smtp.return_value.send_message.side_effect = smtplib.SMTPRecipientsRefused(
                    {addr: (code, private) for addr, code in zip(addresses, codes)})
                self.assertEqual(notify("subject", "body", recipients=addresses), expected)
        store = self.open()
        store.enqueue_report(1, "private")
        with patch("smtplib.SMTP_SSL") as smtp, patch.object(plugin.time, "time", return_value=LATE) as clock:
            smtp.return_value.send_message.side_effect = smtplib.SMTPDataError(554, private)
            for _ in range(2):
                DailyMail(store).send_reports(DAY, [report("private")])
                addon.exports["send_codes"]()
                clock.return_value += 1800
            self.assertEqual(smtp.return_value.send_message.call_count, 2)
            self.assertEqual(addon.capabilities["notification.mail.event.v1"](
                "game-updates.release", "subject", "body"), "failed")
            with self.assertRaises(ValueError) as error:
                addon.exports["send"](CONFIG, "subject", "body")
            self.assertNotIn("private", str(error.exception))
            self.assertIn("554", str(error.exception))
        with store.connection() as db:
            self.assertEqual(db.execute("SELECT state FROM signin_delivery").fetchone(), ("failed",))
            self.assertEqual(db.execute("SELECT delivery_state FROM redemption_update").fetchone(), ("failed",))
        self.assertNotIn("private", str(self.notes))

    def test_authentication_stops_daily_previous_and_code_work(self):
        for code, state in ((454, "retry"), (535, "failed"), (534, "failed")):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as tmp:
                self.directory = Path(tmp)
                provider = Mock(return_value=report("today"))
                addon = self.addon({"key": provider})
                addon.exports["save_mail"]({**CONFIG, "username": "fixture"})
                store = self.open()
                store.collection_rollover(DAY, ["key"], LATE)
                store.queue_daily(DAY, [report("private")], LATE)
                store.enqueue_report(1, "private")
                with patch("smtplib.SMTP_SSL") as smtp, patch.object(plugin.time, "time", return_value=LATE):
                    error = smtplib.SMTPResponseException if code == 534 else smtplib.SMTPAuthenticationError
                    smtp.return_value.login.side_effect = error(code, b"private")
                    self.assertEqual(addon.exports["daily_reports"](TOMORROW), "auth_failed")
                    self.assertEqual(provider.call_count, 1)
                    self.assertEqual(smtp.call_count, 1)
                    self.assertEqual(addon.exports["send_codes"](), "auth_failed")
                    self.assertEqual(smtp.call_count, 2)
                    smtp.return_value.send_message.assert_not_called()
                with store.connection() as db:
                    self.assertEqual(dict(db.execute("SELECT day,state FROM signin_delivery")),
                                     {DAY: "queued", TOMORROW: state})
                    self.assertEqual(db.execute("SELECT delivery_state FROM redemption_update").fetchone(), (state,))
                self.assertNotIn("private", str(self.notes))

    def test_auth_failure_survives_unavailable_queue_writer(self):
        addon = self.addon()
        self.open().enqueue_report(1, "body")
        with patch.object(plugin.notifications, "send_mail",
                          side_effect=plugin.notifications.MailRejected(code=535, auth=True)), \
                patch.object(Store, "finish_code_mail", side_effect=sqlite3.OperationalError("sensitive")), \
                self.assertLogs(level="WARNING") as logs:
            self.assertEqual(addon.exports["send_codes"](), "auth_failed")
        self.assertNotIn("sensitive", str(logs.output))
        self.assertIsNone(self.open().claim_code_mail(LATE))

    def test_previous_plugin_can_queue_after_stop_and_reupgrade_keeps_budget(self):
        addon = self.addon()
        store = self.open()
        store.queue_daily(DAY, [report("first")], LATE)
        store.claim_daily(DAY, LATE)
        store.finish_daily(DAY, "main", "retry", now=LATE + 5)
        addon.stop()
        with closing(Hub(self.directory / "old", ROOT / "catalog")) as hub:
            hub.install("local", "mail-delivery", "1.3.13")
            old = hub.load_package(hub.installed()["mail-delivery"], "test_old_mail")
            self.addCleanup(hub.unload, "test_old_mail")
            legacy = old.Store(self.directory, lambda _: None)
            legacy.queue_daily(TOMORROW, [report("new")], LATE + 10)
            legacy.enqueue_report(8, "queued")
        with patch.object(plugin.time, "time", return_value=LATE + 15):
            restored = self.open()
        self.assertEqual(restored.claim_code_mail(LATE + 20), (8, "queued"))
        self.assertIsNone(restored.claim_daily(DAY, LATE + 1804))
        self.assertEqual(restored.claim_daily(DAY, LATE + 1805)[1], "main")
        self.assertEqual(restored.claim_daily(TOMORROW, LATE + 1805)[0], TOMORROW)
        with restored.connection() as db:
            self.assertEqual(db.execute("SELECT attempts,created_at FROM signin_delivery WHERE day=?",
                                        (DAY,)).fetchone(), (2, LATE))

    def test_auth_refusal_cannot_be_hidden_by_mechanism_fallback(self):
        for code in (454, 535):
            with self.subTest(code=code):
                sock = Mock()
                sock.recv.side_effect = [b"220 ready\r\n", b"250-test\r\n250 AUTH PLAIN LOGIN\r\n",
                                         f"{code} private\r\n".encode(), b"235 ok\r\n"]
                commands = []

                def write(data):
                    commands.append(bytes(data).split(None, 1)[0])
                    return len(data)

                sock.send.side_effect = write
                with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, 1, 6, "", ("127.0.0.1", 465))]), \
                        patch("socket.socket", return_value=sock), patch("ssl.create_default_context") as tls:
                    tls.return_value.wrap_socket.return_value = sock
                    with self.assertRaises(plugin.notifications.MailRejected) as failed:
                        plugin.notifications.send_mail({**CONFIG, "username": "fixture"}, "subject", "body")
                self.assertEqual(commands, [b"ehlo", b"AUTH"])
                self.assertTrue(failed.exception.auth)
                self.assertEqual(failed.exception.code, code)
                self.assertEqual(failed.exception.retryable, code == 454)
                self.assertNotIn("private", str(failed.exception))

    def test_mail_retry_backoff_ttl_and_terminal_cleanup(self):
        store = self.open()
        store.queue_daily(DAY, [report("first")], LATE)
        store.enqueue_report(1, "first", now=LATE)
        now = LATE
        for attempt, delay in enumerate((1800, 3600, 7200, 14400, 0), 1):
            self.assertIsNotNone(store.claim_daily(DAY, now))
            self.assertEqual(store.claim_code_mail(now), (1, "first"))
            self.assertIsNone(store.claim_daily(DAY, now))
            self.assertIsNone(store.claim_code_mail(now))
            store.finish_daily(DAY, "main", "retry", now=now)
            store.finish_code_mail(1, "retry", now=now)
            store.finish_daily(DAY, "main", "sent")
            store.finish_code_mail(1)
            with store.connection() as db:
                expected = ("retry" if delay else "failed", attempt, now + delay if delay else 0)
                self.assertEqual(db.execute("SELECT state,attempts,next_attempt_at FROM signin_delivery").fetchone(),
                                 expected)
                self.assertEqual(db.execute("SELECT delivery_state,attempts,next_attempt_at FROM redemption_update"
                                            ).fetchone(), expected)
                self.assertIsNone(db.execute("SELECT day FROM daily_mail").fetchone())
            now += delay
            if delay:
                store = self.open()
                self.assertIsNone(store.claim_daily(DAY, now - 1))
                self.assertIsNone(store.claim_code_mail(now - 1))
        store.queue_daily(DAY, [report("late")], now)
        self.assertEqual(store.claim_daily(DAY, now)[1], "late")
        store.finish_daily(DAY, "late", "sent", now=now)
        store.queue_daily(TOMORROW, [report("second")], now)
        store.enqueue_report(2, "second", now=now)
        expiry = now + 48 * 3600
        store.queue_daily(TOMORROW, [report("extra")], expiry - 10)
        self.assertEqual(store.claim_daily(TOMORROW, expiry)[1], "extra")
        self.assertIsNone(store.claim_code_mail(expiry))
        store.finish_daily(TOMORROW, "extra", "uncertain", now=expiry)
        after = expiry + 30 * 86400
        self.assertIsNone(store.claim_daily(TOMORROW, after))
        self.assertIsNone(store.claim_code_mail(after))
        store.enqueue_report(2, "duplicate", now=after)
        store.queue_daily(TOMORROW, [report("second"), report("extra")], after)
        with store.connection() as db:
            self.assertEqual(list(db.execute("SELECT state,content FROM signin_delivery ORDER BY rowid")),
                             [("failed", ""), ("sent", ""), ("expired", ""), ("uncertain", "")])
            self.assertEqual(list(db.execute("SELECT delivery_state,report FROM redemption_update ORDER BY id")),
                             [("failed", ""), ("expired", "")])

    def test_mail_reservation_quiesce_and_unlocked_smtp(self):
        addon = self.addon({"key": lambda _: report("first")})
        store = self.open()
        store.enqueue_report(1, "code")
        store.queue_daily(DAY, [report("first")], LATE)
        store.queue_daily(DAY, [report("late")], LATE)
        calls = []
        def sending(*args):
            with addon.update_guard(0) as reason:
                calls.append(bool(reason))
            with store.connection() as db:
                db.execute("BEGIN IMMEDIATE")
        operations = [(addon.exports["send"], (CONFIG, "subject", "body")),
                      (addon.exports["send_codes"], ()), (addon.exports["daily_reports"], (DAY,))]
        operations.extend((addon.capabilities["notification.mail." + key], ("subject", "body"))
                          for key in ("v1", "v2", "v3"))
        operations.append((addon.capabilities["notification.mail.event.v1"],
                           ("game-updates.release", "subject", "body")))
        with patch.object(plugin.notifications, "send_mail", side_effect=sending), \
                patch.object(plugin.time, "time", return_value=LATE):
            with addon.update_guard(0) as reason:
                self.assertFalse(reason)
                for operation, args in operations:
                    with self.assertRaises(ModuleError):
                        operation(*args)
            for operation, args in operations:
                if operation == addon.exports["daily_reports"]:
                    continue
                operation(*args)
            def last(*args):
                sending(*args)
                addon.quiesce()
            with patch.object(plugin.notifications, "send_mail", side_effect=last):
                addon.exports["daily_reports"](DAY)
            self.assertEqual(calls, [True] * len(operations))
            with store.connection() as db:
                self.assertEqual(dict(db.execute("SELECT ident,state FROM signin_delivery")),
                                 {"main": "sent", "late": "queued"})
            with self.assertRaises(ModuleError):
                addon.exports["send_codes"]()

    def test_daily_smtp_does_not_hold_a_process_lock(self):
        store = self.open()
        store.save_mail(CONFIG)
        daily = DailyMail(store)
        observed = []
        def sending(*args):
            observed.append(bool(getattr(daily, "lock", None) and daily.lock.locked()))
        with patch.object(plugin.notifications, "send_mail", side_effect=sending):
            daily.send_reports(DAY, [report("first")])
        self.assertEqual(observed, [False])

    def test_stop_during_claim_transaction_does_not_consume_attempt(self):
        store = self.open()
        store.save_mail(CONFIG)
        store.enqueue_report(1, "fixture")
        stop = threading.Event()
        with patch.object(store, "_maintain", side_effect=lambda *args: stop.set()), \
                patch.object(plugin.notifications, "send_mail") as sender:
            DailyMail(store).send_reports(DAY, [report("first")], should_stop=stop.is_set)
            stop.clear()
            plugin.notifications.send_redemption_mail(store, should_stop=stop.is_set)
            sender.assert_not_called()
        with store.connection() as db:
            self.assertEqual(db.execute("SELECT attempts FROM signin_delivery").fetchone(), (0,))
            self.assertEqual(db.execute("SELECT attempts FROM redemption_update").fetchone(), (0,))

    def test_independent_switches_and_previous_day_auth_failure(self):
        provider = Mock(side_effect=lambda day: report("old", attempted=day == DAY))
        addon = self.addon({"key": provider})
        api = addon.exports
        store = self.open()
        store.enqueue_report(1, "fixture")
        with patch.object(plugin.notifications, "send_mail") as sender:
            api["save_mail"]({**CONFIG, "enabled": False, "redeem_enabled": False})
            api["daily_reports"](DAY)
            api["send_codes"]()
            sender.assert_not_called()
            self.assertEqual(addon.capabilities["notification.mail.v3"]("title", "body"), "sent")
            api["save_mail"]({**CONFIG, "redeem_enabled": False})
            api["send_codes"]()
            sender.assert_called_once()
            store.collection_rollover(DAY, ["key"], LATE)
            sender.side_effect = plugin.notifications.MailRejected(code=535, auth=True)
            self.assertEqual(api["daily_reports"](TOMORROW), "auth_failed")
            self.assertIn(DAY, sender.call_args.args[1])

    def test_legacy_daily_queue_migrates_once_and_ignores_stale_completion(self):
        with closing(sqlite3.connect(self.directory / "state.sqlite3")) as db, db:
            db.execute("""CREATE TABLE signin_delivery(day TEXT,ident TEXT,state TEXT NOT NULL,
                       attempted INTEGER,providers TEXT,content TEXT,PRIMARY KEY(day,ident))""")
            db.executemany("INSERT INTO signin_delivery VALUES (?,? ,?,?,'[]','')",
                           [(DAY, "main", "retry", LATE), (DAY, "old", "sending", LATE),
                            (DAY, "other", "unknown", LATE)])
        store = self.open()
        with store.connection() as db:
            db.execute("UPDATE signin_delivery SET content=? WHERE ident='main'", (store.encrypt([report("old")]),))
        store = self.open()
        with store.connection() as db:
            self.assertEqual(dict(db.execute("SELECT ident,state FROM signin_delivery")),
                             {"main": "retry", "old": "uncertain", "other": "uncertain"})
            self.assertEqual(db.execute("SELECT created_at,attempts,next_attempt_at FROM signin_delivery "
                                        "WHERE ident='main'").fetchone(), (LATE, 1, LATE + 1800))
        self.assertIsNone(store.claim_daily(DAY, LATE + 1799))
        self.assertIsNotNone(store.claim_daily(DAY, LATE + 1800))
        store.finish_daily(DAY, "main", "sent", claimed_at=LATE)
        self.assertEqual(store.finish_daily(DAY, "main", "failed", claimed_at=LATE + 1800), "failed")

    def test_smtp_session_uses_one_monotonic_deadline(self):
        config = {**CONFIG, "security": "starttls", "username": "fixture",
                  "recipients": [CONFIG["recipient"], "second@example.invalid"]}
        for stall in ("greeting", "fragment", "tls", "auth", "rcpt", "data", "body", "final",
                      "cumulative", "quit", None):
            with self.subTest(stall=stall):
                clock = [20.0]
                history, commands = [], []
                replies = iter([
                    ("greeting", b"220 ready\r\n"), ("ehlo", b"250-test\r\n250-START"),
                    ("fragment", b"TLS\r\n250 ok\r\n"), ("starttls", b"220 ready\r\n"),
                    ("ehlo", b"250-test\r\n250 AUTH PLAIN LOGIN\r\n"),
                    ("auth", b"504 unsupported\r\n"), ("auth", b"235 ok\r\n"),
                    ("mail", b"250 ok\r\n"), ("rcpt", b"250 ok\r\n"), ("rcpt", b"250 ok\r\n"),
                    ("data", b"354 go\r\n"), ("final", b"250 accepted\r\n"), ("quit", b"221 bye\r\n"),
                ])

                class Wire:
                    closed = False
                    def settimeout(self, value):
                        self.timeout = value

                    def tick(self, stage):
                        history.append((stage, self.timeout, 28 - clock[0], threading.get_ident()))
                        elapsed = .125
                        if stall == "cumulative":
                            elapsed = {"tcp": .5, "tls": 1.5, "auth": .75, "rcpt": .75, "data": .5}.get(stage, .125)
                        if stage == stall or elapsed >= self.timeout:
                            clock[0] += self.timeout
                            raise TimeoutError("private")
                        clock[0] += elapsed

                    def connect(self, address):
                        self.tick("tcp")
                        if address[0] == "127.0.0.2":
                            raise OSError("private")

                    def send(self, data):
                        command = bytes(data).split(None, 1)[0].lower()
                        label = "body" if commands[-1:] == ["data"] else command.decode("ascii")
                        commands.append(label)
                        self.tick(label if label == "body" else "write")
                        return len(data)

                    sendall = send

                    def recv(self, size):
                        stage, reply = next(replies)
                        self.tick(stage)
                        return reply

                    def close(self):
                        self.closed = True

                first, second = Wire(), Wire()
                def resolve(*args, **kwargs):
                    clock[0] += .5
                    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 465))
                            for ip in ("127.0.0.2", "127.0.0.1")]

                def tls(sock, **kwargs):
                    sock.tick("tls")
                    return sock

                with patch("time.monotonic", side_effect=lambda: clock[0]), \
                        patch("socket.getaddrinfo", side_effect=resolve), \
                        patch("socket.getfqdn", return_value="test.invalid"), \
                        patch("socket.socket", side_effect=[first, second]), \
                        patch("ssl.create_default_context", return_value=SimpleNamespace(wrap_socket=tls)):
                    if stall in (None, "quit"):
                        self.assertIsNone(plugin.notifications.send_mail(config, "subject", "body"))
                    else:
                        error = MailUncertain if stall in ("body", "final") else plugin.notifications.MailRejected
                        with self.assertRaises(error) as failure:
                            plugin.notifications.send_mail(config, "subject", "body")
                        if error is not MailUncertain:
                            self.assertTrue(failure.exception.retryable)
                        self.assertNotIn("quit", commands)
                        self.assertNotIn("private", str(failure.exception))
                self.assertTrue(first.closed and second.closed)
                self.assertGreater(len(history), 2)
                for stage, timeout, remaining, thread in history:
                    self.assertEqual(thread, threading.get_ident())
                    self.assertGreater(remaining, 0)
                    self.assertAlmostEqual(timeout, remaining, msg=stage)
                if stall == "cumulative":
                    self.assertEqual(history[-1][:2], ("data", .125))
                    self.assertEqual(clock[0] - 20, 8)
                if stall in ("data", "cumulative", "body", "final", "quit"):
                    self.assertEqual(commands.count("data"), 1)
                    self.assertEqual(commands.count("body"), int(stall in ("body", "final", "quit")))
                    self.assertEqual(clock[0], 28)
                if stall in (None, "quit"):
                    self.assertEqual(commands, ["ehlo", "starttls", "ehlo", "auth", "auth",
                                                "mail", "rcpt", "rcpt", "data", "body", "quit"])

    def test_implicit_tls_consumes_tcp_budget_and_no_commands_after_deadline(self):
        clock = [11.0]
        raw = Mock()
        raw.connect.side_effect = lambda _: clock.__setitem__(0, 15.0)
        secure = Mock()
        def tls(sock, *, server_hostname):
            self.assertEqual(server_hostname, CONFIG["host"])
            self.assertEqual(sock.settimeout.call_args.args[0], 4)
            clock[0] = 19
            return secure

        addresses = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 465)),
                     (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 465))]
        with patch("time.monotonic", side_effect=lambda: clock[0]), \
                patch("socket.getaddrinfo", return_value=addresses), \
                patch("socket.socket", side_effect=[OSError("family unavailable"), raw]), \
                patch("ssl.create_default_context", return_value=SimpleNamespace(wrap_socket=tls)):
            with self.assertRaises(plugin.notifications.MailRejected) as error:
                plugin.notifications.send_mail(CONFIG, "subject", "body")
        self.assertTrue(error.exception.retryable)
        raw.connect.assert_called_once()
        secure.recv.assert_not_called()
        secure.send.assert_not_called()
        secure.close.assert_called_once()

    def test_dns_wait_is_bounded_and_cannot_start_late_tcp(self):
        release = threading.Event()
        entered = threading.Event()
        resolvers = []

        def resolve(*args):
            resolvers.append(threading.current_thread())
            entered.set()
            release.wait(2)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 465))]

        with patch("socket.getaddrinfo", side_effect=resolve), patch("socket.socket") as tcp, \
                patch("concurrent.futures.Future.result", side_effect=TimeoutError) as wait, \
                patch("socket.getfqdn", return_value="test.invalid"):
            try:
                with self.assertRaises(plugin.notifications.MailRejected) as failure:
                    plugin.notifications.send_mail(CONFIG, "subject", "body")
                self.assertTrue(entered.wait(1))
                self.assertTrue(failure.exception.retryable)
                self.assertTrue(0 < wait.call_args.kwargs["timeout"] <= 8)
                tcp.assert_not_called()
            finally:
                release.set()
                for resolver in resolvers:
                    resolver.join(2)
            self.assertEqual(len(resolvers), 1)
            self.assertFalse(resolvers[0].is_alive())
            tcp.assert_not_called()

    def test_partial_delivery_does_not_replay_daily_or_redemption(self):
        store = self.open()
        addresses = [CONFIG["recipient"], "second@example.invalid"]
        store.save_mail({**CONFIG, "recipients": addresses})
        store.enqueue_report(1, "code report")
        with patch("smtplib.SMTP_SSL") as smtp:
            sender = smtp.return_value.send_message
            smtp.return_value.getreply = lambda: (250, b"ok")
            sender.return_value = {addresses[1]: (550, b"rejected")}
            with patch.object(plugin.notifications.time, "time", return_value=LATE):
                DailyMail(store).send_reports(DAY, [report("first")])
                plugin.notifications.send_redemption_mail(store)
            store = self.open()
            with patch.object(plugin.notifications.time, "time", return_value=LATE + 1800):
                DailyMail(store).send_reports(DAY, [report("first")])
                plugin.notifications.send_redemption_mail(store)
            self.assertEqual(sender.call_count, 2)
            self.assertTrue(all(call.kwargs["to_addrs"] == addresses for call in sender.call_args_list))
            self.assertEqual(sum("1/2" in line for line in self.notes), 2)

    def test_settings_routes_save_read_and_send_to_all_without_exposing_password(self):
        with closing(Hub(self.directory, ROOT / "catalog")) as hub:
            for name, version in (("automation-workspace", "1.3.7"), ("mail-delivery", "1.3.8")):
                hub.install("local", name, version)
                hub.change(name, "start")
            client = hub.active["automation-workspace"].wsgi.test_client()
            token = re.search(rb'name="local-token" content="([^"]+)"', client.get("/").data)[1].decode()
            headers = {"X-Local-Token": token}
            mail = hub.active["mail-delivery"].exports
            mail["save_mail"]({**CONFIG, "enabled": False, "redeem_enabled": False,
                               "password": "fixture-secret"})
            original = client.get("/api/mail", headers=headers).json
            self.assertEqual(original["recipient"], CONFIG["recipient"])
            addresses = [CONFIG["recipient"], "second@example.invalid"]
            form = {**CONFIG, "enabled": False, "redeem_enabled": False, "recipients": "\n".join(addresses)}
            self.assertEqual(client.post("/api/mail", headers=headers, json=form).status_code, 200)
            self.assertEqual(client.post("/api/mail", headers=headers,
                                         json={**form, "recipients": "not-an-address"}).status_code, 400)
            status = client.get("/api/mail", headers=headers).json
            self.assertEqual(status["recipients"], addresses)
            self.assertTrue(status["has_password"])
            self.assertNotIn("password", status)
            with patch("smtplib.SMTP_SSL") as smtp:
                send = smtp.return_value.send_message
                smtp.return_value.getreply = lambda: (250, b"ok")
                send.return_value = {}
                self.assertEqual(client.post("/api/mail/test", headers=headers, json={}).status_code, 200)
                self.assertEqual(hub.active["mail-delivery"].capabilities["notification.mail.v1"]("Test", "Body"),
                                 "sent")
                self.assertEqual(send.call_count, 2)
                self.assertTrue(all(call.kwargs["to_addrs"] == addresses for call in send.call_args_list))
                capabilities = hub.active["mail-delivery"].capabilities
                alternate = ["event-one@example.invalid", "event-two@example.invalid"]
                validate = capabilities["notification.mail.validate-recipients.v1"]
                self.assertEqual(validate("\n".join(alternate + [alternate[0]])), alternate)
                self.assertEqual(validate(" \n "), [])
                self.assertEqual(validate([]), [])
                with self.assertRaises(ValueError):
                    validate(",；")
                self.assertEqual(capabilities["notification.mail.v2"]("Event", "Body", recipients=alternate), "sent")
                self.assertEqual(send.call_args.kwargs["to_addrs"], alternate)
                self.assertEqual(mail["mail"]()["recipients"], addresses)
                send.return_value = {addresses[1]: (550, b"private SMTP reply")}
                partial = client.post("/api/mail/test", headers=headers, json={})
                self.assertEqual(partial.status_code, 400)
                self.assertIn("1/2", partial.json["error"])
                self.assertNotIn(addresses[1], partial.json["error"])
                with self.assertRaises(ValueError) as uncertain:
                    capabilities["notification.mail.v3"]("Event", "Body")
                self.assertIn("1/2", str(uncertain.exception))
                smtp.side_effect = OSError("not connected")
                self.assertEqual(capabilities["notification.mail.v3"]("Event", "Body"), "retry")
                with self.assertRaises(ValueError):
                    capabilities["notification.mail.v2"]("Event", "Body")
            self.assertEqual(client.post("/api/mail", headers=headers,
                                         json={**form, "recipients": addresses[0]}).status_code, 200)
            self.assertNotIn("recipients", client.get("/api/mail", headers=headers).json)

    def test_current_workbench_rejects_multiple_addresses_on_old_mail(self):
        with closing(Hub(self.directory, ROOT / "catalog")) as hub:
            for name, version in (("automation-workspace", "1.3.7"), ("mail-delivery", "1.3.4")):
                hub.install("local", name, version)
                hub.change(name, "start")
            client = hub.active["automation-workspace"].wsgi.test_client()
            token = re.search(rb'name="local-token" content="([^"]+)"', client.get("/").data)[1].decode()
            headers = {"X-Local-Token": token}
            self.assertEqual(client.post("/api/mail", headers=headers, json=CONFIG).status_code, 200)
            addresses = CONFIG["recipient"] + "\nsecond@example.invalid"
            response = client.post("/api/mail", headers=headers,
                                   json={**CONFIG, "recipient": addresses, "recipients": addresses})
            self.assertEqual(response.status_code, 400)
            self.assertIn("1.3.5", response.json["error"])
            self.assertEqual(client.get("/api/mail", headers=headers).json["recipient"], CONFIG["recipient"])

    def test_daily_retry_crosses_midnight_with_original_day_and_snapshot(self):
        store = self.open()
        store.save_mail(CONFIG)
        with patch.object(plugin.notifications.time, "time", return_value=LATE):
            with patch.object(plugin.notifications, "send_mail", side_effect=ValueError("offline")):
                DailyMail(store).send_reports(DAY, [report("first")])
        store.queue_daily(DAY, [report("first"), report("late")], LATE + 60)
        store = self.open()
        with patch.object(plugin.notifications, "send_mail") as sender:
            with patch.object(plugin.notifications.time, "time", return_value=LATE + 1799):
                DailyMail(store).send_reports(TOMORROW, [report("today")])
            self.assertEqual(sender.call_count, 1)
            self.assertIn(TOMORROW, sender.call_args.args[1])
            store.save_mail({**CONFIG, "enabled": False})
            with patch.object(plugin.notifications.time, "time", return_value=LATE + 1800):
                DailyMail(store).send_reports(TOMORROW, [])
                self.assertEqual(sender.call_count, 1)
                store.save_mail(CONFIG)
                DailyMail(store).send_reports(TOMORROW, [])
                DailyMail(store).send_reports(TOMORROW, [])
            self.assertEqual(sender.call_count, 3)
            for call, name in zip(sender.call_args_list[1:], ("first", "late")):
                self.assertIn(DAY, call.args[1])
                self.assertIn(DAY, call.args[2])
                self.assertIn(name, call.args[2])
        with store.connection() as db:
            self.assertEqual(db.execute("SELECT day FROM daily_mail WHERE sent=1 ORDER BY day").fetchall(),
                             [(DAY,), (TOMORROW,)])

    @patch("time.time", return_value=LATE)
    def test_older_uncertain_main_is_not_replayed_and_its_supplement_stays_independent(self, clock):
        store = self.open()
        store.save_mail(CONFIG)
        with patch.object(plugin.notifications, "send_mail", side_effect=MailUncertain("lost reply")):
            DailyMail(store).send_reports(DAY, [report("first")])
        store.queue_daily(DAY, [report("first"), report("late")], LATE)
        clock.return_value += 1800
        with patch.object(plugin.notifications, "send_mail") as sender:
            DailyMail(self.open()).send_reports(TOMORROW, [report("today")])
            DailyMail(self.open()).send_reports(TOMORROW, [])
        self.assertEqual(sender.call_count, 2)
        self.assertIn(TOMORROW, sender.call_args_list[0].args[1])
        self.assertIn(DAY, sender.call_args_list[1].args[1])
        self.assertIn("late", sender.call_args_list[1].args[2])
        self.assertNotIn("first", sender.call_args_list[1].args[2])
        with store.connection() as db:
            self.assertEqual(dict(db.execute("SELECT ident,state FROM signin_delivery WHERE day=?", (DAY,))),
                             {"main": "uncertain", "late": "sent"})

    def test_code_mail_retries_only_confirmed_pre_submission_failures(self):
        store = self.open()
        store.save_mail({**CONFIG, "enabled": False, "redeem_enabled": True})
        for ident in range(1, 4):
            store.enqueue_report(ident, f"report-{ident}")
        with patch.object(plugin.notifications, "send_mail",
                          side_effect=[MailUncertain("lost reply"), ValueError("offline"), None, None]) as sender:
            with patch.object(plugin.notifications.time, "time", return_value=LATE):
                for _ in range(4):
                    plugin.notifications.send_redemption_mail(store)
            self.assertEqual(sender.call_count, 3)
            store = self.open()
            with patch.object(plugin.notifications.time, "time", return_value=LATE + 1799):
                plugin.notifications.send_redemption_mail(store)
            self.assertEqual(sender.call_count, 3)
            with patch.object(plugin.notifications.time, "time", return_value=LATE + 1800):
                plugin.notifications.send_redemption_mail(store)
                plugin.notifications.send_redemption_mail(store)
            self.assertEqual([call.args[2] for call in sender.call_args_list],
                             ["report-1", "report-2", "report-3", "report-2"])

    def test_legacy_code_mail_and_crash_recovery_keep_ambiguous_attempts_out_of_queue(self):
        with closing(sqlite3.connect(self.directory / "state.sqlite3")) as db, db:
            db.execute("""CREATE TABLE redemption_update (id INTEGER PRIMARY KEY, codes TEXT NOT NULL,
                       report TEXT, attempted INTEGER NOT NULL DEFAULT 0, sent INTEGER NOT NULL DEFAULT 0)""")
            db.executemany("INSERT INTO redemption_update VALUES (?, '{}', 'report', ?, ?)",
                           [(1, LATE, 1), (2, LATE, 0), (3, 0, 0), (4, 0, 0)])
        store = self.open()
        self.assertEqual(store.claim_code_mail(LATE), (3, "report"))
        # Restart after claim and before an SMTP result was saved.
        store = self.open()
        self.assertEqual(store.claim_code_mail(LATE + 3600), (4, "report"))
        store.finish_code_mail(4)
        self.assertIsNone(self.open().claim_code_mail(LATE + 7200))
        with store.connection() as db:
            self.assertEqual(list(db.execute("SELECT delivery_state,sent FROM redemption_update ORDER BY id")),
                             [("sent", 1), ("uncertain", 0), ("uncertain", 0), ("sent", 1)])
