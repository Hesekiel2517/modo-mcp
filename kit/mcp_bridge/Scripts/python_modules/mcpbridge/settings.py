# python
"""Persistent per-user settings for the menu toggles.

Stored as flag files in ~/.modo_mcp, the approach the yt_bridge kit uses for
its checkbox options: its notes record that user.defNew opens a modal dialog
on some Modo builds, which would block the main thread -- and with it this
bridge. A file next to the token and the forensic log has no such risk.
"""

import os

DATA_DIR = os.path.join(os.path.expanduser("~"), ".modo_mcp")
_ANNOUNCE_OFF = os.path.join(DATA_DIR, "announce.off")


def announce_enabled():
    """Event-log announcements are on unless explicitly switched off."""
    return not os.path.exists(_ANNOUNCE_OFF)


def set_announce(enabled):
    try:
        if enabled:
            if os.path.exists(_ANNOUNCE_OFF):
                os.remove(_ANNOUNCE_OFF)
        else:
            if not os.path.isdir(DATA_DIR):
                os.makedirs(DATA_DIR)
            with open(_ANNOUNCE_OFF, "w") as handle:
                handle.write("off\n")
        return True
    except (OSError, IOError):
        return False


_AUTOSTART_ON = os.path.join(DATA_DIR, "autostart.on")


def autostart_enabled():
    """Off unless switched on: a bridge that runs code should not start
    with every Modo session without the user having asked for it."""
    return os.path.exists(_AUTOSTART_ON)


def set_autostart(enabled):
    try:
        if enabled:
            if not os.path.isdir(DATA_DIR):
                os.makedirs(DATA_DIR)
            with open(_AUTOSTART_ON, "w") as handle:
                handle.write("on\n")
        elif os.path.exists(_AUTOSTART_ON):
            os.remove(_AUTOSTART_ON)
        return True
    except (OSError, IOError):
        return False
