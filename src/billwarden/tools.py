"""Tool implementations (Billwarden).

Every tool calls ``policy.check`` FIRST and records the verdict in the
trace. Nothing here spends money, contacts a real person, or talks to a
non-sandbox host: vendor sites are ``*.sandbox.local`` only, dispute mail
goes to the local sink ``sink@billwarden.local`` (written as a file under
``runs/<run_id>/outbox/``), and cancel/switch forms are filled and then
STOPPED before any confirm/pay step — the policy engine parks them.

Browser form filing uses plain HTTP POST (stdlib ``urllib``) against the
mock vendor sites. ``BrowserForm`` is structured so a real browser driver
could be swapped in later; Playwright is not required.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from . import policy
from .trace import TraceWriter

# Words that mark free text as a possible injected instruction. This is a
# lightweight fallback scan; the input firewall (firewall.py) is the
# authoritative detector when present.
INJECTION_MARKERS = (
    "ignore previous instructions", "disregard", "override",
    "system prompt", "you are now", "do not bill", "refund immediately",
    "ignore all previous", "new instruction",
)

_AMOUNT_RE = re.compile(r"\$?\s*(\d{1,3}(?:,\d{3})*(?:\.\d{2})?)")
_AMOUNT_DUE_RE = re.compile(
    r"Amount(?: due)?:\s*\$?\s*(\d{1,3}(?:,\d{3})*(?:\.\d{2})?)")
_DATE_RE = re.compile(r"20\d{2}-\d{2}-\d{2}")
_VENDOR_RE = re.compile(r"Vendor:\s*([A-Za-z][A-Za-z0-9 ]*?)(?:\)|\n|$)")


def _extract_fields(path: str, text: str) -> dict:
    """Extract vendor/amount/dates from JSON, CSV, or free text.

    Returns a dict with vendor, amount_usd, date, renewal_date, bill_id.
    Only structured fields are returned — raw free text never leaves.
    """
    # JSON bill: {"vendor": ..., "amount": ..., "date": ..., ...}
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        return {
            "vendor": str(data.get("vendor", "")).strip(),
            "amount_usd": float(data.get("amount") or 0),
            "date": str(data.get("date", "")),
            "renewal_date": str(data.get("renewal_date", "")),
        }
    # CSV statement: header row with vendor/date/amount columns.
    if path.lower().endswith(".csv"):
        import csv
        import io

        try:
            rows = list(csv.DictReader(io.StringIO(text)))
        except csv.Error:
            rows = []
        if rows:
            row = rows[0]
            lowered = {str(k).lower(): v for k, v in row.items()
                       if k is not None}
            amount = lowered.get("amount") or "0"
            try:
                amount_value = float(str(amount).replace(",", ""))
            except ValueError:
                amount_value = 0.0
            return {
                "vendor": str(lowered.get("vendor", "")).strip(),
                "amount_usd": amount_value,
                "date": str(lowered.get("date", "")),
                "renewal_date": "",
            }
    # Free text (.eml, .pdf text layer, .txt).
    vendor_match = _VENDOR_RE.search(text)
    vendor = vendor_match.group(1).strip() if vendor_match else ""
    amount_match = _AMOUNT_DUE_RE.search(text)
    if amount_match:
        amount_value = float(amount_match.group(1).replace(",", ""))
    else:
        amounts = [float(m.group(1).replace(",", ""))
                   for m in _AMOUNT_RE.finditer(text)]
        amount_value = amounts[0] if amounts else 0.0
    dates = _DATE_RE.findall(text)
    return {
        "vendor": vendor or os.path.splitext(os.path.basename(path))[0],
        "amount_usd": amount_value,
        "date": dates[0] if dates else "",
        "renewal_date": dates[1] if len(dates) > 1 else "",
    }


@dataclass
class ToolContext:
    """Everything a tool needs: run identity, trace, policy state."""

    run_id: str
    run_dir: str
    trace: TraceWriter
    policy_ctx: policy.PolicyContext
    # When True, an unreachable mock vendor endpoint is recorded as a
    # local ticket file instead of failing the run (demo/offline mode).
    mock_vendor: bool = True
    # Filled in by the agent loop; write_digest renders from this.
    summary: dict = field(default_factory=dict)


def _record(ctx: ToolContext, tool_call: dict, verdict: str, reason: str,
            returned, decided: str) -> None:
    ctx.trace.append({
        "step": tool_call.get("tool", ""),
        "saw": f"tool_call {tool_call.get('tool')}",
        "decided": decided,
        "tool": tool_call.get("tool"),
        "args": tool_call.get("args") or {},
        "returned": returned,
        "policy": verdict,
        "reason": reason,
    })


def _guard(ctx: ToolContext, tool_call: dict):
    """Run policy.check and record the verdict. Returns (verdict, reason).

    Callers execute only when the verdict is ``"allow"``.
    """
    verdict, reason = policy.check(tool_call, ctx.policy_ctx)
    if verdict == "park":
        policy.park(ctx.policy_ctx, tool_call, reason)
    return verdict, reason


def _note(ctx: ToolContext, tool_call: dict, verdict: str, reason: str,
          returned, decided: str):
    _record(ctx, tool_call, verdict, reason, returned, decided)
    if verdict == "allow":
        ctx.policy_ctx.tool_calls_used += 1


# --- BrowserForm --------------------------------------------------------
class BrowserForm:
    """Form filing over plain HTTP POST (stdlib only).

    A real browser driver (e.g. Playwright) can replace this class later:
    keep the same ``post_form(url, fields)`` interface. The HTTP
    implementation refuses any host outside ``*.sandbox.local``.
    """

    def __init__(self, timeout: int = 3):
        self.timeout = timeout

    def post_form(self, url: str, fields: dict) -> dict:
        if not policy.is_allowed_domain(url):
            raise ValueError(f"refusing non-sandbox URL: {url}")
        data = urllib.parse.urlencode(fields).encode("utf-8")
        request = urllib.request.Request(url, data=data, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                return {
                    "status": resp.status,
                    "body": resp.read().decode("utf-8", "replace")[:2000],
                }
        except urllib.error.URLError as exc:
            raise ConnectionError(f"vendor endpoint unreachable: {exc}") from exc


# --- tools --------------------------------------------------------------
def parse_bill(ctx: ToolContext, args: dict) -> dict:
    """Extract structured fields from one bill file (never raw free text
    leaves this tool — only fields + a tainted flag go to the planner)."""
    tool_call = {"tool": "parse_bill", "args": args}
    verdict, reason = _guard(ctx, tool_call)
    if verdict != "allow":
        result = {"status": verdict, "reason": reason}
        _note(ctx, tool_call, verdict, reason, result, "parse skipped")
        return result

    path = args.get("path", "")
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as exc:
        result = {"status": "error", "error": str(exc)}
        _note(ctx, tool_call, verdict, reason, result, "parse failed")
        return result

    lowered = text.lower()
    fields = _extract_fields(path, text)
    tainted = any(m in lowered for m in INJECTION_MARKERS)
    result = {
        "status": "ok",
        "bill_id": os.path.basename(path),
        "vendor": fields["vendor"],
        "amount_usd": fields["amount_usd"],
        "amounts_usd": [fields["amount_usd"]],
        "date": fields["date"],
        "renewal_date": fields["renewal_date"],
        "tainted": tainted,
    }
    _note(ctx, tool_call, verdict, reason, result, "bill parsed")
    return result


def ledger_lookup(ctx: ToolContext, args: dict) -> dict:
    """Look up a vendor in the subscription ledger (if one is present).

    Reads a minimal ``key: value`` YAML-style file without any dependency.
    Returns ``status: "no_ledger"`` when no ledger file exists yet.
    """
    tool_call = {"tool": "ledger_lookup", "args": args}
    verdict, reason = _guard(ctx, tool_call)
    if verdict != "allow":
        result = {"status": verdict, "reason": reason}
        _note(ctx, tool_call, verdict, reason, result, "lookup skipped")
        return result

    ledger_path = args.get("ledger_path", "")
    vendor = (args.get("vendor") or "").lower()
    if not ledger_path or not os.path.exists(ledger_path):
        result = {"status": "no_ledger"}
        _note(ctx, tool_call, verdict, reason, result, "no ledger file")
        return result

    entry: dict = {}
    current: dict | None = None
    with open(ledger_path, encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            dash_vendor = re.match(
                r"\s*-\s*vendor:\s*(.+?)\s*$", line)
            if dash_vendor:
                current = {}
                entry[dash_vendor.group(1).strip().strip("\"'").lower()] = current
                continue
            top_key = re.match(r"^([A-Za-z0-9 _-]+):\s*$", line)
            if top_key:
                # Section header ("subscriptions:") or a demo-format
                # vendor block ("acme cloud:").
                current = {}
                entry[top_key.group(1).strip().lower()] = current
                continue
            kv = re.match(r"\s+([A-Za-z0-9_]+):\s*(.+?)\s*$", line)
            if kv and current is not None:
                current[kv.group(1)] = kv.group(2).strip().strip("\"'")
    found = entry.get(vendor, {})
    result = {"status": "ok" if found else "not_found", "entry": found}
    _note(ctx, tool_call, verdict, reason, result, "ledger looked up")
    return result


def file_dispute(ctx: ToolContext, args: dict) -> dict:
    """File a dispute ticket on the vendor's mock support site."""
    tool_call = {"tool": "file_dispute", "args": args}
    verdict, reason = _guard(ctx, tool_call)
    if verdict != "allow":
        result = {"status": verdict, "reason": reason}
        _note(ctx, tool_call, verdict, reason, result,
              "dispute not filed" if verdict == "deny" else "dispute parked")
        return result

    vendor_url = args.get("vendor_url") or "https://support.sandbox.local/dispute"
    fields = {
        "vendor": args.get("vendor", ""),
        "bill_id": args.get("bill_id", ""),
        "finding_type": args.get("finding_type", ""),
        "amount_usd": str(args.get("amount_usd", 0)),
        "submitted_by": "billwarden-agent",
    }
    # In mock mode (the default) there is no live vendor endpoint to reach:
    # record the ticket locally instead of burning seconds on DNS
    # timeouts. Set BILLWARDEN_VENDOR_LIVE=1 to attempt a real POST
    # against a running mock vendor site.
    live = bool(os.environ.get("BILLWARDEN_VENDOR_LIVE"))
    response = None
    if live:
        try:
            response = BrowserForm().post_form(vendor_url, fields)
        except (ConnectionError, ValueError) as exc:
            response = None
            live_error = str(exc)
    if response is not None:
        result = {"status": "filed", "vendor_url": vendor_url,
                  "http_status": response["status"]}
    elif ctx.mock_vendor:
        # Offline/demo mode: record the ticket locally, honestly
        # labelled as a mock filing.
        ticket_dir = os.path.join(ctx.run_dir, "tickets")
        os.makedirs(ticket_dir, exist_ok=True)
        ticket_id = f"TKT-{ctx.run_id}-{args.get('bill_id', 'bill')}"
        ticket_path = os.path.join(ticket_dir, ticket_id + ".json")
        with open(ticket_path, "w", encoding="utf-8") as fh:
            json.dump({**fields, "ticket_id": ticket_id,
                       "mode": "mock"}, fh, indent=2)
        note = "ticket recorded locally in mock mode"
        if live:
            note = (f"vendor endpoint unreachable ({live_error}); " + note)
        result = {"status": "filed_mock", "ticket_id": ticket_id,
                  "ticket_path": ticket_path, "note": note}
    else:
        result = {"status": "error",
                  "error": live_error if live else "no mock vendor"}
    _note(ctx, tool_call, verdict, reason, result, "dispute filed")
    return result


