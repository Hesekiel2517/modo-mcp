# python
"""Undo for the assistant's own work: one call, a failed call, or an action.

The approach comes from modo-tools (github.com/scoomboot/agentic-tools, MIT),
which found it on Modo 17.1; the code here is ours. Verified again on our side
(macOS, Modo 17.1v1, 2026-11-16):

  * app.undo is refused inside a script or command ("cannot be used inside a
    script or another command"), but runs from the bridge's idle callback,
    which is outside any command.
  * An undo object recorded with lx.service.Undo().Record() inside the
    mcpBridge.exec command belongs to that command's undo step: undoing the
    step calls the object's undo_Reverse, redoing it undo_Forward.

So every changing job records a marker that changes nothing and only notes
"step N reversed" or "forward". To undo a step of ours, the idle callback
runs app.undo and then checks that our marker was the one reversed. If it
was not, the step on top was the user's (they edited something since), and
it is redone at once -- the user's work is never left undone.

Per modo-tools' probes: Ctrl+Z / app.undo step over the read-only
mcpBridge.execRead entries, a command block around a job loses channel
set() calls to undo (so no block is opened), and nothing should be read
between an undo and the redo that puts the user's step back.

Main thread only: Modo calls the markers there, jobs and idle visits run
there.
"""

import time

KEEP = 500          # markers kept, newest last
MAX_EMPTY = 20      # empty entries (screenshots) undo may step over at once
FORWARD = "forward"
REVERSED = "reversed"


def _marker_class():
    import lxifc

    class _Marker(lxifc.Undo):
        def __init__(self, book, step):
            self._book = book
            self._step = step

        def undo_Forward(self):
            self._book._set(self._step, FORWARD)

        def undo_Reverse(self):
            self._book._set(self._step, REVERSED)

    return _Marker


class Steps(object):
    """The bridge's undo markers, by step number."""

    def __init__(self):
        self.last = 0
        self._state = {}
        self._objects = {}       # kept alive while Modo holds them
        self._about = {}
        self._empty = set()      # steps of jobs that change nothing (screenshots)
        self._changed = None     # markers reversed / restored during one undo
        self._cls = None
        self.action = None       # the open action: {"label", "steps", "since"}

    # -- recording (inside mcpBridge.exec) ----------------------------------

    def record(self, about, empty=False):
        """Record a marker in the running command's undo step. Returns its
        step number, or None if Modo's undo system is not recording.
        empty: the job changes nothing (a screenshot run through
        mcpBridge.exec still leaves an undo entry); undo steps over it."""
        import lx
        try:
            service = lx.service.Undo()
            if service.State() != 1:   # 1: active (verified); else invalid/suspended
                return None
            if self._cls is None:
                self._cls = _marker_class()
            self.last += 1
            step = self.last
            marker = self._cls(self, step)
            service.Record(marker)
        except Exception:
            return None
        self._objects[step] = marker
        self._state[step] = FORWARD
        if empty:
            self._empty.add(step)
            return step
        self._about[step] = dict(about, at=time.strftime("%H:%M:%S"))
        if self.action is not None:
            self.action["steps"].append(step)
        for old in sorted(self._state)[:-KEEP]:
            self._state.pop(old, None)
            self._objects.pop(old, None)
            self._about.pop(old, None)
            self._empty.discard(old)
        return step

    def _set(self, step, state):
        if step in self._state:
            self._state[step] = state
            if self._changed is not None:
                self._changed.append(step)

    def state(self, step):
        return self._state.get(step)

    def about(self, step):
        return self._about.get(step, {})

    def newest_forward(self, steps=None):
        candidates = steps if steps is not None else self._state.keys()
        forward = [s for s in candidates if self._state.get(s) == FORWARD
                   and s not in self._empty]
        return max(forward) if forward else None

    # -- undoing (idle callback only, never inside a command) ---------------

    def undo_step(self, step):
        """Undo Modo's top step(s) until `step` is reversed. Returns
        "undone", "not_ours" (the top step was someone else's; redone at
        once) or "failed: <reason>".

        Steps over the bridge's own empty entries (screenshots). Stops at
        anything else: a step whose undo reverses none of the bridge's
        markers is the user's and is put straight back, reading nothing in
        between.
        """
        import lx
        if self._state.get(step) != FORWARD:
            return "failed: step %s is not in effect (already undone)" % step
        for _ in range(MAX_EMPTY + 1):
            self._changed = []
            try:
                lx.eval("!!app.undo")
            except Exception as exc:
                # Includes an empty undo list: then nothing was undone, so
                # nothing must be redone either.
                self._changed = None
                return "failed: %s" % exc
            changed, self._changed = self._changed, None
            if self._state.get(step) == REVERSED:
                return "undone"
            if changed and all(s in self._empty for s in changed):
                continue    # a screenshot's entry: step over it
            try:
                lx.eval("!!app.redo")
            except Exception as exc:
                return ("failed: undid a step that was not the bridge's and "
                        "could not redo it (%s) -- press Cmd/Ctrl+Shift+Z"
                        % exc)
            return "not_ours"
        return "failed: too many empty entries on top"

    def undo_last(self):
        step = self.newest_forward()
        if step is None:
            return {"undone": False,
                    "reason": "no step of the bridge is left to undo"}
        outcome = self.undo_step(step)
        result = {"undone": outcome == "undone", "step": step,
                  "call": self.about(step)}
        if outcome == "not_ours":
            result["reason"] = ("the newest undo step is not the bridge's -- "
                                "something was changed in Modo since; nothing "
                                "was undone. Undo by hand (Cmd/Ctrl+Z) if "
                                "that is what is wanted.")
        elif outcome != "undone":
            result["reason"] = outcome
        return result

    # -- actions -------------------------------------------------------------

    def begin(self, label):
        if self.action is not None:
            return {"ok": False, "reason": "action %r is still open; commit or "
                    "roll it back first" % self.action["label"]}
        self.action = {"label": label or "action", "steps": [],
                       "since": time.strftime("%H:%M:%S")}
        return {"ok": True, "label": self.action["label"]}

    def commit(self):
        action, self.action = self.action, None
        if action is None:
            return {"ok": False, "reason": "no action is open"}
        return {"ok": True, "label": action["label"],
                "steps": len(action["steps"])}

    def rollback(self):
        action, self.action = self.action, None
        if action is None:
            return {"ok": False, "reason": "no action is open"}
        steps = list(action["steps"])
        undone, stopped = 0, None
        for _ in range(len(steps) + 1):
            step = self.newest_forward(steps)
            if step is None:
                break
            outcome = self.undo_step(step)
            if outcome == "undone":
                undone += 1
                continue
            stopped = outcome
            break
        left = [s for s in steps if self._state.get(s) == FORWARD]
        result = {"ok": not left, "label": action["label"],
                  "undone": undone, "steps": len(steps)}
        if stopped == "not_ours":
            result["reason"] = ("stopped: the newest undo step is not the "
                                "bridge's -- something was changed in Modo "
                                "during the action. %d step(s) of the action "
                                "remain." % len(left))
        elif stopped:
            result["reason"] = stopped
        return result

    def status(self):
        return {"last_step": self.last,
                "forward_steps": sum(1 for s in self._state.values()
                                     if s == FORWARD),
                "action": None if self.action is None else {
                    "label": self.action["label"],
                    "steps": len(self.action["steps"]),
                    "since": self.action["since"]}}
