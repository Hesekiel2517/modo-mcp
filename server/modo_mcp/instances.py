"""Several Modo instances, several chats.

Each bridge kit (0.5.0 and later) takes the first free port from 15678 on and
announces itself in ~/.modo_mcp/instances/<modo pid>.json. This module reads
those files and keeps track of which MCP server works with which instance.

The claim on an instance is a file: <modo pid>.lease names its holder (a
chat's token, see below), the server process and when it was last used. It
counts while that server process runs and the holder used the instance
within LEASE_IDLE_S; after that, another chat may take it. Files rather than
memory, because several server processes may run (one per client app).
Taking an instance that another chat holds needs take_over -- the model is
told to ask the user first.

Process ids and timestamps only; nothing here talks to Modo.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any

from . import restart

DATA_DIR = os.path.join(os.path.expanduser("~"), ".modo_mcp")
INSTANCES_DIR = os.path.join(DATA_DIR, "instances")
AUTOSTART_FLAG = os.path.join(DATA_DIR, "autostart.on")
DEFAULT_PORT = 15678
LEASE_IDLE_S = float(os.environ.get("MODO_MCP_LEASE_S", "600"))
NOCONFIG = "-dbon:noconfig"
_TOUCH_EVERY_S = 5.0


@dataclass
class Instance:
    pid: int
    port: int
    host: str = "127.0.0.1"
    started: float = 0.0
    kit: str = ""
    executable: str = ""
    modo: dict[str, Any] = field(default_factory=dict)
    python: list[int] = field(default_factory=list)

    @property
    def is_default(self) -> bool:
        return self.port == DEFAULT_PORT


def me() -> int:
    return os.getpid()


def _json(path: str) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def instance_path(pid: int) -> str:
    return os.path.join(INSTANCES_DIR, f"{int(pid)}.json")


def lease_path(pid: int) -> str:
    return os.path.join(INSTANCES_DIR, f"{int(pid)}.lease")


def registered(pid: int) -> bool:
    return os.path.exists(instance_path(pid))


def list_instances(check_alive: bool = True) -> list[Instance]:
    """Running instances, by port (the default port, Modo's main instance,
    first). Files of processes that are gone are removed."""
    try:
        names = os.listdir(INSTANCES_DIR)
    except OSError:
        return []
    found = []
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(INSTANCES_DIR, name)
        data = _json(path)
        try:
            pid = int((data or {}).get("pid"))
            port = int((data or {}).get("port"))
        except (TypeError, ValueError):
            continue
        if check_alive and not restart.alive(pid):
            _remove(path)
            _remove(lease_path(pid))
            continue
        found.append(Instance(
            pid=pid, port=port, host=str(data.get("host") or "127.0.0.1"),
            started=float(data.get("started") or 0.0),
            kit=str(data.get("kit") or ""),
            executable=str(data.get("executable") or ""),
            modo=data.get("modo") or {}, python=data.get("python") or []))
    found.sort(key=lambda inst: (inst.port, inst.started))
    return found


def find(pid: int | None = None, port: int | None = None) -> Instance | None:
    for inst in list_instances():
        if (pid is not None and inst.pid == pid) or \
                (port is not None and inst.port == port):
            return inst
    return None


# -- leases ------------------------------------------------------------------
#
# A lease names its holder: a chat's token ("modo-3fa2c1"), handed out by
# modo_use_instance / modo_launch_instance and passed back by the chat on
# every call, or "server:<pid>" for calls without a token (one chat alone).
# Tokens are needed because the Claude app runs ONE server process for all
# its chats and its requests carry nothing that tells chats apart (checked
# 2026-11-19: no meta, a new session object per request).

def new_token() -> str:
    import secrets
    return "modo-" + secrets.token_hex(3)


def server_holder() -> str:
    return f"server:{me()}"


def _valid(data: dict[str, Any] | None) -> bool:
    if not data or not data.get("holder"):
        return False
    try:
        server_pid = int(data.get("server_pid"))
        last = float(data.get("last_used") or 0.0)
    except (TypeError, ValueError):
        return False
    if time.time() - last > LEASE_IDLE_S:
        return False
    return server_pid == me() or restart.alive(server_pid)


def read_lease(pid: int) -> dict[str, Any] | None:
    """The claim on an instance, or None when nobody holds a valid one."""
    data = _json(lease_path(pid))
    return data if _valid(data) else None


def held_by_other(pid: int, holder: str) -> dict[str, Any] | None:
    lease = read_lease(pid)
    if lease and lease.get("holder") != holder:
        return lease
    return None


def _write_lease(pid: int, record: dict[str, Any]) -> None:
    try:
        os.makedirs(INSTANCES_DIR, exist_ok=True)
        tmp = lease_path(pid) + f".{me()}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        os.replace(tmp, lease_path(pid))
    except OSError:
        pass


def take(pid: int, holder: str) -> None:
    now = time.time()
    _write_lease(pid, {"holder": holder, "server_pid": me(), "since": now,
                       "last_used": now})
    _last_touch[(pid, holder)] = now


_last_touch: dict[tuple[int, str], float] = {}


def touch(pid: int, holder: str) -> None:
    """Mark the instance as used now. At most every few seconds."""
    now = time.time()
    if now - _last_touch.get((pid, holder), 0.0) < _TOUCH_EVERY_S:
        return
    _last_touch[(pid, holder)] = now
    lease = _json(lease_path(pid)) or {}
    if lease.get("holder") not in (None, holder):
        return
    _write_lease(pid, {"holder": holder, "server_pid": me(),
                       "since": lease.get("since", now), "last_used": now})


def release(pid: int, holder: str) -> None:
    lease = _json(lease_path(pid))
    if lease and lease.get("holder") == holder:
        _remove(lease_path(pid))


def holder_of_token(token: str) -> int | None:
    """The Modo pid a chat's token holds, valid or lapsed (the file stays
    until someone else takes the instance)."""
    try:
        names = os.listdir(INSTANCES_DIR)
    except OSError:
        return None
    for name in names:
        if name.endswith(".lease"):
            data = _json(os.path.join(INSTANCES_DIR, name))
            if data and data.get("holder") == token:
                try:
                    return int(name[:-len(".lease")])
                except ValueError:
                    return None
    return None


def release_all() -> None:
    """Drop every claim made through this server process."""
    try:
        names = os.listdir(INSTANCES_DIR)
    except OSError:
        return
    for name in names:
        if name.endswith(".lease"):
            data = _json(os.path.join(INSTANCES_DIR, name)) or {}
            if data.get("server_pid") == me():
                _remove(os.path.join(INSTANCES_DIR, name))


# -- process details -------------------------------------------------------

def process_args(pid: int) -> str | None:
    """The command line Modo was started with (macOS/Linux), else None."""
    if sys.platform.startswith("win"):
        return None
    try:
        out = subprocess.run(["ps", "-o", "args=", "-p", str(int(pid))],
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def keeps_settings_apart(inst: Instance) -> bool | None:
    """True when the instance does not write Modo's settings at quit."""
    args = process_args(inst.pid)
    if args is None:
        return None
    return NOCONFIG in args.split()


