"""Hang watchdog: sample classification and bridge integration.

The deadlock samples follow the thread pattern in the three macOS hang
reports from 2026-10-03: main thread in liblxPython3 -> Modo internals ->
__psynch_mutexwait, plus another thread in PyEval_AcquireThread.
"""

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))

from modo_mcp import watchdog  # noqa: E402
from modo_mcp.bridge import BridgeError, ModoBridge  # noqa: E402

PASSED, FAILED = [], []


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name
          + (f"   {detail}" if detail and not condition else ""))


def sample(main_frames, others=()):
    lines = ["Analysis of sampling Modo17.1v1 (pid 69065) every 1 millisecond",
             "", "Call graph:",
             "    2456 Thread_100   DispatchQueue_1: com.apple.main-thread  (serial)"]
    lines += [f"    + 2456 {f}" for f in main_frames]
    for index, (name, frames) in enumerate(others):
        lines.append(f"    2456 Thread_{200 + index}: {name}")
        lines += [f"    + 2456 {f}" for f in frames]
    lines += ["", "Total number in stack (recursive counted multiple, when >=5):",
              "        5       __psynch_mutexwait  (in libsystem_kernel.dylib)",
              "", "Binary Images:"]
    return "\n".join(lines)


DEADLOCK_MAIN = [
    "QCoreApplication::notifyInternal2  (in QtCore)",
    "PyObject_Call  (in liblxPython3.dylib)",
    "_PyEval_EvalFrameDefault  (in Python)",
    "lx_eval  (in liblxPython3.dylib)",
    "CommandService::Execute  (in Modo17.1v1)",
    "_pthread_mutex_firstfit_lock_slow  (in libsystem_pthread.dylib)",
    "__psynch_mutexwait  (in libsystem_kernel.dylib)",
]
GIL_WAITER = [
    "thread_start  (in libsystem_pthread.dylib)",
    "MeshOpEval  (in liblxPython3.dylib)",
    "PyEval_AcquireThread  (in Python)",
    "__psynch_cvwait  (in libsystem_kernel.dylib)",
]

print("\n== classification ==")
for label, worker in (("EvalStack Purger", GIL_WAITER),
                      ("View Object Stack", GIL_WAITER)):
    kind, waiters = watchdog.classify(watchdog.parse_sample(
        sample(DEADLOCK_MAIN, [(label, worker)])))
    check(f"deadlock with {label}", kind == "gil_deadlock", kind)
    check(f"names the waiting thread ({label})", label in waiters, str(waiters))

kind, _ = watchdog.classify(watchdog.parse_sample(sample(
    ["NSApplication run", "-[NSApplication runModalForWindow:]  (in AppKit)",
     "mach_msg2_trap  (in libsystem_kernel.dylib)"])))
check("modal dialog recognised", kind == "modal_dialog", kind)

kind, _ = watchdog.classify(watchdog.parse_sample(sample(
    ["PyObject_Call  (in liblxPython3.dylib)", "_PyEval_EvalFrameDefault  (in Python)",
     "list_append  (in Python)"])))
check("long Python operation is not a deadlock", kind == "busy_python", kind)

# The decisive false-positive guard: a mutex wait alone, or a GIL waiter
# alone, is normal. Only the pair is a deadlock.
kind, _ = watchdog.classify(watchdog.parse_sample(sample(DEADLOCK_MAIN)))
check("mutex wait without a GIL waiter is not a deadlock",
      kind != "gil_deadlock", kind)
kind, _ = watchdog.classify(watchdog.parse_sample(sample(
    ["NSApplication run", "CFRunLoopRunSpecific  (in CoreFoundation)"],
    [("View Object Stack", GIL_WAITER)])))
check("idle main thread with a GIL waiter is not a deadlock",
      kind != "gil_deadlock", kind)
check("empty sample is unknown",
      watchdog.classify(watchdog.parse_sample(""))[0] == "unknown")

summary = watchdog._summary("gil_deadlock", 69065, ["EvalStack Purger"],
                            "run_command scene.new")
check("summary says Modo will not recover", "will not recover" in summary)
check("summary names the trigger", "scene.new" in summary)
check("summary gives the kill command", "kill 69065" in summary)


print("\n== bridge integration ==")


async def silent_kit(reader, writer):
    """A kit that completes the handshake, then never answers again."""
    line = await reader.readline()
    request = json.loads(line)
    writer.write((json.dumps({"id": request["id"], "ok": True, "result": {
        "protocol_version": 1, "pump": "idle"}}) + "\n").encode())
    await writer.drain()
    # Never answer; end only when the client gives up and disconnects.
    await reader.read()
    writer.close()


async def slow_kit(reader, writer):
    """Answers, but only after the watchdog threshold has passed."""
    line = await reader.readline()
    request = json.loads(line)
    writer.write((json.dumps({"id": request["id"], "ok": True, "result": {
        "protocol_version": 1, "pump": "idle"}}) + "\n").encode())
    await writer.drain()
    line = await reader.readline()
    request = json.loads(line)
    await asyncio.sleep(0.6)
    writer.write((json.dumps({"id": request["id"], "ok": True,
                              "result": {"done": True}}) + "\n").encode())
    await writer.drain()
    await reader.read()
    writer.close()


