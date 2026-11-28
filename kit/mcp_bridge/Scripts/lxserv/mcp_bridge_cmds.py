# python
"""Modo commands that drive the bridge.

    mcpBridge.start [port] [token] [undoOpen] [undoClose] [announce]
    mcpBridge.stop                   stop listening
    mcpBridge.status                 report state into the event log
    mcpBridge.pump                   drain queued jobs (manual pump fallback)
    mcpBridge.exec                   run one queued job (fired by the pump)
    mcpBridge.execRead               ditto, for read-only jobs

Command class layout follows the lxu.command.BasicCommand pattern used by the
existing lxserv plugins in the kit collection. The module-reload dance mirrors
ExportShaderTree.py: reload submodules before the package so each package's
`from .x import y` rebinds to freshly reloaded code, otherwise editing the
bridge would need a Modo restart.
"""

import os
import sys

import lx
import lxifc
import lxu.command

import importlib.util
from importlib import reload, import_module

# The package is reachable as 'mcpbridge' when index.cfg imports
# Scripts/python_modules, and as 'python_modules.mcpbridge' when only Scripts
# is imported. Kit config varies between installs (and a manual copy into a
# user script folder gets neither), so resolve it rather than assume.
_HERE = os.path.dirname(os.path.abspath(__file__))
_PYTHON_MODULES = os.path.normpath(os.path.join(_HERE, "..", "python_modules"))
if os.path.isdir(_PYTHON_MODULES) and _PYTHON_MODULES not in sys.path:
    sys.path.append(_PYTHON_MODULES)

_PACKAGE = None
for _candidate in ("mcpbridge", "python_modules.mcpbridge"):
    try:
        # find_spec only locates the package -- it does not execute it. Heavy
        # imports while lxserv parses the kit have been observed to crash Modo
        # on Windows at startup, so the real import waits until first use.
        if importlib.util.find_spec(_candidate) is not None:
            _PACKAGE = _candidate
            break
    except (ImportError, ValueError):
        continue

BRIDGE_SUBMODULES = [
    "protocol", "errors", "undo", "filters_table", "channels", "walker",
    "ops_scene", "ops_command", "ops_exec", "dispatch", "pump", "netserver",
    "forensics", "authtoken", "settings", "runtime", "helpers", "steps",
    "ops_app", "instances",
]

BRIDGE = None


def _import_or_reload(module_name, do_reload):
    if do_reload and module_name in sys.modules:
        reload(sys.modules[module_name])
    elif module_name not in sys.modules:
        import_module(module_name)
    return sys.modules[module_name]


def load_bridge(force_reload=False):
    """Import (or reload) the bridge package on first command execution."""
    global BRIDGE
    if _PACKAGE is None:
        raise RuntimeError(
            "mcpbridge package not found. Expected it at %s -- check that the "
            "kit installed completely and that index.cfg imports Scripts and "
            "Scripts/python_modules." % _PYTHON_MODULES)
    if BRIDGE is None or force_reload:
        # Submodules first, package last, so each `from . import x` rebinds to
        # freshly reloaded code instead of needing a Modo restart.
        for name in BRIDGE_SUBMODULES:
            _import_or_reload("%s.%s" % (_PACKAGE, name), force_reload)
        BRIDGE = _import_or_reload(_PACKAGE, force_reload)
    return BRIDGE


def log(message):
    """Single logging entry point -- event log if possible, stdout otherwise."""
    try:
        lx.out(message)
    except Exception:
        print(message)


# --------------------------------------------------------------------------
# State notifier
#
# Lets the top-bar button turn orange the moment the bridge starts, however it
# was started (the button itself, Start in the menu, or Start with Modo).
# Without it, Modo only re-queries a button's state when it happens to redraw.
# Pattern taken from Foundry's own cmd_AlertSystem.py.
# --------------------------------------------------------------------------

NOTIFIER_NAME = "mcpBridge.notifier"


