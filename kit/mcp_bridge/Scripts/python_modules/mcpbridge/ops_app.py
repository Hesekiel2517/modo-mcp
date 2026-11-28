# python
"""Ops about Modo itself: undo steps, UI screenshots, restart.

Undo ops (undo_last, rollback) run straight in the idle callback, outside
any command -- app.undo is refused inside one (see steps.py). begin, commit
and undo_status only read and change no scene.

capture_ui grabs Modo's windows with Qt (QWidget.grab). Verified on macOS,
Modo 17.1v1 (2026-11-16): the main window grabs at full Retina resolution in
about 0.25 s, OpenGL viewports included, and needs no screen-recording
permission because it renders the widgets rather than reading the screen.
It never calls QApplication.processEvents(): modo-tools found that doing so
inside a job crashed Modo 17.1.

restart uses Modo's own app.restart (verified to exist on 17.1: "Restart the
program", no arguments). It is scheduled for the idle callback after the
answer has been sent, so the caller learns that the restart is under way.
"""

import os
import sys
import time

from .errors import OpError


# --------------------------------------------------------------------------
# undo
# --------------------------------------------------------------------------

def _steps():
    from . import get_bridge
    bridge = get_bridge()
    if bridge is None or getattr(bridge, "steps", None) is None:
        raise OpError("BridgeStopped", "the bridge is not running")
    return bridge.steps


def op_undo_last(payload):
    return _steps().undo_last()


def op_begin(payload):
    return _steps().begin(str(payload.get("label") or "action")[:80])


def op_commit(payload):
    return _steps().commit()


def op_rollback(payload):
    return _steps().rollback()


def op_undo_status(payload):
    return _steps().status()


# --------------------------------------------------------------------------
# UI screenshots
# --------------------------------------------------------------------------

def _qt():
    """QtWidgets and QtCore: PySide6 on Modo 17, PySide2 on Modo 16."""
    try:
        from PySide6 import QtCore, QtWidgets
    except ImportError:
        try:
            from PySide2 import QtCore, QtWidgets
        except ImportError:
            raise OpError("NoUI", "neither PySide6 nor PySide2 is available "
                          "in this Modo, so its UI cannot be captured")
    return QtWidgets, QtCore


def _top_windows():
    QtWidgets, _ = _qt()
    app = QtWidgets.QApplication.instance()
    if app is None:
        raise OpError("NoUI", "Modo runs without a user interface (headless)")
    windows = [w for w in app.topLevelWidgets()
               if w.isVisible() and w.width() > 40 and w.height() > 40]
    windows.sort(key=lambda w: w.width() * w.height(), reverse=True)
    return windows


def _title(widget):
    title = widget.windowTitle() or widget.objectName() or type(widget).__name__
    return title.replace("\n", " ")[:80]


def op_capture_ui(payload):
    """Screenshot Modo's UI. target: "main" (the main window), "windows"
    (every visible top-level window: main window, floating panels, popovers,
    non-modal dialogs). region: [x, y, w, h] in the main window's logical
    pixels, to crop. max_size: longest edge in pixels of each image."""
    _, QtCore = _qt()

    target = str(payload.get("target") or "main")
    max_size = max(200, min(int(payload.get("max_size") or 1600), 4000))
    region = payload.get("region")
    windows = _top_windows()
    if not windows:
        raise OpError("NoUI", "no visible Modo window to capture")
    chosen = windows[:1] if target == "main" else windows[:8]

    from .ops_exec import _temp_path
    shots = []
    for widget in chosen:
        if region and widget is windows[0]:
            try:
                x, y, w, h = [int(v) for v in region]
            except (TypeError, ValueError):
                raise OpError("ValueError", "region must be [x, y, width, height]")
            pixmap = widget.grab(QtCore.QRect(x, y, w, h))
        else:
            pixmap = widget.grab()
        if pixmap.isNull():
            continue
        ratio = pixmap.devicePixelRatio() or 1.0
        if max(pixmap.width(), pixmap.height()) > max_size:
            pixmap = pixmap.scaled(max_size, max_size,
                                   QtCore.Qt.KeepAspectRatio,
                                   QtCore.Qt.SmoothTransformation)
        path = _temp_path(".png")
        if not pixmap.save(path, "PNG"):
            raise OpError("CaptureFailed", "could not write %s" % path)
        geometry = widget.geometry()
        shots.append({"image_path": path, "title": _title(widget),
                      "kind": type(widget).__name__,
                      "pixels": [pixmap.width(), pixmap.height()],
                      "logical_size": [geometry.width(), geometry.height()],
                      "device_pixel_ratio": ratio})
    if not shots:
        raise OpError("CaptureFailed", "Qt returned empty images")
    return {"shots": shots,
            "note": "Modal dialogs cannot be captured: while one is open "
                    "Modo's main thread, and with it the bridge, waits for it."}


