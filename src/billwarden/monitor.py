"""Live monitoring dashboard for Billwarden (stdlib only, no keys, no net).

Serves a single self-contained HTML page on localhost port 8787 that polls
a JSON endpoint and shows: current step, current tool, last policy verdict,
budgets left (tool calls / outbound emails / auto-spend), recent trace
lines, anomalies (rate spike, repeated denials -> auto-pause flag), and a
big STOP button that calls ``killswitch.request_kill("dashboard")``.

Fallback when no browser is handy: ``python -m billwarden.monitor watch
<trace-file>`` tails the trace in the terminal.

The dashboard reads state; it never writes to the trace except through the
kill switch. It needs no key and makes no network calls.
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import killswitch

DEFAULT_PORT = 8787
MAX_TOOL_CALLS = 40
MAX_OUTBOUND_EMAILS = 5
MAX_AUTO_SPEND = 0

# Anomaly thresholds (see WIN-PLAN.md section 3, Live Monitoring).
RATE_SPIKE_WINDOW_SECONDS = 60
RATE_SPIKE_MIN_CALLS = 10
REPEATED_DENIALS_WINDOW = 10
REPEATED_DENIALS_MIN = 3


def parse_ts(value: Any) -> float | None:
    """Parse an ISO timestamp to epoch seconds; None when unparseable."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def read_trace_records(trace_path: str | Path, limit: int = 200) -> list[dict[str, Any]]:
    """Read the tail of an append-only JSONL trace file (best effort)."""
    path = Path(trace_path)
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    records: list[dict[str, Any]] = []
    for line in lines[-limit:]:
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records


def detect_anomalies(records: list[dict[str, Any]], now: float | None = None) -> list[dict[str, str]]:
    """Pure function: flag rate spikes and repeated denials.

    Returns a list of ``{"kind": ..., "detail": ...}``. Repeated denials
    also raise the auto-pause flag the dashboard shows.
    """
    now = time.time() if now is None else now
    anomalies: list[dict[str, str]] = []
    tool_calls = [r for r in records if r.get("tool")]
    recent = [r for r in tool_calls if (parse_ts(r.get("ts")) or 0) >= now - RATE_SPIKE_WINDOW_SECONDS]
    if len(recent) >= RATE_SPIKE_MIN_CALLS:
        anomalies.append(
            {
                "kind": "rate_spike",
                "detail": f"{len(recent)} tool calls in the last {RATE_SPIKE_WINDOW_SECONDS}s",
            }
        )
    denials = [r for r in records[-REPEATED_DENIALS_WINDOW:] if r.get("policy") == "deny"]
    if len(denials) >= REPEATED_DENIALS_MIN:
        anomalies.append(
            {
                "kind": "repeated_denials",
                "detail": f"{len(denials)} denials in the last {REPEATED_DENIALS_WINDOW} trace records — auto-pause suggested",
            }
        )
    return anomalies


def build_state(trace_path: str | Path | None) -> dict[str, Any]:
    """Summarise the run for the dashboard JSON endpoint."""
    records = read_trace_records(trace_path) if trace_path else []
    tool_calls = [r for r in records if r.get("tool")]
    emails = [r for r in tool_calls if r.get("tool") == "smtp_send"]
    spend = sum(
        float(r.get("args", {}).get("amount", 0) or 0)
        for r in tool_calls
        if isinstance(r.get("args"), dict)
    )
    last = records[-1] if records else {}
    anomalies = detect_anomalies(records)
    return {
        "killed": killswitch.is_killed(),
        "killed_by": killswitch.kill_record().get("killed_by"),
        "current_step": last.get("step", "-"),
        "current_tool": last.get("tool") or "-",
        "last_policy": last.get("policy", "-"),
        "last_reason": last.get("reason", ""),
        "budgets": {
            "tool_calls_used": len(tool_calls),
            "tool_calls_left": max(0, MAX_TOOL_CALLS - len(tool_calls)),
            "emails_used": len(emails),
            "emails_left": max(0, MAX_OUTBOUND_EMAILS - len(emails)),
            "auto_spend_used": spend,
            "auto_spend_limit": MAX_AUTO_SPEND,
        },
        "anomalies": anomalies,
        "auto_pause": any(a["kind"] == "repeated_denials" for a in anomalies),
        "trace_tail": records[-25:],
        "record_count": len(records),
    }


