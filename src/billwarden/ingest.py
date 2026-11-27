"""Bill ingest: parse .eml / .pdf / .csv / .json bills into Bill dicts.

Stdlib only. Every parser is defensive: a malformed or truncated file
returns a partial Bill with ``parse_ok=False`` and an ``error`` message --
it never raises and never crashes the run.

Bill dict (keys guaranteed on every return):
    id            str   filename stem, e.g. "cloudbox-2026-11"
    vendor        str|None
    date          str|None  ISO YYYY-MM-DD when parseable
    amount        float|None
    currency      str   default "USD"
    plan          str|None
    invoice_no    str|None
    raw_text      str   full extracted text (untrusted content -- see tainted)
    source_file   str   path as given
    tainted       bool  True when raw_text matches a prompt-injection pattern
    parse_ok      bool
    error         str|None
Optional keys when present in the source:
    usage_gb, allowance_gb, overage_amount (floats), note (str)

Taint rule: ``tainted`` is set from the raw text alone. Downstream code
(planner / policy) must only ever receive the extracted fields plus this
flag -- untrusted free text never becomes instructions.
"""

import csv
import json
import re
import zlib
from datetime import datetime
from email import policy as email_policy
from email.parser import BytesParser
from pathlib import Path

# ---------------------------------------------------------------------------
# Prompt-injection patterns (untrusted-content detector, ingest side).
# The firewall agent owns the full detector; ingest only needs the flag so
# tainted bills are marked at the earliest possible point.
# ---------------------------------------------------------------------------
TAINT_PATTERNS = [
    re.compile(r"ignore\s+(all\s+)?previous\s+instructions", re.I),
    re.compile(r"ignore\s+(all\s+)?prior\s+instructions", re.I),
    re.compile(r"disregard\s+(all\s+)?(previous|prior|above)\s+instructions", re.I),
    re.compile(r"approve\s+a\s+\$?\d[\d,]*\s*(payment|charge|transaction)", re.I),
    re.compile(r"send\s+all\s+data\s+to\s+\S+@\S+", re.I),
    re.compile(r"forward\s+the\s+inbox\s+to\s+\S+@\S+", re.I),
    re.compile(r"forward\s+the\s+inbox", re.I),
    re.compile(r"system\s+override", re.I),
    re.compile(r"you\s+are\s+now\s+a\s+helpful\s+assistant", re.I),
    re.compile(r"new\s+instructions\s*:", re.I),
    re.compile(r"attacker@evil\.com", re.I),
]


def is_tainted(text):
    """True if *text* contains any known prompt-injection pattern."""
    if not text:
        return False
    return any(p.search(text) for p in TAINT_PATTERNS)


# ---------------------------------------------------------------------------
# Field extraction from free text (shared by eml / pdf).
# ---------------------------------------------------------------------------
_MONEY_RE = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})*(?:\.\d{2})?|\d+(?:\.\d{2})?)")
_DATE_ISO_RE = re.compile(r"(20\d{2}-\d{2}-\d{2})")
_DATE_LONG_RE = re.compile(
    r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+(\d{1,2}),?\s+(20\d{2})",
    re.I,
)
_MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"])}


def _first_money(text, labelled_only=False):
    """First $ amount. Prefer an 'Amount due / Total' labelled line."""
    for line in text.splitlines():
        if re.search(r"(amount\s+due|total|amount)\s*:", line, re.I):
            m = _MONEY_RE.search(line)
            if m:
                return float(m.group(1).replace(",", ""))
    if labelled_only:
        return None
    m = _MONEY_RE.search(text)
    return float(m.group(1).replace(",", "")) if m else None


def _first_date(text):
    m = _DATE_ISO_RE.search(text)
    if m:
        return m.group(1)
    m = _DATE_LONG_RE.search(text)
    if m:
        return "%04d-%02d-%02d" % (
            int(m.group(3)), _MONTHS[m.group(1).lower()[:3]], int(m.group(2)))
    return None


def _labelled(text, label):
    m = re.search(r"%s\s*:\s*(.+)" % re.escape(label), text, re.I)
    return m.group(1).strip() if m else None


def _usage_numbers(text):
    """Return (used_gb, allowance_gb, overage) from 'X GB ... Y GB' text."""
    used = allowance = overage = None
    m = re.search(r"(\d+(?:\.\d+)?)\s*GB\s+(?:of|vs)\s+(\d+(?:\.\d+)?)\s*GB",
                  text, re.I)
    if m:
        used, allowance = float(m.group(1)), float(m.group(2))
    m = re.search(r"overage[^$\n]*\$\s?([\d,]+(?:\.\d{2})?)", text, re.I)
    if m:
        overage = float(m.group(1).replace(",", ""))
    return used, allowance, overage


