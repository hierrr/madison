"""Antigravity 공식 usage 명령의 응답·실패 보존·opt-in을 검사한다. CLI·인증·운영 DB는 쓰지 않는다."""
import base64
import copy
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from server import config, usage
from tests.test_usage_accounts import AccountsBase


def response(fraction=0.75):
    return {"status": "SUCCESS", "num_turns": 0,
            "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            "command": {"name": "usage", "data": {"groups": [
                {"name": "Gemini Models", "buckets": [
                    {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
                     "remaining_fraction": fraction, "reset_time": "2099-01-01T00:00:00Z"}]}]}}}


def licenses(*names):
    return {"licenses": [{"tierDisplayName": name} for name in names]}


class AntigravityPlanSourceTests(unittest.TestCase):
    def test_plan_uses_the_unambiguous_provider_display_name(self):
        for names, expected in ((["Google AI Ultra"], "Google AI Ultra"),
                                ([" Google AI Pro ", "Google AI Pro"], "Google AI Pro"),
                                (["Google AI Pro", "Google AI Ultra"], ""), ([], ""),
                                (["Google AI Ultra", None], ""), ([""], "")):
            with self.subTest(names=names):
                self.assertEqual(usage.parse_antigravity_plan(licenses(*names)), expected)
        for body in (None, {}, {"licenses": "Google AI Ultra"}):
            with self.subTest(body=body), self.assertRaises(usage.UsageError):
                usage.parse_antigravity_plan(body)

    def test_credential_reads_json_or_go_keyring_envelope_without_writing(self):
        credential = {"auth_method": "consumer", "id_token_email": "Alice@EXAMPLE.com",
                      "token": {"access_token": "fake-access-token", "refresh_token": "fake-refresh-token"}}
        raw = json.dumps(credential)
        encoded = "go-keyring-base64:" + base64.b64encode(raw.encode()).decode()
        for text in (raw, encoded):
            with self.subTest(encoded=text == encoded), mock.patch.object(usage.sys, "platform", "darwin"), \
                    mock.patch.object(usage.subprocess, "run", return_value=SimpleNamespace(
                        returncode=0, stdout=text)) as run:
                self.assertEqual(usage._antigravity_credentials(), ("alice@example.com", "fake-access-token"))
            self.assertEqual(run.call_args.args[0], ["/usr/bin/security", "find-generic-password",
                "-s", "gemini", "-a", "antigravity", "-w"])
            self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)

    def test_unavailable_or_nonconsumer_credentials_never_supply_a_token(self):
        cases = ["not-json", "go-keyring-base64:not-base64", json.dumps([]),
                 json.dumps({"auth_method": "adc", "id_token_email": "alice@example.com",
                             "token": {"access_token": "fake-token"}}),
                 json.dumps({"auth_method": "consumer", "id_token_email": "alice@example.com",
                             "token": {"access_token": "fake-token\n"}})]
        for raw in cases:
            with self.subTest(raw=raw), mock.patch.object(usage.sys, "platform", "darwin"), \
                    mock.patch.object(usage.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=raw)):
                self.assertEqual(usage._antigravity_credentials(), ("", ""))
        with mock.patch.object(usage.sys, "platform", "linux"), mock.patch.object(usage.subprocess, "run") as run:
            self.assertEqual(usage._antigravity_credentials(), ("", ""))
            run.assert_not_called()
        with mock.patch.object(usage.sys, "platform", "darwin"), \
                mock.patch.object(usage.subprocess, "run", side_effect=subprocess.TimeoutExpired("security", 1.5)):
            self.assertEqual(usage._antigravity_credentials(), ("", ""))

    def test_license_request_identifies_madison_and_never_follows_redirects(self):
        connection = mock.Mock()
        connection.getresponse.return_value = SimpleNamespace(
            status=200, read=lambda limit: json.dumps(licenses("Google AI Ultra")).encode())
        with mock.patch.object(usage.http.client, "HTTPSConnection", return_value=connection) as connect:
            self.assertEqual(usage.antigravity_licenses("fake-token"), licenses("Google AI Ultra"))
        connect.assert_called_once_with("aicode.googleapis.com", timeout=usage.ANTIGRAVITY_PLAN_TIMEOUT_SEC)
        connection.request.assert_called_once_with("GET", "/v1alpha:fetchLicenses", headers={
            "Authorization": "Bearer fake-token", "Accept": "application/json", "User-Agent": "madison-hub/usage"})
        connection.close.assert_called_once_with()
        connection.getresponse.return_value = SimpleNamespace(status=302)
        with mock.patch.object(usage.http.client, "HTTPSConnection", return_value=connection), \
                self.assertRaisesRegex(usage.UsageError, "HTTP 302"):
            usage.antigravity_licenses("fake-token")

    def test_license_errors_do_not_expose_response_or_credential(self):
        secret = "fake-secret-token"
        for status, raw in ((401, secret.encode()), (200, secret.encode()),
                            (200, b"[]"), (200, b"x" * 1_048_577)):
            connection = mock.Mock()
            connection.getresponse.return_value = SimpleNamespace(status=status, read=lambda limit: raw)
            with self.subTest(status=status, length=len(raw)), \
                    mock.patch.object(usage.http.client, "HTTPSConnection", return_value=connection), \
                    self.assertRaises(usage.UsageError) as error:
                usage.antigravity_licenses(secret)
            self.assertNotIn(secret, str(error.exception))
            connection.close.assert_called_once_with()
        connection = mock.Mock()
        connection.request.side_effect = OSError(secret)
        with mock.patch.object(usage.http.client, "HTTPSConnection", return_value=connection), \
                self.assertRaises(usage.UsageError) as error:
            usage.antigravity_licenses(secret)
        self.assertNotIn(secret, str(error.exception))


