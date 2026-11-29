from __future__ import annotations

import asyncio
import importlib
import inspect
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from irimi._rebuilding import RebuildError, rebuild
from irimi._replay_proxy import LiveCalls, catch_escaping_calls
from irimi._replay_refusals import ReplayRefusal
from irimi._sdk import REPLAY_RESULT_VARIABLE, SDK, SERVER_URL_VARIABLE, flush
from irimi._unpatched_clients import (
    forget_libraries_only_irimi_loaded,
    refuse_unallowed_clients,
)
from irimi._wire import JsonValue, StartEvent, field_names

SCRIPT_MODULE = "__main__"
IRIMI_FAILED = (
    "the replay ran, but irimi hit a failure, so a call may have been faked "
    "or part of the recording lost; irimi's warnings above say what"
)


@dataclass(frozen=True)
class WorkflowCall:
    import_path: str
    workflow: Callable[..., object]
    arguments: list[object]
    keyword_arguments: dict[str, object]


def main(environment_variables: Mapping[str, str], working_directory: Path) -> int:
    try:
        live_calls = LiveCalls()
        modules_loaded_before_patching = frozenset(sys.modules)
        recorded_run, replay = SDK.start_replay(
            environment_variables, working_directory, live_calls
        )
        forget_libraries_only_irimi_loaded(replay, modules_loaded_before_patching)
        catch_escaping_calls(live_calls, replay, environment_variables[SERVER_URL_VARIABLE])
        workflow_call = _prepare_workflow_call(recorded_run.root)
        refuse_unallowed_clients(replay, environment_variables, list(sys.modules))
    except ReplayRefusal as refusal:
        return _fail(str(refusal))
    runs_started_before_the_call = len(replay.started_runs)
    try:
        _call_workflow(workflow_call)
    except ReplayRefusal as refusal:
        if not flush():
            print(IRIMI_FAILED, file=sys.stderr)
        return _fail(str(refusal))
    except BaseException:
        if not flush():
            return _fail(IRIMI_FAILED)
        raise
    if not flush():
        return _fail(IRIMI_FAILED)
    runs_started_by_the_call = replay.started_runs[runs_started_before_the_call:]
    if not runs_started_by_the_call:
        return _fail(
            f"{workflow_call.import_path} is no longer an irimi workflow, "
            "so the replay recorded no run"
        )
    new_run = runs_started_by_the_call[0]
    result_path = environment_variables.get(REPLAY_RESULT_VARIABLE)
    if result_path:
        try:
            Path(result_path).write_text(new_run)
        except OSError as error:
            return _fail(f"the replay ran as {new_run}, but its id could not be written: {error}")
    print(f"replayed {recorded_run.trace_id} as {new_run}")
    print(f"irimi runs {new_run} shows it")
    return 0


def _prepare_workflow_call(root: StartEvent) -> WorkflowCall:
    import_path = _read_import_path(root.fields.get(field_names.STARTED_BY))
    workflow = _find_workflow(import_path)
    if not SDK.is_registered_workflow(import_path):
        raise ReplayRefusal(
            f"{import_path} is no longer an irimi workflow; "
            "mark it with @irimi.workflow to replay it"
        )
    arguments, keyword_arguments = _rebuild_input(root.fields.get(field_names.INPUT))
    return WorkflowCall(import_path, workflow, arguments, keyword_arguments)


def _read_import_path(started_by: JsonValue) -> str:
    import_path = started_by.get(field_names.IMPORT_PATH) if isinstance(started_by, dict) else None
    if not isinstance(import_path, str):
        raise ReplayRefusal("the recording does not say which function started the run")
    return import_path


def _find_workflow(import_path: str) -> Callable[..., object]:
    module_name, _, qualified_name = import_path.partition(":")
    if module_name == SCRIPT_MODULE:
        raise ReplayRefusal(
            "the workflow was recorded in a script run directly; "
            "move it into a module that can be imported"
        )
    try:
        found: object = importlib.import_module(module_name)
    except Exception as error:
        raise ReplayRefusal(
            f"the workflow's module {module_name} could not be imported: {error}"
        ) from error
    for name in qualified_name.split("."):
        try:
            found = getattr(found, name)
        except AttributeError:
            raise ReplayRefusal(f"the workflow {import_path} was not found") from None
    if not callable(found):
        raise ReplayRefusal(f"{import_path} is not a function, so it cannot be called")
    return found


def _rebuild_input(recorded_input: JsonValue) -> tuple[list[object], dict[str, object]]:
    try:
        rebuilt = rebuild(recorded_input)
    except RebuildError as error:
        raise ReplayRefusal(f"the run's input cannot be rebuilt: {error}") from error
    arguments = rebuilt.get(field_names.ARGS) if isinstance(rebuilt, dict) else None
    keyword_arguments = rebuilt.get(field_names.KWARGS) if isinstance(rebuilt, dict) else None
    if not isinstance(arguments, list) or not isinstance(keyword_arguments, dict):
        raise ReplayRefusal("the recording does not hold the run's input")
    return arguments, keyword_arguments


def _call_workflow(workflow_call: WorkflowCall) -> None:
    workflow = workflow_call.workflow
    arguments = workflow_call.arguments
    keyword_arguments = workflow_call.keyword_arguments
    try:
        if inspect.iscoroutinefunction(workflow):
            asyncio.run(workflow(*arguments, **keyword_arguments))
        else:
            workflow(*arguments, **keyword_arguments)
    except ReplayRefusal:
        raise
    except Exception as error:
        print(f"the workflow raised {type(error).__name__}: {error}", file=sys.stderr)


def _fail(sentence: str) -> int:
    print(sentence, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(os.environ, Path.cwd()))
