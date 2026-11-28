"""Diagnose a Modo that stopped answering.

Runs in the MCP server, outside Modo, so it still works when Modo is frozen.
When a bridge call takes longer than the watchdog threshold, it finds Modo's
process through the bridge's listening port, takes a short stack sample with
macOS `sample`, and classifies what the main thread is doing:

* gil_deadlock -- the bridge's Python waits on a Modo mutex while another
  thread waits for the GIL. Permanent; Modo must be force-quit. Observed three
  times on Modo 17.1 with Python-based mesh operations (qkCableKit) in the
  scene, always the same pair of threads.
* modal_dialog -- the main thread sits in a modal event loop. A dialog is open
  in Modo; dismissing it releases the bridge.
* busy_python -- the main thread is executing Python. Probably just a long
  operation; worth waiting.
* unknown -- none of the above; the sample file is kept for inspection.

Without this, a deadlock surfaced as a silent timeout after minutes.

False positives are worse than none: "deadlocked, force-quit Modo" for a Modo
that is only busy throws work away. The first version matched frames anywhere
in the sampled call graph, and a long script that calls into Modo shows brief
mutex waits on the main thread and mesh-op threads waiting for the GIL (they
always wait while a script holds it) -- the same frames as a deadlock, just
not all the time. In October 2026 long scripted test runs were reported as
"deadlocked" while Modo kept working. Now a deadlock needs the main thread to
sit in the mutex wait for nearly every sample, a GIL waiter that does the
same, and a second sample a few seconds later that still shows it.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field

THREAD_HEADER = re.compile(r"^\s{4}(\d+)\s+(Thread_\d+)(.*)$")
FRAME_COUNT = re.compile(r"^[\s+!:|]*(\d+)\s+(.*)$")
# Share of a thread's samples a frame must account for to count as "stuck".
STUCK_SHARE = 0.9

# Frames that mean "waiting on a Modo-internal lock".
MUTEX_WAIT = ("__psynch_mutexwait", "_pthread_mutex_firstfit_lock_slow")
# Frames that mean "waiting to acquire Python's GIL".
GIL_WAIT = ("PyEval_AcquireThread", "PyEval_RestoreThread", "take_gil",
            "PyGILState_Ensure")
MODAL = ("runModalForWindow", "runModalSession", "QDialog::exec",
         "QEventLoop::exec")
PYTHON = ("liblxPython3", "_PyEval_EvalFrame", "PyEval_EvalCode")


@dataclass
class Thread:
    ident: str
    name: str
    frames: list[str] = field(default_factory=list)
    total: int = 0

    def has(self, needles: tuple[str, ...]) -> bool:
        return any(n in line for line in self.frames for n in needles)

    def stuck_in(self, needles: tuple[str, ...], share: float = STUCK_SHARE) -> bool:
        """True if frames matching `needles` hold nearly all samples.

        A thread that is really blocked shows its wait frame in every sample;
        one that only passes through it shows a small count.
        """
        if self.total <= 0:
            return False
        best = 0
        for line in self.frames:
            if any(n in line for n in needles):
                match = FRAME_COUNT.match(line)
                if match:
                    best = max(best, int(match.group(1)))
        return best >= share * self.total

    @property
    def is_main(self) -> bool:
        return "com.apple.main-thread" in self.name


@dataclass
class Diagnosis:
    kind: str                 # gil_deadlock | modal_dialog | busy_python | unknown | unavailable
    summary: str
    pid: int | None = None
    sample_file: str | None = None
    gil_waiters: list[str] = field(default_factory=list)

    @property
    def permanent(self) -> bool:
        return self.kind == "gil_deadlock"


def parse_sample(text: str) -> list[Thread]:
    """Split a `sample` report's call graph into threads."""
    threads: list[Thread] = []
    in_graph = False
    for line in text.splitlines():
        if line.startswith("Call graph:"):
            in_graph = True
            continue
        if not in_graph:
            continue
        if line.startswith("Total number in stack") or line.startswith("Binary Images"):
            break
        header = THREAD_HEADER.match(line)
        if header:
            name = header.group(3).strip().lstrip(":").strip()
            threads.append(Thread(ident=header.group(2), name=name,
                                  total=int(header.group(1))))
        elif threads and line.strip():
            threads[-1].frames.append(line)
    return threads


