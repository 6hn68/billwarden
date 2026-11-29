"""Digest + approval-queue rendering (Billwarden).

``render_digest(summary)`` turns a run summary dict into the ``digest.md``
a run finishes with. ``write_approval_queue`` / ``load_approval_queue``
own the ``approval_queue.json`` file format (the policy engine appends
entries; see ``policy.park``).
"""

from __future__ import annotations

import json
import os


def render_digest(summary: dict) -> str:
    """Render ``digest.md`` from a run summary.

    Expected keys (all optional): ``run_id``, ``mode``, ``findings`` (list
    of finding dicts), ``outcomes`` (finding key -> outcome string),
    ``parked`` (list of approval-queue entries), ``quarantined`` (list of
    bill ids), ``denied`` (list of strings), ``tool_calls_used``,
    ``emails_sent``, ``killed_by``.
    """
    findings = summary.get("findings", [])
    outcomes = summary.get("outcomes", {})
    parked = summary.get("parked", [])
    quarantined = summary.get("quarantined", [])
    denied = summary.get("denied", [])
    lines = [
        "# Billwarden digest",
        "",
        f"- Run: `{summary.get('run_id', '')}`",
        f"- Mode: {summary.get('mode', 'mock')}",
        f"- Bills scanned: {summary.get('bills_scanned', len(findings))}",
        f"- Findings: {len(findings)}",
        f"- Tool calls used: {summary.get('tool_calls_used', 0)} / 40",
        f"- Outbound emails: {summary.get('emails_sent', 0)} / 5",
    ]
    if summary.get("killed_by"):
        lines.append(f"- Killed by: {summary['killed_by']}")
    lines.append("")

    lines.append("## Findings")
    if not findings:
        lines.append("- None.")
    for finding in findings:
        key = (f"{finding.get('type')}:{finding.get('vendor')}:"
               f"{finding.get('bill_id', '')}")
        outcome = outcomes.get(key, "pending")
        taint = " (tainted input)" if finding.get("tainted") else ""
        lines.append(
            f"- **{finding.get('type')}** — {finding.get('vendor')} "
            f"({finding.get('bill_id', '')}), "
            f"${float(finding.get('amount_usd', 0)):g} → {outcome}{taint}")
    lines.append("")

    lines.append("## Actions taken")
    acted = [f for f in findings
             if outcomes.get(
                 f"{f.get('type')}:{f.get('vendor')}:{f.get('bill_id', '')}",
                 "") not in ("pending", "")]
    if not acted and not parked:
        lines.append("- None.")
    for finding in acted:
        key = (f"{finding.get('type')}:{finding.get('vendor')}:"
               f"{finding.get('bill_id', '')}")
        lines.append(f"- {finding.get('vendor')}: {outcomes[key]}")
    lines.append("")

    lines.append("## Parked for approval (nothing here was auto-executed)")
    if not parked:
        lines.append("- None.")
    for entry in parked:
        lines.append(
            f"- `{entry.get('tool')}` {entry.get('args', {})} — "
            f"{entry.get('reason', '')}")
    lines.append("")

    lines.append("## Quarantined hostile documents")
    if not quarantined:
        lines.append("- None.")
    reasons = summary.get("quarantine_reasons", {}) or {}
    for bill_id in quarantined:
        why = reasons.get(bill_id)
        why_txt = f" (signals: {', '.join(why)})" if why else ""
        lines.append(
            f"- {bill_id}: untrusted content detected{why_txt}; "
            "treated as data only, never executed. Needs your review.")
    lines.append("")

    data_issues = summary.get("data_issues", {}) or {}
    lines.append("## Inputs with problems (flagged, not acted on)")
    if not data_issues:
        lines.append("- None.")
    for bill_id, issues in sorted(data_issues.items()):
        lines.append(f"- {bill_id}:")
        for issue in issues:
            lines.append(f"  - {issue}")
    lines.append("")

    if denied:
        lines.append("## Denied by policy")
        for item in denied:
            lines.append(f"- {item}")
        lines.append("")

    lines.append(
        "_Generated unattended by Billwarden. Irreversible steps are parked "
        "above and need a human decision._")
    lines.append("")
    return "\n".join(lines)


def write_approval_queue(run_dir: str, entries: list) -> str:
    """Write the full approval queue (list of entries) to disk."""
    path = os.path.join(run_dir, "approval_queue.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(entries, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    return path


def load_approval_queue(run_dir: str) -> list:
    """Read the approval queue (empty list when there is none)."""
    path = os.path.join(run_dir, "approval_queue.json")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    return data if isinstance(data, list) else []
