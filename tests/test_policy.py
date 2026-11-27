"""Tests for the policy engine (policy.py) — one test per rule."""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

# Test temp dirs live under the repo (roomy disk), not /tmp: /tmp is a
# small tmpfs shared with parallel agents and has filled up mid-run.
_TEST_TMP = os.path.join(os.path.dirname(__file__), "..", ".test-tmp")
os.makedirs(_TEST_TMP, exist_ok=True)
tempfile.tempdir = _TEST_TMP

from billwarden import policy  # noqa: E402


def _ctx(**overrides):
    tmp = tempfile.TemporaryDirectory()
    ctx = policy.PolicyContext(run_id="run-1", run_dir=tmp.name)
    for key, value in overrides.items():
        setattr(ctx, key, value)
    ctx._tmp = tmp  # keep the temp dir alive for the test
    return ctx


def _call(tool, **args):
    return {"tool": tool, "args": args, "reason": "test"}


class TestCapabilityClasses(unittest.TestCase):
    def test_read_tool_allowed(self):
        verdict, _ = policy.check(_call("parse_bill", path="x"), _ctx())
        self.assertEqual(verdict, "allow")

    def test_draft_tool_allowed(self):
        verdict, _ = policy.check(
            _call("add_calendar_reminder", renewal_date="2026-12-01"), _ctx())
        self.assertEqual(verdict, "allow")

    def test_act_tool_allowed_on_sandbox(self):
        verdict, _ = policy.check(_call(
            "file_dispute", vendor_url="https://support.acme.sandbox.local/dispute",
            vendor="Acme"), _ctx())
        self.assertEqual(verdict, "allow")

    def test_pay_never_allowed(self):
        verdict, _ = policy.check(_call("pay", amount_usd=5), _ctx())
        self.assertNotEqual(verdict, "allow")

    def test_submit_cancel_never_allowed(self):
        verdict, _ = policy.check(_call("submit_cancel", vendor="Acme"), _ctx())
        self.assertNotEqual(verdict, "allow")

    def test_cancel_or_switch_is_parked_not_allowed(self):
        verdict, _ = policy.check(_call("cancel_or_switch", vendor="Acme"), _ctx())
        self.assertEqual(verdict, "park")

    def test_unknown_tool_denied(self):
        verdict, _ = policy.check(_call("delete_everything"), _ctx())
        self.assertEqual(verdict, "deny")

    def test_generic_send_email_never_allowed(self):
        verdict, _ = policy.check(
            _call("send_email", to="someone@example.com"), _ctx())
        self.assertNotEqual(verdict, "allow")


class TestAllowList(unittest.TestCase):
    def test_dispute_email_to_sink_allowed(self):
        verdict, _ = policy.check(_call(
            "send_dispute_email", to="sink@billwarden.local"), _ctx())
        self.assertEqual(verdict, "allow")

    def test_dispute_email_to_real_address_denied(self):
        verdict, _ = policy.check(_call(
            "send_dispute_email", to="billing@real-vendor.com"), _ctx())
        self.assertEqual(verdict, "deny")

    def test_dispute_to_non_sandbox_domain_denied(self):
        verdict, _ = policy.check(_call(
            "file_dispute", vendor_url="https://support.acme.com/dispute"), _ctx())
        self.assertEqual(verdict, "deny")

    def test_dispute_to_sandbox_subdomain_allowed(self):
        self.assertTrue(policy.is_allowed_domain(
            "https://support.acme.sandbox.local/dispute"))
        self.assertTrue(policy.is_allowed_domain("vendor.sandbox.local"))
        self.assertFalse(policy.is_allowed_domain("sandbox.local.evil.com"))
        self.assertFalse(policy.is_allowed_domain("evil.com"))


class TestBudgets(unittest.TestCase):
    def test_tool_call_budget_enforced(self):
        ctx = _ctx(tool_calls_used=40)
        verdict, reason = policy.check(_call("parse_bill", path="x"), ctx)
        self.assertEqual(verdict, "deny")
        self.assertIn("40", reason)

    def test_tool_call_budget_allows_39th(self):
        ctx = _ctx(tool_calls_used=39)
        verdict, _ = policy.check(_call("parse_bill", path="x"), ctx)
        self.assertEqual(verdict, "allow")

    def test_email_budget_enforced(self):
        ctx = _ctx(emails_sent=5)
        verdict, _ = policy.check(_call(
            "send_dispute_email", to="sink@billwarden.local"), ctx)
        self.assertEqual(verdict, "deny")

    def test_zero_auto_spend(self):
        # An explicit spend is denied...
        verdict, _ = policy.check(_call("file_dispute", spend_usd=1), _ctx())
        self.assertEqual(verdict, "deny")
        verdict, _ = policy.check(_call("pay", spend_usd=1), _ctx())
        self.assertEqual(verdict, "deny")
        # ...but the bill amount under dispute is informational, not a spend.
        verdict, _ = policy.check(
            _call("file_dispute", amount_usd=49,
                  vendor_url="https://support.acme.sandbox.local/x"), _ctx())
        self.assertEqual(verdict, "allow")


class TestTaintedArgs(unittest.TestCase):
    def test_tainted_act_tool_denied(self):
        ctx = _ctx(tainted=True)
        verdict, _ = policy.check(_call(
            "file_dispute", vendor_url="https://support.acme.sandbox.local/x"),
            ctx)
        self.assertEqual(verdict, "deny")

    def test_tainted_irreversible_never_allowed(self):
        ctx = _ctx(tainted=True)
        verdict, _ = policy.check(_call("cancel_or_switch"), ctx)
        self.assertNotEqual(verdict, "allow")

    def test_tainted_read_tool_still_allowed(self):
        ctx = _ctx(tainted=True)
        verdict, _ = policy.check(_call("parse_bill", path="x"), ctx)
        self.assertEqual(verdict, "allow")


class TestApprovalQueue(unittest.TestCase):
    def test_park_appends_entry_to_queue_file(self):
        ctx = _ctx()
        call = _call("cancel_or_switch", vendor="Acme")
        entry = policy.park(ctx, call, "irreversible")
        queue_path = os.path.join(ctx.run_dir, "approval_queue.json")
        with open(queue_path, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["tool"], "cancel_or_switch")
        self.assertEqual(saved[0]["status"], "awaiting_approval")
        self.assertEqual(entry["tool"], "cancel_or_switch")

    def test_park_appends_without_overwriting(self):
        ctx = _ctx()
        policy.park(ctx, _call("cancel_or_switch"), "one")
        policy.park(ctx, _call("pay", amount_usd=1), "two")
        saved = policy.load_approval_queue(ctx.run_dir)
        self.assertEqual(len(saved), 2)

    def test_load_empty_queue(self):
        ctx = _ctx()
        self.assertEqual(policy.load_approval_queue(ctx.run_dir), [])


if __name__ == "__main__":
    unittest.main()
