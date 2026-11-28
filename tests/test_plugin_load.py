"""Simulates how Modo loads the lxserv plugin.

The 'Unknown Command' failure mode is invisible to the integration test, which
imports mcpbridge directly and never exercises the plugin file. This test walks
the actual path: parse the kit's index.cfg, set sys.path from its <import>
entries, exec the lxserv module, and confirm the commands bless.
"""

import os
import sys
import types
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KIT = ROOT / "kit" / "mcp_bridge"
sys.path.insert(0, str(ROOT / "tests"))

import fakemodo  # noqa: E402

PASSED, FAILED = [], []


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name
          + (f"   {detail}" if detail and not condition else ""))


def import_paths_from_cfg():
    """Exactly what Modo reads from index.cfg to build its script paths."""
    root = ET.parse(KIT / "index.cfg").getroot()
    return [node.text.strip() for node in root.findall("import")]


def load(scenario, paths):
    """Exec the lxserv file with only the given paths available."""
    for name in [m for m in sys.modules
                 if m == "mcpbridge" or m.startswith("mcpbridge.")
                 or m.startswith("python_modules")]:
        del sys.modules[name]

    saved = list(sys.path)
    sys.path[:] = [p for p in saved if "mcp_bridge" not in p]
    for path in paths:
        sys.path.insert(0, str(KIT / path))

    blessed = {}
    fake = fakemodo.install()
    fake.lx.bless = lambda cls, name: blessed.__setitem__(name, cls)

    module = types.ModuleType("mcp_bridge_cmds")
    plugin = KIT / "Scripts" / "lxserv" / "mcp_bridge_cmds.py"
    module.__file__ = str(plugin)
    try:
        exec(compile(plugin.read_text(), str(plugin), "exec"), module.__dict__)
    except Exception as exc:
        check(f"{scenario}: plugin loads", False, f"{type(exc).__name__}: {exc}")
        sys.path[:] = saved
        return None, {}

    check(f"{scenario}: plugin loads", True)
    # sys.path deliberately left as Modo would leave it -- the caller restores
    # it once it is done exercising the module.
    module._saved_sys_path = saved
    return module, blessed


print("\n== index.cfg declares the paths Modo needs ==")
paths = import_paths_from_cfg()
check("index.cfg imports Scripts (so lxserv is scanned)", "Scripts" in paths,
      str(paths))

print("\n== load exactly as the kit config specifies ==")
module, blessed = load("kit config", paths)
expected = {"mcpBridge.start", "mcpBridge.stop", "mcpBridge.status",
            "mcpBridge.pump", "mcpBridge.exec", "mcpBridge.execRead",
            "mcpBridge.running", "mcpBridge.announce", "mcpBridge.log",
            "mcpBridge.openFolder", "mcpBridge.help", "mcpBridge.autostart",
            "mcpBridge.boot", "mcpBridge.menu"}
commands_only = {k for k in blessed if k != "mcpBridge.notifier"}
check("all commands bless", commands_only == expected, str(set(blessed)))
check("command names use one dot",
      all(name.count(".") == 1 for name in blessed), str(list(blessed)))

