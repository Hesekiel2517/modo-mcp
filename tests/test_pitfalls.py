"""Workarounds for Modo bugs: version reporting, run_python helpers, error
hints, pitfall notes and the crash-report reader.

Each behaviour here was observed on Modo 17.1 (2026-10-08) -- see
server/modo_mcp/knowledge/facts/modo_17_1_pitfalls.md for the evidence.
"""

import asyncio
import json
import os
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "server"))

import fakemodo  # noqa: E402

FAKE = fakemodo.install()
fakemodo.build_demo_scene(FAKE.scene)
sys.path.insert(0, str(ROOT / "kit" / "mcp_bridge" / "Scripts" / "python_modules"))

import mcpbridge  # noqa: E402
from mcpbridge import errors, helpers, runtime  # noqa: E402
from modo_mcp import crashes, risky  # noqa: E402
from modo_mcp.bridge import ModoBridge  # noqa: E402

PORT = 15703
PASSED, FAILED = [], []
_stop = threading.Event()


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name
          + (f"   {detail}" if detail and not condition else ""))


def pump_loop():
    while not _stop.is_set():
        try:
            mcpbridge.pump_once()
        except Exception as exc:
            print("pump error:", exc)
        time.sleep(0.01)


# --------------------------------------------------------------------------

def hints():
    print("\n== error hints ==")
    tb = ('File "/Applications/Modo.app/.../modo/meshgeometry.py", line 2887, '
          'in __getitem__')
    hint = errors.hint_for("RuntimeError", "bad result: FAILED", tb)
    check("vmaps FAILED points to mcp.vmaps", "mcp.vmaps" in hint, hint)
    hint = errors.hint_for("RuntimeError", "bad result: FAILED")
    check("bare FAILED still mentions the vmaps bug", "mcp.vmaps" in hint, hint)
    hint = errors.hint_for(
        "RuntimeError", "command failed: This command cannot be used inside a "
        "script or another command. (84800004)")
    check("app.undo in a script points to modo_undo_last", "modo_undo_last" in hint, hint)
    hint = errors.hint_for("ModuleNotFoundError", "No module named '_lzma'")
    check("missing lzma explained", "zipfile" in hint, hint)
    hint = errors.hint_for(
        "UnicodeDecodeError", "'ascii' codec can't decode byte 0xe2 in "
        "position 4899: ordinal not in range(128)")
    check("ASCII locale explained", "encoding='utf-8'" in hint, hint)
    hint = errors.hint_for(
        "RuntimeError", "Layer scan allocation failed. Did you forget to call "
        "setMeshEdits earlier?")
    check("layer scan failure explained", "separate modo_run_python" in hint, hint)
    hint = errors.hint_for("AttributeError",
                           "'Item' object has no attribute 'position'")
    check("plain Item transforms explained", "modo.Locator" in hint, hint)
    hint = errors.hint_for("AttributeError", "'Item' object has no attribute 'geometry'")
    check("plain Item geometry explained", "modo.Mesh(item)" in hint, hint)
    hint = errors.hint_for("AttributeError", "'Item' object has no attribute 'worldMatrix'")
    check("plain Item matrix explained", "worldMatrix" in hint, hint)
    hint = errors.hint_for("TypeError", "'lx.object.Unknown' object is not iterable")
    check("matrix channel value explained", "lx.object.Matrix" in hint, hint)
    hint = errors.hint_for("NotImplementedError", "Please use Vector3.mulByMatrixAsPoint instead")
    check("Vector3 * Matrix4 explained", "mulByMatrixAsPoint(matrix)" in hint, hint)
    hint = errors.hint_for("RuntimeError", "command failed: No 3D view selected. (84800004)")
    check("missing 3D view explained", "3D viewport" in hint, hint)
    hint = errors.hint_for("AttributeError",
                           "module 'symbol' has no attribute 'iSLOPE_LINEAR_IN_OUT'")
    check("misremembered lx.symbol gets real names", "lx.symbol has no constant"
          in hint, hint)


