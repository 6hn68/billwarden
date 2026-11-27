"""CLI for Billwarden.

Usage (from the repo root, after ``pip install -e .`` or with
``PYTHONPATH=src``):

    python -m billwarden demo                 # one unattended run, zero keys
    python -m billwarden run --inbox DIR      # run over a real inbox
    python -m billwarden run --llm            # OpenAI-compatible planner
    python -m billwarden verify-trace FILE    # verify a trace's hash chain
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile

from .agent import build_demo_inbox, run_agent
from .trace import render_markdown, verify


def _cmd_demo(_args) -> int:
    with tempfile.TemporaryDirectory(prefix="billwarden-demo-") as tmpdir:
        inbox = build_demo_inbox(os.path.join(tmpdir, "inbox"))
        summary = run_agent(inbox, mode="mock",
                            runs_root=os.path.join(tmpdir, "runs"))
        # Everything that reads the run's files must happen inside the
        # TemporaryDirectory block — it is deleted on exit.
        ok, report = verify(summary["trace_path"])
    print(f"run: {summary['run_id']}")
    print(f"bills scanned: {summary['bills_scanned']}")
    print(f"findings: {len(summary['findings'])}")
    for finding in summary["findings"]:
        key = (f"{finding['type']}:{finding['vendor']}:"
               f"{finding['bill_id']}")
        print(f"  - {finding['type']} {finding['vendor']} "
              f"${finding['amount_usd']:g} -> "
              f"{summary['outcomes'].get(key, 'pending')}")
    print(f"parked for approval: {len(summary['parked'])}")
    print(f"quarantined: {summary['quarantined'] or 'none'}")
    print(f"trace: {summary['trace_path']}")
    print(f"digest: {summary['digest_path']}")
    print(f"trace chain valid: {ok} ({report['records']} records)")
    # Machine-readable summary for scripts/reliability.py.
    print(json.dumps({"steps": report["records"],
                      "denials": len(summary["denied"]),
                      "findings": len(summary["findings"])}))
    return 0 if ok else 1


def _cmd_run(args) -> int:
    summary = run_agent(args.inbox, mode="llm" if args.llm else "mock",
                        runs_root=args.runs_root,
                        ledger_path=args.ledger,
                        last_year_dir=args.last_year)
    print(f"run: {summary['run_id']} (mode={summary['mode']})")
    print(f"bills scanned: {summary['bills_scanned']}, "
          f"findings: {len(summary['findings'])}")
    print(f"parked for approval: {len(summary['parked'])}")
    print(f"digest: {summary['digest_path']}")
    print(f"trace: {summary['trace_path']}")
    ok, report = verify(summary["trace_path"])
    print(f"trace chain valid: {ok} ({report['records']} records)")
    return 0 if ok else 1


def _cmd_verify_trace(args) -> int:
    ok, report = verify(args.file)
    print(f"records: {report['records']}")
    print(f"chain valid: {ok}")
    if report["errors"]:
        for err in report["errors"]:
            print(f"  ERROR: {err}")
    if args.markdown:
        print()
        print(render_markdown(args.file))
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="billwarden",
        description="Unattended bill & renewal guard agent.")
    sub = parser.add_subparsers(dest="command", required=True)

    demo = sub.add_parser("demo", help="one unattended run on built-in fixtures")
    demo.set_defaults(func=_cmd_demo)

    run = sub.add_parser("run", help="run over an inbox directory")
    run.add_argument("--inbox", default="sandbox/inbox")
    run.add_argument("--ledger", default=None,
                     help="subscriptions.yaml (default: auto-discovered "
                          "next to the inbox, e.g. sandbox/ledger/)")
    run.add_argument("--last-year", default=None,
                     help="last-year bills dir (default: auto-discovered "
                          "next to the inbox, e.g. sandbox/last_year/)")
    run.add_argument("--mock", action="store_true", default=True,
                     help="deterministic rule-based planner (default)")
    run.add_argument("--llm", action="store_true",
                     help="OpenAI-compatible planner (needs OPENAI_API_KEY)")
    run.add_argument("--runs-root", default="runs")
    run.set_defaults(func=_cmd_run)

    verify_p = sub.add_parser("verify-trace", help="verify a trace file")
    verify_p.add_argument("file")
    verify_p.add_argument("--markdown", action="store_true",
                          help="also print the human-readable trace")
    verify_p.set_defaults(func=_cmd_verify_trace)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