async def run(handler, port, diagnosis, op, payload, timeout_ms):
    server = await asyncio.start_server(handler, "127.0.0.1", port)
    seen = {}

    async def fake_diagnose(port_arg, context="", seconds=2):
        seen["context"] = context
        return diagnosis

    original = watchdog.diagnose
    watchdog.diagnose = fake_diagnose
    try:
        bridge = ModoBridge(port=port)
        bridge.watchdog_s = 0.3
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            result = await bridge.call(op, payload, timeout_ms=timeout_ms)
            outcome = ("ok", result)
        except BridgeError as exc:
            outcome = ("error", str(exc))
        elapsed = loop.time() - started
        await bridge.close()
        return outcome, elapsed, seen
    finally:
        watchdog.diagnose = original
        server.close()
        await server.wait_closed()


deadlock = watchdog.Diagnosis(
    "gil_deadlock", watchdog._summary("gil_deadlock", 4242, ["EvalStack Purger"],
                                      "run_command scene.new"), pid=4242)
outcome, elapsed, seen = asyncio.run(run(
    silent_kit, 15731, deadlock, "run_command", {"command": "scene.new"}, 20000))
check("deadlock aborts the call", outcome[0] == "error", str(outcome))
check("abort is fast, not the full timeout", elapsed < 3, f"{elapsed:.1f}s")
check("error explains the deadlock", "will not recover" in outcome[1], outcome[1])
check("watchdog received the trigger", "scene.new" in seen.get("context", ""),
      str(seen))

busy = watchdog.Diagnosis("busy_python", "Modo is still executing Python.")
outcome, elapsed, _ = asyncio.run(run(
    slow_kit, 15732, busy, "run_python", {"code": "x = 1"}, 10000))
check("a busy Modo is waited for, not aborted",
      outcome[0] == "ok" and outcome[1].result.get("done"), str(outcome))

print("\n== busy scripts are not deadlocks ==")
# A long script calling into Modo: the main thread passes through a mutex
# wait in a few samples, and mesh-op threads wait for the GIL now and then.
# Same frames as a deadlock, small counts. Reported as "deadlocked" by the
# first watchdog version while Modo kept working (long test runs, Oct 2026).
def counted(main, other):
    lines = ["Analysis of sampling Modo17.1v1 (pid 1) every 1 millisecond", "",
             "Call graph:",
             "    2000 Thread_100   DispatchQueue_1: com.apple.main-thread  (serial)"]
    lines += [f"    + {n} {f}" for n, f in main]
    lines.append("    2000 Thread_200: View Object Stack")
    lines += [f"    + {n} {f}" for n, f in other]
    lines += ["", "Binary Images:"]
    return "\n".join(lines)

busy_main = [(2000, "PyObject_Call  (in liblxPython3.dylib)"),
             (1900, "_PyEval_EvalFrameDefault  (in Python)"),
             (120, "lx_eval  (in liblxPython3.dylib)"),
             (40, "__psynch_mutexwait  (in libsystem_kernel.dylib)")]
busy_other = [(2000, "thread_start  (in libsystem_pthread.dylib)"),
              (300, "PyEval_AcquireThread  (in Python)")]
kind, _ = watchdog.classify(watchdog.parse_sample(counted(busy_main, busy_other)))
check("transient lock waits in a busy script are not a deadlock",
      kind == "busy_python", kind)
stuck_main = busy_main[:3] + [(1990, "__psynch_mutexwait  (in libsystem_kernel.dylib)")]
stuck_main[2] = (1995, "lx_eval  (in liblxPython3.dylib)")
stuck_other = [(2000, "thread_start  (in libsystem_pthread.dylib)"),
               (2000, "PyEval_AcquireThread  (in Python)")]
kind, _ = watchdog.classify(watchdog.parse_sample(counted(stuck_main, stuck_other)))
check("sustained waits on both threads are a deadlock", kind == "gil_deadlock", kind)


async def confirm(sequence):
    calls = iter(sequence)

    async def fake_sample(pid, seconds):
        return next(calls), ["View Object Stack"], "/tmp/x.txt"

    real_sample, real_pid = watchdog._sample_and_classify, watchdog.find_pid
    real_platform, real_which = watchdog.sys.platform, watchdog.shutil.which
    watchdog._sample_and_classify = fake_sample

    async def fake_pid(port):
        return 4242
    watchdog.find_pid = fake_pid
    watchdog.sys.platform = "darwin"
    watchdog.shutil.which = lambda name: "/usr/bin/" + name
    try:
        return await watchdog.diagnose(15678, "op", confirm_after=0.01)
    finally:
        watchdog._sample_and_classify, watchdog.find_pid = real_sample, real_pid
        watchdog.sys.platform, watchdog.shutil.which = real_platform, real_which

d = asyncio.run(confirm(["gil_deadlock", "busy_python"]))
check("a deadlock pattern that clears is reported as busy", d.kind == "busy_python"
      and not d.permanent, d.kind)
d = asyncio.run(confirm(["gil_deadlock", "gil_deadlock"]))
check("a confirmed deadlock is permanent", d.kind == "gil_deadlock" and d.permanent
      and "confirmed" in d.summary, d.summary)

print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
sys.exit(1 if FAILED else 0)
