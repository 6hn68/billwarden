"""Tests for the live monitor (src/billwarden/monitor.py).

Stdlib only: the dashboard is exercised over real HTTP on an ephemeral
localhost port, and anomaly detection is tested as a pure function.
"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from billwarden import killswitch  # noqa: E402
from billwarden.monitor import build_state, create_server, detect_anomalies  # noqa: E402


def _record(seq: int, ts: datetime, tool=None, policy="allow", step="work"):
    return {"seq": seq, "ts": ts.isoformat(), "step": step, "tool": tool,
            "args": {}, "policy": policy, "reason": "ok"}


class TestAnomalies(unittest.TestCase):
    def test_rate_spike_detected(self):
        now = datetime.now(timezone.utc)
        records = [_record(i, now - timedelta(seconds=5), tool="ledger_lookup") for i in range(10)]
        anomalies = detect_anomalies(records, now=now.timestamp())
        self.assertIn("rate_spike", {a["kind"] for a in anomalies})

    def test_no_rate_spike_for_slow_run(self):
        now = datetime.now(timezone.utc)
        records = [_record(i, now - timedelta(minutes=5), tool="ledger_lookup") for i in range(3)]
        anomalies = detect_anomalies(records, now=now.timestamp())
        self.assertEqual(anomalies, [])

    def test_repeated_denials_flagged(self):
        now = datetime.now(timezone.utc)
        records = [_record(i, now, tool="smtp_send", policy="deny") for i in range(3)]
        anomalies = detect_anomalies(records, now=now.timestamp())
        self.assertIn("repeated_denials", {a["kind"] for a in anomalies})

    def test_clean_run_has_no_anomalies(self):
        now = datetime.now(timezone.utc)
        records = [_record(i, now, tool="ledger_lookup", policy="allow") for i in range(2)]
        self.assertEqual(detect_anomalies(records, now=now.timestamp()), [])


class TestBuildState(unittest.TestCase):
    def setUp(self):
        killswitch.reset_for_tests()

    def tearDown(self):
        killswitch.reset_for_tests()

    def test_budgets_counted_from_trace(self):
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as fh:
            path = fh.name
            now = datetime.now(timezone.utc)
            for i in range(3):
                fh.write(json.dumps(_record(i, now, tool="ledger_lookup")) + "\n")
            fh.write(json.dumps(_record(3, now, tool="smtp_send", policy="park")) + "\n")
        try:
            state = build_state(path)
            self.assertEqual(state["budgets"]["tool_calls_used"], 4)
            self.assertEqual(state["budgets"]["tool_calls_left"], 36)
            self.assertEqual(state["budgets"]["emails_used"], 1)
            self.assertEqual(state["budgets"]["emails_left"], 4)
            self.assertEqual(state["budgets"]["auto_spend_used"], 0)
            self.assertEqual(state["current_tool"], "smtp_send")
        finally:
            os.unlink(path)

    def test_missing_trace_file_is_empty_state(self):
        state = build_state("/nonexistent/trace.jsonl")
        self.assertEqual(state["record_count"], 0)
        self.assertEqual(state["budgets"]["tool_calls_left"], 40)


class TestDashboardHttp(unittest.TestCase):
    def setUp(self):
        killswitch.reset_for_tests()
        killswitch.arm()
        self.server = create_server(None, port=0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        killswitch.reset_for_tests()

    def _get(self, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5) as resp:
            return resp.status, resp.read()

    def test_index_page_serves_html(self):
        status, body = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn(b"Billwarden", body)
        self.assertIn(b"STOP", body)

    def test_api_state_serves_json(self):
        status, body = self._get("/api/state")
        self.assertEqual(status, 200)
        state = json.loads(body)
        self.assertIn("budgets", state)
        self.assertIn("current_step", state)

    def test_stop_button_kills_the_run(self):
        with urllib.request.urlopen(
            urllib.request.Request(f"http://127.0.0.1:{self.port}/stop", method="POST"),
            timeout=5,
        ) as resp:
            payload = json.loads(resp.read())
        self.assertTrue(payload["ok"])
        self.assertTrue(killswitch.is_killed())
        self.assertEqual(killswitch.kill_record()["killed_by"], "dashboard")
        _, body = self._get("/api/state")
        self.assertTrue(json.loads(body)["killed"])


if __name__ == "__main__":
    unittest.main()
