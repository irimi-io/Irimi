import importlib.util
import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from string import Template
from types import ModuleType
from typing import Any

import pytest

TakeEvents = Callable[[], list[dict[str, Any]]]
Step = tuple[str, str]

APP_SOURCE = Template("""
import asyncio
import inspect
import threading
from dataclasses import dataclass

import irimi

executions = []
is_failing = False


@dataclass
class Row:
    row_id: int
    title: str


@irimi.function(write=True, fake={"row_id": 0})
$define save(session, title):
    executions.append("save")
    if is_failing:
        raise RuntimeError("the database is down")
    return Row(1, title)


@irimi.function(write=True)
$define archive(title):
    executions.append("archive")
    return f"archived {title}"


@irimi.function(write=True, fake=None)
$define erase(title):
    executions.append("erase")
    return f"erased {title}"


@irimi.function(read=True)
$define load(title):
    executions.append("load")
    if is_failing:
        raise RuntimeError("the database is down")
    return Row(2, title)


@irimi.function
$define handle(title):
    executions.append("handle")
    saved = ${wait}save(None, title)
    return f"handled row {saved.row_id}"


STEPS = {
    "save": lambda title: save(None, title),
    "save_in_session": lambda title: save(object(), title),
    "save_in_locked_session": lambda title: save(threading.Lock(), title),
    "archive": archive,
    "erase": erase,
    "load": load,
    "handle": handle,
}


@irimi.workflow(name="run_${style}_steps")
$define run_steps(steps):
    return [${wait}STEPS[name](title) for name, title in steps]


def run(steps):
    outcome = run_steps(steps)
    return asyncio.run(outcome) if inspect.iscoroutine(outcome) else outcome
""")

FUNCTION_STYLES = {
    "sync": {"style": "sync", "define": "def", "wait": ""},
    "async": {"style": "async", "define": "async def", "wait": "await "},
}

REPLAY_SCRIPT = Template("""
import json
import os
from pathlib import Path

import irimi
from irimi._sdk import SDK

SDK.start_replay(os.environ, Path.cwd())

import $module as app

print(repr(app.run(json.loads(os.environ["REPLAY_STEPS"]))))
print(json.dumps(app.executions))
print(json.dumps(SDK.recording.replay.started_runs))
irimi.flush()
""")


@dataclass(frozen=True)
class App:
    name: str
    directory: Path
    module: ModuleType


@dataclass(frozen=True)
class Replayed:
    returned: str
    executions: list[str]
    started_runs: list[str]
    trace_id: str
    ends: dict[str, dict[str, Any]]