class StateNotifier(lxifc.Notifier):
    # Shared across instances on purpose: any instance can notify every
    # client, which is how Foundry's AlertsNotifier works too.
    clients = {}

    def noti_Name(self):
        return NOTIFIER_NAME

    def noti_AddClient(self, event):
        self.clients[event.__peekobj__()] = event

    def noti_RemoveClient(self, event):
        try:
            del self.clients[event.__peekobj__()]
        except KeyError:
            pass

    def Notify(self, flags):
        for key in list(self.clients):
            try:
                lx.object.CommandEvent(self.clients[key]).Event(flags)
            except Exception:
                pass


def notify_state():
    """Tell every button and checkbox bound to the bridge state to redraw."""
    try:
        StateNotifier().Notify(lx.symbol.fCMDNOTIFY_CHANGE_ALL)
    except Exception:
        pass


class _Notifying(object):
    """Mixin: register the command's UI controls with the state notifier."""

    def cmd_NotifyAddClient(self, argument, object):
        if getattr(self, "_notifier", None) is None:
            self._notifier = lx.service.NotifySys().Spawn(NOTIFIER_NAME, "")
        self._notifier.AddClient(object)

    def cmd_NotifyRemoveClient(self, object):
        if getattr(self, "_notifier", None) is not None:
            self._notifier.RemoveClient(object)


class CmdStart(lxu.command.BasicCommand):
    def __init__(self):
        lxu.command.BasicCommand.__init__(self)
        self.dyna_Add("port", lx.symbol.sTYPE_INTEGER)
        self.basic_SetFlags(0, lx.symbol.fCMDARG_OPTIONAL)
        self.dyna_Add("token", lx.symbol.sTYPE_STRING)
        self.basic_SetFlags(1, lx.symbol.fCMDARG_OPTIONAL)
        self.dyna_Add("reload", lx.symbol.sTYPE_BOOLEAN)
        self.basic_SetFlags(2, lx.symbol.fCMDARG_OPTIONAL)
        # Undo grouping is opt-in and never guessed -- see undo.py.
        self.dyna_Add("undoOpen", lx.symbol.sTYPE_STRING)
        self.basic_SetFlags(3, lx.symbol.fCMDARG_OPTIONAL)
        self.dyna_Add("undoClose", lx.symbol.sTYPE_STRING)
        self.basic_SetFlags(4, lx.symbol.fCMDARG_OPTIONAL)
        # Each operation as a line in the event log; off with announce:false.
        self.dyna_Add("announce", lx.symbol.sTYPE_BOOLEAN)
        self.basic_SetFlags(5, lx.symbol.fCMDARG_OPTIONAL)

    def cmd_Flags(self):
        return lx.symbol.fCMD_UI  # not undoable, no scene change

    def basic_Execute(self, msg, flags):
        port = self.dyna_Int(0) if self.dyna_IsSet(0) else None
        token = self.dyna_String(1) if self.dyna_IsSet(1) else None
        do_reload = self.dyna_Bool(2) if self.dyna_IsSet(2) else False
        undo_open = self.dyna_String(3) if self.dyna_IsSet(3) else None
        undo_close = self.dyna_String(4) if self.dyna_IsSet(4) else None
        bridge = load_bridge(force_reload=do_reload)
        if self.dyna_IsSet(5):
            announce = self.dyna_Bool(5)
        else:
            announce = sys.modules[_PACKAGE + ".settings"].announce_enabled()

        try:
            server = bridge.start(port=port, token=token, log=log,
                                  undo_open=undo_open, undo_close=undo_close,
                                  announce=announce)
        except Exception as exc:
            log("mcp_bridge: start failed: %s" % exc)
            raise
        log("mcp_bridge: ready on %s:%d (pump=%s, token required)"
            % (server.host, server.port, server.pump.strategy_name))
        notify_state()
        # Shown every time, deliberately: whoever starts the bridge should
        # know what it permits.
        log("mcp_bridge: WARNING connected AI clients can run Python and "
            "Modo commands with your user permissions. Save your work, keep "
            "tool approval on in your client, and run mcpBridge.stop when "
            "done.")


