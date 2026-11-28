"""Undo of the assistant's own work, UI screenshots, redraw wait, restart.

The fake keeps an undo stack the way Modo 17.1 does as far as the bridge can
tell (verified 2026-11-16): mcpBridge.exec is one step, undo objects recorded
during it belong to it, app.undo / app.redo are refused while a command runs
and otherwise reverse / restore the top step.
"""

import asyncio
import os
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(ROOT / "kit" / "mcp_bridge" / "Scripts" / "python_modules"))

import fakemodo  # noqa: E402
FAKE = fakemodo.install()
fakemodo.build_demo_scene(FAKE.scene)

from mcpbridge import dispatch, ops_app, pump as pump_mod, steps as steps_mod  # noqa: E402
from modo_mcp import restart as restart_mod  # noqa: E402
REAL_ALIVE = restart_mod.alive

PASSED, FAILED = [], []
engine = FAKE.engine
lx = FAKE.lx


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name
          + (f"   {detail}" if detail and not condition else ""))


# -- an idle-driven pump wired like the kit does it ------------------------

book = steps_mod.Steps()
the_pump = pump_mod.MainThreadPump(dispatch.dispatch)
the_pump.record_step = lambda job, empty=False: book.record({
    "op": job.request.get("op"), "id": job.request.get("id"),
    "purpose": (job.request.get("payload") or {}).get("purpose", "")},
    empty=empty)
the_pump.undo_failed = book.undo_step
points = {"n": 0}
the_pump.largest_points = lambda: points["n"]
strategy = pump_mod.IdleStrategy()
strategy._pump = the_pump
strategy._lx = lx
strategy._stopped = False


def run_exec():
    the_pump.command_context = True
    the_pump.run_pending(max_jobs=1)


engine.executors = {"mcpBridge.exec": run_exec, "mcpBridge.execRead": run_exec}

bridge_obj = types.SimpleNamespace(pump=the_pump, steps=book)
import mcpbridge  # noqa: E402
mcpbridge.get_bridge = lambda: bridge_obj


def call(op, payload=None, ticks=200, tick_s=0.0):
    """Queue a request and drive idle ticks until it is answered."""
    job = pump_mod.Job({"id": "t-%s" % op, "op": op, "payload": payload or {}})
    the_pump.queue.put(job)
    for _ in range(ticks):
        strategy._fire_once()
        if job.done.is_set():
            return job.result
        if tick_s:
            time.sleep(tick_s)
    return None


def scene_edit(name):
    return call("run_python", {"code": "RESULT = %r" % name,
                               "purpose": "make " + name})


print("\n== every changing call is one step with a marker ==")
before = len(engine.undo_steps)
result = scene_edit("a")
check("call answered", result and result.get("ok"), str(result))
check("one undo step", len(engine.undo_steps) == before + 1)
check("answer names its step", result.get("undo_step") == book.last, str(result))
read = call("scene_summary")
check("a read makes no marker", read.get("ok") and "undo_step" not in read
      and book.last == result["undo_step"])

print("\n== undo_last ==")
result = call("undo_last")
check("undo_last runs outside the command", result.get("ok"), str(result))
check("the bridge's step was undone",
      result["result"]["undone"] is True and engine.undo_steps[-1]["reversed"],
      str(result))
check("answer says which call", result["result"]["call"].get("purpose") == "make a")

scene_edit("b")
engine.user_edit()   # the user changes something by hand
result = call("undo_last")
check("a user step on top is not undone", result["result"]["undone"] is False
      and "not the bridge's" in result["result"]["reason"], str(result))
check("the user's step was put back at once",
      engine.undo_steps[-1]["owner"] == "user"
      and engine.undo_steps[-1]["reversed"] is False)
check("the bridge's step below stays", engine.undo_steps[-2]["reversed"] is False)

print("\n== actions ==")
engine.undo_steps.clear()
check("begin", call("begin", {"label": "table"})["result"]["ok"])
for name in ("t1", "t2", "t3"):
    scene_edit(name)
result = call("rollback")["result"]
check("rollback undoes every step of the action",
      result["undone"] == 3 and result["ok"], str(result))
