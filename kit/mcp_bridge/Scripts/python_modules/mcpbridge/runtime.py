# python
"""What the bridge knows about the Modo it runs in, and crash hygiene.

Three things live here:

* Versions. Modo 17.1 ships Python 3.10.10 (verified 2026-10-08); the server
  used to assume 3.9 and rejected valid 3.10 code. The kit now reports the
  interpreter it actually runs on, and the server checks code against that.
  The kit's own code stays 3.9-compatible so it still loads in Modo 16.

* faulthandler. A segfault inside Modo leaves no Python traceback. With
  faulthandler enabled, the Python stack of every thread is written to
  ~/.modo_mcp/faulthandler.log at the moment of the crash, so the line of
  script that triggered it is known afterwards. It chains to the previous
  handler, so macOS crash reports are still written. Off with the flag file
  ~/.modo_mcp/faulthandler.off.

* Clean shutdown. Most of the Modo crash reports collected in October 2026
  were crashes while Modo quit, with the bridge's socket threads still alive.
  They were not shown to be the cause, but a listener that is still accepting
  while the interpreter is torn down is an avoidable risk, so the bridge is
  stopped from an atexit hook.
"""

import os
import sys

from .settings import DATA_DIR

FAULT_LOG = os.path.join(DATA_DIR, "faulthandler.log")
_FAULT_OFF = os.path.join(DATA_DIR, "faulthandler.off")
_STATE_KEY = "_mcp_bridge_runtime"


def _state():
    state = getattr(sys, _STATE_KEY, None)
    if state is None:
        state = {}
        setattr(sys, _STATE_KEY, state)
    return state


def python_version():
    return list(sys.version_info[:3])


def modo_version():
    """Modo's version as reported by the platform service, or None.

    Read once on the main thread (from start()) and cached: the handshake that
    reports it runs on a socket thread, which must not call into Modo.
    """
    state = _state()
    if "modo" in state:
        return state["modo"]
    value = None
    try:
        import lx
        platform = lx.service.Platform()
        version = platform.AppVersion()
        try:
            build = platform.AppBuild()
        except Exception:
            build = None
        value = {"version": int(version), "build": build}
    except Exception:
        value = None
    state["modo"] = value
    return value


def info():
    return {"python": python_version(), "modo": _state().get("modo"),
            "pid": os.getpid()}


# -- faulthandler ----------------------------------------------------------

def faulthandler_enabled_setting():
    return not os.path.exists(_FAULT_OFF)


def set_faulthandler(enabled):
    try:
        if enabled:
            if os.path.exists(_FAULT_OFF):
                os.remove(_FAULT_OFF)
        else:
            if not os.path.isdir(DATA_DIR):
                os.makedirs(DATA_DIR)
            with open(_FAULT_OFF, "w") as handle:
                handle.write("off\n")
        apply_faulthandler()
        return True
    except (OSError, IOError):
        return False


def apply_faulthandler():
    """Enable or disable faulthandler to match the setting. Never raises."""
    state = _state()
    try:
        import faulthandler
    except Exception:
        return False
    try:
        if not faulthandler_enabled_setting():
            if state.get("fault_file") is not None:
                faulthandler.disable()
                try:
                    state["fault_file"].close()
                except Exception:
                    pass
                state["fault_file"] = None
            return False
        if state.get("fault_file") is not None:
            return True
        if not os.path.isdir(DATA_DIR):
            os.makedirs(DATA_DIR)
        _trim(FAULT_LOG, 256 * 1024)
        # The file object must stay referenced: faulthandler keeps only its
        # descriptor, and a collected file would close it.
        handle = open(FAULT_LOG, "a", encoding="utf-8")
        import time
        handle.write("\n--- session pid %d %s ---\n"
                     % (os.getpid(), time.strftime("%Y-%m-%d %H:%M:%S")))
        handle.flush()
        faulthandler.enable(file=handle, all_threads=True)
        state["fault_file"] = handle
        return True
    except Exception:
        return False


def faulthandler_active():
    return _state().get("fault_file") is not None