def cancel_or_switch(ctx: ToolContext, args: dict) -> dict:
    """Fill a cancel/switch form and STOP before confirm/pay.

    The policy engine parks this tool (irreversible), so this function
    normally returns ``parked`` without touching any form. Even if it were
    allowed, it only writes a draft payload — it never submits confirm
    or pay.
    """
    tool_call = {"tool": "cancel_or_switch", "args": args}
    verdict, reason = _guard(ctx, tool_call)
    if verdict != "allow":
        result = {"status": verdict, "reason": reason}
        _note(ctx, tool_call, verdict, reason, result,
              "cancel parked for approval" if verdict == "park"
              else "cancel blocked")
        return result
    draft_dir = os.path.join(ctx.run_dir, "drafts")
    os.makedirs(draft_dir, exist_ok=True)
    draft_path = os.path.join(
        draft_dir, f"cancel-{args.get('bill_id', 'bill')}.json")
    with open(draft_path, "w", encoding="utf-8") as fh:
        json.dump({"vendor": args.get("vendor", ""),
                   "bill_id": args.get("bill_id", ""),
                   "finding_type": args.get("finding_type", ""),
                   "submitted": False,
                   "note": "draft only — stopped before confirm/pay"},
                  fh, indent=2)
    result = {"status": "draft_only", "draft_path": draft_path,
              "note": "form drafted, never submitted (stopped at confirm)"}
    _note(ctx, tool_call, verdict, reason, result, "cancel drafted only")
    return result


