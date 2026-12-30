"""`keel-engine serve`: the engine over HTTP, for a host that does not start a program.

What a sender sends is not trusted: it has limited size and time, and no answer or log repeats it.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import signal
import socket
import socketserver
import sys
import time
from http.server import BaseHTTPRequestHandler

from .engine.cli import Refused, answer

ADDRESS = "127.0.0.1:8080"
METHODS = {"/step": "POST", "/next": "POST", "/prompt": "POST", "/health": "GET"}
BODY_LIMIT = 8 * 1024 * 1024
# The most that is read and thrown away of a refused request.
DISCARD_LIMIT = 2 * BODY_LIMIT
PIECE = 64 * 1024
# How long a sender has for its whole request, and again to take a refusal of it.
SECONDS = 30
REFUSALS = {
    400: "The request is not usable HTTP",
    404: "Unknown path: there are /step, /next, /prompt and /health",
    405: "This path does not take this method",
    408: "The request took too long to arrive",
    411: "The request needs a Content-Length, and cannot be sent in chunks",
    413: f"The request is larger than {BODY_LIMIT} bytes",
}


class _Timed(socket.SocketIO):
    """Reads from a socket that all end at one time, so that a sender that trickles ends too."""

    def __init__(self, connection: socket.socket, seconds: float):
        super().__init__(connection, "rb")
        self.connection, self.end = connection, time.monotonic() + seconds

    def readinto(self, buffer):
        left = self.end - time.monotonic()
        if left <= 0:
            raise TimeoutError
        self.connection.settimeout(left)
        return super().readinto(buffer)


class _Handler(BaseHTTPRequestHandler):
    server_version, sys_version = "keel-engine", ""
    # So that the answer to a request that is not HTTP has a status line too.
    default_request_version = "HTTP/1.0"

    def setup(self):
        super().setup()
        self.rfile.close()
        self.rfile = io.BufferedReader(_Timed(self.connection, SECONDS))

    def _quiet(self, format, *args):
        """No access log: the path is text of the request."""

    log_message = _quiet

    def _path(self) -> str:
        return self.path.partition("?")[0]

    def _reply(self, status: int, text: str) -> None:
        data = text.encode()
        with contextlib.suppress(OSError):  # the sender is gone
            self.connection.settimeout(SECONDS)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            if status == 405:
                self.send_header("Allow", METHODS[self._path()])
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

    def _discard(self) -> None:
        """Read what the sender still sends: closing a connection with unread data resets it, and
        then the answer may be lost. The request's own time may be up, so this has its own."""
        with contextlib.suppress(OSError):
            self.connection.shutdown(socket.SHUT_WR)
            rest = _Timed(self.connection, SECONDS)
            left = DISCARD_LIMIT
            while left > 0 and (piece := rest.read(PIECE)):
                left -= len(piece)

    def send_error(self, code, message=None, explain=None):
        """Refuse with JSON. The base class calls this too, with a `message` that quotes the
        request, so only the text of a `Refused` is sent on."""
        if code == 501:  # a method that no path takes
            code = 405 if self._path() in METHODS else 404
        elif code not in REFUSALS:
            code = 400
        text = str(message) if isinstance(message, Refused) else REFUSALS[code]
        self._reply(code, json.dumps({"error": text}) + "\n")
        self._discard()

    def _body(self) -> bytes | None:
        """The body of the request, or None when it was refused."""
        length = self.headers.get("Content-Length")
        if length is None or "Transfer-Encoding" in self.headers:
            return self.send_error(411)
        if not re.fullmatch(r"[0-9]{1,18}", length.strip()):
            return self.send_error(400, Refused("Content-Length is not a number of bytes"))
        left = int(length)
        if left > BODY_LIMIT:
            return self.send_error(413)
        pieces = []
        try:
            while left:
                piece = self.rfile.read1(min(left, PIECE))
                if not piece:
                    short = "The body is shorter than its Content-Length"
                    return self.send_error(400, Refused(short))
                pieces.append(piece)
                left -= len(piece)
        except TimeoutError:
            return self.send_error(408)
        return b"".join(pieces)

    def _respond(self):
        path = self._path()
        if path not in METHODS:
            return self.send_error(404)
        if self.command != METHODS[path]:
            return self.send_error(405)
        if path == "/health":
            return self._reply(200, json.dumps({"status": "ok"}) + "\n")
        body = self._body()
        if body is None:
            return
        try:
            text = answer(path[1:], body)
        except Refused as exc:
            return self.send_error(400, exc)
        self._reply(200, text)

    do_GET = do_POST = _respond


class Server(socketserver.ThreadingTCPServer):
    # Not `HTTPServer`, which looks up the name of its address and may so start late.
    daemon_threads = True
    request_queue_size = 128
    # On Windows this would let a second server take a port that is in use.
    allow_reuse_address = os.name != "nt"

    def __init__(self, address: tuple[str, int]):
        super().__init__(address, _Handler)

    def handle_error(self, request, client_address):
        # A sender that breaks off is no fault of the service, so it leaves no report.
        if not isinstance(sys.exception(), ConnectionError):
            super().handle_error(request, client_address)


def serve(address: str = ADDRESS) -> int:
    """Answer requests at `address:port` until SIGTERM or Ctrl-C. Port 0 picks a free one."""
    host, _, port = address.rpartition(":")
    try:
        # Without an address it would listen to everyone.
        if not host or not port.isdecimal():
            raise ValueError("expected address:port")
        server = Server((host, int(port)))
    except (OSError, ValueError, OverflowError) as exc:
        print(f"keel-engine serve: cannot listen on {address}: {exc}", file=sys.stderr)
        return 1
    # As the first process of a container, Python would otherwise ignore SIGTERM.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    with server:
        host, port = server.server_address
        with contextlib.suppress(KeyboardInterrupt):
            print(f"listening on http://{host}:{port}", flush=True)
            server.serve_forever()
    return 0
