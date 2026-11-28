# Bug report draft for Foundry

**Product:** Modo 17.1v1, macOS (arm64)
**Component:** Python integration (`liblxPython3`)
**Severity:** Application hang, requires force-quit; unsaved work is lost

## Summary

`liblxPython3` does not release the GIL while a Python call into Modo
(`lx.eval`, and likely other `lx` calls) blocks on an internal Modo mutex. If
another thread holds that mutex and needs the GIL to continue -- for example a
scene evaluation thread running a Python-based mesh operation -- both threads
wait on each other permanently.

Any Python code on the main thread that runs a command which waits for scene
evaluation can trigger it. The same command chosen from Modo's menus does not
hang, because no Python holds the GIL while it waits.

## Environment

- Modo 17.1v1, macOS, Apple Silicon
- A Python plugin on the main thread issuing commands via `lx.eval`
- A scene containing Python-based mesh operations (qkCableKit: Cable
  Geometry, Cable Sim)

## Steps to reproduce

1. Open a scene that contains Python-based mesh operations, so they are
   evaluated in the viewport.
2. From Python on the main thread (a command plugin, an idle visitor, or the
   script editor), call `lx.eval("scene.new")`, `lx.eval("scene.close")` or
   `lx.eval("scene.open ...")` repeatedly.
3. Sooner or later Modo stops responding. It is a race: most calls succeed.

A script that automates this is available on request.

## Observed

Three hangs on 2026-10-03, captured by macOS as `.hang` reports. All three show
the same pair of blocked threads:

| Thread | Stack (abridged) | State |
|---|---|---|
| Main thread | Qt posted event → `liblxPython3` → Python → `liblxPython3` → Modo internals → `_pthread_mutex_firstfit_lock_slow` → `__psynch_mutexwait` | waiting on a Modo mutex while holding the GIL |
| "EvalStack Purger" or "View Object Stack" | `liblxPython3` → `PyEval_AcquireThread` → `__psynch_cvwait` | waiting for the GIL while holding the mutex |

The main thread had not run for 177 s, 223 s and 312 s respectively when the
reports were written. Triggers were `scene.new`, and Python scripts making
several scene changes in a row (channel edits, selection, viewport framing,
time change).

## Expected

`lx.eval` and other blocking calls from Python into Modo should release the
GIL for the duration of the native call, in the usual CPython pattern:

```c
Py_BEGIN_ALLOW_THREADS
/* execute the command / call into Modo */
Py_END_ALLOW_THREADS
```

Nested callbacks into Python from that native call would then re-acquire the
GIL normally (`PyGILState_Ensure`), as evaluation threads already do.

## Impact

This affects every Python kit that issues commands while Python-based mesh
operations evaluate, not one plugin in particular. Kit authors cannot work
around it from Python: the GIL can only be released on the C side.

## Attachments

- The three `.hang` reports from `/Library/Logs/DiagnosticReports/`
  (`Modo17.1v1_2026-10-03-*.hang`)
- Optionally, a `sample` capture of a live hang
