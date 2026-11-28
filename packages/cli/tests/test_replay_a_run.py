import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

APP = """
import os
import httpx2
import irimi

irimi.init()
UPSTREAM = os.environ["UPSTREAM_URL"]

@irimi.function(write=True)
def record_refund(ticket_id, note):
    with open("refunds.txt", "a") as refunds:
        refunds.write(ticket_id + " " + note + "\\n")
    return {{"row_id": 9917}}

@irimi.workflow
def handle_ticket(ticket):
    charge = httpx2.get(UPSTREAM + "/v1/charges/ch_123").json()
    httpx2.post(UPSTREAM + "/v1/refunds", json={{"charge": charge["id"]}})
    record_refund(ticket["id"], "{note}")
    httpx2.get(UPSTREAM + "/v1/charges/ch_123")
    return "{result}"
"""
UNDECORATED_APP = """
from pathlib import Path
import irimi

irimi.init()

def handle_ticket(ticket):
    Path("handled").write_text(ticket["id"])
"""
HANDLE_A_TICKET = "handle_ticket({'id': 'T-1042'})"
NOTHING_LISTENS_HERE = "http://127.0.0.1:1"


def write_app(directory: Path, note: str, result: str) -> None:
    (directory / "ticket_app.py").write_text(APP.format(note=note, result=result))


def record(store_url: str, directory: Path, program: str) -> None:
    subprocess.run(
        [sys.executable, "-B", "-c", program],
        cwd=directory,
        env={**os.environ, "IRIMI_STORE_URL": store_url},
        timeout=60,
        check=True,
    )


def newest_run_id(store_url: str, run_irimi: Any) -> str:
    listed = run_irimi(store_url, "runs", "--json")
    run_id: str = json.loads(listed.stdout)["runs"][0]["id"]
    return run_id


def read_call(store_url: str, run_id: str, span_id: str) -> dict[str, Any]:
    with urllib.request.urlopen(f"{store_url}/api/v1/runs/{run_id}/calls/{span_id}") as answer:
        call: dict[str, Any] = json.loads(answer.read())["call"]
    return call


