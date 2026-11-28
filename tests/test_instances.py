"""Several Modo instances, several chats.

Kit: each bridge takes the first free port from 15678 on and announces
itself in ~/.modo_mcp/instances/<pid>.json. Server: picks a free instance per
chat, records its claim in a .lease file, refuses instances other chats use
unless take_over, and makes sure a reused port is not mistaken for the old
Modo. Process ids of live processes stand in for Modo instances here.
"""

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(ROOT / "kit" / "mcp_bridge" / "Scripts" / "python_modules"))

import fakemodo  # noqa: E402
fakemodo.install()

import mcpbridge  # noqa: E402
from mcpbridge import instances as kit_instances, protocol, forensics  # noqa: E402
from modo_mcp import instances, server  # noqa: E402
from modo_mcp.bridge import BridgeError, ModoBridge  # noqa: E402

PASSED, FAILED = [], []


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name
          + (f"   {detail}" if detail and not condition else ""))


TMP = tempfile.mkdtemp()
kit_instances.INSTANCES_DIR = TMP
instances.INSTANCES_DIR = TMP
instances.AUTOSTART_FLAG = os.path.join(TMP, "autostart.on")
log_path = os.path.join(TMP, "bridge.log")
forensics.configure(log_path)

BASE = 15930
protocol.DEFAULT_PORT = BASE
protocol.PORT_RANGE = 3


def squat(port):
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", port))
    sock.listen(1)
    return sock


def entries():
    return {name: json.load(open(os.path.join(TMP, name)))
            for name in os.listdir(TMP) if name.endswith(".json")}


# == kit ==================================================================
print("\n== kit: free port and registry ==")
first = squat(BASE)
try:
    bridge = mcpbridge.start(log=lambda m: None, log_file=log_path)
    check("takes the next free port when the first is busy",
          bridge.port == BASE + 1, bridge.port)
    reg = entries().get(f"{os.getpid()}.json")
    check("announces itself", reg is not None and reg["port"] == BASE + 1, entries())
    check("with pid, kit version and executable",
          reg and reg["pid"] == os.getpid() and reg["kit"] == mcpbridge.__version__
          and reg["executable"] == sys.executable, reg)
    with open(log_path) as handle:
        lines = [json.loads(l) for l in handle if l.strip()]
    check("the shared log carries the pid",
          lines and all(l.get("pid") == os.getpid() for l in lines), lines[-1:])
    check("and the port it listens on",
          any(l["event"] == "listening" and l["port"] == BASE + 1 for l in lines))
    mcpbridge.stop()
    check("stop removes the announcement", f"{os.getpid()}.json" not in entries())

    second, third = squat(BASE + 1), squat(BASE + 2)
    try:
        mcpbridge.start(log=lambda m: None)
        check("all ports busy raises", False)
    except RuntimeError as exc:
        check("all ports busy raises, naming the range",
              f"{BASE}-{BASE + 2}" in str(exc), str(exc))
    finally:
        second.close()
        third.close()

    try:
        mcpbridge.start(port=BASE, log=lambda m: None)
        check("an explicit busy port is not replaced by another", False)
    except RuntimeError as exc:
        check("an explicit busy port is not replaced by another",
              str(BASE) in str(exc))
finally:
    first.close()

# a dead process's file for the port this bridge binds is dropped
with open(os.path.join(TMP, "999999.json"), "w") as handle:
    json.dump({"pid": 999999, "port": BASE}, handle)
bridge = mcpbridge.start(log=lambda m: None)
check("stale entry on the same port is dropped", "999999.json" not in entries())
mcpbridge.stop()

# == server: registry and leases =========================================
print("\n== server: instances and leases ==")
for name in os.listdir(TMP):
    if name.endswith((".json", ".lease")):
        os.remove(os.path.join(TMP, name))

dead = subprocess.Popen([sys.executable, "-c", "pass"])
dead.wait()
sleeper_a = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
sleeper_b = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
other_server = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])


def announce(pid, port, executable="/Applications/Modo17.1v1.app/Contents/MacOS/Modo17.1v1"):
    with open(os.path.join(TMP, f"{pid}.json"), "w") as handle:
        json.dump({"pid": pid, "port": port, "host": "127.0.0.1",
                   "started": time.time() - 90, "executable": executable}, handle)


def lease(pid, holder, idle=0.0):
    now = time.time()
    with open(os.path.join(TMP, f"{pid}.lease"), "w") as handle:
        json.dump({"server_pid": holder, "since": now - idle,
                   "last_used": now - idle}, handle)


