"""Main-thread pump: re-entrancy, fairness, forensics.

Guards the failure that took Modo down: a long-running job lets Modo service
its event loop, the idle visitor fires again, and run_pending re-enters while
the first job is still executing. Modo commands nested inside one another is a
hard crash, and from the outside it looks like "big calls kill the bridge".
"""

import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "kit" / "mcp_bridge" / "Scripts" / "python_modules"))

import fakemodo  # noqa: E402
fakemodo.install()

from mcpbridge import forensics, pump as pump_mod, undo  # noqa: E402

PASSED, FAILED = [], []


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name
          + (f"   {detail}" if detail and not condition else ""))


print("\n== a long job cannot be re-entered ==")
depth = {"current": 0, "max": 0}
the_pump = None


def slow_dispatch(request):
    depth["current"] += 1
    depth["max"] = max(depth["max"], depth["current"])
    # Stand-in for Modo servicing its event loop mid-operation, which is what
    # fires the idle visitor a second time.
    the_pump.run_pending()
    time.sleep(0.02)
    depth["current"] -= 1
    return {"id": request.get("id"), "ok": True, "result": {}}


the_pump = pump_mod.MainThreadPump(slow_dispatch)
the_pump._strategy = pump_mod.ManualStrategy()
for i in range(3):
    the_pump.queue.put(pump_mod.Job({"id": f"r-{i}", "op": "run_python"}))
the_pump.run_pending()

check("no nested execution", depth["max"] == 1, f"max depth {depth['max']}")
check("all jobs still ran", the_pump.jobs_run == 3, str(the_pump.jobs_run))
check("queue drained", the_pump.queue.pending() == 0)
check("busy flag cleared afterwards", not the_pump.is_busy())

print("\n== one job per tick keeps Modo responsive ==")
ran = []
simple = pump_mod.MainThreadPump(
    lambda req: ran.append(req["id"]) or {"id": req["id"], "ok": True})
simple._strategy = pump_mod.ManualStrategy()
for i in range(5):
    simple.queue.put(pump_mod.Job({"id": f"j-{i}", "op": "run_command"}))
count = simple.run_pending(max_jobs=1)
check("single tick runs exactly one job", count == 1 and len(ran) == 1,
      f"{count}, {ran}")
check("rest stays queued", simple.queue.pending() == 4)
simple.run_pending()
check("later ticks drain the rest", simple.queue.pending() == 0)
check("order preserved", ran == [f"j-{i}" for i in range(5)], str(ran))

print("\n== waiting threads are never left hanging ==")
stuck = pump_mod.MainThreadPump(lambda req: {"id": req["id"], "ok": True})
stuck._strategy = pump_mod.ManualStrategy()
result = {}


def submitter():
    result["value"] = stuck.submit({"id": "x", "op": "scene_summary"}, 3.0)


thread = threading.Thread(target=submitter)
thread.start()
time.sleep(0.05)
stuck.stop()
thread.join(timeout=4)
check("stop() releases a blocked caller", not thread.is_alive())
payload, timed_out = result.get("value", (None, True))
check("caller gets an error, not a timeout", timed_out is None and payload
      and payload.get("ok") is False, str(payload))

print("\n== a request that timed out before it started never runs ==")
late_ran = []
late = pump_mod.MainThreadPump(
    lambda req: late_ran.append(req["id"]) or {"id": req["id"], "ok": True})
late._strategy = pump_mod.ManualStrategy()
payload, info = late.submit({"id": "late-1", "op": "run_command"}, 0.05)
check("caller told it did not start", payload is None and info
      and info.get("started") is False, str(info))
late.run_pending()
check("dropped job is not executed later", late_ran == [], str(late_ran))

print("\n== a request that timed out while running says so ==")
gate = threading.Event()
slow = pump_mod.MainThreadPump(lambda req: gate.wait(2) and {"id": req["id"], "ok": True})
slow._strategy = pump_mod.ManualStrategy()
outcome = {}
caller = threading.Thread(target=lambda: outcome.update(
    value=slow.submit({"id": "slow-1", "op": "run_python"}, 0.3)))
caller.start()
time.sleep(0.05)
runner = threading.Thread(target=slow.run_pending)
runner.start()
caller.join(timeout=3)
payload, info = outcome.get("value", (None, None))
check("caller told it is still running", info and info.get("started") is True,
      str(info))
gate.set()
runner.join(timeout=3)

