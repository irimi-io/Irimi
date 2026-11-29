import json
import socket
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from irimi_server.app import create_app
from irimi_server.sqlite_storage import SqliteStorageEngine
from irimi_server.storage import StorageEngine

Row = tuple[str, str | None, str, str, dict[str, Any], dict[str, Any] | None]
FIRST_EVENT_TIME = 1_795_341_600_000_000_000
LARGEST_EVENT_BATCH = 500


class ServerClient:
    def __init__(self, url: str) -> None:
        self.url = url

    def post(self, path: str, document: Any) -> tuple[int, Any]:
        body = document if isinstance(document, bytes) else json.dumps(document).encode()
        return _send(urllib.request.Request(self.url + path, data=body, method="POST"))

    def get(self, path: str) -> tuple[int, Any]:
        return _send(urllib.request.Request(self.url + path))

    def post_events(self, events: Sequence[dict[str, Any]]) -> None:
        for first in range(0, len(events), LARGEST_EVENT_BATCH):
            batch = events[first : first + LARGEST_EVENT_BATCH]
            status, _ = self.post("/v1/events", {"events": batch})
            assert status == 200


def _send(request: urllib.request.Request) -> tuple[int, Any]:
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


@pytest.fixture
def storage(tmp_path: Path) -> StorageEngine:
    return SqliteStorageEngine(tmp_path / "store.db", time.time_ns)


@contextmanager
def serve(storage: StorageEngine) -> Iterator[ServerClient]:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(create_app(storage), log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    while not server.started:
        thread.join(timeout=0.01)
    try:
        yield ServerClient(f"http://127.0.0.1:{listener.getsockname()[1]}")
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def server(storage: StorageEngine) -> Iterator[ServerClient]:
    with serve(storage) as client:
        yield client


@pytest.fixture
def serve_storage() -> Callable[[StorageEngine], AbstractContextManager[ServerClient]]:
    return serve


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
        events.append(
            write_start_event(trace, span, name, time, parent, kind=kind, seq=place, **start_fields)
        )
        if end_fields is not None:
            events.append(write_end_event(trace, span, time, **end_fields))
    return events


@pytest.fixture
def start_event() -> Callable[..., dict[str, Any]]:
    return write_start_event


@pytest.fixture
def end_event() -> Callable[..., dict[str, Any]]:
    return write_end_event


@pytest.fixture
def record_calls() -> Callable[[str, Sequence[Row]], list[dict[str, Any]]]:
    return write_call_events
