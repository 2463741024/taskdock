import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from module_runtime import Addon
from test_skland import load_plugin


account_plugin = load_plugin("miyoushe-account", "test_redemption_account")
redeem_plugin = load_plugin("genshin-redeem", "test_audit_redeem")
workspace = load_plugin("automation-workspace", "test_redemption_workspace")
api = account_plugin.miyoushe
GAME = "hk4e_cn"
ROLE = (GAME, "cn_gf01", "20000")
ACCOUNT = {"uid": "10000", "source": "cookie", "note": ""}
NOW = 1_795_000_000


class LiveSources(unittest.TestCase):
    def test_closed_and_unknown_activity(self):
        client = api.Client({}, None)
        client.request = Mock(return_value=({"retcode": 42, "message": "活动已结束"}, {}))
        self.assertEqual(client.live_code_rows(api.GAMES[GAME], "详情", "a", NOW), [])
        client.request.return_value = ({"retcode": 42, "message": "private"}, {})
        with self.assertRaises(api.APIError) as error:
            client.live_code_rows(api.GAMES[GAME], "详情", "a", NOW)
        self.assertEqual(error.exception.retcode, 42)
        self.assertNotIn("private", str(error.exception))

    def test_legacy_list_survives_bad_navigation_and_static_failure(self):
        client = api.Client({}, None)
        game = api.GAMES[GAME]
        client.genshin_painter_acts = Mock(return_value=["a"])
        def ok(**data):
            return {"retcode": 0, "data": data}, {}
        client.request = Mock(side_effect=[
            ok(navigator=[None]), ok(list=[]), ok(streamer={"aid": game.streamer}, live={}),
            api.APIError("static"), ok(code_list=[{"code": "SAFE0001"}])])
        self.assertEqual([item.value for item in client.live_codes(game, NOW)], ["SAFE0001"])

    def test_isolate_parse_and_business_failure(self):
        client = api.Client({}, None)
        client.request = Mock(side_effect=[ValueError("private"), ({"retcode": 5003}, {})])
        report = client.live_codes_report(api.GAMES["hkrpg_cn"], NOW)
        self.assertFalse(report["successful_sources"])
        self.assertEqual(len(report["source_errors"]), 2)
        self.assertNotIn("private", str(report))
        self.assertIn("5003", str(report))


