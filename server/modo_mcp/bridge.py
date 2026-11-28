"""Client half of the NDJSON bridge to the Modo kit.

Runs in the external MCP server process (modern Python), so it may use anything
the kit side cannot. Connection is lazy and self-healing: Modo restarts, kit
reloads and bridge stop/start cycles are normal, so every call transparently
reconnects rather than requiring the MCP server to restart too.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
from dataclasses import dataclass
from typing import Any

from . import watchdog

DEFAULT_HOST = "127.0.0.1"
TOKEN_FILE = os.path.join(os.path.expanduser("~"), ".modo_mcp", "bridge_token")


def read_token_file(path: str = TOKEN_FILE) -> str | None:
    """The token the kit wrote on start. Read at connect time, not at import:
    Modo may start after the MCP server, or regenerate the token."""
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip() or None
    except OSError:
        return None
DEFAULT_PORT = 15678
PROTOCOL_VERSION = 1


class BridgeError(RuntimeError):
    """Raised when the bridge itself is unreachable or misbehaving.

    Distinct from an op failing inside Modo: that comes back as a normal
    response with ok=False and is surfaced to the model as structured text.
    """


@dataclass
class BridgeResponse:
    ok: bool
    result: dict[str, Any]
    stdout: str
    duration_ms: int
    error: dict[str, Any] | None = None

    @property
    def error_text(self) -> str:
        if not self.error:
            return ""
        parts = [f"{self.error.get('type', 'Error')}: {self.error.get('message', '')}"]
        if self.error.get("hint"):
            parts.append(f"\nWhat to do: {self.error['hint']}")
        if self.error.get("rollback_note"):
            parts.append(f"\nNote: {self.error['rollback_note']}")
        if self.error.get("event_log"):
            log_lines = "\n".join(f"  {line}" for line in self.error["event_log"][-8:])
            parts.append(f"\nModo event log:\n{log_lines}")
        if self.error.get("traceback"):
            parts.append(f"\nTraceback:\n{self.error['traceback']}")
        return "".join(parts)


class HangError(Exception):
    """Raised internally when the watchdog finds a permanent hang."""

    def __init__(self, diagnosis: watchdog.Diagnosis):
        super().__init__(diagnosis.summary)
        self.diagnosis = diagnosis


def describe_request(op: str, payload: dict[str, Any], limit: int = 160) -> str:
    """Short human-readable account of a request, for hang reports."""
    if op == "run_command":
        detail = str(payload.get("command", ""))
    elif op == "run_python":
        lines = [l.strip() for l in str(payload.get("code", "")).splitlines()
                 if l.strip() and not l.strip().startswith("#")]
        detail = " | ".join(lines)
    else:
        detail = ""
    if len(detail) > limit:
        detail = detail[:limit] + "..."
    return f"{op} {detail}".strip()


class ModoBridge:
    def __init__(self, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
                 token: str | None = None, connect_timeout: float = 5.0):
        self.host = host
        self.port = port
        self.token = token
        self.connect_timeout = connect_timeout
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._ids = itertools.count(1)
        self._lock = asyncio.Lock()
        self.server_info: dict[str, Any] = {}
        # Seconds without a reply before the watchdog samples Modo. 0 disables.
        self.watchdog_s = float(os.environ.get("MODO_MCP_WATCHDOG_S", "20"))
        self.last_diagnosis: watchdog.Diagnosis | None = None
        # With several Modo instances: the process this connection must
        # reach. A port can change hands when Modo restarts.
        self.expected_pid: int | None = None

    async def retarget(self, host: str, port: int,
                       expected_pid: int | None = None) -> None:
        """Point at another Modo instance; connects on the next call."""
        if (host, port, expected_pid) != (self.host, self.port, self.expected_pid):
            await self.close()
            self.server_info = {}
        self.host, self.port, self.expected_pid = host, port, expected_pid

    # -- connection --------------------------------------------------------

    async def _connect(self) -> None:
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port),
                timeout=self.connect_timeout)
        except (OSError, asyncio.TimeoutError) as exc:
            raise BridgeError(
                f"Cannot reach the Modo bridge on {self.host}:{self.port} ({exc}). "
                "In Modo, run 'mcpBridge.start' (System > Run Script, or the "
                "command line) and check 'mcpBridge.status'."
            ) from exc

        token = self.token or read_token_file()
        hello = await self._roundtrip({
            "id": "hello", "op": "hello",
            "payload": {"token": token} if token else {},
        }, timeout=self.connect_timeout)

        if not hello.ok:
            raise BridgeError(f"Handshake refused: {hello.error_text}")
        pid = hello.result.get("pid")
        if self.expected_pid and pid and int(pid) != int(self.expected_pid):
            await self.close()
            raise BridgeError(
                f"Port {self.port} now belongs to another Modo (pid {pid}, "
                f"expected {self.expected_pid}): that instance quit or "
                "restarted. modo_list_instances shows what runs now.")
        self.server_info = hello.result
        version = hello.result.get("protocol_version")
        if version != PROTOCOL_VERSION:
            raise BridgeError(
                f"Protocol mismatch: kit speaks v{version}, server expects "
                f"v{PROTOCOL_VERSION}. Update whichever half is older.")

    async def _ensure(self) -> None:
        if self._writer is None or self._writer.is_closing():
            await self._connect()

    async def python_target(self) -> tuple[int, int] | None:
        """Python version the kit runs on, from the handshake.

        Connects first if needed. None when the kit is unreachable or too old
        to report it (pre-0.2.0 kits).
        """
        if not self.server_info:
            try:
                async with self._lock:
                    await self._ensure()
            except Exception:
                return None
        version = self.server_info.get("python")
        if isinstance(version, (list, tuple)) and len(version) >= 2:
            return int(version[0]), int(version[1])
        return None

    async def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except Exception:
                pass
        self._reader = self._writer = None

    # -- request/response --------------------------------------------------

    async def _roundtrip(self, request: dict[str, Any], timeout: float,
                         context: str = "") -> BridgeResponse:
        assert self._writer is not None and self._reader is not None
        line = (json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8")
        self._writer.write(line)
        await self._writer.drain()

        read = asyncio.ensure_future(self._reader.readline())
        threshold = self.watchdog_s
        if 0 < threshold < timeout:
            done, _ = await asyncio.wait({read}, timeout=threshold)
            if not done:
                diagnosis = await watchdog.diagnose(self.port, context)
                self.last_diagnosis = diagnosis
                if diagnosis.permanent:
                    read.cancel()
                    raise HangError(diagnosis)
                timeout = max(1.0, timeout - threshold)
        try:
            raw = await asyncio.wait_for(read, timeout=timeout)
        except asyncio.TimeoutError:
            read.cancel()
            raise

        if not raw:
            raise BridgeError(
                "Bridge closed the connection. Modo may have quit, or the kit "
                "was reloaded -- retry, then check 'mcpBridge.status' in Modo.")
        payload = json.loads(raw.decode("utf-8"))
        return BridgeResponse(
            ok=bool(payload.get("ok")),
            result=payload.get("result") or {},
            stdout=payload.get("stdout") or "",
            duration_ms=int(payload.get("duration_ms") or 0),
            error=payload.get("error"),
        )

    async def call(self, op: str, payload: dict[str, Any] | None = None,
                   timeout_ms: int = 15000) -> BridgeResponse:
        """Send one op. Reconnects once if the link went stale."""
        request = {
            "id": f"r-{next(self._ids):05d}",
            "op": op,
            "payload": payload or {},
            "timeout_ms": timeout_ms,
        }
        # Wait a little longer than the kit's own budget so its more specific
        # timeout message wins over a bare client-side one.
        wait = (timeout_ms / 1000.0) + 5.0

        context = describe_request(op, payload or {})
        async with self._lock:
            await self._ensure()
            try:
                return await self._roundtrip(request, wait, context)
            except HangError as exc:
                # Modo will not recover; retrying would only queue more work
                # behind a dead main thread.
                await self.close()
                raise BridgeError(exc.diagnosis.summary) from exc
            except asyncio.TimeoutError as exc:
                await self.close()
                diagnosis = self.last_diagnosis
                if diagnosis and diagnosis.kind not in ("unavailable",):
                    raise BridgeError(
                        f"No reply within {wait:.0f}s. {diagnosis.summary}"
                    ) from exc
                raise BridgeError(
                    f"No reply within {wait:.0f}s. If Modo is showing a modal "
                    "dialog (check with modo_list_dialogs) or running a long "
                    "operation, close/await it. If "
                    "'mcpBridge.status' reports pump=manual, queued requests "
                    "only run when 'mcpBridge.pump' fires."
                ) from exc
            except (BridgeError, OSError, asyncio.IncompleteReadError):
                await self.close()
                await self._ensure()
                return await self._roundtrip(request, wait, context)
