# python
"""Shared secret between the bridge and the MCP server.

Required by default. The first version made the token optional and off, so
any process on the machine could connect to a port that executes arbitrary
Python. Cinema 4D's built-in MCP server requires a token and delivers it to
the client automatically; the same is possible here with less machinery,
because the kit and the MCP server always run as the same user on the same
machine: the kit writes the token to a file only that user can read, and the
server reads it from there. Nothing has to be copied into any configuration.

Same trust model as Maxon's: keep the file private. Anyone who can read it
can drive Modo. On macOS and Linux the file is created owner-only (0600). On
Windows those permission bits have no effect; the file is protected by the
access rights of the user profile it lives in, which by default keep other
accounts out.
"""

import os
import secrets

TOKEN_FILE = os.path.join(os.path.expanduser("~"), ".modo_mcp", "bridge_token")


def load_or_create(explicit=None, path=TOKEN_FILE):
    """Return the token to require, creating and persisting one if needed.

    An explicit token wins and is written to the file, so the server -- which
    reads the file -- stays in step without separate configuration.
    """
    if explicit:
        _write(path, explicit)
        return explicit
    existing = read(path)
    if existing:
        return existing
    token = secrets.token_urlsafe(32)
    _write(path, token)
    return token


def read(path=TOKEN_FILE):
    try:
        with open(path, "r") as handle:
            value = handle.read().strip()
        return value or None
    except (OSError, IOError):
        return None


def _write(path, value):
    directory = os.path.dirname(path)
    if directory and not os.path.isdir(directory):
        os.makedirs(directory)
    # Create with owner-only permissions from the start, rather than writing
    # first and tightening afterwards, so there is no window where the file
    # is readable by others.
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(path, flags, 0o600)
    try:
        os.write(fd, value.encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