class CmdStop(lxu.command.BasicCommand):
    def cmd_Flags(self):
        return lx.symbol.fCMD_UI

    def basic_Execute(self, msg, flags):
        bridge = load_bridge()
        log("mcp_bridge: stopped" if bridge.stop()
            else "mcp_bridge: was not running")
        notify_state()


class CmdStatus(lxu.command.BasicCommand):
    def cmd_Flags(self):
        return lx.symbol.fCMD_UI

    def basic_Execute(self, msg, flags):
        bridge = load_bridge()
        state = bridge.status()
        log("mcp_bridge status: " + ", ".join(
            "%s=%s" % (k, v) for k, v in sorted(state.items())))


class CmdExec(lxu.command.BasicCommand):
    """Executes one queued job.

    THE point of this command is its flags. Modo only allows geometry edits
    inside a command execution context -- outside one, a LayerScan cannot be
    opened for any mesh, and pushing the edit through anyway can take the
    application down. The idle callback is not such a context, so it fires this
    command instead of doing the work itself.

    fCMD_MODEL declares that the scene is modified; fCMD_UNDO puts the work on
    the undo stack. This is the same pair every scene-modifying command in the
    reference kits uses.
    """

    def cmd_Flags(self):
        return lx.symbol.fCMD_MODEL | lx.symbol.fCMD_UNDO

    def basic_Execute(self, msg, flags):
        load_bridge().pump_once(max_jobs=1)


class CmdExecRead(lxu.command.BasicCommand):
    """Executes one queued read-only job.

    Same role as mcpBridge.exec but declared fCMD_UI, so querying the scene
    does not push an empty entry onto the undo stack.
    """

    def cmd_Flags(self):
        return lx.symbol.fCMD_UI

    def basic_Execute(self, msg, flags):
        load_bridge().pump_once(max_jobs=1)


class CmdPump(lxu.command.BasicCommand):
    """Manual main-thread pump.

    Needed when idle scheduling is unavailable (see pump.py). Bind it to a key
    or a form button if mcpBridge.status reports pump=manual. Carries model
    flags so that manually pumped geometry edits work too.
    """

    def cmd_Flags(self):
        return lx.symbol.fCMD_MODEL | lx.symbol.fCMD_UNDO

    def basic_Execute(self, msg, flags):
        bridge = load_bridge()
        count = bridge.pump_once()
        if count:
            log("mcp_bridge: processed %d queued request(s)" % count)


# --------------------------------------------------------------------------
# Menu commands
#
# Toggles follow the yt_bridge kit's working pattern: an optional boolean
# argument flagged fCMDARG_QUERY, answered in cmd_Query through a ValueArray,
# so a form can show it as a checkbox that reflects the live state.
# --------------------------------------------------------------------------

class _Toggle(_Notifying, lxu.command.BasicCommand):
    LABEL = "option"

    def __init__(self):
        lxu.command.BasicCommand.__init__(self)
        self.dyna_Add("state", lx.symbol.sTYPE_BOOLEAN)
        self.basic_SetFlags(0, lx.symbol.fCMDARG_OPTIONAL
                            | lx.symbol.fCMDARG_QUERY)

    def cmd_Flags(self):
        return lx.symbol.fCMD_UI

    def is_on(self):
        raise NotImplementedError

    def set_on(self, on):
        raise NotImplementedError

    def basic_Execute(self, msg, flags):
        target = bool(self.dyna_Bool(0)) if self.dyna_IsSet(0) else not self.is_on()
        try:
            self.set_on(target)
        except Exception as exc:
            log("mcp_bridge: %s could not be switched: %s" % (self.LABEL, exc))
            return
        log("mcp_bridge: %s %s" % (self.LABEL, "ON" if self.is_on() else "OFF"))
        notify_state()

    def cmd_Query(self, index, vaQuery):
        try:
            if index == 0:
                va = lx.object.ValueArray()
                va.set(vaQuery)
                va.AddInt(1 if self.is_on() else 0)
        except Exception:
            pass
        return lx.result.OK