class AntigravityParseTests(unittest.TestCase):
    def test_remaining_fraction_is_converted_to_used_percent(self):
        for fraction, expected in ((1, 0), (0.75, 25), (0, 100)):
            with self.subTest(fraction=fraction):
                result = usage.parse_antigravity(response(fraction))
                self.assertEqual([(w["title"], w["pct"]) for w in result], [("7d Gemini Models", expected)])
                self.assertEqual(result[0]["resets_at"], usage.to_epoch("2099-01-01T00:00:00Z"))

    def test_groups_and_multiple_windows_remain_distinct(self):
        body = response()
        groups = body["command"]["data"]["groups"]
        second = copy.deepcopy(groups[0])
        second["name"] = "Claude Models"
        second["buckets"][0]["id"] = "claude-weekly"
        hourly = {**second["buckets"][0], "window": "five_hour", "id": "claude-session"}
        second["buckets"].append(hourly)
        groups.append(second)
        self.assertEqual([w["title"] for w in usage.parse_antigravity(body)],
                         ["7d Gemini Models", "7d Claude Models", "5h Claude Models"])

    def test_same_period_buckets_use_their_ids_to_avoid_collisions(self):
        body = response()
        buckets = body["command"]["data"]["groups"][0]["buckets"]
        buckets.append({**buckets[0], "id": "gemini-weekly-extra"})
        self.assertEqual([w["title"] for w in usage.parse_antigravity(body)],
                         ["7d Gemini Models (gemini-weekly)", "7d Gemini Models (gemini-weekly-extra)"])

    def test_invalid_fractions_fail_instead_of_showing_zero(self):
        for fraction in (None, True, False, "0.5", -0.01, 1.01, float("nan"), float("inf")):
            with self.subTest(fraction=fraction), self.assertRaises(usage.UsageError):
                usage.parse_antigravity(response(fraction))

    def test_missing_fraction_and_duplicate_identity_fail(self):
        for field in ("remaining_fraction", "id", "window"):
            body = response()
            del body["command"]["data"]["groups"][0]["buckets"][0][field]
            with self.subTest(field=field), self.assertRaises(usage.UsageError):
                usage.parse_antigravity(body)
        body = response()
        buckets = body["command"]["data"]["groups"][0]["buckets"]
        buckets.append(dict(buckets[0]))
        with self.assertRaises(usage.UsageError):
            usage.parse_antigravity(body)

    def test_unused_window_and_absent_reset_still_have_valid_usage(self):
        for raw in ("1970-01-01T00:00:00Z", 0, "", None):
            body = response(1)
            bucket = body["command"]["data"]["groups"][0]["buckets"][0]
            bucket["reset_time"] = raw
            with self.subTest(reset=raw):
                windows = usage._finish(usage.parse_antigravity(body))
                self.assertEqual((windows[0]["pct"], windows[0]["resets_at"], windows[0]["left"]), (0, None, ""))
        del bucket["reset_time"]
        self.assertIsNone(usage.parse_antigravity(body)[0]["resets_at"])

    def test_corrupt_reset_does_not_replace_last_success(self):
        for raw in ("invalid time", -1, True, float("nan")):
            body = response()
            body["command"]["data"]["groups"][0]["buckets"][0]["reset_time"] = raw
            with self.subTest(reset=raw), self.assertRaises(usage.UsageError):
                usage.parse_antigravity(body)

    def test_error_empty_or_other_command_does_not_look_like_usage(self):
        for body in ({}, [], {**response(), "status": "ERROR"},
                     {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": []}}},
                     {"status": "SUCCESS", "command": {"name": "models", "data": {"groups": []}}}):
            with self.subTest(body=body), self.assertRaises(usage.UsageError):
                usage.parse_antigravity(body)


class AntigravityCommandTests(unittest.TestCase):
    def test_uses_dedicated_read_command_and_disables_auto_update(self):
        result = SimpleNamespace(returncode=0, stdout=json.dumps(response()))
        with mock.patch.object(usage.CFG, "agy_bin", "/fake/bin/agy"), \
                mock.patch.object(usage.subprocess, "run", return_value=result) as run:
            self.assertEqual(usage.antigravity_usage(), response())
        self.assertEqual(run.call_args.args[0], ["/fake/bin/agy", "usage", "--json"])
        kw = run.call_args.kwargs
        self.assertEqual(kw["stdin"], subprocess.DEVNULL)
        self.assertEqual(kw["stderr"], subprocess.DEVNULL)
        self.assertEqual(kw["timeout"], usage.ANTIGRAVITY_TIMEOUT_SEC)
        self.assertEqual(kw["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"], "true")

    def test_errors_do_not_expose_cli_output(self):
        secret = "test-secret-value alice@example.com"
        cases = [SimpleNamespace(returncode=1, stdout=secret),
                 SimpleNamespace(returncode=0, stdout=secret),
                 SimpleNamespace(returncode=0, stdout=json.dumps([secret]))]
        for result in cases:
            with mock.patch.object(usage.subprocess, "run", return_value=result):
                with self.assertRaises(usage.UsageError) as error:
                    usage.antigravity_usage()
                self.assertNotIn(secret, str(error.exception))
        with mock.patch.object(usage.subprocess, "run", side_effect=subprocess.TimeoutExpired("agy", 40, output=secret)):
            with self.assertRaisesRegex(usage.UsageError, "시간 초과") as error:
                usage.antigravity_usage()
            self.assertNotIn(secret, str(error.exception))
        invalid = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        with mock.patch.object(usage.subprocess, "run", side_effect=invalid):
            with self.assertRaisesRegex(usage.UsageError, "인코딩 오류"):
                usage.antigravity_usage()


class AntigravityCollectionTests(AccountsBase):
    def setUp(self):
        super().setUp()
        self.key = str(self.home / ".gemini" / "antigravity-cli")
        self.slot = {"key": self.key, "label": "Antigravity", "account": ""}
        patch = mock.patch.object(usage, "_antigravity_account", side_effect=lambda home=None: self.slot["account"])
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(usage, "_antigravity_credentials", return_value=("", ""))
        self.credentials = patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(usage, "_discover", side_effect=lambda provider, home=None:
                                  [dict(self.slot)] if provider == "antigravity" else [])
        patch.start()
        self.addCleanup(patch.stop)

    def test_unknown_account_does_not_adopt_gemini_history(self):
        with mock.patch.object(usage, "antigravity_usage", return_value=response()):
            view = usage.refresh(("antigravity",))["antigravity"][0]
        self.assertEqual((view["account"], view["email"], view["plan"]), ("", "", ""))
        self.assertEqual(view["windows"][0]["pct"], 25)
        self.assertTrue(view["updated"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM usage_history").fetchone()[0], 0)
        self.assertEqual(usage.history(self.conn)["antigravity"][0]["windows"], {})

    def test_known_subscription_account_records_separate_provider_history(self):
        self.slot["account"] = "alice@example.com"
        with mock.patch.object(usage, "antigravity_usage", return_value=response()):
            usage.refresh(("antigravity",))
        rows = self.conn.execute("SELECT provider, account, pct FROM usage_history").fetchall()
        self.assertEqual([tuple(r) for r in rows], [("antigravity", "alice@example.com", 25)])

    def test_failure_keeps_success_timestamp_and_windows_without_new_history(self):
        self.slot["account"] = "alice@example.com"
        with mock.patch.object(usage, "antigravity_usage", return_value=response()):
            before = usage.refresh(("antigravity",))["antigravity"][0]
        with mock.patch.object(usage, "antigravity_usage", return_value=response(None)) as fetch:
            after = usage.refresh(("antigravity",))["antigravity"][0]
            usage.refresh(("antigravity",))
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual((after["updated"], after["windows"]), (before["updated"], before["windows"]))
        self.assertIn("5분", after["error"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM usage_history").fetchone()[0], 1)

    def test_retry_at_backoff_boundary(self):
        with mock.patch.object(usage, "antigravity_usage", side_effect=usage.UsageError("조회 실패")):
            with self.assertRaises(usage.UsageError):
                usage.collect_antigravity(self.slot, 1000)
        with mock.patch.object(usage, "antigravity_usage", return_value=response()) as fetch:
            with self.assertRaises(usage.UsageError):
                usage.collect_antigravity(self.slot, 1299)
            fetch.assert_not_called()
            usage.collect_antigravity(self.slot, 1300)
            fetch.assert_called_once_with()

    def test_login_change_during_query_discards_result_and_hides_old_value(self):
        self.slot["account"] = "alice@example.com"
        with mock.patch.object(usage, "antigravity_usage", return_value=response()):
            usage.refresh(("antigravity",))
        with mock.patch.object(usage, "_antigravity_account", side_effect=["alice@example.com", "bob@example.com"]), \
                mock.patch.object(usage, "antigravity_usage", return_value=response(0.5)):
            after = usage.refresh(("antigravity",))["antigravity"][0]
        self.assertEqual(after["account"], "bob@example.com")
        self.assertEqual(after["windows"], [])
        self.assertIn("계정 변경", after["error"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM usage_history").fetchone()[0], 1)

    def test_login_change_on_failure_also_hides_old_value(self):
        self.slot["account"] = "alice@example.com"
        with mock.patch.object(usage, "antigravity_usage", return_value=response()):
            usage.refresh(("antigravity",))
        with mock.patch.object(usage, "_antigravity_account", side_effect=["alice@example.com", ""]), \
                mock.patch.object(usage, "antigravity_usage", side_effect=usage.UsageError("조회 실패")):
            after = usage.refresh(("antigravity",))["antigravity"][0]
        self.assertEqual(after["account"], "")
        self.assertEqual(after["windows"], [])

    def test_changed_login_does_not_inherit_previous_login_backoff(self):
        with mock.patch.object(usage, "antigravity_usage", side_effect=usage.UsageError("조회 실패")):
            with self.assertRaises(usage.UsageError):
                usage.collect_antigravity(self.slot, 1000)
        self.slot["account"] = "bob@example.com"
        with mock.patch.object(usage, "antigravity_usage", return_value=response()) as fetch:
            usage.collect_antigravity(self.slot, 1001)
            fetch.assert_called_once_with()

    def test_plan_is_collected_after_cli_refresh_and_recorded_with_account(self):
        self.slot["account"] = "alice@example.com"
        self.credentials.return_value = (self.slot["account"], "fake-token")
        calls = []
        with mock.patch.object(usage, "antigravity_usage", side_effect=lambda: (calls.append("usage"), response())[1]), \
                mock.patch.object(usage, "antigravity_licenses", side_effect=lambda token:
                                  (calls.append("plan"), licenses("Google AI Ultra"))[1]):
            view = usage.refresh(("antigravity",))["antigravity"][0]
        self.assertEqual(calls, ["usage", "plan"])
        self.assertEqual((view["plan"], view["error"]), ("Google AI Ultra", ""))
        self.assertNotIn("plan_live", view)
        rows = self.conn.execute("SELECT provider,account,plan FROM usage_plan_history").fetchall()
        self.assertEqual([tuple(row) for row in rows], [("antigravity", "alice@example.com", "Google AI Ultra")])

    def test_plan_ttl_and_token_rotation_control_network_requests(self):
        self.slot["account"] = "alice@example.com"
        self.credentials.return_value = (self.slot["account"], "fake-token")
        with mock.patch.object(usage, "antigravity_licenses", return_value=licenses("Google AI Ultra")) as fetch:
            self.assertEqual(usage._antigravity_plan(self.key, self.slot["account"], 1000), ("Google AI Ultra", True))
            self.assertEqual(usage._antigravity_plan(self.key, self.slot["account"], 4599), ("Google AI Ultra", True))
            self.assertEqual(fetch.call_count, 1)
            usage._antigravity_plan(self.key, self.slot["account"], 4600)
            self.assertEqual(fetch.call_count, 2)
            self.credentials.return_value = (self.slot["account"], "fake-rotated-token")
            usage._antigravity_plan(self.key, self.slot["account"], 4601)
            self.assertEqual(fetch.call_count, 3)
        self.assertNotIn("fake-rotated-token", repr(usage._st(self.key)))

    def test_failed_plan_refresh_keeps_quota_and_retries_after_backoff(self):
        self.slot["account"] = "alice@example.com"
        self.credentials.return_value = (self.slot["account"], "fake-token")
        with mock.patch.object(usage, "antigravity_usage", return_value=response()), \
                mock.patch.object(usage, "antigravity_licenses", side_effect=ValueError("fake-secret-token")) as fetch:
            with self.assertLogs("madison.usage", "INFO") as logs:
                first = usage.collect_antigravity(self.slot, 1000)
            second = usage.collect_antigravity(self.slot, 1599)
            self.assertEqual(fetch.call_count, 1)
            usage.collect_antigravity(self.slot, 1600)
            self.assertEqual(fetch.call_count, 2)
        self.assertEqual(first["windows"], second["windows"])
        self.assertFalse(first["plan_live"])
        self.assertNotIn("fake-secret-token", " ".join(logs.output))

    def test_stale_plan_fallback_does_not_create_new_plan_history(self):
        self.slot["account"] = "alice@example.com"
        self.credentials.return_value = (self.slot["account"], "fake-token")
        with mock.patch.object(usage, "antigravity_usage", return_value=response()), \
                mock.patch.object(usage, "antigravity_licenses", return_value=licenses("Google AI Ultra")):
            usage.refresh(("antigravity",))
        self.conn.execute("DELETE FROM usage_plan_history")
        self.credentials.return_value = (self.slot["account"], "fake-rotated-token")
        with mock.patch.object(usage, "antigravity_usage", return_value=response(0.5)), \
                mock.patch.object(usage, "antigravity_licenses", side_effect=usage.UsageError("HTTP 503")):
            view = usage.refresh(("antigravity",))["antigravity"][0]
        self.assertEqual((view["plan"], view["error"]), ("Google AI Ultra", ""))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM usage_plan_history").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM usage_history").fetchone()[0], 2)

    def test_unknown_or_mismatched_account_never_sends_a_license_request(self):
        self.credentials.return_value = ("bob@example.com", "fake-bob-token")
        with mock.patch.object(usage, "antigravity_licenses") as fetch:
            self.assertEqual(usage._antigravity_plan(self.key, "", 1000), ("", False))
            self.assertEqual(usage._antigravity_plan(self.key, "alice@example.com", 1001), ("", False))
        fetch.assert_not_called()

    def test_changed_account_cannot_inherit_another_accounts_plan(self):
        self.slot["account"] = "alice@example.com"
        self.credentials.return_value = (self.slot["account"], "fake-token")
        with mock.patch.object(usage, "antigravity_usage", return_value=response()), \
                mock.patch.object(usage, "antigravity_licenses", return_value=licenses("Google AI Ultra")):
            usage.refresh(("antigravity",))
        self.slot["account"] = "bob@example.com"
        self.credentials.return_value = (self.slot["account"], "fake-bob-token")
        with mock.patch.object(usage, "antigravity_usage", return_value=response()), \
                mock.patch.object(usage, "antigravity_licenses", side_effect=usage.UsageError("HTTP 503")):
            view = usage.refresh(("antigravity",))["antigravity"][0]
        self.assertEqual((view["account"], view["plan"]), ("bob@example.com", ""))

    def test_login_change_during_license_query_discards_both_plan_and_quota(self):
        self.slot["account"] = "alice@example.com"
        self.credentials.return_value = (self.slot["account"], "fake-token")
        with mock.patch.object(usage, "_antigravity_account", side_effect=["alice@example.com", "bob@example.com"]), \
                mock.patch.object(usage, "antigravity_usage", return_value=response()), \
                mock.patch.object(usage, "antigravity_licenses", return_value=licenses("Google AI Ultra")):
            view = usage.refresh(("antigravity",))["antigravity"][0]
        self.assertEqual((view["account"], view["plan"], view["windows"]), ("bob@example.com", "", []))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM usage_plan_history").fetchone()[0], 0)

    def test_ambiguous_current_licenses_clear_the_previous_label(self):
        self.slot["account"] = "alice@example.com"
        self.credentials.return_value = (self.slot["account"], "fake-token")
        with mock.patch.object(usage, "antigravity_licenses", return_value=licenses("Google AI Ultra")):
            usage._antigravity_plan(self.key, self.slot["account"], 1000)
        with mock.patch.object(usage, "antigravity_licenses", return_value=licenses("Google AI Pro", "Google AI Ultra")):
            self.assertEqual(usage._antigravity_plan(self.key, self.slot["account"], 4600), ("", False))


class AntigravityDiscoveryTests(unittest.TestCase):
    def test_account_rule_failure_becomes_unknown_without_disclosing_error(self):
        with mock.patch.object(usage.accounts, "resolve", side_effect=ValueError("private details")):
            self.assertEqual(usage._antigravity_account(Path("/temporary/test-home")), "")

    def test_disabled_or_missing_cli_never_creates_a_card(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".gemini/antigravity-cli").mkdir(parents=True)
            with mock.patch.object(usage.CFG, "usage_antigravity_enabled", False), \
                    mock.patch.object(usage.shutil, "which") as which:
                self.assertEqual(usage._discover("antigravity", home), [])
                which.assert_not_called()
            with mock.patch.object(usage.CFG, "usage_antigravity_enabled", True), \
                    mock.patch.object(usage.shutil, "which", return_value=None):
                self.assertEqual(usage._discover("antigravity", home), [])

    def test_explicit_opt_in_discovers_only_the_current_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".gemini/antigravity-cli").mkdir(parents=True)
            (home / ".antigravity-other").mkdir()
            with mock.patch.object(usage.CFG, "usage_antigravity_enabled", True), \
                    mock.patch.object(usage.shutil, "which", return_value="/fake/agy"), \
                    mock.patch.object(usage.accounts, "resolve", return_value="") as resolve:
                found = usage._discover("antigravity", home)
            self.assertEqual(found, [{"key": str(home / ".gemini/antigravity-cli"),
                                      "label": "Antigravity", "account": ""}])
            resolve.assert_called_once_with("antigravity", os.environ, home=home, headless=False)

    def test_config_opt_in_polling_and_local_binary_fallback(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(Path, "home", return_value=Path(tmp)), \
                mock.patch("shutil.which", return_value=None), \
                mock.patch.object(config, "_load_env", return_value={}), \
                mock.patch.dict(os.environ, {}, clear=True):
            path = Path(tmp) / ".local/bin/agy"
            path.parent.mkdir(parents=True)
            path.write_text("")
            self.assertEqual(config._find_agy(), str(path))
            cfg = config.Config()
            self.assertFalse(cfg.usage_antigravity_enabled)
            self.assertEqual(cfg.usage_antigravity_poll_sec, 180)
            with mock.patch.object(config, "_load_env", return_value={"USAGE_ANTIGRAVITY": "1",
                    "USAGE_ANTIGRAVITY_POLL_SEC": "15", "AGY_BIN": "/custom/agy"}):
                cfg = config.Config()
            self.assertTrue(cfg.usage_antigravity_enabled)
            self.assertEqual(cfg.usage_antigravity_poll_sec, 60)
            self.assertEqual(cfg.agy_bin, "/custom/agy")
