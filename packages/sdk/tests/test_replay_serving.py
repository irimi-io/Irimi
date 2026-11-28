import asyncio
import gzip
import json
import os
import subprocess
import sys
from collections.abc import Callable
from typing import Any

import irimi
import pytest

TakeEvents = Callable[[], list[dict[str, Any]]]
Call = tuple[str, str, str | None]
Answer = dict[str, Any]

SHADOW_SCRIPT = """
import os
from pathlib import Path

import asyncio
import json

import {library} as http_library
import irimi
from irimi._sdk import SDK

recorded_run = SDK.start_replay(os.environ, Path.cwd())

@irimi.workflow
def echo_ticket(ticket_id):
    return ticket_id

CALLS = json.loads(os.environ["REPLAY_CALLS"])
IS_ASYNC = os.environ["REPLAY_MODE"] == "async"

def read_stock():
    return http_library.get(os.environ["UPSTREAM_URL"] + "/stock").status_code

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

async def send_all_together():
    return list(await asyncio.gather(*[send_async(call) for call in CALLS]))

class UnreadableBody(http_library.ByteStream):
    def __iter__(self):
        raise OSError("unreadable")

    async def __aiter__(self):
        raise OSError("unreadable")
        yield b""

def send_unreadable_request():
    request = http_library.Request(
        "POST", os.environ["UPSTREAM_URL"] + "/x", stream=UnreadableBody(b"")
    )
    if IS_ASYNC:
        return asyncio.run(send_unreadable_request_async(request))
    with http_library.Client() as client:
        return read_answer(client.send(request))

async def send_unreadable_request_async(request):
    async with http_library.AsyncClient() as client:
        return read_answer(await client.send(request))

@irimi.workflow
def replay_calls():
    if IS_ASYNC:
        return asyncio.run(send_all_together())
    return [send_sync(call) for call in CALLS]

@irimi.workflow
def check_stock():
    return read_stock()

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


def run_shadow_script(
    store: Any,
    run_id: str,
    body: str,
    library: str = "httpx",
    calls: tuple[Call, ...] = (),
    mode: str = "sync",
) -> subprocess.CompletedProcess[str]:
    inherited = {name: value for name, value in os.environ.items() if not name.startswith("IRIMI_")}
    return subprocess.run(
        [sys.executable, "-c", SHADOW_SCRIPT.format(body=body, library=library)],
        env={
            **inherited,
            "IRIMI_STORE_URL": store.url,
            "IRIMI_REPLAY_RUN_ID": run_id,
            "REPLAY_CALLS": json.dumps(calls),
            "REPLAY_MODE": mode,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )


def store_a_recorded_run(store: Any, recorded_events: TakeEvents) -> str:
    events = record_a_run(recorded_events)
    run_id = str(events[0]["trace_id"])
    store.set_run_events(run_id, events)
    return run_id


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


def send_recorded_call(library: Any, mode: str, upstream_url: str, call: Call) -> None:
    method, path, content = call
    if mode == "sync":
        with library.Client() as client:
            client.request(method, upstream_url + path, content=content)
        return

    async def send() -> None:
        async with library.AsyncClient() as client:
            await client.request(method, upstream_url + path, content=content)

    asyncio.run(send())


def store_recorded_calls(
    store: Any,
    recorded_events: TakeEvents,
    upstream: Any,
    library: Any,
    mode: str,
    steps: tuple[tuple[Call, Answer], ...],
) -> str:
    @irimi.workflow
    def recorded_calls() -> None:
        for call, answer in steps:
            upstream.set_answer(call[1], **answer)
            send_recorded_call(library, mode, upstream.url, call)

    recorded_calls()
    events = recorded_events()
    run_id = str(events[0]["trace_id"])
    store.set_run_events(run_id, events)
    return run_id


def json_answer(value: Any, **fields: Any) -> Answer:
    return {"chunks": [json.dumps(value).encode()], **fields}


def replay_calls(
    store: Any, run_id: str, upstream: Any, library: Any, mode: str, calls: tuple[Call, ...]
) -> tuple[list[list[Any]], list[dict[str, Any]], int]:
    requests_before = len(upstream.requests)
    completed = run_shadow_script(
        store, run_id, "print(json.dumps(replay_calls()))", library.__name__, calls, mode
    )
    assert completed.stderr == ""
    assert completed.returncode == 0
    answers = json.loads(completed.stdout)
    ended = [
        event for event in store.take_events() if event["type"] == "end" and "answered" in event
    ]
    return answers, ended, len(upstream.requests) - requests_before


@pytest.fixture(params=["sync", "async"])
def mode(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def test_a_matching_read_is_served_from_the_recording(
    fake_store: Any,
    recorded_events: TakeEvents,
    upstream: Any,
    http_library: Any,
    mode: str,
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)
    read: Call = ("GET", "/stock", None)
    run_id = store_recorded_calls(
        fake_store, recorded_events, upstream, http_library, mode, ((read, json_answer({"n": 5})),)
    )
    upstream.set_answer("/stock", **json_answer({"n": 0}))

    answers, ended, new_requests = replay_calls(
        fake_store, run_id, upstream, http_library, mode, (read,)
    )

    assert answers == [[200, '{"n": 5}']]
    assert new_requests == 0
    assert (ended[0]["answered"], ended[0]["matched"]["rule"]) == ("recorded", "same request")


def test_a_changed_write_is_not_sent_and_gets_the_recorded_response(
    fake_store: Any,
    recorded_events: TakeEvents,
    upstream: Any,
    http_library: Any,
    mode: str,
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)
    recorded_write: Call = ("POST", "/refund", '{"amount": 5}')
    run_id = store_recorded_calls(
        fake_store,
        recorded_events,
        upstream,
        http_library,
        mode,
        ((recorded_write, json_answer({"refund": "r-1"})),),
    )

    answers, ended, new_requests = replay_calls(
        fake_store, run_id, upstream, http_library, mode, (("POST", "/refund", '{"amount": 6}'),)
    )

    assert answers == [[200, '{"refund": "r-1"}']]
    assert new_requests == 0
    assert (ended[0]["answered"], ended[0]["changed"]) == ("recorded", True)


def test_a_new_write_is_not_sent_and_gets_the_generic_fake(
    fake_store: Any,
    recorded_events: TakeEvents,
    upstream: Any,
    http_library: Any,
    mode: str,
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)
    run_id = store_recorded_calls(
        fake_store,
        recorded_events,
        upstream,
        http_library,
        mode,
        ((("GET", "/stock", None), json_answer({"n": 5})),),
    )

    answers, ended, new_requests = replay_calls(
        fake_store, run_id, upstream, http_library, mode, (("POST", "/charge", "{}"),)
    )

    assert answers == [[200, "{}"]]
    assert new_requests == 0
    assert (ended[0]["answered"], ended[0]["flags"]) == ("faked", ["new_write"])


def test_an_unmatched_read_goes_live_and_is_flagged(
    fake_store: Any,
    recorded_events: TakeEvents,
    upstream: Any,
    http_library: Any,
    mode: str,
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)
    run_id = store_recorded_calls(
        fake_store,
        recorded_events,
        upstream,
        http_library,
        mode,
        ((("GET", "/stock", None), json_answer({"n": 5})),),
    )
    upstream.set_answer("/prices", **json_answer({"price": 3}))

    answers, ended, new_requests = replay_calls(
        fake_store, run_id, upstream, http_library, mode, (("GET", "/prices", None),)
    )

    assert answers == [[200, '{"price": 3}']]
    assert new_requests == 1
    assert (ended[0]["answered"], ended[0]["flags"]) == ("live", ["unmatched_read"])


def test_a_recorded_gzip_and_a_recorded_chunked_response_are_readable(
    fake_store: Any,
    recorded_events: TakeEvents,
    upstream: Any,
    http_library: Any,
    mode: str,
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
        http_library,
        mode,
        ((compressed, gzip_answer), (chunked, chunked_answer)),
    )

    answers, ended, new_requests = replay_calls(
        fake_store, run_id, upstream, http_library, mode, (compressed, chunked)
    )

    assert [json.loads(text) for _, text in answers] == [{"zipped": True}, {"parts": [1, 2]}]
    assert [call_end["answered"] for call_end in ended] == ["recorded", "recorded"]
    assert new_requests == 0


def test_concurrent_identical_reads_each_get_their_own_recorded_answer(
    fake_store: Any,
    recorded_events: TakeEvents,
    upstream: Any,
    http_library: Any,
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)
    read: Call = ("GET", "/ticket", None)
    run_id = store_recorded_calls(
        fake_store,
        recorded_events,
        upstream,
        http_library,
        "async",
        tuple((read, json_answer({"ticket": number})) for number in range(3)),
    )

    answers, _, new_requests = replay_calls(
        fake_store, run_id, upstream, http_library, "async", (read, read, read)
    )

    assert sorted(json.loads(text)["ticket"] for _, text in answers) == [0, 1, 2]
    assert new_requests == 0


def test_an_unreadable_request_is_faked_and_flagged(
    fake_store: Any,
    recorded_events: TakeEvents,
    upstream: Any,
    http_library: Any,
    mode: str,
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("UPSTREAM_URL", upstream.url)
    run_id = store_recorded_calls(
        fake_store,
        recorded_events,
        upstream,
        http_library,
        mode,
        ((("GET", "/stock", None), json_answer({"n": 5})),),
    )
    requests_before = len(upstream.requests)

    completed = run_shadow_script(
        fake_store,
        run_id,
        "print(json.dumps(send_unreadable_request()))",
        http_library.__name__,
        mode=mode,
    )
    events = fake_store.take_events()
    call_start = next(event for event in events if event.get("name") == "undescribed call")
    call_end = next(event for event in events if event["type"] == "end" and "answered" in event)

    assert completed.returncode == 0
    assert "so it was faked" in completed.stderr
    assert json.loads(completed.stdout) == [200, "{}"]
    assert len(upstream.requests) == requests_before
    assert call_start["span_id"] == call_end["span_id"]
    assert (call_end["answered"], call_end["flags"]) == ("faked", ["undescribed_call"])
