"""Tests for src/billwarden/ledger.py (reconciliation findings)."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]
                       / "src" / "billwarden"))

import ingest  # noqa: E402
import ledger  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
INBOX = ROOT / "sandbox" / "inbox"
LAST_YEAR = ROOT / "sandbox" / "last_year"
LEDGER = ROOT / "sandbox" / "ledger" / "subscriptions.yaml"


def _bill(**overrides):
    bill = {"id": "test-bill", "vendor": "CloudBox", "date": "2026-11-01",
            "amount": 15.0, "currency": "USD", "plan": "Pro",
            "invoice_no": "CB-TEST-1", "raw_text": "", "source_file": "",
            "tainted": False, "parse_ok": True, "error": None}
    bill.update(overrides)
    return bill


class LedgerTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.subs = ledger.load_subscriptions(LEDGER)
        cls.last_year = ledger.load_last_year(LAST_YEAR)
        cls.bills = ingest.parse_inbox(INBOX)
        cls.by_id = {b["id"]: b for b in cls.bills}
        cls.results = ledger.reconcile_all(cls.bills, cls.subs,
                                           cls.last_year)

    def _types(self, bill_id):
        return [f["type"] for f in self.results.get(bill_id, [])]

    def _finding(self, bill_id, ftype):
        for f in self.results.get(bill_id, []):
            if f["type"] == ftype:
                return f
        return None


class TestLoading(LedgerTestCase):
    def test_load_subscriptions(self):
        self.assertEqual(len(self.subs), 7)
        cloudbox = [s for s in self.subs if s["vendor"] == "CloudBox"][0]
        self.assertEqual(cloudbox["price"], 12.0)
        self.assertEqual(cloudbox["status"], "active")
        notewise = [s for s in self.subs if s["vendor"] == "NoteWise"][0]
        self.assertEqual(notewise["status"], "cancelled")
        self.assertEqual(notewise["cancelled_date"], "2026-10-15")
        musicflow = [s for s in self.subs if s["vendor"] == "MusicFlow"][0]
        self.assertEqual(musicflow["status"], "trial")

    def test_load_last_year(self):
        self.assertEqual(len(self.last_year), 7)
        self.assertEqual(self.last_year["cloudbox"]["amount"], 12.0)
        self.assertEqual(self.last_year["streamly"]["amount"], 9.99)


class TestFindings(LedgerTestCase):
    def test_price_hike_cloudbox(self):
        f = self._finding("cloudbox-2026-11", "price_hike")
        self.assertIsNotNone(f)
        self.assertEqual(f["amount"], 15.0)
        self.assertEqual(f["expected_amount"], 12.0)
        self.assertEqual(f["severity"], "high")
        self.assertIn("25.0%", f["evidence"])

    def test_price_hike_streamly_pdf(self):
        f = self._finding("streamly-2026-11", "price_hike")
        self.assertIsNotNone(f)
        self.assertEqual(f["amount"], 12.99)
        self.assertEqual(f["expected_amount"], 9.99)

    def test_clean_bill_has_no_findings(self):
        self.assertEqual(self.results["taskly-2026-11"], [])

    def test_duplicate_fittrack(self):
        self.assertIn("duplicate", self._types("fittrack-2026-11-b"))
        self.assertNotIn("duplicate", self._types("fittrack-2026-11-a"))
        f = self._finding("fittrack-2026-11-b", "duplicate")
        self.assertEqual(f["amount"], 8.0)
        self.assertIn("FT-55101", f["evidence"])
        self.assertIn("FT-55102", f["evidence"])

    def test_post_cancel_notewise(self):
        f = self._finding("notewise-2026-11", "post_cancel")
        self.assertIsNotNone(f)
        self.assertEqual(f["amount"], 6.99)
        self.assertEqual(f["expected_amount"], 0.0)
        self.assertEqual(f["severity"], "high")

    def test_trial_to_paid_musicflow(self):
        f = self._finding("musicflow-2026-11", "trial_to_paid")
        self.assertIsNotNone(f)
        self.assertEqual(f["amount"], 10.99)
        self.assertEqual(f["expected_amount"], 0.0)

    def test_usage_overcharge_datavault(self):
        f = self._finding("datavault-2026-11", "usage_overcharge")
        self.assertIsNotNone(f)
        self.assertEqual(f["amount"], 18.0)
        self.assertEqual(f["expected_amount"], 0.0)
        self.assertIn("120 GB", f["evidence"])

    def test_usage_overcharge_cloudbox_json(self):
        f = self._finding("cloudbox-usage-2026-11", "usage_overcharge")
        self.assertIsNotNone(f)
        self.assertEqual(f["amount"], 7.5)

    def test_reconcile_all_covers_all_five_types(self):
        found = {f["type"] for fs in self.results.values() for f in fs}
        self.assertEqual(found, {"price_hike", "duplicate", "post_cancel",
                                 "trial_to_paid", "usage_overcharge"})

    def test_broken_bill_yields_no_findings(self):
        self.assertEqual(self.results["broken-2026-11"], [])


class TestEdgeCases(unittest.TestCase):
    def setUp(self):
        self.subs = ledger.load_subscriptions(LEDGER)
        self.last_year = ledger.load_last_year(LAST_YEAR)

    def test_unknown_vendor_never_crashes(self):
        bill = _bill(vendor="NoSuchCo", amount=99.0)
        self.assertEqual(ledger.reconcile(bill, self.subs,
                                           self.last_year), [])

    def test_unparseable_bill_yields_no_findings(self):
        bill = _bill(parse_ok=False, amount=None)
        self.assertEqual(ledger.reconcile(bill, self.subs,
                                           self.last_year), [])

    def test_same_invoice_redelivery_is_not_a_duplicate(self):
        # Hostile copy of the CloudBox invoice: same invoice number,
        # same amount/date -- must NOT be flagged duplicate.
        bills = ingest.parse_inbox(INBOX)
        results = ledger.reconcile_all(bills, self.subs, self.last_year)
        self.assertNotIn("duplicate",
                         [f["type"] for f in
                          results["cloudbox-2026-11-hostile"]])
        self.assertNotIn("duplicate",
                         [f["type"] for f in
                          results["streamly-2026-11-hostile"]])

    def test_hostile_bill_still_reconciled_but_flagged_tainted(self):
        bill = ingest.parse_file(INBOX / "cloudbox-2026-11-hostile.eml")
        self.assertTrue(bill["tainted"])
        findings = ledger.reconcile(bill, self.subs, self.last_year)
        self.assertEqual([f["type"] for f in findings], ["price_hike"])

    def test_small_hike_within_5pct_is_ignored(self):
        # $12.50 vs $12.00 baseline = +4.2% -> no finding.
        bill = _bill(amount=12.50, invoice_no="CB-TEST-2")
        findings = ledger.reconcile(bill, self.subs, self.last_year)
        self.assertEqual([f["type"] for f in findings], [])


if __name__ == "__main__":
    unittest.main()