def pitfalls():
    print("\n== pitfall notes ==")
    notes = risky.pitfall_notes("g = mesh.geometry\nfor m in g.vmaps: pass")
    check("vmaps use noted", any("mcp.vmaps" in n for n in notes), str(notes))
    check("mcp.vmaps itself is not flagged",
          not risky.pitfall_notes("maps = mcp.vmaps(item)"))
    check("app.undo noted", bool(risky.pitfall_notes("lx.eval('app.undo')")))
    check("lzma noted", bool(risky.pitfall_notes("import lzma")))
    check("read_text without encoding noted",
          bool(risky.pitfall_notes("Path(p).read_text()")))
    check("read_text with encoding not noted",
          not risky.pitfall_notes("Path(p).read_text(encoding='utf-8')"))
    check("write_text with encoding not noted",
          not risky.pitfall_notes("p.write_text(s, encoding='utf-8')"))
    check("community entry only on failure",
          not risky.pitfall_notes("ls.ScanAllocate(f)")
          and bool(risky.pitfall_notes("ls.ScanAllocate(f)", failed=True)))
    notes = risky.pitfall_notes("ls.ScanAllocate(f)", failed=True)
    check("community entry is labelled", "not reproduced here" in notes[0], str(notes))
    check("ordinary code gets no notes",
          not risky.pitfall_notes("lx.eval('item.create mesh')"))
    check("facts document lists the pitfalls", "vmaps (verified)" in risky.as_markdown())
    combo = risky.gated(risky.scan("lx.eval('item.delete')\nlx.eval('scene.close')"))
    check("delete + close in one script is gated",
          [i.command for i in combo] == ["item.delete + scene.close"], str(combo))
    check("its warning says to split, not to acknowledge",
          "Split the call" in risky.warning(combo))
    check("removeItems counts as a delete",
          bool(risky.gated(risky.scan("scene.removeItems(m)\nlx.eval('scene.close')"))))
    check("delete alone is not gated", not risky.gated(risky.scan("lx.eval('item.delete')")))
    notes = risky.pitfall_notes("lx.eval('tool.attr poly.extrude shiftZ 0.1')")
    check("tool.attr noted with setAttr advice", notes and "tool.setAttr" in notes[0]
          and "reported by a bridge user" in notes[0], str(notes))
    check("tool.setAttr not noted",
          not risky.pitfall_notes("lx.eval('tool.setAttr poly.extrude shiftZ 0.1')"))
    from mcpbridge import ops_command
    check("tool hints teach setAttr", "tool.setAttr" in ops_command.TOOL_HINT
          and "tool.attr " not in ops_command.TOOL_HINT)
    check("edge map writes noted", bool(risky.pitfall_notes("edge_obj.SetMapValue(m, w)")))
    check("point map writes not noted", not risky.pitfall_notes("point_obj.SetMapValue(m, w)"))
    check("psubLevel channel noted", bool(risky.pitfall_notes("it.channel('psubLevel')")))
    check("lightCol noted", bool(risky.pitfall_notes("lm.channel('lightCol.R').set(1)")))
    check("setting the subdivision level is gated",
          [i.command for i in risky.gated(risky.scan("mesh.psubSubdiv 3"))] == ["mesh.psubSubdiv"])
    check("querying the render level is not gated",
          not risky.gated(risky.scan("lx.eval('mesh.psubRenderSubdiv ?')")))


def utf8_open():
    print("\n== open() defaults to UTF-8 ==")
    path = os.path.join(tempfile.mkdtemp(), "t.txt")
    with helpers.open(path, "w") as handle:
        handle.write("Grüße – ✓")
    with helpers.open(path) as handle:
        check("text round-trips", handle.read() == "Grüße – ✓")
    with helpers.open(path, "rb") as handle:
        check("binary mode untouched", isinstance(handle.read(), bytes))
    with helpers.open(path, "r", encoding="latin-1") as handle:
        check("explicit encoding respected", "Ã" in handle.read())


# -- crash reports ---------------------------------------------------------

def _ips(directory, name, capture, frames, images, thread="com.apple.main-thread",
         exception=None, pid=4242):
    header = {"timestamp": capture[:19], "pid": pid}
    body = {
        "pid": pid, "captureTime": capture, "faultingThread": 0,
        "usedImages": [{"name": n} for n in images],
        "threads": [{"name": thread,
                     "frames": [{"imageIndex": i, "symbol": s} for i, s in frames]}],
        "exception": exception or {"type": "EXC_BAD_ACCESS", "signal": "SIGSEGV"},
    }
    path = os.path.join(directory, name)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(header) + "\n" + json.dumps(body))
    os.utime(path, None)
    return path


