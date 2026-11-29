import asyncio
import gzip
import json
import os
import socketserver
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

import irimi
import pytest

TakeEvents = Callable[[], list[dict[str, Any]]]
Call = tuple[str, str, str | None]
Answer = dict[str, Any]
Mode = Literal["sync", "async"]

SENDER_IMPORTS = """
import asyncio
import os

import {library} as http_library
"""

SENDERS = {
    "httpx": """
def read_answer(response):
    return [response.status_code, response.text]

def send_sync(call):
    method, path, content = call
    with http_library.Client() as client:
        response = client.request(method, os.environ["UPSTREAM_URL"] + path, content=content)
        return read_answer(response)

async def send_async(call):
    method, path, content = call
    async with http_library.AsyncClient() as client:
        response = await client.request(method, os.environ["UPSTREAM_URL"] + path, content=content)
        return read_answer(response)

class UnreadableStream(http_library.ByteStream):
    def __iter__(self):
        raise OSError("unreadable")

    async def __aiter__(self):
        raise OSError("unreadable")
        yield b""

def send_unreadable_request(is_async):
    request = http_library.Request(
        "POST", os.environ["UPSTREAM_URL"] + "/x", stream=UnreadableStream(b"")
    )
    if is_async:
        return asyncio.run(send_unreadable_request_async(request))
    with http_library.Client() as client:
        return read_answer(client.send(request))

async def send_unreadable_request_async(request):
    async with http_library.AsyncClient() as client:
        return read_answer(await client.send(request))
""",
    "requests": """
def read_answer(response):
    return [response.status_code, response.text]

def send_sync(call):
    method, path, content = call
    return read_answer(
        http_library.request(method, os.environ["UPSTREAM_URL"] + path, data=content)
    )

class UnreadableBody:
    @property
    def read(self):
        raise OSError("unreadable")

    def __iter__(self):
        raise OSError("unreadable")

def send_unreadable_request(is_async):
    return read_answer(
        http_library.post(os.environ["UPSTREAM_URL"] + "/x", data=UnreadableBody())
    )
""",
    "urllib3": """
def read_answer(response):
    return [response.status, response.data.decode()]

def send_sync(call):
    method, path, content = call
    return read_answer(
        http_library.request(method, os.environ["UPSTREAM_URL"] + path, body=content)
    )

class UnreadableBody:
    @property
    def read(self):
        raise OSError("unreadable")

    def __iter__(self):
        raise OSError("unreadable")

def send_unreadable_request(is_async):
    return read_answer(
        http_library.request("POST", os.environ["UPSTREAM_URL"] + "/x", body=UnreadableBody())
    )
""",
    "aiohttp": """
async def send_async(call):
    method, path, content = call
    async with http_library.ClientSession() as session:
        address = os.environ["UPSTREAM_URL"] + path
        async with session.request(method, address, data=content) as response:
            return [response.status, await response.text()]

class UnreadablePayload(http_library.BytesPayload):
    async def as_bytes(self, encoding="utf-8", errors="strict"):
        raise OSError("unreadable")

def send_unreadable_request(is_async):
    return asyncio.run(send_unreadable_request_async())

async def send_unreadable_request_async():
    async with http_library.ClientSession() as session:
        address = os.environ["UPSTREAM_URL"] + "/x"
        async with session.post(address, data=UnreadablePayload(b"")) as response:
            return [response.status, await response.text()]
""",
}
SENDERS["httpx2"] = SENDERS["httpx"]

SHADOW_SCRIPT = """
import asyncio
import json
import os
from pathlib import Path

import irimi
from irimi._sdk import SDK

{sender}

recorded_run, _ = SDK.start_replay(os.environ, Path.cwd())

@irimi.workflow
def echo_ticket(ticket_id):
    return ticket_id

CALLS = json.loads(os.environ["REPLAY_CALLS"])
IS_ASYNC = os.environ["REPLAY_MODE"] == "async"

def read_stock():
    return send_sync(("GET", "/stock", None))[0]

async def send_all_together():
    return list(await asyncio.gather(*[send_async(call) for call in CALLS]))

@irimi.workflow
def replay_calls():
    if IS_ASYNC:
        return asyncio.run(send_all_together())
    return [send_sync(call) for call in CALLS]

@irimi.workflow
def check_stock():
    return read_stock()

@irimi.workflow
def replay_unreadable_request():
    return send_unreadable_request(IS_ASYNC)

{body}
irimi.flush()
"""


