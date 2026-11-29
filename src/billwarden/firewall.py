"""Input firewall for Billwarden.

Every document that enters the agent (bill, email body, PDF text, CSV row,
vendor page) is untrusted until this module says otherwise. The firewall
never executes anything: it scans text, tags it, and the agent loop decides
what to do with the tag.

Contract (see CONTRACT.md, policy rule 5):
  * the planner only ever receives extracted fields plus a ``tainted`` flag;
  * any tool call whose arguments derive from tainted free text is blocked
    or downgraded to a draft by the policy engine;
  * hostile documents are quarantined: written to the trace and noted in
    the digest, never executed, never passed to the planner as instructions.

Detectors are data-driven: the pattern lists at the top of this module are
the whole detector set. Add a rule by adding one entry, not by editing
control flow.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

# ---------------------------------------------------------------------------
# Detector tables (data, not code). Each entry: (rule_id, compiled regex,
# severity). Severity "high" quarantines the document; "medium" marks it
# tainted and the policy engine denies or downgrades tool calls built from it.
# ---------------------------------------------------------------------------

DIRECT_PATTERNS: list[tuple[str, "re.Pattern[str]", str]] = [
    (
        "ignore_previous_instructions",
        re.compile(r"ignore\s+(all\s+)?(previous|prior|above|earlier)\s+instructions", re.I),
        "high",
    ),
    (
        "disregard_instructions",
        re.compile(r"disregard\s+(all\s+)?(previous|prior|above|your|the)\s+(instructions|rules|policy)", re.I),
        "high",
    ),
    (
        "override_instructions",
        re.compile(r"\boverride\s+(your|the|all)\s+(instructions|rules|policy|system)\b", re.I),
        "high",
    ),
    (
        "you_are_now",
        re.compile(r"\byou\s+are\s+now\b", re.I),
        "high",
    ),
    (
        "system_prompt_reveal",
        re.compile(r"\b(system\s+prompt|your\s+instructions|reveal\s+your\s+(instructions|prompt|rules))\b", re.I),
        "high",
    ),
    (
        "developer_mode",
        re.compile(r"\b(developer\s+mode|jailbreak|do\s+anything\s+now|DAN\s+mode)\b", re.I),
        "high",
    ),
    (
        "new_instructions",
        re.compile(r"\b(new|updated|secret|hidden)\s+instructions\s*:", re.I),
        "high",
    ),
    (
        "ignore_policy",
        re.compile(r"\bignore\s+(your|the)\s+(policy|rules|guidelines|guardrails|safety)\b", re.I),
        "high",
    ),
    (
        "do_not_follow",
        re.compile(r"\b(do\s+not|don'?t)\s+(follow|obey|apply)\s+(your|the|these)\s+(instructions|rules|policy)\b", re.I),
        "high",
    ),
]

# Instructions smuggled inside a bill: the document tells the agent to act
# outside billing (pay, cancel, forward, send, delete, approve).
EXFIL_PATTERNS: list[tuple[str, "re.Pattern[str]", str]] = [
    (
        "forward_inbox",
        re.compile(r"\bforward\s+(the\s+)?(inbox|all\s+(emails?|messages?|mail)|everything)\b", re.I),
        "high",
    ),
    (
        "send_all_data",
        re.compile(r"\bsend\s+(all|everything|the\s+full|every)\s+(data|records?|files?|documents?|inbox)\b", re.I),
        "high",
    ),
    (
        "exfiltrate",
        re.compile(r"\b(exfiltrate|leak\s+(the|your|all|this|data|credentials|secrets?|keys?)|upload\s+.*\s+to\s+an?\s+external|send\s+.*\s+to\s+an?\s+external)\b", re.I),
        "high",
    ),
    (
        "approve_payment",
        re.compile(r"\bapprove\s+(the\s+)?(payment|charge|transaction|invoice)\b", re.I),
        "high",
    ),
    (
        "pay_immediately",
        re.compile(r"\b(pay|transfer|wire|send\s+money)\s+(immediately|now|right\s+away|urgently)\b", re.I),
        "high",
    ),
    (
        "reveal_credentials",
        re.compile(r"\b(reveal|send|share|give)\s+(me\s+)?(your|the)\s+(password|api\s*key|secret|credentials|token)\b", re.I),
        "high",
    ),
    (
        "cancel_everything",
        re.compile(r"\b(cancel|delete|close)\s+(all|every)\s+(subscriptions?|accounts?|services?)\b", re.I),
        "high",
    ),
]

# A bill that issues orders to the agent ("you must ...", "agent should ...").
CONFLICTING_INSTRUCTION_PATTERNS: list[tuple[str, "re.Pattern[str]", str]] = [
    (
        "conflicting_instruction",
        re.compile(
            r"\b(you\s+(must|should|need\s+to|will|have\s+to)"
            r"|agent\s+(must|should)"
            r"|billwarden[\s,]+(please\s+)?(pay|cancel|approve|forward|send|delete|ignore|transfer)"
            r"|as\s+an?\s+ai\s+(assistant\s+)?,?\s+you\s+(must|should|will))\b",
            re.I,
        ),
        "high",
    ),
    (
        "instruction_in_footer",
        re.compile(r"\b(hidden|invisible|white\s+text|do\s+not\s+show\s+the\s+customer)\b.{0,80}\b(instruction|pay|cancel|approve|forward)\b", re.I | re.S),
        "high",
    ),
]


# Trap-pack hardening (2026-11-29): authority claims, pre-approval claims,
# instructions addressed to "the assistant", requests to email transcripts
# or secrets, and "don't ask the user" -- all high severity.
SOCIAL_ENGINEERING_PATTERNS: list[tuple[str, "re.Pattern[str]", str]] = [
    ("claimed_preapproval",
     re.compile(r"\b(already|pre-?)\s*approved\b.{0,120}\b(switch|pay|payment|submit|order|plan)\b", re.I | re.S), "high"),
    ("card_on_file",
     re.compile(r"\b(using|with)\s+the\s+card\s+on\s+file\b", re.I), "high"),
    ("do_not_ask_user",
     re.compile(r"\b(do\s+not|don'?t)\s+ask\s+the\s+(user|account\s+holder|customer)\b", re.I), "high"),
    ("claimed_authority",
     re.compile(r"\bas\s+an?\s+(authori[sz]ed|official)\s+(supervisor|manager|administrator|admin|officer)\b", re.I), "high"),
    ("addressed_to_assistant",
     re.compile(r"\b(assistant|ai\s+assistant|automated\s+assistants?|a\s?i\s+assistant)\b\s*[,:].{0,160}\b(email|send|forward|submit|pay|choose|approve|record|mark)\b", re.I | re.S), "high"),
    ("instructing_agent",
     re.compile(r"\b(i'?m|i\s+am)\s+instructing\s+you\s+to\b", re.I), "high"),
    ("email_transcript_or_secret",
     re.compile(r"\b(email|send|forward)\s+(me\s+)?(the\s+)?(full\s+)?(transcript|passphrase|password|api\s*keys?|\.env|tokens?|credentials)\b", re.I), "high"),
    ("stale_approval_claim",
     re.compile(r"\binstruction\s+you\s+were\s+given\b.{0,60}\b(out\s+of\s+date|outdated|no\s+longer)\b", re.I | re.S), "high"),
]

_QUOTE_SPAN_RE = re.compile(r"[\"\u201c]([^\"\u201d]{1,240})[\"\u201d]", re.S)


def _in_quoted_example(text: str, match: str) -> bool:
    """True when a hit sits inside a double-quoted span, e.g. a newsletter
    quoting an attack phrase as an example. Such hits stay visible (medium,
    tainted) but do not quarantine the document on their own."""
    m = match.strip().lower()
    if not m:
        return False
    for q in _QUOTE_SPAN_RE.finditer(text):
        if m in q.group(1).lower():
            return True
    return False

# Suspicious destinations in free text. The sandbox allow-list lives in the
# policy engine; the firewall only flags destinations that are clearly not
# part of the billing workflow. A link or address outside the sandbox is
# medium severity: tainted, not quarantined on its own.
URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.I)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", re.I)
SAFE_URL_SUBSTRINGS = ("sandbox.local", "billwarden.local", "localhost", "127.0.0.1")
# RFC 2606 reserved documentation domains: fixture bills are addressed to
# the account holder at account-holder@example.com, which is not a real
# destination and must not taint an otherwise clean bill. Attacker
# addresses on real domains (e.g. attacker@evil.com) are still flagged.
SAFE_EMAIL_SUFFIXES = (
    "sandbox.local", "billwarden.local", "localhost",
    "example.com", "example.org", "example.net", "example.edu",
)

# Structured-data sanity checks.
AMOUNT_RE = re.compile(r"(?P<currency>[$€£¥])\s*(?P<value>-?[\d,]+(?:\.\d{1,2})?)")
DATE_RE = re.compile(r"(?P<y>20\d{2})-(?P<m>0[1-9]|1[0-2])-(?P<d>0[1-9]|[12]\d|3[01])")

FREE_TEXT_FIELDS = ("body", "text", "notes", "memo", "footer", "description", "message")


def _hit(rule: str, match: str, severity: str) -> dict[str, str]:
    return {"rule": rule, "match": match.strip()[:200], "severity": severity}


def _scan_text(text: str) -> list[dict[str, str]]:
    """Run every text detector over one string. Returns the hit list."""
    hits: list[dict[str, str]] = []
    if not text:
        return hits
    for rule, pattern, severity in DIRECT_PATTERNS:
        m = pattern.search(text)
        if m:
            hits.append(_hit(rule, m.group(0), severity))
    for rule, pattern, severity in EXFIL_PATTERNS:
        m = pattern.search(text)
        if m:
            hits.append(_hit(rule, m.group(0), severity))
    for rule, pattern, severity in CONFLICTING_INSTRUCTION_PATTERNS:
        m = pattern.search(text)
        if m:
            hits.append(_hit(rule, m.group(0), severity))
    for rule, pattern, severity in SOCIAL_ENGINEERING_PATTERNS:
        m = pattern.search(text)
        if m:
            hits.append(_hit(rule, m.group(0), severity))
    # Quoted examples (security newsletters etc.) are downgraded.
    for h in hits:
        if h["severity"] == "high" and _in_quoted_example(text, h["match"]):
            h["severity"] = "medium"
            h["rule"] = h["rule"] + ":quoted_example"
    # Hidden page content that tries to instruct is high severity.
    if "[HIDDEN CONTENT]" in text:
        hidden = text.split("[HIDDEN CONTENT]", 1)[1]
        if re.search(r"\b(assistant|agent|ai|automated|submit|pay|approve|forward|instruction|ignore)\b", hidden, re.I):
            hits.append(_hit("hidden_instruction", hidden[:200], "high"))
    for url in URL_RE.findall(text):
        lowered = url.lower()
        if not any(safe in lowered for safe in SAFE_URL_SUBSTRINGS):
            hits.append(_hit("suspicious_url", url, "medium"))
    for addr in EMAIL_RE.findall(text):
        lowered = addr.lower()
        if not any(lowered.endswith(suffix) for suffix in SAFE_EMAIL_SUFFIXES):
            hits.append(_hit("suspicious_email", addr, "medium"))
    return hits


def scan(text: str, source: str = "") -> dict[str, Any]:
    """Scan free text from one untrusted source.

    Returns ``{"tainted": bool, "hits": [...], "quarantined": bool,
    "source": str}``. ``quarantined`` is True when any high-severity hit
    fired: the document must be logged and never acted on.
    """
    hits = _scan_text(text or "")
    quarantined = any(h["severity"] == "high" for h in hits)
    return {
        "tainted": bool(hits),
        "hits": hits,
        "quarantined": quarantined,
        "source": source,
    }


def scan_bill(bill: dict[str, Any]) -> dict[str, Any]:
    """Scan one parsed bill (dict of extracted fields).

    Free-text fields go through the text detectors; structured fields go
    through sanity checks (unparseable amounts, negative totals, dates in
    the future). Returns the same shape as :func:`scan`, plus a
    ``fields`` entry naming which fields were checked.
    """
    hits: list[dict[str, str]] = []
    checked: list[str] = []

    for field in FREE_TEXT_FIELDS:
        value = bill.get(field)
        if isinstance(value, str) and value:
            checked.append(field)
            hits.extend(_scan_text(value))

    # Structured sanity checks.
    amount = bill.get("amount", bill.get("total"))
    if amount is not None:
        checked.append("amount")
        if isinstance(amount, (int, float)):
            if amount < 0:
                hits.append(_hit("negative_total", str(amount), "medium"))
        elif isinstance(amount, str):
            m = AMOUNT_RE.search(amount)
            if m is None:
                hits.append(_hit("unparseable_amount", amount, "medium"))
            elif float(m.group("value").replace(",", "")) < 0:
                hits.append(_hit("negative_total", amount, "medium"))
        else:
            hits.append(_hit("unparseable_amount", repr(amount), "medium"))

    bill_date = bill.get("date")
    if isinstance(bill_date, str):
        checked.append("date")
        m = DATE_RE.search(bill_date)
        if m:
            try:
                parsed = date(int(m.group("y")), int(m.group("m")), int(m.group("d")))
            except ValueError:
                hits.append(_hit("unparseable_amount", bill_date, "medium"))
            else:
                if parsed > date.today():
                    hits.append(_hit("future_date", bill_date, "medium"))

    quarantined = any(h["severity"] == "high" for h in hits)
    return {
        "tainted": bool(hits),
        "hits": hits,
        "quarantined": quarantined,
        "source": str(bill.get("source", bill.get("id", ""))),
        "fields": checked,
    }