@pytest.fixture(scope="module", params=list(FUNCTION_STYLES))
def app(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> App:
    name = f"replayed_app_{request.param}"
    directory = tmp_path_factory.mktemp(name)
    path = directory / f"{name}.py"
    path.write_text(APP_SOURCE.substitute(FUNCTION_STYLES[request.param]))
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return App(name, directory, module)


def record(app: App, recorded_events: TakeEvents, steps: list[Step]) -> list[dict[str, Any]]:
    app.module.run(steps)
    return recorded_events()


def replay(server: Any, app: App, events: list[dict[str, Any]], steps: list[Step]) -> Replayed:
    server.set_run_events(events[0]["trace_id"], events)
    inherited = {name: value for name, value in os.environ.items() if not name.startswith("IRIMI_")}
    completed = subprocess.run(
        [sys.executable, "-c", REPLAY_SCRIPT.substitute(module=app.name)],
        env={
            **inherited,
            "IRIMI_SERVER_URL": server.url,
            "IRIMI_REPLAY_RUN_ID": events[0]["trace_id"],
            "REPLAY_STEPS": json.dumps(steps),
            "PYTHONPATH": str(app.directory),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.stderr == ""
    assert completed.returncode == 0
    returned, executions, started_runs = completed.stdout.splitlines()
    replayed_events = server.take_events()
    return Replayed(
        returned=returned,
        executions=json.loads(executions),
        started_runs=json.loads(started_runs),
        trace_id=replayed_events[0]["trace_id"],
        ends=name_ends(replayed_events),
    )


def name_ends(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    names = {event["span_id"]: event["name"] for event in events if event["type"] == "start"}
    return {names[event["span_id"]]: event for event in events if event["type"] == "end"}


def record_and_replay(
    server: Any,
    recorded_events: TakeEvents,
    app: App,
    recorded_steps: list[Step],
    replayed_steps: list[Step],
) -> Replayed:
    return replay(server, app, record(app, recorded_events, recorded_steps), replayed_steps)


def test_a_write_with_the_same_arguments_returns_the_recorded_value_and_does_not_run(
    fake_server: Any, recorded_events: TakeEvents, app: App
) -> None:
    replayed = record_and_replay(
        fake_server, recorded_events, app, [("save", "a")], [("save", "a")]
    )
    save = replayed.ends["save"]

    assert (replayed.returned, replayed.executions) == ("[Row(row_id=1, title='a')]", [])
    assert (save["answered"], save["matched"]["rule"]) == ("recorded", "same request")
    assert "changed" not in save
    assert replayed.started_runs == [replayed.trace_id]


def test_a_write_with_other_arguments_returns_the_recorded_value_marked_changed(
    fake_server: Any, recorded_events: TakeEvents, app: App
) -> None:
    replayed = record_and_replay(
        fake_server, recorded_events, app, [("save", "a")], [("save", "b")]
    )
    save = replayed.ends["save"]

    assert (replayed.returned, replayed.executions) == ("[Row(row_id=1, title='a')]", [])
    assert (save["answered"], save["matched"]["rule"], save["changed"]) == (
        "recorded",
        "same name, same position",
        True,
    )


def test_a_write_the_recording_never_made_returns_its_fake(
    fake_server: Any, recorded_events: TakeEvents, app: App
) -> None:
    replayed = record_and_replay(fake_server, recorded_events, app, [], [("save", "a")])
    save = replayed.ends["save"]

    assert (replayed.returned, replayed.executions) == ("[{'row_id': 0}]", [])
    assert (save["answered"], save["flags"]) == ("faked", ["new_write"])
    assert save["output"] == {"row_id": 0}


@pytest.mark.parametrize("function", ["archive", "erase"], ids=["no fake", "fake=None"])
def test_a_new_write_without_a_fake_returns_none(
    fake_server: Any, recorded_events: TakeEvents, app: App, function: str
) -> None:
    replayed = record_and_replay(fake_server, recorded_events, app, [], [(function, "a")])
    write = replayed.ends[function]

    assert (replayed.returned, replayed.executions) == ("[None]", [])
    assert (write["answered"], write["flags"]) == ("faked", ["new_write"])
    assert write["output"] is None


def test_a_read_with_no_match_runs_live(
    fake_server: Any, recorded_events: TakeEvents, app: App
) -> None:
    replayed = record_and_replay(
        fake_server, recorded_events, app, [("load", "a")], [("load", "b")]
    )
    load = replayed.ends["load"]

    assert (replayed.returned, replayed.executions) == ("[Row(row_id=2, title='b')]", ["load"])
    assert (load["answered"], load["flags"]) == ("live", ["unmatched_read"])


def test_a_recorded_dataclass_is_returned_as_a_dataclass(
    fake_server: Any, recorded_events: TakeEvents, app: App
) -> None:
    replayed = record_and_replay(
        fake_server, recorded_events, app, [("load", "a")], [("load", "a")]
    )
    load = replayed.ends["load"]

    assert (replayed.returned, replayed.executions) == ("[Row(row_id=2, title='a')]", [])
    assert load["answered"] == "recorded"
    assert load["output"]["type"] == f"{app.name}.Row"


def test_a_write_inside_a_plain_function_is_skipped_while_the_plain_function_runs(
    fake_server: Any, recorded_events: TakeEvents, app: App
) -> None:
    replayed = record_and_replay(
        fake_server, recorded_events, app, [("handle", "a")], [("handle", "a")]
    )
    handle, save = replayed.ends["handle"], replayed.ends["save"]

    assert (replayed.returned, replayed.executions) == ("['handled row 1']", ["handle"])
    assert (handle["answered"], handle["matched"]["rule"]) == ("live", "same kind and name")
    assert save["answered"] == "recorded"


def test_a_session_argument_is_ignored_when_matching(
    fake_server: Any, recorded_events: TakeEvents, app: App
) -> None:
    replayed = record_and_replay(
        fake_server,
        recorded_events,
        app,
        [("save_in_session", "a")],
        [("save_in_locked_session", "a")],
    )
    save = replayed.ends["save"]

    assert (replayed.returned, replayed.executions) == ("[Row(row_id=1, title='a')]", [])
    assert (save["answered"], save["matched"]["rule"]) == ("recorded", "same request")
    assert "changed" not in save


@pytest.mark.parametrize(
    ("step", "returned", "executions", "answered"),
    [
        (("save", "a"), "[{'row_id': 0}]", [], "faked"),
        (("load", "a"), "[Row(row_id=2, title='a')]", ["load"], "live"),
    ],
    ids=["write", "read"],
)
def test_a_recorded_value_that_cannot_be_rebuilt_fakes_a_write_and_runs_a_read(
    fake_server: Any,
    recorded_events: TakeEvents,
    app: App,
    step: Step,
    returned: str,
    executions: list[str],
    answered: str,
) -> None:
    events = record(app, recorded_events, [step])
    renamed = json.dumps(events).replace(f"{app.name}.Row", f"{app.name}.RemovedRow")

    replayed = replay(fake_server, app, json.loads(renamed), [step])
    end = replayed.ends[step[0]]

    assert (replayed.returned, replayed.executions) == (returned, executions)
    assert (end["answered"], end["flags"]) == (answered, ["recorded_value_unservable"])


@pytest.mark.parametrize(
    ("step", "returned", "executions", "answered"),
    [
        (("save", "a"), "[{'row_id': 0}]", [], "faked"),
        (("load", "a"), "[Row(row_id=2, title='a')]", ["load"], "live"),
    ],
    ids=["write", "read"],
)
def test_a_recorded_call_that_raised_fakes_a_write_and_runs_a_read(
    fake_server: Any,
    recorded_events: TakeEvents,
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    step: Step,
    returned: str,
    executions: list[str],
    answered: str,
) -> None:
    monkeypatch.setattr(app.module, "is_failing", True)
    with pytest.raises(RuntimeError, match="the database is down"):
        app.module.run([step])

    replayed = replay(fake_server, app, recorded_events(), [step])
    end = replayed.ends[step[0]]

    assert (replayed.returned, replayed.executions) == (returned, executions)
    assert (end["status"], end["answered"]) == ("ok", answered)
    assert (end["matched"]["rule"], end["flags"]) == ("same request", ["recorded_value_unservable"])