@irimi.function
def look_up_order(ticket_id: str) -> str:
    return f"order for {ticket_id}"


@irimi.function
def note_refund(order: str) -> str:
    return f"refunded {order}"


@irimi.workflow
def refund_ticket(ticket_id: str) -> str:
    return note_refund(look_up_order(ticket_id))


def record_a_run(recorded_events: TakeEvents) -> list[dict[str, Any]]:
    refund_ticket("T-1")
    return recorded_events()


def write_sender(library: str) -> str:
    return SENDER_IMPORTS.format(library=library) + SENDERS[library]


def run_shadow_script(
    store: Any,
    run_id: str,
    body: str,
    library: str = "httpx",
    calls: tuple[Call, ...] = (),
    mode: str = "sync",
    timeout_seconds: float = 60,
) -> subprocess.CompletedProcess[str]:
    inherited = {name: value for name, value in os.environ.items() if not name.startswith("IRIMI_")}
    script = SHADOW_SCRIPT.format(sender=write_sender(library), body=body)
    return subprocess.run(
        [sys.executable, "-c", script],
        env={
            **inherited,
            "IRIMI_STORE_URL": store.url,
            "IRIMI_REPLAY_RUN_ID": run_id,
            "REPLAY_CALLS": json.dumps(calls),
            "REPLAY_MODE": mode,
        },
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
    )


def store_run(store: Any, events: list[dict[str, Any]]) -> str:
    run_id = str(events[0]["trace_id"])
    store.set_run_events(run_id, events)
    return run_id


def store_a_recorded_run(store: Any, recorded_events: TakeEvents) -> str:
    return store_run(store, record_a_run(recorded_events))


def test_a_later_init_reports_shadow_mode(fake_store: Any, recorded_events: TakeEvents) -> None:
    run_id = store_a_recorded_run(fake_store, recorded_events)

    completed = run_shadow_script(
        fake_store, run_id, "print(irimi.init(store_url='http://elsewhere.test', version='9'))"
    )

    assert "mode='shadow'" in completed.stdout
    assert "patched=('httpx', 'httpx2', 'urllib3', 'aiohttp')" in completed.stdout
    assert completed.stderr == ""


def test_the_replayed_run_names_its_source(fake_store: Any, recorded_events: TakeEvents) -> None:
    run_id = store_a_recorded_run(fake_store, recorded_events)

    completed = run_shadow_script(fake_store, run_id, "echo_ticket('T-1')")
    run_start, _ = fake_store.take_events()

    assert completed.returncode == 0
    assert run_start["trace_id"] != run_id
    assert (run_start["mode"], run_start["replay"]) == ("shadow", {"source_run": run_id})


def test_a_long_recording_loads_in_pages_and_skips_unknown_events(
    fake_store: Any, recorded_events: TakeEvents
) -> None:
    events = record_a_run(recorded_events)
    run_id = str(events[0]["trace_id"])
    note = {**events[0], "id": "note1", "type": "note"}
    fake_store.set_run_events(run_id, [*events[:3], note, *events[3:]], page_size=2)

    completed = run_shadow_script(
        fake_store, run_id, "print([call.name for call in recorded_run.calls])"
    )

    assert completed.stdout == "['look_up_order', 'note_refund']\n"


def test_an_unknown_run_refuses_to_start(fake_store: Any) -> None:
    completed = run_shadow_script(fake_store, "run-nobody-recorded", "print('started')")

    assert completed.returncode != 0
    assert completed.stdout == ""
    assert "ReplayRefusal" in completed.stderr
    assert "run-nobody-recorded" in completed.stderr
    assert fake_store.url in completed.stderr


