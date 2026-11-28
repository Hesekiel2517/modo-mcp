# python
"""Main-thread marshalling.

THE critical constraint of this whole project: Modo's API is not thread-safe.
The socket listener runs on its own thread and must never touch lx/modo. It only
enqueues jobs; this module runs them on Modo's main thread and hands results
back to the waiting listener thread.

Two strategies, tried in order:

  1. IdleStrategy  -- Platform service "do when user is idle" visitor that
     re-arms itself after each drain. Preferred: fully automatic.
  2. ManualStrategy -- no automatic trigger; the 'mcpBridge.pump' command
     drains the queue. Always available as a fallback and used by the test
     harness outside Modo.

Verified on Modo 17.1: the idle strategy arms and fires. Other builds may
expose the Platform-service idle API differently, so IdleStrategy still probes
at start-up and degrades to ManualStrategy with a loud event-log message
rather than failing. If that happens, drive 'mcpBridge.pump' from a form
button or hotkey.
"""

import threading
import time


class Job(object):
    """One unit of main-thread work plus a slot for its result."""

    __slots__ = ("request", "result", "done", "enqueued_at", "started_at",
                 "abandoned", "lock")

    def __init__(self, request):
        self.request = request
        self.result = None
        self.done = threading.Event()
        self.enqueued_at = time.time()
        self.started_at = None
        # Set when the caller gave up before the job started. Such a job is
        # dropped instead of run late: the bridge log showed requests that
        # had timed out behind a long operation and were then executed
        # minutes afterwards -- while the model, told they failed, had
        # already sent them again.
        self.abandoned = False
        self.lock = threading.Lock()

    def claim(self):
        """Main thread: mark the job started, unless it was abandoned."""
        with self.lock:
            if self.abandoned:
                return False
            self.started_at = time.time()
            return True

    def abandon(self):
        """Caller thread: give up. True if the job had not started yet (and
        now never will); False if it is already running."""
        with self.lock:
            if self.started_at is None:
                self.abandoned = True
                return True
            return False

    def complete(self, result):
        self.result = result
        self.done.set()

    def wait(self, timeout_s):
        """Block the caller (listener thread) until the main thread finishes."""
        return self.done.wait(timeout_s)