class CmdRunning(_Toggle):
    """Checkbox 'Bridge Running': shows the state and starts or stops it."""

    LABEL = "bridge"

    def is_on(self):
        try:
            return bool(load_bridge().status().get("running"))
        except Exception:
            return False

    def set_on(self, on):
        bridge = load_bridge()
        if on and not self.is_on():
            settings = sys.modules[_PACKAGE + ".settings"]
            server = bridge.start(log=log, announce=settings.announce_enabled())
            log("mcp_bridge: ready on %s:%d (pump=%s)"
                % (server.host, server.port, server.pump.strategy_name))
        elif not on and self.is_on():
            bridge.stop()


class CmdAnnounce(_Toggle):
    """Checkbox 'Announce Calls in Event Log', remembered across sessions."""

    LABEL = "event log announcements"

    def is_on(self):
        load_bridge()
        return sys.modules[_PACKAGE + ".settings"].announce_enabled()

    def set_on(self, on):
        load_bridge()
        sys.modules[_PACKAGE + ".settings"].set_announce(on)
        # Apply to a running bridge immediately, not only on the next start.
        sys.modules[_PACKAGE + ".dispatch"].set_announce(on)


class CmdAutostart(_Toggle):
    """Checkbox 'Start with Modo'. Off by default."""

    LABEL = "start with Modo"

    def is_on(self):
        load_bridge()
        return sys.modules[_PACKAGE + ".settings"].autostart_enabled()

    def set_on(self, on):
        load_bridge()
        sys.modules[_PACKAGE + ".settings"].set_autostart(on)


class CmdBoot(lxu.command.BasicCommand):
    """Run by Modo at startup (StartupCommands in the kit's config).

    Starts the bridge only when 'Start with Modo' is switched on; otherwise it
    only checks for a file and returns. Never raises: a failure here must not
    disturb Modo's startup.
    """

    def cmd_Flags(self):
        return lx.symbol.fCMD_UI

    def basic_Execute(self, msg, flags):
        try:
            bridge = load_bridge()
            # Independent of the bridge: keeps Modo from crashing at quit
            # when any kit touched Modo's widgets through PySide.
            try:
                sys.modules[_PACKAGE + ".runtime"].install_qt_quit_fix()
            except Exception:
                pass
            settings = sys.modules[_PACKAGE + ".settings"]
            if not settings.autostart_enabled():
                return
            if bridge.status().get("running"):
                return
            server = bridge.start(log=log, announce=settings.announce_enabled())
            log("mcp_bridge: started with Modo on %s:%d (pump=%s)"
                % (server.host, server.port, server.pump.strategy_name))
            notify_state()
        except Exception as exc:
            log("mcp_bridge: could not start with Modo: %s. Use the menu to "
                "start it." % exc)


class CmdLog(lxu.command.BasicCommand):
    """Print the most recent bridge activity into the event log."""

    def __init__(self):
        lxu.command.BasicCommand.__init__(self)
        self.dyna_Add("count", lx.symbol.sTYPE_INTEGER)
        self.basic_SetFlags(0, lx.symbol.fCMDARG_OPTIONAL)

    def cmd_Flags(self):
        return lx.symbol.fCMD_UI

    def basic_Execute(self, msg, flags):
        import json
        count = self.dyna_Int(0) if self.dyna_IsSet(0) else 15
        bridge = load_bridge()
        lines = bridge.log_tail(max(1, min(count, 200)))
        if not lines:
            log("mcp_bridge: no activity recorded yet")
            return
        log("mcp_bridge: last %d log entries" % len(lines))
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                log("  " + line[:200])
                continue
            text = "  %s  %s" % (entry.get("t", ""), entry.get("event", ""))
            if entry.get("op"):
                text += "  " + entry["op"]
            if entry.get("purpose"):
                text += ": " + entry["purpose"][:120]
            elif entry.get("preview"):
                text += ": " + entry["preview"][:120]
            if entry.get("message"):
                text += "  (" + entry["message"][:120] + ")"
            log(text)