try:
    announce(sleeper_b.pid, BASE + 1)
    announce(sleeper_a.pid, BASE)
    announce(dead.pid, BASE + 2)
    lease(dead.pid, other_server.pid)
    found = instances.list_instances()
    check("lists running instances by port",
          [i.pid for i in found] == [sleeper_a.pid, sleeper_b.pid], found)
    check("a dead Modo's files are removed",
          not os.path.exists(os.path.join(TMP, f"{dead.pid}.json"))
          and not os.path.exists(os.path.join(TMP, f"{dead.pid}.lease")))
    check("the default port counts as the main instance",
          found[0].is_default is False and instances.Instance(1, 15678).is_default)

    lease(sleeper_a.pid, other_server.pid)
    check("a live chat's fresh claim counts",
          instances.held_by_other(sleeper_a.pid) is not None)
    lease(sleeper_a.pid, other_server.pid, idle=instances.LEASE_IDLE_S + 5)
    check("an idle claim expires", instances.held_by_other(sleeper_a.pid) is None)
    lease(sleeper_a.pid, dead.pid)
    check("a claim of a closed chat is void", instances.held_by_other(sleeper_a.pid) is None)

    # == server: choosing ================================================
    print("\n== server: choosing an instance ==")
    server.PINNED = False
    lease(sleeper_a.pid, other_server.pid)
    problem = asyncio.run(server._ensure_instance())
    check("picks the free instance when the main one is taken",
          problem is None and server._selected == sleeper_b.pid, problem)
    check("and points the bridge at its port",
          server._bridge.port == BASE + 1 and server._bridge.expected_pid == sleeper_b.pid)
    mine = json.load(open(os.path.join(TMP, f"{sleeper_b.pid}.lease")))
    check("and claims it", mine["server_pid"] == os.getpid())
    check("the list marks it",
          "used by this chat" in instances.describe(instances.find(pid=sleeper_b.pid)))

    lease(sleeper_b.pid, other_server.pid)
    problem = asyncio.run(server._ensure_instance())
    check("taken over while idle: says so and lets go",
          problem and "taken over" in problem and server._selected is None, problem)
    problem = asyncio.run(server._ensure_instance())
    check("all instances busy: explains and offers launch",
          problem and "modo_launch_instance" in problem and "take_over" in problem,
          problem)

    text = asyncio.run(server.modo_use_instance(pid=sleeper_a.pid))
    check("use_instance refuses a busy one without take_over",
          "in use by another chat" in text and server._selected is None, text)
    asyncio.run(server.modo_use_instance(pid=sleeper_a.pid, take_over=True))
    check("take_over claims it", server._selected == sleeper_a.pid
          and json.load(open(os.path.join(TMP, f"{sleeper_a.pid}.lease")))["server_pid"]
          == os.getpid())
    asyncio.run(server.modo_use_instance(port=BASE + 1, take_over=True))
    check("switching releases the previous claim",
          not os.path.exists(os.path.join(TMP, f"{sleeper_a.pid}.lease"))
          and server._selected == sleeper_b.pid)

    os.remove(os.path.join(TMP, f"{sleeper_b.pid}.json"))
    problem = asyncio.run(server._ensure_instance())
    check("its Modo quit: chooses again", problem is None
          and server._selected == sleeper_a.pid, (problem, server._selected))

    instances.release_all()
    check("leaving releases this chat's claims",
          not any(n.endswith(".lease") and json.load(open(os.path.join(TMP, n)))
                  ["server_pid"] == os.getpid() for n in os.listdir(TMP)))

    for name in os.listdir(TMP):
        os.remove(os.path.join(TMP, name))
    asyncio.run(server._select(None))
    problem = asyncio.run(server._ensure_instance())
    check("no announcements (old kit): default port as before",
          problem is None and server._selected is None
          and server._bridge.port == server.PORT, server._bridge.port)

    server.PINNED = True
    check("MODO_MCP_PORT pins the server",
          "pinned" in asyncio.run(server.modo_use_instance(pid=1)))
    server.PINNED = False

    # == launching =====================================================
    print("\n== launching ==")
    real_platform = sys.platform
    try:
        sys.platform = "darwin"
        cmd = instances.launch_command("/Applications/Modo17.1v1.app/Contents/MacOS/Modo17.1v1")
        check("macOS: a new instance with open -n and -dbon:noconfig",
              cmd == ["open", "-n", "-a", "/Applications/Modo17.1v1.app",
                      "--args", "-dbon:noconfig"], cmd)
        from modo_mcp import restart
        cmd = restart.launch_command("/Applications/Modo17.1v1.app/Contents/MacOS/Modo17.1v1")
        check("restart relaunch also uses open -n (another Modo may run)",
              cmd[:3] == ["open", "-n", "-a"], cmd)
        sys.platform = "win32"
        cmd = instances.launch_command(r"C:\Program Files\Modo\modo.exe")
        check("Windows: the exe with the flag",
              cmd == [r"C:\Program Files\Modo\modo.exe", "-dbon:noconfig"], cmd)
    finally:
        sys.platform = real_platform

    text = asyncio.run(server.modo_launch_instance())
    check("launch needs autostart", "autostart" in text, text)
    open(instances.AUTOSTART_FLAG, "w").close()
    text = asyncio.run(server.modo_launch_instance())
    check("launch needs a running Modo that reported its path",
          "Start Modo yourself" in text, text)

    announce(sleeper_a.pid, BASE)
    launched = []
    real_launch = instances.launch

    def fake_launch(exe, separate=True):
        launched.append((exe, separate))
        announce(sleeper_b.pid, BASE + 1)

    instances.launch = fake_launch
    try:
        text = asyncio.run(server.modo_launch_instance(wait_s=5))
    finally:
        instances.launch = real_launch
    check("launch starts the reported executable with separate settings",
          launched == [("/Applications/Modo17.1v1.app/Contents/MacOS/Modo17.1v1", True)],
          launched)
    check("and this chat uses the new instance",
          server._selected == sleeper_b.pid and "new Modo instance" in text, text)
