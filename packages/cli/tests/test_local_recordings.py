import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

APP = """
import os
import httpx2
import irimi

irimi.init()
UPSTREAM = os.environ["UPSTREAM_URL"]

@irimi.workflow
def handle_ticket(ticket):
    charge = httpx2.get(UPSTREAM + "/v1/charges/ch_123").json()
    httpx2.post(UPSTREAM + "/v1/refunds", json={"charge": charge["id"]})
    return charge["amount"]
"""


def record_a_run(app_directory: Path) -> None:
    (app_directory / "ticket_app.py").write_text(APP)
    environment = {
        name: value for name, value in os.environ.items() if not name.startswith("IRIMI_")
    }
    subprocess.run(
        [sys.executable, "-c", "import ticket_app; ticket_app.handle_ticket({'id': 'T-1'})"],
        env=environment,
        cwd=app_directory,
        check=True,
        timeout=60,
    )


def test_runs_recorded_without_a_server_are_listed_replayed_and_kept(
    run_irimi: Any, tmp_path: Path, upstream: Any
) -> None:
    record_a_run(tmp_path)
    [recorded] = json.loads(run_irimi("", "runs", "--json", cwd=tmp_path).stdout)["runs"]
    requests_before_the_replay = list(upstream.requests)

    replayed = run_irimi("", "replay", recorded["id"], "--diff", cwd=tmp_path)
    replay_id = replayed.stdout.split()[3]
    shown = run_irimi("", "runs", replay_id, cwd=tmp_path)

    assert replayed.returncode == 0, replayed.stderr
    assert "http POST 127.0.0.1/v1/refunds  same" in replayed.stdout
    assert upstream.requests == requests_before_the_replay
    assert shown.returncode == 0
    assert "handle_ticket" in shown.stdout


def test_a_batch_cut_off_by_a_crash_is_left_out_and_the_runs_before_it_are_read(
    run_irimi: Any, tmp_path: Path, upstream: Any
) -> None:
    record_a_run(tmp_path)
    [events_file] = (tmp_path / ".irimi" / "events").iterdir()
    with events_file.open("a") as cut_off:
        cut_off.write('{"events": [{"id": ')

    listed = run_irimi("", "runs", "--json", cwd=tmp_path)

    assert listed.returncode == 0
    assert len(json.loads(listed.stdout)["runs"]) == 1


def test_runs_recorded_after_a_command_are_read_by_the_next_one_and_none_twice(
    run_irimi: Any, tmp_path: Path, upstream: Any
) -> None:
    record_a_run(tmp_path)
    run_irimi("", "runs", cwd=tmp_path)
    with next((tmp_path / ".irimi" / "events").iterdir()).open("a") as garbled:
        garbled.write("not json\n")
    record_a_run(tmp_path)

    first = run_irimi("", "runs", "--json", cwd=tmp_path)
    second = run_irimi("", "runs", "--json", cwd=tmp_path)

    assert len(json.loads(second.stdout)["runs"]) == 2
    assert "irimi skipped 1 recorded batches" in first.stderr
    assert second.stderr == ""