check("all three steps reversed",
      all(s["reversed"] for s in engine.undo_steps if s["owner"] == "bridge"))

engine.undo_steps.clear()
call("begin", {"label": "chairs"})
scene_edit("c1")
scene_edit("c2")
engine.user_edit()
result = call("rollback")["result"]
check("rollback stops at a user step", result["undone"] == 0 and not result["ok"]
      and "not the bridge's" in result["reason"], str(result))
check("and leaves the user's step in place",
      engine.undo_steps[-1]["owner"] == "user"
      and not engine.undo_steps[-1]["reversed"])

call("begin", {"label": "x"})
scene_edit("x1")
result = call("commit")["result"]
check("commit keeps the steps", result["ok"] and result["steps"] == 1, str(result))
check("rollback without an action says so",
      call("rollback")["result"]["ok"] is False)

print("\n== a failing call is undone before it answers ==")
engine.undo_steps.clear()
result = call("run_python", {"code": "made = 'half'\n"
                                     "raise ValueError('boom')",
                             "purpose": "half done"})
check("the call failed", result and not result.get("ok"), str(result))
check("its step was undone", engine.undo_steps[-1]["reversed"] is True)
check("the answer says so", result["error"].get("rolled_back") is True
      and "undone" in result["error"]["message"], str(result.get("error")))
result = call("run_python", {"code": "raise ValueError('keep')",
                             "rollback_on_error": False})
check("rollback_on_error false keeps the step",
      engine.undo_steps[-1]["reversed"] is False
      and "rolled_back" not in result["error"], str(result.get("error")))

print("\n== screenshots wait until Modo has drawn ==")
captured = []
saved_capture = dispatch.OPS["capture_viewport"]
dispatch.OPS["capture_viewport"] = lambda payload: captured.append(time.time()) or {}
points["n"] = 100000           # 0.5 s at 5 us a point
scene_edit("big")
edited_at = the_pump.last_job_end
call("capture_viewport", {}, ticks=2000, tick_s=0.001)
check("the shot waited for the redraw after an edit",
      captured and captured[0] - edited_at >= 0.45,
      str(captured[0] - edited_at if captured else None))
start = the_pump.last_job_end
call("capture_viewport", {}, ticks=2000, tick_s=0.001)
check("a second shot without an edit waits only briefly",
      len(captured) == 2 and 0.09 <= captured[1] - start < 0.4,
      str(captured[1] - start if len(captured) > 1 else None))
dispatch.OPS["capture_viewport"] = saved_capture
points["n"] = 0

print("\n== review fixes ==")
# A screenshot through mcpBridge.exec leaves an empty undo entry on top.
saved_capture = dispatch.OPS["capture_viewport"]
dispatch.OPS["capture_viewport"] = lambda payload: {}
engine.undo_steps.clear()
scene_edit("before shot")
call("capture_viewport", {}, ticks=2000, tick_s=0.001)
result = call("undo_last")["result"]
check("undo_last steps over a screenshot's empty entry",
      result["undone"] is True and result["call"].get("purpose") == "make before shot",
      str(result))
dispatch.OPS["capture_viewport"] = saved_capture

# A step already undone by the user is not undone a second time.
engine.undo_steps.clear()
step = scene_edit("u")["undo_step"]
engine.user_edit()
engine.undo_steps[-2]["reversed"] = True      # pretend Modo reverted it
for marker in engine.undo_steps[-2]["markers"]:
    marker.undo_Reverse()
outcome = book.undo_step(step)
check("undo_step refuses a step that is not in effect",
      outcome.startswith("failed") and not engine.undo_steps[-1]["reversed"],
      outcome)

# A dropped job is not a sign of a stale kit.
the_pump.command_context = True
dropped = pump_mod.Job({"id": "gone", "op": "run_python", "payload": {}})
dropped.abandon()
the_pump.queue.put(dropped)
the_pump.queue.put(pump_mod.Job({"id": "next", "op": "run_python",
                                 "payload": {"code": "RESULT = 1"}}))