def read_root_and_calls(
    store_url: str, run_irimi: Any, run_id: str
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    shown = run_irimi(store_url, "runs", run_id, "--json")
    root = json.loads(shown.stdout)["run"]["root"]
    calls = [read_call(store_url, run_id, child["span_id"]) for child in root["children"]]
    return read_call(store_url, run_id, root["span_id"]), calls


def test_a_recorded_run_is_replayed_against_changed_code_without_sending_its_writes(
    local_store_url: str, run_irimi: Any, upstream: Any, tmp_path: Path
) -> None:
    write_app(tmp_path, note="v1", result="Refund issued")
    record(local_store_url, tmp_path, f"import ticket_app; ticket_app.{HANDLE_A_TICKET}")
    run_id = newest_run_id(local_store_url, run_irimi)
    requests_when_recorded = len(upstream.requests)
    refunds_when_recorded = (tmp_path / "refunds.txt").read_text()
    write_app(tmp_path, note="v2", result="Refund issued again")

    replayed = run_irimi(local_store_url, "replay", run_id, cwd=tmp_path)
    replay_id = newest_run_id(local_store_url, run_irimi)
    root_call, calls = read_root_and_calls(local_store_url, run_irimi, replay_id)

    assert (replayed.returncode, replayed.stderr) == (0, "")
    assert requests_when_recorded == 3
    assert len(upstream.requests) == requests_when_recorded
    assert refunds_when_recorded == "T-1042 v1\n"
    assert (tmp_path / "refunds.txt").read_text() == refunds_when_recorded
    assert replay_id != run_id
    assert root_call["mode"] == "shadow"
    assert root_call["replay"] == {"source_run": run_id}
    assert root_call["output"] == "Refund issued again"
    assert [(call["answered"], call["matched"]["rule"]) for call in calls] == [
        ("recorded", "same request"),
        ("recorded", "same request"),
        ("recorded", "same name, same position"),
        ("recorded", "same request"),
    ]
    assert calls[2]["changed"] is True
    assert [call["flags"] for call in calls] == [[], [], [], ["after_divergence"]]
    assert replayed.stdout.splitlines() == [
        f"replayed {run_id} as {replay_id}",
        f"irimi runs {replay_id} shows it",
    ]


def test_a_workflow_that_raises_in_the_replay_is_recorded_and_exits_zero(
    local_store_url: str, run_irimi: Any, upstream: Any, tmp_path: Path
) -> None:
    write_app(tmp_path, note="v1", result="Refund issued")
    record(local_store_url, tmp_path, f"import ticket_app; ticket_app.{HANDLE_A_TICKET}")
    run_id = newest_run_id(local_store_url, run_irimi)
    raising_app = APP.format(note="v1", result="unused").replace(
        'return "unused"', 'raise ValueError("the refund was refused")'
    )
    (tmp_path / "ticket_app.py").write_text(raising_app)

    replayed = run_irimi(local_store_url, "replay", run_id, cwd=tmp_path)
    replay_id = newest_run_id(local_store_url, run_irimi)
    root_call, _ = read_root_and_calls(local_store_url, run_irimi, replay_id)

    assert replayed.returncode == 0
    assert replay_id != run_id
    assert root_call["status"] == "error"
    assert replayed.stderr == "the workflow raised ValueError: the refund was refused\n"
    assert f"replayed {run_id} as {replay_id}" in replayed.stdout


def test_an_unknown_run_id_exits_one_with_a_sentence_and_imports_nothing(
    local_store_url: str, run_irimi: Any, tmp_path: Path
) -> None:
    (tmp_path / "ticket_app.py").write_text(
        'from pathlib import Path\nPath("imported").write_text("")\n'
    )

    replayed = run_irimi(local_store_url, "replay", "no-such-run", cwd=tmp_path)

    assert replayed.returncode == 1
    assert replayed.stderr.splitlines() == [
        f"The store at {local_store_url} holds no run with id no-such-run."
    ]
    assert not (tmp_path / "imported").exists()


def test_an_unreachable_store_exits_one(run_irimi: Any, tmp_path: Path) -> None:
    replayed = run_irimi(NOTHING_LISTENS_HERE, "replay", "some-run", cwd=tmp_path)

    assert replayed.returncode == 1
    assert replayed.stderr.splitlines() == [
        f"The store at {NOTHING_LISTENS_HERE} could not be reached to read run some-run."
    ]


def test_a_workflow_recorded_in_a_script_run_directly_is_refused(
    local_store_url: str, run_irimi: Any, upstream: Any, tmp_path: Path
) -> None:
    script = APP.format(note="v1", result="Refund issued") + HANDLE_A_TICKET
    record(local_store_url, tmp_path, script)
    run_id = newest_run_id(local_store_url, run_irimi)

    replayed = run_irimi(local_store_url, "replay", run_id, cwd=tmp_path)

    assert replayed.returncode == 1
    assert "module that can be imported" in replayed.stderr
    assert newest_run_id(local_store_url, run_irimi) == run_id


def test_a_function_that_is_no_longer_a_workflow_is_refused_before_it_runs(
    local_store_url: str, run_irimi: Any, upstream: Any, tmp_path: Path
) -> None:
    write_app(tmp_path, note="v1", result="Refund issued")
    record(local_store_url, tmp_path, f"import ticket_app; ticket_app.{HANDLE_A_TICKET}")
    run_id = newest_run_id(local_store_url, run_irimi)
    (tmp_path / "ticket_app.py").write_text(UNDECORATED_APP)

    replayed = run_irimi(local_store_url, "replay", run_id, cwd=tmp_path)

    assert replayed.returncode == 1
    assert replayed.stderr.splitlines() == [
        "ticket_app:handle_ticket is no longer an irimi workflow; "
        "mark it with @irimi.workflow to replay it"
    ]
    assert not (tmp_path / "handled").exists()


def test_replay_without_a_store_address_is_a_usage_error(run_irimi: Any) -> None:
    replayed = run_irimi("", "replay", "some-run")

    assert replayed.returncode == 2
    assert "no store address" in replayed.stderr
