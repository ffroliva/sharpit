"""A loopback HTTP server for the vulnerability clients, and the answers it gives."""

from __future__ import annotations

import contextlib
import socket
import ssl
import threading
import time
import tracemalloc
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

Answer = Callable[[BaseHTTPRequestHandler], None]
Serve = Callable[..., "Server"]


class Server:
    """A loopback HTTP server that records what it receives and answers with ``answer``."""

    def __init__(self, answer: Answer, certificate: tuple[Path, Path] | None = None) -> None:
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []
        recorded = self.requests

        class Handler(BaseHTTPRequestHandler):
            def handle_any(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                headers = {name.lower(): value for name, value in self.headers.items()}
                recorded.append((self.command, self.path, headers, body))
                self.sent = body
                answer(self)

            do_GET = do_PUT = do_POST = do_CONNECT = handle_any

            def log_message(self, format: str, *args: Any) -> None:
                return

        class Quiet(ThreadingHTTPServer):
            def handle_error(self, request: Any, client_address: Any) -> None:
                return  # a client that gave up mid-answer is what the tests ask for

        self._server = Quiet(("127.0.0.1", 0), Handler)
        self.port: int = self._server.server_address[1]
        self.scheme = "http" if certificate is None else "https"
        if certificate is not None:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(*certificate)
            self._server.socket = context.wrap_socket(self._server.socket, server_side=True)
        self._thread = threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True)
        self._thread.start()

    @property
    def base_uri(self) -> str:
        return f"{self.scheme}://127.0.0.1:{self.port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(5)


@contextmanager
def serving() -> Iterator[Serve]:
    servers: list[Server] = []

    def start(answer: Answer, certificate: tuple[Path, Path] | None = None) -> Server:
        servers.append(Server(answer, certificate))
        return servers[-1]

    try:
        yield start
    finally:
        for server in servers:
            server.close()


def reply(body: bytes, status: int = 200, reason: str | None = None, **headers: str) -> Answer:
    def answer(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(status, reason)
        for name, value in headers.items():
            handler.send_header(name.replace("_", "-"), value)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    return answer


def drip(before: bytes, slow: bytes, seconds: float = 3.0) -> Answer:
    """A complete, valid answer whose ``slow`` part takes ``seconds`` in all, each byte well inside any timeout."""

    def answer(handler: BaseHTTPRequestHandler) -> None:
        handler.wfile.write(before)
        for byte in slow:
            handler.wfile.write(bytes([byte]))
            handler.wfile.flush()
            time.sleep(seconds / len(slow))

    return answer


@contextmanager
def listening(handle: Callable[[socket.socket], object]) -> Iterator[int]:
    """The port of a server that gives its first connection to ``handle``, below HTTP and TLS."""
    done = threading.Event()

    def accept(server: socket.socket) -> None:
        with contextlib.suppress(OSError):  # the client gave up, or never came
            connection, _address = server.accept()
            with connection:
                handle(connection)
                done.wait(5)  # a stalled server keeps its connection

    with closing(socket.create_server(("127.0.0.1", 0))) as server:
        thread = threading.Thread(target=accept, args=(server,), daemon=True)
        thread.start()
        try:
            yield server.getsockname()[1]
        finally:
            done.set()
    thread.join(5)


CHUNKED = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
BLOCK = b"x" * (1024 * 1024)
FLOOD = 12  # blocks


def flood(head: bytes) -> Answer:
    def answer(handler: BaseHTTPRequestHandler) -> None:
        handler.wfile.write(head)
        for _ in range(FLOOD):
            handler.wfile.write(BLOCK)

    return answer


def peak(call: Callable[[], object]) -> int:
    """Bytes of Python memory ``call`` needed at its peak."""
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start(1)
    try:
        before = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        call()
        return tracemalloc.get_traced_memory()[1] - before
    finally:
        if not tracing:
            tracemalloc.stop()
