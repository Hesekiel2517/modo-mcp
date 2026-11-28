# python
"""Structured errors, event-log capture and the hint catalogue.

Design rule from the spec: every failure answers three questions -- what failed
(message + traceback), in what context (event log tail, selection/tool state),
and what to do next (hint). The ShaderTreeToUSD extractor swallowed failures as
the string "There was an error!"; that is deliberately NOT carried over here,
because the LLM needs the real error to self-correct.
"""

import re
import sys
import traceback

# The interpreter's version, as a module attribute so tests can simulate the
# 3.9 interpreter of Modo 16.
PYTHON_VERSION = tuple(sys.version_info[:2])


class OpError(Exception):
    """Raised by ops to signal a controlled failure with a ready-made hint."""

    def __init__(self, err_type, message, hint=""):
        Exception.__init__(self, message)
        self.err_type = err_type
        self.message = message
        self.hint = hint


def format_exception(exc):
    """Return (type_name, message, traceback_text) for any exception."""
    return (
        type(exc).__name__,
        str(exc) or repr(exc),
        "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)),
    )


# --------------------------------------------------------------------------
# Hint catalogue
# --------------------------------------------------------------------------
# Each entry: (compiled pattern over "type: message", hint text). Ordered --
# first match wins. Grow this from real sessions; it is the cheapest possible
# fix for the fact that Modo's API is thinly represented in LLM training data.

