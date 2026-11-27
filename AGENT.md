# AGENT.md — Billwarden

How this agent is built, what it can do, and how to run it. Written for a judge or a contributor who has never seen the repo before.

## Model

- **Default: mock planner.** A deterministic, rule-based policy. It takes the parsed bill fields (vendor, amount, date, charge type) plus a `tainted` flag from the input firewall, applies fixed rules, and emits the next `ToolCall`. Same tool loop, same trace format as LLM mode. No model weights, no API call, no cost, fully reproducible. Labelled honestly everywhere as rule-based — it is not an LLM and this file does not pretend otherwise.
- **Optional: OpenAI-compatible LLM.** Any endpoint that speaks the OpenAI chat-completions API: a hosted key you supply, or a free local model via Ollama. Set `MODEL=openai-compatible` and fill in `.env` (see `.env.example`). The LLM proposes tool calls; the policy engine still decides whether each one runs. The LLM never sees raw untrusted document text — only extracted fields plus a `tainted: true/false` flag.

## Stack

- **Language:** Python 3.11+ (developed on 3.12). Standard library only — no third-party dependencies. `requirements.txt` is empty on purpose.
- **Framework:** none. No agent framework, no web framework. Mock vendor sites and the live dashboard are `http.server` from the standard library; the SMTP sink is a minimal socket listener.
- **Browser:** the browser tool uses plain HTTP form POST against the mock vendor sites. If Playwright is available it may be used for the visible-browser demo path, but the import is guarded — the agent runs fine without it.

## The agent loop

One unattended run (`python -m billwarden run`, or `make demo` for the bundled fixtures):

1. **Trigger.** A new file appears in the inbox, a cron tick fires, or the CLI is invoked. The run starts with a fresh `run_id`, seed, and fixture hashes recorded at the top of the trace.
2. **Ingest.** Every bill in the inbox is parsed (`.eml`, text `.pdf`, `.csv`, `.json`). Parser output is structured fields only: vendor, amount, currency, date, charge type, subscription id.
3. **Firewall.** Each parsed document goes through the input firewall first: untrusted-content tagging, injection-pattern detection, schema validation. A document carrying an instruction in its free text is tagged `tainted: true` and, if hostile, quarantined — it still appears in the trace and digest, but its text never becomes an instruction and never flows into a tool argument.
4. **Reconcile.** Parsed bills are checked against `sandbox/ledger/subscriptions.yaml` (what you actually subscribed to) and `sandbox/last_year/` (what you paid last year). This is where the five findings come from: price hike, duplicate charge, charge after cancellation, trial-to-paid conversion, usage overcharge.
5. **Plan.** The planner (mock policy or LLM) looks at one finding at a time and proposes a single `ToolCall`: `{"tool": name, "args": {...}, "reason": "..."}` — or `{"tool": "finish", "args": {"summary": "..."}}` when there is nothing left to do.
6. **Policy check.** Every proposed call goes through the policy engine *before* it runs. Verdicts: `allow` (execute), `park` (irreversible — write to the approval queue, keep going), `deny` (blocked — log it, keep going, never execute). The kill switch is also checked before every tool call.
7. **Tools.** The call executes, the result is recorded, and the trace gets one record: what was seen, what was decided, what was called, what came back, the policy verdict, and why.
8. **Digest.** When the planner says finish (or the budget runs out), the agent writes `digest.md` (findings, actions, approval queue) and closes the trace. No human input happens anywhere in steps 1–8.

Per-run budgets, enforced in code: max 40 tool calls, max 0 auto-spend, max 5 outbound emails.

## Tools

Every tool call passes through `policy.check` first. Capability classes:

| Tool | Class | What it does |
|---|---|---|
| `parse` | read | Parse one bill file into structured fields. |
| `ledger_lookup` | read | Look up a subscription or last-year bill. |
| `browser_form` | act | Submit a form on a mock vendor site (dispute ticket, cancel/switch-plan up to the confirm button). |
| `smtp_send` | draft / act | Send a dispute email to the sandbox sink (`sink@billwarden.local` only). Anything outside the sandbox is `park`ed, never sent. |
| `calendar_add` | act | Add a renewal reminder. Local file only. |
| `digest_write` | act | Append a line to the weekly digest. |

Classes: `read` (no side effects), `draft` (writes a draft, sends nothing), `act` (reversible local side effect), `irreversible` (pay, submit-cancel, send outside the sandbox — never auto-executed, always parked).

## Traces

One JSON line per step in `traces/<run-id>/trace.jsonl`:

```json
{"seq": 1, "ts": "2026-11-28T02:00:00+08:00", "run_id": "...", "step": "ingest",
 "saw": "...", "decided": "...", "tool": "parse", "args": {...},
 "returned": "...", "policy": "allow", "reason": "...",
 "prev_hash": "...", "hash": "..."}
```

`hash = sha256(prev_hash + canonical JSON of the record without the hash fields)`. Each record chains to the previous one, so editing a middle record breaks every hash after it. `python -m billwarden verify-trace <file>` checks the chain. A human-readable `trace.md` is rendered from the same file.

## How to run it

All commands run from the repo root. `make` targets set the path for you; the bare `python -m billwarden` commands need `PYTHONPATH=src` (or `pip install -e .` first).

```bash
export PYTHONPATH=src
make demo            # one unattended run on bundled fixtures, offline, no keys
python -m billwarden run --inbox sandbox/inbox --mock
python -m billwarden watch        # live dashboard on localhost:8787
python -m billwarden kill         # stop a running agent
python -m billwarden verify-trace traces/<run-id>/trace.jsonl
```

Stop it mid-run, three ways: the STOP button on the dashboard, `touch STOP` in the repo root (or `billwarden kill`), or SIGINT/SIGTERM. Effect within one step: the in-flight browser step closes, queued actions are cancelled, and the final trace record carries `killed_by`. No tool call appears in the trace after the kill timestamp. See SAFETY.md for the rule → code path → test table.

## Configuration

All of it lives in `.env` (copy `.env.example`); nothing secret is committed. The only variables that change behaviour are `MODEL` (`mock` or `openai-compatible`), the `OPENAI_*` trio for LLM mode, and `BILLWARDEN_PORT` for the dashboard (default 8787).