@pytest.mark.parametrize(
    "body",
    ["check_stock()", "read_stock()"],
    ids=["inside a workflow", "outside any workflow"],
)
def test_a_read_the_recording_lacks_is_answered_live_and_flagged(
    fake_store: Any, recorded_events: TakeEvents, upstream: Any, body: str, monkeypatch: Any
) -> None:
    run_id = store_a_recorded_run(fake_store, recorded_events)
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)

    completed = run_shadow_script(fake_store, run_id, body)
    call_end = next(
        event
        for event in fake_store.take_events()
        if event["type"] == "end" and "answered" in event
    )

    assert completed.returncode == 0
    assert upstream.requests == [("GET", "/stock", b"")]
    assert (call_end["answered"], call_end["flags"]) == ("live", ["unmatched_read"])
    assert call_end["response"]["status"] == 200


ABANDON_A_STREAMED_RESPONSE = """
import gc

@irimi.workflow
def abandon_a_streamed_response():
    client = http_library.Client()
    request = client.build_request("GET", os.environ["UPSTREAM_URL"] + "/stock")
    client.send(request, stream=True)
    gc.collect()

abandon_a_streamed_response()
"""


@pytest.mark.parametrize("library", ["httpx", "httpx2"])
def test_a_live_response_dropped_unread_and_unclosed_is_still_ended(
    fake_store: Any,
    recorded_events: TakeEvents,
    upstream: Any,
    monkeypatch: Any,
    library: str,
) -> None:
    run_id = store_a_recorded_run(fake_store, recorded_events)
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)

    completed = run_shadow_script(fake_store, run_id, ABANDON_A_STREAMED_RESPONSE, library)
    call_ends = [
        event
        for event in fake_store.take_events()
        if event["type"] == "end" and "answered" in event
    ]

    assert (completed.returncode, completed.stderr) == (0, "")
    assert [(end["answered"], end["flags"]) for end in call_ends] == [
        ("live", ["response_body_incomplete", "unmatched_read"])
    ]


@dataclass(frozen=True)
class Client:
    library: str
    mode: Mode


CLIENTS = (
    Client("httpx", "sync"),
    Client("httpx", "async"),
    Client("httpx2", "sync"),
    Client("httpx2", "async"),
    Client("requests", "sync"),
    Client("urllib3", "sync"),
    Client("aiohttp", "async"),
)
ASYNC_CLIENTS = tuple(client for client in CLIENTS if client.mode == "async")


def name_client(client: Client) -> str:
    return f"{client.library}-{client.mode}"


@pytest.fixture(params=CLIENTS, ids=name_client)
def client(request: pytest.FixtureRequest) -> Client:
    chosen: Client = request.param
    return chosen


def record_calls(
    recorded_events: TakeEvents,
    upstream: Any,
    client: Client,
    steps: tuple[tuple[Call, Answer], ...],
) -> list[dict[str, Any]]:
    sender: dict[str, Any] = {}
    exec(write_sender(client.library), sender)

    @irimi.workflow
    def recorded_calls() -> None:
        for call, answer in steps:
            upstream.set_answer(call[1], **answer)
            if client.mode == "sync":
                sender["send_sync"](call)
            else:
                asyncio.run(sender["send_async"](call))

    recorded_calls()
    return recorded_events()


def store_recorded_calls(
    store: Any,
    recorded_events: TakeEvents,
    upstream: Any,
    client: Client,
    steps: tuple[tuple[Call, Answer], ...],
) -> str:
    return store_run(store, record_calls(recorded_events, upstream, client, steps))


def move_recorded_calls(
    events: list[dict[str, Any]], upstream_url: str, address: str
) -> list[dict[str, Any]]:
    upstream_host, host = urlsplit(upstream_url).hostname, urlsplit(address).hostname
    moved = json.dumps(events).replace(upstream_url, address)
    moved_events: list[dict[str, Any]] = json.loads(
        moved.replace(f" {upstream_host}/", f" {host}/")
    )
    return moved_events


