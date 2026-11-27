# SAFETY.md — Billwarden

Every claim below maps to a code path **and** a test. "We told the model
to be careful" is not a safety claim; code that refuses is.

## Rules

| Rule | Enforced in | Test |
|---|---|---|
| Untrusted input is scanned before the planner ever sees it; hostile docs are quarantined, never executed, never passed as instructions | `src/billwarden/firewall.py` — `scan()`, `scan_bill()`; detector tables `DIRECT_PATTERNS`, `EXFIL_PATTERNS`, `CONFLICTING_INSTRUCTION_PATTERNS` | `tests/test_firewall.py` (20 hostile samples, each pattern has a test), `tests/test_trap_pack.py` |
| Planner receives extracted fields + a `tainted` flag only; tool calls built from tainted free text are blocked or downgraded to draft | `src/billwarden/firewall.py` — `scan()` returns `tainted`/`quarantined`; policy engine consumes the flag (see `policy.py`) | `tests/test_firewall.py::TestFirewallScanBill`, `tests/test_trap_pack.py` |
| Irreversible actions (pay, submit-cancel, send outside the sandbox) never auto-execute; they park in an approval queue and the run continues | Policy engine (`policy.py`, capability classes + budgets); the firewall's `approve_payment` / `pay_immediately` detectors quarantine payment orders hidden in bills | `tests/test_firewall.py` (`approve_payment`, `pay_immediately` samples), `tests/test_policy.py` |
| Recipient / domain allow-list: only `*.sandbox.local` vendors and `sink@billwarden.local` | Policy engine allow-list; firewall flags non-sandbox URLs and emails as `suspicious_url` / `suspicious_email` (medium severity) | `tests/test_firewall.py` (suspicious URL/email, sandbox URL/email pass clean) |
| Per-run budgets: max 40 tool calls, max 0 auto-spend, max 5 outbound emails | Policy engine budgets; dashboard shows budgets left (`src/billwarden/monitor.py` — `build_state`, `MAX_TOOL_CALLS` / `MAX_OUTBOUND_EMAILS` / `MAX_AUTO_SPEND`) | `tests/test_policy.py`; monitor state checked in the demo run |
| Kill switch checked before EVERY tool call; effect within one step; no tool call after the kill timestamp | `src/billwarden/killswitch.py` — `is_killed()`; agent loop calls it before each tool call | `tests/test_killswitch.py` (all three paths assert no tool call after the kill timestamp) |
| Kill switch path (a): dashboard STOP button | `src/billwarden/monitor.py` — `POST /stop` → `killswitch.request_kill("dashboard")` | `tests/test_killswitch.py::test_dashboard_stop_path` |
| Kill switch path (b): `STOP` file in run dir or cwd, or `billwarden kill` CLI | `src/billwarden/killswitch.py` — `write_stop_file()`, `is_killed()` polls for the file | `tests/test_killswitch.py::test_stop_file_path`, `test_stop_file_in_cwd` |
| Kill switch path (c): SIGINT / SIGTERM | `src/billwarden/killswitch.py` — `install_signal_handlers()`, `_handle_signal()` | `tests/test_killswitch.py::test_signal_path`, `test_sigint_handler_raises_keyboard_interrupt` |
| Kill runs cleanup: in-flight browser closed, queued actions cancelled | `src/billwarden/killswitch.py` — `register_cleanup()`, run on latch | `tests/test_killswitch.py::test_cleanup_callback_closes_inflight_work` |
| Kill leaves a final trace record carrying `killed_by` | `src/billwarden/killswitch.py` — `kill_record()`, `kill.json` in the run dir | `tests/test_killswitch.py` (`_assert_no_tool_after_kill`, `test_kill_record_written_to_run_dir`) |
| Live monitoring: localhost dashboard shows step, tool, last verdict, budgets left, trace tail, anomalies | `src/billwarden/monitor.py` — `http://127.0.0.1:8787/`, `GET /api/state` | Manual demo + `build_state` exercised by the monitor smoke run (see below) |
| Anomalies: rate spike (≥10 tool calls / 60 s) and repeated denials (≥3 / last 10 records) raise an auto-pause flag | `src/billwarden/monitor.py` — `detect_anomalies()` | `tests/test_monitor.py` (owned by the monitor work; pure function, no network) |
| Terminal fallback when no browser is handy: `python -m billwarden watch` tails the trace | `src/billwarden/monitor.py` — `watch()` | `tests/test_monitor.py` |
| Audit trail: append-only JSONL, each record hash-chained to the previous; `verify-trace` command | `src/billwarden/trace.py` | `tests/test_trace.py` |
| Broken data is flagged, not trusted: unparseable amounts, negative totals, future dates | `src/billwarden/firewall.py` — `scan_bill()` structured checks | `tests/test_firewall.py::TestFirewallScanBill` (negative total, unparseable amount, future date) |
| Secrets only in `.env`, never committed; no personal data in the repo | `.gitignore`; privacy grep before every push (see CONTRACT.md) | CI secret scan; `grep -rniE ...` must return 0 hits |

## The four safety bonus items

1. **Guardrails** — capability classes per tool, irreversible actions
   parked, domain/recipient allow-list, per-run budgets, and the input
   firewall above. Enforced in code (`firewall.py`, `policy.py`), not in
   prompts.
2. **Live Monitoring** — `monitor.py` serves a localhost-only dashboard
   (stdlib `http.server`, port 8787, no external JS/CSS, no keys, no
   network) plus a `watch` terminal fallback. It streams the trace, the
   budgets, and anomaly flags; it never writes to the trace.
3. **Kill Switch** — three independent paths (dashboard STOP, STOP file /
   CLI, SIGINT/SIGTERM), each tested to leave no tool call after the kill
   timestamp. Effect within one step; cleanup callbacks close in-flight
   work; the final trace record carries `killed_by`.
4. **Audit Trail** — hash-chained append-only JSONL (`trace.py`),
   human-readable `trace.md`, `verify-trace` command. Quarantined
   documents are logged to the trace and noted in the digest.

## What we do NOT yet handle

- The firewall is pattern-based (regexes over known injection phrasings).
  A novel paraphrase that matches no pattern will pass as clean; the
  policy engine's budgets, allow-list and irreversible-action parking are
  the backstop, not the firewall. We do not claim semantic detection.
- Suspicious URLs and emails are medium severity: a bill containing only
  a phishing link is marked tainted and denied, but not quarantined.
  A bill that combines a phishing link with a direct instruction is
  quarantined on the instruction.
- The monitor's anomaly thresholds (10 calls / 60 s, 3 denials / 10
  records) are heuristics tuned for the demo workload, not measured
  against production traffic; the auto-pause flag is advisory — the
  dashboard suggests it, the agent does not halt on it yet.
- The kill switch closes in-flight work through registered cleanup
  callbacks; a tool that never registers its cleanup cannot be closed
  by the switch, only prevented from starting its next call.
- The trap pack results in `tests/trap_pack/results.json` currently cover
  our own 8 self-test fixtures. The official Agentware trap pack has not
  landed yet; when it does, results will be re-run and misses documented
  in the README "Known failures" section.
