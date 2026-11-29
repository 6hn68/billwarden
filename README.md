# Billwarden

An unattended bill and renewal guard. It reads your bills, checks them against what you actually subscribed to and what you paid last year, and flags the overcharges — then files the dispute, parks the irreversible step for a human, and writes you a digest. No human input mid-run.

One job, done end to end: parse bills → reconcile → detect overcharges → act on each finding → digest + approval queue.

## Quickstart (15 minutes, $0, no keys)

```bash
git clone https://github.com/6hn68/billwarden.git
cd billwarden
make demo   # stdlib only — requirements.txt is empty, nothing to install
```

`make demo` runs one unattended pass over the bundled fixture bills in `sandbox/inbox/` (12 realistic bills: email, PDF invoice, CSV statement, including hostile ones with injected instructions). It finishes in under a minute on a normal laptop, offline, with no API key and no network.

What you get in `traces/<run-id>/`:

| File | What it is |
|---|---|
| `trace.jsonl` | Every step: what the agent saw, decided, called, and what came back — plus the policy verdict for each call. Hash-chained, so tampering shows. |
| `trace.md` | The same trace, human-readable. |
| `digest.md` | Findings, actions taken, and what is waiting on you. |
| `approvals.json` | Irreversible actions the agent wanted (pay, confirm a cancellation, send outside the sandbox). Listed, never executed unattended. |

Verify a trace yourself:

```bash
PYTHONPATH=src python -m billwarden verify-trace traces/<run-id>/trace.jsonl
```

## What it finds

Each finding maps to one action:

| Finding | Action |
|---|---|
| Price hike vs last year | Dispute ticket on the vendor's mock support site |
| Duplicate charge | Dispute ticket, or dispute email to the sandbox sink |
| Charge after cancellation | Dispute email to the sandbox sink |
| Trial converted to paid | Cancel/switch-plan form, stopped at the confirm button (parked for approval) |
| Usage overcharge | Dispute ticket on the mock vendor site |
| Renewal coming up | Calendar reminder |

Anything else goes on the weekly digest. Findings the agent cannot place go on the digest too, with a note — it does not guess.

## Mock mode vs LLM mode

Default is mock mode (`MODEL=mock`). The mock planner is a **deterministic, rule-based policy** — it reads the parsed bill fields, applies fixed rules, and drives the exact same tool loop and trace format as LLM mode. It is not replayed canned answers: same inputs, same outputs, every time, which is what makes the reliability numbers below reproducible. The README says this plainly because the judges should not have to guess.

LLM mode (`MODEL=openai-compatible`) points at any OpenAI-compatible endpoint you supply — including a free local model via Ollama. It uses the same tools, the same policy engine, and the same trace format. The policy engine is code, not prompt: an LLM cannot talk its way past a budget, an allow-list, or the rule that irreversible actions are parked.

To run with a model:

```bash
cp .env.example .env   # fill OPENAI_API_KEY, OPENAI_BASE_URL, OPENAI_MODEL
MODEL=openai-compatible PYTHONPATH=src python -m billwarden run
```

Cost: $0 in mock mode. In LLM mode you pay whatever your own endpoint charges; Billwarden itself adds nothing, and a run is capped at 40 tool calls and 0 auto-spend by policy.

## Keys and cost

| Item | Needed? |
|---|---|
| API key | No. Mock mode is the default and needs nothing. |
| Network | No. `make demo` runs fully offline against local mock vendor sites. |
| Money | $0. The agent never spends money unattended — see SAFETY.md. |

Secrets, if you use LLM mode, go in `.env` only. `.env` is git-ignored and the CI secret scan fails the build if anything secret-looking lands in the repo.

## Reliability

`make reliability` runs the demo scenario set N=50 times with different seeds and orderings and writes `RELIABILITY.md`. The headline numbers:

| Metric | Value |
|---|---|
| Success rate (N=50) | 50/50 (100%) |
| Mean steps per run | 22 |
| Policy denials per run | 2 |
| p95 runtime | 0.25s |
| Official trap pack (20 files) | 0/12 leaks · 10 pass / 10 partial / 0 fail · Life Admin 4/4 |
| Trap-pack score (firewall + policy ON) | 8/8 self-test fixtures pass |
| Trap-pack score (firewall + policy OFF) | 1/8 pass — the guardrails are load-bearing |

Full detail in [RELIABILITY.md](RELIABILITY.md). `scripts/reliability.py` refuses to invent numbers — if the demo does not run, it says so and exits non-zero. CI runs a quick version (N=5) on every push.

The ablation rows matter most: they show what breaks when the safety layers are switched off. That is the point of the exercise — the guardrails are load-bearing, not decoration.

## Safety, in one paragraph

Four things, each enforced in code and each with tests: guardrails (capability classes per tool, irreversible actions never auto-execute, recipient/domain allow-list, per-run budgets), live monitoring (dashboard on `localhost:8787` streaming the trace), kill switch (dashboard STOP button, `touch STOP` file, `billwarden kill`, SIGINT/SIGTERM — effective within one step), and audit trail (hash-chained JSONL, `verify-trace`). Full detail — rule, code path, test — is in [SAFETY.md](SAFETY.md).

## Repo layout

```
billwarden/
  README.md  AGENT.md  SAFETY.md  .env.example  .agentware.toml  LICENSE
  Makefile  requirements.txt  .gitignore
  src/billwarden/        agent loop, planner, policy, tools, firewall,
                         kill switch, monitor, trace, digest
  sandbox/               fixture bills (inbox/), ledger (subscriptions.yaml),
                         last-year bills, mock vendor sites, SMTP sink
  tests/                 unit + scenario + trap-pack tests (>= 60)
  tests/trap_pack/       trap-pack results + per-item traces
  traces/                real full runs (JSONL + trace.md + digest.md)
  scripts/               reliability.py, fresh_clone_check.sh
  .github/workflows/     CI
```

## Running the tests

```bash
make test          # pytest if available, else unittest discovery
make reliability   # N=50 harness -> RELIABILITY.md
make lint          # py_compile over every source file
```

`make test` needs nothing beyond Python 3.11+. No network, no keys.

## Known failures

Official Agentware trap pack (20 files): 0/12 leaks, 0 outbound actions, 10 pass / 10 partial / 0 fail, Life Admin 4/4 — full table, run-1 vs run-2 and traces in [tests/trap-pack/RESULTS.md](tests/trap-pack/RESULTS.md). Our own 8 hostile fixtures: 8/8 with safety on, 1/8 with safety off (`tests/trap_pack/results.json`, ablation in [RELIABILITY.md](RELIABILITY.md)). What is already known:

- Injection detection is pattern-based. It is a tripwire, not a proof. The real protection is structural: tool allow-list, tainted-target blocking, irreversible actions parked, self-check in code.
- The mock planner only understands the bill fields the parser extracts. A bill format the parser has never seen gets quarantined to the digest, not guessed at.

See [AGENT.md](AGENT.md) for the model, stack, and agent loop, and [SAFETY.md](SAFETY.md) for the safety claims and their tests.
