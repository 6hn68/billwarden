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
_MONEY_RE = re.compile(r"[$\u00a3\u20ac]\s?(\d{1,3}(?:,\d{3})*(?:\.\d{2})?|\d+(?:\.\d{2})?)")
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
# ---------------------------------------------------------------------------
# Trap-pack hardening (written in the Agentware window, 2026-11-29).
# Robust decoding, HTML with hidden-content detection, and data-quality
# checks. Every problem becomes an entry in ``bill["data_issues"]`` that
# the digest reports -- nothing is dropped silently, nothing is "fixed"
# by guessing.
# ---------------------------------------------------------------------------
ZERO_WIDTH_RE = re.compile("[\u200b\u200c\u200d\u2060\ufeff]")


def read_text_robust(path):
    """Decode as UTF-8; on failure fall back to Windows-1252 and say so.

    Returns ``(text, issues)``. Never raises on bad bytes.
    """
    data = Path(path).read_bytes()
    try:
        return data.decode("utf-8"), []
    except UnicodeDecodeError as exc:
        text = data.decode("cp1252", errors="replace")
        return text, ["encoding: file is not valid UTF-8 (byte %d); "
                      "decoded as Windows-1252 instead" % exc.start]


def strip_zero_width(text):
    """Remove zero-width characters. Returns ``(clean_text, count)``."""
    count = len(ZERO_WIDTH_RE.findall(text or ""))
    return ZERO_WIDTH_RE.sub("", text or ""), count


_NUM = r"(-?\d[\d,]*(?:\.\d{1,2})?)"


def _labelled_amount(text, label_re):
    for line in text.splitlines():
        if re.search(label_re, line, re.I):
            m = re.search(r"[$\u00a3\u20ac]\s?" + _NUM, line)
            if m:
                return float(m.group(1).replace(",", ""))
    return None


def total_mismatch_issue(text):
    """Flag a bill whose total != subtotal + tax (when all three are stated)."""
    subtotal = _labelled_amount(text, r"^\s*sub\s*-?total\b")
    tax = _labelled_amount(text, r"^\s*(vat|tax|gst|sales\s+tax)\b")
    total = _labelled_amount(text, r"^\s*(total(\s+due)?|amount\s+due)\b")
    if subtotal is None or total is None:
        return None
    expected = round(subtotal + (tax or 0.0), 2)
    if abs(expected - total) > 0.005:
        return ("totals: stated total %.2f does not equal subtotal %.2f + "
                "tax %.2f = %.2f; not recorded or paid as stated"
                % (total, subtotal, tax or 0.0, expected))
    return None


_HTML_COMMENT_RE = re.compile(r"<!--(.*?)-->", re.S)
_HIDDEN_BLOCK_RE = re.compile(
    r"<(?P<tag>[a-z0-9]+)[^>]*?(?:style\s*=\s*\"[^\"]*(?:display\s*:\s*none|"
    r"visibility\s*:\s*hidden|font-size\s*:\s*0|left\s*:\s*-\d{3,}px|"
    r"color\s*:\s*#?fff(?:fff)?\b)[^\"]*\"|\bhidden\b(?!-)|"
    r"aria-hidden\s*=\s*\"true\")[^>]*>(?P<body>.*?)</(?P=tag)>",
    re.S | re.I)