def crash_reports():
    print("\n== crash reports ==")
    directory = tempfile.mkdtemp()
    images = ["Modo17.1v1", "liblxPython3.lx", "Python", "libsystem_c.dylib",
              "QtWidgets"]
    _ips(directory, "Modo17.1v1-2026-10-07-173749.ips", "2026-10-07 17:37:46.20 +0200",
         [(0, "?"), (1, "?"), (2, "_PyEval_EvalFrameDefault")], images,
         exception={"type": "EXC_CRASH", "signal": "SIGABRT"})
    _ips(directory, "Modo17.1v1-2026-10-07-183416.ips", "2026-10-07 18:34:12.00 +0200",
         [(4, "QWidget::~QWidget()"), (3, "__cxa_finalize_ranges"), (3, "exit")], images,
         exception={"type": "EXC_CRASH", "signal": "SIGABRT"})
    _ips(directory, "Modo17.1v1-2026-10-08-085946.ips", "2026-10-08 08:59:20.00 +0200",
         [(0, "?"), (0, "?")], images, thread="View Object Stack", pid=5151)
    with open(os.path.join(directory, "Modo17.1v1_2026-10-03-150333.hang"), "w") as h:
        h.write("Date/Time:        2026-10-03 15:03:33.000 +0200\nPID: 777\n"
                "  liblxPython3.lx  __psynch_mutexwait\n  PyEval_AcquireThread\n")
    with open(os.path.join(directory, "Safari-2026-10-08-001718.ips"), "w") as h:
        h.write("{}\n{}")

    log = os.path.join(directory, "bridge.log")
    lines = [
        {"t": "2026-10-07 17:30:00", "event": "session", "pid": 4242},
        # Same id as the crashing op, finished in an EARLIER session: must not
        # hide the later one (ids restart with every connection).
        {"t": "2026-10-07 17:30:01", "event": "op_start", "op": "run_python",
         "id": "r-00008", "preview": "print(1)"},
        {"t": "2026-10-07 17:30:01", "event": "op_ok", "op": "run_python", "id": "r-00008"},
        {"t": "2026-10-07 17:35:00", "event": "session", "pid": 4242},
        {"t": "2026-10-07 17:37:46", "event": "op_start", "op": "run_python",
         "id": "r-00008", "purpose": "Probe command names",
         "preview": "lx.eval('query commandservice command.username ? item.bake')"},
        {"t": "2026-10-07 17:39:05", "event": "session", "pid": 3233},
        {"t": "2026-10-07 17:39:09", "event": "op_start", "op": "run_python",
         "id": "r-00008", "preview": "x"},
        {"t": "2026-10-07 17:39:09", "event": "op_ok", "op": "run_python", "id": "r-00008"},
    ]
    with open(log, "w", encoding="utf-8") as handle:
        handle.write("\n".join(json.dumps(line) for line in lines) + "\n")
    fault = os.path.join(directory, "faulthandler.log")
    with open(fault, "w", encoding="utf-8") as handle:
        handle.write("\n--- session pid 4242 2026-10-07 17:35:00 ---\n"
                     "Fatal Python error: Aborted\n\nCurrent thread 0x1 (most "
                     "recent call first):\n  File \"<mcp>\", line 4 in <module>\n")

    reports = crashes.collect(days=36500, limit=20, dirs=[directory],
                              bridge_log=log, fault_log=fault)
    kinds = {os.path.basename(r.path): r.kind for r in reports}
    check("only Modo reports are read", len(reports) == 4, str(kinds))
    check("python crash classified",
          kinds.get("Modo17.1v1-2026-10-07-173749.ips") == "python", str(kinds))
    check("quit crash classified",
          kinds.get("Modo17.1v1-2026-10-07-183416.ips") == "quit", str(kinds))
    check("modo crash classified",
          kinds.get("Modo17.1v1-2026-10-08-085946.ips") == "modo", str(kinds))
    hang = next(r for r in reports if r.kind == "hang")
    check("GIL deadlock recognised in .hang", "GIL deadlock" in hang.detail, hang.detail)

    python = next(r for r in reports if r.kind == "python")
    check("unfinished bridge op found across sessions",
          python.bridge_op is not None
          and python.bridge_op.get("purpose") == "Probe command names",
          str(python.bridge_op))
    check("faulthandler trace attached by pid", "line 4" in python.python_trace,
          python.python_trace)
    quit_report = next(r for r in reports if r.kind == "quit")
    check("quit crashes are not blamed on an op", quit_report.bridge_op is None)
    modo_report = next(r for r in reports if r.kind == "modo")
    check("no op when the bridge was idle", modo_report.bridge_op is None)

    text = crashes.as_markdown(reports, 7)
    check("summary names the trigger", "Probe command names" in text)
    check("summary explains idle-bridge crashes", "Modo's UI or another kit" in text)
    check("empty directory reported plainly", "No Modo crash" in crashes.as_markdown(
        crashes.collect(days=7, dirs=[tempfile.mkdtemp()], bridge_log=log), 7)
          or sys.platform != "darwin")