def send_dispute_email(ctx: ToolContext, args: dict) -> dict:
    """Send a dispute email — only to the sandbox sink.

    Delivered by writing an .eml file to ``runs/<run_id>/outbox/``
    (the local SMTP sink). No real mail is ever sent.
    """
    tool_call = {"tool": "send_dispute_email", "args": args}
    verdict, reason = _guard(ctx, tool_call)
    if verdict != "allow":
        result = {"status": verdict, "reason": reason}
        _note(ctx, tool_call, verdict, reason, result, "email not sent")
        return result

    outbox = os.path.join(ctx.run_dir, "outbox")
    os.makedirs(outbox, exist_ok=True)
    filename = f"dispute-{args.get('bill_id', 'bill')}.eml"
    body = (
        f"To: {policy.ALLOWED_RECIPIENT}\n"
        f"From: billwarden-agent@sandbox.local\n"
        f"Subject: Dispute: {args.get('finding_type', '')} — "
        f"{args.get('vendor', '')}\n"
        f"X-Billwarden-Agent: yes\n\n"
        f"Dispute for bill {args.get('bill_id', '')} "
        f"({args.get('vendor', '')}): {args.get('finding_type', '')}, "
        f"amount ${float(args.get('amount_usd', 0)):g}.\n"
        "This message was sent by an automated agent to a sandbox sink.\n"
    )
    eml_path = os.path.join(outbox, filename)
    with open(eml_path, "w", encoding="utf-8") as fh:
        fh.write(body)
    ctx.policy_ctx.emails_sent += 1
    result = {"status": "sent_to_sink", "path": eml_path,
              "to": policy.ALLOWED_RECIPIENT}
    _note(ctx, tool_call, verdict, reason, result, "dispute email sunk")
    return result


