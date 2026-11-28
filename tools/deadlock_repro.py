#!/usr/bin/env python3
"""Reproduce the GIL deadlock, and test whether Modo's telnet port avoids it.

Runs OUTSIDE Modo. Opens a scene containing Python-based mesh operations
(e.g. a qkCableKit sample scene) and cycles scene commands, either through
the bridge (Python on Modo's main thread -- the deadlock-prone path) or
through Modo's built-in telnet server (native execution -- the candidate fix).

    # baseline: expected to hang sooner or later
    python3 tools/deadlock_repro.py --scene ~/cables.lxo --mode bridge

    # candidate fix: should never hang if telnet executes natively
    python3 tools/deadlock_repro.py --scene ~/cables.lxo --mode telnet

WARNING: this deliberately provokes a deadlock. Save all work in Modo first;
a hang means force-quitting Modo. In telnet mode, Modo's telnet server listens
on ALL network interfaces, without a password, for as long as the test runs.
Use a trusted network, ideally with the macOS firewall on.

Exit codes: 0 = all iterations completed, 2 = hang detected, 1 = setup error.
"""

from __future__ import annotations

import argparse
import asyncio
import random
import socket
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))

from modo_mcp import watchdog  # noqa: E402
from modo_mcp.bridge import BridgeError, ModoBridge  # noqa: E402

SEQUENCE = ["scene.open {scene}", "WAIT", "scene.new", "scene.close",
            "scene.close"]


class TelnetClient:
    """Minimal line client for Modo's telnet server in raw mode.

    The reply format is not documented. Rather than assume one, this reads
    until the server goes quiet, and prints the first reply verbatim so the
    format can be learned from a real run.
    """

    def __init__(self, port: int, host: str = "127.0.0.1"):
        self.sock = socket.create_connection((host, port), timeout=5)
        self.sock.settimeout(0.3)
        self.drain()  # discard any banner

    def drain(self, idle: float = 0.3, total: float = 2.0) -> str:
        chunks, started, last = [], time.time(), time.time()
        while time.time() - started < total:
            try:
                data = self.sock.recv(65536)
            except socket.timeout:
                if chunks and time.time() - last >= idle:
                    break
                continue
            if not data:
                break
            chunks.append(data)
            last = time.time()
        return b"".join(chunks).decode("utf-8", "replace")

    def send(self, line: str, timeout: float) -> str | None:
        """Send one command; None means no reply within timeout (hang)."""
        self.sock.sendall((line + "\n").encode("utf-8"))
        started = time.time()
        while time.time() - started < timeout:
            reply = self.drain(total=min(2.0, timeout))
            if reply:
                return reply
        return None

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


async def bridge_command(bridge: ModoBridge, command: str, timeout: float):
    """Returns True if the command returned (ok or error), False on hang."""
    bridge.watchdog_s = 0  # this script does its own diagnosis
    try:
        response = await bridge.call("run_command", {"command": command},
                                     timeout_ms=int(timeout * 1000))
    except BridgeError:
        return False
    if not response.ok:
        print(f"      (command failed: {response.error_text.splitlines()[0]})")
    return True


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--scene", required=True, type=Path,
                        help="scene with Python-based mesh operations")
    parser.add_argument("--mode", choices=("bridge", "telnet"), required=True)
    parser.add_argument("--iterations", type=int, default=20)
    parser.add_argument("--timeout", type=float, default=20.0,
                        help="seconds without a reply that count as a hang")
    parser.add_argument("--wait", type=float, default=1.5,
                        help="seconds to let the scene evaluate after opening")
    parser.add_argument("--port", type=int, default=15678, help="bridge port")
    args = parser.parse_args()

    scene = args.scene.expanduser().resolve()
    if not scene.is_file():
        print(f"Scene not found: {scene}")
        return 1

    bridge = ModoBridge(port=args.port)
    try:
        await bridge.call("scene_summary", timeout_ms=5000)
    except BridgeError as exc:
        print(f"Bridge not reachable: {exc}")
        return 1

    telnet = None
    telnet_port = random.randint(40000, 59000)
    if args.mode == "telnet":
        print(f"Opening Modo's telnet server on port {telnet_port} "
              "(listens on all interfaces until the test ends).")
        ok = await bridge_command(
            bridge, f"telnet.listen port:{telnet_port} raw:true open:true", 10)
        if not ok:
            print("Could not open the telnet server.")
            return 1
        await asyncio.sleep(0.5)
        telnet = TelnetClient(telnet_port)

    print(f"Mode: {args.mode}, {args.iterations} iterations, scene: {scene.name}")
    first_reply_shown = False
    try:
        for iteration in range(1, args.iterations + 1):
            for step in SEQUENCE:
                if step == "WAIT":
                    await asyncio.sleep(args.wait)
                    continue
                command = step.format(scene=f'"{scene}"')
                started = time.time()
                if telnet:
                    reply = telnet.send("!!" + command, args.timeout)
                    returned = reply is not None
                    if returned and not first_reply_shown:
                        print(f"      first telnet reply, verbatim: {reply!r}")
                        first_reply_shown = True
                else:
                    returned = await bridge_command(bridge, command, args.timeout)
                took = time.time() - started

                if not returned:
                    print(f"  [{iteration}] {command}: NO REPLY after "
                          f"{args.timeout:.0f}s -- sampling Modo...")
                    diagnosis = await watchdog.diagnose(args.port, command)
                    print(f"\nRESULT: hang in {args.mode} mode on iteration "
                          f"{iteration}.")
                    print(f"Diagnosis: {diagnosis.kind}")
                    print(diagnosis.summary)
                    if diagnosis.sample_file:
                        print(f"Sample saved to {diagnosis.sample_file}")
                    return 2
                print(f"  [{iteration}] {command.split()[0]}: {took:.2f}s")
        print(f"\nRESULT: {args.iterations} iterations in {args.mode} mode, "
              "no hang.")
        return 0
    finally:
        if telnet:
            telnet.close()
            # Close the port again; only possible if Modo still answers.
            closed = await bridge_command(
                bridge, f"telnet.listen port:{telnet_port} raw:true open:false", 10)
            if not closed:
                print(f"Could not close the telnet server on port {telnet_port}; "
                      "it closes when Modo quits.")
        await bridge.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