_HINTS = [
    # -- Modo 17.1 bugs and pitfalls, each seen in real bridge sessions -----
    (
        re.compile(r"cannot be used inside a script or another command", re.I),
        "This command (app.undo, app.redo and some UI commands) refuses to run "
        "inside a script or command, and code sent through the bridge runs "
        "inside one. To undo the bridge's own work use modo_undo_last (one "
        "call) or modo_begin_action / modo_rollback_action (several calls): "
        "they run app.undo outside any command and check that only the "
        "bridge's own steps are undone.",
    ),
    (
        re.compile(r"No module named '_lzma'", re.I),
        "Modo's Python is built without lzma/.xz support. Use zipfile "
        "(ZIP_DEFLATED), gzip or bz2 instead, or run that step in an external "
        "Python through subprocess.",
    ),
    (
        re.compile(r"'ascii' codec can't (de|en)code", re.I),
        "Modo's Python runs with an ASCII locale, so text I/O without an "
        "explicit encoding fails on non-ASCII bytes. Pass encoding='utf-8' to "
        "open(), Path.read_text() and Path.write_text(). Inside "
        "modo_run_python a plain open() already defaults to UTF-8; pathlib "
        "and code in other modules do not.",
    ),
    (
        re.compile(r"Layer scan allocation failed", re.I),
        "No LayerScan could be opened. Usual causes: geometry edits not yet "
        "committed with geometry.setMeshEdits(); a scan opened on a mesh that "
        "this script is still editing (for example duplicating it right "
        "after editing); or an item that is not a mesh. Commit the edits, "
        "then do the next step in a separate modo_run_python call.",
    ),
    (
        re.compile(r"bad result: NOACCESS", re.I),
        "Modo refused write access in this context. Values obtained through a "
        "ChannelRead, an evaluated mesh or a time-sampled channel are "
        "read-only. Write through 'item.channel' commands, modo Channel.set(), "
        "or lx.object.ChannelWrite on "
        "scene.Channels(lx.symbol.s_ACTIONLAYER_EDIT, time).",
    ),
    (
        re.compile(r"'Item' object has no attribute 'geometry'", re.I),
        "A plain modo.Item has no geometry. Wrap it: "
        "modo.Mesh(item).geometry. scene.items() returns plain Items.",
    ),
    (
        re.compile(r"'Item' object has no attribute '(position|rotation|scale|"
                   r"transforms|worldMatrix|localMatrix)'", re.I),
        "A plain modo.Item has no transform properties. Wrap it: "
        "modo.Locator(item).position / .rotation / .scale, or read "
        "item.channel('worldMatrix'). Scene.duplicateItem and scene.items() "
        "return plain Items.",
    ),
    (
        re.compile(r"'lx\.object\.Unknown' object is not (iterable|subscriptable)",
                   re.I),
        "Matrix channels (worldMatrix, localMatrix ...) return an "
        "lx.object.Unknown from Channel.get(). Wrap it: "
        "lx.object.Matrix(value).Get4() for the 4x4 rows. When snapshotting "
        "channels, keep only int, float and str values.",
    ),
    (
        re.compile(r"mulByMatrixAsPoint", re.I),
        "modo.Vector3 * Matrix4 is not supported on 17.1. Use "
        "vector.mulByMatrixAsPoint(matrix) for points, or multiply with "
        "lx.object.Matrix yourself.",
    ),
    (
        re.compile(r"No 3D view selected", re.I),
        "This command acts on 'the current 3D viewport', and when the bridge "
        "runs it Modo's focus may not be on one. Prefer commands that name "
        "their target (camera or item channels), or ask the user to click "
        "into a 3D viewport once and try again.",
    ),
    (
        re.compile(r"deformer\.freeze", re.I),
        "deformer.freeze is known to fail intermittently and can crash Modo. "
        "Save the scene before retrying, and run it on its own rather than "
        "inside a longer script. Leaving the deformer live avoids it entirely.",
    ),
    (
        re.compile(r"unknown command|command not found", re.I),
        "Command name may be wrong. Use modo_find_commands to search for it, "
        "then modo_get_command_info to check its exact arguments.",
    ),
    (
        re.compile(r"invalid argument|bad argument|argument .* not found", re.I),
        "Argument name or type is likely wrong. Call modo_get_command_info for "
        "this command to get the exact argument list and value hints.",
    ),
    (
        re.compile(r"no (item|mesh|layer) selected|nothing selected|"
                   r"requires a selection", re.I),
        "The command needs an active selection. Check modo_get_selection, then "
        "select via 'select.item <id> set' or 'select.type polygon' first.",
    ),
    (
        re.compile(r"item .* (unknown|not found)|no such item", re.I),
        "Item not found. Item names are not unique -- prefer the stable 'id' "
        "from modo_get_scene_graph over the display name.",
    ),
    (
        re.compile(r"wrong (selection )?mode|select\.type", re.I),
        "Wrong component mode. Modo commands are mode-sensitive: run "
        "'select.type polygon|edge|vertex|item' before the operation.",
    ),
]

# lx.eval() frequently raises a bare RuntimeError carrying only a numeric
# failure code. That message alone tells the model nothing, so it gets its own
# catch-all hint.
_BARE_RUNTIME = re.compile(r"^RuntimeError:\s*(\(?-?\d+\)?)?\s*$")


_VMAPS_HINT = (
    "On Modo 17.1 modo.MeshGeometry.vmaps fails with 'bad result: FAILED' on "
    "every access (iteration, len, slicing, .uvMaps, .weightMaps, "
    "getMapsByType) -- a Modo bug, not your code. Use mcp.vmaps(item) inside "
    "modo_run_python to list maps, or lx.object.MeshMap with "
    "FilterByType(<one concrete i_VMAP_ type>) before Enumerate/SelectByName; "
    "FilterByType(0) is what fails.")

_SYMBOL_RE = re.compile(r"module '(?:lx\.)?symbol' has no attribute '(\w+)'")


