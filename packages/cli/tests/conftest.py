import json
import os
import subprocess
import sys
import threading
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

IRIMI = Path(sys.executable).parent / "irimi"
PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
Row = tuple[str, str | None, str, str, dict[str, Any], dict[str, Any] | None]
FIRST_EVENT_TIME = 1_795_341_600_000_000_000


@pytest.fixture(autouse=True)
def run_in_a_scratch_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def clear_proxy_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.fixture
def local_server_url(tmp_path: Path) -> Iterator[str]:
    server = subprocess.Popen(
        [IRIMI, "server", "--port", "0", "--database", tmp_path / "store.db"],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert server.stdout is not None
    try:
        server_url = server.stdout.readline().strip()
        yield server_url
    finally:
        server.terminate()
        server.wait(timeout=10)
        server.stdout.close()


@pytest.fixture
def run_irimi() -> Callable[..., subprocess.CompletedProcess[str]]:
    def run(
        server_url: str, *arguments: str, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [IRIMI, *arguments],
            env={**os.environ, "IRIMI_SERVER_URL": server_url},
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=60,
        )

    return run


@dataclass(frozen=True)
class Upstream:
    url: str
    requests: list[tuple[str, str]]


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Iterator[Upstream]:
    requests: list[tuple[str, str]] = []

    class CountingHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self._answer({"id": "ch_123", "amount": 4200})

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("content-length", "0")))
            self._answer({"id": "re_1", "status": "succeeded"})

        def _answer(self, document: dict[str, object]) -> None:
            requests.append((self.command, self.path))
            body = json.dumps(document).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *arguments: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), CountingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setenv("UPSTREAM_URL", url)
    try:
        yield Upstream(url, requests)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def write_start_event(
    trace: str, span: str, name: str, time: int, parent: str | None = None, **fields: Any
) -> dict[str, Any]:
    return {
        "id": f"{trace}-{span}-start",
        "type": "start",
        "trace_id": trace,
        "span_id": span,
        "time_unix_nano": str(time),
        "parent_span_id": parent,
        "kind": "workflow",
        "name": name,
        "seq": 0,
        **fields,
    }


def write_end_event(trace: str, span: str, time: int, **fields: Any) -> dict[str, Any]:
    return {
        "id": f"{trace}-{span}-end",
        "type": "end",
        "trace_id": trace,
        "span_id": span,
        "time_unix_nano": str(time),
        **fields,
    }


def write_call_events(trace: str, rows: Sequence[Row]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for place, (span, parent, kind, name, start_fields, end_fields) in enumerate(rows):
        time = FIRST_EVENT_TIME + place
        start = write_start_event(trace, span, name, time, parent, kind=kind, seq=place)
        events.append({**start, **start_fields})
        if end_fields is not None:
            events.append(write_end_event(trace, span, time, **end_fields))
    return events


def send_events(server_url: str, events: Sequence[dict[str, Any]]) -> None:
    body = json.dumps({"events": list(events)}).encode()
    request = urllib.request.Request(f"{server_url}/v1/events", data=body, method="POST")
    with urllib.request.urlopen(request, timeout=10) as answer:
        assert answer.status == 200


@pytest.fixture
def start_event() -> Callable[..., dict[str, Any]]:
    return write_start_event


@pytest.fixture
def end_event() -> Callable[..., dict[str, Any]]:
    return write_end_event


@pytest.fixture
def record_calls() -> Callable[[str, Sequence[Row]], list[dict[str, Any]]]:
    return write_call_events


@pytest.fixture
def post_events() -> Callable[[str, Sequence[dict[str, Any]]], None]:
    return send_events