def classify(threads: list[Thread]) -> tuple[str, list[str]]:
    """Return (kind, names of threads waiting for the GIL)."""
    if not threads:
        return "unknown", []
    main = next((t for t in threads if t.is_main), threads[0])
    others = [t for t in threads if t is not main]
    waiters = [t.name or t.ident for t in others if t.stuck_in(GIL_WAIT)]

    if main.has(("liblxPython3",)) and main.stuck_in(MUTEX_WAIT) and waiters:
        return "gil_deadlock", waiters
    if main.has(MODAL):
        return "modal_dialog", []
    if main.has(PYTHON):
        return "busy_python", []
    return "unknown", []


async def _run(*argv: str, timeout: float) -> tuple[int, str]:
    process = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(process.communicate(), timeout)
    except asyncio.TimeoutError:
        process.kill()
        return -1, ""
    return process.returncode or 0, out.decode("utf-8", "replace")


async def find_pid(port: int) -> int | None:
    """The process listening on the bridge port is Modo itself."""
    if not shutil.which("lsof"):
        return None
    code, out = await _run("lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t",
                           timeout=5)
    for token in out.split():
        if token.isdigit():
            return int(token)
    return None


async def _sample_and_classify(pid: int, seconds: int):
    path = os.path.join(tempfile.gettempdir(),
                        f"modo_mcp_hang_{pid}_{int(time.time() * 1000)}.txt")
    await _run("sample", str(pid), str(seconds), "-mayDie", "-file", path,
               timeout=seconds + 15)
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            text = handle.read()
    except OSError:
        return "unavailable", [], None
    kind, waiters = classify(parse_sample(text))
    return kind, waiters, path


async def diagnose(port: int, context: str = "", seconds: int = 2,
                   confirm_after: float = 3.0) -> Diagnosis:
    """Sample the Modo process and classify the hang. Never raises."""
    try:
        if sys.platform != "darwin" or not shutil.which("sample"):
            return Diagnosis("unavailable",
                             "Automatic hang diagnosis needs macOS 'sample'.")
        pid = await find_pid(port)
        if pid is None:
            return Diagnosis("unavailable",
                             f"No process is listening on port {port}; Modo "
                             "may have quit or crashed.")

        kind, waiters, path = await _sample_and_classify(pid, seconds)
        if path is None:
            return Diagnosis("unavailable", "Could not sample Modo.", pid=pid)
        if kind == "gil_deadlock":
            # A deadlock is permanent; a busy script only looks like one for
            # a moment. Confirm before telling anyone to force-quit.
            await asyncio.sleep(confirm_after)
            again, waiters2, path2 = await _sample_and_classify(pid, seconds)
            if again != "gil_deadlock":
                kind, waiters = "busy_python", []
                path = path2 or path
            else:
                waiters = waiters2 or waiters
        return Diagnosis(kind, _summary(kind, pid, waiters, context),
                         pid=pid, sample_file=path, gil_waiters=waiters)
    except Exception as exc:  # diagnosis must never make things worse
        return Diagnosis("unavailable", f"Hang diagnosis failed: {exc}")


def _summary(kind: str, pid: int, waiters: list[str], context: str) -> str:
    trigger = f" Trigger: {context}." if context else ""
    if kind == "gil_deadlock":
        who = ", ".join(waiters[:3])
        return (
            "Modo is deadlocked and will not recover (confirmed by two stack "
            "samples a few seconds apart). The bridge's Python is "
            "waiting on a Modo lock while another thread "
            f"({who}) waits for Python's GIL -- the known GIL deadlock with "
            "Python-based mesh operations in the scene." + trigger +
            f" Force-quit Modo (kill {pid}), restart it, run mcpBridge.start. "
            "Unsaved changes are lost.")
    if kind == "modal_dialog":
        return ("Modo is showing a modal dialog, which blocks the bridge. "
                "Read it with modo_list_dialogs and close it with "
                "modo_close_dialog (or ask the user to); the bridge resumes "
                "by itself." + trigger)
    if kind == "busy_python":
        return ("Modo is still executing Python -- most likely a long "
                "operation rather than a hang." + trigger)
    return ("Modo is not answering and the cause could not be classified." +
            trigger)
