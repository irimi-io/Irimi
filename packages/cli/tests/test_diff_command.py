import json
import urllib.request
from collections.abc import Callable
from typing import Any

import pytest

Row = tuple[str, str | None, str, str, dict[str, Any], dict[str, Any]]

PRINTED_DIFF = """\
diff  t1  t2
input  same
output  changed
writes  changed
calls  1 same, 2 changed, 1 new, 0 missing

workflow handle_ticket  changed
  output  "Refund issued" -> "Refund issued again"
  function record_refund  changed
    input.args.1  "v1" -> "v2"
  http GET /v1/charges  same
  http POST /v1/audit  new
"""


def ticket_rows(output: str, version: str) -> list[Row]:
    refund_input = {"write": True, "input": {"args": ["T-1", version], "kwargs": {}}}
    charge_request = {"request": {"method": "GET", "url": "https://x/v1/charges"}}
    return [
        (
            "s1",
            None,
            "workflow",
            "handle_ticket",
            {"input": {"args": [], "kwargs": {}}},
            {"status": "ok", "output": output},
        ),
        ("s2", "s1", "function", "record_refund", refund_input, {"status": "ok"}),
        ("s3", "s1", "http", "GET /v1/charges", charge_request, {"status": "ok"}),
    ]


@pytest.fixture
def record_two_runs(post_events: Any, record_calls: Any) -> Callable[[str], None]:
    def record(server_url: str) -> None:
        audit_request = {"request": {"method": "POST", "url": "https://x/v1/audit"}}
        audit: Row = ("s4", "s1", "http", "POST /v1/audit", audit_request, {"status": "ok"})
        post_events(server_url, record_calls("t1", ticket_rows("Refund issued", "v1")))
        post_events(
            server_url, record_calls("t2", [*ticket_rows("Refund issued again", "v2"), audit])
        )

    return record


def test_two_runs_are_printed_call_by_call_with_what_changed(
    local_server_url: str, run_irimi: Any, record_two_runs: Any
) -> None:
    record_two_runs(local_server_url)

    printed = run_irimi(local_server_url, "diff", "t1", "t2")

    assert (printed.returncode, printed.stderr) == (0, "")
    assert printed.stdout == PRINTED_DIFF


def test_json_prints_the_servers_own_document(
    local_server_url: str, run_irimi: Any, record_two_runs: Any
) -> None:
    record_two_runs(local_server_url)
    body = json.dumps({"base": "t1", "candidate": "t2"}).encode()
    request = urllib.request.Request(f"{local_server_url}/api/v1/diffs", data=body, method="POST")
    with urllib.request.urlopen(request, timeout=10) as answer:
        server_document = answer.read()

    printed = run_irimi(local_server_url, "diff", "t1", "t2", "--json")

    assert printed.stdout.encode() == server_document


def test_a_long_value_is_only_said_to_have_changed(
    local_server_url: str, run_irimi: Any, record_two_runs: Any, post_events: Any, record_calls: Any
) -> None:
    record_two_runs(local_server_url)
    post_events(local_server_url, record_calls("t3", ticket_rows("x" * 200, "v1")))

    printed = run_irimi(local_server_url, "diff", "t1", "t3")

    assert "\n  output  changed\n" in printed.stdout


def test_a_call_the_server_holds_only_half_of_is_printed(
    local_server_url: str,
    run_irimi: Any,
    record_two_runs: Any,
    post_events: Any,
    record_calls: Any,
    end_event: Any,
) -> None:
    record_two_runs(local_server_url)
    half_call = end_event("t3", "s9", 1_795_341_600_000_000_009, status="ok")
    post_events(
        local_server_url, [*record_calls("t3", ticket_rows("Refund issued", "v1")), half_call]
    )

    printed = run_irimi(local_server_url, "diff", "t3", "t1")

    assert printed.returncode == 0
    assert printed.stdout.splitlines()[-2:] == ["detached:", "  - -  missing"]


def test_a_run_the_server_does_not_hold_exits_one_with_the_reason(
    local_server_url: str, run_irimi: Any, record_two_runs: Any
) -> None:
    record_two_runs(local_server_url)

    printed = run_irimi(local_server_url, "diff", "t1", "gone")

    assert (printed.returncode, printed.stdout, printed.stderr) == (1, "", "no run with id gone\n")


def test_diff_with_one_run_is_a_usage_error(local_server_url: str, run_irimi: Any) -> None:
    assert run_irimi(local_server_url, "diff", "t1").returncode == 2
