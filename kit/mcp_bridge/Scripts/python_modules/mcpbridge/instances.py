# python
"""Which Modo instances run a bridge, for an MCP server to choose from.

Several Modo instances can run side by side, so that several chats can work
at once. Each bridge takes the first free port from 15678 on and announces
itself with a small file ~/.modo_mcp/instances/<pid>.json: process id, port,
start time, versions. The MCP server reads these files; it also checks that
the process still runs, because a Modo that crashed cannot remove its file.

Writes are atomic (temporary file, then rename) so a reader never sees half
a file. Never raises: a missing registry only costs the choice of instance,
the default port still works.
"""

import json
import os
import time

from .settings import DATA_DIR

INSTANCES_DIR = os.path.join(DATA_DIR, "instances")


def _path(pid):
    return os.path.join(INSTANCES_DIR, "%d.json" % pid)


def register(host, port, extra=None):
    """Announce this process's bridge. Returns the file path or None."""
    pid = os.getpid()
    record = {"pid": pid, "host": host, "port": int(port),
              "started": time.time()}
    if extra:
        record.update(extra)
    try:
        if not os.path.isdir(INSTANCES_DIR):
            os.makedirs(INSTANCES_DIR)
        _drop_same_port(port, pid)
        target = _path(pid)
        tmp = target + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        os.replace(tmp, target)
        return target
    except (OSError, IOError, ValueError):
        return None


def _drop_same_port(port, own_pid):
    """Entries for the port this bridge just bound belong to processes that
    are gone: nothing else can be listening on it."""
    try:
        names = os.listdir(INSTANCES_DIR)
    except OSError:
        return
    for name in names:
        if not name.endswith(".json") or name == "%d.json" % own_pid:
            continue
        full = os.path.join(INSTANCES_DIR, name)
        try:
            with open(full, encoding="utf-8") as handle:
                if int(json.load(handle).get("port", -1)) == int(port):
                    os.remove(full)
        except (OSError, IOError, ValueError, AttributeError):
            pass


def unregister():
    try:
        os.remove(_path(os.getpid()))
        return True
    except OSError:
        return False