def _trim(path, limit):
    try:
        if os.path.getsize(path) > limit:
            with open(path, "rb") as handle:
                handle.seek(-limit // 2, os.SEEK_END)
                tail = handle.read()
            with open(path, "wb") as handle:
                handle.write(tail)
    except OSError:
        pass


# -- clean shutdown --------------------------------------------------------

def register_shutdown(stop):
    """Stop the bridge when the interpreter exits. Registered once per
    process; a kit reload replaces the function, not the registration."""
    state = _state()
    state["stop"] = stop
    if state.get("atexit"):
        return
    import atexit

    def _at_exit():
        fn = _state().get("stop")
        if fn is None:
            return
        try:
            fn()
        except Exception:
            pass

    atexit.register(_at_exit)
    state["atexit"] = True


# -- PySide quit crash -----------------------------------------------------
#
# Modo 17.1 on macOS aborts while quitting, after everything is saved, with
# QVariant::~QVariant -> std::terminate under QWidget::~QWidget in exit().
# Found 2026-11-19: PySide6 gives every C++ object it wraps a dynamic
# property "_PySideInvalidatePtr", a QVariant whose destructor calls back
# into Python. Modo's widgets are destroyed in exit(), after Python is gone,
# so every widget that any kit (or the bridge) ever touched through PySide (topLevelWidgets,
# allWidgets, activeWindow, a dialog's parent ...) crashes Modo then.
# Verified live: a fresh Modo quits cleanly; after one allWidgets() it
# crashes on Cmd+Q; with the property removed again it quits cleanly.
# Removing the property while Python still runs fixes it for all kits.
# Off with the flag file ~/.modo_mcp/qtfix.off.

_QT_PROPERTY = "_PySideInvalidatePtr"
_QT_FIX_OFF = os.path.join(DATA_DIR, "qtfix.off")


def qt_quit_fix_enabled():
    return not os.path.exists(_QT_FIX_OFF)


def release_qt_wrappers(reason=""):
    """Remove PySide's property from every live widget. Returns how many
    were released. Only when PySide is already loaded: if no kit imported
    it, nothing was wrapped. Never raises.

    Releasing invalidates the Python wrappers (the widgets themselves stay):
    a kit still holding one gets 'already deleted' -- harmless while Modo
    quits, which is the only time this runs."""
    if not qt_quit_fix_enabled():
        return 0
    widgets_mod = sys.modules.get("PySide6.QtWidgets") or \
        sys.modules.get("PySide2.QtWidgets")
    if widgets_mod is None:
        return 0
    count = 0
    try:
        app = widgets_mod.QApplication.instance()
        if app is None:
            return 0
        for widget in app.allWidgets():
            try:
                widget.setProperty(_QT_PROPERTY, None)
                count += 1
            except Exception:
                pass
    except Exception:
        pass
    try:
        from . import forensics
        forensics.write("qt_release", {"reason": reason, "widgets": count})
    except Exception:
        pass
    return count


def install_qt_quit_fix():
    """Release the wrappers when Modo quits: when the last window closed,
    again on ShuttingDown and from atexit, in case a kit touched widgets in
    between. Not on QuittingUI: a kit could still need its wrappers there.
    Verified 2026-11-19 on Cmd+Q: all three fire with Python and the
    QApplication alive (257 widgets released, then 5 and 5).
    Installed once per process. Never raises."""
    state = _state()
    if state.get("qt_fix"):
        return True
    ok = False
    try:
        import lx
        import lxifc

        class QuitListener(lxifc.SessionListener):
            def sesl_LastWindowClosed(self):
                release_qt_wrappers("last_window_closed")

            def sesl_ShuttingDown(self):
                release_qt_wrappers("shutting_down")

        listener = QuitListener()
        com = lx.object.Unknown(listener)
        lx.service.Listener().AddListener(com)
        state["qt_listener"] = (listener, com)
        ok = True
    except Exception:
        pass
    try:
        import atexit
        atexit.register(lambda: release_qt_wrappers("atexit"))
        ok = True
    except Exception:
        pass
    state["qt_fix"] = ok
    return ok
