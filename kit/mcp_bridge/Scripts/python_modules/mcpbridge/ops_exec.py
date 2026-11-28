# python
"""Python execution, viewport capture, channel writes, saving and render jobs."""

import ast
import os
import tempfile
import threading
import time
import uuid

from .errors import OpError
from .undo import UndoBracket

_jobs = {}
_jobs_lock = threading.Lock()


# --------------------------------------------------------------------------
# run_python
# --------------------------------------------------------------------------

def op_run_python(payload):
    """Execute code in Modo's interpreter (3.10 on Modo 17.1, 3.9 on 16).

    The value of a trailing expression, or an explicitly assigned RESULT
    variable, comes back as 'result' -- so the model does not have to hand-roll
    serialisation on every call.
    """
    code = payload.get("code")
    if not code:
        raise OpError("ValueError", "no code given")

    import lx
    import lxu
    import modo
    from . import helpers

    namespace = {
        "lx": lx, "lxu": lxu, "modo": modo,
        "scene": _safe_scene(),
        # Workarounds for Modo bugs (see helpers.py): mcp.vmaps() where
        # geometry.vmaps fails, and an open() that defaults to UTF-8 because
        # Modo's Python runs with an ASCII locale.
        "mcp": helpers,
        "open": helpers.open,
        "__name__": "__mcp_bridge__",
    }

    try:
        tree = ast.parse(code, filename="<mcp>", mode="exec")
    except SyntaxError as exc:
        import sys
        raise OpError("SyntaxError", "%s (line %s)" % (exc.msg, exc.lineno),
                      hint="Modo runs Python %d.%d here; syntax newer than "
                           "that does not parse." % sys.version_info[:2])

    # Split a trailing expression off so its value can be returned, mirroring
    # how a REPL behaves.
    tail_expr = None
    if tree.body and isinstance(tree.body[-1], ast.Expr):
        tail_expr = ast.Expression(tree.body.pop().value)

    with UndoBracket() as bracket:
        exec(compile(tree, "<mcp>", "exec"), namespace)
        tail_value = None
        if tail_expr is not None:
            tail_value = eval(compile(tail_expr, "<mcp>", "eval"), namespace)

    result = namespace.get("RESULT", tail_value)
    return {"result": _jsonable(result), "undo_grouped": bracket.grouped}


def _safe_scene():
    try:
        import modo
        return modo.scene.current()
    except Exception:
        return None


# Only these are safe to describe by attribute. Anything else gets repr()'d and
# nothing more.
#
# The previous version probed every object for .id/.name/.type and iterated any
# iterable up to 1000 elements. On a Modo geometry accessor that means touching
# native state from a serialiser -- attribute access and iteration on those
# objects can be expensive or outright unsafe, and a crash there looks exactly
# like "the bridge died on a big call". Not worth it for prettier output.
_SAFE_ITEM_TYPES = ("Item", "Mesh", "Group", "Camera", "Light", "Scene")


def _looks_like_item(value):
    name = type(value).__name__
    return name in _SAFE_ITEM_TYPES and type(value).__module__.startswith("modo")


def _jsonable(value, depth=0):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if depth > 5:
        return _safe_repr(value)
    # Concrete built-in containers only: never iterate an unknown object just
    # because it happens to be iterable.
    if type(value) in (list, tuple, set, frozenset):
        return [_jsonable(v, depth + 1) for v in list(value)[:500]]
    if type(value) is dict:
        return {str(k): _jsonable(v, depth + 1)
                for k, v in list(value.items())[:500]}
    if _looks_like_item(value):
        out = {}
        for attr in ("name", "id", "type"):
            try:
                out[attr] = getattr(value, attr, None)
            except Exception:
                out[attr] = None
        return out
    return _safe_repr(value)


def _safe_repr(value):
    try:
        return "<%s: %s>" % (type(value).__name__, str(value)[:200])
    except Exception:
        return "<%s>" % type(value).__name__


# --------------------------------------------------------------------------
# viewport capture
# --------------------------------------------------------------------------

def modo_path(path):
    """A filesystem path as it should appear inside a Modo command string.

    Windows paths use backslashes, and how Modo's command parser treats a
    backslash inside a quoted argument is not something to rely on. Modo
    accepts forward slashes on every platform, so commands always get those.
    The native path is still what Python uses to read the file back.
    """
    return path.replace("\\", "/")


def _temp_path(suffix):
    directory = os.path.join(tempfile.gettempdir(), "modo_mcp")
    if not os.path.isdir(directory):
        os.makedirs(directory)
    return os.path.join(directory, "%s%s" % (uuid.uuid4().hex, suffix))