def json_answer(value: Any, **fields: Any) -> Answer:
    return {"chunks": [json.dumps(value).encode()], **fields}


def replay_calls(
    store: Any, run_id: str, upstream: Any, client: Client, calls: tuple[Call, ...]
) -> tuple[list[list[Any]], list[dict[str, Any]], int]:
    requests_before = len(upstream.requests)
    completed = run_shadow_script(
        store, run_id, "print(json.dumps(replay_calls()))", client.library, calls, client.mode
    )
    assert completed.stderr == ""
    assert completed.returncode == 0
    answers = json.loads(completed.stdout)
    ended = [
        event for event in store.take_events() if event["type"] == "end" and "answered" in event
    ]
    return answers, ended, len(upstream.requests) - requests_before


def test_a_matching_read_is_served_from_the_recording(
    fake_store: Any,
    recorded_events: TakeEvents,
    upstream: Any,
    client: Client,
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)
    read: Call = ("GET", "/stock", None)
    run_id = store_recorded_calls(
        fake_store, recorded_events, upstream, client, ((read, json_answer({"n": 5})),)
    )
    upstream.set_answer("/stock", **json_answer({"n": 0}))

    answers, ended, new_requests = replay_calls(fake_store, run_id, upstream, client, (read,))

    assert answers == [[200, '{"n": 5}']]
    assert new_requests == 0
    assert (ended[0]["answered"], ended[0]["matched"]["rule"]) == ("recorded", "same request")


def test_a_changed_write_is_not_sent_and_gets_the_recorded_response(
    fake_store: Any,
    recorded_events: TakeEvents,
    upstream: Any,
    client: Client,
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)
    recorded_write: Call = ("POST", "/refund", '{"amount": 5}')
    run_id = store_recorded_calls(
        fake_store,
        recorded_events,
        upstream,
        client,
        ((recorded_write, json_answer({"refund": "r-1"})),),
    )

    answers, ended, new_requests = replay_calls(
        fake_store, run_id, upstream, client, (("POST", "/refund", '{"amount": 6}'),)
    )

    assert answers == [[200, '{"refund": "r-1"}']]
    assert new_requests == 0
    assert (ended[0]["answered"], ended[0]["changed"]) == ("recorded", True)


def test_a_new_write_is_not_sent_and_gets_the_generic_fake(
    fake_store: Any,
    recorded_events: TakeEvents,
    upstream: Any,
    client: Client,
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)
    run_id = store_recorded_calls(
        fake_store,
        recorded_events,
        upstream,
        client,
        ((("GET", "/stock", None), json_answer({"n": 5})),),
    )

    answers, ended, new_requests = replay_calls(
        fake_store, run_id, upstream, client, (("POST", "/charge", "{}"),)
    )

    assert answers == [[200, "{}"]]
    assert new_requests == 0
    assert (ended[0]["answered"], ended[0]["flags"]) == ("faked", ["new_write"])


def test_an_unmatched_read_goes_live_and_is_flagged(
    fake_store: Any,
    recorded_events: TakeEvents,
    upstream: Any,
    client: Client,
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)
    run_id = store_recorded_calls(
        fake_store,
        recorded_events,
        upstream,
        client,
        ((("GET", "/stock", None), json_answer({"n": 5})),),
    )
    upstream.set_answer("/prices", **json_answer({"price": 3}))

    answers, ended, new_requests = replay_calls(
        fake_store, run_id, upstream, client, (("GET", "/prices", None),)
    )

    assert answers == [[200, '{"price": 3}']]
    assert new_requests == 1
    assert (ended[0]["answered"], ended[0]["flags"]) == ("live", ["unmatched_read"])


def test_a_served_call_opens_no_connection(
    fake_store: Any,
    recorded_events: TakeEvents,
    upstream: Any,
    client: Client,
    unused_url: str,
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)
    read: Call = ("GET", "/stock", None)
    events = record_calls(recorded_events, upstream, client, ((read, json_answer({"n": 5})),))
    run_id = store_run(fake_store, move_recorded_calls(events, upstream.url, unused_url))
    monkeypatch.setenv("UPSTREAM_URL", unused_url)

    answers, ended, _ = replay_calls(fake_store, run_id, upstream, client, (read,))

    assert answers == [[200, '{"n": 5}']]
    assert ended[0]["answered"] == "recorded"


