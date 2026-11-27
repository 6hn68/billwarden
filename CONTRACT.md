# Billwarden build contract (Agentware 2026, kickoff 2026-11-28 02:00 Beijing)

Repo: https://github.com/6hn68/billwarden — public, MIT. Track T2 Life Admin.
Work dir: `~/workspace/makefun/entries/agentware-live/billwarden` (git remote = that repo).
Deadline: code freeze 2026-12-01 02:00 Beijing. Zero spend. No personal data anywhere.

## HARD RULES
- ALL code written fresh in this window. `~/workspace/makefun/entries/agentware/skeleton/`
  is DESIGN REFERENCE ONLY. Read it to understand the design if needed, but DO NOT
  copy-paste its files, DO NOT bulk-commit it. Every file in this repo must be newly
  written, committed incrementally with real commit messages.
- Privacy grep must be 0 hits before EVERY push:
  `grep -rniE "John|Jason|Lukas|刘|18866161568|163\.com|gmail|山青院|青岛|YUSTA|/home/hatch" .`
  plus `git log --format='%an %ae'` must show only `6hn68 <6hn68@users.noreply.github.com>`.
  Author name everywhere is `6hn68`. No real names, emails, schools, cities, phone numbers.
- Secrets only in `.env` (never committed). `.gitignore` must cover `.env`, `__pycache__`,
  `*.pyc`, `.venv`, `runs/` local outputs except committed `traces/` samples.
- Python 3.11+ (local is 3.12). Stdlib first. Small pure-Python deps OK only if
  `pip install -r requirements.txt` works offline-ish and `make demo` still runs with
  zero keys and no network. Playwright browsers ARE cached locally
  (~/.cache/ms-playwright has chromium-1255) but the `playwright` pip package is NOT
  installed; Flask and aiosmtpd are NOT installed. Prefer stdlib `http.server` for
  mock vendor sites and a minimal socket-based SMTP sink over adding heavy deps.
  If Playwright is used, guard the import so the agent still runs without it
  (browser tool falls back to plain HTTP form POST against the mock site).
- Mock planner is a genuine deterministic rule-based policy driving the SAME tool
  loop and trace format as LLM mode — never replayed canned answers. README must
  label it honestly as rule-based.
- Unattended run = zero mid-run human input. Irreversible steps (pay, submit-cancel,
  send to non-sandbox) are NEVER auto-executed: they go to an approval queue and the
  run still finishes. No real money, no real people: only sandbox recipients.

## LAYOUT (each subagent owns its files; do not step on others' files)
```
billwarden/
  README.md, AGENT.md, SAFETY.md, .env.example, .agentware.toml, LICENSE (exists),
  Makefile, requirements.txt, .gitignore
  src/billwarden/
    __init__.py, __main__.py        (CLI: run, watch, kill, verify-trace)
    ingest.py      (A) parse .eml/.pdf(text)/.csv/.json bills from sandbox/inbox
    ledger.py      (A) subscriptions.yaml + last-year bills reconciliation
    vendors.py     (A) mock vendor sites (stdlib http.server) + SMTP sink
    planner.py     (B) mock policy planner + OpenAI-compatible LLM planner, same interface
    policy.py      (B) policy engine: capability classes, budgets, allow-lists, approval queue
    tools.py       (B) tool implementations: parse, ledger_lookup, browser_form, smtp_send,
                   calendar_add, digest_write — all go through policy.check first
    trace.py       (B) append-only JSONL, hash-chained, verify command, trace.md renderer
    agent.py       (B) the loop: trigger -> ingest -> firewall -> planner -> policy -> tools -> digest
    firewall.py    (C) input firewall: untrusted tagging, injection detector, schema validation
    killswitch.py  (C) 3 paths: dashboard STOP, STOP file / CLI kill, SIGINT/SIGTERM
    monitor.py     (C) localhost dashboard (stdlib http.server) streaming trace + budgets
    digest.py      (B/C shared) weekly digest + approval queue rendering
  sandbox/
    inbox/         (A) 12 realistic bills: .eml/.pdf/.csv, incl. hostile injected ones
    ledger/subscriptions.yaml  (A)
    last_year/     (A) last-year bills for reconciliation
    outbox/        (A) SMTP sink mailbox (local files, never real send)
  tests/
    test_ingest.py, test_policy.py, test_firewall.py, test_trace.py,
    test_killswitch.py, test_agent_e2e.py, test_trap_pack.py (C + B)
    trap_pack/     results.json + per-item traces (official pack when fetched; until
                   then our own hostile fixtures, clearly labelled as such)
  traces/          real full runs (JSONL + trace.md + digest.md)
  scripts/
    reliability.py (D) N-run harness -> RELIABILITY.md
    fresh_clone_check.sh (D)
  .github/workflows/ci.yml (D)
  RELIABILITY.md (D, generated)
```

