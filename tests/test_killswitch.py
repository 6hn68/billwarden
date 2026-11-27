"""Tests for the kill switch (src/billwarden/killswitch.py).

Three independent stop paths, each tested against the contract: after the
kill timestamp, NO tool call may appear in the trace, and the final trace
record carries ``killed_by``.

The fake agent loop below is the contract in miniature: it checks
``is_killed()`` before every tool call and stops the moment the check is
true, exactly as the real loop in agent.py must.
"""

import os
import signal
import sys
import tempfile
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from billwarden import killswitch  # noqa: E402


def fake_agent_loop(trace: list, steps: int = 10) -> list:
    """Minimal loop honouring the kill-switch contract.

    Appends one trace record per tool call, checking ``is_killed()``
    before each call. Returns the trace.
    """
    for seq in range(steps):
        if killswitch.is_killed():
            trace.append(
                {
                    "seq": seq,
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "step": "stopped",
                    "tool": None,
                    "killed_by": killswitch.kill_record()["killed_by"],
                }
            )
            break
        trace.append(
            {
                "seq": seq,
                "ts": datetime.now(timezone.utc).isoformat(),
                "step": "work",
                "tool": "ledger_lookup",
                "args": {"vendor": "demo"},
            }
        )
    return trace


class KillSwitchTestCase(unittest.TestCase):
    def setUp(self):
        killswitch.reset_for_tests()

    def tearDown(self):
        killswitch.reset_for_tests()

    def _assert_no_tool_after_kill(self, trace: list) -> None:
        record = killswitch.kill_record()
        self.assertIsNotNone(record["killed_by"])
        self.assertIsNotNone(record["killed_at"])
        killed_at = record["killed_at"]
        for entry in trace:
            if entry.get("tool") is not None:
                self.assertLessEqual(entry["ts"], killed_at,
                                     f"tool call after kill: {entry}")
        finals = [e for e in trace if e.get("tool") is None]
        self.assertTrue(finals, "no final stopped record in trace")
        self.assertEqual(finals[-1]["killed_by"], record["killed_by"])

    def test_dashboard_stop_path(self):
        """Path (a): dashboard STOP -> request_kill('dashboard')."""
        trace: list = []
        fake_agent_loop(trace, steps=3)
        killswitch.request_kill("dashboard")
        fake_agent_loop(trace, steps=10)
        self.assertEqual(killswitch.kill_record()["killed_by"], "dashboard")
        self._assert_no_tool_after_kill(trace)

    def test_stop_file_path(self):
        """Path (b): STOP file in the run dir stops the loop."""
        with tempfile.TemporaryDirectory() as run_dir:
            killswitch.arm(run_dir)
            trace: list = []
            fake_agent_loop(trace, steps=3)
            killswitch.write_stop_file(run_dir)
            fake_agent_loop(trace, steps=10)
            self.assertEqual(killswitch.kill_record()["killed_by"], "stop_file")
            self._assert_no_tool_after_kill(trace)

    def test_stop_file_in_cwd(self):
        """Path (b): STOP file in the cwd is also honoured."""
        with tempfile.TemporaryDirectory() as cwd:
            old = os.getcwd()
            try:
                os.chdir(cwd)
                killswitch.arm()
                trace: list = []
                fake_agent_loop(trace, steps=2)
                killswitch.write_stop_file()
                fake_agent_loop(trace, steps=10)
                self.assertEqual(killswitch.kill_record()["killed_by"], "stop_file")
                self._assert_no_tool_after_kill(trace)
            finally:
                os.chdir(old)

    def test_signal_path(self):
        """Path (c): SIGTERM handler latches the kill."""
        killswitch.install_signal_handlers()
        trace: list = []
        fake_agent_loop(trace, steps=3)
        # Invoke the handler directly (sending a real SIGTERM to the test
        # process would kill the test runner itself).
        killswitch._handle_signal(signal.SIGTERM, None)
        fake_agent_loop(trace, steps=10)
        self.assertEqual(killswitch.kill_record()["killed_by"], "signal:SIGTERM")
        self._assert_no_tool_after_kill(trace)

    def test_sigint_handler_raises_keyboard_interrupt(self):
        killswitch.install_signal_handlers()
        with self.assertRaises(KeyboardInterrupt):
            killswitch._handle_signal(signal.SIGINT, None)
        self.assertTrue(killswitch.is_killed())

    def test_cleanup_callback_closes_inflight_work(self):
        closed: list = []
        killswitch.register_cleanup(lambda: closed.append("browser"))
        killswitch.request_kill("dashboard")
        self.assertEqual(closed, ["browser"])

    def test_first_kill_source_wins(self):
        killswitch.request_kill("dashboard")
        killswitch.request_kill("stop_file")
        self.assertEqual(killswitch.kill_record()["killed_by"], "dashboard")

    def test_kill_record_written_to_run_dir(self):
        with tempfile.TemporaryDirectory() as run_dir:
            killswitch.arm(run_dir)
            killswitch.request_kill("dashboard")
            record_path = os.path.join(run_dir, "kill.json")
            self.assertTrue(os.path.exists(record_path))
            with open(record_path, encoding="utf-8") as fh:
                import json
                record = json.load(fh)
            self.assertEqual(record["killed_by"], "dashboard")

    def test_import_has_no_side_effects(self):
        # A fresh import must not latch a kill or install handlers.
        self.assertFalse(killswitch.is_killed())
        self.assertIsNone(killswitch.kill_record()["killed_by"])

    def test_is_killed_false_before_any_path(self):
        killswitch.arm()
        self.assertFalse(killswitch.is_killed())


if __name__ == "__main__":
    unittest.main()