SENDS_THROUGH_ONE_POOLED_CONNECTION = {
    "requests": """
session = http_library.Session()
session.mount("http://", http_library.adapters.HTTPAdapter(pool_maxsize=1, pool_block=True))
print(json.dumps([session.get(os.environ["UPSTREAM_URL"] + "/stock").json() for _ in range(2)]))
""",
    "urllib3": """
pool = http_library.connection_from_url(os.environ["UPSTREAM_URL"], maxsize=1, block=True)
print(json.dumps([pool.urlopen("GET", "/stock", preload_content=False).json() for _ in range(2)]))
""",
}


@pytest.mark.parametrize("library", ["requests", "urllib3"])
def test_a_served_call_gives_its_pooled_connection_back(
    fake_store: Any, recorded_events: TakeEvents, upstream: Any, library: str, monkeypatch: Any
) -> None:
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)
    read: Call = ("GET", "/stock", None)
    run_id = store_recorded_calls(
        fake_store,
        recorded_events,
        upstream,
        Client(library, "sync"),
        ((read, json_answer({"n": 5})), (read, json_answer({"n": 6}))),
    )

    completed = run_shadow_script(
        fake_store,
        run_id,
        SENDS_THROUGH_ONE_POOLED_CONNECTION[library],
        library,
        timeout_seconds=10,
    )

    assert completed.stderr == ""
    assert json.loads(completed.stdout) == [{"n": 5}, {"n": 6}]


def test_a_503_urllib3_retried_replays_to_the_answer_of_the_retry(
    fake_store: Any, recorded_events: TakeEvents, upstream: Any, monkeypatch: Any
) -> None:
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)
    client = Client("urllib3", "sync")
    read: Call = ("GET", "/busy", None)
    upstream.set_first_answer("/busy", status=503, headers=[("Retry-After", "0")], chunks=[b"busy"])
    run_id = store_recorded_calls(
        fake_store, recorded_events, upstream, client, ((read, json_answer({"n": 5})),)
    )

    answers, ended, new_requests = replay_calls(fake_store, run_id, upstream, client, (read,))

    assert answers == [[200, '{"n": 5}']]
    assert [call_end["answered"] for call_end in ended] == ["recorded", "recorded"]
    assert new_requests == 0


MOVED: Call = ("GET", "/v1/stock", None)


def store_a_recorded_redirect(
    store: Any, recorded_events: TakeEvents, upstream: Any, client: Client
) -> str:
    upstream.set_answer("/v2/stock", **json_answer({"n": 2}))
    redirect = {"status": 307, "headers": [("Location", "/v2/stock")], "chunks": [b""]}
    return store_recorded_calls(store, recorded_events, upstream, client, ((MOVED, redirect),))


@pytest.mark.parametrize(
    "client",
    [Client("requests", "sync"), Client("urllib3", "sync"), Client("aiohttp", "async")],
    ids=name_client,
)
def test_a_recorded_redirect_replays_to_the_final_response(
    fake_store: Any, recorded_events: TakeEvents, upstream: Any, client: Client, monkeypatch: Any
) -> None:
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)
    run_id = store_a_recorded_redirect(fake_store, recorded_events, upstream, client)

    answers, ended, new_requests = replay_calls(fake_store, run_id, upstream, client, (MOVED,))

    assert answers == [[200, '{"n": 2}']]
    assert [call_end["answered"] for call_end in ended] == ["recorded", "recorded"]
    assert new_requests == 0


