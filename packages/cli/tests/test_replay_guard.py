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
{imports}

irimi.init({init_arguments})

@irimi.workflow
def handle_ticket(ticket):
    Path("handled").write_text(ticket["id"])
    return "handled"
"""
FAKE_DRIVER = "def connect():\n    return None\n"
AIOHTTP_OLDER_THAN_IRIMI_PATCHES = """
class ClientSession:
    async def _request(self, method, url):
        return None

class ClientResponse:
    def close(self):
        return None

    def release(self):
        return None
"""
ALLOW = "--dangerously-allow-unpatched"


def refusal_naming(names: str) -> str:
    return (
        f"this replay would not see writes made through {names}; "
        "label them with @irimi.function(write=True), "
        "then allow the client with dangerously_allow_unpatched"
    )


def record_app(
    store_url: str, directory: Path, imports: tuple[str, ...], init_arguments: str = ""
) -> None:
    for module in imports:
        (directory / f"{module}.py").write_text(FAKE_DRIVER)
    app = APP.format(
        imports="\n".join(f"import {module}" for module in imports), init_arguments=init_arguments
    )
    (directory / "ticket_app.py").write_text(app)
    subprocess.run(
        [sys.executable, "-B", "-c", "import ticket_app; ticket_app.handle_ticket({'id': 'T-1'})"],
        cwd=directory,
        env={**os.environ, "IRIMI_STORE_URL": store_url},
        timeout=60,
        check=True,
    )
    (directory / "handled").unlink()


def newest_run_id(store_url: str, run_irimi: Any) -> str:
    run_id: str = json.loads(run_irimi(store_url, "runs", "--json").stdout)["runs"][0]["id"]
    return run_id


def read_root(store_url: str, run_irimi: Any, run_id: str) -> dict[str, Any]:
    run = json.loads(run_irimi(store_url, "runs", run_id, "--json").stdout)["run"]
    path = f"/api/v1/runs/{run_id}/calls/{run['root']['span_id']}"
    with urllib.request.urlopen(store_url + path) as answer:
        root: dict[str, Any] = json.loads(answer.read())["call"]
    return root


def test_a_replay_stops_when_a_database_driver_is_loaded(
    local_store_url: str, run_irimi: Any, tmp_path: Path
) -> None:
    record_app(local_store_url, tmp_path, ("psycopg",))
    run_id = newest_run_id(local_store_url, run_irimi)

    replayed = run_irimi(local_store_url, "replay", run_id, cwd=tmp_path)

    assert replayed.returncode == 1
    assert replayed.stderr.splitlines() == [refusal_naming("psycopg")]
    assert not (tmp_path / "handled").exists()
    assert newest_run_id(local_store_url, run_irimi) == run_id


@pytest.mark.parametrize(
    ("init_arguments", "replay_options"),
    [
        ("", (ALLOW, "psycopg")),
        ("dangerously_allow_unpatched=['psycopg']", ()),
    ],
    ids=["by the command", "by init"],
)
def test_a_client_can_be_allowed_by_name(
    local_store_url: str,
    run_irimi: Any,
    tmp_path: Path,
    init_arguments: str,
    replay_options: tuple[str, ...],
) -> None:
    record_app(local_store_url, tmp_path, ("psycopg",), init_arguments)
    run_id = newest_run_id(local_store_url, run_irimi)

    replayed = run_irimi(local_store_url, "replay", run_id, *replay_options, cwd=tmp_path)
    replay_id = newest_run_id(local_store_url, run_irimi)

    assert (replayed.returncode, replayed.stderr) == (0, "")
    assert (tmp_path / "handled").read_text() == "T-1"
    assert read_root(local_store_url, run_irimi, replay_id)["replay"] == {
        "source_run": run_id,
        "allowed_unpatched": ["psycopg"],
    }


def test_allowing_one_client_does_not_allow_another(
    local_store_url: str, run_irimi: Any, tmp_path: Path
) -> None:
    record_app(local_store_url, tmp_path, ("psycopg", "redis"))
    run_id = newest_run_id(local_store_url, run_irimi)

    replayed = run_irimi(local_store_url, "replay", run_id, ALLOW, "psycopg", cwd=tmp_path)

    assert replayed.returncode == 1
    assert replayed.stderr.splitlines() == [refusal_naming("redis")]
    assert not (tmp_path / "handled").exists()


def test_a_replay_stops_when_irimi_could_not_patch_a_loaded_library(
    local_store_url: str, run_irimi: Any, tmp_path: Path
) -> None:
    record_app(local_store_url, tmp_path, ())
    run_id = newest_run_id(local_store_url, run_irimi)
    (tmp_path / "aiohttp.py").write_text(AIOHTTP_OLDER_THAN_IRIMI_PATCHES)
    (tmp_path / "ticket_app.py").write_text(APP.format(imports="import aiohttp", init_arguments=""))

    replayed = run_irimi(local_store_url, "replay", run_id, cwd=tmp_path)

    assert replayed.returncode == 1
    assert replayed.stderr.splitlines() == [
        "irimi could not patch aiohttp, so calls made through it are not recorded",
        refusal_naming("aiohttp"),
    ]
    assert not (tmp_path / "handled").exists()
