import time
from typing import Any

import pytest
from irimi_server.diff_documents import parse_diff, write_diff
from irimi_server.reader_documents import ReaderDocumentError

Row = tuple[str, str | None, str, str, dict[str, Any], dict[str, Any] | None]
REFUSAL = 'expected {"base": "<run id>", "candidate": "<run id>"}'
CHARGE_BODY = {
    "encoding": "text",
    "data": '{"id": "ch_1", "amount": 4200}',
    "content_type": "application/json",
}


def record_run(server: Any, trace: str, calls: list[Row], span_prefix: str = "s") -> None:
    events: list[dict[str, Any]] = []
    for place, (span, parent, kind, name, start_fields, end_fields) in enumerate(calls):
        span_id = span_prefix + span
        parent_span_id = None if parent is None else span_prefix + parent
        events.append(
            {
                "id": f"{trace}-{span_id}-start",
                "type": "start",
                "trace_id": trace,
                "span_id": span_id,
                "time_unix_nano": str(time.time_ns()),
                "parent_span_id": parent_span_id,
                "kind": kind,
                "name": name,
                "seq": place,
                **start_fields,
            }
        )
        if end_fields is not None:
            events.append(
                {
                    "id": f"{trace}-{span_id}-end",
                    "type": "end",
                    "trace_id": trace,
                    "span_id": span_id,
                    "time_unix_nano": str(time.time_ns()),
                    **end_fields,
                }
            )
    for first in range(0, len(events), 500):
        status, _ = server.post("/v1/events", {"events": events[first : first + 500]})
        assert status == 200


def root_row(output: Any = "Refund issued", is_finished: bool = True) -> Row:
    start_fields = {"input": {"args": [{"id": "T-1"}], "kwargs": {}}}
    end_fields = {"status": "ok", "output": output} if is_finished else None
    return ("1", None, "workflow", "handle_ticket", start_fields, end_fields)


def charge_row(trace: str, body: dict[str, Any] = CHARGE_BODY) -> Row:
    request = {"method": "GET", "url": "https://x/v1/charges", "headers": {"date": trace}}
    response = {"status": 200, "headers": {"x-request-id": trace}, "body": body}
    return (
        "2",
        "1",
        "http",
        "GET /v1/charges",
        {"request": request},
        {"status": "ok", "response": response},
    )


def refund_row(version: str = "v1") -> Row:
    start_fields = {"write": True, "input": {"args": ["T-1", version], "kwargs": {}}}
    return (
        "3",
        "1",
        "function",
        "record_refund",
        start_fields,
        {"status": "ok", "output": {"row_id": 9917}},
    )


def audit_row() -> Row:
    request = {"method": "POST", "url": "https://x/v1/audit"}
    return ("4", "1", "http", "POST /v1/audit", {"request": request}, {"status": "ok"})


def ticket_run(trace: str) -> list[Row]:
    return [root_row(), charge_row(trace), refund_row()]


def record_audit_runs(server: Any) -> None:
    record_run(server, "t1", ticket_run("t1"))
    record_run(server, "t2", [root_row(), refund_row(), audit_row()], span_prefix="c")


def diff(server: Any, base: str, candidate: str) -> Any:
    return server.post("/api/v1/diffs", {"base": base, "candidate": candidate})


def test_a_run_diffed_against_a_copy_of_itself_is_all_same(server: Any) -> None:
    record_run(server, "t1", ticket_run("t1"))
    record_run(server, "t2", ticket_run("t2"), span_prefix="c")

    status, answer = diff(server, "t1", "t2")
    document = answer["diff"]

    assert status == 200
    assert document["verdict"] == {
        "is_same_input": True,
        "is_same_output": True,
        "is_same_writes": True,
        "counts": {"same": 3, "changed": 0, "new": 0, "missing": 0},
    }
    assert document["pairing_version"] == 1
    assert document["base"] == {"run_id": "t1", "name": "handle_ticket", "conditions": []}
    assert all(pairing["changes"] == [] for pairing in document["pairings"])
    assert document["pairings"][0]["rule"] == "root"
    assert document["pairings"][0]["base"] == {
        "span_id": "s1",
        "parent_span_id": None,
        "kind": "workflow",
        "name": "handle_ticket",
    }


def test_the_same_run_on_both_sides_is_all_same(server: Any) -> None:
    record_run(server, "t1", ticket_run("t1"))

    _, answer = diff(server, "t1", "t1")

    assert answer["diff"]["verdict"]["counts"]["same"] == 3


def test_changed_values_are_reported_where_they_are(server: Any) -> None:
    record_run(server, "t1", ticket_run("t1"))
    changed_body = {**CHARGE_BODY, "data": '{"id": "ch_1", "amount": 4300}'}
    record_run(
        server,
        "t2",
        [root_row("Refund issued again"), charge_row("t2", changed_body), refund_row("v2")],
        span_prefix="c",
    )

    _, answer = diff(server, "t1", "t2")
    root, charge, refund = answer["diff"]["pairings"]
    verdict = answer["diff"]["verdict"]

    assert [pairing["mark"] for pairing in (root, charge, refund)] == ["changed"] * 3
    assert refund["is_write"] is True
    assert refund["changes"] == [
        {
            "kind": "replaced",
            "base_path": ["input", "args", 1],
            "candidate_path": ["input", "args", 1],
            "base": "v1",
            "candidate": "v2",
        }
    ]
    [charge_change] = charge["changes"]
    assert charge_change["base_path"] == ["response", "body", "data", "amount"]
    assert (charge_change["base"], charge_change["candidate"]) == (4200, 4300)
    assert (verdict["is_same_input"], verdict["is_same_output"], verdict["is_same_writes"]) == (
        True,
        False,
        False,
    )