strategy._fire_once()
check("a dropped job does not switch to running jobs outside a command",
      the_pump.command_context is True and the_pump.queue.pending() == 1)
call("scene_summary")  # drain

# sys.exit() in agent code answers and is rolled back like any failure.
engine.undo_steps.clear()
result = call("run_python", {"code": "import sys\nsys.exit(3)"})
check("sys.exit() is answered as an error", result and not result.get("ok")
      and result["error"]["type"] == "SystemExit", str(result))
check("and its step is undone", engine.undo_steps[-1]["reversed"] is True)

print("\n== UI screenshots ==")


class _Pixmap:
    def __init__(self, w, h, ratio=2.0):
        self._w, self._h, self._ratio = w, h, ratio

    def isNull(self):
        return False

    def width(self):
        return self._w

    def height(self):
        return self._h

    def devicePixelRatio(self):
        return self._ratio

    def scaled(self, w, h, *flags):
        factor = min(w / self._w, h / self._h)
        return _Pixmap(int(self._w * factor), int(self._h * factor), self._ratio)

    def save(self, path, fmt):
        with open(path, "wb") as handle:
            handle.write(b"\x89PNG\r\n\x1a\n")
        return True


class _Rect:
    def __init__(self, w, h):
        self._w, self._h = w, h

    def width(self):
        return self._w

    def height(self):
        return self._h


class _Widget:
    def __init__(self, title, w, h):
        self._title, self._w, self._h = title, w, h
        self.grabbed = []

    def isVisible(self):
        return True

    def width(self):
        return self._w

    def height(self):
        return self._h

    def windowTitle(self):
        return self._title

    def objectName(self):
        return ""

    def geometry(self):
        return _Rect(self._w, self._h)

    def grab(self, rect=None):
        self.grabbed.append(rect)
        if rect is not None:
            return _Pixmap(rect.w * 2, rect.h * 2)
        return _Pixmap(self._w * 2, self._h * 2)


class _QRect:
    def __init__(self, x, y, w, h):
        self.x, self.y, self.w, self.h = x, y, w, h


main = _Widget("Untitled* - Modo17.1v1", 1728, 1004)
panel = _Widget("Floating", 400, 300)
tiny = _Widget("", 10, 10)
app = types.SimpleNamespace(topLevelWidgets=lambda: [panel, tiny, main])
pyside = types.ModuleType("PySide6")
pyside.QtWidgets = types.SimpleNamespace(
    QApplication=types.SimpleNamespace(instance=lambda: app))
pyside.QtCore = types.SimpleNamespace(
    QRect=_QRect, Qt=types.SimpleNamespace(KeepAspectRatio=1,
                                           SmoothTransformation=1))
sys.modules["PySide6"] = pyside

result = call("capture_ui", {"target": "main"}, ticks=2000, tick_s=0.001)
shots = result["result"]["shots"] if result and result.get("ok") else []
check("main window captured", len(shots) == 1
      and shots[0]["title"].startswith("Untitled*"), str(result))
check("scaled to max_size", shots and max(shots[0]["pixels"]) == 1600,
      str(shots))
check("file written", shots and os.path.isfile(shots[0]["image_path"]))
result = call("capture_ui", {"target": "windows"}, ticks=2000, tick_s=0.001)
check("windows: main and floating panel, not the 10 px one",
      result.get("ok") and len(result["result"]["shots"]) == 2, str(result))
result = call("capture_ui", {"region": [0, 0, 300, 200]}, ticks=2000,
              tick_s=0.001)
check("region crops the main window",
      result.get("ok") and main.grabbed[-1] is not None
      and result["result"]["shots"][0]["pixels"] == [600, 400], str(result))
check("capturing the UI makes no undo step",
      "undo_step" not in result)

print("\n== restart ==")
engine.restarted = 0
result = call("restart_info")
check("restart_info names the unsaved scene",
      result.get("ok") and "Untitled" in result["result"]["unsaved"], str(result))
result = call("restart")
check("restart refuses with unsaved changes",
      not result.get("ok") and result["error"]["type"] == "UnsavedChanges",
      str(result.get("error")))
