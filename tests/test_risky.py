"""Known-unstable command gate and bundled facts.

A crash in Modo loses the user's unsaved work, so commands known to cause one
must not run on the first attempt.
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))

from modo_mcp import risky  # noqa: E402

PASSED, FAILED = [], []


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name
          + (f"   {detail}" if detail and not condition else ""))


print("\n== detection ==")
check("plain command", [i.command for i in risky.scan("deformer.freeze")]
      == ["deformer.freeze"])
check("with dialog prefix", bool(risky.scan("!!deformer.freeze")))
check("inside python", bool(risky.scan("import lx\nlx.eval('deformer.freeze')")))
check("with arguments", bool(risky.scan("deformer.freeze all:true")))
check("unrelated command ignored", not risky.scan("deformer.add falloff"))
check("longer name not matched", not risky.scan("deformer.freezeAll"))
check("dotted prefix not matched", not risky.scan("my.deformer.freeze"))
check("empty input", not risky.scan(""))

print("\n== warning text ==")
text = risky.warning(risky.scan("deformer.freeze"))
check("says it was not executed", text.startswith("Not executed"))
check("tells how to proceed", "acknowledge_risk=true" in text)
check("advises saving", "modo_save_scene" in text)

print("\n== deadlock-risk commands are advisory, not blocked ==")
issues = risky.scan("scene.new")
check("scene.new detected", [i.command for i in issues] == ["scene.new"])
check("scene.new is not gated", not risky.gated(issues))
check("scene.new is advisory", bool(risky.advisory(issues)))
check("deformer.freeze stays gated", bool(risky.gated(risky.scan("deformer.freeze"))))
check("select.time inside python detected",
      bool(risky.advisory(risky.scan("lx.eval('select.time 10')"))))
check("select.type is not confused with select.time",
      not risky.scan("lx.eval('select.type polygon')"))
note = risky.deadlock_note(risky.scan("scene.close"), inside_python=True)
check("python note suggests a separate call", "separate modo_run_command" in note)

print("\n== server gate ==")
import modo_mcp.server as server  # noqa: E402

calls = []


async def fake_call(op, payload=None, timeout_ms=15000):
    calls.append((op, payload))
    return True, {"command": (payload or {}).get("command"), "result": None}, ""

server._call = fake_call


async def run():
    calls.clear()
    out = await server.modo_run_command("deformer.freeze")
    check("first attempt refused", out.startswith("Not executed"), out[:60])
    check("nothing reached Modo", not calls, str(calls))

    out = await server.modo_run_command("deformer.freeze",
                                        acknowledge_risk=True)
    check("acknowledged attempt runs", calls and calls[-1][0] == "run_command",
          str(calls))

    calls.clear()
    out = await server.modo_run_python(purpose="test", code="import lx\nlx.eval('deformer.freeze')")
    check("python refused too", out.startswith("Not executed") and not calls)

    out = await server.modo_run_python(purpose="test", code="import lx\nlx.eval('deformer.freeze')", acknowledge_risk=True)
    check("python runs when acknowledged",
          calls and calls[-1][0] == "run_python", str(calls))

    calls.clear()
    out = await server.modo_run_command("item.create mesh")
    check("normal commands unaffected", calls and calls[-1][0] == "run_command")
    check("normal commands carry no note", "deadlock" not in out)

    calls.clear()
    out = await server.modo_run_command("scene.new")
    check("scene.new runs without acknowledgement",
          calls and calls[-1][0] == "run_command", str(calls))
    check("scene.new result carries the deadlock note", "deadlock" in out, out[-200:])

    calls.clear()
    out = await server.modo_run_python(purpose="test", code="import lx\nlx.eval('scene.new')")
    check("python with scene.new runs", calls and calls[-1][0] == "run_python")
    check("python note recommends splitting", "separate modo_run_command" in out)

asyncio.run(run())

print("\n== bundled facts reach the index ==")
server._index = None
server.INDEX_PATH = Path("/nonexistent/index.json")
knowledge = server.index()
facts = [d for d in knowledge.documents if d.category == "facts"]
check("facts present without any built index", len(facts) >= 5,
      str(len(facts)))
hits = knowledge.search("deformer.freeze crash", category="facts", limit=3)
check("deformer.freeze is searchable", hits and "freeze" in hits[0][0].text,
      str([h[0].title for h in hits]))
hits = knowledge.search("gl.snapshot width height", category="facts", limit=3)
check("snapshot lesson is searchable",
      hits and "gl.snapshot" in hits[0][0].text,
      str([h[0].title for h in hits]))
hits = knowledge.search("query commandservice argNames", category="facts", limit=3)
check("introspection forms are searchable",
      hits and "command.argNames" in hits[0][0].text,
      str([h[0].title for h in hits]))
hits = knowledge.search("GIL deadlock scene.new mesh operation", category="facts", limit=3)
check("deadlock lesson is searchable",
      hits and "GIL" in hits[0][0].text, str([h[0].title for h in hits]))
hits = knowledge.search("layerscan idle geometry edit", limit=3)
check("command-context lesson is searchable",
      hits and "fCMD_MODEL" in hits[0][0].text,
      str([h[0].title for h in hits]))

print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
sys.exit(1 if FAILED else 0)