def op_capture_viewport(payload):
    """Screenshot the active 3D viewport.

    Binary never crosses the socket: the kit writes a PNG and returns its path,
    the external server reads it and emits MCP image content.

    The command line is built from gl.snapshot's introspected signature rather
    than guessed. An earlier version passed width/height positionally, which
    this Modo build rejects -- and a rejected command opens a modal dialog that
    blocks the main thread and with it the whole bridge. Asking the command
    service what arguments actually exist avoids both.
    """
    import lx
    from .ops_command import (arg_names, suppress_dialogs, _command_exists,
                              _similar_names)

    width = min(int(payload.get("width", 960)), 1600)
    height = min(int(payload.get("height", 720)), 1600)
    path = _temp_path(".png")

    command_name = (payload.get("command") or "gl.snapshot").strip()
    # The name comes from the model. It is checked against the command list
    # before its arguments are queried: on Modo 17.1 a commandservice query
    # for an unknown name crashes Modo.
    if not command_name or " " in command_name or \
            not _command_exists(command_name.lstrip("!")):
        similar = _similar_names(command_name, limit=5) if command_name else []
        raise OpError(
            "UnknownCommand", "no such capture command: %r" % command_name,
            hint=(("Similar: %s. " % ", ".join(similar)) if similar else "")
                 + "Omit 'command' to use gl.snapshot, or find one with "
                   "modo_find_commands('snapshot').")
    command_name = command_name.lstrip("!")
    names = arg_names(command_name)

    parts = [command_name]
    used = []
    if names:
        path_arg = _first_match(names, ("filename", "file", "path", "name"))
        if path_arg:
            parts.append('%s:"%s"' % (path_arg, modo_path(path)))
            used.append(path_arg)
        else:
            parts.append('"%s"' % modo_path(path))
        for value, candidates in ((width, ("width", "resX", "sizeX")),
                                  (height, ("height", "resY", "sizeY"))):
            arg = _first_match(names, candidates)
            if arg:
                parts.append("%s:%d" % (arg, value))
                used.append(arg)
    else:
        # No signature available: filename only, which is the safe minimum.
        parts.append('"%s"' % modo_path(path))

    command = " ".join(parts)
    try:
        lx.eval(suppress_dialogs(command))
    except Exception as exc:
        raise OpError(
            "CaptureFailed", "%s failed: %s" % (command_name, exc),
            hint="Check the real signature with "
                 "modo_get_command_info('%s'). A different command can be "
                 "used by passing command='<name>'." % command_name)

    if not (os.path.isfile(path) and os.path.getsize(path) > 0):
        raise OpError(
            "CaptureFailed",
            "%s reported success but wrote no file to %s" % (command_name, path),
            hint="The viewport may not be a GL view, or this build writes "
                 "elsewhere. Try command='<name>' with another capture command "
                 "from modo_find_commands('snapshot').")

    result = {"image_path": path, "command_used": command}
    if not used or ("width" not in " ".join(used)):
        # Size arguments were not part of the signature, so the image is
        # whatever the viewport currently is. Say so rather than imply control.
        result["note"] = ("%s takes no size arguments on this build; the image "
                          "is the current viewport size, not %dx%d."
                          % (command_name, width, height))
    return result


def _first_match(names, candidates):
    lowered = {n.lower(): n for n in names}
    for candidate in candidates:
        if candidate.lower() in lowered:
            return lowered[candidate.lower()]
    return None


# --------------------------------------------------------------------------
# channel writes
# --------------------------------------------------------------------------

def op_set_channels(payload):
    from .ops_scene import resolve_item
    import modo

    writes = payload.get("writes") or []
    if not writes:
        raise OpError("ValueError", "no writes given")
    atomic = bool(payload.get("atomic", False))
    scene = modo.scene.current()

    results = []
    with UndoBracket() as bracket:
        for entry in writes:
            record = {"item": entry.get("item"), "channel": entry.get("channel")}
            try:
                item = resolve_item(scene, entry.get("item"))
                channel = item.channel(entry.get("channel"))
                if channel is None:
                    raise OpError(
                        "ChannelNotFound",
                        "item %s has no channel %r" % (item.id, entry.get("channel")),
                        hint="List channels with modo_get_item(channels='all').")
                value = entry.get("value")
                _check_value(value)
                old_value = channel.get()
                record["old_value"] = _jsonable(old_value)
                if _same_value(old_value, value):
                    # Every channel write fires all installed scene
                    # listeners (verified 2026-10-18: over 500 000 Python
                    # listener calls for 19 200 writes), so a write that
                    # changes nothing is skipped rather than made.
                    record["new_value"] = record["old_value"]
                    record["unchanged"] = True
                    record["ok"] = True
                    results.append(record)
                    continue
                channel.set(value)
                record["new_value"] = _jsonable(channel.get())
                record["ok"] = True
            except Exception as exc:
                record["ok"] = False
                record["error"] = "%s: %s" % (
                    getattr(exc, "err_type", None) or type(exc).__name__, exc)
                if getattr(exc, "hint", ""):
                    record["hint"] = exc.hint
                if atomic:
                    results.append(record)
                    raise OpError(
                        "AtomicWriteFailed",
                        "write %d of %d failed: %s" % (len(results), len(writes), exc),
                        hint="Undo the group to revert, or retry with "
                             "atomic=false to apply the writes that do work.")
            results.append(record)

    ok_count = sum(1 for r in results if r.get("ok"))
    return {"writes": results, "succeeded": ok_count,
            "failed": len(results) - ok_count,
            "undo_grouped": bracket.grouped}


