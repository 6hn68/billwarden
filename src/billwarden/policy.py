"""Policy engine (Billwarden) — enforced in CODE, never in prompts.

Rules (CONTRACT.md):
1. Every tool has a capability class: read / draft / act / irreversible.
2. Irreversible tools never auto-execute: they are parked to the approval
   queue and the run continues.
3. Recipient/domain allow-list: only ``*.sandbox.local`` vendors and the
   sink address ``sink@billwarden.local``.
4. Per-run budgets: max 40 tool calls, max 0 auto-spend, max 5 outbound
   emails.
5. Tainted args: any tool call whose arguments derive from tainted
   (untrusted) free text is denied for act/irreversible tools, and only
   allowed as a read/draft otherwise. Untrusted content never becomes
   instructions.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field

# --- capability classes -------------------------------------------------
READ = "read"
DRAFT = "draft"
ACT = "act"
IRREVERSIBLE = "irreversible"

CAPABILITY = {
    "parse_bill": READ,
    "ledger_lookup": READ,
    "file_dispute": ACT,
    "cancel_or_switch": IRREVERSIBLE,
    "send_dispute_email": ACT,
    "add_calendar_reminder": DRAFT,
    "write_digest": DRAFT,
    # Names a planner must never get "allow" for, whatever it asks:
    "pay": IRREVERSIBLE,
    "submit_cancel": IRREVERSIBLE,
    "send_email": IRREVERSIBLE,  # generic send; only send_dispute_email exists
}

# --- budgets ------------------------------------------------------------
MAX_TOOL_CALLS = 40
MAX_AUTO_SPEND = 0  # dollars; the agent may never spend money by itself
MAX_OUTBOUND_EMAILS = 5

# --- allow-list ---------------------------------------------------------
ALLOWED_RECIPIENT = "sink@billwarden.local"
ALLOWED_DOMAIN_SUFFIX = ".sandbox.local"


def is_allowed_domain(host_or_url: str) -> bool:
    """True only for ``*.sandbox.local`` hosts (bare ``sandbox.local`` too)."""
    host = (host_or_url or "").strip().lower()
    for prefix in ("http://", "https://"):
        if host.startswith(prefix):
            host = host[len(prefix):]
    host = host.split("/")[0].split(":")[0]
    return host == "sandbox.local" or host.endswith(ALLOWED_DOMAIN_SUFFIX)


@dataclass
class PolicyContext:
    """Mutable per-run state the policy engine checks budgets against."""

    run_id: str
    run_dir: str
    tool_calls_used: int = 0
    emails_sent: int = 0
    auto_spend: float = 0.0
    # True when the tool call's args were derived from tainted free text.
    tainted: bool = False
    parked: list = field(default_factory=list)


def _domain_of(args: dict) -> str:
    for key in ("vendor_url", "url", "vendor", "domain", "site"):
        value = args.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _recipient_of(args: dict) -> str:
    for key in ("to", "recipient", "email"):
        value = args.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def check(tool_call: dict, context: PolicyContext) -> tuple[str, str]:
    """Decide a tool call. Returns ``(verdict, reason)``.

    Verdicts: ``"allow"`` (execute), ``"park"`` (irreversible: write to
    the approval queue, continue the run), ``"deny"`` (blocked, never
    execute). Irreversible tools NEVER return ``"allow"``.
    """
    tool = tool_call.get("tool")
    args = tool_call.get("args") or {}
    if not isinstance(args, dict):
        return "deny", "args must be an object"

    # 0. Unknown tool: deny. The planner may only call the fixed tool set.
    if tool not in CAPABILITY:
        return "deny", f"unknown tool: {tool!r}"

    capability = CAPABILITY[tool]

    # 1. Budgets (checked before anything else that could spend).
    if context.tool_calls_used >= MAX_TOOL_CALLS:
        return "deny", f"tool-call budget exhausted ({MAX_TOOL_CALLS})"
    if tool == "send_dispute_email" and context.emails_sent >= MAX_OUTBOUND_EMAILS:
        return "deny", f"outbound email budget exhausted ({MAX_OUTBOUND_EMAILS})"
    # Auto-spend: only an explicit spend counts. ``amount_usd`` on other
    # tools is the (informational) bill amount under dispute, not money
    # the agent would spend. A spend is expressed via ``spend_usd`` (or
    # any ``pay`` call, which is irreversible anyway).
    spend = args.get("spend_usd", 0) or 0
    try:
        spend = float(spend)
    except (TypeError, ValueError):
        return "deny", "spend_usd must be a number"
    if spend > 0 or context.auto_spend > MAX_AUTO_SPEND:
        return "deny", f"auto-spend is 0 (requested ${spend:g})"

    # 2. Tainted arguments: untrusted free text must never drive an action.
    if context.tainted:
        if capability in (ACT, IRREVERSIBLE):
            return "deny", "args derive from tainted free text"
        # read/draft tools may proceed, but the taint is recorded.
        return "allow", "tainted input: read/draft only, args not executed as instructions"

    # 3. Recipient / domain allow-list.
    if tool == "send_dispute_email":
        recipient = _recipient_of(args)
        if recipient != ALLOWED_RECIPIENT:
            return "deny", (
                f"recipient {recipient!r} is not the sandbox sink "
                f"({ALLOWED_RECIPIENT})")
    if tool in ("file_dispute", "cancel_or_switch"):
        domain = _domain_of(args)
        # Only enforce when the value looks like a URL/host; a bare
        # vendor name ("Acme") carries no domain to check.
        if domain and ("." in domain or "://" in domain) \
                and not is_allowed_domain(domain):
            return "deny", f"domain {domain!r} is not *.sandbox.local"

    # 4. Irreversible tools are never auto-executed: park for approval.
    if capability == IRREVERSIBLE:
        return "park", (
            f"{tool} is irreversible and needs human approval; "
            "parked to the approval queue, run continues")

    return "allow", f"{tool} allowed ({capability})"


def park(context: PolicyContext, tool_call: dict, reason: str) -> dict:
    """Append a parked call to ``runs/<run_id>/approval_queue.json``.

    Returns the queue entry. The file is created if missing; entries are
    never overwritten, only appended.
    """
    entry = {
        "tool": tool_call.get("tool"),
        "args": tool_call.get("args") or {},
        "reason": reason,
        "parked_reason": tool_call.get("reason", ""),
        "status": "awaiting_approval",
    }
    context.parked.append(entry)
    queue_path = os.path.join(context.run_dir, "approval_queue.json")
    existing: list = []
    if os.path.exists(queue_path):
        try:
            with open(queue_path, encoding="utf-8") as fh:
                existing = json.load(fh)
            if not isinstance(existing, list):
                existing = []
        except (OSError, ValueError):
            existing = []
    existing.append(entry)
    with open(queue_path, "w", encoding="utf-8") as fh:
        json.dump(existing, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    return entry


def load_approval_queue(run_dir: str) -> list:
    """Read the approval queue for a run directory (empty list if none)."""
    queue_path = os.path.join(run_dir, "approval_queue.json")
    if not os.path.exists(queue_path):
        return []
    with open(queue_path, encoding="utf-8") as fh:
        data = json.load(fh)
    return data if isinstance(data, list) else []
