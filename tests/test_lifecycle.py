"""Bridge lifecycle: restart, reload, port conflicts.

Guards "Address already in use" on mcpBridge.start. The socket thread outlives
a kit reload but module globals do not, so a reloaded kit used to lose the
handle to its own listener while the port stayed occupied.
"""

import importlib
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "kit" / "mcp_bridge" / "Scripts" / "python_modules"))

import fakemodo  # noqa: E402
fakemodo.install()

import mcpbridge  # noqa: E402

PORT = 15702
PASSED, FAILED = [], []


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name
          + (f"   {detail}" if detail and not condition else ""))


def port_open(port):
    probe = socket.socket()
    probe.settimeout(0.5)
    try:
        probe.connect(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        probe.close()


print("\n== start / stop ==")
mcpbridge.start(port=PORT, log=lambda m: None)
check("listening after start", port_open(PORT))
check("status reports running", mcpbridge.status()["running"])
check("stop returns True", mcpbridge.stop() is True)
check("port released", not port_open(PORT))
check("stop again returns False", mcpbridge.stop() is False)

print("\n== restart on the same port ==")
mcpbridge.start(port=PORT, log=lambda m: None)
check("restart works", port_open(PORT))

print("\n== start while already running adopts the old instance ==")
messages = []
mcpbridge.start(port=PORT, log=messages.append)
check("no bind error on double start", port_open(PORT))
check("previous instance was stopped explicitly",
      any("previous instance" in m for m in messages), str(messages))
check("still exactly one server", mcpbridge.status()["port"] == PORT)

print("\n== survives a module reload ==")
before = mcpbridge.status()["port"]
importlib.reload(mcpbridge)
after = mcpbridge.status()
check("reloaded module still sees the server", after.get("running") is True,
      str(after))
check("same port", after.get("port") == before)
messages = []
mcpbridge.start(port=PORT, log=messages.append)
check("start after reload does not hit EADDRINUSE", port_open(PORT))
check("reloaded start stopped the orphan",
      any("previous instance" in m for m in messages), str(messages))
mcpbridge.stop()

print("\n== a port held by someone else fails clearly ==")
squatter = socket.socket()
squatter.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
squatter.bind(("127.0.0.1", PORT))
squatter.listen(1)
try:
    mcpbridge.start(port=PORT, log=lambda m: None)
    check("raises on occupied port", False, "no exception")
except RuntimeError as exc:
    text = str(exc)
    check("raises on occupied port", True)
    check("message names the port", str(PORT) in text, text)
    check("message suggests mcpBridge.stop", "mcpBridge.stop" in text, text)
    check("message offers another port", "port:" in text, text)
except OSError as exc:
    check("raw OSError is translated", False, str(exc))
finally:
    squatter.close()

check("failed start leaves no half-live server",
      mcpbridge.get_bridge() is None or not mcpbridge.get_bridge().is_running())

print("\n== token is required by default ==")
import asyncio
import os
import stat
import tempfile
sys.path.insert(0, str(ROOT / "server"))
from mcpbridge import authtoken  # noqa: E402
from modo_mcp.bridge import BridgeError, ModoBridge  # noqa: E402

with tempfile.TemporaryDirectory() as tmp:
    path = os.path.join(tmp, "sub", "bridge_token")
    first = authtoken.load_or_create(path=path)
    check("token created", bool(first) and len(first) >= 32, first)
    mode = stat.S_IMODE(os.stat(path).st_mode)
    check("token file is owner-only", mode == 0o600, oct(mode))
    check("token is stable across starts",
          authtoken.load_or_create(path=path) == first)
    check("explicit token wins and is persisted",
          authtoken.load_or_create("custom-secret", path=path) == "custom-secret"
          and authtoken.read(path) == "custom-secret")

mcpbridge.start(port=PORT, log=lambda m: None)
check("status reports a required token",
      mcpbridge.status().get("token_required") is True)


async def handshake(token):
    bridge = ModoBridge(port=PORT, token=token)
    try:
        await bridge._connect()
        return "ok"
    except BridgeError as exc:
        return str(exc)
    finally:
        await bridge.close()

check("server reads the token file and connects",
      asyncio.run(handshake(None)) == "ok")
wrong = asyncio.run(handshake("not-the-token"))
check("a wrong token is refused", "AuthError" in wrong, wrong)
check("the refusal explains where the token lives",
      "bridge_token" in wrong, wrong)
mcpbridge.stop()

print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
sys.exit(1 if FAILED else 0)
