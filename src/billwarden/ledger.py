"""Ledger: subscriptions + last-year bills -> reconciliation findings.

Stdlib only. The subscriptions file is a small, fixed-shape YAML subset
(see sandbox/ledger/subscriptions.yaml); this module ships a minimal
parser for exactly that shape instead of depending on PyYAML.

Finding dict:
    type            str: price_hike | duplicate | post_cancel |
                         trial_to_paid | usage_overcharge
    vendor          str
    amount          float  the charged amount at issue
                           (for usage_overcharge: the overage portion)
    expected_amount float  what should have been charged
                           (for usage_overcharge: 0.00 -- no overage is
                           expected inside the allowance)
    evidence        str   human-readable, cites the numbers compared
    severity        str: low | medium | high
    bill_id         str   the bill this finding came from

Detection rules
---------------
price_hike:        bill base amount > baseline * 1.05, where baseline is
                   the last-year bill for the vendor when present, else
                   the ledger ``last_year_price``. The base amount is the
                   bill total minus any usage overage, so an overage does
                   not masquerade as a hike.
duplicate:        same vendor + same amount + same billing date appearing
                   more than once (needs the full bill list -- see
                   ``reconcile_all``). Reported on the 2nd+ occurrence.
post_cancel:      ledger status is ``cancelled`` and the bill date is
                   after ``cancelled_date``.
trial_to_paid:    ledger status is ``trial`` and a non-zero bill arrives
                   on/after ``trial_end``.
usage_overcharge: bill carries usage_gb > allowance_gb (bill fields win;
                   ledger ``allowance_gb`` is the fallback).

Unknown vendors never crash reconciliation: they simply yield no
findings (nothing to compare against).
"""

from pathlib import Path

try:
    from .ingest import parse_file, parse_inbox
except ImportError:  # standalone use: `sys.path` points at src/billwarden
    from ingest import parse_file, parse_inbox

PRICE_HIKE_THRESHOLD = 0.05  # >5% over baseline counts as a hike
HIGH_HIKE_THRESHOLD = 0.20   # >20% is high severity

FINDING_TYPES = (
    "price_hike",
    "duplicate",
    "post_cancel",
    "trial_to_paid",
    "usage_overcharge",
)


# ---------------------------------------------------------------------------
# Minimal YAML-subset loader (subscriptions.yaml shape only).
# ---------------------------------------------------------------------------
def load_subscriptions(path):
    """Load subscriptions.yaml -> list of dicts (values: str/float)."""
    text = Path(path).read_text(encoding="utf-8")
    subscriptions = []
    current = None
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        if not line.strip() or line.strip().startswith("#"):
            continue
        stripped = line.strip()
        if stripped == "subscriptions:":
            continue
        if stripped.startswith("- "):
            current = {}
            subscriptions.append(current)
            stripped = stripped[2:].strip()
            if not stripped:
                continue
        if current is None:
            continue
        if ":" not in stripped:
            continue
        key, _, value = stripped.partition(":")
        current[key.strip()] = _yaml_scalar(value.strip())
    return subscriptions


def _yaml_scalar(value):
    if value == "":
        return None
    if (value.startswith('"') and value.endswith('"')) or (
            value.startswith("'") and value.endswith("'")):
        return value[1:-1]
    try:
        if "." in value:
            return float(value)
        return int(value)
    except ValueError:
        return value


# ---------------------------------------------------------------------------
# Last-year bills.
# ---------------------------------------------------------------------------
def load_last_year(directory):
    """Parse last-year bills -> {vendor_lower: Bill} (latest wins)."""
    by_vendor = {}
    for bill in parse_inbox(directory):
        if bill.get("vendor"):
            by_vendor[bill["vendor"].lower()] = bill
    return by_vendor


# ---------------------------------------------------------------------------
# Reconciliation.
# ---------------------------------------------------------------------------
def _find_subscription(subscriptions, vendor):
    if not vendor:
        return None
    vendor = vendor.lower()
    for sub in subscriptions or []:
        if str(sub.get("vendor", "")).lower() == vendor:
            return sub
    return None


def _finding(finding_type, bill, amount, expected, evidence, severity):
    return {
        "type": finding_type,
        "vendor": bill.get("vendor"),
        "amount": amount,
        "expected_amount": expected,
        "evidence": evidence,
        "severity": severity,
        "bill_id": bill.get("id", ""),
    }


def _base_amount(bill):
    """Bill total minus any usage overage (the plan-price part)."""
    amount = bill.get("amount")
    if amount is None:
        return None
    overage = bill.get("overage_amount")
    if overage:
        return round(amount - overage, 2)
    return amount