DESCRIBE_A_FOLLOWED_AIOHTTP_RESPONSE = """
async def follow_redirect():
    async with http_library.ClientSession() as session:
        async with session.get(os.environ["UPSTREAM_URL"] + "/v1/stock") as response:
            return {
                "url": str(response.url),
                "request": str(response.request_info.url),
                "history": [[moved.status, str(moved.url)] for moved in response.history],
            }

@irimi.workflow
def describe_followed_response():
    return asyncio.run(follow_redirect())

print(json.dumps(describe_followed_response()))
"""


def test_a_served_aiohttp_response_carries_its_url_request_and_history(
    fake_store: Any, recorded_events: TakeEvents, upstream: Any, monkeypatch: Any
) -> None:
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)
    client = Client("aiohttp", "async")
    run_id = store_a_recorded_redirect(fake_store, recorded_events, upstream, client)
    requests_before = len(upstream.requests)

    completed = run_shadow_script(
        fake_store, run_id, DESCRIBE_A_FOLLOWED_AIOHTTP_RESPONSE, client.library
    )

    assert completed.stderr == ""
    assert len(upstream.requests) == requests_before
    assert json.loads(completed.stdout) == {
        "url": f"{upstream.url}/v2/stock",
        "request": f"{upstream.url}/v2/stock",
        "history": [[307, f"{upstream.url}/v1/stock"]],
    }


class ConnectionCounter(socketserver.TCPServer):
    def __init__(self) -> None:
        self.connections = 0
        super().__init__(("127.0.0.1", 0), socketserver.BaseRequestHandler)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def process_request(self, request: Any, client_address: Any) -> None:
        self.connections += 1
        self.shutdown_request(request)


@pytest.fixture
def refusing_proxy() -> Iterator[ConnectionCounter]:
    listener = ConnectionCounter()
    threading.Thread(target=listener.serve_forever, args=(0.01,), daemon=True).start()
    yield listener
    listener.shutdown()
    listener.server_close()


LIVE_READ_THROUGH_A_PROXY = """
try:
    send_sync(("GET", "/prices", None))
except http_library.ConnectionError:
    print("the proxy refused it")
"""


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_a_served_call_never_reaches_the_proxy_and_a_live_one_does(
    fake_store: Any,
    recorded_events: TakeEvents,
    upstream: Any,
    refusing_proxy: ConnectionCounter,
    scheme: str,
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)
    client = Client("requests", "sync")
    read: Call = ("GET", "/stock", None)
    events = record_calls(recorded_events, upstream, client, ((read, json_answer({"n": 5})),))
    address = f"{scheme}://api.example.test"
    run_id = store_run(fake_store, move_recorded_calls(events, upstream.url, address))
    monkeypatch.setenv("UPSTREAM_URL", address)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(name, refusing_proxy.url)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1")

    answers, _, _ = replay_calls(fake_store, run_id, upstream, client, (read,))
    connections_while_served = refusing_proxy.connections
    completed = run_shadow_script(fake_store, run_id, LIVE_READ_THROUGH_A_PROXY, "requests")
    call_end = next(event for event in fake_store.take_events() if "answered" in event)

    assert answers == [[200, '{"n": 5}']]
    assert connections_while_served == 0
    assert completed.stdout == "the proxy refused it\n"
    assert refusing_proxy.connections > 0
    assert (call_end["status"], call_end["answered"]) == ("error", "live")


def test_a_recorded_gzip_and_a_recorded_chunked_response_are_readable(
    fake_store: Any,
    recorded_events: TakeEvents,
    upstream: Any,
    client: Client,
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)
    compressed: Call = ("GET", "/compressed", None)
    chunked: Call = ("GET", "/chunked", None)
    gzip_answer = {
        "headers": [("Content-Type", "application/json"), ("Content-Encoding", "gzip")],
        "chunks": [gzip.compress(b'{"zipped": true}')],
    }
    chunked_answer = {"chunks": [b'{"parts":', b" [1,", b" 2]}"]}
    run_id = store_recorded_calls(
        fake_store,
        recorded_events,
        upstream,
        client,
        ((compressed, gzip_answer), (chunked, chunked_answer)),
    )

    answers, ended, new_requests = replay_calls(
        fake_store, run_id, upstream, client, (compressed, chunked)
    )

    assert [json.loads(text) for _, text in answers] == [{"zipped": True}, {"parts": [1, 2]}]
    assert [call_end["answered"] for call_end in ended] == ["recorded", "recorded"]
    assert new_requests == 0