def _symbol_hint(message):
    """Close matches for a misremembered lx.symbol constant."""
    match = _SYMBOL_RE.search(message)
    if not match:
        return ""
    wanted = match.group(1)
    try:
        import difflib
        import lx
        names = [n for n in dir(lx.symbol) if not n.startswith("_")]
        close = difflib.get_close_matches(wanted, names, n=6, cutoff=0.6)
        prefix = wanted.split("_")[0] + "_" + (wanted.split("_")[1]
                                               if "_" in wanted else "")
        close += [n for n in names if n.startswith(prefix)
                  and n not in close][:6]
    except Exception:
        close = []
    text = "lx.symbol has no constant %s." % wanted
    if close:
        text += " Existing names: %s." % ", ".join(close[:10])
    return text + (" Check with [n for n in dir(lx.symbol) if '<part>' in n] "
                   "before using a constant from memory.")


def hint_for(err_type, message, traceback_text=""):
    """Best-effort actionable hint for an error, or '' if none applies."""
    combined = "%s: %s" % (err_type, message)
    if "bad result: FAILED" in combined and (
            "vmaps" in traceback_text or "meshgeometry" in traceback_text
            or "MeshMap" in traceback_text):
        return _VMAPS_HINT
    if err_type == "AttributeError":
        symbol = _symbol_hint(message)
        if symbol:
            return symbol
    for pattern, hint in _HINTS:
        if pattern.search(combined):
            return hint
    if "bad result: FAILED" in combined:
        return ("Modo answered FAILED without detail. Known case on 17.1: "
                + _VMAPS_HINT + " Otherwise check that the object is what the "
                "call expects (a mesh, an existing map, a selected element).")
    if _BARE_RUNTIME.match(combined.strip()):
        return (
            "Modo returned a bare failure code with no message. Check the "
            "event_log field, verify the command with modo_get_command_info, "
            "and confirm the required selection state with modo_get_selection."
        )
    if err_type == "SyntaxError":
        return (
            "Modo runs Python %d.%d here; syntax newer than that does not "
            "parse." % PYTHON_VERSION
        )
    # PEP 604 unions parse fine on 3.9 but blow up when the annotation is
    # evaluated at definition time -- a different failure mode from a syntax
    # error, and one whose message is otherwise cryptic.
    if err_type == "TypeError" and "unsupported operand type" in message \
            and "|" in message and PYTHON_VERSION < (3, 10):
        return (
            "Looks like a 'X | Y' type annotation. Python 3.9 evaluates "
            "annotations immediately, so unions must be written as "
            "typing.Optional[X] / typing.Union[X, Y], or the module needs "
            "'from __future__ import annotations'."
        )
    return ""


# --------------------------------------------------------------------------
# Event log capture
# --------------------------------------------------------------------------

class EventLogTail(object):
    """Snapshots Modo's event log around one request.

    Modo can fail a command 'quietly': lx.eval returns without raising while the
    real reason is only in the event log. Capturing the delta across a request
    turns that invisible failure into something the model can act on.

    The concrete log service call is resolved lazily and defensively -- if it is
    unavailable, requests still succeed and just carry an empty event_log.
    """

    def __init__(self, limit=30):
        self.limit = limit
        self._baseline = 0
        self._available = True

    def _read_entries(self):
        try:
            import lx
        except ImportError:
            self._available = False
            return []
        try:
            service = lx.service.Log()
            master = service.MasterEntry()
            entries = []
            count = master.SubCount()
            start = max(0, count - self._limit_window())
            for i in range(start, count):
                try:
                    entry = master.SubByIndex(i)
                    message = entry.Message()
                    entries.append(message if isinstance(message, str)
                                   else str(message))
                except Exception:
                    continue
            return entries
        except Exception:
            # Log service shape differs across Modo versions; never let this
            # break an otherwise successful request.
            self._available = False
            return []

    def _limit_window(self):
        return max(self.limit * 4, 100)

    def mark(self):
        """Record where the log stands before an operation runs."""
        if not self._available:
            return
        self._baseline = len(self._read_entries())

    def collect(self):
        """Return log lines produced since the last mark(), newest last."""
        if not self._available:
            return []
        entries = self._read_entries()
        fresh = entries[self._baseline:] if self._baseline <= len(entries) else entries
        return fresh[-self.limit:]
