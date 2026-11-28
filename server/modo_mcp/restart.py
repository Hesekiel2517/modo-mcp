"""Restart Modo and wait for its bridge to come back.

Two ways, chosen by what is safe:

* No unsaved changes: the kit runs Modo's own app.restart (verified to exist
  on 17.1, "Restart the program") from its idle callback, after it has
  answered. Modo quits and starts itself again with the same setup.
* Unsaved changes the user agreed to discard: app.restart would stop at the
  "save changes?" dialog, so this process ends Modo instead (terminate, then
  kill if it has not quit after 10 s) and starts the same executable again.

Either way the new Modo's bridge must start by itself (the kit's "Start with
Modo" setting); this checks that first. Then it waits for a bridge whose
process id differs from the old one. The whole call stays under a minute:
clients give up on a tool call after about 60 s.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from typing import Any, Awaitable, Callable

CallFn = Callable[..., Awaitable[tuple[bool, Any, str]]]


def alive(pid: int) -> bool:
    if not pid or pid <= 0:
        return False
    if not sys.platform.startswith("win"):
        # A Modo this process started (discard path) is our child: reap it
        # once it has quit, or it stays a zombie that looks alive.
        try:
            done, _ = os.waitpid(pid, os.WNOHANG)
            if done == pid:
                return False
        except ChildProcessError:
            pass
        except OSError:
            pass
    if sys.platform.startswith("win"):
        try:
            out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                                 capture_output=True, text=True, timeout=10)
            return str(pid) in out.stdout
        except (OSError, subprocess.SubprocessError):
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def terminate(pid: int, grace_s: float = 10.0) -> bool:
    """End Modo. True once the process is gone."""
    try:
        if sys.platform.startswith("win"):
            subprocess.run(["taskkill", "/PID", str(pid)], capture_output=True,
                           timeout=10)
        else:
            os.kill(pid, signal.SIGTERM)
    except (OSError, subprocess.SubprocessError):
        pass
    deadline = time.time() + grace_s
    while time.time() < deadline:
        if not alive(pid):
            return True
        time.sleep(0.25)
    try:
        if sys.platform.startswith("win"):
            subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True, timeout=10)
        else:
            os.kill(pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    time.sleep(0.5)
    return not alive(pid)


def launch_command(executable: str, extra_args: list[str] | None = None) -> list[str]:
    """How to start Modo again from its executable path. On macOS with
    'open -n': while another Modo instance runs, plain 'open' would only
    bring that one to the front."""
    extra = list(extra_args or [])
    if sys.platform == "darwin" and ".app/" in executable:
        bundle = executable[:executable.index(".app/") + len(".app")]
        return ["open", "-n", "-a", bundle] + (["--args"] + extra if extra else [])
    return [executable] + extra


def launch(executable: str, extra_args: list[str] | None = None) -> None:
    command = launch_command(executable, extra_args)
    kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL,
                              "stdout": subprocess.DEVNULL,
                              "stderr": subprocess.DEVNULL}
    if sys.platform.startswith("win"):
        kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED, NEW_GROUP
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(command, **kwargs)


async def wait_for_new_bridge(bridge, old_pid: int, deadline: float) -> int | None:
    """Poll until a bridge from a different process answers; its pid.
    Each attempt is limited to the time left, so the call ends on time."""
    await bridge.close()
    saved_timeout = getattr(bridge, "connect_timeout", 5.0)
    while time.time() < deadline:
        left = deadline - time.time()
        if left < 0.5:
            break
        bridge.connect_timeout = min(saved_timeout, max(0.5, left / 2))
        try:
            async with bridge._lock:
                await bridge._ensure()
            pid = bridge.server_info.get("pid")
            if pid and pid != old_pid:
                bridge.connect_timeout = saved_timeout
                return int(pid)
            await bridge.close()
        except Exception:
            await bridge.close()
        await asyncio.sleep(min(1.0, max(0.0, deadline - time.time())))
    bridge.connect_timeout = saved_timeout
    return None


async def restart(bridge, call: CallFn, discard_changes: bool,
                  wait_s: int, extra_args: list[str] | None = None) -> str:
    started = time.time()
    ok, info, _ = await call("restart_info", {})
    if not ok:
        return f"Cannot restart: Modo's bridge did not answer.\n{info}"
    old_pid = int(info.get("pid") or 0)
    unsaved = info.get("unsaved") or []
    executable = info.get("executable") or ""
    if old_pid <= 0:
        return ("Not restarted: the bridge did not report Modo's process id "
                "(a kit older than 0.4.0?). Update the kit, or restart Modo "
                "by hand.")

    if unsaved and not discard_changes:
        return ("Not restarted: unsaved changes in " + ", ".join(unsaved) +
                ". Save first (modo_save_scene), or -- only if the user agrees "
                "to lose them -- call again with discard_changes=true.")
    if not info.get("autostart"):
        return ("Not restarted: the bridge does not start with Modo, so it "
                "could not reconnect afterwards. Turn it on first with "
                "modo_run_command('mcpBridge.autostart true') (or MCP menu > "
                "Start with Modo), then call modo_restart again.")

    if unsaved:
        # app.restart would stop at Modo's "save changes?" dialog.
        name = os.path.basename(executable).lower()
        if (not executable or not os.path.exists(executable)
                or name.startswith("python")):
            return ("Not restarted: Modo's executable is unknown "
                    f"({executable!r}), so it could not be started again.")
        await bridge.close()
        if not await asyncio.to_thread(terminate, old_pid):
            return (f"Modo (pid {old_pid}) did not quit. Look at Modo; "
                    "nothing was started.")
        await asyncio.to_thread(launch, executable, extra_args)
        how = f"ended Modo (unsaved changes in {', '.join(unsaved)} discarded) " \
              "and started it again"
    else:
        ok, data, _ = await call("restart", {})
        if not ok:
            return f"Not restarted:\n{data}"
        how = "Modo is restarting itself (app.restart)"

    deadline = started + wait_s
    # Make sure the old process actually goes away before waiting for the
    # new one; app.restart that stops at a dialog never quits.
    while time.time() < deadline and alive(old_pid):
        await asyncio.sleep(0.5)
    if alive(old_pid):
        return (f"{how}, but the old Modo (pid {old_pid}) is still running "
                f"after {int(time.time() - started)} s. A dialog may be "
                "waiting for an answer in Modo -- ask the user to look.")

    new_pid = await wait_for_new_bridge(bridge, old_pid, deadline)
    took = int(time.time() - started)
    if new_pid is None:
        return (f"{how}. The old Modo has quit, but the new one's bridge did "
                f"not answer within {took} s -- Modo may still be loading. "
                "Check with modo_bridge_status in a moment.")
    return (f"{how}. Modo is back (pid {new_pid}) after {took} s and the "
            "bridge is connected. Kits and their plug-ins have been reloaded; "
            "the scene that was open is not reopened automatically.")
