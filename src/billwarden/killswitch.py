"""Kill switch for Billwarden — three independent stop paths.

Paths (each independently testable, see tests/test_killswitch.py):
  (a) dashboard STOP — the live monitor calls :func:`request_kill` with
      source ``"dashboard"``;
  (b) STOP file — a file named ``STOP`` in the run directory or the current
      working directory, or the ``billwarden kill`` CLI command, which
      creates that file (:func:`write_stop_file`);
  (c) SIGINT / SIGTERM — :func:`install_signal_handlers` registers handlers
      that latch the kill and run cleanup.

Contract (see CONTRACT.md): the agent loop calls :func:`is_killed` before
EVERY tool call. Effect is within one step: in-flight work is closed via
registered cleanup callbacks, queued actions are cancelled, and the final
trace record carries ``killed_by``. No tool call may appear in the trace
after the kill timestamp.

Importing this module has no side effects: no handlers are installed and no
files are created until :func:`arm` or :func:`install_signal_handlers` is
called.
"""

from __future__ import annotations

import signal
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

STOP_FILENAME = "STOP"

_lock = threading.Lock()
_killed = False
_killed_by: str | None = None
_killed_at: str | None = None
_run_dir: Path | None = None
_cleanup_callbacks: list[Callable[[], None]] = []
_handlers_installed = False


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def arm(run_dir: str | Path | None = None) -> None:
    """Arm the kill switch for a run.

    Resets latched state (a fresh run starts un-killed), remembers the run
    directory for STOP-file checks and the kill record, and clears cleanup
    callbacks registered by a previous run. Does not install signal
    handlers; call :func:`install_signal_handlers` for path (c).
    """
    global _killed, _killed_by, _killed_at, _run_dir, _cleanup_callbacks
    with _lock:
        _killed = False
        _killed_by = None
        _killed_at = None
        _run_dir = Path(run_dir) if run_dir is not None else None
        _cleanup_callbacks = []


def register_cleanup(callback: Callable[[], None]) -> None:
    """Register a cleanup callback run once when a kill latches.

    Typical use: close the in-flight browser / HTTP session. Callbacks run
    in registration order; a failing callback never blocks the others.
    """
    with _lock:
        _cleanup_callbacks.append(callback)


def _run_cleanup() -> None:
    callbacks = list(_cleanup_callbacks)
    for callback in callbacks:
        try:
            callback()
        except Exception:
            # Cleanup must never raise into the kill path.
            continue


def _write_kill_record() -> None:
    if _run_dir is None:
        return
    try:
        record = kill_record()
        (_run_dir / "kill.json").write_text(
            __import__("json").dumps(record, indent=2), encoding="utf-8"
        )
    except Exception:
        pass


def request_kill(source: str) -> dict[str, str | None]:
    """Latch the kill. Idempotent: the first source wins.

    Runs cleanup callbacks and, when armed with a run directory, writes
    ``kill.json`` there. Returns the kill record.
    """
    global _killed, _killed_by, _killed_at
    with _lock:
        if _killed:
            return kill_record()
        _killed = True
        _killed_by = source
        _killed_at = _now_iso()
    _run_cleanup()
    _write_kill_record()
    return kill_record()


def is_killed() -> bool:
    """True once any stop path has fired. Checked before every tool call.

    Also polls for a STOP file in the run directory (if armed) and in the
    current working directory, so path (b) works even if the file appears
    after the run started. Finding the file latches the kill with source
    ``"stop_file"``.
    """
    if _killed:
        return True
    candidates: list[Path] = [Path.cwd() / STOP_FILENAME]
    if _run_dir is not None:
        candidates.append(_run_dir / STOP_FILENAME)
    for candidate in candidates:
        try:
            if candidate.is_file():
                request_kill("stop_file")
                return True
        except OSError:
            continue
    return False


def kill_record() -> dict[str, str | None]:
    """The final trace record payload for a kill (empty when not killed)."""
    return {"killed_by": _killed_by, "killed_at": _killed_at}


def write_stop_file(directory: str | Path | None = None) -> Path:
    """Create the STOP file (path (b)). Used by the ``kill`` CLI command."""
    target = (Path(directory) if directory is not None else Path.cwd()) / STOP_FILENAME
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        f"stop requested at {_now_iso()}\n", encoding="utf-8"
    )
    return target


def clear_stop_file(directory: str | Path | None = None) -> bool:
    """Remove a STOP file. Returns True when one existed."""
    target = (Path(directory) if directory is not None else Path.cwd()) / STOP_FILENAME
    try:
        target.unlink()
        return True
    except FileNotFoundError:
        return False


def _handle_signal(signum: int, _frame: object) -> None:
    """Signal handler for paths (c): latch the kill, then stop the run.

    SIGINT re-raises as KeyboardInterrupt so a blocking loop unwinds;
    SIGTERM only latches, letting the loop notice on its next
    :func:`is_killed` check and shut down cleanly.
    """
    name = "signal:SIGINT" if signum == signal.SIGINT else f"signal:{signal.Signals(signum).name}"
    request_kill(name)
    if signum == signal.SIGINT:
        raise KeyboardInterrupt


def install_signal_handlers() -> None:
    """Install SIGINT/SIGTERM handlers (path (c)). Safe to call twice."""
    global _handlers_installed
    with _lock:
        if _handlers_installed:
            return
        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)
        _handlers_installed = True


def reset_for_tests() -> None:
    """Test-only reset: clear latched state and restore default handlers."""
    global _killed, _killed_by, _killed_at, _run_dir, _cleanup_callbacks, _handlers_installed
    with _lock:
        _killed = False
        _killed_by = None
        _killed_at = None
        _run_dir = None
        _cleanup_callbacks = []
        if _handlers_installed:
            try:
                signal.signal(signal.SIGINT, signal.default_int_handler)
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
            except (ValueError, OSError, RuntimeError):
                pass
            _handlers_installed = False