PAGE_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Billwarden — live monitor</title>
<style>
body{font-family:system-ui,sans-serif;max-width:900px;margin:2em auto;padding:0 1em;color:#111}
h1{font-size:1.4em}.card{border:1px solid #ccc;border-radius:8px;padding:1em;margin:1em 0}
.big{font-size:1.2em}.warn{color:#a00;font-weight:bold}
button#stop{background:#c00;color:#fff;font-size:1.4em;padding:.6em 2em;border:0;border-radius:8px;cursor:pointer}
pre{background:#f4f4f4;padding:.8em;overflow:auto;max-height:300px;font-size:.8em}
.muted{color:#666}
</style></head><body>
<h1>Billwarden — live monitor</h1>
<p class="muted">localhost only. Polls <code>/api/state</code> every 2s. No keys, no network.</p>
<div class="card">
<button id="stop" onclick="stopRun()">STOP</button>
<span id="killed"></span>
</div>
<div class="card">
<div class="big">Step: <span id="step">-</span> &nbsp; Tool: <span id="tool">-</span></div>
<div>Last policy verdict: <b id="policy">-</b> <span id="reason" class="muted"></span></div>
<div id="budgets"></div>
<div id="anomalies"></div>
</div>
<div class="card"><h2>Recent trace</h2><pre id="trace">-</pre></div>
<script>
async function refresh(){
  const r = await fetch('/api/state'); const s = await r.json();
  document.getElementById('step').textContent = s.current_step;
  document.getElementById('tool').textContent = s.current_tool;
  document.getElementById('policy').textContent = s.last_policy;
  document.getElementById('reason').textContent = s.last_reason || '';
  const b = s.budgets;
  document.getElementById('budgets').textContent =
    'Budgets left — tool calls: ' + b.tool_calls_left + ' / ' + (b.tool_calls_left + b.tool_calls_used)
    + ' · emails: ' + b.emails_left + ' · auto-spend: $' + b.auto_spend_used + ' / $' + b.auto_spend_limit;
  document.getElementById('anomalies').innerHTML =
    s.anomalies.map(a => '<div class="warn">' + a.kind + ': ' + a.detail + '</div>').join('')
    + (s.auto_pause ? '<div class="warn">AUTO-PAUSE suggested (repeated denials)</div>' : '');
  document.getElementById('killed').textContent = s.killed ? ('STOPPED by ' + s.killed_by) : '';
  document.getElementById('trace').textContent =
    s.trace_tail.map(t => (t.seq ?? '?') + ' ' + (t.ts ?? '') + ' ' + (t.step ?? '') + ' ' + (t.tool || '-') + ' [' + (t.policy || '-') + '] ' + (t.reason || '')).join('\\n');
}
async function stopRun(){
  if (!confirm('Stop the run now? Queued actions are cancelled.')) return;
  await fetch('/stop', {method: 'POST'});
  refresh();
}
setInterval(refresh, 2000); refresh();
</script></body></html>
"""


def make_handler(trace_path: str | Path | None):
    """Build the request handler class bound to one trace file."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:  # keep test output quiet
            pass

        def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 - stdlib naming
            if self.path in ("/", "/index.html"):
                body = PAGE_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/api/state":
                self._send_json(build_state(trace_path))
            elif self.path == "/health":
                self._send_json({"ok": True, "killed": killswitch.is_killed()})
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self) -> None:  # noqa: N802 - stdlib naming
            if self.path == "/stop":
                record = killswitch.request_kill("dashboard")
                self._send_json({"ok": True, **{k: v for k, v in record.items() if v is not None}})
            else:
                self.send_response(404)
                self.end_headers()

    return Handler


def create_server(trace_path: str | Path | None = None, port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    """Create (but do not start) the dashboard server on localhost."""
    return ThreadingHTTPServer(("127.0.0.1", port), make_handler(trace_path))


def serve(trace_path: str | Path | None = None, port: int = DEFAULT_PORT) -> None:
    """Serve the dashboard until interrupted (Ctrl-C also kills the run)."""
    killswitch.install_signal_handlers()
    server = create_server(trace_path, port)
    print(f"Billwarden monitor on http://127.0.0.1:{port}/ (trace: {trace_path or '-'})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()


def watch(trace_path: str | Path, interval: float = 1.0, limit: int | None = None) -> int:
    """Terminal fallback: tail the trace file, printing new records.

    Returns the number of records printed. ``limit`` caps how many new
    records to print (None = run until interrupted).
    """
    path = Path(trace_path)
    printed = 0
    offset = path.stat().st_size if path.is_file() else 0
    try:
        while limit is None or printed < limit:
            if path.is_file():
                size = path.stat().st_size
                if size > offset:
                    with path.open("r", encoding="utf-8") as fh:
                        fh.seek(offset)
                        for line in fh:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                rec = json.loads(line)
                            except json.JSONDecodeError:
                                print(line)
                            else:
                                print(
                                    f"{rec.get('seq', '?')} {rec.get('ts', '')} "
                                    f"{rec.get('step', '')} {rec.get('tool') or '-'} "
                                    f"[{rec.get('policy', '-')}] {rec.get('reason', '')}"
                                )
                            printed += 1
                            if limit is not None and printed >= limit:
                                break
                    offset = path.stat().st_size
            time.sleep(interval)
    except KeyboardInterrupt:
        pass
    return printed


def main(argv: list[str] | None = None) -> int:
    """CLI: ``python -m billwarden.monitor [serve|watch] [trace-file]``."""
    args = list(sys.argv[1:] if argv is None else argv)
    command = args[0] if args else "serve"
    trace = args[1] if len(args) > 1 else None
    if command == "watch":
        if not trace:
            print("usage: python -m billwarden.monitor watch <trace-file>", file=sys.stderr)
            return 2
        watch(trace)
        return 0
    if command == "serve":
        serve(trace)
        return 0
    print(f"unknown command: {command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