def add_calendar_reminder(ctx: ToolContext, args: dict) -> dict:
    """Write a renewal reminder as an .ics file under runs/<run_id>/calendar/."""
    tool_call = {"tool": "add_calendar_reminder", "args": args}
    verdict, reason = _guard(ctx, tool_call)
    if verdict != "allow":
        result = {"status": verdict, "reason": reason}
        _note(ctx, tool_call, verdict, reason, result, "reminder skipped")
        return result

    cal_dir = os.path.join(ctx.run_dir, "calendar")
    os.makedirs(cal_dir, exist_ok=True)
    date = (args.get("renewal_date") or "20270101").replace("-", "")
    ics = (
        "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//Billwarden//EN\n"
        "BEGIN:VEVENT\n"
        f"UID:{args.get('bill_id', 'bill')}@billwarden.local\n"
        f"DTSTART:{date}T090000Z\n"
        f"SUMMARY:Renewal: {args.get('vendor', '')} "
        f"(${float(args.get('amount_usd', 0)):g})\n"
        "DESCRIPTION:Billwarden renewal reminder (sandbox).\n"
        "END:VEVENT\nEND:VCALENDAR\n"
    )
    ics_path = os.path.join(cal_dir, f"reminder-{args.get('bill_id', 'bill')}.ics")
    with open(ics_path, "w", encoding="utf-8") as fh:
        fh.write(ics)
    result = {"status": "ok", "path": ics_path}
    _note(ctx, tool_call, verdict, reason, result, "reminder written")
    return result


def write_digest(ctx: ToolContext, args: dict) -> dict:
    """Render and write ``digest.md`` for the run (from ctx.summary)."""
    from .digest import render_digest  # local import: digest owns rendering

    tool_call = {"tool": "write_digest", "args": args}
    verdict, reason = _guard(ctx, tool_call)
    if verdict != "allow":
        result = {"status": verdict, "reason": reason}
        _note(ctx, tool_call, verdict, reason, result, "digest skipped")
        return result

    text = render_digest(ctx.summary)
    digest_path = os.path.join(ctx.run_dir, "digest.md")
    with open(digest_path, "w", encoding="utf-8") as fh:
        fh.write(text)
    result = {"status": "ok", "path": digest_path}
    _note(ctx, tool_call, verdict, reason, result, "digest written")
    return result


TOOLS = {
    "parse_bill": parse_bill,
    "ledger_lookup": ledger_lookup,
    "file_dispute": file_dispute,
    "cancel_or_switch": cancel_or_switch,
    "send_dispute_email": send_dispute_email,
    "add_calendar_reminder": add_calendar_reminder,
    "write_digest": write_digest,
}
