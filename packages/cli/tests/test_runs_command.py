import json
import os
import signal
import sqlite3
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

import pytest

IRIMI = Path(sys.executable).parent / "irimi"
NOTHING_LISTENS_HERE = "http://127.0.0.1:1"


def start(trace: str, span: str, name: str, time: int, **fields: Any) -> dict[str, Any]:
    return {
        "id": f"{trace}-{span}-start",
        "type": "start",
        "trace_id": trace,
        "span_id": span,
        "time_unix_nano": str(time),
        "parent_span_id": None,
        "kind": "workflow",
        "name": name,
        "seq": 0,
        **fields,
    }


def post_events(server_url: str, *events: dict[str, Any]) -> None:
    body = json.dumps({"events": events}).encode()
    urllib.request.urlopen(urllib.request.Request(f"{server_url}/v1/events", data=body)).close()


def test_a_run_with_gaps_and_odd_values_is_printed(local_server_url: str, run_irimi: Any) -> None:
    ended_only = {
        "id": "e9",
        "type": "end",
        "trace_id": "t1",
        "span_id": "s3",
        "time_unix_nano": "130",
        "status": 7,
    }
    post_events(
        local_server_url,
        start("t1", "s1", "run", 100, flags="odd"),
        start("t1", "s2", "step", 110, parent_span_id="s1", kind="added_later", seq=1),
        ended_only,
    )

    tree = run_irimi(local_server_url, "runs", "t1")
    listed = run_irimi(local_server_url, "runs")

    assert (tree.returncode, tree.stderr) == (0, "")
    assert tree.stdout.splitlines() == [
        "run  t1  unfinished",
        "workflow run  -  -  -",
        "  added_later step  -  -  -",
        "detached:",
        "  - -  7  -  -",
    ]
    assert listed.stdout.splitlines() == ["t1  run  1970-01-01T00:00:00Z  -  -  unfinished"]


def test_a_run_whose_id_uses_every_kind_of_id_character_is_shown(
    local_server_url: str, run_irimi: Any
) -> None:
    post_events(local_server_url, start("A-b_1", "s1", "run", 100))

    shown = run_irimi(local_server_url, "runs", "A-b_1")

    assert (shown.returncode, shown.stdout.splitlines()[0]) == (0, "run  A-b_1  unfinished")


def test_the_next_page_is_named(local_server_url: str, run_irimi: Any) -> None:
    post_events(local_server_url, *(start(f"t{n}", "s1", "run", n) for n in (1, 2, 3)))

    first = run_irimi(local_server_url, "runs", "--limit", "2")
    cursor = first.stdout.splitlines()[-1].removeprefix("next page: --cursor ")
    second = run_irimi(local_server_url, "runs", "--limit", "2", "--cursor", cursor)

    assert [line.split()[0] for line in first.stdout.splitlines()[:2]] == ["t3", "t2"]
    assert [line.split()[0] for line in second.stdout.splitlines()] == ["t1"]


def test_an_empty_server_lists_no_runs(local_server_url: str, run_irimi: Any) -> None:
    listed = run_irimi(local_server_url, "runs")

    assert (listed.stdout, listed.returncode) == ("no runs\n", 0)


@pytest.mark.parametrize(
    ("arguments", "server_url"),
    [
        (["runs", "missing"], None),
        (["runs"], NOTHING_LISTENS_HERE),
        (["runs", "--limit", "0"], None),
        (["runs"], ""),
        (["runs", "--server-url", "http://127.0.0.1:abc"], None),
        (["runs", "deeper-than-can-be-shown"], None),
    ],
)
def test_a_failure_is_one_line_on_stderr_and_a_non_zero_exit(
    local_server_url: str, run_irimi: Any, arguments: list[str], server_url: str | None
) -> None:
    post_events(
        local_server_url,
        *(
            start("deeper-than-can-be-shown", f"s{depth}", "step", depth, **parent)
            for depth, parent in enumerate(
                [{}, *({"parent_span_id": f"s{depth}"} for depth in range(399))]
            )
        ),
    )

    result = run_irimi(local_server_url if server_url is None else server_url, *arguments)

    assert result.returncode != 0
    assert (result.stdout, len(result.stderr.splitlines())) == ("", 1)


def test_an_answer_that_is_not_the_servers_is_a_failure(
    local_server_url: str, run_irimi: Any
) -> None:
    post_events(local_server_url, start("t1", "s1", "run", 100))

    result = run_irimi(f"{local_server_url}/v1/runs/t1/events?ignored=", "runs")

    assert result.returncode != 0
    assert (result.stdout, len(result.stderr.splitlines())) == ("", 1)


def test_a_reader_that_stops_early_gets_no_error(local_server_url: str) -> None:
    post_events(local_server_url, *(start(f"t{n}", "s1", "run " * 200, n) for n in range(200)))

    listing = subprocess.Popen(
        [IRIMI, "runs", "--limit", "200"],
        env={**os.environ, "IRIMI_SERVER_URL": local_server_url},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert listing.stdout is not None
    assert listing.stderr is not None
    first_line = listing.stdout.readline()
    listing.stdout.close()
    errors = listing.stderr.read()
    listing.stderr.close()
    listing.wait(timeout=60)

    assert (first_line.split()[0], errors) == ("t199", "")


def test_a_server_that_cannot_start_says_why_in_one_line(
    local_server_url: str, tmp_path: Path
) -> None:
    not_a_database = tmp_path / "notes.txt"
    not_a_database.write_text("not a database " * 100)
    from_a_newer_store = tmp_path / "newer.db"
    newer = sqlite3.connect(from_a_newer_store)
    newer.execute("PRAGMA user_version = 99")
    newer.close()
    taken_port = local_server_url.rpartition(":")[2]
    attempts = [
        ["--port", taken_port, "--database", str(tmp_path / "other.db")],
        ["--port", "0", "--database", str(tmp_path / "missing" / "store.db")],
        ["--port", "0", "--database", str(not_a_database)],
        ["--port", "99999", "--database", str(tmp_path / "other.db")],
        ["--port", "0", "--database", str(from_a_newer_store)],
    ]

    results = [
        subprocess.run([IRIMI, "server", *attempt], capture_output=True, text=True, timeout=60)
        for attempt in attempts
    ]

    assert [(result.stdout, len(result.stderr.splitlines())) for result in results] == [("", 1)] * 5
    assert all(result.returncode != 0 for result in results)


def test_a_server_says_where_it_keeps_runs_and_stops_quietly_when_interrupted(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "store.db"
    server = subprocess.Popen(
        [IRIMI, "server", "--port", "0", "--database", database_path],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert server.stdout is not None
    started = [server.stdout.readline() for _ in range(3)]
    urllib.request.urlopen(f"{started[0].strip()}/api/v1/runs", timeout=10).close()

    server.send_signal(signal.SIGINT)
    _, errors = server.communicate(timeout=30)

    assert str(database_path.resolve()) in started[2]
    assert (server.returncode, errors) == (0, "")
