"""Read Modo's crash reports and say what the bridge was doing at the time.

Runs in the MCP server, outside Modo, so it works while Modo is down -- which
is exactly when it is needed. macOS only: Modo's crash reports there are
.ips files (one JSON header line, then a JSON body) in
~/Library/Logs/DiagnosticReports, hang reports are .hang files from spindump.

Each report is classified from the crashed thread's stack:

  quit     crashed inside exit() / static destructors: Modo was already
           quitting. Costs no work, but still writes a report.
  python   crashed thread runs Python (Python / liblxPython3 on the stack):
           a script or plug-in call triggered it -- the bridge, a kit, or
           a Python mesh op.
  modo     neither: a crash inside Modo itself.
  hang     a .hang report; "gil_deadlock" when it shows the pattern the
           watchdog knows (see watchdog.py).

The bridge's forensic log (~/.modo_mcp/bridge.log) is written before every
operation, so an op that started shortly before the crash and never finished
is named as the likely trigger. ~/.modo_mcp/faulthandler.log, written by the
kit at the moment of a fatal signal, adds the Python line when there is one.
"""

from __future__ import annotations

import glob
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

REPORT_DIRS = [
    os.path.expanduser("~/Library/Logs/DiagnosticReports"),
    "/Library/Logs/DiagnosticReports",
]
DATA_DIR = os.path.expanduser("~/.modo_mcp")
BRIDGE_LOG = os.path.join(DATA_DIR, "bridge.log")
FAULT_LOG = os.path.join(DATA_DIR, "faulthandler.log")

_SYSTEM_PREFIXES = ("libsystem_", "libc++", "libobjc", "libdyld", "dyld")
_PYTHON_IMAGES = ("Python", "liblxPython3.lx", "liblxPython3")


@dataclass
class Report:
    path: str
    kind: str                       # quit | python | modo | hang | unreadable
    time: datetime | None
    pid: int | None = None
    exception: str = ""
    detail: str = ""
    frames: list[str] = field(default_factory=list)
    bridge_op: dict[str, Any] | None = None
    python_trace: str = ""


def find_reports(days: int = 7, dirs: list[str] | None = None) -> list[str]:
    cutoff = datetime.now().timestamp() - days * 86400
    found = []
    for directory in dirs or REPORT_DIRS:
        for pattern in ("Modo*.ips", "Modo*.hang", "Modo*.crash"):
            for path in glob.glob(os.path.join(directory, pattern)):
                try:
                    if os.path.getmtime(path) >= cutoff:
                        found.append(path)
                except OSError:
                    continue
    return sorted(set(found), key=_name_time, reverse=True)


def _name_time(path: str) -> str:
    match = re.search(r"(\d{4}-\d{2}-\d{2}-\d{6})", os.path.basename(path))
    return match.group(1) if match else os.path.basename(path)


def _parse_time(text: str | None) -> datetime | None:
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text[:26].strip(), fmt)
        except ValueError:
            continue
    try:
        return datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def parse_ips(path: str) -> Report:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            text = handle.read()
        newline = text.index("\n")
        header = json.loads(text[:newline])
        body = json.loads(text[newline + 1:])
    except (OSError, ValueError) as exc:
        return Report(path, "unreadable", None, detail=str(exc))

    images = body.get("usedImages") or []

    def image(index: int) -> str:
        if 0 <= index < len(images):
            entry = images[index]
            return entry.get("name") or os.path.basename(entry.get("path", "?"))
        return "?"

    threads = body.get("threads") or []
    faulting = body.get("faultingThread", 0)
    thread = threads[faulting] if 0 <= faulting < len(threads) else {}
    raw = [(image(f.get("imageIndex", -1)), f.get("symbol", "?"))
           for f in thread.get("frames", [])]

    at_exit = any(name.startswith("libsystem_c") and symbol == "exit"
                  or symbol == "__cxa_finalize_ranges" for name, symbol in raw)
    in_python = any(name in _PYTHON_IMAGES for name, _ in raw)
    kind = "quit" if at_exit else "python" if in_python else "modo"

    exception = body.get("exception") or {}
    exc_text = " ".join(str(exception.get(k)) for k in ("type", "signal", "subtype")
                        if exception.get(k))
    asi = body.get("asi") or {}
    detail = "; ".join(str(v)[:200] for values in asi.values()
                       for v in (values if isinstance(values, list) else [values]))
    useful = [f"{name}: {symbol}" for name, symbol in raw
              if not name.startswith(_SYSTEM_PREFIXES)][:8]
    thread_name = thread.get("name") or thread.get("queue") or ""
    if thread_name:
        detail = (f"thread '{thread_name}'" + ("; " + detail if detail else ""))
    return Report(
        path=path, kind=kind,
        time=_parse_time(body.get("captureTime") or header.get("timestamp")),
        pid=body.get("pid") or header.get("pid"),
        exception=exc_text, detail=detail, frames=useful)