def _check_value(value):
    """Refuse values Modo would accept without complaint and then misbehave
    on: none of the hosts validates input itself (NaN and inf matrices are
    taken as they are)."""
    import math
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            raise OpError("InvalidValue", "value is %r" % value,
                          hint="NaN and infinite values are not written; "
                               "check the calculation that produced it.")
        return
    raise OpError("InvalidValue", "unsupported value type %s"
                  % type(value).__name__,
                  hint="Write one number, string or boolean per channel; "
                       "vector channels are separate channels "
                       "(pos.X, pos.Y, pos.Z).")


def _same_value(current, wanted):
    if isinstance(current, bool) or isinstance(wanted, bool):
        return current is wanted or current == wanted
    if isinstance(current, (int, float)) and isinstance(wanted, (int, float)):
        return abs(float(current) - float(wanted)) <= 1e-12 * max(
            1.0, abs(float(wanted)))
    if isinstance(current, str) and isinstance(wanted, str):
        return current == wanted
    return False


# --------------------------------------------------------------------------
# save
# --------------------------------------------------------------------------

def op_save_scene(payload):
    import lx
    import modo
    scene = modo.scene.current()
    path = payload.get("path")
    overwrite = bool(payload.get("overwrite", False))
    incremental = bool(payload.get("incremental", False))

    from .ops_command import suppress_dialogs
    if incremental:
        lx.eval(suppress_dialogs("scene.saveAs {} {} incr"))
        return {"saved": True, "mode": "incremental",
                "filename": modo.scene.current().filename}

    if not path:
        if not scene.filename:
            raise OpError("NoFilename", "scene has never been saved",
                          hint="Pass an explicit path for the first save.")
        lx.eval(suppress_dialogs("scene.save"))
        return {"saved": True, "mode": "save", "filename": scene.filename}

    if os.path.isfile(path) and os.path.abspath(path) != os.path.abspath(
            scene.filename or "") and not overwrite:
        raise OpError(
            "WouldOverwrite", "%s already exists" % path,
            hint="Pass overwrite=true if replacing that file is intended.")

    lx.eval(suppress_dialogs('scene.saveAs "%s"' % modo_path(path)))
    return {"saved": True, "mode": "saveAs", "filename": path}


# --------------------------------------------------------------------------
# render jobs
# --------------------------------------------------------------------------

def op_render(payload):
    """Start a render and return immediately with a job id.

    Rendering blocks the main thread for far longer than any sane socket
    timeout, so it never runs inline.
    """
    import lx
    job_id = uuid.uuid4().hex[:12]
    path = _temp_path(".png")
    frame = payload.get("frame")

    with _jobs_lock:
        _jobs[job_id] = {"state": "running", "started_at": time.time(),
                         "image_path": path, "error": None}

    try:
        if frame is not None:
            # Set the frame separately rather than passing first:/last: to the
            # render command. Those argument names were a guess, and a rejected
            # argument opens a modal dialog that blocks the whole bridge.
            lx.eval("select.time %s" % frame)
        lx.eval("render")
        if os.path.isfile(path):
            _finish_job(job_id, "done")
        else:
            # Modo rendered into its own frame buffer; export it.
            try:
                lx.eval('render.export "%s" PNG' % modo_path(path))
                _finish_job(job_id, "done" if os.path.isfile(path) else "failed",
                            None if os.path.isfile(path)
                            else "render produced no file")
            except Exception as exc:
                _finish_job(job_id, "failed", str(exc))
    except Exception as exc:
        _finish_job(job_id, "failed", str(exc))

    with _jobs_lock:
        job = dict(_jobs[job_id])
    return {"job_id": job_id, "state": job["state"]}


def _finish_job(job_id, state, error=None):
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        job["state"] = state
        job["error"] = error
        job["finished_at"] = time.time()


def op_job_status(payload):
    job_id = payload.get("job_id")
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            raise OpError("UnknownJob", "no job %r" % job_id)
        job = dict(job)

    out = {"job_id": job_id, "state": job["state"]}
    if job.get("error"):
        out["error_message"] = job["error"]
    if job["state"] == "done" and os.path.isfile(job["image_path"]):
        out["image_path"] = job["image_path"]
    return out
