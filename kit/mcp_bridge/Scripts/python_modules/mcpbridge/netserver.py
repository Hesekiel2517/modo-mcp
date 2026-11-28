# python
"""Localhost TCP listener.

Runs entirely off the main thread and NEVER touches lx/modo -- it only moves
bytes and hands requests to the pump. Bound to 127.0.0.1 by design: every
request can execute arbitrary Python inside Modo, so this must not be reachable
from the network.
"""

import hmac
import socket
import sys
import threading

from . import protocol


def configure_listener(sock, platform=None):
    """Socket options for the listening socket, per platform.

    On macOS and Linux, SO_REUSEADDR only lets the bridge rebind its port at
    once after a restart. On Windows the same option means something else:
    it lets a SECOND socket bind a port that is already in use. Another
    program could then sit on the bridge's port, receive the MCP server's
    connection and read the token it sends. Windows needs
    SO_EXCLUSIVEADDRUSE instead, which forbids exactly that.
    """
    platform = platform or sys.platform
    if platform.startswith("win"):
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            sock.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        return "exclusive"
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    return "reuse"


class BridgeServer(object):
    def __init__(self, pump, host=protocol.DEFAULT_HOST,
                 port=protocol.DEFAULT_PORT, token=None, log=None):
        self.pump = pump
        self.host = host
        self.port = port
        self.token = token
        self._log = log or (lambda msg: None)
        self._sock = None
        self._thread = None
        self._running = threading.Event()
        self._clients = []

    # -- lifecycle ---------------------------------------------------------

    def start(self):
        if self._running.is_set():
            raise RuntimeError("bridge already running on port %d" % self.port)
        if self.host not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError(
                "refusing to bind to %r: the bridge executes arbitrary code "
                "and must stay on localhost" % self.host
            )
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        configure_listener(sock)
        sock.bind((self.host, self.port))
        sock.listen(4)
        sock.settimeout(0.5)  # so the accept loop can notice shutdown
        self._sock = sock
        self._running.set()
        self._thread = threading.Thread(target=self._accept_loop,
                                        name="mcp-bridge-accept")
        self._thread.daemon = True
        self._thread.start()
        self._log("mcp_bridge: listening on %s:%d (pump=%s)"
                  % (self.host, self.port, self.pump.strategy_name))

    def stop(self):
        self._running.clear()
        if self._sock:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None
        self._log("mcp_bridge: stopped")

    def is_running(self):
        return self._running.is_set()

    # -- connection handling ----------------------------------------------

    def _accept_loop(self):
        while self._running.is_set():
            try:
                conn, _addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            thread = threading.Thread(target=self._client_loop, args=(conn,),
                                      name="mcp-bridge-client")
            thread.daemon = True
            thread.start()
            self._clients.append(thread)

    def _client_loop(self, conn):
        reader = protocol.LineReader()
        conn.settimeout(1.0)
        authed = self.token is None
        try:
            while self._running.is_set():
                try:
                    chunk = conn.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                try:
                    lines = reader.feed(chunk)
                except ValueError as exc:
                    self._send(conn, protocol.make_error(
                        None, "ProtocolError", str(exc)))
                    break
                for line in lines:
                    response, authed = self._handle_line(line, authed)
                    if response is not None:
                        self._send(conn, response)
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _handle_line(self, line, authed):
        try:
            request = protocol.decode(line)
        except Exception as exc:
            return protocol.make_error(
                None, "ProtocolError", "malformed JSON: %s" % exc,
                hint="Each request must be a single line of UTF-8 JSON."), authed

        req_id = request.get("id")
        op = request.get("op")

        # Handshake: cheap, off the main thread, no Modo involvement.
        if op == "hello":
            payload = request.get("payload") or {}
            given = str(payload.get("token") or "")
            # Constant-time comparison: the token is the only thing between
            # a local process and arbitrary code execution inside Modo.
            if self.token is not None and not hmac.compare_digest(
                    given.encode("utf-8"), self.token.encode("utf-8")):
                return protocol.make_error(
                    req_id, "AuthError", "invalid or missing token",
                    hint="The MCP server reads the token from "
                         "~/.modo_mcp/bridge_token, which the kit writes on "
                         "start. Update the MCP server if it predates 0.2.0, "
                         "or set MODO_MCP_TOKEN to the file's content."), False
            from . import runtime
            hello = {
                "protocol_version": protocol.PROTOCOL_VERSION,
                "pump": self.pump.strategy_name,
            }
            # Cached values only -- this runs on a socket thread and must not
            # call into Modo. The server checks code against this version.
            hello.update(runtime.info())
            return protocol.make_response(req_id, hello), True

        if not authed:
            return protocol.make_error(
                req_id, "AuthError", "handshake required",
                hint="Send an 'hello' request with the shared token first."), authed

        timeout_ms = request.get("timeout_ms") or 15000
        # Wait slightly longer than the op's own budget so a clean in-op
        # timeout beats this outer one and produces the better message.
        result, timeout = self.pump.submit(request, (timeout_ms / 1000.0) + 2.0)
        if timeout is not None:
            return _timeout_error(req_id, timeout_ms, timeout), authed
        return result, authed

    def _send(self, conn, message):
        try:
            conn.sendall(protocol.encode(message))
        except OSError:
            pass


def _timeout_error(req_id, timeout_ms, info):
    """Say whether a timed-out request ran: the answer decides whether a
    retry is safe or would do the work twice."""
    if not info.get("started"):
        busy = info.get("busy_with")
        message = ("operation did not start within %d ms and was dropped -- it "
                   "will not run" % timeout_ms)
        if busy:
            message += ("; Modo was still busy with an earlier %s (running "
                        "for %s s)" % (busy.get("op"), busy.get("running_s")))
        return protocol.make_error(
            req_id, "NotStarted", message,
            hint="Nothing was changed, so it is safe to send again once the "
                 "earlier operation has finished (modo_bridge_status shows "
                 "whether the bridge is busy). If Modo shows a dialog, close "
                 "it first.")
    return protocol.make_error(
        req_id, "StillRunning",
        "operation is still running inside Modo after %d ms (started %s s "
        "ago); its result will not be returned" % (
            timeout_ms, info.get("running_s")),
        hint="Do NOT send it again -- it would run twice. Wait, then check "
             "the scene (modo_get_scene_summary) to see whether it finished. "
             "Split long work into calls of well under a minute; rendering "
             "belongs in modo_render, which returns a job_id immediately.")