def parse_hang(path: str) -> Report:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            text = handle.read()
    except OSError as exc:
        return Report(path, "unreadable", None, detail=str(exc))
    gil = ("liblxPython3" in text and "__psynch_mutexwait" in text
           and "PyEval_AcquireThread" in text)
    match = re.search(r"^Date/Time:\s+(.+)$", text, re.M)
    pid = re.search(r"^PID:\s+(\d+)", text, re.M)
    when = _parse_time(match.group(1)) if match else None
    if when is None:
        when = datetime.fromtimestamp(os.path.getmtime(path))
    return Report(
        path=path, kind="hang", time=when,
        pid=int(pid.group(1)) if pid else None,
        detail=("GIL deadlock: Modo's main thread waits on a mutex inside "
                "Python while another thread waits for the GIL -- Modo had to "
                "be force-quit" if gil else "Modo stopped responding"))


def parse_report(path: str) -> Report:
    return parse_hang(path) if path.endswith(".hang") else parse_ips(path)


# -- correlation with the bridge's own logs --------------------------------

def read_bridge_log(path: str = BRIDGE_LOG) -> list[dict[str, Any]]:
    entries = []
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    entries.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return entries


def died_ops(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Ops that started and never reported back before the next session.

    Request ids restart with every server connection, so an id seen as
    finished later in the log says nothing about an earlier op with the same
    id; the log is therefore read in order, and a 'session' line (written
    when the kit starts) closes everything still open as "never finished".

    Since 0.5.0 several Modo instances share the log and every line carries
    its process id: a session line then closes only that process's ops.
    Lines without one (older kits) behave as before.
    """
    open_ops: dict[tuple[Any, Any, Any], dict[str, Any]] = {}
    died: list[dict[str, Any]] = []
    for entry in entries:
        event = entry.get("event")
        key = (entry.get("pid"), entry.get("id"), entry.get("op"))
        if event == "op_start":
            open_ops[key] = entry
        elif event in ("op_ok", "op_error", "op_exception"):
            open_ops.pop(key, None)
        elif event == "session":
            # Another instance starting says nothing about ops that carry a
            # pid; those stay open until they finish (or to the end).
            for k in [k for k in open_ops if k[0] is None]:
                died.append(open_ops.pop(k))
    died.extend(open_ops.values())
    return died


def unfinished_op(entries: list[dict[str, Any]], when: datetime,
                  window: timedelta = timedelta(minutes=10),
                  died: list[dict[str, Any]] | None = None,
                  pid: int | None = None) -> dict[str, Any] | None:
    """The last never-finished op that started shortly before `when` -- the
    likely trigger of a crash or hang at `when`. With the crashed process's
    pid, ops of other Modo instances are ignored."""
    candidate = None
    for entry in (died if died is not None else died_ops(entries)):
        if pid and entry.get("pid") and int(entry["pid"]) != int(pid):
            continue
        started = _parse_time(entry.get("t"))
        if started is None or started > when + timedelta(seconds=2):
            continue
        if when - started > window:
            continue
        if candidate is None or started >= _parse_time(candidate.get("t")):
            candidate = entry
    return candidate


def fault_trace(pid: int | None, path: str = FAULT_LOG) -> str:
    """The faulthandler dump written by the kit in process `pid`, if any."""
    if not pid:
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            text = handle.read()
    except OSError:
        return ""
    sections = re.split(r"\n--- session pid (\d+) [^\n]*---\n", text)
    # re.split yields [prefix, pid, body, pid, body, ...]
    for index in range(1, len(sections) - 1, 2):
        if sections[index] == str(pid):
            body = sections[index + 1].strip()
            if "Fatal Python error" in body or "most recent call first" in body:
                return body[-2500:]
    return ""


def collect(days: int = 7, limit: int = 10,
            dirs: list[str] | None = None,
            bridge_log: str = BRIDGE_LOG,
            fault_log: str = FAULT_LOG) -> list[Report]:
    entries = read_bridge_log(bridge_log)
    died = died_ops(entries)
    reports = []
    for path in find_reports(days, dirs)[:limit]:
        report = parse_report(path)
        if report.time is not None and report.kind != "quit":
            report.bridge_op = unfinished_op(entries, report.time, died=died,
                                             pid=report.pid)
        report.python_trace = fault_trace(report.pid, fault_log)
        reports.append(report)
    return reports


_KIND_TEXT = {
    "quit": "crash while Modo was quitting",
    "python": "crash during a Python call",
    "modo": "crash inside Modo",
    "hang": "hang",
    "unreadable": "unreadable report",
}


def as_markdown(reports: list[Report], days: int) -> str:
    if sys.platform != "darwin" and not reports:
        return ("Crash reports can only be read on macOS. On Windows, Modo's "
                "crash dumps are not readable from here; modo_get_bridge_log "
                "still shows what ran last.")
    if not reports:
        return f"No Modo crash or hang reports in the last {days} days."
    counts: dict[str, int] = {}
    for report in reports:
        counts[report.kind] = counts.get(report.kind, 0) + 1
    lines = [f"{len(reports)} Modo report(s), newest first ("
             + ", ".join(f"{n} {_KIND_TEXT.get(k, k)}" for k, n in counts.items())
             + "):", ""]
    for report in reports:
        when = report.time.strftime("%Y-%m-%d %H:%M:%S") if report.time else "?"
        lines.append(f"## {when} -- {_KIND_TEXT.get(report.kind, report.kind)}")
        lines.append(f"file: {os.path.basename(report.path)}")
        if report.exception:
            lines.append(f"exception: {report.exception}")
        if report.detail:
            lines.append(f"detail: {report.detail}")
        if report.frames and report.kind != "quit":
            lines.append("stack: " + " <- ".join(report.frames[:6]))
        if report.bridge_op:
            op = report.bridge_op
            text = (f"bridge op running and never finished: {op.get('op')} "
                    f"(started {op.get('t')})")
            if op.get("purpose"):
                text += f" -- purpose: {op['purpose']}"
            lines.append(text)
            if op.get("preview"):
                lines.append(f"  code/command: {str(op['preview'])[:300]}")
        elif report.kind in ("python", "modo", "hang"):
            lines.append("bridge: no unfinished bridge op at that time -- "
                         "triggered from Modo's UI or another kit")
        if report.python_trace:
            lines.append("Python at the moment of the crash (faulthandler):")
            lines.append(report.python_trace)
        lines.append("")
    if counts.get("quit"):
        lines.append("Crashes while quitting cost no work. Most came from PySide "
                     "touching Modo's widgets (QVariant::~QVariant in exit()); "
                     "since 0.4.3 the bridge kit removes PySide's property at "
                     "quit. If they persist with that kit loaded, a kit's "
                     "thread or Qt object outlives Python at shutdown.")
    return "\n".join(lines)
