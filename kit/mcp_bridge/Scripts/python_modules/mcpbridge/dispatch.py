# python
"""Op registry and the per-request wrapper.

Every request goes through dispatch(): it captures stdout (Modo scripts print
via both print() and lx.out()), brackets the event log so a 'quiet' failure is
still visible, times the op, and converts any exception into the single
structured error shape defined in the protocol.
"""

import io
import sys
import time

from . import errors
from . import forensics
from . import ops_app
from . import ops_command
from . import ops_exec
from . import ops_scene
from . import protocol

OPS = {
    # introspection
    "scene_summary": ops_scene.op_scene_summary,
    "scene_graph": ops_scene.op_scene_graph,
    "get_item": ops_scene.op_get_item,
    "get_selection": ops_scene.op_get_selection,
    "shader_tree": ops_scene.op_shader_tree,
    "event_log": ops_scene.op_event_log,
    "bridge_log": ops_scene.op_bridge_log,
    # commands
    "command_info": ops_command.op_command_info,
    "find_commands": ops_command.op_find_commands,
    "run_command": ops_command.op_run_command,
    # execution
    "run_python": ops_exec.op_run_python,
    "capture_viewport": ops_exec.op_capture_viewport,
    "set_channels": ops_exec.op_set_channels,
    "save_scene": ops_exec.op_save_scene,
    "render": ops_exec.op_render,
    "job_status": ops_exec.op_job_status,
    # Modo itself
    "undo_last": ops_app.op_undo_last,
    "begin": ops_app.op_begin,
    "commit": ops_app.op_commit,
    "rollback": ops_app.op_rollback,
    "undo_status": ops_app.op_undo_status,
    "capture_ui": ops_app.op_capture_ui,
    "restart_info": ops_app.op_restart_info,
    "restart": ops_app.op_restart,
}

# Announce each operation in Modo's event log, so whoever sits at Modo can
# see what the assistant is doing -- Cinema 4D shows every MCP call in its
# status bar for the same reason. Switchable with 'mcpBridge.start
# announce:false'.
ANNOUNCE = True


def set_announce(enabled):
    global ANNOUNCE
    ANNOUNCE = bool(enabled)


def _announce(op_name, payload):
    if not ANNOUNCE:
        return
    try:
        import lx
        detail = forensics.preview(op_name, payload, limit=120)
        lx.out("mcp > %s%s" % (op_name, (": " + detail) if detail and detail != "{}" else ""))
    except Exception:
        pass


# Ops that never mutate the scene: no undo bracket, no event-log noise.
READ_ONLY = {"scene_summary", "scene_graph", "get_item", "get_selection",
             "shader_tree", "event_log", "bridge_log", "command_info",
             "find_commands", "job_status", "capture_ui", "restart_info",
             "begin", "commit", "undo_status"}


class _Tee(io.StringIO):
    """Capture writes while still letting them reach Modo's real stream."""

    def __init__(self, original):
        io.StringIO.__init__(self)
        self._original = original

    def write(self, text):
        try:
            self._original.write(text)
        except Exception:
            pass
        return io.StringIO.write(self, text)


def dispatch(request):
    """Run one request on the main thread. Never raises."""
    req_id = request.get("id")
    op_name = request.get("op")
    payload = request.get("payload") or {}

    handler = OPS.get(op_name)
    if handler is None:
        return protocol.make_error(
            req_id, "UnknownOp", "no such op: %r" % op_name,
            hint="Known ops: %s" % ", ".join(sorted(OPS)))

    # Before stdout is captured, so the line goes to Modo's event log only.
    _announce(op_name, payload)

    tail = errors.EventLogTail()
    if op_name not in READ_ONLY:
        tail.mark()

    old_out, old_err = sys.stdout, sys.stderr
    tee_out, tee_err = _Tee(old_out), _Tee(old_err)
    sys.stdout, sys.stderr = tee_out, tee_err

    # Written and fsynced BEFORE the op runs: if Modo dies mid-operation this
    # is the only record of what it was doing.
    record = {"op": op_name, "id": req_id,
              "payload_size": len(str(payload)),
              "preview": forensics.code_preview(op_name, payload)}
    if payload.get("purpose"):
        record["purpose"] = str(payload["purpose"])[:300]
    forensics.write("op_start", record)
    started = time.time()
    try:
        # Covers the op's own commands AND anything code sent through
        # run_python evaluates: a modal dialog anywhere in here blocks Modo's
        # main thread, which is the thread this is running on.
        with ops_command.dialog_free():
            result = handler(payload)
        forensics.write("op_ok", {"op": op_name, "id": req_id,
                                  "ms": int((time.time() - started) * 1000)})
        duration = int((time.time() - started) * 1000)
        return protocol.make_response(
            req_id, result, _captured(tee_out, tee_err), duration)
    except errors.OpError as exc:
        duration = int((time.time() - started) * 1000)
        forensics.write("op_error", {"op": op_name, "id": req_id,
                                     "type": exc.err_type,
                                     "message": exc.message[:300]})
        return protocol.make_error(
            req_id, exc.err_type, exc.message,
            traceback_text="",
            event_log=tail.collect() if op_name not in READ_ONLY else [],
            hint=exc.hint or errors.hint_for(exc.err_type, exc.message),
            stdout=_captured(tee_out, tee_err), duration_ms=duration)
    except (Exception, SystemExit, KeyboardInterrupt) as exc:
        # SystemExit too: code that calls sys.exit() must not escape the
        # pump, or its caller never gets an answer and its partial edit is
        # never undone.
        duration = int((time.time() - started) * 1000)
        err_type, message, tb = errors.format_exception(exc)
        forensics.write("op_exception", {"op": op_name, "id": req_id,
                                         "type": err_type,
                                         "message": message[:300]})
        return protocol.make_error(
            req_id, err_type, message, traceback_text=tb,
            event_log=tail.collect(),
            hint=errors.hint_for(err_type, message, tb),
            stdout=_captured(tee_out, tee_err), duration_ms=duration)
    finally:
        sys.stdout, sys.stderr = old_out, old_err


def _captured(tee_out, tee_err):
    out = tee_out.getvalue()
    err = tee_err.getvalue()
    if err:
        out = out + ("\n[stderr]\n" if out else "[stderr]\n") + err
    # Keep a lid on runaway prints; the model rarely needs more than this.
    if len(out) > 20000:
        out = out[:20000] + "\n...[stdout truncated]"
    return out
