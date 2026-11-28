# python
"""mcp_bridge -- in-Modo half of the Modo MCP integration.

Layout:
    protocol.py      NDJSON framing (shared shape with the external server)
    netserver.py     localhost TCP listener (worker threads, no Modo access)
    pump.py          main-thread marshalling -- the thread-safety boundary
    dispatch.py      op registry, stdout capture, structured errors
    ops_scene.py     introspection ops
    ops_command.py   command execution + commandservice introspection
    ops_exec.py      python execution, capture, writes, save, render jobs
    channels.py      channel reading (ported from ShaderTreeToUSD)
    walker.py        scene traversal (ported and generalised)
    filters_table.py curated per-type channel table (revived from filters.py)
    errors.py        error shape, hint catalogue, event-log capture
    undo.py          one tool call == one undo step

Everything here must stay Python 3.9 compatible and stdlib-only: it runs inside
Modo's bundled interpreter -- 3.10 on Modo 17.1, 3.9 on Modo 16.
"""

__version__ = "0.5.0"

import sys

# The running server is kept on `sys`, not in a module global, because module
# globals do not survive a kit reload while the socket thread does. Reloading
# the kit used to reset _bridge to None while the old listener kept the port,
# so the next mcpBridge.start hit "Address already in use" and there was no
# handle left to stop the orphan with.
_STATE_KEY = "_mcp_bridge_state"


def _state():
    state = getattr(sys, _STATE_KEY, None)
    if state is None:
        state = {"server": None}
        setattr(sys, _STATE_KEY, state)
    return state


def get_bridge():
    return _state().get("server")


def start(host=None, port=None, token=None, log=None,
          undo_open=None, undo_close=None, log_file=None, announce=True):
    """Start the bridge. Returns the BridgeServer.

    undo_open/undo_close enable one-undo-step-per-tool-call. Off unless both
    are given: see undo.py for why this is not guessed.
    """
    from . import netserver, protocol, pump, dispatch, undo, forensics

    state = _state()
    existing = state.get("server")
    if existing is not None and existing.is_running():
        # Survives kit reloads, so this can now stop its own orphan instead of
        # failing with a bind error the user cannot act on.
        if log:
            log("mcp_bridge: stopping the previous instance on port %d"
                % existing.port)
        _shutdown(existing)
        state["server"] = None

    path = forensics.configure(log_file)
    if path and log:
        log("mcp_bridge: forensic log at %s" % path)
    undo.configure(undo_open, undo_close)

    from . import authtoken, runtime
    token = authtoken.load_or_create(token)
    # Main thread: safe to ask Modo for its version here, unlike in the
    # handshake, which runs on a socket thread.
    runtime.modo_version()
    runtime.apply_faulthandler()
    runtime.register_shutdown(stop)
    runtime.install_qt_quit_fix()
    dispatch.set_announce(announce)

    the_pump = pump.MainThreadPump(dispatch.dispatch, log=log)
    # Undo markers outlive a bridge restart: Modo keeps the recorded markers
    # in its undo list, so the book that interprets them must stay too.
    from . import steps as steps_mod, ops_app
    book = state.get("steps")
    # By class name: after a kit reload the class object is a new one, and
    # the markers Modo holds still report to the old book.
    if book is None or type(book).__name__ != "Steps":
        book = steps_mod.Steps()
        state["steps"] = book

    def _record(job, empty=False):
        payload = job.request.get("payload") or {}
        return book.record({"op": job.request.get("op"),
                            "id": job.request.get("id"),
                            "purpose": str(payload.get("purpose") or "")[:120]},
                           empty=empty)
    the_pump.record_step = _record
    the_pump.undo_failed = book.undo_step
    the_pump.largest_points = ops_app.largest_mesh_points
    the_pump.start()
    # Without an explicit port, take the first free one from 15678 on, so
    # that several Modo instances can each run a bridge.
    if port:
        candidates = [port]
    else:
        candidates = list(range(protocol.DEFAULT_PORT,
                                protocol.DEFAULT_PORT + protocol.PORT_RANGE))
    server = None
    for candidate in candidates:
        attempt = netserver.BridgeServer(
            the_pump, host=host or protocol.DEFAULT_HOST, port=candidate,
            token=token, log=log)
        try:
            attempt.start()
        except OSError as exc:
            if getattr(exc, "errno", None) in (48, 98, 10048):  # EADDRINUSE
                continue
            the_pump.stop()
            raise
        server = attempt
        break
    if server is None:
        the_pump.stop()
        if port:
            raise RuntimeError(
                "Port %d is already in use. Another Modo instance (or a "
                "leftover one that has not fully quit) is still listening. "
                "Run 'mcpBridge.stop' first; if that reports nothing was "
                "running, the owner is a different process -- either quit it, "
                "or start on another port with 'mcpBridge.start port:<n>', or without a "
                "port to take the next free one." % port)
        raise RuntimeError(
            "Ports %d-%d are all in use: %d Modo instances already run a "
            "bridge (or leftovers that have not fully quit). Quit one, or "
            "start on another port with 'mcpBridge.start port:<n>'."
            % (candidates[0], candidates[-1], len(candidates)))
    from . import instances, runtime as _runtime
    instances.register(server.host, server.port, {
        "kit": __version__, "python": _runtime.python_version(),
        "modo": _runtime.modo_version(), "executable": sys.executable})
    forensics.write("listening", {"port": server.port})
    server.steps = book
    state["server"] = server
    return server


def _shutdown(server):
    try:
        from . import instances
        instances.unregister()
    except Exception:
        pass
    try:
        server.stop()
    except Exception:
        pass
    try:
        server.pump.stop()
    except Exception:
        pass


def stop():
    state = _state()
    server = state.get("server")
    if server is None:
        return False
    _shutdown(server)
    state["server"] = None
    return True


def status():
    _bridge = get_bridge()
    if _bridge is None:
        return {"running": False}
    from . import undo, forensics
    state = {
        "running": _bridge.is_running(),
        "host": _bridge.host,
        "port": _bridge.port,
        "pump": _bridge.pump.strategy_name,
        "pending_jobs": _bridge.pump.queue.pending(),
        "busy": _bridge.pump.is_busy(),
        "jobs_run": _bridge.pump.jobs_run,
        "undo": getattr(_bridge, "steps", None).status()
        if getattr(_bridge, "steps", None) is not None else None,
        "last_op": _bridge.pump.last_op,
        "command_context": _bridge.pump.command_context,
        "announce": _announce_state(),
        "token_required": _bridge.token is not None,
        "token_file": _token_file(),
        "log": forensics.path(),
    }
    from . import runtime
    state.update(runtime.info())
    state["faulthandler"] = runtime.faulthandler_active()
    state["faulthandler_log"] = runtime.FAULT_LOG
    state.update(undo.describe())
    return state


def _announce_state():
    from . import dispatch
    return dispatch.ANNOUNCE


def _token_file():
    from . import authtoken
    return authtoken.TOKEN_FILE


def log_tail(count=40):
    from . import forensics
    return forensics.tail(count)


def pump_once(max_jobs=None):
    """Run queued jobs. Called from mcpBridge.exec / .pump, i.e. from inside a
    command execution context -- which is what makes geometry edits legal."""
    _bridge = get_bridge()
    if _bridge is None:
        return 0
    _bridge.pump.command_context = True
    return _bridge.pump.run_pending(max_jobs=max_jobs)