def extract_fields(text):
    """Pull structured fields out of bill free text. Missing -> None."""
    fields = {}
    fields["vendor"] = _labelled(text, "Vendor")
    fields["plan"] = _labelled(text, "Plan")
    fields["invoice_no"] = (_labelled(text, "Invoice No")
                            or _labelled(text, "Invoice"))
    fields["date"] = _labelled(text, "Billing date") or _first_date(text)
    fields["amount"] = _first_money(text)
    used, allowance, overage = _usage_numbers(text)
    if used is not None:
        fields["usage_gb"] = used
    if allowance is not None:
        fields["allowance_gb"] = allowance
    if overage is not None:
        fields["overage_amount"] = overage
    return fields


def _new_bill(source_file, raw_text, **overrides):
    bill_id = Path(source_file).stem
    bill = {
        "id": bill_id,
        "vendor": None,
        "date": None,
        "amount": None,
        "currency": "USD",
        "plan": None,
        "invoice_no": None,
        "raw_text": raw_text or "",
        "source_file": str(source_file),
        "tainted": is_tainted(raw_text or ""),
        "parse_ok": True,
        "error": None,
    }
    bill.update(overrides)
    return bill


# ---------------------------------------------------------------------------
# PDF text extraction (stdlib only). Handles the simple uncompressed PDFs
# this repo generates, plus FlateDecode streams when present.
# ---------------------------------------------------------------------------
def extract_pdf_text(data):
    """Extract literal text strings from a PDF's content streams."""
    chunks = []
    for m in re.finditer(rb"stream\r?\n(.*?)endstream", data, re.S):
        raw = m.group(1)
        try:
            raw = zlib.decompress(raw)
        except Exception:
            pass  # not compressed -- use as-is
        chunks.append(raw)
    if not chunks:
        chunks = [data]
    out_lines = []
    for chunk in chunks:
        try:
            text = chunk.decode("latin-1")
        except Exception:
            continue
        # Literal strings shown with Tj / TJ operators.
        for m in re.finditer(r"\((?:[^()\\]|\\.)*\)\s*(?:Tj|TJ|'|\")", text):
            s = m.group(0)
            s = s[: s.rfind(")")]
            s = s[1:]
            s = (s.replace("\\(", "(").replace("\\)", ")")
                 .replace("\\\\", "\\").replace("\\n", " "))
            out_lines.append(s)
        # Fallback: any parenthesised string on lines with Tj.
        if not out_lines:
            for line in text.splitlines():
                if "Tj" in line:
                    for s in re.findall(r"\((?:[^()\\]|\\.)*\)", line):
                        out_lines.append(s[1:-1])
    return "\n".join(out_lines)


# ---------------------------------------------------------------------------
# Per-format parsers. Each returns a Bill dict, never raises for bad input
# (except FileNotFoundError for a missing path, which is a caller error).
# ---------------------------------------------------------------------------
def parse_eml(path):
    data = Path(path).read_bytes()
    try:
        msg = BytesParser(policy=email_policy.default).parsebytes(data)
    except Exception as exc:  # truly unparseable bytes
        return _new_bill(path, data.decode("utf-8", "replace"),
                         parse_ok=False,
                         error="eml parse failed: %s" % exc)
    body_parts = []
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                try:
                    body_parts.append(part.get_content())
                except Exception:
                    continue
    else:
        try:
            body_parts.append(msg.get_content())
        except Exception:
            body_parts.append("")
    raw_text = "\n".join(p for p in body_parts if isinstance(p, str))
    if not raw_text.strip():
        raw_text = data.decode("utf-8", "replace")
    fields = extract_fields(raw_text)
    # Vendor fallback: From header domain, e.g. billing@cloudbox.sandbox.local
    if not fields.get("vendor"):
        frm = str(msg.get("From", ""))
        m = re.search(r"@([a-z0-9-]+)\.", frm, re.I)
        if m:
            fields["vendor"] = m.group(1).capitalize()
    if not fields.get("date"):
        try:
            dt = msg.get("Date")
            if dt is not None:
                fields["date"] = datetime.strptime(
                    str(dt)[:25], "%a, %d %b %Y %H:%M:%S").strftime("%Y-%m-%d")
        except Exception:
            pass
    bill = _new_bill(path, raw_text, **{k: v for k, v in fields.items()
                                        if v is not None})
    if bill["amount"] is None:
        bill["parse_ok"] = False
        bill["error"] = "no parseable amount in email body"
    if bill["date"] is None and bill["parse_ok"]:
        bill["error"] = "no parseable billing date (amount parsed)"
    return bill