finally:
    for proc in (sleeper_a, sleeper_b, other_server):
        proc.kill()
        proc.wait()

# == bridge: a port that changed hands ====================================
print("\n== bridge: expected process ==")
bridge = mcpbridge.start(port=BASE, log=lambda m: None)


async def hello(expected):
    client = ModoBridge(port=BASE, token=bridge.token)
    client.expected_pid = expected
    try:
        await client._connect()
        return client.server_info.get("pid")
    finally:
        await client.close()

try:
    check("connects to the expected Modo", asyncio.run(hello(os.getpid())) == os.getpid())
    try:
        asyncio.run(hello(os.getpid() + 1))
        check("refuses another Modo on the same port", False)
    except BridgeError as exc:
        check("refuses another Modo on the same port", "another Modo" in str(exc), str(exc))
finally:
    mcpbridge.stop()

# == shared log =========================================================
print("\n== shared log ==")
from modo_mcp import crashes  # noqa: E402
from datetime import datetime  # noqa: E402
log = [
    {"t": "2026-11-19 10:00:00", "event": "op_start", "op": "run_python", "id": "r-1", "pid": 100},
    {"t": "2026-11-19 10:00:05", "event": "session", "pid": 200},
    {"t": "2026-11-19 10:00:06", "event": "op_start", "op": "run_python", "id": "r-1", "pid": 200},
    {"t": "2026-11-19 10:00:07", "event": "op_ok", "op": "run_python", "id": "r-1", "pid": 200},
    {"t": "2026-11-19 10:00:09", "event": "op_ok", "op": "run_python", "id": "r-1", "pid": 100},
]
check("another instance starting does not end a running op",
      crashes.died_ops(log) == [], crashes.died_ops(log))
log2 = log[:3]
died = crashes.died_ops(log2)
at = datetime(2026, 11, 19, 10, 0, 10)
check("a crash is matched to its own instance's op",
      crashes.unfinished_op(log2, at, died=died, pid=100)["pid"] == 100
      and crashes.unfinished_op(log2, at, died=died, pid=300) is None)
old = [{"t": "2026-11-19 10:00:00", "event": "op_start", "op": "x", "id": "r-1"},
       {"t": "2026-11-19 10:00:05", "event": "session", "pid": 7}]
check("lines from older kits keep the old rule",
      len(crashes.died_ops(old)) == 1)

with open(log_path, "w") as handle:
    handle.write('{"event": "a", "pid": %d}\n' % os.getpid())
    handle.write('{"event": "b", "pid": %d1}\n' % os.getpid())
    handle.write('{"event": "c"}\n')
forensics.configure(log_path)
check("the log tool shows this Modo's lines only",
      [json.loads(l)["event"] for l in forensics.tail()][:2] == ["a", "c"], forensics.tail())

print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
if FAILED:
    for name in FAILED:
        print("  FAILED:", name)
    sys.exit(1)