def autostart_on() -> bool:
    return os.path.exists(AUTOSTART_FLAG)


def launch_command(executable: str, separate_settings: bool = True) -> list[str]:
    """Start an additional Modo. On macOS 'open -n' is needed: plain 'open'
    only brings the running Modo to the front."""
    args = [NOCONFIG] if separate_settings else []
    if sys.platform == "darwin" and ".app/" in executable:
        bundle = executable[:executable.index(".app/") + len(".app")]
        return ["open", "-n", "-a", bundle] + (["--args"] + args if args else [])
    return [executable] + args


def launch(executable: str, separate_settings: bool = True) -> None:
    command = launch_command(executable, separate_settings)
    kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL,
                              "stdout": subprocess.DEVNULL,
                              "stderr": subprocess.DEVNULL}
    if sys.platform.startswith("win"):
        kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED, NEW_GROUP
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(command, **kwargs)


def describe(inst: Instance, now: float | None = None, holder: str = "") -> str:
    now = now or time.time()
    parts = [f"pid {inst.pid}, port {inst.port}"]
    if inst.started:
        minutes = int((now - inst.started) / 60)
        parts.append(f"running {minutes // 60} h {minutes % 60} min"
                     if minutes >= 60 else f"running {minutes} min")
    apart = keeps_settings_apart(inst)
    if apart is True:
        parts.append("extra instance (does not save Modo's settings)")
    elif apart is False:
        parts.append("main instance (saves Modo's settings at quit)")
    lease = read_lease(inst.pid)
    if lease is None:
        parts.append("free")
    elif holder and lease.get("holder") == holder:
        parts.append("used by this chat")
    else:
        idle = int(now - float(lease.get("last_used") or now))
        who = lease.get("holder", "")
        label = ("a chat without token" if who.startswith("server:")
                 else f"chat {who}")
        parts.append(f"in use by {label} (last active {idle // 60} min "
                     f"{idle % 60} s ago)")
    return ", ".join(parts)