class JobQueue(object):
    """Thread-safe FIFO. Deliberately serialises: one op at a time, so two
    concurrent requests can never interleave Modo commands or selection state.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._items = []

    def put(self, job):
        with self._lock:
            self._items.append(job)

    def drain(self):
        return self.take(None)

    def take(self, max_items=None):
        """Remove and return up to max_items jobs (all of them if None)."""
        with self._lock:
            if max_items is None or max_items >= len(self._items):
                items = self._items
                self._items = []
            else:
                items = self._items[:max_items]
                self._items = self._items[max_items:]
        return items

    def pending(self):
        with self._lock:
            return len(self._items)

    def peek_op(self):
        """Op name of the next queued job, or None. Used to pick the command
        that will execute it -- read-only work does not need model flags."""
        with self._lock:
            if not self._items:
                return None
            return self._items[0].request.get("op")


class ManualStrategy(object):
    """No automatic trigger -- something external must call pump.run_pending()."""

    name = "manual"

    def start(self, pump):
        return True

    def stop(self):
        pass


# Ops that only read. Everything else must run under fCMD_MODEL, or Modo
# refuses the edit and can take the application down with it.
_READ_ONLY_OPS = frozenset((
    "scene_summary", "scene_graph", "get_item", "get_selection", "shader_tree",
    "event_log", "bridge_log", "command_info", "find_commands", "job_status",
    "capture_ui", "restart_info", "begin", "commit", "undo_status",
))

# Ops that must run straight in the idle callback, outside any command:
# app.undo / app.redo / app.restart are refused inside a script or command
# (see steps.py).
_IDLE_OPS = frozenset(("undo_last", "rollback", "restart"))

# Ops whose result is a picture of what Modo has drawn. Modo draws only when
# no job has run for a moment, so these wait for that (see quiet_needed).
_QUIET_OPS = frozenset(("capture_viewport", "capture_ui"))

# Changing ops whose half-done edit is undone when they fail, unless the
# request says rollback_on_error: false.
_ROLLBACK_OPS = frozenset(("run_python", "run_command", "set_channels"))


class IdleStrategy(object):
    """Re-arming idle visitor that dispatches through a Modo command.

    The visitor does NOT execute jobs itself. Modo only permits geometry edits
    inside a command execution context: outside one, a LayerScan cannot be
    opened for any mesh and attempting the edit anyway can crash the
    application. An idle callback is not such a context.

    So the visitor only fires 'mcpBridge.exec' (declared fCMD_MODEL |
    fCMD_UNDO), and that command drains one job. The work then runs with a
    valid edit and undo context, exactly like any hand-written Modo tool.
    """

    name = "idle"

    def __init__(self):
        self._visitor = None
        self._pump = None
        self._stopped = False

    def start(self, pump):
        try:
            import lx
            import lxifc
        except ImportError:
            return False

        self._pump = pump
        outer = self

        class _PumpVisitor(lxifc.Visitor):
            def vis_Evaluate(self):
                if outer._stopped:
                    return
                try:
                    # One job per tick. Draining the whole queue inside a
                    # single callback keeps Modo out of its event loop for as
                    # long as the slowest job takes.
                    outer._fire_once()
                finally:
                    outer._arm()

        self._visitor = _PumpVisitor()
        self._lx = lx
        return self._arm()

    def _arm(self):
        if self._stopped:
            return False
        try:
            self._lx.service.Platform().DoWhenUserIsIdle(self._visitor, 0)
            return True
        except Exception:
            return False

    def _fire_once(self):
        """Run the next job inside a proper command context."""
        pump = self._pump
        if pump.is_busy():
            return
        op = pump.queue.peek_op()
        if op is None:
            pump.run_after_idle()
            return
        if op in _IDLE_OPS:
            # Outside any command, on purpose: see _IDLE_OPS.
            pump.command_context = False
            try:
                pump.run_pending(max_jobs=1)
            finally:
                pump.command_context = True
            return
        if op in _QUIET_OPS and \
                time.time() - pump.last_job_end < pump.quiet_needed():
            return  # let Modo draw first; the visitor re-arms
        command = ("mcpBridge.execRead" if op in _READ_ONLY_OPS
                   else "mcpBridge.exec")
        before = pump.jobs_taken
        pump.via_idle = True
        try:
            self._lx.eval(command)
        except Exception:
            pass
        finally:
            pump.via_idle = False
            # Outside the command again: a failed job's step can be undone
            # now, and its caller answered.
            pump.finish_held()

        # Judged by jobs taken off the queue, not jobs run: a job whose
        # caller had already given up is taken and dropped, which is not a
        # sign of a stale kit.
        if pump.jobs_taken > before:
            return

        # The command either does not exist or did not run the job -- the
        # latter happens with a half-updated kit where the command is blessed
        # but its module half is stale. Either way the queue would grow
        # forever, so fall back to running it directly. Geometry edits fail in
        # this mode, but they fail visibly instead of stalling in silence.
        if pump.command_context:
            self._log_fallback(command)
        pump.command_context = False
        pump.run_pending(max_jobs=1)

    def _log_fallback(self, command):
        try:
            self._lx.out(
                "mcp_bridge: %s did not execute the queued job -- running it "
                "directly. Modo forbids geometry edits outside a command "
                "context, so mesh operations will fail until the kit is "
                "reloaded (mcpBridge.start reload:true)." % command)
        except Exception:
            pass

    def stop(self):
        self._stopped = True
        self._visitor = None


class MainThreadPump(object):
    """Owns the queue, the execution strategy and the dispatch callable."""

    def __init__(self, dispatch, log=None):
        self.queue = JobQueue()
        self._dispatch = dispatch
        self._log = log or (lambda msg: None)
        self._strategy = None
        self.strategy_name = "none"
        # Guards against re-entry. A long-running job (a loop building
        # geometry, say) can cause Modo to service its event loop, which fires
        # the idle visitor again while the first job is still executing. Modo
        # commands running nested inside one another is a hard crash, so a
        # second entry must return immediately rather than start more work.
        self._busy = False
        self.jobs_run = 0
        self.jobs_taken = 0
        self.last_op = None
        self._current = None
        # True while jobs are dispatched via mcpBridge.exec. False means they
        # run bare, where Modo forbids geometry edits.
        self.command_context = True
        # Set while the idle strategy runs mcpBridge.exec: only then can a
        # failed job's step be undone afterwards, outside the command.
        self.via_idle = False
        self.last_job_end = 0.0
        self.last_changed = False      # did the last finished job change the scene
        self._quiet = None             # cached wait, reset by a changing job
        self._held = None              # (job, result, step) awaiting rollback
        self._after_idle = None        # (command, not_before)
        # Hooks set by the kit (steps.py, ops_app.py); None in plain tests.
        self.record_step = None        # (job, empty) -> step number or None
        self.undo_failed = None        # (step) -> "undone" / "not_ours" / ...
        self.largest_points = None     # () -> point count of the largest mesh

    def start(self):
        for strategy in (IdleStrategy(), ManualStrategy()):
            if strategy.start(self):
                self._strategy = strategy
                self.strategy_name = strategy.name
                if strategy.name == "manual":
                    self._log(
                        "mcp_bridge: idle scheduling unavailable on this Modo "
                        "build -- falling back to manual pumping. Run "
                        "'mcpBridge.pump' (bind it to a key or form) to "
                        "process queued requests."
                    )
                return True
        return False

    def stop(self):
        held, self._held = self._held, None
        if held is not None:
            held[0].complete(held[1])
        if self._strategy:
            self._strategy.stop()
            self._strategy = None
        # Unblock anything still waiting so listener threads don't hang.
        for job in self.queue.drain():
            job.complete({"ok": False, "error": {
                "type": "BridgeStopped",
                "message": "bridge stopped before this request ran",
                "traceback": "", "event_log": [], "hint": "",
            }})

    def submit(self, request, timeout_s):
        """Called from the listener thread. Blocks until the main thread is done.

        Returns (result, timeout_info). timeout_info is None on success, else
        a dict: {"started": False} when the job never ran and has been
        dropped (safe to retry), {"started": True, ...} when it is still
        running inside Modo (retrying would run it twice).
        """
        job = Job(request)
        self.queue.put(job)
        if job.wait(timeout_s):
            return job.result, None
        if job.abandon():
            return None, {"started": False, "busy_with": self.current_op()}
        if job.wait(0.05):  # finished in the meantime
            return job.result, None
        return None, {"started": True,
                      "running_s": round(time.time() - job.started_at, 1)}

    def after_idle(self, command, delay_s=0.5):
        """Run a Modo command from the idle callback once the queue is empty
        and delay_s has passed -- for app.restart, which must come after the
        answer has gone out and outside any command."""
        self._after_idle = (command, time.time() + delay_s)

    def run_after_idle(self):
        pending = self._after_idle
        if pending is None or time.time() < pending[1]:
            return
        self._after_idle = None
        try:
            import lx
            # No '!!': it could answer a "save changes?" dialog with its
            # default. If such a dialog appears, the server reports a Modo
            # that does not quit.
            lx.eval(pending[0])
        except Exception as exc:
            self._log("mcp_bridge: %s failed: %s" % (pending[0], exc))

    def quiet_needed(self):
        """Seconds without a job before Modo has drawn the latest state.

        From modo-tools' measurements on 17.1: gl.snapshot returns the last
        frame Modo drew, and Modo draws only when no job has run for a
        moment -- straight after an edit the shot was the old frame 10 of 10
        times, after 0.05 s the new one. After an edit of a large mesh it
        draws later still, about 5 microseconds a point. So 0.1 s always, and
        after a changing job 5 us a point of the largest mesh, at most 5 s.
        """
        if not self.last_changed:
            return 0.1
        if self._quiet is None:
            points = 0
            if self.largest_points is not None:
                try:
                    points = int(self.largest_points())
                except Exception:
                    points = 0
            self._quiet = max(0.1, min(5.0, points * 5e-6))
        return self._quiet

    def finish_held(self):
        """Undo a failed job's half-done step, then answer its caller.

        Called from the idle callback after mcpBridge.exec has returned --
        app.undo is refused inside the command."""
        held, self._held = self._held, None
        if held is None:
            return
        job, result, step = held
        outcome = None
        if self.undo_failed is not None:
            try:
                outcome = self.undo_failed(step)
            except Exception as exc:
                outcome = "failed: %s" % exc
        error = result.get("error") or {}
        if outcome == "undone":
            error["rolled_back"] = True
            error["message"] = (error.get("message", "") +
                                " -- the call's partial changes were undone")
        elif outcome is not None:
            error["rolled_back"] = False
            error["rollback_note"] = (
                "the call's partial changes were NOT undone (%s)" % outcome)
        result["error"] = error
        job.complete(result)

    def current_op(self):
        """(op name, seconds running) of the job on the main thread, or None."""
        job = self._current
        if job is None or job.started_at is None:
            return None
        return {"op": job.request.get("op"),
                "running_s": round(time.time() - job.started_at, 1)}

    def run_pending(self, max_jobs=None):
        """Main thread only. Executes queued jobs in order.

        Re-entrant calls return 0 immediately -- see self._busy.
        """
        if self._busy:
            return 0
        self._busy = True
        try:
            return self._run(max_jobs)
        finally:
            self._busy = False

    def is_busy(self):
        return self._busy

    def _run(self, max_jobs):
        jobs = self.queue.take(max_jobs)
        self.jobs_taken += len(jobs)
        for job in jobs:
            if not job.claim():
                continue  # its caller timed out before it started: dropped
            self._current = job
            op = job.request.get("op")
            self.last_op = op
            self.jobs_run += 1
            # A step of its own (rollback, undo_step in the answer) only for
            # jobs that edit, run inside mcpBridge.exec.
            changing = (self.command_context and op not in _READ_ONLY_OPS
                        and op not in _IDLE_OPS and op not in _QUIET_OPS)
            step = None
            # Every job run through mcpBridge.exec leaves an undo entry, a
            # screenshot too. A screenshot's marker is flagged empty, so
            # undo steps over it instead of mistaking it for the user's.
            if (self.command_context and op not in _READ_ONLY_OPS
                    and op not in _IDLE_OPS and self.record_step is not None):
                try:
                    step = self.record_step(job, not changing)
                except Exception:
                    step = None
            try:
                result = self._dispatch(job.request)
            except Exception as exc:  # dispatch must not kill the pump
                from . import errors
                err_type, message, tb = errors.format_exception(exc)
                result = {
                    "id": job.request.get("id"),
                    "ok": False,
                    "error": {
                        "type": err_type, "message": message, "traceback": tb,
                        "event_log": [],
                        "hint": errors.hint_for(err_type, message),
                    },
                    "stdout": "", "duration_ms": 0,
                }
            self._current = None
            self.last_job_end = time.time()
            if op not in _READ_ONLY_OPS and op not in _QUIET_OPS:
                # An edit, an undo or a rollback: Modo has to draw anew.
                self.last_changed = True
                self._quiet = None
            elif op in _QUIET_OPS:
                self.last_changed = False
            if step is not None and changing and isinstance(result, dict):
                result["undo_step"] = step
            payload = job.request.get("payload") or {}
            if (changing and self.via_idle and step is not None
                    and isinstance(result, dict) and not result.get("ok")
                    and op in _ROLLBACK_OPS
                    and payload.get("rollback_on_error", True)):
                # Answered after the command returns, once the step is undone.
                self._held = (job, result, step)
                continue
            job.complete(result)
        return len(jobs)