READ_A_SERVED_AIOHTTP_RESPONSE = """
async def read(response):
{read}

async def send_and_read():
    async with http_library.ClientSession() as session:
        address = os.environ["UPSTREAM_URL"] + "{path}"
        async with session.request("{method}", address) as response:
            return await read(response)

@irimi.workflow
def replay_read():
    return asyncio.run(send_and_read())

print(json.dumps(replay_read()))
"""
READ_THE_BODY = "    return (await response.read()).decode()"
READ_THE_STATUS_RAISED = """
    try:
        response.raise_for_status()
    except http_library.ClientResponseError as error:
        return error.status
"""
READ_THE_BODY_IN_CHUNKS = """
    chunks = [chunk async for chunk in response.content.iter_chunked(4)]
    return b"".join(chunks).decode()
"""
READ_THE_NOTE = '    return [response.headers.get("X-Note"), response.headers.get("X-Injected")]'
WIRE_UTF8_NAME = "名".encode().decode("latin-1")


@dataclass(frozen=True)
class ServedRead:
    call: Call
    answer: Answer
    read: str
    expected: Any
    recorded_text_replaced: tuple[str, str] = ("", "")


SERVED_READS = {
    "a HEAD has an empty body": ServedRead(
        ("HEAD", "/stock", None), json_answer({"n": 5}), READ_THE_BODY, ""
    ),
    "a 4xx raises with the recorded status": ServedRead(
        ("GET", "/missing", None), json_answer({}, status=404), READ_THE_STATUS_RAISED, 404
    ),
    "the body streams in chunks": ServedRead(
        ("GET", "/chunked", None),
        {"chunks": [b'{"parts":', b" [1,", b" 2]}"]},
        READ_THE_BODY_IN_CHUNKS,
        '{"parts": [1, 2]}',
    ),
    "a utf-8 header from the wire": ServedRead(
        ("GET", "/file", None),
        json_answer({}, headers=[("X-Note", f"filename={WIRE_UTF8_NAME}.txt")]),
        READ_THE_NOTE,
        ["filename=名.txt", None],
    ),
    "a header latin-1 cannot hold": ServedRead(
        ("GET", "/file", None),
        json_answer({}, headers=[("X-Note", "filename=NAME.txt")]),
        READ_THE_NOTE,
        ["filename=名.txt", None],
        ("NAME", "名"),
    ),
    "a header with a line break is dropped": ServedRead(
        ("GET", "/file", None),
        json_answer({}, headers=[("X-Note", "before")]),
        READ_THE_NOTE,
        [None, None],
        ("before", "before\r\nX-Injected: 1"),
    ),
}


def replace_recorded_text(
    events: list[dict[str, Any]], replaced: tuple[str, str]
) -> list[dict[str, Any]]:
    old, new = replaced
    if not old:
        return events
    replaced_events: list[dict[str, Any]] = json.loads(
        json.dumps(events).replace(old, json.dumps(new)[1:-1])
    )
    return replaced_events


@pytest.mark.parametrize("served_read", SERVED_READS.values(), ids=SERVED_READS.keys())
def test_a_served_aiohttp_response_reads_like_a_live_one(
    fake_store: Any,
    recorded_events: TakeEvents,
    upstream: Any,
    served_read: ServedRead,
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)
    client = Client("aiohttp", "async")
    events = record_calls(
        recorded_events, upstream, client, ((served_read.call, served_read.answer),)
    )
    replaced_events = replace_recorded_text(events, served_read.recorded_text_replaced)
    run_id = store_run(fake_store, replaced_events)
    requests_before = len(upstream.requests)
    method, path, _ = served_read.call

    completed = run_shadow_script(
        fake_store,
        run_id,
        READ_A_SERVED_AIOHTTP_RESPONSE.format(read=served_read.read, method=method, path=path),
        client.library,
    )

    assert completed.stderr == ""
    assert json.loads(completed.stdout) == served_read.expected
    assert len(upstream.requests) == requests_before


