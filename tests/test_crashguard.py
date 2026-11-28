"""Crash guard: no per-command commandservice query for an unknown name.

Observed on Modo 17.1 (2026-10-07, twice): 'query commandservice
command.username ? {<unknown name>}' crashes Modo -- no error, no dialog, the
application dies. The fake mirrors that by raising FakeModoCrash, a
BaseException nothing in the kit may swallow, and recording the query in
FAKE.engine.crashes. Every path that can issue such a query is driven here, through
the real socket and dispatch, and the crash list must stay empty.
"""

import asyncio
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "server"))

import fakemodo  # noqa: E402

FAKE = fakemodo.install()
fakemodo.build_demo_scene(FAKE.scene)

sys.path.insert(0, str(ROOT / "kit" / "mcp_bridge" / "Scripts" / "python_modules"))

import mcpbridge  # noqa: E402
from mcpbridge import ops_command  # noqa: E402
from modo_mcp.bridge import ModoBridge  # noqa: E402
from modo_mcp import risky  # noqa: E402

PORT = 15702
_stop_pump = threading.Event()
PASSED, FAILED = [], []


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name
          + (f"   {detail}" if detail and not condition else ""))


def pump_loop():
    while not _stop_pump.is_set():
        try:
            mcpbridge.pump_once()
        except BaseException as exc:  # a FakeModoCrash must not kill the test
            print("pump error:", type(exc).__name__, exc)
        time.sleep(0.01)


def no_crash(label):
    check(label + ": Modo did not crash", not FAKE.engine.crashes, str(FAKE.engine.crashes))
    FAKE.engine.crashes.clear()


def parsing():
    print("\n== query parsing ==")
    target = ops_command.per_command_target
    check("braced", target("query commandservice command.username ? {a.b}") == "a.b")
    check("bare", target("query commandservice command.argNames ? a.b") == "a.b")
    check("!! prefix", target("!!query commandservice command.desc ? {a.b}") == "a.b")
    check("case-insensitive", target("QUERY CommandService command.desc ? {a.b}") == "a.b")
    check("quoted", target('query commandservice command.desc ? "a.b"') == "a.b")
    check("list query is not per-command",
          target("query commandservice commands ?") is None)
    check("other services untouched",
          target("query layerservice layer.name ? main") is None)
    check("ordinary command untouched", target("item.create mesh") is None)
    check("known name allowed", ops_command.crash_guard_message(
        "query commandservice command.username ? {item.create}") is None)
    check("unknown name refused", ops_command.crash_guard_message(
        "query commandservice command.username ? {no.such.cmd}") is not None)
    check("empty target refused", ops_command.crash_guard_message(
        "query commandservice command.username ?") is not None)


def server_side():
    print("\n== server warns before sending ==")
    code = "lx.eval('query commandservice command.username ? {%s}' % name)"
    notes = risky.commandservice_notes(code)
    check("run_python with per-command query gets a note", bool(notes), str(notes))
    check("note names the crash", notes and "crash" in notes[0].lower(), str(notes))
    check("list query gets no note",
          not risky.commandservice_notes("lx.evalN('query commandservice commands ?')"))


