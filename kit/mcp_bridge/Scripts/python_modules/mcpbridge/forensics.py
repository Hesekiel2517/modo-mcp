# python
"""Forensic log.

A hard Modo crash takes the event log, the socket and any in-memory state with
it, leaving nothing to diagnose from. This writes each operation to disk
before it runs and flushes immediately, so after a crash the last line names
exactly what was executing when Modo died.

Deliberately small and dependency-free: it must not be able to cause the
failure it is meant to record. Every write is wrapped -- logging never raises
into an operation.
"""

import json
import os
import time

_log_path = None
_enabled = True
_MAX_BYTES = 2 * 1024 * 1024


def default_path():
    return os.path.join(os.path.expanduser("~"), ".modo_mcp", "bridge.log")


def configure(path=None, enabled=True):
    global _log_path, _enabled
    _enabled = enabled
    _log_path = path or default_path()
    if not _enabled:
        return None
    try:
        directory = os.path.dirname(_log_path)
        if directory and not os.path.isdir(directory):
            os.makedirs(directory)
        _rotate_if_large()
        write("session", {"pid": os.getpid()})
    except Exception:
        _enabled = False
    return _log_path


def path():
    return _log_path


def _rotate_if_large():
    try:
        if os.path.isfile(_log_path) and os.path.getsize(_log_path) > _MAX_BYTES:
            os.replace(_log_path, _log_path + ".1")
    except Exception:
        pass


def write(event, data=None):
    """Append one line and force it to disk immediately.

    fsync matters here: without it a crash loses exactly the buffered lines
    that describe the crash.
    """
    if not _enabled or not _log_path:
        return
    try:
        record = {"t": time.strftime("%Y-%m-%d %H:%M:%S"), "event": event,
                  # Several Modo instances share this log.
                  "pid": os.getpid()}
        if data:
            record.update(data)
        line = json.dumps(record, default=str)[:4000] + "\n"
        with open(_log_path, "a") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        pass


def preview(op_name, payload, limit=300):
    """Short, human-readable summary of what an operation was asked to do.

    The first forensic log only recorded the op name and payload size. After
    a hang that meant "run_command, 24 bytes" -- enough to guess scene.new,
    not enough to know. This records the substance instead, capped so a large
    script does not bloat a log that is fsynced on every operation.
    """
    try:
        payload = payload or {}
        # The one-sentence purpose the assistant states is what a person
        # wants to read; the code itself stays in the 'code' preview.
        purpose = str(payload.get("purpose") or "").strip()
        if purpose:
            return purpose if len(purpose) <= limit else purpose[:limit] + "..."
        if op_name == "run_command":
            text = str(payload.get("command", ""))
        elif op_name == "run_python":
            lines = [l.strip() for l in str(payload.get("code", "")).splitlines()
                     if l.strip() and not l.strip().startswith("#")]
            text = " | ".join(lines)
        elif op_name == "set_channels":
            writes = payload.get("writes") or []
            text = "%d write(s): %s" % (len(writes), ", ".join(
                "%s.%s" % (w.get("item"), w.get("channel")) for w in writes[:5]))
        else:
            text = json.dumps(payload, default=str, sort_keys=True)
        return text if len(text) <= limit else text[:limit] + "..."
    except Exception:
        return ""


def code_preview(op_name, payload, limit=300):
    """Like preview(), but always the command or code, never the purpose."""
    stripped = dict(payload or {})
    stripped.pop("purpose", None)
    return preview(op_name, stripped, limit)


def tail(count=40):
    """Last lines of the log written by this Modo, newest last. Several
    instances share the file; lines of other processes are left out (lines
    from kits before 0.5.0 have no pid and are kept)."""
    if not _log_path or not os.path.isfile(_log_path):
        return []
    try:
        with open(_log_path, "r") as handle:
            lines = handle.readlines()
        own = '"pid": %d' % os.getpid()
        mine = [line.rstrip("\n") for line in lines
                if '"pid": ' not in line or own + "," in line or own + "}" in line]
        return mine[-count:]
    except Exception:
        return []
