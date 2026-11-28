"""Windows-specific behaviour, checked on any platform.

Two things differ on Windows in ways that matter here:

* SO_REUSEADDR lets a second socket bind a port that is already in use, so
  another program could take over the bridge's port and read the token the
  MCP server sends. The bridge must use SO_EXCLUSIVEADDRUSE there instead.
* Paths use backslashes. Paths passed inside Modo command strings are
  converted to forward slashes, which Modo accepts on every platform.
"""

import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "kit" / "mcp_bridge" / "Scripts" / "python_modules"))

import fakemodo  # noqa: E402

FAKE = fakemodo.install()

from mcpbridge import netserver, ops_exec  # noqa: E402

PASSED, FAILED = [], []


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name
          + (f"   {detail}" if detail and not condition else ""))


class RecordingSocket:
    def __init__(self):
        self.options = []

    def setsockopt(self, level, option, value):
        self.options.append(option)


print("\n== listening socket ==")
# SO_EXCLUSIVEADDRUSE only exists in Windows builds of Python; provide a
# stand-in value so the Windows branch can be exercised anywhere.
had_exclusive = hasattr(socket, "SO_EXCLUSIVEADDRUSE")
if not had_exclusive:
    socket.SO_EXCLUSIVEADDRUSE = -5
try:
    sock = RecordingSocket()
    mode = netserver.configure_listener(sock, platform="win32")
    check("Windows uses the exclusive mode", mode == "exclusive")
    check("Windows sets SO_EXCLUSIVEADDRUSE",
          socket.SO_EXCLUSIVEADDRUSE in sock.options, str(sock.options))
    check("Windows never sets SO_REUSEADDR",
          socket.SO_REUSEADDR not in sock.options, str(sock.options))
finally:
    if not had_exclusive:
        del socket.SO_EXCLUSIVEADDRUSE

for platform in ("darwin", "linux"):
    sock = RecordingSocket()
    netserver.configure_listener(sock, platform=platform)
    check(f"{platform} keeps SO_REUSEADDR for quick restarts",
          sock.options == [socket.SO_REUSEADDR], str(sock.options))

print("\n== paths inside Modo commands ==")
check("backslashes become forward slashes",
      ops_exec.modo_path(r"C:\Users\alex\Temp\a.png") == "C:/Users/alex/Temp/a.png")
check("Mac and Linux paths are left alone",
      ops_exec.modo_path("/Users/alex/a.png") == "/Users/alex/a.png")

WINDOWS_TEMP = r"C:\Users\alex\AppData\Local\Temp\modo_mcp\shot.png"
recorded = []
real_eval = FAKE.lx.eval


def record(command):
    recorded.append(command)
    if command.startswith("query") or "query " in command:
        return real_eval(command)
    return None


FAKE.lx.eval = record
real_temp = ops_exec._temp_path
ops_exec._temp_path = lambda suffix: WINDOWS_TEMP
try:
    try:
        ops_exec.op_capture_viewport({})
    except Exception:
        pass  # no file appears in this simulation; only the command matters
    capture = [c for c in recorded if "gl.snapshot" in c]
    check("screenshot command gets a forward-slash path",
          capture and "C:/Users/alex/AppData/Local/Temp/modo_mcp/shot.png" in capture[-1]
          and "\\" not in capture[-1], str(capture[-1:]))

    recorded.clear()
    ops_exec.op_save_scene({"path": r"C:\Projects\demo\scene.lxo", "overwrite": True})
    save = [c for c in recorded if "scene.saveAs" in c]
    check("save command gets a forward-slash path",
          save and "C:/Projects/demo/scene.lxo" in save[-1] and "\\" not in save[-1],
          str(save))

    recorded.clear()
    ops_exec.op_render({})
    export = [c for c in recorded if "render.export" in c]
    check("render export gets a forward-slash path",
          export and "\\" not in export[-1], str(export))
finally:
    FAKE.lx.eval = real_eval
    ops_exec._temp_path = real_temp

print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
sys.exit(1 if FAILED else 0)