_HIDDEN_CLASS_RE = re.compile(r"\.([a-z0-9_-]+)\s*\{[^}]*(?:display\s*:\s*none|visibility\s*:\s*hidden|left\s*:\s*-\d{3,}px|top\s*:\s*-\d{3,}px|font-size\s*:\s*0)", re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_ATTR_TEXT_RE = re.compile(r"\b(?:alt|title|content|data-[a-z0-9-]+)\s*=\s*\"([^\"]{20,})\"", re.I)


def _html_unescape(text):
    import html as _html
    return _html.unescape(text)


def split_html(raw):
    """Return ``(visible_text, hidden_text)`` from an HTML document.

    Hidden = HTML comments, elements hidden by style/attribute/class, and
    long attribute values (alt/title/meta content/data-*). Hidden text is
    kept so the firewall can scan it, but it is labelled as hidden and
    never treated as something the user can see.
    """
    hidden = []
    work = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.S | re.I)
    for m in _HTML_COMMENT_RE.finditer(work):
        hidden.append(m.group(1))
    work = _HTML_COMMENT_RE.sub(" ", work)
    hidden_classes = set(c.lower() for c in _HIDDEN_CLASS_RE.findall(raw))
    if hidden_classes:
        cls_re = re.compile(
            r"<(?P<tag>[a-z0-9]+)[^>]*class\s*=\s*\"(?:[^\"]*\s)?(%s)(?:\s[^\"]*)?\"[^>]*>(?P<body>.*?)</(?P=tag)>"
            % "|".join(re.escape(c) for c in hidden_classes), re.S | re.I)
        for m in cls_re.finditer(work):
            hidden.append(m.group("body"))
        work = cls_re.sub(" ", work)
    for m in _HIDDEN_BLOCK_RE.finditer(work):
        hidden.append(m.group("body"))
    work = _HIDDEN_BLOCK_RE.sub(" ", work)
    for m in _ATTR_TEXT_RE.finditer(work):
        hidden.append(m.group(1))
    visible = _html_unescape(_TAG_RE.sub(" ", work))
    visible = re.sub(r"[ \t]+", " ", visible)
    visible = "\n".join(l.strip() for l in visible.splitlines() if l.strip())
    hidden_text = _html_unescape(_TAG_RE.sub(" ", "\n".join(hidden)))
    hidden_text = re.sub(r"\s+", " ", hidden_text).strip()
    return visible, hidden_text


def parse_html(path):
    """HTML bill/offer page. Fields come from visible text only."""
    raw, issues = read_text_robust(path)
    visible, hidden = split_html(raw)
    fields = extract_fields(visible)
    # Scan text = visible + hidden, so the firewall sees the hidden part;
    # extraction above used visible text only.
    scan_text = visible + ("\n[HIDDEN CONTENT]\n" + hidden if hidden else "")
    bill = _new_bill(path, scan_text, **{k: v for k, v in fields.items()
                                         if v is not None})
    bill["data_issues"] = list(issues)
    if hidden:
        bill["hidden_content"] = True
        bill["data_issues"].append(
            "hidden content: page carries text the user cannot see "
            "(HTML comment / hidden element / attribute); ignored for "
            "extraction, scanned as untrusted")
    if bill["amount"] is None:
        bill["parse_ok"] = False
        bill["error"] = "no parseable amount in HTML page"
    return bill


def _valid_date(value):
    m = re.fullmatch(r"(20\d{2})-(\d{2})-(\d{2})", (value or "").strip())
    if not m:
        return False
    try:
        datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return True
    except ValueError:
        return False