class RedemptionSafety(unittest.TestCase):
    def test_legacy_account_missing_web_credentials_fails_before_submission(self):
        account = {"uid": "10000", "mid": "fixture", "stoken": "fixture"}
        with self.assertRaises(api.APIError) as missing_cookie:
            api.web_cookie(account)
        self.assertTrue(missing_cookie.exception.request_not_sent)
        client = SimpleNamespace(request=Mock())
        with self.assertRaises(api.APIError) as missing_token:
            api.Client.redeem(client, {**account, "cookie_token": "fixture"}, ROLE, "FIXTURE")
        self.assertTrue(missing_token.exception.request_not_sent)
        client.request.assert_not_called()

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.notes = []
        self.accounts = [ACCOUNT]
        self.upstream = Mock()
        self.upstream.roles.return_value = [ROLE]
        self.upstream.redeem.return_value = 0
        self.upstream.live_codes.return_value = []

        @contextmanager
        def connect():
            yield self.upstream

        self.context = SimpleNamespace(data=Path(directory.name), require=lambda _: {
            "api": api, "masked": account_plugin.masked, "role_label": account_plugin.role_label,
            "accounts": lambda: self.accounts, "connect": connect,
        })
        self.exports = redeem_plugin.create(self.context).exports
        self.store = redeem_plugin.Store(self.context.data, api.GAMES)
        clock = patch.object(redeem_plugin.time, "time", return_value=NOW)
        monotonic = patch.object(redeem_plugin.time, "monotonic", return_value=100.0)
        self.clock = clock.start()
        self.monotonic = monotonic.start()

        def advance(seconds):
            self.clock.return_value += seconds
            self.monotonic.return_value += seconds

        delay = patch.object(redeem_plugin.time, "sleep", side_effect=advance)
        self.delay = delay.start()
        self.addCleanup(clock.stop)
        self.addCleanup(monotonic.stop)
        self.addCleanup(delay.stop)

    def redeem(self, *codes, retry=False):
        return self.exports["redeem_now_v1"]([ACCOUNT], {GAME: list(codes)}, retry_uncertain=retry,
                                             note=self.notes.append)

    def scan(self):
        return self.exports["scan_now_v1"](self.notes.append)

    def test_scan_merges_supplemental_metadata_in_one_new_code_batch(self):
        self.exports["scan_schedule_save_v1"](
            self.exports["scan_schedule_config_v1"]() | {"github_codes": True})
        self.upstream.live_codes.return_value = [api.CollectedCode("SAFE0001", "miyoushe")]
        self.upstream.genshin_feed_codes.return_value = [
            api.CollectedCode("safe0001", "github", NOW + 600, "公告", "原石 ×100", NOW - 30),
        ]
        for _ in range(2):
            self.scan()
        self.assertEqual(self.store.saved_codes(), [
            ("原神", "SAFE0001", "miyoushe", NOW, NOW + 600, "公告", "原石 ×100", NOW - 30),
        ])
        self.upstream.redeem.assert_called_once_with(ACCOUNT, ROLE, "SAFE0001")
        self.assertEqual(len(self.store.ready_reports()), 1)

    def test_history_enriches_existing_row_and_official_expiry_takes_priority(self):
        self.store.stage_code_update({GAME: [api.CollectedCode("SAFE0001", "miyoushe")]}, NOW)
        self.upstream.genshin_feed_codes.return_value = [
            api.CollectedCode("safe0001", "github", NOW - 1, "公告", "原石 ×100", NOW - 30),
        ]
        self.exports["history_now_v1"](self.notes.append)
        self.assertEqual(self.store.saved_codes()[0][4:], (NOW - 1, "公告", "原石 ×100", NOW - 30))
        self.assertIn("有效期已结束", self.redeem("SAFE0001")[0][3])
        self.upstream.redeem.assert_not_called()
        self.store.stage_code_update({GAME: [
            api.CollectedCode("SAFE0001", "miyoushe", NOW + 300),
            api.CollectedCode("SAFE0001", "miyoushe"),
            api.CollectedCode("safe0001", "github", NOW + 900, content="原石"),
        ]}, NOW)
        self.assertEqual(self.store.saved_codes()[0][4:], (NOW + 300, "公告", "原石 ×100", NOW - 30))
        self.assertEqual(len(self.store.pending_code_updates()), 1)

    def test_requests_are_spaced_per_account_across_roles_and_entry_points(self):
        other_account = {"uid": "10001"}
        other_role = (GAME, "cn_qd01", "20001")
        self.upstream.roles.side_effect = lambda account: [ROLE, other_role] if account == ACCOUNT else [ROLE]
        attempts = []

        def redeem(account, role, code):
            attempts.append((account["uid"], role, code, self.monotonic.return_value))
            return 0

        self.upstream.redeem.side_effect = redeem
        self.redeem("SAFE0001", "SAFE0002", "safe0002")
        self.delay.assert_called_with(60)
        self.assertEqual(self.delay.call_count, 3)
        self.upstream.live_codes.return_value = [api.CollectedCode("SAFE0003", "miyoushe")]
        self.accounts = [other_account, ACCOUNT]
        self.scan()
        self.assertEqual(attempts, [
            (ACCOUNT["uid"], ROLE, "SAFE0001", 100),
            (ACCOUNT["uid"], ROLE, "SAFE0002", 160),
            (ACCOUNT["uid"], other_role, "SAFE0001", 220),
            (ACCOUNT["uid"], other_role, "SAFE0002", 280),
            (other_account["uid"], ROLE, "SAFE0003", 280),
            (ACCOUNT["uid"], ROLE, "SAFE0003", 340),
            (ACCOUNT["uid"], other_role, "SAFE0003", 400),
        ])
        self.assertEqual(self.delay.call_count, 5)

    def test_code_expiring_while_waiting_is_never_claimed_or_sent(self):
        self.store.stage_code_update({
            GAME: [api.CollectedCode("EXPIRE01", "miyoushe", NOW + 30)],
        }, NOW)
        self.redeem("SAFE0001")
        advance = self.delay.side_effect

        def wait(seconds):
            with self.store.connection() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM redemption_attempt").fetchone()[0], 0)
            advance(seconds)

        self.delay.side_effect = wait
        self.assertIn("有效期已结束", self.redeem("EXPIRE01")[0][3])
        self.upstream.redeem.assert_called_once_with(ACCOUNT, ROLE, "SAFE0001")

    def test_unknown_api_result_is_not_replayed_by_manual_or_later_scan(self):
        self.upstream.live_codes.return_value = [api.CollectedCode("SAFE0001", "miyoushe", NOW + 600)]
        self.upstream.redeem.side_effect = api.APIError("兑换", "提交后未收到响应")
        self.scan()
        self.assertIn("待核实", self.exports["ready_reports"]()[0][1])
        self.upstream.redeem.side_effect = None
        self.exports = redeem_plugin.create(self.context).exports
        self.scan()
        self.assertIn("待核实", self.redeem("safe0001")[0][3])
        self.upstream.redeem.assert_called_once_with(ACCOUNT, ROLE, "SAFE0001")

        self.assertIn("兑换成功", self.redeem("SAFE0001", retry=True)[0][3])
        self.assertIn("已有记录", self.redeem("safe0001", retry=True)[0][3])
        self.assertEqual(self.upstream.redeem.call_count, 2)
        self.assertEqual(self.exports["redemption_result"](ACCOUNT, ROLE, "SAFE0001"), 0)
        with self.store.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM redemption_attempt").fetchone()[0], 0)

    def test_interrupted_send_is_confirmable_only_after_restart(self):
        def interrupted(*_):
            with self.store.connection() as db:
                self.assertEqual(db.execute("SELECT state FROM redemption_attempt").fetchone(),
                                 ("sending",))
            raise SystemExit(1)

        self.upstream.redeem.side_effect = interrupted
        with self.assertRaises(SystemExit):
            self.redeem("SAFE0001")
        self.assertIn("正在提交", self.redeem("SAFE0001", retry=True)[0][3])
        self.upstream.redeem.assert_called_once()
        self.exports = redeem_plugin.create(self.context).exports
        self.upstream.redeem.side_effect = None
        self.assertIn("待核实", self.redeem("SAFE0001")[0][3])
        self.assertIn("兑换成功", self.redeem("SAFE0001", retry=True)[0][3])
        self.assertEqual(self.upstream.redeem.call_count, 2)

    def test_same_normalized_code_is_claimed_independently_for_each_account_and_role(self):
        account_two = {"uid": "10001"}
        role_two = (GAME, "cn_gf01", "20001")
        self.assertEqual(self.store.claim_redemption(ACCOUNT, ROLE, "safe0001", NOW).state, "claimed")
        self.assertEqual(self.store.claim_redemption(ACCOUNT, ROLE, "SAFE0001", NOW).state, "sending")
        self.assertEqual(self.store.claim_redemption(account_two, ROLE, "SAFE0001", NOW).state, "claimed")
        self.assertEqual(self.store.claim_redemption(ACCOUNT, role_two, "SAFE0001", NOW).state, "claimed")

    def test_failed_terminal_commit_stays_uncertain_without_recording_success(self):
        with self.store.connection() as db:
            db.executescript("""
                CREATE TRIGGER reject_cleanup BEFORE DELETE ON redemption_attempt
                BEGIN SELECT RAISE(ABORT, 'synthetic storage failure'); END;
            """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.redeem("SAFE0001")
        self.assertEqual(self.exports["redeemed_count"](), 0)
        self.assertIn("待核实", self.redeem("SAFE0001")[0][3])
        self.upstream.redeem.assert_called_once()

    def test_verified_pre_submission_failure_can_retry_without_confirmation(self):
        connect_failed = api.APIError("兑换", "连接未建立", request_not_sent=True)
        self.upstream.redeem.side_effect = [connect_failed, 0]
        self.assertNotIn("待核实", self.redeem("SAFE0001")[0][3])
        self.assertIn("兑换成功", self.redeem("SAFE0001")[0][3])
        self.assertEqual(self.upstream.redeem.call_count, 2)

    def test_retryable_generic_error_is_not_proof_that_redemption_was_never_sent(self):
        self.upstream.redeem.side_effect = api.APIError("兑换", 429)
        self.assertIn("待核实", self.redeem("SAFE0001")[0][3])
        self.assertIn("待核实", self.redeem("SAFE0001")[0][3])
        self.upstream.redeem.assert_called_once()

    def test_known_cooldown_is_retryable_but_cannot_clear_a_prior_unknown_result(self):
        fail = api.APIError("兑换", "提交后未收到响应")
        self.upstream.redeem.side_effect = [fail, -2016, -2016, 0]
        self.assertIn("待核实", self.redeem("SAFE0002")[0][3])
        self.assertIn("待核实", self.redeem("SAFE0002", retry=True)[0][3])
        self.assertIn("待核实", self.redeem("SAFE0002")[0][3])
        self.assertEqual(self.upstream.redeem.call_count, 3)
        self.assertIn("兑换成功", self.redeem("SAFE0002", retry=True)[0][3])

    def test_cooldown_retry_comes_first_and_delays_the_remaining_codes(self):
        self.upstream.live_codes.return_value = [
            api.CollectedCode(code, "miyoushe") for code in ("SAFE0001", "SAFE0002", "SAFE0003")
        ]
        attempts = []

        def redeem(_, __, code):
            attempts.append((code, self.monotonic.return_value))
            if len(attempts) == 1:
                self.monotonic.return_value += 3
                self.clock.return_value += 3
                return -2016
            return 0

        self.upstream.redeem.side_effect = redeem
        self.scan()
        self.assertEqual(attempts, [
            ("SAFE0001", 100), ("SAFE0001", 163), ("SAFE0002", 223), ("SAFE0003", 283),
        ])
        self.assertTrue(any("将在 60 秒后重试一次" in note for note in self.notes))

    def test_repeated_cooldown_is_logged_and_duplicate_does_not_consume_another_retry(self):
        self.upstream.redeem.side_effect = [-2016, -2016, 0]
        outcomes = self.redeem("SAFE0001", "safe0001", "SAFE0002")
        self.assertIn("重试后仍处于冷却", outcomes[0][3])
        self.assertIn("兑换成功", outcomes[1][3])
        self.assertEqual([call.args[-1] for call in self.upstream.redeem.call_args_list],
                         ["SAFE0001", "SAFE0001", "SAFE0002"])
        self.assertEqual(self.delay.call_count, 2)

    def test_cooldown_retry_skips_code_that_expires_during_the_wait(self):
        self.store.stage_code_update({
            GAME: [api.CollectedCode("EXPIRE01", "miyoushe", NOW + 30)],
        }, NOW)
        self.upstream.redeem.side_effect = [-2016, 0]
        outcomes = self.redeem("EXPIRE01", "SAFE0002")
        self.assertIn("有效期已结束", outcomes[0][3])
        self.assertIn("兑换成功", outcomes[1][3])
        self.assertEqual([call.args[-1] for call in self.upstream.redeem.call_args_list],
                         ["EXPIRE01", "SAFE0002"])
        self.delay.assert_called_once_with(60)

    def test_unrecognized_upstream_retcode_is_not_automatically_replayed(self):
        self.upstream.redeem.return_value = -98765
        self.assertIn("待核实", self.redeem("SAFE0001")[0][3])
        self.assertIn("待核实", self.redeem("SAFE0001")[0][3])
        self.upstream.redeem.assert_called_once()

    def test_expiry_is_rechecked_before_each_submission_and_confirmed_redeem(self):
        self.upstream.live_codes.return_value = [
            api.CollectedCode("SAFE0001", "miyoushe", NOW + 600),
            api.CollectedCode("EXPIRE01", "miyoushe", NOW + 1),
        ]

        def redeem(*_):
            self.clock.return_value = NOW + 1
            return 0

        self.upstream.redeem.side_effect = redeem
        self.scan()
        self.assertIn("有效期已结束", self.exports["ready_reports"]()[0][1])
        self.assertIn("有效期已结束", self.redeem("EXPIRE01", retry=True)[0][3])
        self.upstream.redeem.assert_called_once_with(ACCOUNT, ROLE, "SAFE0001")

    def test_code_can_expire_between_committed_claim_and_the_upstream_call(self):
        self.store.stage_code_update({
            GAME: [api.CollectedCode("EXPIRE01", "miyoushe", NOW + 1)],
        }, NOW)
        self.clock.side_effect = [NOW, NOW + 1]
        self.assertIn("有效期已结束", self.redeem("EXPIRE01")[0][3])
        self.upstream.redeem.assert_not_called()
        with self.store.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM redemption_attempt").fetchone()[0], 0)


class RedemptionWorkbench(unittest.TestCase):
    def test_confirmation_requires_literal_boolean_and_calls_current_export(self):
        redeem = Mock()
        with tempfile.TemporaryDirectory() as directory:
            exports = {"redeem_now_v1": redeem, "redeemed_count": lambda: 0,
                       "scan_schedule_plan_v1": lambda *_: (None, None)}
            hub = SimpleNamespace(active={
                "miyoushe-account": Addon(exports={"accounts": lambda: [ACCOUNT], "api": api}),
                "genshin-redeem": Addon(exports=exports),
            }, installed=lambda: {"genshin-redeem": {"version": "1.1.8"},
                                  "miyoushe-account": {"version": "1.1.3"}})
            app = workspace.app.create_app(directory, hub)
            app.extensions["workspace"][1].launch = lambda job: (job(), True)[1]
            client = app.test_client()
            with client.session_transaction() as session:
                session["token"] = "synthetic-token"
            body = {"uid": ACCOUNT["uid"], "codes": "SAFE0001"}
            headers = {"X-Local-Token": "synthetic-token"}

            def post(**args):
                return client.post("/api/redeem", json=body | args, headers=headers)

            self.assertTrue(client.get("/api/status", headers=headers).get_json()["can_retry_uncertain"])
            self.assertEqual(post().status_code, 202)
            self.assertEqual(post(retry_uncertain="true").status_code, 400)
            self.assertEqual(post(retry_uncertain=True).status_code, 202)
            self.assertEqual(post(retry_uncertain=False).status_code, 202)
            self.assertEqual([call.kwargs["retry_uncertain"] for call in redeem.call_args_list],
                             [False, True, False])