async def run():
    bridge = ModoBridge(host="127.0.0.1", port=PORT)

    print("\n== modo_run_command ==")
    response = await bridge.call("run_command", {
        "command": "query commandservice command.username ? {no.such.cmd}"})
    check("refused", not response.ok)
    check("error type CrashGuard",
          (response.error or {}).get("type") == "CrashGuard", str(response.error))
    no_crash("run_command unknown")

    response = await bridge.call("run_command", {
        "command": "query commandservice command.username ? {item.create}"})
    check("known name still answered", response.ok, response.error_text)
    no_crash("run_command known")

    response = await bridge.call("run_command", {
        "command": "query commandservice command.argNames ? itme.create"})
    check("typo refused", not response.ok)
    check("typo gets a suggestion",
          "item.create" in (response.error or {}).get("message", ""),
          str(response.error))
    no_crash("run_command typo")

    print("\n== modo_run_python ==")
    for fn in ("eval", "evalN", "eval1"):
        code = ("import lx\nlx.%s('query commandservice command.desc ? "
                "{does.not.exist}')" % fn)
        response = await bridge.call("run_python", {"code": code})
        check("lx.%s refused" % fn, not response.ok)
        check("lx.%s says why" % fn,
              "crashes Modo" in (response.error or {}).get("message", ""),
              str(response.error))
        no_crash("run_python lx.%s" % fn)

    code = ("import lx\n"
            "try:\n"
            "    lx.eval('query commandservice command.username ? {nope.nope}')\n"
            "except Exception as exc:\n"
            "    print('caught', type(exc).__name__)\n")
    response = await bridge.call("run_python", {"code": code})
    check("code that catches errors keeps running", response.ok, response.error_text)
    check("and sees CrashGuardError", "CrashGuardError" in response.stdout,
          response.stdout)
    no_crash("run_python try/except")

    code = ("import lx\n"
            "print(lx.eval('query commandservice command.username ? {item.create}'))")
    response = await bridge.call("run_python", {"code": code})
    check("known name works from run_python", response.ok, response.error_text)
    no_crash("run_python known")

    print("\n== introspection tools ==")
    response = await bridge.call("command_info", {"command": "no.such.cmd"})
    check("unknown command_info fails cleanly", not response.ok)
    no_crash("command_info unknown")

    response = await bridge.call("find_commands", {"query": "item"})
    check("find_commands ok", response.ok, response.error_text)
    no_crash("find_commands")

    response = await bridge.call("capture_viewport", {"command": "gl.snapshott"})
    check("capture with bad command fails cleanly", not response.ok)
    check("capture suggests the real name",
          "gl.snapshot" in (response.error or {}).get("hint", ""),
          str(response.error))
    no_crash("capture_viewport")

    print("\n== command list unavailable ==")
    saved_cache = ops_command._name_cache
    ops_command._name_cache = None
    ops_command._command_cache.clear()
    real_query = FAKE.engine._query_commandservice

    def broken(command):
        if command.split()[2:3] == ["commands"]:
            raise RuntimeError("list unavailable")
        return real_query(command)
    FAKE.engine._query_commandservice = broken
    try:
        response = await bridge.call("command_info", {"command": "made.up"})
        check("unverifiable name not queried", not response.ok)
        check("reports IntrospectionUnavailable",
              (response.error or {}).get("type") == "IntrospectionUnavailable",
              str(response.error))
        no_crash("list unavailable, command_info")

        response = await bridge.call("run_command", {
            "command": "query commandservice command.username ? {made.up}"})
        check("run_command refused without list", not response.ok)
        no_crash("list unavailable, run_command")

        response = await bridge.call("run_command", {"command": "bogus.cmd x"})
        check("failed command hint does not probe", not response.ok)
        no_crash("list unavailable, hint")
    finally:
        FAKE.engine._query_commandservice = real_query
        ops_command._name_cache = saved_cache

    print("\n== commands registered later ==")
    saved_interval = ops_command._REFRESH_INTERVAL
    ops_command._REFRESH_INTERVAL = 0.0
    FAKE.engine.commands["late.cmd"] = {"username": "Late", "args": []}
    try:
        time.sleep(0.01)
        response = await bridge.call("run_command", {
            "command": "query commandservice command.username ? {late.cmd}"})
        check("list refreshed for a new command", response.ok, response.error_text)
        no_crash("late command")
    finally:
        ops_command._REFRESH_INTERVAL = saved_interval

    await bridge.close()


def main():
    parsing()
    server_side()
    mcpbridge.start(port=PORT, log=lambda m: print("  [kit]", m))
    thread = threading.Thread(target=pump_loop, daemon=True)
    thread.start()
    try:
        asyncio.run(run())
    finally:
        _stop_pump.set()
        thread.join(timeout=2)
        mcpbridge.stop()
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    if FAILED:
        for name in FAILED:
            print("  FAILED:", name)
        sys.exit(1)


if __name__ == "__main__":
    main()