def test_a_new_and_a_missing_call_are_marked_and_the_rest_still_pair(server: Any) -> None:
    record_audit_runs(server)

    _, answer = diff(server, "t1", "t2")
    pairings = answer["diff"]["pairings"]
    new = pairings[3]

    assert [
        (
            pairing["mark"],
            pairing["base"] and pairing["base"]["name"],
            pairing["candidate"] and pairing["candidate"]["name"],
        )
        for pairing in pairings
    ] == [
        ("same", "handle_ticket", "handle_ticket"),
        ("missing", "GET /v1/charges", None),
        ("same", "record_refund", "record_refund"),
        ("new", None, "POST /v1/audit"),
    ]
    assert (new["rule"], new["is_write"], new["base"]) == (None, True, None)
    assert answer["diff"]["verdict"]["counts"] == {"same": 2, "changed": 0, "new": 1, "missing": 1}
    assert answer["diff"]["verdict"]["is_same_writes"] is False


def test_swapping_the_sides_swaps_new_and_missing(server: Any) -> None:
    record_audit_runs(server)

    _, answer = diff(server, "t2", "t1")
    audit = next(
        pairing
        for pairing in answer["diff"]["pairings"]
        if pairing["base"] and pairing["base"]["name"] == "POST /v1/audit"
    )

    assert answer["diff"]["verdict"]["counts"] == {"same": 2, "changed": 0, "new": 1, "missing": 1}
    assert audit["mark"] == "missing"


def test_a_run_that_has_not_finished_has_no_verdict_on_its_output(server: Any) -> None:
    record_run(server, "t1", ticket_run("t1"))
    record_run(
        server,
        "t2",
        [root_row(is_finished=False), charge_row("t2"), refund_row()],
        span_prefix="c",
    )

    status, answer = diff(server, "t1", "t2")
    root = answer["diff"]["pairings"][0]

    assert status == 200
    assert answer["diff"]["verdict"]["is_same_output"] is None
    assert answer["diff"]["candidate"]["conditions"] == ["unfinished"]
    assert root["mark"] == "changed"
    assert {
        "kind": "replaced",
        "base_path": ["status"],
        "candidate_path": ["status"],
        "base": "ok",
        "candidate": None,
    } in root["changes"]


@pytest.mark.parametrize(
    ("base_body", "candidate_body"),
    [
        ({"encoding": "text", "data": "ok"}, {"encoding": "text", "data": "fine"}),
        ({"encoding": "base64", "data": "b2s="}, {"encoding": "base64", "data": "ZmluZQ=="}),
        ({"encoding": "text", "data": '"a"'}, {"encoding": "text", "data": '"b"'}),
    ],
)
def test_a_body_that_is_not_json_is_compared_as_it_was_recorded(
    server: Any, base_body: dict[str, Any], candidate_body: dict[str, Any]
) -> None:
    record_run(server, "t1", [root_row(), charge_row("t1", base_body), refund_row()])
    record_run(server, "t2", [root_row(), charge_row("t2", candidate_body), refund_row()])

    _, answer = diff(server, "t1", "t2")
    changes = [change for pairing in answer["diff"]["pairings"] for change in pairing["changes"]]

    assert [(change["base_path"], change["base"], change["candidate"]) for change in changes] == [
        (["response", "body", "data"], base_body["data"], candidate_body["data"])
    ]


def test_a_run_larger_than_one_page_of_events_is_diffed_whole(server: Any) -> None:
    def steps(last_output: str) -> list[Row]:
        children: list[Row] = [
            (f"{place}", "root", "function", "step", {}, {"status": "ok", "output": "done"})
            for place in range(1, 1200)
        ]
        last: Row = (
            "1200",
            "root",
            "function",
            "step",
            {},
            {"status": "ok", "output": last_output},
        )
        return [("root", None, "workflow", "batch", {}, {"status": "ok"}), *children, last]

    record_run(server, "t1", steps("done"))
    record_run(server, "t2", steps("redone"))

    _, answer = diff(server, "t1", "t2")

    assert answer["diff"]["verdict"]["counts"] == {
        "same": 1200,
        "changed": 1,
        "new": 0,
        "missing": 0,
    }


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        [],
        {},
        {"base": "t1"},
        {"base": "t1", "candidate": 7},
        {"base": "", "candidate": "t1"},
    ],
)
def test_a_request_that_does_not_name_two_runs_is_refused(server: Any, body: Any) -> None:
    assert server.post("/api/v1/diffs", body) == (400, {"error": REFUSAL})


@pytest.mark.parametrize("missing_side", ["base", "candidate"])
def test_a_run_the_server_does_not_hold_is_not_found(server: Any, missing_side: str) -> None:
    record_run(server, "t1", ticket_run("t1"))
    sides = ("gone", "t1") if missing_side == "base" else ("t1", "gone")

    assert diff(server, *sides) == (404, {"error": "no run with id gone"})


def test_a_run_with_no_root_is_refused(server: Any) -> None:
    record_run(server, "t1", ticket_run("t1"))
    record_run(server, "t2", [refund_row()])

    assert diff(server, "t1", "t2") == (422, {"error": "run t2 has no root call"})


def test_a_diff_at_an_unknown_api_version_is_refused_with_the_accepted_ones(
    server: Any,
) -> None:
    status, answer = server.post("/api/v2/diffs", {"base": "t1", "candidate": "t2"})

    assert (status, answer["accepted_versions"]) == (404, ["v1"])


def test_a_diff_document_is_parsed_back_to_what_was_written(server: Any) -> None:
    record_audit_runs(server)

    _, document = diff(server, "t1", "t2")

    assert write_diff(parse_diff(document)) == document
    with pytest.raises(ReaderDocumentError):
        parse_diff({"diff": {}})
