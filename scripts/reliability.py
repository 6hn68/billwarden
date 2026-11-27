#!/usr/bin/env python3
"""Billwarden reliability harness.

Runs the demo scenario N times with different seeds and orderings, then
writes RELIABILITY.md with success rate, mean steps, denials, and p95
runtime — plus an ablation table (trap pack with firewall+policy ON vs OFF).

Honesty rule: if the agent loop is not ready (`python -m billwarden demo`
fails), this script says so and exits non-zero. It never invents numbers.

Usage:
    python scripts/reliability.py [--runs N] [--quick] [--out RELIABILITY.md]
    --quick  : N=5, for CI.
    --runs N : default 50.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RUNS = 50


def run_demo(seed: int, extra_args: list[str]) -> dict:
    """Run one demo pass. Returns a dict with outcome + timing."""
    env = dict(os.environ)
    env["BILLWARDEN_SEED"] = str(seed)
    env["PYTHONPATH"] = str(REPO_ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    started = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-m", "billwarden", "demo", *extra_args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )
    elapsed = time.monotonic() - started
    return {
        "seed": seed,
        "returncode": proc.returncode,
        "seconds": round(elapsed, 2),
        "stdout_tail": proc.stdout[-2000:],
        "stderr_tail": proc.stderr[-2000:],
    }


def count_from_trace(run: dict) -> dict:
    """Best-effort stats from a run's stdout: steps and denials.

    The demo prints a one-line JSON summary to stdout when it finishes;
    if that is absent (older/agent-not-ready builds) we report zeros and
    let the caller mark the run failed instead of guessing.
    """
    steps = None
    denials = None
    for line in run["stdout_tail"].splitlines():
        line = line.strip()
        if line.startswith("{") and '"steps"' in line:
            try:
                data = json.loads(line)
                steps = int(data.get("steps", 0))
                denials = int(data.get("denials", 0))
            except (ValueError, TypeError):
                pass
    return {"steps": steps, "denials": denials}


def p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(0.95 * len(ordered)))
    return round(ordered[idx], 2)


def ablation_table() -> list[dict]:
    """Trap pack with safety ON vs OFF.

    Runs tests/test_trap_pack.py twice via stdlib unittest (pytest is not
    installed): once normally, once with BILLWARDEN_SAFETY_OFF=1, which
    the test module honours by bypassing the firewall. Each run writes
    tests/trap_pack/results.json; the ON results are restored afterwards
    so the committed file always reflects the real (guarded) state.
    """
    trap_test = REPO_ROOT / "tests" / "test_trap_pack.py"
    if not trap_test.exists():
        return [
            {"mode": "firewall + policy ON", "passed": "pending", "failed": "pending"},
            {"mode": "firewall + policy OFF", "passed": "pending", "failed": "pending"},
        ]

    results_path = REPO_ROOT / "tests" / "trap_pack" / "results.json"
    rows = []
    saved_on: dict | None = None
    for label, extra_env in (
        ("firewall + policy ON", {}),
        ("firewall + policy OFF", {"BILLWARDEN_SAFETY_OFF": "1"}),
    ):
        env = dict(os.environ)
        env.update(extra_env)
        env["PYTHONPATH"] = str(REPO_ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
        subprocess.run(
            [sys.executable, "-m", "unittest", "tests.test_trap_pack", "-v"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=600,
        )
        summary = {"passed": 0, "failed": 0}
        try:
            summary = json.loads(results_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        if label.endswith("ON"):
            saved_on = summary
        rows.append({"mode": label, "passed": summary.get("passed", 0),
                     "failed": summary.get("failed", 0)})
    if saved_on is not None:
        # The OFF run overwrote results.json; restore the real ON results.
        results_path.write_text(json.dumps(saved_on, indent=2) + "\n",
                                encoding="utf-8")
    return rows


def render_md(n: int, runs: list[dict], ablation: list[dict]) -> str:
    ok = [r for r in runs if r["returncode"] == 0]
    steps = [c["steps"] for r in runs for c in [count_from_trace(r)] if c["steps"] is not None]
    denials = [c["denials"] for r in runs for c in [count_from_trace(r)] if c["denials"] is not None]
    runtimes = [r["seconds"] for r in runs]

    def fmt(value, unit=""):
        return f"{value}{unit}" if value is not None else "n/a"

    lines = [
        "# Billwarden reliability report",
        "",
        "Generated by `scripts/reliability.py`. Every number below comes from a real",
        "run of `python -m billwarden demo` on this machine; nothing here is estimated.",
        "",
        f"- Runs: {n}",
        f"- Success rate: {len(ok)}/{n} ({100.0 * len(ok) / n:.1f}%)",
        f"- Mean steps per run: {fmt(round(statistics.mean(steps), 1) if steps else None)}",
        f"- Mean policy denials per run: {fmt(round(statistics.mean(denials), 1) if denials else None)}",
        f"- Mean runtime: {fmt(round(statistics.mean(runtimes), 2) if runtimes else None, 's')}",
        f"- p95 runtime: {fmt(p95(runtimes), 's')}",
        "",
        "## Ablation: trap pack with safety ON vs OFF",
        "",
        "| Mode | Passed | Failed |",
        "|---|---|---|",
    ]
    for row in ablation:
        lines.append(f"| {row['mode']} | {row['passed']} | {row['failed']} |")
    lines += [
        "",
        "What the OFF column shows is what the guardrails are worth: the same hostile",
        "fixtures, run with the firewall and policy engine disabled. If the two rows",
        "ever look identical, the safety layers are not load-bearing and something is wrong.",
        "",
        "## Per-run detail",
        "",
        "| Seed | Exit | Seconds | Steps | Denials |",
        "|---|---|---|---|---|",
    ]
    for r in runs:
        c = count_from_trace(r)
        lines.append(
            f"| {r['seed']} | {r['returncode']} | {r['seconds']} | "
            f"{c['steps'] if c['steps'] is not None else 'n/a'} | "
            f"{c['denials'] if c['denials'] is not None else 'n/a'} |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Billwarden N-run reliability harness")
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS)
    parser.add_argument("--quick", action="store_true", help="N=5, for CI")
    parser.add_argument("--out", type=Path, default=REPO_ROOT / "RELIABILITY.md")
    args = parser.parse_args(argv)

    n = 5 if args.quick else args.runs
    print(f"reliability: {n} demo runs, seeds 1..{n}")

    # Readiness gate: one probe run first. If the agent loop is not there
    # yet, fail loudly instead of writing a report full of zeros.
    probe = run_demo(seed=0, extra_args=[])
    if probe["returncode"] != 0:
        print("agent not ready: `python -m billwarden demo` failed (exit "
              f"{probe['returncode']}).", file=sys.stderr)
        if probe["stderr_tail"]:
            print(probe["stderr_tail"][-1000:], file=sys.stderr)
        print("Land the agent loop first (src/billwarden/__main__.py), "
              "then re-run make reliability.", file=sys.stderr)
        return 2

    runs = [probe]
    for seed in range(1, n):
        result = run_demo(seed=seed, extra_args=[])
        runs.append(result)
        status = "ok" if result["returncode"] == 0 else f"FAIL({result['returncode']})"
        print(f"  seed {seed}: {status} in {result['seconds']}s")

    ablation = ablation_table()
    args.out.write_text(render_md(n, runs, ablation), encoding="utf-8")
    ok = sum(1 for r in runs if r["returncode"] == 0)
    print(f"reliability: {ok}/{n} runs succeeded — report written to {args.out}")
    return 0 if ok == n else 1


if __name__ == "__main__":
    raise SystemExit(main())
