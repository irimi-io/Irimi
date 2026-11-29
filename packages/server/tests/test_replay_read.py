import json
from typing import Any

import pytest

RUN_START = {
    "id": "e1",
    "type": "start",
    "trace_id": "t7c1",
    "span_id": "s1",
    "time_unix_nano": "1795341600000000000",
    "parent_span_id": None,
    "kind": "workflow",
    "name": "handle_ticket",
    "seq": 0,
    "added_by_a_newer_sdk": {"anything": [1, 2]},
}
RUN_END = {
    "id": "e2",
    "type": "end",
    "trace_id": "t7c1",
    "span_id": "s1",
    "time_unix_nano": "1795341602340000000",
    "status": "ok",
}
RUN_NOTE = {
    "id": "e3",
    "type": "added_by_a_newer_sdk",
    "trace_id": "t7c1",
    "span_id": "s1",
    "time_unix_nano": "1795341601000000000",
}
LATE_NOTE = {**RUN_NOTE, "id": "e4"}
MEGABYTE = 1024 * 1024


def test_a_run_is_read_back_as_written_in_pages_that_hold_while_events_arrive(
    server: Any,
) -> None:
    server.post("/v1/events", {"events": [RUN_END, RUN_START, RUN_NOTE]})
    status, first = server.get("/v1/runs/t7c1/events?limit=2")
    server.post("/v1/events", {"events": [LATE_NOTE, RUN_END]})
    _, second = server.get(f"/v1/runs/t7c1/events?cursor={first['next_cursor']}")

    assert status == 200
    assert first["events"] == [RUN_END, RUN_START]
    assert second == {"events": [RUN_NOTE, LATE_NOTE], "next_cursor": None}


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"status": None, "flags": None, "environment": None, "mode": None, "events_produced": None},
        {
            "status": True,
            "flags": "odd",
            "environment": 7,
            "mode": {"a": [1]},
            "events_produced": "2",
        },
        {"status": "ok", "flags": ["unattached", {"later": 1}], "events_produced": 2.5},
    ],
)
def test_a_field_the_store_keeps_apart_is_read_back_as_written(
    server: Any, fields: dict[str, Any]
) -> None:
    events = [{**RUN_START, **fields}, {**RUN_NOTE, **fields}, {**RUN_START, "id": "e9"}]
    server.post("/v1/events", {"events": events})

    assert server.get("/v1/runs/t7c1/events")[1]["events"] == events


def test_a_run_of_large_events_is_read_in_pages_bounded_by_size(server: Any) -> None:
    events = [
        {**RUN_NOTE, "id": f"n{number}", "text": "x" * (megabytes * MEGABYTE)}
        for number, megabytes in enumerate([3, 3, 3, 9, 1])
    ]
    for event in events:
        server.post("/v1/events", {"events": [event]})

    pages = [server.get("/v1/runs/t7c1/events")[1]]
    while pages[-1]["next_cursor"] is not None:
        pages.append(server.get(f"/v1/runs/t7c1/events?cursor={pages[-1]['next_cursor']}")[1])

    assert [event for page in pages for event in page["events"]] == events
    assert all(page["events"] for page in pages)
    assert max(len(json.dumps(page)) for page in pages if len(page["events"]) > 1) <= 8 * MEGABYTE


@pytest.mark.parametrize("query", ["", "?cursor=5"])
def test_reading_a_run_the_server_does_not_hold_is_not_found(server: Any, query: str) -> None:
    server.post("/v1/events", {"events": [RUN_START]})

    status, answer = server.get(f"/v1/runs/missing/events{query}")

    assert (status, bool(answer["error"])) == (404, True)


def test_a_cursor_past_the_end_of_a_held_run_reads_an_empty_page(server: Any) -> None:
    server.post("/v1/events", {"events": [RUN_START]})

    assert server.get("/v1/runs/t7c1/events?cursor=5") == (200, {"events": [], "next_cursor": None})


def test_a_read_under_an_unknown_version_is_refused_with_the_accepted_versions(server: Any) -> None:
    status, answer = server.get("/v2/runs/t7c1/events")

    assert (status, answer["accepted_versions"]) == (404, ["v1"])


@pytest.mark.parametrize(
    "query",
    [
        "limit=0",
        "limit=-1",
        "limit=many",
        "limit=1001",
        "limit=" + "9" * 5000,
        "cursor=not-a-cursor",
        "cursor=99999999999999999999",
    ],
)
def test_a_page_request_the_server_cannot_read_is_refused_with_the_reason(
    server: Any, query: str
) -> None:
    server.post("/v1/events", {"events": [RUN_START]})

    status, answer = server.get(f"/v1/runs/t7c1/events?{query}")

    assert (status, bool(answer["error"])) == (400, True)
