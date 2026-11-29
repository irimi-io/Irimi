from __future__ import annotations

import atexit
import functools
import http.client
import io
import os
import select
import socket
import socketserver
import threading
import urllib.request
from collections import Counter
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from typing import Any
from urllib.parse import urlsplit

from irimi._bodies import copy_body
from irimi._interception import Interception, OpenCall
from irimi._outbound_calls import (
    CallOutcome,
    Headers,
    OutboundCall,
    OutboundResponse,
    find_address,
)
from irimi._replay_refusals import ReplayRefusal
from irimi._sdk import Replay
from irimi._wire import field_names

PROXY_VARIABLES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)
BYPASS_VARIABLES = ("NO_PROXY", "no_proxy")
LOOPBACK_HOST = "127.0.0.1"
OK = 200
BAD_REQUEST = 400
FORBIDDEN = 403
BAD_GATEWAY = 502
TUNNEL_READ_SIZE = 64 * 1024
SHUTDOWN_POLL_SECONDS = 0.1
UNFORWARDED_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-connection",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "content-length",
        "host",
    }
)


class LiveCalls:
    def __init__(self) -> None:
        self._open_counts: Counter[tuple[str, int]] = Counter()
        self._lock = threading.Lock()

    def open(self, host: str, port: int) -> None:
        with self._lock:
            self._open_counts[(host, port)] += 1

    def close(self, host: str, port: int) -> None:
        with self._lock:
            self._open_counts[(host, port)] -= 1
            if self._open_counts[(host, port)] <= 0:
                del self._open_counts[(host, port)]

    def is_open(self, host: str, port: int) -> bool:
        with self._lock:
            return self._open_counts.get((host, port), 0) > 0


@dataclass(frozen=True)
class ProxyAnswer:
    status: int
    headers: Headers
    body: bytes


class ReplayProxy:
    def __init__(self, live_calls: LiveCalls, replay: Replay) -> None:
        self.live_calls = live_calls
        self._replay = replay
        shared = replay.interception
        self.interception = Interception(shared.recorder, shared.report_failure, replay.decider)

    def start(self) -> str:
        server = _ProxyServer(
            functools.partial(_ProxyHandler, self), self.interception.report_failure
        )
        thread = threading.Thread(
            target=server.serve_forever,
            args=(SHUTDOWN_POLL_SECONDS,),
            name="irimi replay proxy",
            daemon=True,
        )
        thread.start()
        atexit.register(_stop_serving, server)
        return f"http://{LOOPBACK_HOST}:{server.server_address[1]}"

    def begin_caught_call(self, call: OutboundCall) -> OpenCall | None:
        with self.interception.recorder.make_current(self._replay.running_workflow):
            return self.interception.begin(call, (field_names.CAUGHT_BY_PROXY,))


def catch_escaping_calls(live_calls: LiveCalls, replay: Replay, server_url: str) -> None:
    try:
        proxy_url = ReplayProxy(live_calls, replay).start()
    except OSError as error:
        raise ReplayRefusal(
            f"the replay could not start the proxy that catches unpatched clients: {error}"
        ) from error
    set_proxy_variables(os.environ, proxy_url, server_url)
    urllib.request.install_opener(urllib.request.build_opener())


def set_proxy_variables(
    environment: MutableMapping[str, str], proxy_url: str, server_url: str
) -> None:
    for name in PROXY_VARIABLES:
        environment[name] = proxy_url
    server_address = urlsplit(server_url).netloc.rpartition("@")[2]
    for name in BYPASS_VARIABLES:
        environment[name] = server_address


