# python
"""NDJSON wire protocol shared by the kit bridge and the external MCP server.

Kit side runs on Modo's bundled interpreter (Python 3.9), so this module is
stdlib-only and free of 3.10+ syntax.

Framing: one UTF-8 JSON object per line, '\n' terminated. Requests and
responses are correlated by 'id'.
"""

import json

PROTOCOL_VERSION = 1
DEFAULT_PORT = 15678
# Several Modo instances: each bridge takes the first free port of
# DEFAULT_PORT .. DEFAULT_PORT + PORT_RANGE - 1.
PORT_RANGE = 10
DEFAULT_HOST = "127.0.0.1"

# Payload larger than this is refused outright rather than parsed, so a
# malformed/hostile client cannot make the kit allocate unbounded memory.
MAX_LINE_BYTES = 8 * 1024 * 1024


def encode(obj):
    """Serialise a message dict to a single NDJSON line (bytes)."""
    text = json.dumps(obj, ensure_ascii=False, default=_fallback)
    return (text + "\n").encode("utf-8")


def _fallback(value):
    """Last-resort serialiser: never let an odd Modo object break a response."""
    try:
        return str(value)
    except Exception:
        return "<unserialisable>"


def decode(line):
    """Parse one NDJSON line (bytes or str) into a dict."""
    if isinstance(line, bytes):
        line = line.decode("utf-8")
    return json.loads(line)


def make_request(req_id, op, payload=None, timeout_ms=None):
    req = {"id": req_id, "op": op, "payload": payload or {}}
    if timeout_ms is not None:
        req["timeout_ms"] = timeout_ms
    return req


def make_response(req_id, result=None, stdout="", duration_ms=0, extra=None):
    resp = {
        "id": req_id,
        "ok": True,
        "result": result if result is not None else {},
        "stdout": stdout,
        "duration_ms": duration_ms,
    }
    if extra:
        resp.update(extra)
    return resp


def make_error(req_id, err_type, message, traceback_text="", event_log=None,
               hint="", stdout="", duration_ms=0, extra=None):
    resp = {
        "id": req_id,
        "ok": False,
        "error": {
            "type": err_type,
            "message": message,
            "traceback": traceback_text,
            "event_log": event_log or [],
            "hint": hint,
        },
        "stdout": stdout,
        "duration_ms": duration_ms,
    }
    if extra:
        resp.update(extra)
    return resp


class LineReader(object):
    """Incremental NDJSON line splitter for a stream socket.

    Sockets deliver arbitrary chunks; this buffers until a newline is seen.
    """

    def __init__(self, max_line_bytes=MAX_LINE_BYTES):
        self._buf = b""
        self._max = max_line_bytes

    def feed(self, chunk):
        """Add received bytes, return list of complete lines (bytes, no '\n')."""
        self._buf += chunk
        lines = []
        while True:
            idx = self._buf.find(b"\n")
            if idx < 0:
                break
            line = self._buf[:idx]
            self._buf = self._buf[idx + 1:]
            if line.strip():
                lines.append(line)
        if len(self._buf) > self._max:
            self._buf = b""
            raise ValueError(
                "incoming line exceeded %d bytes without a newline" % self._max
            )
        return lines
