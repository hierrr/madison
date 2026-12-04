"""Antigravity lifecycle and token reconciliation use an isolated in-memory hub."""
import json
import sqlite3
import unittest
from unittest.mock import patch

from fastapi import Request

from server import app, auth, db, reconciliation, report, state, tokens


class AntigravityServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(db.SCHEMA)
        for device in (1, 2):
            self.conn.execute(
                "INSERT INTO devices(id,name,token_hash,created_at) VALUES (?,?,?,?)",
                (device, f"device-{device}", auth.token_hash(f"token-{device}"), "2026-12-01T00:00:00Z"))
        p = patch.object(db, "_conn", self.conn)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.conn.close)

    def emit(self, event, eid, second, **detail):
        return state.ingest(self.conn, 1, {
            "agent": "antigravity", "session_id": "agy-session", "event": event,
            "event_id": eid, "ts": f"2026-12-03T00:00:{second:02d}Z", "project": "acme",
            "detail": {"collection_mode": "hooks", "frontend": "cli", "model": "gemini-test",
                       "account": "alice@example.com", **detail}})

    def session(self):
        return self.conn.execute("SELECT * FROM sessions WHERE agent='antigravity'").fetchone()

    def test_turn_completion_then_process_exit_preserves_single_turn_and_tokens(self):
        self.emit("session_start", "start", 1)
        self.emit("prompt", "prompt", 2, prompt="Fix the sample")
        self.assertEqual(self.session()["state"], "working")
        counts = {"v": 1, "cum": {"gemini-test": {"in": 100, "out": 20, "cr": 300}}}
        self.emit("turn_done", "turn", 3, summary="Fixed", tokens=counts)
        self.assertEqual(self.session()["state"], "awaiting_input")
        self.assertEqual(self.emit("turn_done", "turn", 3, tokens=counts), "duplicate")
        self.emit("session_end", "exit", 4, reason="process_exit", tokens=counts)
        row = self.session()
        self.assertEqual((row["state"], row["end_reason"], row["turns"]), ("ended", "process_exit", 1))
        total = self.conn.execute(
            "SELECT SUM(input),SUM(output),SUM(cache_read),SUM(turns) FROM token_daily WHERE agent='antigravity'").fetchone()
        self.assertEqual(tuple(total), (100, 20, 300, 1))
        self.assertEqual(self.conn.execute("SELECT account FROM token_daily").fetchone()[0], "alice@example.com")

    def test_late_transcript_tail_reconciles_by_model_without_reopening_session(self):
        self.emit("session_start", "start", 1)
        self.emit("turn_done", "turn", 2, tokens={"cum": {"gemini-test": {"in": 100}}})
        self.emit("session_end", "exit", 3, reason="process_exit")
        body = {"agent": "antigravity", "session_id": "agy-session", "run_id": "audit-test",
                "source": "transcript", "complete": True, "samples": [
                    {"ts": "2026-12-03T00:00:02Z", "model": "gemini-test", "cum": {"in": 150}},
                    {"ts": "2026-12-03T00:00:03Z", "model": "claude-test", "cum": {"in": 30}}]}
        result = reconciliation.reconcile(self.conn, 1, body)
        self.assertEqual(result["added_total"], 80)
        reconciliation.reconcile(self.conn, 1, body)
        totals = {r[0]: r[1] for r in self.conn.execute(
            "SELECT model,SUM(input) FROM token_daily WHERE agent='antigravity' GROUP BY model")}
        self.assertEqual(totals, {"gemini-test": 150, "claude-test": 30})
        self.assertEqual((self.session()["state"], self.session()["turns"]), ("ended", 1))

    def test_forced_continuation_updates_state_tokens_and_report_without_extra_turn(self):
        self.emit("prompt", "prompt", 1, prompt="Fix the sample", turn_id="turn-a")
        self.emit("turn_done", "done", 2, summary="First result", turn_id="turn-a",
                  tokens={"cum": {"gemini-test": {"in": 100, "out": 20}}})
        self.emit("heartbeat", "continue", 3)
        self.assertEqual(self.session()["state"], "working")
        self.emit("turn_update", "update", 4, summary="Verified final result", turn_id="turn-a",
                  tokens={"cum": {"gemini-test": {"in": 150, "out": 25}}})
        self.assertEqual((self.session()["state"], self.session()["turns"], self.session()["last_summary"]),
                         ("awaiting_input", 1, "Verified final result"))
        self.assertEqual(tuple(self.conn.execute(
            "SELECT SUM(input),SUM(output),SUM(turns) FROM token_daily").fetchone()), (150, 25, 1))
        self.conn.execute("UPDATE events SET ts_hub=ts_device")
        gathered = report.gather(self.conn, "day", "2026-12-03")["acme"]
        self.assertEqual(gathered["turns"], 1)
        self.assertEqual(gathered["sessions"][0]["turns"], [
            {"prompts": ["Fix the sample"], "notes": [], "response": "Verified final result"}])

    def test_late_response_update_stays_with_its_identified_turn(self):
        self.emit("prompt", "a", 1, prompt="First task", turn_id="turn-a")
        self.emit("turn_done", "b", 2, summary="Initial answer", turn_id="turn-a")
        self.emit("prompt", "c", 3, prompt="Second task", turn_id="turn-b")
        self.emit("turn_update", "d", 4, summary="Revised first answer", turn_id="turn-a")
        self.emit("turn_done", "e", 5, summary="Second answer", turn_id="turn-b")
        self.conn.execute("UPDATE events SET ts_hub=ts_device")
        gathered = report.gather(self.conn, "day", "2026-12-03")["acme"]
        self.assertEqual(gathered["turns"], 2)
        self.assertEqual([t["response"] for t in gathered["sessions"][0]["turns"]],
                         ["Revised first answer", "Second answer"])

    def test_observed_unknown_account_never_falls_back_to_previous_login(self):
        self.emit("turn_done", "a", 1, tokens={"cum": {"gemini-test": {"in": 100}}})
        self.emit("prompt", "b", 2, account="", account_observed=True)
        self.emit("turn_done", "c", 3, account="", account_observed=True,
                  tokens={"cum": {"gemini-test": {"in": 160}}})
        self.assertEqual(self.session()["account"], "")
        totals = {r[0]: r[1] for r in self.conn.execute(
            "SELECT account,SUM(input) FROM token_daily GROUP BY account")}
        self.assertEqual(totals, {"alice@example.com": 100, "": 60})

    def test_continuation_result_after_midnight_remains_in_next_day_report(self):
        self.emit("prompt", "a", 1, prompt="Prepare the result", turn_id="turn-a")
        self.emit("turn_done", "b", 2, summary="Initial result", turn_id="turn-a")
        self.conn.execute("UPDATE events SET ts_hub='2026-12-01T12:00:00Z'")
        self.emit("turn_update", "c", 3, summary="Final verification completed", turn_id="turn-a")
        self.conn.execute("UPDATE events SET ts_hub=ts_device WHERE event='turn_update'")
        gathered = report.gather(self.conn, "day", "2026-12-03")["acme"]
        self.assertEqual(gathered["turns"], 0)
        self.assertEqual(gathered["sessions"][0]["turns"], [
            {"prompts": [], "notes": [], "response": "Final verification completed"}])

    def test_queued_reconciliation_uses_observed_account_not_new_session_login(self):
        self.emit("turn_done", "a", 1, tokens={"cum": {"gemini-test": {"in": 100}}})
        self.emit("prompt", "b", 3, account="bob@example.com", account_observed=True)
        body = {"agent": "antigravity", "session_id": "agy-session", "run_id": "old-exit",
                "account": "alice@example.com", "account_observed": True,
                "source": "transcript", "complete": True, "samples": [
                    {"ts": "2026-12-03T00:00:02Z", "model": "gemini-test", "cum": {"in": 120}}]}
        reconciliation.reconcile(self.conn, 1, body)
        self.assertEqual(self.session()["account"], "bob@example.com")
        self.assertEqual([tuple(r) for r in self.conn.execute(
            "SELECT account,SUM(input) FROM token_daily GROUP BY account")], [("alice@example.com", 120)])

    def test_hourly_replay_includes_updates_and_preserves_observed_unknown(self):
        self.emit("turn_done", "a", 1, account="", account_observed=True,
                  tokens={"cum": {"gemini-test": {"in": 100}}})
        self.emit("turn_update", "b", 2, account="bob@example.com", account_observed=True,
                  tokens={"cum": {"gemini-test": {"in": 150}}})
        self.conn.execute("DELETE FROM token_hourly")
        tokens.backfill_hourly(self.conn)
        rows = [tuple(r) for r in self.conn.execute(
            "SELECT account,SUM(input),SUM(turns) FROM token_hourly GROUP BY account ORDER BY account")]
        self.assertEqual(rows, [("", 100, 1), ("bob@example.com", 50, 0)])

    async def test_collector_inventory_includes_antigravity_for_only_its_device(self):
        self.emit("session_start", "start", 1)
        self.conn.execute("INSERT INTO sessions(device_id,agent,session_id) VALUES (2,'antigravity','other')")
        request = Request({"type": "http", "method": "GET", "path": "/api/collector/sessions",
                           "headers": [(b"authorization", b"Bearer token-1")],
                           "client": ("127.0.0.1", 1234), "server": ("localhost", 16000), "scheme": "http"})
        result = await app.collector_sessions(request)
        self.assertEqual(result["sessions"], [{"agent": "antigravity", "session_id": "agy-session"}])

    def test_installer_assets_are_served(self):
        self.assertTrue({"antigravity.py", "antigravity-hooks.template.json"} <= app.COLLECTOR_FILES)


if __name__ == "__main__":
    unittest.main()
