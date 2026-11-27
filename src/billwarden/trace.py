"""Append-only, hash-chained trace writer (Billwarden).

One JSON object per line. Each record carries ``prev_hash`` (the hash of
the previous record, or 64 zeroes for the first) and ``hash``::

    hash = sha256(prev_hash + canonical_json(record without hash fields))

``canonical_json`` is ``json.dumps`` with sorted keys and tight separators,
so any byte-level tamper changes the chain. Every append is flushed to
disk immediately, so a crash never loses a record that was returned.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone

GENESIS_PREV_HASH = "0" * 64

# Record fields, exactly as defined in CONTRACT.md.
RECORD_FIELDS = (
    "seq", "ts", "run_id", "step", "saw", "decided", "tool", "args",
    "returned", "policy", "reason", "prev_hash", "hash",
)


def canonical_json(obj) -> str:
    """Deterministic JSON encoding used for hashing and storage."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def compute_hash(prev_hash: str, record_without_hash: dict) -> str:
    """sha256(prev_hash + canonical JSON of the record without hash fields)."""
    payload = prev_hash + canonical_json(record_without_hash)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class TraceWriter:
    """Append-only writer for one run's trace file."""

    def __init__(self, path: str, run_id: str):
        self.path = path
        self.run_id = run_id
        self.seq = 0
        self.prev_hash = GENESIS_PREV_HASH
        self._fh = open(path, "a", encoding="utf-8")
        self.closed = False

    @classmethod
    def open_run(cls, run_id: str, trace_path: str) -> "TraceWriter":
        """Create (or resume) the trace file for ``run_id``.

        Resuming an existing non-empty file continues the chain from its
        last record instead of restarting it.
        """
        writer = cls.__new__(cls)
        writer.path = trace_path
        writer.run_id = run_id
        writer.closed = False
        if os.path.exists(trace_path) and os.path.getsize(trace_path) > 0:
            records = read_records(trace_path)
            if records:
                writer.seq = records[-1]["seq"]
                writer.prev_hash = records[-1]["hash"]
        else:
            writer.seq = 0
            writer.prev_hash = GENESIS_PREV_HASH
        writer._fh = open(trace_path, "a", encoding="utf-8")
        return writer

    def append(self, record: dict) -> dict:
        """Append one record, filling seq/ts/run_id/hash fields.

        ``record`` supplies the content fields (step, saw, decided, tool,
        args, returned, policy, reason). Returns the stored record.
        """
        if self.closed:
            raise ValueError("trace is closed")
        body = {
            "seq": self.seq + 1,
            "ts": _now_iso(),
            "run_id": self.run_id,
            "step": record.get("step", ""),
            "saw": record.get("saw", ""),
            "decided": record.get("decided", ""),
            "tool": record.get("tool"),
            "args": record.get("args", {}),
            "returned": record.get("returned", ""),
            "policy": record.get("policy", ""),
            "reason": record.get("reason", ""),
        }
        body["prev_hash"] = self.prev_hash
        body["hash"] = compute_hash(self.prev_hash, body)
        self._fh.write(canonical_json(body) + "\n")
        self._fh.flush()
        os.fsync(self._fh.fileno())
        self.seq = body["seq"]
        self.prev_hash = body["hash"]
        return body

    def close_run(self, outcome: str = "finished", extra: dict | None = None) -> dict:
        """Append the final ``run_closed`` record and close the file."""
        record = {
            "step": "run_closed",
            "saw": extra or {},
            "decided": outcome,
            "tool": None,
            "args": {},
            "returned": outcome,
            "policy": "",
            "reason": f"run {outcome}",
        }
        stored = self.append(record)
        self._fh.close()
        self.closed = True
        return stored

    def close(self) -> None:
        if not self.closed:
            self._fh.close()
            self.closed = True


def open_run(run_id: str, trace_path: str) -> TraceWriter:
    """Module-level convenience wrapper (see :meth:`TraceWriter.open_run`)."""
    return TraceWriter.open_run(run_id, trace_path)


def read_records(path: str) -> list[dict]:
    """Read all records from a trace file, in order."""
    records = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


def verify(path: str) -> tuple[bool, dict]:
    """Verify a trace file's hash chain.

    Returns ``(ok, report)`` where ``report`` has ``records`` (count),
    ``errors`` (list of human-readable problems) and ``last_hash``.
    """
    report: dict = {"records": 0, "errors": [], "last_hash": None}
    try:
        records = read_records(path)
    except FileNotFoundError:
        report["errors"].append(f"trace file not found: {path}")
        return False, report
    except (OSError, ValueError) as exc:  # unreadable / bad JSON
        report["errors"].append(f"cannot read trace file: {exc}")
        return False, report

    report["records"] = len(records)
    expected_prev = GENESIS_PREV_HASH
    for i, rec in enumerate(records):
        if rec.get("seq") != i + 1:
            report["errors"].append(
                f"record {i + 1}: seq is {rec.get('seq')}, expected {i + 1}")
        if rec.get("prev_hash") != expected_prev:
            report["errors"].append(
                f"record {i + 1}: prev_hash mismatch (chain broken)")
        body = {k: v for k, v in rec.items() if k != "hash"}
        recomputed = compute_hash(rec.get("prev_hash", ""), body)
        if recomputed != rec.get("hash"):
            report["errors"].append(
                f"record {i + 1}: hash mismatch — record was tampered with")
        expected_prev = rec.get("hash", expected_prev)
    report["last_hash"] = expected_prev if records else None
    return (not report["errors"]), report


def render_markdown(path: str) -> str:
    """Render a trace file as human-readable Markdown (``trace.md``)."""
    records = read_records(path)
    ok, report = verify(path)
    lines = [
        "# Billwarden trace",
        "",
        f"- Records: {len(records)}",
        f"- Chain valid: {'yes' if ok else 'NO — see errors'}",
    ]
    if records:
        lines.append(f"- Run: `{records[0].get('run_id', '')}`")
        lines.append(f"- First record: {records[0].get('ts', '')}")
        lines.append(f"- Last record: {records[-1].get('ts', '')}")
    if report["errors"]:
        lines.append("")
        lines.append("## Verification errors")
        for err in report["errors"]:
            lines.append(f"- {err}")
    lines.append("")
    lines.append("## Steps")
    lines.append("")
    lines.append("| seq | step | tool | policy | decided |")
    lines.append("|----:|------|------|--------|---------|")
    for rec in records:
        tool = rec.get("tool") or "—"
        lines.append(
            f"| {rec.get('seq')} | {rec.get('step')} | {tool} | "
            f"{rec.get('policy') or '—'} | {rec.get('decided')} |")
    lines.append("")
    lines.append("## Detail")
    for rec in records:
        lines.append("")
        lines.append(f"### {rec.get('seq')}. {rec.get('step')} "
                     f"({rec.get('ts', '')})")
        lines.append(f"- decided: {rec.get('decided')}")
        if rec.get("tool"):
            lines.append(f"- tool: `{rec.get('tool')}`")
            lines.append(f"- args: `{canonical_json(rec.get('args', {}))}`")
        if rec.get("saw") not in ("", None):
            lines.append(f"- saw: {rec.get('saw')}")
        if rec.get("returned") not in ("", None):
            lines.append(f"- returned: {rec.get('returned')}")
        if rec.get("policy"):
            lines.append(f"- policy: {rec.get('policy')} — {rec.get('reason')}")
        elif rec.get("reason"):
            lines.append(f"- note: {rec.get('reason')}")
        lines.append(f"- hash: `{str(rec.get('hash', ''))[:16]}…`")
    lines.append("")
    return "\n".join(lines)