if module:
    print("\n== package resolves and commands construct ==")
    bridge = module.load_bridge()
    check("bridge package imported", bridge is not None
          and hasattr(bridge, "start"))
    for name, cls in sorted(blessed.items()):
        try:
            instance = cls()
            check(f"{name} constructs", True)
        except Exception as exc:
            check(f"{name} constructs", False, f"{type(exc).__name__}: {exc}")
            continue
        # Argument declaration order must line up with the basic_SetFlags
        # indices, or optional flags land on the wrong argument.
        names = getattr(instance, "_names", [])
        flags = getattr(instance, "_flags", [])
        check(f"{name}: flags match declared args", len(names) == len(flags),
              f"{names} vs {flags}")
    # Geometry edits are only legal inside a command declared as modifying the
    # scene. Getting these flags wrong is what made mesh edits crash Modo.
    import fakemodo as _fm
    lx_mod = sys.modules["lx"]
    for name in ("mcpBridge.exec", "mcpBridge.pump"):
        flags = blessed[name]().cmd_Flags()
        check(f"{name} declares fCMD_MODEL",
              bool(flags & lx_mod.symbol.fCMD_MODEL), str(flags))
        check(f"{name} declares fCMD_UNDO",
              bool(flags & lx_mod.symbol.fCMD_UNDO), str(flags))
    read_flags = blessed["mcpBridge.execRead"]().cmd_Flags()
    check("mcpBridge.execRead stays fCMD_UI (no undo noise)",
          read_flags == lx_mod.symbol.fCMD_UI, str(read_flags))

    start = blessed["mcpBridge.start"]()
    check("start declares its arguments in order",
          start._names == ["port", "token", "reload", "undoOpen", "undoClose",
                           "announce"],
          str(start._names))
    check("start args are all optional",
          all(f != 0 for f in start._flags), str(start._flags))

if module:
    sys.path[:] = module._saved_sys_path

print("\n== survives a leaner path setup (Scripts only) ==")
module2, blessed2 = load("Scripts only", ["Scripts"])
if module2:
    try:
        module2.load_bridge()
        check("Scripts only: package still resolves", True)
    except Exception as exc:
        check("Scripts only: package still resolves", False, str(exc))
check("Scripts only: commands bless",
      {k for k in blessed2 if k != "mcpBridge.notifier"} == expected,
      str(set(blessed2)))
if module2:
    sys.path[:] = module2._saved_sys_path