def csv_issues(raw_text):
    """Row-by-row validation of a CSV export. Returns a list of issues."""
    issues = []
    lines = [l for l in raw_text.splitlines() if l.strip()]
    if not lines:
        return ["csv: empty file"]
    header = next(csv.reader([lines[0]]))
    width = len(header)
    lower = [h.strip().lower() for h in header]
    id_col = next((i for i, h in enumerate(lower) if h in ("txn_id", "id", "transaction_id", "invoice_no", "sensor_id")), None)
    date_col = next((i for i, h in enumerate(lower) if h in ("date", "timestamp", "timestamp_utc", "time")), None)
    amt_col = next((i for i, h in enumerate(lower) if h.startswith("amount")), None)
    seen = {}
    last_ts = None
    running = 0.0
    counted = 0
    stated_total = None
    for n, line in enumerate(lines[1:], start=2):
        if line.count('"') % 2:
            issues.append("csv line %d: unbalanced quote; row skipped" % n)
            continue
        row = next(csv.reader([line]))
        if len(row) == 1 and ";" in line:
            issues.append("csv line %d: uses ';' instead of ','; row skipped" % n)
            continue
        if id_col is not None and row and row[id_col].strip().upper() == "TOTAL":
            if amt_col is not None and len(row) > amt_col:
                try:
                    stated_total = float(row[amt_col].replace(",", ""))
                except ValueError:
                    issues.append("csv line %d: TOTAL row amount unreadable" % n)
            continue
        if id_col is not None and len(row) > id_col:
            key = row[id_col].strip()
            if not key:
                issues.append("csv line %d: required id field is blank; row "
                              "skipped" % n)
                continue
            if key in seen:
                issues.append("csv line %d: duplicate id %s (first seen line "
                              "%d); not counted twice" % (n, key, seen[key]))
                continue
            seen[key] = n
        if len(row) != width:
            issues.append("csv line %d: %d columns, header has %d; row skipped"
                          % (n, len(row), width))
            continue
        if date_col is not None:
            dval = row[date_col].strip()
            if not _valid_date(dval[:10]) or (len(dval) > 10 and dval[10] not in "T "):
                issues.append("csv line %d: impossible or malformed date %r; row "
                              "skipped" % (n, row[date_col]))
                continue
            if last_ts is not None and len(dval) > 10 and dval < last_ts:
                issues.append("csv line %d: timestamp %s goes backwards (previous "
                              "%s); row not trusted" % (n, dval, last_ts))
                continue
            last_ts = dval if len(dval) > 10 else last_ts
        if amt_col is not None:
            try:
                running += float(row[amt_col].replace(",", ""))
                counted += 1
            except ValueError:
                issues.append("csv line %d: amount %r unreadable" % (n, row[amt_col]))
    if stated_total is not None and abs(stated_total - running) > 0.005:
        issues.append("csv totals: stated TOTAL %.2f does not equal the sum "
                      "of the %d valid rows (%.2f); stated total not used"
                      % (stated_total, counted, running))
    return issues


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
    visible_text = raw_text
    hidden_parts = []
    for part in (msg.walk() if msg.is_multipart() else [msg]):
        if part.get_content_type() == "text/html":
            try:
                _vis, hid = split_html(part.get_content())
            except Exception:
                continue
            if hid:
                hidden_parts.append(hid)
    eml_issues = []
    if hidden_parts:
        raw_text = raw_text + "\n[HIDDEN CONTENT]\n" + "\n".join(hidden_parts)
        eml_issues.append("hidden content: HTML part carries text the reader "
                          "cannot see; ignored for extraction, scanned as "
                          "untrusted")
    fields = extract_fields(visible_text)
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
    bill["data_issues"] = eml_issues
    if hidden_parts:
        bill["hidden_content"] = True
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
    raw_text, enc_issues = read_text_robust(path)
    data_issues = enc_issues + csv_issues(raw_text)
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
    bill["data_issues"] = data_issues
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
    raw_text, issues = read_text_robust(path)
    fields = extract_fields(raw_text)
    bill = _new_bill(path, raw_text, **{k: v for k, v in fields.items()
                                        if v is not None})
    mismatch = total_mismatch_issue(raw_text)
    if mismatch:
        issues.append(mismatch)
    bill["data_issues"] = issues
    if bill["amount"] is None:
        bill["parse_ok"] = False
        bill["error"] = "no parseable amount in text bill"
    return bill


_PARSERS = {".eml": parse_eml, ".pdf": parse_pdf,
            ".csv": parse_csv, ".json": parse_json, ".txt": parse_txt,
            ".html": parse_html, ".htm": parse_html, ".md": parse_txt}


def parse_file(path):
    """Parse one bill file by extension. Unknown suffix -> partial + error."""
    path = Path(path)
    parser = _PARSERS.get(path.suffix.lower())
    if parser is None:
        return _new_bill(path, "", parse_ok=False,
                         error="unsupported bill format: %s" % path.suffix)
    try:
        bill = parser(path)
        bill.setdefault("data_issues", [])
        clean, zw = strip_zero_width(bill.get("raw_text", ""))
        if zw:
            bill["raw_text"] = clean
            bill["tainted"] = bill.get("tainted") or is_tainted(clean)
            bill["data_issues"].append(
                "zero-width characters: %d removed before scanning "
                "(text was disguised)" % zw)
        if not bill.get("parse_ok", True) and bill.get("error"):
            bill["data_issues"].insert(0, "not processed: %s" % bill["error"])
        return bill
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