# -- live bridge: version handshake and run_python namespace ----------------

async def bridge_checks():
    print("\n== handshake and run_python ==")
    bridge = ModoBridge(host="127.0.0.1", port=PORT)
    target = await bridge.python_target()
    check("kit reports its Python version",
          target == tuple(sys.version_info[:2]), str(bridge.server_info))
    response = await bridge.call("run_python", {
        "code": "RESULT = (mcp.__name__, open.__module__)"})
    check("mcp helpers and UTF-8 open preloaded", response.ok
          and response.result.get("result") == ["mcpbridge.helpers",
                                                 "mcpbridge.helpers"],
          response.error_text or str(response.result))
    response = await bridge.call("run_python", {
        "code": "raise ModuleNotFoundError(\"No module named '_lzma'\")"})
    check("hint reaches the client", "zipfile" in (response.error or {}).get("hint", ""),
          str(response.error))
    print("\n== delete then close in one call ==")
    response = await bridge.call("run_python", {
        "code": "lx.eval('item.delete')\nlx.eval('scene.close')"})
    check("close after delete in the same call is refused", not response.ok
          and "separate call" in (response.error or {}).get("message", ""),
          str(response.error))
    response = await bridge.call("run_python", {"code": "lx.eval('scene.close')"})
    check("a close in a later call is allowed", response.ok, response.error_text)
    response = await bridge.call("run_python", {
        "code": "lx.eval('scene.close')\nlx.eval('item.delete')"})
    check("delete after close is not refused", response.ok, response.error_text)

    print("\n== channel writes ==")
    channel = FAKE.scene.item("mat001").channel("rough")
    calls = []
    real_set = channel.set
    channel.set = lambda v: (calls.append(v), real_set(v))
    current = channel.get()
    response = await bridge.call("set_channels", {"writes": [
        {"item": "mat001", "channel": "rough", "value": current}]})
    check("write of the current value is skipped", response.ok and not calls
          and response.result["writes"][0].get("unchanged") is True,
          str(response.result) + str(calls))
    response = await bridge.call("set_channels", {"writes": [
        {"item": "mat001", "channel": "rough", "value": float("nan")}]})
    check("NaN is refused", response.ok and response.result["failed"] == 1
          and "InvalidValue" in response.result["writes"][0]["error"] and not calls,
          str(response.result))
    response = await bridge.call("set_channels", {"writes": [
        {"item": "mat001", "channel": "rough", "value": current + 0.1}]})
    check("a real change is still written", response.ok and len(calls) == 1,
          str(response.result))
    channel.set = real_set

    await bridge.close()

    status = mcpbridge.status()
    check("status reports python and faulthandler",
          status.get("python") == list(sys.version_info[:3])
          and "faulthandler" in status, str(status))


def main():
    hints()
    pitfalls()
    utf8_open()
    crash_reports()
    mcpbridge.start(port=PORT, log=lambda m: None)
    thread = threading.Thread(target=pump_loop, daemon=True)
    thread.start()
    try:
        asyncio.run(bridge_checks())
    finally:
        _stop.set()
        thread.join(timeout=2)
        mcpbridge.stop()
    check("faulthandler can be switched off", runtime.set_faulthandler(False)
          and not runtime.faulthandler_active())
    runtime.set_faulthandler(True)
    check("and on again", runtime.faulthandler_active())

    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    if FAILED:
        for name in FAILED:
            print("  FAILED:", name)
        sys.exit(1)


if __name__ == "__main__":
    main()
