"""Antigravity integration, using only temporary files and fake credentials."""
import base64
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / "collector" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agy = load("test_agy", "antigravity.py")
worker = load("test_agy_worker", "worker.py")
account = load("test_agy_account", "account.py")


class AntigravityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.mad = self.root / "madison"
        self.mad.mkdir()
        (self.mad / "env").write_text("MADISON_URL=http://127.0.0.1:9\nMADISON_TOKEN=fake-token\n")
        (self.mad / "version.json").write_text('{"version":"test","audit_revision":2}')
        self.transcript = self.root / "transcript_full.jsonl"
        self.owner = {"pid": 42, "start": "Thu Dec 3 10:00:00 2026", "frontend": "cli"}
        self.payload = {"conversationId": "conversation-1", "rootConversationId": "conversation-1",
                        "cwd": str(self.root), "transcriptPath": str(self.transcript),
                        "modelName": "model-a", "lastUserInput": "Do the same thing"}
        self.write_rows(self.user(0))
        p = patch.object(agy, "account_for", return_value="alice@example.com")
        p.start(); self.addCleanup(p.stop)
        p = patch.object(worker, "_antigravity_module", return_value=agy)
        p.start(); self.addCleanup(p.stop)
        p = patch.object(agy, "process_start", return_value="")
        self.process_start = p.start(); self.addCleanup(p.stop)

    @staticmethod
    def user(step):
        return {"type": "USER_INPUT", "source": "USER_EXPLICIT", "step_index": step,
                "created_at": "2026-12-03T00:00:00Z", "content": "Do the same thing"}

    @staticmethod
    def planner(step, model="model-a", input_tokens=20, cache=80, output=5):
        return {"type": "PLANNER_RESPONSE", "status": "DONE", "step_index": step,
                "created_at": "2026-12-03T01:00:00Z", "model": model,
                "input_tokens": input_tokens, "cache_read_tokens": cache, "output_tokens": output,
                "thinking": "not a numeric usage count", "content": "Completed"}

    def write_rows(self, *rows, append=False):
        with self.transcript.open("a" if append else "w") as stream:
            stream.writelines(json.dumps(row) + "\n" for row in rows)

    def hook(self, name, **fields):
        return agy.handle_hook(self.mad, name, {**self.payload, **fields}, owner=self.owner)

    def jobs(self):
        return [json.loads(path.read_text()) for path in sorted((self.mad / "pending").glob("*.json"))]

    def events(self):
        return [job["event"] for job in self.jobs()]

    def test_model_loops_deduplicate_but_identical_next_prompt_is_a_new_turn(self):
        self.hook("SessionStart")
        self.hook("PreInvocation", invocationNum=0, initialNumSteps=1)
        self.hook("PreInvocation", invocationNum=1, initialNumSteps=5)
        self.hook("Stop", fullyIdle=True)
        self.write_rows(self.user(6), append=True)
        self.hook("PreInvocation", invocationNum=0, initialNumSteps=7)
        self.hook("PreInvocation", invocationNum=1, initialNumSteps=10)
        self.hook("Stop", fullyIdle=True)
        prompts = [event for event in self.events() if event["event"] == "prompt"]
        self.assertEqual(len(prompts), 2)
        self.assertNotEqual(prompts[0]["event_id"], prompts[1]["event_id"])
        self.assertEqual(sum(e["event"] == "turn_done" for e in self.events()), 2)
        self.assertFalse(any(e["event"] == "session_end" for e in self.events()))

    def test_forced_continuation_reuses_turn_id_without_a_new_prompt(self):
        self.hook("PreInvocation")
        self.hook("Stop", fullyIdle=True)
        self.hook("PreInvocation", invocationNum=2)
        self.hook("Stop", fullyIdle=True, continuationActive=True)
        self.assertEqual(sum(e["event"] == "prompt" for e in self.events()), 1)
        completed = [e for e in self.events() if e["event"] == "turn_done"]
        updates = [e for e in self.events() if e["event"] == "turn_update"]
        self.assertEqual(len(completed), 1)
        self.assertEqual(len(updates), 1)
        self.assertNotEqual(completed[0]["event_id"], updates[0]["event_id"])
        self.assertEqual(completed[0]["detail"]["turn_id"], updates[0]["detail"]["turn_id"])

    def test_subagent_does_not_repeat_human_prompt(self):
        self.hook("PreInvocation", rootConversationId="parent-session")
        self.hook("Stop", rootConversationId="parent-session", fullyIdle=True)
        self.assertFalse(any(e["event"] == "prompt" for e in self.events()))
        self.assertTrue(all(e["detail"]["frontend"] == "auto" for e in self.events()))

    def test_process_exit_is_separate_from_stop_and_reused_pid_is_not_live(self):
        self.hook("PreInvocation")
        self.hook("Stop", fullyIdle=True)
        self.assertEqual(agy.reap_exited(self.mad, {42: {"start": self.owner["start"]}}), (True, False))
        self.assertEqual(agy.reap_exited(self.mad, {42: {"start": "new-process"}}), (False, True))
        self.assertEqual(agy.reap_exited(self.mad, {}), (False, False))
        ended = [e for e in self.events() if e["event"] == "session_end"]
        self.assertEqual(len(ended), 1)
        self.assertEqual(ended[0]["detail"]["reason"], "process_exit")

    def test_lookup_failure_does_not_end_and_resume_updates_owner(self):
        self.hook("PreInvocation")
        with patch.object(agy, "process_table", return_value=None):
            self.assertEqual(agy.reap_exited(self.mad), (True, False))
        self.owner = {**self.owner, "pid": 55, "start": "new-process"}
        self.hook("PreInvocation")
        self.assertEqual(agy.reap_exited(self.mad, {55: {"start": "new-process"}}), (True, False))
        self.assertFalse(any(e["event"] == "session_end" for e in self.events()))

    def test_resume_after_process_table_snapshot_is_rechecked_under_lock(self):
        self.hook("PreInvocation")
        stale = {42: {"start": self.owner["start"]}}
        self.owner = {**self.owner, "pid": 55, "start": "new-process"}
        self.hook("PreInvocation")
        self.process_start.return_value = "new-process"
        self.assertEqual(agy.reap_exited(self.mad, stale), (True, False))
        self.process_start.assert_called_with(55)
        self.assertFalse(any(e["event"] == "session_end" for e in self.events()))

    def test_owner_detection_and_headless_classification(self):
        table = {1: {"ppid": 0, "start": "old", "command": "launchd"},
                 22: {"ppid": 42, "start": "now", "command": "sh -c python3 hook.py"},
                 42: {"ppid": 1, "start": "then", "command": "/opt/bin/agy -p 'a prompt'"}}
        self.assertEqual(agy.owner_process(table, 22), {"pid": 42, "start": "then", "frontend": "auto"})
        table[42]["command"] = "agy --prompt-interactive hello"
        self.assertEqual(agy.owner_process(table, 22)["frontend"], "cli")
        self.assertIsNone(agy.owner_process(table, 99))

    def test_owner_detection_survives_text_that_is_not_shell_syntax(self):
        # ps prints argv unquoted; an apostrophe in the prompt used to make
        # shlex.split raise, leaving the session without an owner (2026-12-16).
        for prompt in ("Read the repository's README", 'Say "hi', "Ends with a backslash \\"):
            with self.subTest(prompt=prompt):
                table = {22: {"ppid": 42, "start": "now", "command": "sh -c python3 hook.py"},
                         42: {"ppid": 1, "start": "then",
                              "command": "/Users/me/.local/bin/agy --print-timeout 300s -p " + prompt}}
                self.assertEqual(agy.owner_process(table, 22), {"pid": 42, "start": "then", "frontend": "auto"})

    def test_owner_found_after_failed_lookup_keeps_the_same_session(self):
        with patch.object(agy, "owner_process", return_value=None):
            agy.handle_hook(self.mad, "PreInvocation", self.payload)
        self.hook("PostInvocation")
        self.hook("Stop", fullyIdle=True)
        events = [e["event"] for e in self.events()]
        self.assertEqual(events.count("session_start"), 1)
        self.assertEqual(events.count("prompt"), 1)
        state = json.loads(agy.state_path(self.mad, "conversation-1").read_text())
        self.assertEqual(state["owner"], self.owner)
        self.assertEqual(state["frontend"], "cli")
        # A different known owner is still a resume and starts a new generation.
        self.owner = {**self.owner, "pid": 55, "start": "new-process"}
        self.hook("PreInvocation")
        self.assertEqual([e["event"] for e in self.events()].count("session_start"), 2)

    def test_ownerless_session_ends_after_hook_silence_even_without_ps(self):
        path = agy.state_path(self.mad, "conversation-1")
        old = lambda: path.stat().st_mtime - agy.OWNERLESS_QUIET_SECONDS - 1
        with patch.object(agy, "owner_process", return_value=None):
            agy.handle_hook(self.mad, "PreInvocation", self.payload)
            # A long tool call inside a turn sends no hooks; it is not cut.
            stamp = old(); os.utime(path, (stamp, stamp))
            self.assertEqual(agy.reap_exited(self.mad, {}), (False, False))
            agy.handle_hook(self.mad, "Stop", {**self.payload, "fullyIdle": True})
        self.assertEqual(agy.reap_exited(self.mad, {}), (False, False))
        stamp = old(); os.utime(path, (stamp, stamp))
        with patch.object(agy, "process_table", return_value=None):
            self.assertEqual(agy.reap_exited(self.mad), (False, True))
        self.assertEqual(agy.reap_exited(self.mad, {}), (False, False))
        ended = [e for e in self.events() if e["event"] == "session_end"]
        self.assertEqual(len(ended), 1)
        self.assertEqual(ended[0]["detail"]["reason"], "owner_unknown_idle")
        # Activity after the safety net is a new generation, like a resume.
        self.hook("PreInvocation")
        self.assertEqual([e["event"] for e in self.events()].count("session_start"), 2)

    def test_damaged_state_files_do_not_stop_the_reaper(self):
        directory = self.mad / "antigravity"
        directory.mkdir()
        (directory / "empty.json").write_text("")
        (directory / "no-sid.json").write_text('{"owner": {"pid": 42, "start": "then"}}')
        (directory / "no-pid.json").write_text('{"sid": "damaged", "owner": {}}')
        stamp = (directory / "no-pid.json").stat().st_mtime - agy.OWNERLESS_QUIET_SECONDS - 1
        os.utime(directory / "no-pid.json", (stamp, stamp))
        # The real process_start raises TypeError on pid None, which aborted
        # the whole worker run before any queued event was sent.
        self.process_start.side_effect = AssertionError("damaged owner reached process_start")
        self.assertEqual(agy.reap_exited(self.mad, {}), (False, True))
        ended = [e for e in self.events() if e["event"] == "session_end"]
        self.assertEqual([e["session_id"] for e in ended], ["damaged"])

    def test_template_never_changes_tool_approval_policy(self):
        template = json.loads((ROOT / "collector/antigravity-hooks.template.json").read_text())["madison"]
        self.assertNotIn("PreToolUse", template)
        self.assertNotIn("PermissionRequest", template)
        self.assertNotIn("SessionEnd", template)
        clean_env = {**os.environ, "HOME": str(self.root), "MADISON_SUPPRESS": "1"}
        run = subprocess.run([sys.executable, str(ROOT / "collector/antigravity.py"), "hook", "Stop"],
                             input="not valid JSON", text=True, capture_output=True, env=clean_env, check=True)
        self.assertEqual(json.loads(run.stdout), {})

    def test_transcript_usage_does_not_subtract_cache_or_estimate_thinking(self):
        self.write_rows(self.user(0), self.planner(1), self.planner(2, input_tokens=7, cache=120, output=8))
        summary = agy.transcript_summary(self.transcript)
        self.assertEqual(summary["tokens"]["cum"], {"model-a": {"in": 27, "out": 13, "cr": 200, "cw": 0, "th": 0}})
        self.assertEqual(summary["summary"], "Completed")
        snap = worker.snapshot(self.transcript, "antigravity", "s", "audit")
        self.assertTrue(snap["complete"])
        self.assertNotIn("content", snap["samples"][0])

    def test_updated_step_records_and_model_switch_use_per_model_counters(self):
        self.write_rows(self.planner(1, input_tokens=10), self.planner(1, input_tokens=20),
                        self.planner(2, model="model-b", input_tokens=30))
        summary = agy.transcript_summary(self.transcript)
        self.assertEqual(summary["tokens"]["cum"]["model-a"]["in"], 20)
        self.assertEqual(summary["tokens"]["cum"]["model-b"]["in"], 30)
        self.assertEqual(len(agy.snapshot(self.transcript, "s", "audit")["samples"]), 2)

    def test_malformed_usage_cannot_be_a_complete_snapshot(self):
        self.write_rows(self.planner(1, input_tokens=-1))
        self.assertFalse(agy.snapshot(self.transcript, "s", "r")["complete"])
        with self.transcript.open("a") as stream:
            stream.write('{"partial":')
        self.assertEqual(agy.snapshot(self.transcript, "s", "r")["issue"], "incomplete_source")

    def test_delayed_stop_keeps_original_transcript_boundary(self):
        self.hook("PreInvocation")
        self.write_rows(self.planner(1), append=True)
        self.hook("Stop", fullyIdle=True)
        self.write_rows(self.user(2), self.planner(3, input_tokens=999), append=True)
        client = worker.Worker(self.mad, user_root=self.root)
        sent = []
        with patch.object(client, "request", side_effect=lambda route, body=None: sent.append((route, body)) or {}), \
                patch.object(agy, "reap_exited", return_value=(True, False)):
            client.run()
        stop = next(body for _, body in sent if body["event"] == "turn_done")
        self.assertEqual(stop["detail"]["tokens"]["cum"]["model-a"]["in"], 20)

    def test_failed_delivery_retries_same_event_and_end_reconciles_original_hours(self):
        self.hook("PreInvocation")
        self.write_rows(self.planner(1), append=True)
        agy.reap_exited(self.mad, {})
        client = worker.Worker(self.mad, user_root=self.root)
        original = [e["event_id"] for e in self.events()]
        with patch.object(client, "request", side_effect=OSError("offline")):
            client.run()
        self.assertEqual([e["event_id"] for e in self.events()], original)
        sent = []
        def request(route, body=None):
            sent.append((route, body))
            return {"status": "corrected"}
        with patch.object(client, "request", side_effect=request):
            client.run()
        end = next(body for route, body in sent if route == "/api/events" and body["event"] == "session_end")
        self.assertNotIn("tokens", end["detail"])
        reconcile = next(body for route, body in sent if route.endswith("reconcile"))
        self.assertEqual(reconcile["samples"][-1]["cum"]["in"], 20)
        self.assertEqual(reconcile["samples"][-1]["ts"], "2026-12-03T01:00:00+00:00")
        self.assertEqual(self.jobs(), [])

    def test_old_account_end_never_reads_tokens_appended_after_resume(self):
        self.hook("PreInvocation")
        self.write_rows(self.planner(1), append=True)
        agy.reap_exited(self.mad, {})
        self.write_rows(self.user(2), self.planner(3, input_tokens=999), append=True)
        self.owner = {**self.owner, "pid": 55, "start": "resumed"}
        with patch.object(agy, "account_for", return_value="bob@example.com"):
            self.hook("PreInvocation")
            self.hook("Stop", fullyIdle=True)
        client = worker.Worker(self.mad, user_root=self.root)
        sent = []
        def request(route, body=None):
            sent.append((route, body))
            return {"status": "corrected"}
        with patch.object(client, "request", side_effect=request), \
                patch.object(agy, "reap_exited", return_value=(True, False)):
            client.run()
        old_end = next(body for route, body in sent if route == "/api/events" and body["event"] == "session_end")
        self.assertEqual(old_end["detail"]["account"], "alice@example.com")
        old_snap = next(body for route, body in sent if route.endswith("reconcile"))
        self.assertEqual(old_snap["samples"][-1]["cum"]["in"], 20)
        self.assertIs(old_snap["account_observed"], True)
        self.assertEqual(old_snap["account"], "alice@example.com")
        stop = next(body for route, body in sent if route == "/api/events" and body["event"] == "turn_done")
        self.assertEqual(stop["detail"]["account"], "bob@example.com")
        self.assertEqual(stop["detail"]["tokens"]["cum"]["model-a"]["in"], 1019)

    def test_current_keychain_email_only_and_no_legacy_gemini_guess(self):
        credential = {"auth_method": "consumer", "id_token_email": "Alice@Example.com", "token": {"access_token": "fake-secret"}}
        for raw in (json.dumps(credential), "go-keyring-base64:" + base64.b64encode(json.dumps(credential).encode()).decode()):
            done = SimpleNamespace(returncode=0, stdout=raw)
            with patch.object(account.sys, "platform", "darwin"), patch.object(account.subprocess, "run", return_value=done):
                self.assertEqual(account.resolve("antigravity", {}, home=self.root), "alice@example.com")
        (self.root / ".gemini").mkdir(exist_ok=True)
        (self.root / ".gemini/google_accounts.json").write_text('{"active":"wrong@example.com"}')
        with patch.object(account.sys, "platform", "darwin"), patch.object(account.subprocess, "run", side_effect=subprocess.TimeoutExpired("security", 1)):
            self.assertEqual(account.resolve("antigravity", {}, home=self.root), "")

    def test_adc_and_api_provider_never_use_consumer_keychain_identity(self):
        with patch.object(account.sys, "platform", "darwin"), patch.object(account.subprocess, "run", side_effect=AssertionError("keychain should not be read")):
            self.assertEqual(account.resolve("antigravity", {"AGY_ADC_AUTH": "true"}, home=self.root), "api:vertex")
            settings = self.root / ".gemini/antigravity-cli/settings.json"
            settings.parent.mkdir(parents=True)
            settings.write_text('{"modelProvider":"gemini"}')
            self.assertEqual(account.resolve("antigravity", {"GEMINI_API_KEY": "fake-key"}, home=self.root),
                             "api:" + account.sha8("fake-key"))


if __name__ == "__main__":
    unittest.main()
