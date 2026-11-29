import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

import pytest

APP = """
from pathlib import Path
import irimi
{module_imports}

irimi.init({init_arguments})

@irimi.workflow
def handle_ticket(ticket):
    {workflow_imports}
    Path("handled").write_text(ticket["id"])
    return "handled"
"""
FAKE_DRIVER = "def connect():\n    return None\n"
ALLOW = "--dangerously-allow-unpatched"


def refusal_naming(names: str) -> str:
    return (
        f"this replay would not see writes made through {names}; "
        "label them with @irimi.function(write=True), "
        "then allow the client with dangerously_allow_unpatched"
    )


def refusal_of_unpatchable(library: str) -> str:
    return (
        f"irimi cannot intercept this version of {library} in a replay; upgrade it, "
        "or allow it with dangerously_allow_unpatched if the workflow makes no calls through it"
    )


def record_app(
    server_url: str,
    directory: Path,
    drivers: tuple[str, ...],
    init_arguments: str = "",
    is_imported_in_workflow: bool = False,
) -> None:
    for driver in drivers:
        (directory / f"{driver}.py").write_text(FAKE_DRIVER)
    imports = "; ".join(f"import {driver}" for driver in drivers)
    app = APP.format(
        module_imports="" if is_imported_in_workflow else imports,
        workflow_imports=imports if is_imported_in_workflow else "",
        init_arguments=init_arguments,
    )
    (directory / "ticket_app.py").write_text(app)
    subprocess.run(
        [sys.executable, "-B", "-c", "import ticket_app; ticket_app.handle_ticket({'id': 'T-1'})"],
        cwd=directory,
        env={**os.environ, "IRIMI_SERVER_URL": server_url},
        timeout=60,
        check=True,
    )
    (directory / "handled").unlink()


def newest_run_id(server_url: str, run_irimi: Any) -> str:
    run_id: str = json.loads(run_irimi(server_url, "runs", "--json").stdout)["runs"][0]["id"]
    return run_id


def read_root(server_url: str, run_irimi: Any, run_id: str) -> dict[str, Any]:
    run = json.loads(run_irimi(server_url, "runs", run_id, "--json").stdout)["run"]
    path = f"/api/v1/runs/{run_id}/calls/{run['root']['span_id']}"
    with urllib.request.urlopen(server_url + path) as answer:
        root: dict[str, Any] = json.loads(answer.read())["call"]
    return root


def test_a_replay_stops_when_a_database_driver_is_loaded(
    local_server_url: str, run_irimi: Any, tmp_path: Path
) -> None:
    record_app(local_server_url, tmp_path, ("psycopg",))
    run_id = newest_run_id(local_server_url, run_irimi)

    replayed = run_irimi(local_server_url, "replay", run_id, cwd=tmp_path)

    assert replayed.returncode == 1
    assert replayed.stderr.splitlines() == [refusal_naming("psycopg")]
    assert not (tmp_path / "handled").exists()
    assert newest_run_id(local_server_url, run_irimi) == run_id


def test_a_client_the_workflow_imports_while_it_runs_stops_the_replay(
    local_server_url: str, run_irimi: Any, tmp_path: Path
) -> None:
    record_app(local_server_url, tmp_path, ("psycopg",), is_imported_in_workflow=True)
    run_id = newest_run_id(local_server_url, run_irimi)

    replayed = run_irimi(local_server_url, "replay", run_id, cwd=tmp_path)

    assert replayed.returncode == 1
    assert replayed.stderr.splitlines() == [refusal_naming("psycopg")]
    assert not (tmp_path / "handled").exists()


@pytest.mark.parametrize(
    ("init_arguments", "replay_options", "is_imported_in_workflow"),
    [
        ("", (ALLOW, "psycopg"), False),
        ("dangerously_allow_unpatched=['psycopg']", (), False),
        ("dangerously_allow_unpatched='psycopg'", (), False),
        ("", (ALLOW, "psycopg"), True),
    ],
    ids=["by the command", "by init", "by init as one string", "imported in the workflow"],
)
def test_a_client_can_be_allowed_by_name(
    local_server_url: str,
    run_irimi: Any,
    tmp_path: Path,
    init_arguments: str,
    replay_options: tuple[str, ...],
    is_imported_in_workflow: bool,
) -> None:
    record_app(local_server_url, tmp_path, ("psycopg",), init_arguments, is_imported_in_workflow)
    run_id = newest_run_id(local_server_url, run_irimi)

    replayed = run_irimi(local_server_url, "replay", run_id, *replay_options, cwd=tmp_path)
    replay_id = newest_run_id(local_server_url, run_irimi)

    assert (replayed.returncode, replayed.stderr) == (0, "")
    assert (tmp_path / "handled").read_text() == "T-1"
    assert read_root(local_server_url, run_irimi, replay_id)["replay"] == {
        "source_run": run_id,
        "allowed_unpatched": ["psycopg"],
    }


def test_allowing_one_client_does_not_allow_another(
    local_server_url: str, run_irimi: Any, tmp_path: Path
) -> None:
    record_app(local_server_url, tmp_path, ("psycopg", "redis"))
    run_id = newest_run_id(local_server_url, run_irimi)

    replayed = run_irimi(local_server_url, "replay", run_id, ALLOW, "psycopg", cwd=tmp_path)

    assert replayed.returncode == 1
    assert replayed.stderr.splitlines() == [refusal_naming("redis")]
    assert not (tmp_path / "handled").exists()


@pytest.mark.parametrize(
    ("drivers", "is_imported_in_workflow", "refusal"),
    [
        (("httpx",), False, [refusal_of_unpatchable("httpx")]),
        (("httpx",), True, [refusal_of_unpatchable("httpx")]),
        (
            ("psycopg", "httpx"),
            False,
            [refusal_naming("psycopg"), refusal_of_unpatchable("httpx")],
        ),
    ],
    ids=["loaded with the app", "loaded by the workflow", "with a database driver"],
)
def test_a_library_irimi_cannot_patch_stops_the_replay_when_the_app_loads_it(
    local_server_url: str,
    run_irimi: Any,
    tmp_path: Path,
    drivers: tuple[str, ...],
    is_imported_in_workflow: bool,
    refusal: list[str],
) -> None:
    record_app(local_server_url, tmp_path, drivers, is_imported_in_workflow=is_imported_in_workflow)
    run_id = newest_run_id(local_server_url, run_irimi)

    replayed = run_irimi(local_server_url, "replay", run_id, cwd=tmp_path)

    assert replayed.returncode == 1
    assert replayed.stderr.splitlines() == [
        "irimi could not patch httpx, so calls made through it are not recorded",
        *refusal,
    ]
    assert not (tmp_path / "handled").exists()


def test_a_library_irimi_cannot_patch_does_not_stop_an_app_that_never_loads_it(
    local_server_url: str, run_irimi: Any, tmp_path: Path
) -> None:
    (tmp_path / "httpx.py").write_text("")
    record_app(local_server_url, tmp_path, ())
    run_id = newest_run_id(local_server_url, run_irimi)

    replayed = run_irimi(local_server_url, "replay", run_id, cwd=tmp_path)

    assert replayed.returncode == 0
    assert (tmp_path / "handled").read_text() == "T-1"