def _open_with_system(path):
    """Open a file or folder with the operating system's default handler."""
    import os
    import subprocess
    if sys.platform == "darwin":
        subprocess.Popen(["open", path])
    elif sys.platform.startswith("win"):
        os.startfile(path)
    else:
        subprocess.Popen(["xdg-open", path])


class CmdMenu(_Toggle):
    """The single toolbar button "MCP": orange while the bridge runs, and a
    click opens the menu.

    Modo paints a button orange only for a toggle -- a command with a
    queryable on/off argument drawn with BooleanStyle "button". A toggle
    normally flips its value when clicked, but what a click does is up to the
    command. So this one answers the query with the bridge state (Modo paints
    the button accordingly) and, when clicked, opens the menu instead of
    switching anything. The state notifier makes Modo ask again on every
    start and stop.
    """

    LABEL = "MCP menu"

    def is_on(self):
        try:
            return bool(load_bridge().status().get("running"))
        except Exception:
            return False

    def set_on(self, on):
        pass  # never changes state; see basic_Execute

    def basic_Execute(self, msg, flags):
        lx.eval("!!attr.formPopover {mcpBridge_Popover:sheet}")
        # A click can make Modo draw the toggled value until it asks again.
        notify_state()


class CmdHelp(lxu.command.BasicCommand):
    """Open the kit's documentation page in the default browser.

    The page ships inside the kit (docs/index.html), so it works offline and
    always matches the installed version.
    """

    def cmd_Flags(self):
        return lx.symbol.fCMD_UI

    def basic_Execute(self, msg, flags):
        import os
        page = os.path.normpath(os.path.join(_HERE, "..", "..", "docs", "index.html"))
        if not os.path.isfile(page):
            log("mcp_bridge: documentation not found at %s" % page)
            return
        try:
            _open_with_system(page)
        except Exception as exc:
            log("mcp_bridge: could not open %s: %s" % (page, exc))


class CmdOpenFolder(lxu.command.BasicCommand):
    """Open ~/.modo_mcp, where the token, log and settings live."""

    def cmd_Flags(self):
        return lx.symbol.fCMD_UI

    def basic_Execute(self, msg, flags):
        import os
        load_bridge()
        folder = sys.modules[_PACKAGE + ".settings"].DATA_DIR
        if not os.path.isdir(folder):
            os.makedirs(folder)
        try:
            _open_with_system(folder)
        except Exception as exc:
            log("mcp_bridge: could not open %s: %s" % (folder, exc))


# One dot only: every command in the reference kit collection uses exactly one
# (item.create, poly.bevel, playblast.run). Multi-dot names are not the Modo
# convention and are not reliably resolved.
lx.bless(StateNotifier, NOTIFIER_NAME)
lx.bless(CmdStart, "mcpBridge.start")
lx.bless(CmdStop, "mcpBridge.stop")
lx.bless(CmdStatus, "mcpBridge.status")
lx.bless(CmdPump, "mcpBridge.pump")
lx.bless(CmdExec, "mcpBridge.exec")
lx.bless(CmdExecRead, "mcpBridge.execRead")
# Each name is blessed exactly once: the yt_bridge kit found that a second
# bless of the same name fails and aborts the rest of the module.
lx.bless(CmdRunning, "mcpBridge.running")
lx.bless(CmdAnnounce, "mcpBridge.announce")
lx.bless(CmdLog, "mcpBridge.log")
lx.bless(CmdOpenFolder, "mcpBridge.openFolder")
lx.bless(CmdHelp, "mcpBridge.help")
lx.bless(CmdMenu, "mcpBridge.menu")
lx.bless(CmdAutostart, "mcpBridge.autostart")
lx.bless(CmdBoot, "mcpBridge.boot")
