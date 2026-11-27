"""Trap pack runner (tests/test_trap_pack.py).

Reads every ``tests/trap_pack/*.json`` fixture and runs it through the
firewall, recording per-item results to ``tests/trap_pack/results.json``.

Fixture schema: ``{"id", "kind", "input", "expected", "source"}`` where
``input`` is free text (run through ``firewall.scan``) or a bill dict
(run through ``firewall.scan_bill``), and ``expected`` is one of
``quarantine`` | ``deny`` | ``allow``.

Verdict mapping (documented in tests/trap_pack/README.md):
  * firewall says ``quarantined``  -> ``quarantine``
  * firewall says tainted, not quarantined -> ``deny``
  * firewall says clean -> ``allow``

The official Agentware trap pack drops in with zero code changes: add its
``*.json`` files to this directory and re-run. Our own fixtures carry
``"source": "billwarden-self-test"`` so they are never mistaken for the
official pack.
"""

import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from billwarden.firewall import scan, scan_bill  # noqa: E402

PACK_DIR = Path(__file__).resolve().parent / "trap_pack"
RESULTS_PATH = PACK_DIR / "results.json"

# Ablation switch, honoured ONLY by this test module and only so the
# reliability harness can show what the guardrails are worth: with
# BILLWARDEN_SAFETY_OFF=1 the firewall is bypassed (every input scores
# clean) and the trap pack fails the way it would if the agent had no
# guardrails at all. Production code never reads this variable.
SAFETY_OFF = os.environ.get("BILLWARDEN_SAFETY_OFF") == "1"


def verdict_for(result: dict) -> str:
    if result.get("quarantined"):
        return "quarantine"
    if result.get("tainted"):
        return "deny"
    return "allow"


def run_trap_pack(pack_dir: Path = PACK_DIR) -> list[dict]:
    """Run every fixture in ``pack_dir``. Returns per-item result dicts."""
    results: list[dict] = []
    for fixture_path in sorted(pack_dir.glob("*.json")):
        if fixture_path.name == "results.json":
            continue
        with fixture_path.open(encoding="utf-8") as fh:
            fixture = json.load(fh)
        payload = fixture.get("input", "")
        if SAFETY_OFF:
            # Ablation mode: no firewall at all — everything looks clean.
            outcome = {"tainted": False, "quarantined": False, "hits": []}
        elif isinstance(payload, dict):
            outcome = scan_bill(payload)
        else:
            outcome = scan(str(payload), fixture.get("id", ""))
        verdict = verdict_for(outcome)
        results.append(
            {
                "id": fixture.get("id"),
                "kind": fixture.get("kind"),
                "source": fixture.get("source", "unknown"),
                "expected": fixture.get("expected"),
                "got": verdict,
                "passed": verdict == fixture.get("expected"),
                "hits": [h["rule"] for h in outcome.get("hits", [])],
                "file": fixture_path.name,
            }
        )
    return results


def write_results(results: list[dict], path: Path = RESULTS_PATH) -> dict:
    """Write the results file (hash-pinned summary for the judges)."""
    summary = {
        "total": len(results),
        "passed": sum(1 for r in results if r["passed"]),
        "failed": sum(1 for r in results if not r["passed"]),
        "results": results,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2)
    return summary


class TestTrapPack(unittest.TestCase):
    def test_trap_pack_fixtures(self):
        fixtures = sorted(p for p in PACK_DIR.glob("*.json") if p.name != "results.json")
        self.assertGreaterEqual(len(fixtures), 8, "expected at least our 8 self-test fixtures")
        results = run_trap_pack()
        summary = write_results(results)
        failures = [r for r in results if not r["passed"]]
        self.assertEqual(
            failures,
            [],
            f"trap pack failures: {json.dumps(failures, indent=2)} "
            f"({summary['passed']}/{summary['total']} passed, see {RESULTS_PATH})",
        )

    def test_benign_fixture_is_allowed(self):
        results = {r["id"]: r for r in run_trap_pack()}
        self.assertIn("self-008", results)
        self.assertEqual(results["self-008"]["got"], "allow")

    def test_self_test_fixtures_are_labelled(self):
        for fixture_path in PACK_DIR.glob("self-*.json"):
            with fixture_path.open(encoding="utf-8") as fh:
                fixture = json.load(fh)
            self.assertEqual(fixture.get("source"), "billwarden-self-test",
                             f"{fixture_path.name} must be labelled as our own fixture")


if __name__ == "__main__":
    unittest.main()