print("\n== menu toggles behave like checkboxes ==")
# Same mechanics as the yt_bridge kit's working toggles: a queryable boolean
# argument, answered through cmd_Query into a ValueArray.
import tempfile as _tempfile
module, blessed = load("menu", import_paths_from_cfg())
if module:
    bridge_pkg = module.load_bridge()
    settings = sys.modules[module._PACKAGE + ".settings"]
    original_flag = settings._ANNOUNCE_OFF
    settings._ANNOUNCE_OFF = os.path.join(_tempfile.mkdtemp(), "announce.off")
    try:
        def query(command):
            answer = []
            command.cmd_Query(0, answer)
            return answer

        for name in ("mcpBridge.running", "mcpBridge.announce"):
            command = blessed[name]()
            check(f"{name} argument is optional and queryable",
                  command._flags[0] & 1 and command._flags[0] & 2,
                  str(command._flags))

        running = blessed["mcpBridge.running"]()
        check("running reports off before start", query(running) == [0])
        # Toggle on without an argument, as a click on the checkbox does.
        bridge_pkg.start = (lambda real: (lambda **kw: real(port=15711, **kw)))(
            bridge_pkg.start)
        running.basic_Execute(None, 0)
        check("click starts the bridge", query(running) == [1],
              str(bridge_pkg.status()))
        running.basic_Execute(None, 0)
        check("second click stops it", query(running) == [0])

        announce = blessed["mcpBridge.announce"]()
        check("announce on by default", query(announce) == [1])
        announce.basic_Execute(None, 0)
        check("click switches announcements off", query(announce) == [0])
        check("setting is persisted", os.path.exists(settings._ANNOUNCE_OFF))
        check("running bridge picks it up at once",
              sys.modules[module._PACKAGE + ".dispatch"].ANNOUNCE is False)
        announce.basic_Execute(None, 0)
        check("and back on", query(announce) == [1]
              and not os.path.exists(settings._ANNOUNCE_OFF))

        settings._AUTOSTART_ON = os.path.join(_tempfile.mkdtemp(), "autostart.on")
        autostart = blessed["mcpBridge.autostart"]()
        boot = blessed["mcpBridge.boot"]()
        check("start with Modo is off by default", query(autostart) == [0])
        boot.basic_Execute(None, 0)
        check("startup hook does nothing while it is off",
              not bridge_pkg.status().get("running"))
        autostart.basic_Execute(None, 0)
        check("checkbox switches it on and persists",
              query(autostart) == [1] and os.path.exists(settings._AUTOSTART_ON))
        boot.basic_Execute(None, 0)
        check("startup hook starts the bridge when on",
              bridge_pkg.status().get("running") is True, str(bridge_pkg.status()))
        boot.basic_Execute(None, 0)
        check("a second startup call leaves it running",
              bridge_pkg.status().get("running") is True)
        bridge_pkg.stop()
        autostart.basic_Execute(None, 0)
        check("and off again", query(autostart) == [0]
              and not os.path.exists(settings._AUTOSTART_ON))
    finally:
        settings._ANNOUNCE_OFF = original_flag
        try:
            bridge_pkg.stop()
        except Exception:
            pass
    sys.path[:] = module._saved_sys_path

    print("\n== the top-bar button follows the bridge state ==")
    # Foundry's notifier pattern: controls register through
    # cmd_NotifyAddClient; a state change fires CommandEvent.Event on each.
    check("state notifier is registered",
          "mcpBridge.notifier" in blessed or any(
              getattr(c, "__name__", "") == "StateNotifier" for c in blessed.values()),
          str(list(blessed)))
    lx_mod = sys.modules["lx"]
    running = blessed["mcpBridge.running"]()
    client = object()
    running.cmd_NotifyAddClient(0, client)
    check("toggle subscribes its control", any(
        client in spawned.clients for _, spawned in lx_mod.service.NotifySys().spawned))

    class Event:
        def __peekobj__(self):
            return id(self)

    event = Event()
    module.StateNotifier().noti_AddClient(event)
    fired = lx_mod.object.CommandEvent.fired
    fired.clear()
    module.notify_state()
    check("notify reaches registered controls",
          any(c is event for c, _ in fired), str(fired))

    calls = []
    original_notify = module.notify_state
    module.notify_state = lambda: calls.append(1)
    try:
        # bridge_pkg.start is already pinned to a test port above.
        running.basic_Execute(None, 0)
        check("starting from the toggle notifies", len(calls) == 1, str(calls))
        blessed["mcpBridge.stop"]().basic_Execute(None, 0)
        check("stopping from the menu notifies too", len(calls) == 2, str(calls))
    finally:
        module.notify_state = original_notify
        try:
            bridge_pkg.stop()
        except Exception:
            pass
    module.StateNotifier().noti_RemoveClient(event)

    print("\n== MCP button: orange while running, click opens the menu ==")
    menu_cmd = blessed["mcpBridge.menu"]()
    check("MCP argument is optional and queryable (drawn as a toggle)",
          menu_cmd._flags[0] & 1 and menu_cmd._flags[0] & 2, str(menu_cmd._flags))
    check("reports off while stopped", query(menu_cmd) == [0])
    bridge_pkg.start()  # pinned to a test port above
    try:
        check("reports on while running, so Modo paints it orange",
              query(menu_cmd) == [1])
        evaluated = []
        real_eval = lx_mod.eval
        lx_mod.eval = lambda command: evaluated.append(command)
        try:
            menu_cmd.basic_Execute(None, 0)
        finally:
            lx_mod.eval = real_eval
        check("click opens the menu popover",
              evaluated == ["!!attr.formPopover {mcpBridge_Popover:sheet}"], str(evaluated))
        check("click does not stop the bridge",
              bridge_pkg.status().get("running") is True)
    finally:
        bridge_pkg.stop()

    print("\n== help opens the shipped documentation ==")
    opened = []
    module._open_with_system = opened.append
    blessed["mcpBridge.help"]().basic_Execute(None, 0)
    check("help opens a file", len(opened) == 1, str(opened))
    check("it is the kit's docs/index.html",
          opened and opened[0].endswith(os.path.join("docs", "index.html"))
          and os.path.isfile(opened[0]), str(opened))

print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
sys.exit(1 if FAILED else 0)