main._title = "Untitled - Modo17.1v1"
result = call("restart")
check("restart is scheduled, answered first", result.get("ok")
      and result["result"]["restarting"] and engine.restarted == 0, str(result))
for _ in range(100):
    strategy._fire_once()
    time.sleep(0.01)
check("app.restart runs from the idle callback afterwards",
      engine.restarted == 1, str(engine.restarted))


# -- the server side -------------------------------------------------------

print("\n== server restart flow ==")
check("macOS relaunches the app bundle", restart_mod.launch_command(
    "/Applications/Modo17.1v1.app/Contents/MacOS/Modo17.1v1")[-1]
    == "/Applications/Modo17.1v1.app" or sys.platform != "darwin")


class FakeBridge:
    def __init__(self, pids):
        self._pids = list(pids)
        self.server_info = {}
        self._lock = asyncio.Lock()

    async def _ensure(self):
        if not self._pids:
            raise OSError("refused")
        self.server_info = {"pid": self._pids.pop(0)}

    async def close(self):
        pass


def fake_call(info, restart_ok=True):
    calls = []

    async def _call(op, payload=None, timeout_ms=15000):
        calls.append(op)
        if op == "restart_info":
            return True, info, ""
        if op == "restart":
            return (True, {"restarting": True}, "") if restart_ok else \
                (False, "UnsavedChanges", "")
        return False, "?", ""
    return _call, calls


async def run_restart(info, discard=False, pids=(), alive_seq=(False,)):
    alive_values = list(alive_seq)
    restart_mod.alive = lambda pid: alive_values.pop(0) if alive_values else False
    ended, launched = [], []
    restart_mod.terminate = lambda pid, grace_s=10.0: ended.append(pid) or True
    restart_mod.launch = lambda exe, extra=None: launched.append(exe)
    call_fn, calls = fake_call(info)
    text = await restart_mod.restart(FakeBridge(pids), call_fn, discard, 5)
    return text, calls, ended, launched


FAKE_MODO = "/bin/sh"  # any file that exists and is not a Python
base = {"pid": 100, "executable": FAKE_MODO, "unsaved": [],
        "autostart": True}
text, calls, ended, launched = asyncio.run(run_restart(base, pids=[100, 200]))
check("clean scene: Modo restarts itself", "restart" in calls and not ended
      and "back (pid 200)" in text, text)
text, calls, *_ = asyncio.run(run_restart(dict(base, unsaved=["Untitled"])))
check("unsaved changes refused without consent", "restart" not in calls
      and "Not restarted" in text and "Untitled" in text, text)
text, calls, *_ = asyncio.run(run_restart(dict(base, autostart=False)))
check("refused when the bridge would not come back",
      "restart" not in calls and "autostart" in text, text)
text, calls, ended, launched = asyncio.run(run_restart(
    dict(base, unsaved=["Untitled"]), discard=True, pids=[300]))
check("discard: ended and started again by the server",
      ended == [100] and launched == [FAKE_MODO] and "restart" not in calls
      and "back (pid 300)" in text, text)
text, *_ = asyncio.run(run_restart(base, pids=[], alive_seq=[True] * 400))
check("an old Modo that does not quit is reported, not killed",
      "still running" in text, text)
text, *_ = asyncio.run(run_restart(base, pids=[100, 100]))
check("no new bridge in time is reported", "did not answer" in text, text)
text, calls, ended, launched = asyncio.run(run_restart(dict(base, pid=0),
                                                       discard=True))
check("no pid: nothing is signalled", not ended and "process id" in text, text)
text, calls, ended, launched = asyncio.run(run_restart(
    dict(base, unsaved=["U"], executable="/usr/bin/python3"), discard=True))
check("a Python executable is never started as Modo",
      not ended and not launched and "unknown" in text, text)
check("pid 0 is never alive", REAL_ALIVE(0) is False)
check("this process is alive", REAL_ALIVE(os.getpid()) is True)

print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
if FAILED:
    for name in FAILED:
        print("  FAILED:", name)
    sys.exit(1)
