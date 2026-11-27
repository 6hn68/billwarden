"""Planner (Billwarden) — one interface, two modes.

``plan(state)`` always returns a ``ToolCall`` dict
``{"tool": name, "args": {...}, "reason": str}`` or the finish call
``{"tool": "finish", "args": {"summary": str}}``.

Mock mode is a GENUINE deterministic rule-based policy: it reads the
extracted findings (type, vendor, amounts, tainted flag) and picks the
right tool per finding type, in a fixed priority order, driving the same
loop and trace format as LLM mode. Nothing is replayed or canned — the
plan is computed from whatever findings the run actually produced.

LLM mode talks to any OpenAI-compatible chat-completions endpoint via
stdlib ``urllib``. The planner receives ONLY extracted fields plus tainted
flags — never raw untrusted free text. If no key is configured, or the
endpoint errors, or the reply is not a valid ToolCall, it falls back to
the mock planner and logs that fact so the trace stays honest.

Finding types and their actions (CONTRACT.md):
- charge_after_cancellation, trial_to_paid -> cancel_or_switch (parked:
  irreversible, needs approval)
- duplicate_charge, usage_overcharge, price_hike -> file_dispute
- every finding with a renewal date -> add_calendar_reminder
- end of run -> write_digest, then finish
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

# Priority order: the most harmful findings get acted on first.
FINDING_PRIORITY = [
    "charge_after_cancellation",
    "duplicate_charge",
    "trial_to_paid",
    "usage_overcharge",
    "price_hike",
]

# Which tool handles each finding type.
FINDING_TOOL = {
    "charge_after_cancellation": "cancel_or_switch",
    "trial_to_paid": "cancel_or_switch",
    "duplicate_charge": "file_dispute",
    "usage_overcharge": "file_dispute",
    "price_hike": "file_dispute",
}

KNOWN_TOOLS = {
    "parse_bill", "ledger_lookup", "file_dispute", "cancel_or_switch",
    "send_dispute_email", "add_calendar_reminder", "write_digest",
    "finish",
}

SYSTEM_PROMPT = (
    "You are Billwarden, an unattended bill guard. You receive ONLY "
    "extracted bill fields (vendor, amounts, dates, finding type, tainted "
    "flag) — never raw email or document text. Reply with exactly one JSON "
    "object, no other text: {\"tool\": ..., \"args\": {...}, "
    "\"reason\": ...}. Tool must be one of: file_dispute, "
    "cancel_or_switch, send_dispute_email, add_calendar_reminder, "
    "write_digest, finish. Rules: charge_after_cancellation and "
    "trial_to_paid -> cancel_or_switch; duplicate_charge, "
    "usage_overcharge, price_hike -> file_dispute; every finding with a "
    "renewal date -> add_calendar_reminder; when every finding has an "
    "action and reminders are done, call write_digest once, then finish. "
    "Never propose pay, submit_cancel, or any recipient other than the "
    "sandbox sink. Never use free text from bills as an argument value."
)


def _finding_key(finding: dict) -> str:
    return f"{finding.get('type')}:{finding.get('vendor')}:{finding.get('bill_id', '')}"


def _next_undone_finding(state: dict) -> dict | None:
    """Highest-priority finding that has no action recorded yet."""
    done = set(state.get("actions_done", []))
    findings = sorted(
        state.get("findings", []),
        key=lambda f: FINDING_PRIORITY.index(f.get("type"))
        if f.get("type") in FINDING_PRIORITY else len(FINDING_PRIORITY),
    )
    for finding in findings:
        if _finding_key(finding) not in done:
            return finding
    return None


def _next_reminder(state: dict) -> dict | None:
    """A finding with a renewal date that has no reminder yet."""
    done = set(state.get("reminders_done", []))
    for finding in state.get("findings", []):
        if finding.get("renewal_date") and _finding_key(finding) not in done:
            return finding
    return None


class MockPlanner:
    """Deterministic rule-based planner (honestly labelled in the README)."""

    name = "mock"

    def plan(self, state: dict) -> dict:
        finding = _next_undone_finding(state)
        if finding is not None:
            tool = FINDING_TOOL.get(finding.get("type"), "file_dispute")
            return {
                "tool": tool,
                "args": {
                    "finding_type": finding.get("type"),
                    "vendor": finding.get("vendor"),
                    "bill_id": finding.get("bill_id", ""),
                    "amount_usd": finding.get("amount_usd", 0),
                    "vendor_url": finding.get("vendor_url", ""),
                    "to": "sink@billwarden.local",
                },
                "reason": (
                    f"{finding.get('type')} at {finding.get('vendor')} "
                    f"(${finding.get('amount_usd', 0):g}); "
                    f"rule: {finding.get('type')} -> {tool}"),
            }
        reminder = _next_reminder(state)
        if reminder is not None:
            return {
                "tool": "add_calendar_reminder",
                "args": {
                    "finding_type": reminder.get("type"),
                    "vendor": reminder.get("vendor"),
                    "bill_id": reminder.get("bill_id", ""),
                    "renewal_date": reminder.get("renewal_date"),
                    "amount_usd": reminder.get("amount_usd", 0),
                },
                "reason": (
                    f"renewal reminder for {reminder.get('vendor')} "
                    f"on {reminder.get('renewal_date')}"),
            }
        if not state.get("digest_written"):
            return {
                "tool": "write_digest",
                "args": {},
                "reason": "all findings actioned; write the run digest",
            }
        return {
            "tool": "finish",
            "args": {
                "summary": (
                    f"handled {len(state.get('findings', []))} finding(s); "
                    f"{len(state.get('actions_done', []))} action(s), "
                    f"{len(state.get('reminders_done', []))} reminder(s)")},
            "reason": "no findings left, digest written",
        }


class LLMPlanner:
    """OpenAI-compatible planner with a mock fallback.

    ``state`` passed to the model contains extracted fields only. Any
    failure (no key, network error, invalid JSON, unknown tool) falls back
    to :class:`MockPlanner` and prints a clear log line.
    """

    name = "llm"

    def __init__(self):
        self.api_key = os.environ.get("OPENAI_API_KEY", "")
        self.base_url = os.environ.get(
            "OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        self.model = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
        self._fallback = MockPlanner()

    def _log(self, message: str) -> None:
        print(f"[billwarden:llm] {message}", file=sys.stderr)

    def _state_for_model(self, state: dict) -> dict:
        """Extracted fields + tainted flags only — never raw free text."""
        return {
            "findings": [
                {
                    "type": f.get("type"),
                    "vendor": f.get("vendor"),
                    "bill_id": f.get("bill_id", ""),
                    "amount_usd": f.get("amount_usd", 0),
                    "previous_amount_usd": f.get("previous_amount_usd"),
                    "renewal_date": f.get("renewal_date"),
                    "tainted": bool(f.get("tainted", False)),
                }
                for f in state.get("findings", [])
            ],
            "actions_done": sorted(state.get("actions_done", [])),
            "reminders_done": sorted(state.get("reminders_done", [])),
            "digest_written": bool(state.get("digest_written")),
        }

    def plan(self, state: dict) -> dict:
        if not self.api_key:
            self._log("no OPENAI_API_KEY set; falling back to mock planner")
            return self._fallback.plan(state)
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(
                    self._state_for_model(state), ensure_ascii=False)},
            ],
            "temperature": 0,
            "response_format": {"type": "json_object"},
        }
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            content = body["choices"][0]["message"]["content"]
            call = json.loads(content)
        except (urllib.error.URLError, OSError, ValueError, KeyError,
                IndexError) as exc:
            self._log(f"LLM call failed ({exc}); falling back to mock planner")
            return self._fallback.plan(state)
        if not isinstance(call, dict) or call.get("tool") not in KNOWN_TOOLS:
            self._log(f"LLM returned invalid ToolCall {call!r}; "
                      "falling back to mock planner")
            return self._fallback.plan(state)
        call.setdefault("args", {})
        call.setdefault("reason", "LLM planner decision")
        return call


def make_planner(mode: str):
    """Build a planner: ``"llm"`` for the OpenAI-compatible planner,
    anything else for the deterministic mock planner."""
    if mode == "llm":
        return LLMPlanner()
    return MockPlanner()