class _ProxyServer(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(
        self,
        handler: Callable[..., socketserver.BaseRequestHandler],
        report_failure: Callable[[str], None],
    ) -> None:
        self._report_failure = report_failure
        super().__init__((LOOPBACK_HOST, 0), handler)

    def handle_error(self, request: object, client_address: object) -> None:
        self._report_failure("handle a call the replay proxy caught")


def _stop_serving(server: _ProxyServer) -> None:
    server.shutdown()
    server.server_close()


class _ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def __init__(self, proxy: ReplayProxy, *arguments: Any) -> None:
        self._proxy = proxy
        super().__init__(*arguments)

    def handle(self) -> None:
        try:
            super().handle()
        except ConnectionError:
            return

    def log_message(self, format: str, *arguments: Any) -> None:
        return

    def do_CONNECT(self) -> None:
        self.close_connection = True
        try:
            host, port = find_address("//" + self.path)
        except ValueError:
            self.send_error(BAD_REQUEST)
            return
        if self._proxy.live_calls.is_open(host, port):
            self._tunnel(host, port)
            return
        self._refuse_connection()

    def _handle_plain_request(self) -> None:
        self.close_connection = True
        try:
            host, port = find_address(self.path)
            body = self._read_body()
        except ValueError:
            self.send_error(BAD_REQUEST)
            return
        if urlsplit(self.path).scheme != "http":
            self.send_error(BAD_REQUEST, "only absolute http:// requests can be proxied")
            return
        if self._proxy.live_calls.is_open(host, port):
            self._forward_and_answer(host, port, body)
            return
        self._answer_caught_request(host, port, body)

    do_GET = _handle_plain_request
    do_HEAD = _handle_plain_request
    do_POST = _handle_plain_request
    do_PUT = _handle_plain_request
    do_PATCH = _handle_plain_request
    do_DELETE = _handle_plain_request
    do_OPTIONS = _handle_plain_request
    do_TRACE = _handle_plain_request

    def _answer_caught_request(self, host: str, port: int, body: bytes | None) -> None:
        interception = self._proxy.interception
        call = OutboundCall(self.command, self.path, self._read_headers(), body or None, False)
        open_call = self._proxy.begin_caught_call(call)
        if open_call is None:
            self.send_error(FORBIDDEN)
            return
        served = open_call.served_response
        if served is not None:
            interception.end_served(open_call)
            self._answer(ProxyAnswer(served.status, served.headers, served.body))
            return
        try:
            answer = self._forward(host, port, body)
        except (OSError, http.client.HTTPException) as error:
            interception.end(open_call, CallOutcome(None, None, False, error))
            self.send_error(BAD_GATEWAY)
            return
        response = OutboundResponse(answer.status, answer.headers)
        interception.end(open_call, CallOutcome(response, copy_body(answer.body), True, None))
        self._answer(answer)

    def _forward_and_answer(self, host: str, port: int, body: bytes | None) -> None:
        try:
            answer = self._forward(host, port, body)
        except (OSError, http.client.HTTPException):
            self.send_error(BAD_GATEWAY)
            return
        self._answer(answer)

    def _forward(self, host: str, port: int, body: bytes | None) -> ProxyAnswer:
        target = urlsplit(self.path)
        origin_form = (target.path or "/") + (f"?{target.query}" if target.query else "")
        connection = http.client.HTTPConnection(host, port)
        try:
            connection.putrequest(self.command, origin_form, skip_accept_encoding=True)
            for name, value in self._read_headers():
                if name.lower() not in UNFORWARDED_HEADERS:
                    connection.putheader(name, value)
            if body is not None:
                connection.putheader("content-length", str(len(body)))
            connection.endheaders(body)
            answer = connection.getresponse()
            return ProxyAnswer(answer.status, tuple(answer.getheaders()), answer.read())
        finally:
            connection.close()

    def _answer(self, answer: ProxyAnswer) -> None:
        self.send_response_only(answer.status)
        for name, value in answer.headers:
            if name.lower() not in UNFORWARDED_HEADERS:
                self.send_header(name, value)
        self.send_header("content-length", str(len(answer.body)))
        self.send_header("connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(answer.body)

    def _refuse_connection(self) -> None:
        call = OutboundCall("CONNECT", "//" + self.path, self._read_headers(), None, False)
        open_call = self._proxy.begin_caught_call(call)
        refusal = OutboundResponse(FORBIDDEN, (("content-length", "0"),))
        self._proxy.interception.end(open_call, CallOutcome(refusal, copy_body(b""), True, None))
        self.send_response_only(FORBIDDEN)
        self.send_header("content-length", "0")
        self.send_header("connection", "close")
        self.end_headers()

    def _tunnel(self, host: str, port: int) -> None:
        try:
            upstream = socket.create_connection((host, port))
        except OSError:
            self.send_error(BAD_GATEWAY)
            return
        with upstream:
            self.send_response_only(OK, "Connection Established")
            self.end_headers()
            _relay(self.connection, upstream)

    def _read_body(self) -> bytes | None:
        if "chunked" in self.headers.get("transfer-encoding", "").lower():
            return _read_chunked_body(self.rfile)
        length = self.headers.get("content-length")
        if length is None:
            return None
        return self.rfile.read(_read_size(length, 10))

    def _read_headers(self) -> Headers:
        return tuple(self.headers.items())


def _read_size(digits: str | bytes, base: int) -> int:
    size = int(digits, base)
    if size < 0:
        raise ValueError(f"a body cannot have a negative size: {size}")
    return size


def _read_chunked_body(stream: io.BufferedIOBase) -> bytes:
    chunks: list[bytes] = []
    while size := _read_size(stream.readline().split(b";")[0], 16):
        chunks.append(stream.read(size))
        stream.readline()
    while stream.readline().strip():
        continue
    return b"".join(chunks)


def _relay(client: socket.socket, upstream: socket.socket) -> None:
    peers = {client: upstream, upstream: client}
    while True:
        readable, _, _ = select.select(list(peers), [], [])
        for source in readable:
            data = source.recv(TUNNEL_READ_SIZE)
            if not data:
                return
            peers[source].sendall(data)
