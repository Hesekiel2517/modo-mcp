"""Modo's crash while quitting, caused by PySide's per-object property.

Found 2026-11-19 on macOS, Modo 17.1: PySide6 gives every object it wraps a
dynamic property "_PySideInvalidatePtr" whose QVariant calls into Python when
destroyed. Modo destroys its widgets in exit(), after Python, and aborts.
The kit removes the property from every widget while Python still runs.
Here PySide is a stand-in that records what the kit does.
"""

import atexit
import os
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "kit" / "mcp_bridge" / "Scripts" / "python_modules"))

import fakemodo  # noqa: E402
FAKE = fakemodo.install()

from mcpbridge import runtime  # noqa: E402

PASSED, FAILED = [], []


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name
          + (f"   {detail}" if detail and not condition else ""))


class Widget:
    def __init__(self, broken=False):
        self.props = {"_PySideInvalidatePtr": object(), "_q_styleSheetWidgetFont": 1}
        self.broken = broken

    def setProperty(self, name, value):
        if self.broken:
            raise RuntimeError("Internal C++ object already deleted.")
        if value is None:
            self.props.pop(name, None)
        else:
            self.props[name] = value


class App:
    widgets = []

    @classmethod
    def instance(cls):
        return cls.app

    def allWidgets(self):
        return list(App.widgets)


App.app = App()


def install_pyside(name="PySide6"):
    mod = types.ModuleType(name + ".QtWidgets")
    mod.QApplication = App
    sys.modules[name + ".QtWidgets"] = mod
    return mod


def uninstall_pyside():
    for name in ("PySide6.QtWidgets", "PySide2.QtWidgets"):
        sys.modules.pop(name, None)


tmp = tempfile.mkdtemp()
runtime._QT_FIX_OFF = os.path.join(tmp, "qtfix.off")

# -- release ---------------------------------------------------------------
uninstall_pyside()
check("without PySide loaded nothing is touched",
      runtime.release_qt_wrappers("test") == 0)

install_pyside()
App.widgets = [Widget(), Widget(), Widget(broken=True)]
count = runtime.release_qt_wrappers("test")
check("every live widget is released", count == 2, count)
check("PySide's property is gone",
      all("_PySideInvalidatePtr" not in w.props for w in App.widgets[:2]))
check("other properties stay",
      all("_q_styleSheetWidgetFont" in w.props for w in App.widgets[:2]))

App.app = None
check("no QApplication: nothing to do", runtime.release_qt_wrappers() == 0)
App.app = App()

uninstall_pyside()
install_pyside("PySide2")
App.widgets = [Widget()]
check("PySide2 (Modo 16) works too", runtime.release_qt_wrappers() == 1)

with open(runtime._QT_FIX_OFF, "w") as handle:
    handle.write("off\n")
App.widgets = [Widget()]
check("switched off with qtfix.off", runtime.release_qt_wrappers() == 0
      and "_PySideInvalidatePtr" in App.widgets[0].props)
os.remove(runtime._QT_FIX_OFF)

# -- install ---------------------------------------------------------------
registered = []
real_register = atexit.register
atexit.register = lambda fn: registered.append(fn)
try:
    check("installs", runtime.install_qt_quit_fix() is True)
    check("installs only once", runtime.install_qt_quit_fix() is True
          and len(FAKE.listeners.added) == 1 and len(registered) == 1)
finally:
    atexit.register = real_register

listener = FAKE.listeners.added[0]
check("listens for the last window and shutdown",
      hasattr(listener, "sesl_LastWindowClosed")
      and hasattr(listener, "sesl_ShuttingDown"))
check("leaves QuittingUI alone (quit may still need wrappers)",
      "sesl_QuittingUI" not in type(listener).__dict__)

App.widgets = [Widget(), Widget()]
listener.sesl_LastWindowClosed()
check("last window closed releases",
      all("_PySideInvalidatePtr" not in w.props for w in App.widgets))
App.widgets.append(Widget())
listener.sesl_ShuttingDown()
check("shutdown catches widgets touched afterwards",
      "_PySideInvalidatePtr" not in App.widgets[-1].props)
App.widgets.append(Widget())
registered[0]()
check("atexit is the last net",
      "_PySideInvalidatePtr" not in App.widgets[-1].props)

# never raises, even with a broken listener service
state = runtime._state()
state.pop("qt_fix", None)
FAKE.lx.service.Listener = lambda: (_ for _ in ()).throw(RuntimeError("x"))
atexit.register = lambda fn: None
try:
    check("a missing listener service still leaves atexit",
          runtime.install_qt_quit_fix() is True)
finally:
    atexit.register = real_register

# the kit installs it at startup, independent of the bridge
src = (ROOT / "kit/mcp_bridge/Scripts/lxserv/mcp_bridge_cmds.py").read_text()
boot = src[src.index("class CmdBoot"):src.index("class CmdLog")]
check("installed at Modo start before the autostart check",
      boot.index("install_qt_quit_fix") < boot.index("autostart_enabled"))
init = (ROOT / "kit/mcp_bridge/Scripts/python_modules/mcpbridge/__init__.py").read_text()
check("and when the bridge starts", "runtime.install_qt_quit_fix()" in init)

print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
if FAILED:
    for name in FAILED:
        print("  FAILED:", name)
    sys.exit(1)