# --------------------------------------------------------------------------
# restart
# --------------------------------------------------------------------------

def _main_title():
    try:
        windows = _top_windows()
        return windows[0].windowTitle() if windows else ""
    except Exception:
        return ""


def unsaved_scenes():
    """Names of open scenes with unsaved changes, as far as Modo says.

    The current scene: the main window title marks it with '*' ("Untitled* -
    Modo17.1v1", verified). Other open scenes: 'query sceneservice
    scene.changed ? <index>' answers a change count (848 for a scene that was
    never saved, verified with scene.N, scene.name and scene.changed by
    index); whether saving resets it to 0 is not verified, so it is only used
    for scenes that are not current. Errs on the side of "unsaved".
    """
    import lx
    from .ops_command import safe_query
    names = []
    title = _main_title()
    head = title.split(" - ")[0] if title else ""
    if head.endswith("*"):
        names.append(head[:-1])
    current = safe_query("query sceneservice scene.name ? current")
    try:
        count = int(safe_query("query sceneservice scene.N ?") or 0)
    except (TypeError, ValueError):
        count = 0
    for index in range(count):
        name = safe_query("query sceneservice scene.name ? %d" % index)
        if not name or name == current or name in names:
            continue
        changed = safe_query("query sceneservice scene.changed ? %d" % index)
        if changed not in (None, 0, "0", False):
            names.append(name)
    return names


def op_restart_info(payload):
    from . import runtime, settings
    from .ops_command import safe_query
    current = safe_query("query sceneservice scene.file ? current")
    return {"pid": os.getpid(), "executable": sys.executable,
            "unsaved": unsaved_scenes(), "current_file": current,
            "autostart": settings.autostart_enabled(),
            "modo": runtime.info().get("modo")}


def op_restart(payload):
    """Schedule app.restart for the idle callback after this answer."""
    from . import get_bridge, settings
    unsaved = unsaved_scenes()
    if unsaved and not payload.get("discard_changes"):
        raise OpError(
            "UnsavedChanges", "unsaved changes in: %s" % ", ".join(unsaved),
            hint="Save first (modo_save_scene), or ask the user whether the "
                 "changes may be discarded and call again with "
                 "discard_changes=true.")
    bridge = get_bridge()
    bridge.pump.after_idle("app.restart", delay_s=0.5)
    return {"restarting": True, "pid": os.getpid(), "unsaved": unsaved,
            "autostart": settings.autostart_enabled(),
            "method": "app.restart"}


# --------------------------------------------------------------------------
# how long Modo needs to draw
# --------------------------------------------------------------------------

def largest_mesh_points():
    """Point count of the scene's largest evaluated mesh, or 0. Used to wait
    long enough before a screenshot: modo-tools measured that Modo draws an
    edited mesh late in step with its size (about 5 microseconds a point)."""
    try:
        import lx
        import modo
        best = 0
        for item in modo.Scene().items("mesh"):
            lx_item = lx.object.Item(item.internalItem)
            scene = lx.object.Scene(lx_item.Context())
            read = lx.object.ChannelRead(scene.Channels(None, 0.0))
            mesh_filter = lx.object.MeshFilter(read.ValueObj(
                lx_item, lx_item.ChannelLookup(lx.symbol.sICHAN_MESH_MESH)))
            best = max(best, lx.object.Mesh(mesh_filter.Generate()).PointCount())
        return best
    except Exception:
        return 0