from mcpbridge import netserver as ns
err = ns._timeout_error("r1", 1000, {"started": False,
                                     "busy_with": {"op": "run_python", "running_s": 70}})
check("NotStarted names the busy op", err["error"]["type"] == "NotStarted"
      and "run_python" in err["error"]["message"], str(err))
err = ns._timeout_error("r1", 1000, {"started": True, "running_s": 61})
check("StillRunning warns against retrying", err["error"]["type"] == "StillRunning"
      and "NOT send it again" in err["error"]["hint"], str(err))

print("\n== a failing dispatch does not kill the pump ==")
def exploding(request):
    raise RuntimeError("boom")

blown = pump_mod.MainThreadPump(exploding)
blown._strategy = pump_mod.ManualStrategy()
job = pump_mod.Job({"id": "e-1", "op": "run_python"})
blown.queue.put(job)
blown.run_pending()
check("error surfaced as a response", job.result is not None
      and job.result.get("ok") is False)
check("pump still usable", not blown.is_busy())

print("\n== undo grouping is never guessed ==")
undo.configure(None, None)
check("off by default", not undo.available())
bracket = undo.UndoBracket()
with bracket:
    pass
check("bracket is a no-op when unconfigured", not bracket.grouped)
undo.configure("app.undoGroupOpen", "app.undoGroupClose")
check("enabled once configured", undo.available())
check("describe reports the pair",
      undo.describe()["open"] == "app.undoGroupOpen")
undo.configure(None, None)

print("\n== forensic log survives to disk ==")
import tempfile
with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp) / "bridge.log"
    forensics.configure(str(path))
    forensics.write("op_start", {"op": "run_python", "id": "r-9"})
    check("log file written", path.is_file())
    entries = forensics.tail(10)
    check("entry recorded", any("run_python" in e for e in entries),
          str(entries))
    check("session line recorded", any("session" in e for e in entries))
    forensics.configure(str(path), enabled=False)
    forensics.write("op_start", {"op": "should_not_appear"})
    check("disabling stops writes",
          not any("should_not_appear" in e for e in path.read_text().splitlines()))

print("\n== jobs are dispatched through a Modo command ==")
# Modo only permits geometry edits inside a command execution context. The idle
# visitor must therefore fire mcpBridge.exec rather than run the job itself --
# doing the work directly is what made mesh edits fail and Modo crash.
fired = []
executed = []

lx = sys.modules["lx"]
engine = lx.engine


def record(name):
    def run():
        fired.append(name)
        executed.append(idle_pump.run_pending(max_jobs=1))
    return run


engine.executors = {"mcpBridge.exec": record("exec"),
                    "mcpBridge.execRead": record("execRead")}

idle_pump = pump_mod.MainThreadPump(
    lambda req: {"id": req["id"], "ok": True, "result": {}})
strategy = pump_mod.IdleStrategy()
strategy._pump = idle_pump
strategy._lx = lx
strategy._stopped = False

idle_pump.queue.put(pump_mod.Job({"id": "w-1", "op": "run_python"}))
strategy._fire_once()
check("mutating op goes through mcpBridge.exec", fired == ["exec"], str(fired))
check("the command actually ran the job", executed == [1], str(executed))

fired.clear()
idle_pump.queue.put(pump_mod.Job({"id": "r-1", "op": "scene_summary"}))
strategy._fire_once()
check("read-only op uses execRead (no undo entry)", fired == ["execRead"],
      str(fired))

fired.clear()
strategy._fire_once()
check("empty queue fires nothing", fired == [], str(fired))

# A command that exists but does nothing: the half-updated-kit case, where
# the queue would otherwise grow forever in silence.
engine.executors = {"mcpBridge.exec": lambda: None}
idle_pump.queue.put(pump_mod.Job({"id": "w-2", "op": "run_command"}))
strategy._fire_once()
check("inert command still gets the job done", idle_pump.queue.pending() == 0)
check("fallback is flagged, not silent", idle_pump.command_context is False)

# And the command missing entirely.
idle_pump.command_context = True
engine.executors = {}
del engine.commands["mcpBridge.exec"]
idle_pump.queue.put(pump_mod.Job({"id": "w-3", "op": "run_command"}))
strategy._fire_once()
check("missing command falls back too", idle_pump.queue.pending() == 0)
check("still flagged", idle_pump.command_context is False)

print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
sys.exit(1 if FAILED else 0)