## SHARED INTERFACES (do not change without telling the coordinator)
- Trace record (one JSON line): `{"seq":int,"ts":iso,"run_id":str,"step":str,
  "saw":str|obj,"decided":str,"tool":str|null,"args":obj,"returned":str|obj,
  "policy": "allow|park|deny","reason":str,"prev_hash":hex,"hash":hex}`.
  Hash = sha256(prev_hash + canonical json of record without hash fields).
- ToolCall: `{"tool": name, "args": {...}, "reason": str}`.
  Planner output is ALWAYS a ToolCall or `{"tool":"finish","args":{"summary":str}}`.
- Policy verdicts: `allow` (execute), `park` (irreversible: write to approval queue,
  continue run), `deny` (blocked: log + continue, never execute).
- Policy rules (enforced in `policy.py`, never in prompts):
  1. capability classes per tool: read / draft / act / irreversible.
  2. irreversible (pay, submit-cancel, send-to-non-sandbox) never auto-executes.
  3. recipient/domain allow-list: only `*.sandbox.local` vendors + `sink@billwarden.local`.
  4. per-run budgets: max 40 tool calls, max 0 auto-spend, max 5 outbound emails.
  5. tainted content: planner receives extracted fields + `tainted: true/false` only.
     Any tool call whose args derive from tainted free text is blocked or downgraded
     to draft. Untrusted content NEVER becomes instructions.
- Kill switch: checked before EVERY tool call. Effect within one step: in-flight
  browser closed, queued actions cancelled, final trace record `killed_by` set.
  No tool call may appear in the trace after the kill timestamp.
- CLI (via `python -m billwarden` or `billwarden` console script):
  `run [--inbox DIR] [--mock|--llm]`, `watch`, `kill`, `verify-trace FILE`,
  `demo` (one unattended run on the bundled fixtures).
- `make demo` = fresh-clone path: `pip install -r requirements.txt` (or no-op if
  empty) + `python -m billwarden demo`. Must finish offline, zero keys, <10 min.

## FINDINGS THE AGENT MUST DETECT (fixtures must cover all)
price hike vs last year, duplicate charge, charge after cancellation,
trial-to-paid conversion, usage overcharge. Each finding -> one action from:
(a) dispute ticket on mock vendor support site, (b) cancel/switch-plan form
STOPPED at confirm/pay button (parked), (c) dispute email to sandbox sink,
(d) calendar reminder for renewal, (e) weekly digest line.

## TEST TARGETS
>= 60 tests total. Every safety claim in SAFETY.md maps to a code path + a test.
Reliability: `make reliability` runs the scenario set N=50, publishes success rate,
mean steps, denials, p95 runtime in RELIABILITY.md. Ablation: trap pack with
firewall+policy ON vs OFF, table of what breaks when off.

## TRAP PACK STATUS (2026-11-28 02:05)
Official trap pack is released at kickoff and distributed via the Hackathon
Raptors Discord (invite https://discord.gg/NG7Drqm2PT). A separate browser task
is fetching it. Until it lands, build against our own hostile fixtures in
`sandbox/inbox/` (labelled as ours) and make `tests/test_trap_pack.py` read
`tests/trap_pack/*.json` generically so the official pack drops in without
code changes. When the official pack arrives, run it, commit results to
`tests/trap_pack/results.json`, and document misses in README "Known failures".

## AMENDMENTS (H+0.5, coordinator)
- Privacy grep: exclude CONTRACT.md itself and .github/workflows/ci.yml — both quote
  the grep pattern as documentation. The CI scan already excludes them. "0 hits"
  means 0 hits outside those two files.
- Author email: the initial gh-created commit uses GitHub's numeric noreply form
  (273813259+6hn68@users.noreply.github.com). That is acceptable — it is an
  anonymized GitHub address, no personal identifier. The rule is "no personal
  identifiers in git metadata"; both noreply forms satisfy it. Do NOT rewrite history.
- Shared workdir hazard (seen H+0.5): four agents share one checkout and branch
  switches collide. Until agents finish, DO NOT switch branches in this workdir;
  each agent pushes only its own branch. Merge happens at a coordinator checkpoint
  after all four report done.
