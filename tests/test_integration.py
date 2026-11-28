"""End-to-end test: real bridge client -> real TCP socket -> real kit dispatch.

Only Modo itself is faked. The socket, the NDJSON framing, the queue, the
main-thread handoff, the op dispatch and the error shaping are all the real
code paths that will run in production.
"""

import asyncio
import os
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
from modo_mcp.bridge import ModoBridge  # noqa: E402

PORT = 15699
_stop_pump = threading.Event()


def pump_loop():
    """Stands in for Modo's main thread draining the queue."""
    while not _stop_pump.is_set():
        try:
            mcpbridge.pump_once()
        except Exception as exc:
            print("pump error:", exc)
        time.sleep(0.01)


PASSED, FAILED = [], []


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name
          + (f"   {detail}" if detail and not condition else ""))


async def run():
    bridge = ModoBridge(host="127.0.0.1", port=PORT)

    print("\n== handshake ==")
    response = await bridge.call("scene_summary")
    check("scene_summary ok", response.ok, response.error_text)
    summary = response.result
    check("scene filename", summary.get("filename", "").endswith("demo.lxo"))
    check("counts mesh=5", summary.get("item_counts", {}).get("mesh") == 5,
          str(summary.get("item_counts")))
    check("render camera", (summary.get("render_camera") or {}).get("id") == "cam001")
    check("selection reported", summary["selection"]["count"] == 1)

    print("\n== scene graph ==")
    response = await bridge.call("scene_graph", {"max_depth": 3, "limit": 50})
    check("graph ok", response.ok, response.error_text)
    items = response.result["items"]
    table = next((i for i in items if i["id"] == "item001"), None)
    check("root present", table is not None)
    check("4 legs nested", table and len(table.get("children", [])) == 4,
          str(len(table.get("children", [])) if table else None))
    check("not truncated", response.result["truncated"] is False)

    print("\n== graph: depth + type filter ==")
    response = await bridge.call("scene_graph", {"max_depth": 0, "limit": 50})
    root_nodes = response.result["items"]
    table = next((i for i in root_nodes if i["id"] == "item001"), None)
    check("depth 0 hides children", table is not None and "children" not in table)
    check("children_truncated flagged", table.get("children_truncated") == 4)

    response = await bridge.call("scene_graph",
                                 {"item_types": ["camera"], "limit": 50})
    types_found = {i["type"] for i in response.result["items"]}
    check("type filter", types_found == {"camera"}, str(types_found))

    print("\n== graph: truncation is announced ==")
    response = await bridge.call("scene_graph", {"limit": 3})
    check("truncated flag set", response.result["truncated"] is True)
    check("truncation hint present", "hint" in response.result)

    print("\n== get_item ==")
    response = await bridge.call("get_item", {"item": "mat001",
                                              "channels": "filtered"})
    check("item ok", response.ok, response.error_text)
    channels = response.result["channels"]
    check("filtered picks curated channels",
          "diffAmt" in channels and "rough" in channels, str(list(channels)))
    check("channel carries type info",
          channels["diffAmt"]["type"] == "float")

    response = await bridge.call("get_item", {"item": "mat001",
                                              "channels": ["metallic"]})
    check("explicit channel list", list(response.result["channels"]) == ["metallic"])

    print("\n== item lookup by name and ambiguity ==")
    response = await bridge.call("get_item", {"item": "Camera"})
    check("lookup by unique name", response.ok and response.result["id"] == "cam001")

    response = await bridge.call("get_item", {"item": "does-not-exist"})
    check("missing item fails", not response.ok)
    check("missing item hints at ids",
          "id" in (response.error or {}).get("hint", "").lower())

    print("\n== shader tree with shadeLoc resolution ==")
    response = await bridge.call("shader_tree", {"detail": "structure"})
    check("shader tree ok", response.ok, response.error_text)
    tree = response.result["shader_tree"]
    names = []

    def collect(node):
        names.append(node["name"])
        for child in node.get("children", []):
            collect(child)

    collect(tree)
    check("material in tree", "Wood" in names, str(names))
    check("shadeLoc locator pulled in", "WoodDiffuse Locator" in names, str(names))
    check("shadeLoc videoStill pulled in", "wood.png" in names, str(names))

    def find(node, name):
        if node["name"] == name:
            return node
        for child in node.get("children", []):
            found = find(child, name)
            if found:
                return found
        return None

    locator = find(tree, "WoodDiffuse Locator")
    check("shadeLoc nodes are marked", locator.get("_via") == "shadeLoc")

    print("\n== command introspection ==")
    response = await bridge.call("command_info", {"command": "tool.attr"})
    check("command_info ok", response.ok, response.error_text)
    arg_names = [a["name"] for a in response.result["arguments"]]
    check("args discovered", arg_names == ["tool", "attr", "value"], str(arg_names))

    response = await bridge.call("command_info", {"command": "select.itme"})
    check("typo rejected", not response.ok)
    check("typo suggests real command",
          "select.item" in (response.error or {}).get("hint", ""),
          (response.error or {}).get("hint"))

    print("\n== modelling tools ==")
    # poly.bevel is a modelling TOOL on a real Modo, not a command. The model
    # reaches for it constantly; instead of "unknown", it now gets the tool.
    response = await bridge.call("command_info", {"command": "poly.bevel"})
    check("tool lookup succeeds", response.ok, response.error_text)
    check("answer is marked as a tool", response.result.get("kind") == "tool")
    attrs = {a["name"]: a for a in response.result.get("attributes", [])}
    check("tool attributes listed", "inset" in attrs and "segs" in attrs,
          str(list(attrs)))
    check("attribute types included",
          attrs.get("inset", {}).get("type_name") == "distance")
    check("attribute defaults included", attrs.get("segs", {}).get("default") == 0)
    check("usage pattern included",
          "tool.set poly.bevel on" in response.result.get("usage", []))

    spawned = FAKE.modo  # noqa -- keep reference for clarity
    factory = sys.modules["lx"].host.factories["poly.bevel"]
    before = factory.spawned
    await bridge.call("command_info", {"command": "poly.bevel"})
    check("tool is spawned once, then cached", factory.spawned == before,
          f"{before} -> {factory.spawned}")
    others = [f.spawned for n, f in sys.modules["lx"].host.factories.items()
              if n != "poly.bevel"]
    check("other tools are never spawned", not any(others), str(others))

    response = await bridge.call("find_commands", {"query": "bevel"})
    check("search lists matching tools separately",
          "poly.bevel" in response.result.get("tools", []) and
          "edge.bevel" in response.result.get("tools", []),
          str(response.result.get("tools")))

    response = await bridge.call("run_command", {"command": "poly.bevel inset:0.01"})
    hint = (response.error or {}).get("hint", "")
    check("running a tool as a command fails", not response.ok)
    check("hint names it a tool", "is a modelling tool" in hint, hint)
    check("hint gives the exact tool.set line", "tool.set poly.bevel on" in hint, hint)

    response = await bridge.call("command_info", {"command": "poly.nothing"})
    check("unknown names still explain the tool pattern",
          "tool.set" in (response.error or {}).get("hint", ""),
          (response.error or {}).get("hint"))

    # 'time.set' caused a hang on 2026-10-03; 'select.time' was meant. Edit
    # distance alone never suggests it.
    response = await bridge.call("command_info", {"command": "type.select"})
    hint = (response.error or {}).get("hint", "")
    check("swapped name suggests the real command first",
          hint.startswith("Similar commands: select.type"), hint)

    response = await bridge.call("find_commands", {"query": "select"})
    found = [r["name"] for r in response.result["results"]]
    check("find_commands works", "select.item" in found, str(found))

    print("\n== run_command ==")
    response = await bridge.call("run_command", {"command": "item.create mesh"})
    check("run_command ok", response.ok, response.error_text)
    check("undo bracket reported", "undo_grouped" in response.result)
    check("command reached Modo",
          any(c.endswith("item.create mesh") for c in FAKE.engine.log),
          str(FAKE.engine.log[-3:]))

    response = await bridge.call("run_command", {"command": "poly.nonsense"})
    check("bad command fails", not response.ok)
    check("bad command hint mentions verification",
          "modo_get_command_info" in (response.error or {}).get("hint", ""),
          (response.error or {}).get("hint"))

    print("\n== run_python ==")
    response = await bridge.call("run_python", {"code": "RESULT = 6 * 7"})
    check("python RESULT", response.ok and response.result["result"] == 42)

    response = await bridge.call("run_python", {
        "code": "items = [i.name for i in scene.iterItems('mesh')]\nitems"})
    check("python trailing expression",
          response.ok and len(response.result["result"]) == 5,
          str(response.result))

    response = await bridge.call("run_python", {"code": "print('hello')\nNone"})
    check("stdout captured", "hello" in response.stdout, repr(response.stdout))

    response = await bridge.call("run_python", {"code": "1/0"})
    check("python error fails", not response.ok)
    check("traceback returned",
          "ZeroDivisionError" in (response.error or {}).get("traceback", ""))

    response = await bridge.call("run_python", {"code": "def broken(:"})
    check("syntax error fails", not response.ok)
    check("syntax error names the line",
          "line" in (response.error or {}).get("message", "").lower(),
          (response.error or {}).get("message"))
    running = "%d.%d" % sys.version_info[:2]
    check("syntax hint names the running Python",
          running in (response.error or {}).get("hint", ""),
          (response.error or {}).get("hint"))

    # PEP 604 unions parse on any version but fail when 3.9 evaluates the
    # annotation. Simulated here by raising the same TypeError Modo would, to
    # prove the hint catalogue recognises that specific message.
    from mcpbridge import errors as kit_errors
    saved_version = kit_errors.PYTHON_VERSION
    kit_errors.PYTHON_VERSION = (3, 9)  # Modo 16's interpreter
    response = await bridge.call("run_python", {
        "code": "raise TypeError(\"unsupported operand type(s) for |: "
                "'type' and 'type'\")"})
    kit_errors.PYTHON_VERSION = saved_version
    check("PEP 604 TypeError recognised",
          "from __future__ import annotations"
          in (response.error or {}).get("hint", ""),
          (response.error or {}).get("hint"))

    print("\n== set_channels ==")
    response = await bridge.call("set_channels", {"writes": [
        {"item": "mat001", "channel": "rough", "value": 0.9},
        {"item": "mat001", "channel": "nope", "value": 1.0},
    ]})
    check("partial write ok", response.ok, response.error_text)
    check("one succeeded one failed",
          response.result["succeeded"] == 1 and response.result["failed"] == 1,
          str(response.result))
    writes = response.result["writes"]
    check("old and new value recorded",
          writes[0]["old_value"] == 0.35 and writes[0]["new_value"] == 0.9,
          str(writes[0]))
    check("value actually changed",
          FAKE.scene.item("mat001").channel("rough").get() == 0.9)

    response = await bridge.call("set_channels", {"atomic": True, "writes": [
        {"item": "mat001", "channel": "nope", "value": 1.0}]})
    check("atomic write aborts", not response.ok)

    print("\n== selection ==")
    response = await bridge.call("get_selection", {"kind": "items"})
    check("item selection", response.result["items"][0]["id"] == "item001")

    response = await bridge.call("get_selection", {"kind": "polygons"})
    check("polygon selection via layerservice",
          response.result["total_count"] == 5, str(response.result))

    print("\n== dialogs are suppressed ==")
    # A modal dialog blocks Modo's main thread, which is the thread the bridge
    # runs jobs on -- the bridge stops answering until a human clicks OK.
    await bridge.call("run_command", {"command": "item.create mesh"})
    fired = [c for c in FAKE.engine.log if "item.create" in c]
    check("commands are prefixed with !!",
          all(c.startswith("!!") for c in fired), str(fired[-2:]))

    # Code the model writes calls lx.eval itself, bypassing any wrapper the
    # bridge puts around its own calls -- and those raw calls were the ones
    # raising dialogs.
    FAKE.engine.log.clear()
    await bridge.call("run_python", {
        "code": "import lx\nlx.eval('item.create mesh')\nNone"})
    raw = [c for c in FAKE.engine.log if "item.create" in c]
    check("lx.eval inside run_python is suppressed too",
          raw and all(c.startswith("!!") for c in raw), str(raw))

    FAKE.engine.log.clear()
    await bridge.call("run_python", {
        "code": "import lx\nRESULT = lx.eval('select.type ?')"})
    queries = [c for c in FAKE.engine.log if "select.type" in c]
    # '?' queries get suppressed too: a malformed one raises a dialog like any
    # other command, and the returned value is unaffected.
    check("'?' queries are suppressed as well",
          queries and all(c.startswith("!!") for c in queries), str(queries))
    check("query value still comes back",
          (await bridge.call("run_python", {
              "code": "import lx\nRESULT = lx.eval('select.type ?')"}
          )).result.get("result") is not None)



    import lx as _lx_check
    check("lx.eval is restored after the op",
          not getattr(_lx_check.eval, "__name__", "") .startswith("guarded"),
          getattr(_lx_check.eval, "__name__", "?"))

    print("\n== undocumented commandservice attributes are probed safely ==")
    # Asking the command service for an attribute it lacks raises
    # "ScriptQuery: Unknown attribute" -- as a modal dialog, which blocks the
    # bridge. Several attribute names here are undocumented guesses.
    FAKE.engine.unknown_attribute_queries.clear()
    FAKE.engine.log.clear()
    response = await bridge.call("command_info", {"command": "item.create"})
    check("command_info still succeeds", response.ok, response.error_text)
    check("known attributes still returned",
          [a["name"] for a in response.result["arguments"]] == ["type", "name"],
          str(response.result["arguments"]))
    probes = [c for c in FAKE.engine.log if "query commandservice" in c]
    check("service queries are dialog-suppressed",
          probes and all(c.startswith("!!") for c in probes), str(probes[:2]))

    # Dead attributes were recorded the first time one was probed, and are
    # skipped from then on -- so a later introspection hits none at all.
    FAKE.engine.unknown_attribute_queries.clear()
    await bridge.call("command_info", {"command": "select.type"})
    check("dead attributes are never probed twice",
          not FAKE.engine.unknown_attribute_queries,
          str(set(FAKE.engine.unknown_attribute_queries)))

    check("no unknown attributes are probed any more",
          not FAKE.engine.unknown_attribute_queries,
          str(set(FAKE.engine.unknown_attribute_queries)))

    print("\n== regression: lookups work against Modo 17.1's real forms ==")
    # On a real Modo the first version reported EVERY command as unknown and
    # found nothing for any search term, while all tests passed -- the fake
    # had copied the bridge's wrong attribute names.
    response = await bridge.call("find_commands", {"query": "select"})
    names = [r["name"] for r in response.result.get("results", [])]
    check("search for 'select' finds commands",
          "select.item" in names and "select.type" in names, str(names))
    check("search results carry usernames",
          all("username" in r for r in response.result.get("results", [])))

    response = await bridge.call("command_info", {"command": "item.create"})
    check("item.create is known", response.ok, response.error_text)
    args = {a["name"]: a for a in response.result.get("arguments", [])}
    check("required argument reported as required",
          args.get("type", {}).get("optional") is False, str(args.get("type")))
    check("optional argument reported as optional",
          args.get("name", {}).get("optional") is True, str(args.get("name")))
    check("argument descriptions come through",
          "description" in args.get("type", {}), str(args.get("type")))

    response = await bridge.call("command_info", {"command": "!!select.type polygon"})
    check("prefix and arguments are stripped before lookup",
          response.ok and response.result["name"] == "select.type",
          response.error_text)

    print("\n== viewport capture uses the real signature ==")
    response = await bridge.call("capture_viewport", {"width": 960,
                                                      "height": 720})
    check("capture ok", response.ok, response.error_text)
    used = response.result.get("command_used", "")
    check("passes filename as a named argument", "filename:" in used, used)
    check("does not invent width/height",
          "width" not in used and "height" not in used, used)
    check("says the size was not honoured", "note" in response.result,
          str(response.result))
    check("file was actually written",
          os.path.isfile(response.result["image_path"]),
          response.result.get("image_path"))

    response = await bridge.call("capture_viewport", {"command": "no.such.cmd"})
    check("unknown capture command fails cleanly", not response.ok)
    check("points at modo_find_commands",
          "modo_find_commands" in (response.error or {}).get("hint", ""),
          (response.error or {}).get("hint"))
    check("unknown capture command did not crash Modo", not FAKE.engine.crashes,
          str(FAKE.engine.crashes))

    print("\n== activity is announced in Modo's event log ==")
    lx_module = sys.modules["lx"]
    announced = []
    original_out = lx_module.out
    lx_module.out = lambda *args: announced.append(" ".join(str(a) for a in args))
    try:
        response = await bridge.call("run_command", {"command": "item.create mesh"})
        check("call announced", any(line.startswith("mcp > run_command: item.create mesh")
                                    for line in announced), str(announced))
        check("announcement stays out of the response stdout",
              "mcp >" not in response.stdout, repr(response.stdout))
        announced.clear()
        await bridge.call("scene_summary")
        check("payload-less calls announced without noise",
              "mcp > scene_summary" in announced, str(announced))
        announced.clear()
        await bridge.call("run_python", {"code": "x = 1\nRESULT = x",
                                         "purpose": "Creates three cubes joined by a bar"})
        check("stated purpose is announced instead of code",
              any(line == "mcp > run_python: Creates three cubes joined by a bar"
                  for line in announced), str(announced))
        import json as _json
        log_lines = sys.modules["mcpbridge.forensics"].tail(5)
        starts = [_json.loads(l) for l in log_lines if '"op_start"' in l]
        last = starts[-1] if starts else {}
        check("forensic log keeps the purpose",
              last.get("purpose") == "Creates three cubes joined by a bar", str(last))
        check("forensic log still keeps the code",
              "RESULT = x" in last.get("preview", ""), str(last))
        sys.modules["mcpbridge.dispatch"].set_announce(False)
        announced.clear()
        await bridge.call("scene_summary")
        check("announce:false silences it", not announced, str(announced))
    finally:
        sys.modules["mcpbridge.dispatch"].set_announce(True)
        lx_module.out = original_out

    print("\n== protocol robustness ==")
    response = await bridge.call("no_such_op")
    check("unknown op rejected", not response.ok)
    check("unknown op lists ops",
          "scene_summary" in (response.error or {}).get("hint", ""))

    await bridge.close()
    response = await bridge.call("scene_summary")
    check("reconnects after close", response.ok, response.error_text)

    await bridge.close()


def main():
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