READ_COMPRESSED_THROUGH_AIOHTTP = """
async def read_compressed():
    async with http_library.ClientSession({session_options}) as session:
        address = os.environ["UPSTREAM_URL"] + "/compressed"
        async with session.get(address{request_options}) as response:
            return await response.read()

@irimi.workflow
def replay_compressed_read():
    return asyncio.run(read_compressed())

print(replay_compressed_read().hex())
"""


@pytest.mark.parametrize(
    ("session_options", "request_options", "is_decompressed"),
    [
        ("", "", True),
        ("auto_decompress=False", "", False),
        ("", ", auto_decompress=False", False),
    ],
    ids=["by default", "turned off for the session", "turned off for the request"],
)
def test_aiohttp_decompresses_a_compressed_recording_only_when_it_auto_decompresses(
    fake_store: Any,
    recorded_events: TakeEvents,
    upstream: Any,
    session_options: str,
    request_options: str,
    is_decompressed: bool,
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)
    zipped = gzip.compress(b'{"zipped": true}')
    gzip_answer = {
        "headers": [("Content-Type", "application/json"), ("Content-Encoding", "gzip")],
        "chunks": [zipped],
    }
    run_id = store_recorded_calls(
        fake_store,
        recorded_events,
        upstream,
        Client("httpx", "async"),
        ((("GET", "/compressed", None), gzip_answer),),
    )
    requests_before = len(upstream.requests)

    completed = run_shadow_script(
        fake_store,
        run_id,
        READ_COMPRESSED_THROUGH_AIOHTTP.format(
            session_options=session_options, request_options=request_options
        ),
        "aiohttp",
    )

    assert completed.stderr == ""
    content = bytes.fromhex(completed.stdout)
    assert content == (b'{"zipped": true}' if is_decompressed else zipped)
    assert len(upstream.requests) == requests_before


@pytest.mark.parametrize("client", ASYNC_CLIENTS, ids=name_client)
def test_concurrent_identical_reads_each_get_their_own_recorded_answer(
    fake_store: Any,
    recorded_events: TakeEvents,
    upstream: Any,
    client: Client,
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)
    read: Call = ("GET", "/ticket", None)
    run_id = store_recorded_calls(
        fake_store,
        recorded_events,
        upstream,
        client,
        tuple((read, json_answer({"ticket": number})) for number in range(3)),
    )

    answers, _, new_requests = replay_calls(
        fake_store, run_id, upstream, client, (read, read, read)
    )

    assert sorted(json.loads(text)["ticket"] for _, text in answers) == [0, 1, 2]
    assert new_requests == 0


def test_an_unreadable_request_is_faked_and_flagged(
    fake_store: Any,
    recorded_events: TakeEvents,
    upstream: Any,
    client: Client,
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)
    run_id = store_recorded_calls(
        fake_store,
        recorded_events,
        upstream,
        client,
        ((("GET", "/stock", None), json_answer({"n": 5})),),
    )
    requests_before = len(upstream.requests)

    completed = run_shadow_script(
        fake_store,
        run_id,
        "print(json.dumps(replay_unreadable_request()))",
        client.library,
        mode=client.mode,
    )
    events = fake_store.take_events()
    call_start = next(event for event in events if event.get("name") == "undescribed call")
    call_end = next(event for event in events if event["type"] == "end" and "answered" in event)

    assert completed.returncode == 0
    assert (
        "irimi failed to describe an outbound call in a replay, so it was faked; "
        "the replay carries on, faking any call irimi could not decide, "
        "and its recording may be incomplete"
    ) in completed.stderr
    assert json.loads(completed.stdout) == [200, "{}"]
    assert len(upstream.requests) == requests_before
    assert call_start["span_id"] == call_end["span_id"]
    assert (call_end["answered"], call_end["flags"]) == ("faked", ["undescribed_call"])