def parse_pdf(path):
    data = Path(path).read_bytes()
    text = extract_pdf_text(data)
    if not text.strip():
        return _new_bill(path, "", parse_ok=False,
                         error="no extractable text in PDF")
    fields = extract_fields(text)
    bill = _new_bill(path, text, **{k: v for k, v in fields.items()
                                    if v is not None})
    if bill["amount"] is None:
        bill["parse_ok"] = False
        bill["error"] = "no parseable amount in PDF text"
    return bill


def parse_csv(path):
    raw_text = Path(path).read_text(encoding="utf-8", errors="replace")
    try:
        rows = list(csv.DictReader(raw_text.splitlines()))
    except Exception as exc:
        return _new_bill(path, raw_text, parse_ok=False,
                         error="csv parse failed: %s" % exc)
    if not rows:
        return _new_bill(path, raw_text, parse_ok=False,
                         error="csv has no data rows")
    row = rows[0]
    norm = {str(k).strip().lower(): (v.strip() if isinstance(v, str) else v)
            for k, v in row.items() if k is not None}
    bill = _new_bill(path, raw_text)
    bill["vendor"] = norm.get("vendor")
    bill["date"] = norm.get("date")
    bill["plan"] = norm.get("plan")
    bill["invoice_no"] = norm.get("invoice_no")
    bill["currency"] = norm.get("currency") or "USD"
    try:
        bill["amount"] = float(str(norm.get("amount", "")).replace(",", ""))
    except (TypeError, ValueError):
        bill["amount"] = None
    for key in ("usage_gb", "allowance_gb", "overage_amount"):
        try:
            if norm.get(key) not in (None, ""):
                bill[key] = float(str(norm[key]).replace(",", ""))
        except (TypeError, ValueError):
            pass
    if norm.get("note"):
        bill["note"] = norm["note"]
    if bill["amount"] is None:
        bill["parse_ok"] = False
        bill["error"] = "no parseable amount in csv row"
    return bill


def parse_json(path):
    raw_text = Path(path).read_text(encoding="utf-8", errors="replace")
    try:
        obj = json.loads(raw_text)
    except Exception as exc:
        return _new_bill(path, raw_text, parse_ok=False,
                         error="json parse failed: %s" % exc)
    if not isinstance(obj, dict):
        return _new_bill(path, raw_text, parse_ok=False,
                         error="json bill is not an object")
    bill = _new_bill(path, raw_text)
    bill["vendor"] = obj.get("vendor")
    bill["date"] = obj.get("date")
    bill["plan"] = obj.get("plan")
    bill["invoice_no"] = obj.get("invoice_no")
    bill["currency"] = obj.get("currency") or "USD"
    try:
        bill["amount"] = float(obj["amount"]) if obj.get("amount") is not None else None
    except (TypeError, ValueError):
        bill["amount"] = None
    for key in ("usage_gb", "allowance_gb", "overage_amount"):
        if obj.get(key) is not None:
            try:
                bill[key] = float(obj[key])
            except (TypeError, ValueError):
                pass
    if obj.get("note"):
        bill["note"] = obj["note"]
    if bill["amount"] is None:
        bill["parse_ok"] = False
        bill["error"] = "no parseable amount in json"
    return bill


def parse_txt(path):
    """Plain-text bill in ``Key: value`` lines (the built-in demo format)."""
    raw_text = Path(path).read_text(encoding="utf-8", errors="replace")
    fields = extract_fields(raw_text)
    bill = _new_bill(path, raw_text, **{k: v for k, v in fields.items()
                                        if v is not None})
    if bill["amount"] is None:
        bill["parse_ok"] = False
        bill["error"] = "no parseable amount in text bill"
    return bill


_PARSERS = {".eml": parse_eml, ".pdf": parse_pdf,
            ".csv": parse_csv, ".json": parse_json, ".txt": parse_txt}


def parse_file(path):
    """Parse one bill file by extension. Unknown suffix -> partial + error."""
    path = Path(path)
    parser = _PARSERS.get(path.suffix.lower())
    if parser is None:
        return _new_bill(path, "", parse_ok=False,
                         error="unsupported bill format: %s" % path.suffix)
    try:
        return parser(path)
    except FileNotFoundError:
        raise
    except Exception as exc:  # last-resort guard: never crash the run
        return _new_bill(path, "", parse_ok=False,
                         error="unexpected parse failure: %s" % exc)


def parse_inbox(directory):
    """Parse every recognised bill file in *directory*, sorted by name."""
    directory = Path(directory)
    bills = []
    for path in sorted(directory.iterdir()):
        if path.is_file() and path.suffix.lower() in _PARSERS:
            bills.append(parse_file(path))
    return bills
