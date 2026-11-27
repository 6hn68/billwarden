"""Tests for the hash-chained trace writer (trace.py)."""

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

from billwarden.trace import (  # noqa: E402
    GENESIS_PREV_HASH, TraceWriter, canonical_json, compute_hash,
    read_records, render_markdown, verify,
)


def _record(step="test", **overrides):
    record = {
        "step": step, "saw": "saw it", "decided": "did it",
        "tool": None, "args": {}, "returned": "ok",
        "policy": "", "reason": "",
    }
    record.update(overrides)
    return record


class TestHashChain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "trace.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def test_appended_records_verify(self):
        writer = TraceWriter.open_run("run-1", self.path)
        writer.append(_record("a"))
        writer.append(_record("b", tool="parse_bill"))
        writer.close_run()
        ok, report = verify(self.path)
        self.assertTrue(ok, report["errors"])
        self.assertEqual(report["records"], 3)

    def test_first_record_uses_genesis_prev_hash(self):
        writer = TraceWriter.open_run("run-1", self.path)
        stored = writer.append(_record("a"))
        writer.close()
        self.assertEqual(stored["prev_hash"], GENESIS_PREV_HASH)
        self.assertEqual(stored["seq"], 1)

    def test_hash_is_sha256_of_prev_plus_canonical_json(self):
        writer = TraceWriter.open_run("run-1", self.path)
        stored = writer.append(_record("a"))
        writer.close()
        body = {k: v for k, v in stored.items() if k != "hash"}
        expected = compute_hash(stored["prev_hash"], body)
        self.assertEqual(stored["hash"], expected)
        self.assertEqual(len(stored["hash"]), 64)

    def test_tamper_one_byte_breaks_verification(self):
        writer = TraceWriter.open_run("run-1", self.path)
        writer.append(_record("a"))
        writer.append(_record("b"))
        writer.close_run()
        with open(self.path, encoding="utf-8") as fh:
            lines = fh.readlines()
        tampered = lines[1].replace('"b"', '"B"', 1)
        if tampered == lines[1]:  # fall back: flip any byte in record 2
            tampered = lines[1][:20] + "X" + lines[1][21:]
        lines[1] = tampered
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.writelines(lines)
        ok, report = verify(self.path)
        self.assertFalse(ok)
        self.assertTrue(report["errors"])

    def test_tamper_prev_hash_breaks_chain(self):
        writer = TraceWriter.open_run("run-1", self.path)
        writer.append(_record("a"))
        writer.append(_record("b"))
        writer.close()
        records = read_records(self.path)
        records[1]["prev_hash"] = "f" * 64
        with open(self.path, "w", encoding="utf-8") as fh:
            for rec in records:
                fh.write(canonical_json(rec) + "\n")
        ok, _ = verify(self.path)
        self.assertFalse(ok)

    def test_verify_missing_file_reports_error(self):
        ok, report = verify(os.path.join(self.tmp.name, "nope.jsonl"))
        self.assertFalse(ok)
        self.assertTrue(report["errors"])

    def test_record_fields_match_contract(self):
        writer = TraceWriter.open_run("run-1", self.path)
        stored = writer.append(_record("a", tool="parse_bill",
                                        args={"path": "x"}))
        writer.close()
        expected = {"seq", "ts", "run_id", "step", "saw", "decided",
                    "tool", "args", "returned", "policy", "reason",
                    "prev_hash", "hash"}
        self.assertEqual(set(stored), expected)

    def test_resume_continues_chain(self):
        first = TraceWriter.open_run("run-1", self.path)
        first.append(_record("a"))
        first.close()
        second = TraceWriter.open_run("run-1", self.path)
        stored = second.append(_record("b"))
        second.close()
        ok, report = verify(self.path)
        self.assertTrue(ok, report["errors"])
        self.assertEqual(stored["seq"], 2)
        self.assertEqual(report["records"], 2)

    def test_render_markdown_contains_steps_and_verdict(self):
        writer = TraceWriter.open_run("run-1", self.path)
        writer.append(_record("a"))
        writer.close_run()
        text = render_markdown(self.path)
        self.assertIn("# Billwarden trace", text)
        self.assertIn("Chain valid: yes", text)
        self.assertIn("| 1 | a |", text)

    def test_render_markdown_flags_tamper(self):
        writer = TraceWriter.open_run("run-1", self.path)
        writer.append(_record("a"))
        writer.close()
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write('{"seq": 99, "bogus": true}\n')
        text = render_markdown(self.path)
        self.assertIn("NO", text)


if __name__ == "__main__":
    unittest.main()
