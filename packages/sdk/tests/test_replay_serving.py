import os
import subprocess
import sys
from collections.abc import Callable
from typing import Any

import irimi
import pytest

TakeEvents = Callable[[], list[dict[str, Any]]]

SHADOW_SCRIPT = """
import os
from pathlib import Path

import httpx
import irimi
from irimi._sdk import SDK

recorded_run = SDK.start_replay(os.environ, Path.cwd())

@irimi.workflow
def echo_ticket(ticket_id):
    return ticket_id

def read_stock():
    return httpx.get(os.environ["UPSTREAM_URL"] + "/stock").status_code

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


def run_shadow_script(store: Any, run_id: str, body: str) -> subprocess.CompletedProcess[str]:
    inherited = {name: value for name, value in os.environ.items() if not name.startswith("IRIMI_")}
    return subprocess.run(
        [sys.executable, "-c", SHADOW_SCRIPT.format(body=body)],
        env={**inherited, "IRIMI_STORE_URL": store.url, "IRIMI_REPLAY_RUN_ID": run_id},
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