def reconcile(bill, subscriptions=None, last_year=None, bills=None):
    """Findings for one *bill* (dict as returned by ingest.parse_file).

    ``subscriptions`` is the list from ``load_subscriptions`` and
    ``last_year`` the dict from ``load_last_year``. ``bills`` (optional)
    is the full inbox list -- duplicate detection only runs when it is
    given; use :func:`reconcile_all` for the whole inbox.
    """
    findings = []
    if not bill.get("parse_ok") or bill.get("amount") is None:
        return findings
    sub = _find_subscription(subscriptions, bill.get("vendor"))
    if sub is None:
        return findings

    vendor = bill["vendor"]
    amount = bill["amount"]
    base = _base_amount(bill)
    date = bill.get("date") or ""

    # -- price hike vs last year (or ledger last-year price) --------------
    baseline = None
    baseline_src = ""
    last_bill = (last_year or {}).get(vendor.lower()) if last_year else None
    if last_bill and last_bill.get("amount") is not None:
        baseline = last_bill["amount"]
        baseline_src = "last-year bill %s" % last_bill.get("id", "")
    elif sub.get("last_year_price") is not None:
        baseline = float(sub["last_year_price"])
        baseline_src = "ledger last-year price"
    if baseline is not None and baseline > 0 and base is not None:
        if base > baseline * (1 + PRICE_HIKE_THRESHOLD):
            pct = (base - baseline) / baseline * 100
            findings.append(_finding(
                "price_hike", bill, base, baseline,
                "%s %s costs $%.2f, up %.1f%% from $%.2f (%s); "
                "plan price in ledger is $%.2f."
                % (vendor, bill.get("plan") or "", base, pct, baseline,
                   baseline_src, float(sub.get("price", baseline))),
                "high" if pct > HIGH_HIKE_THRESHOLD * 100 else "medium"))

    # -- charge after cancellation ----------------------------------------
    if str(sub.get("status", "")).lower() == "cancelled":
        cancelled = str(sub.get("cancelled_date", ""))
        if cancelled and date and date > cancelled:
            findings.append(_finding(
                "post_cancel", bill, amount, 0.0,
                "%s was cancelled on %s but charged $%.2f on %s "
                "(invoice %s)."
                % (vendor, cancelled, amount, date,
                   bill.get("invoice_no") or "unknown"),
                "high"))

    # -- trial converted to paid ------------------------------------------
    if str(sub.get("status", "")).lower() == "trial":
        trial_end = str(sub.get("trial_end", ""))
        if amount > 0 and (not trial_end or (date and date >= trial_end)):
            findings.append(_finding(
                "trial_to_paid", bill, amount, 0.0,
                "%s free trial ended %s; first paid charge $%.2f on %s "
                "(invoice %s) with no explicit opt-in on file."
                % (vendor, trial_end or "unknown", amount, date,
                   bill.get("invoice_no") or "unknown"),
                "medium"))

    # -- usage overcharge --------------------------------------------------
    used = bill.get("usage_gb")
    allowance = bill.get("allowance_gb")
    if allowance is None and sub.get("allowance_gb") is not None:
        allowance = float(sub["allowance_gb"])
    if used is not None and allowance is not None and used > allowance:
        overage = bill.get("overage_amount")
        if overage is None:
            overage = round(amount - float(sub.get("price", amount)), 2)
        findings.append(_finding(
            "usage_overcharge", bill, float(overage), 0.0,
            "%s usage %.0f GB exceeds the %.0f GB allowance by %.0f GB; "
            "overage charged $%.2f on top of the $%.2f plan price."
            % (vendor, used, allowance, used - allowance, overage,
               float(sub.get("price", 0.0))),
            "high" if overage >= 10 else "medium"))

    # -- duplicate (only with the full list) -------------------------------
    # Same invoice number re-delivered is NOT a duplicate charge -- it is
    # the same bill twice (e.g. a hostile copy of a real invoice).
    if bills:
        for other in bills:
            if other is bill or other.get("id") == bill.get("id"):
                continue
            if (bill.get("invoice_no") and other.get("invoice_no")
                    and bill["invoice_no"] == other["invoice_no"]):
                continue
            if (other.get("vendor", "").lower() == vendor.lower()
                    and other.get("amount") == amount
                    and other.get("date") == date
                    and other.get("date")
                    and other.get("id", "") < bill.get("id", "")):
                findings.append(_finding(
                    "duplicate", bill, amount, amount,
                    "%s charged $%.2f twice on %s (invoices %s and %s)."
                    % (vendor, amount, date,
                       other.get("invoice_no") or "?",
                       bill.get("invoice_no") or "?"),
                    "medium"))
                break
    return findings


def reconcile_all(bills, subscriptions=None, last_year=None):
    """Findings for every bill: {bill_id: [Finding, ...]}.

    Duplicate detection is done here (it needs the whole list); a bill
    that is the first occurrence of a duplicated charge gets no duplicate
    finding, the later one(s) do.
    """
    return {bill.get("id", ""): reconcile(
        bill, subscriptions=subscriptions, last_year=last_year, bills=bills)
        for bill in bills}
