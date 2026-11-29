from __future__ import annotations

import functools
import inspect
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar, cast, overload

from irimi._function_answers import (
    FunctionAnswer,
    ServedValue,
    answer_function_call,
    answer_undescribed_call,
    answer_without_the_recording,
)
from irimi._labeled_calls import CallLabel, describe_output, describe_raised, describe_start
from irimi._recording import ActiveCall, Payload
from irimi._replay_decisions import Decision
from irimi._sdk import SDK, Recording, Replay
from irimi._wire import JsonValue

DecoratedFunction = TypeVar("DecoratedFunction", bound=Callable[..., Any])
Outcome = TypeVar("Outcome")


@overload
def workflow(fn: DecoratedFunction, /) -> DecoratedFunction: ...
@overload
def workflow(
    *, name: str | None = None, id: str | None = None
) -> Callable[[DecoratedFunction], DecoratedFunction]: ...
def workflow(fn: Any = None, *, name: str | None = None, id: str | None = None) -> Any:
    """Mark a function as a workflow: each call is recorded as one run.

    The function keeps its signature and behaviour, sync or async. Its arguments, its return
    value or exception, and every labeled function called inside it are recorded. A workflow
    called inside another workflow is a step of the outer run. Without `irimi.init` it does
    nothing.

    `name` is what the workflow is shown as and defaults to the function's name. `id` identifies
    the workflow across renames; without one the name identifies it. Two workflows must not
    share an id, or a name when neither sets an id.
    """

    def decorate(function: DecoratedFunction) -> DecoratedFunction:
        label = CallLabel(
            kind="workflow",
            name=name or function.__name__,
            import_path=_import_path(function),
            key=id,
        )
        SDK.register_workflow(label.name if label.key is None else label.key, label.import_path)
        return _record_calls(function, label)

    return decorate if fn is None else decorate(fn)


@overload
def function(fn: DecoratedFunction, /) -> DecoratedFunction: ...
@overload
def function(
    *, name: str | None = None, write: bool = False, read: bool = False, fake: Any = ...
) -> Callable[[DecoratedFunction], DecoratedFunction]: ...
def function(
    fn: Any = None,
    *,
    name: str | None = None,
    write: bool = False,
    read: bool = False,
    fake: Any = ...,
) -> Any:
    """Record each call to a function as a step of the run it is called in.

    The function keeps its signature and behaviour, sync or async. `name` identifies the step
    and defaults to the function's name.

    `write=True` marks a side effect irimi cannot see, such as a database write: in a replay
    the function is not executed. `fake` is the value it returns in a replay when the recording
    has no such call, and is `None` when not given. In a process the replay's workflow starts,
    such as a `multiprocessing` worker, the function is not executed either and always returns
    `fake`. `read=True` marks a read whose recorded value is served in a replay. `write` with
    `read`, or `fake` without `write`, raises `TypeError`.
    """
    if write and read:
        raise TypeError("irimi.function: write=True and read=True cannot be combined")
    if fake is not ... and not write:
        raise TypeError("irimi.function: fake= needs write=True")

    def decorate(function: DecoratedFunction) -> DecoratedFunction:
        label = CallLabel(
            kind="function",
            name=name or function.__name__,
            import_path=_import_path(function),
            is_write=write,
            is_read=read,
            fake=fake,
        )
        return _record_calls(function, label)

    return decorate if fn is None else decorate(fn)


def _record_calls(function: DecoratedFunction, label: CallLabel) -> DecoratedFunction:
    if inspect.iscoroutinefunction(function):

        @functools.wraps(function)
        async def record_async_call(*arguments: Any, **keyword_arguments: Any) -> Any:
            opened = _begin_call(label, arguments, keyword_arguments)
            if opened.served is not None:
                return _end_served_call(opened, opened.served)
            try:
                output = await function(*arguments, **keyword_arguments)
            except BaseException as error:
                _end_call(opened, describe_raised, error)
                raise
            _end_call(opened, describe_output, output)
            return output

        return cast("DecoratedFunction", record_async_call)

    @functools.wraps(function)
    def record_call(*arguments: Any, **keyword_arguments: Any) -> Any:
        opened = _begin_call(label, arguments, keyword_arguments)
        if opened.served is not None:
            return _end_served_call(opened, opened.served)
        try:
            output = function(*arguments, **keyword_arguments)
        except BaseException as error:
            _end_call(opened, describe_raised, error)
            raise
        _end_call(opened, describe_output, output)
        return output

    return cast("DecoratedFunction", record_call)


@dataclass(frozen=True)
class StartedCall:
    call: ActiveCall
    fields: Mapping[str, JsonValue]
    is_root: bool


@dataclass(frozen=True)
class OpenLabeledCall:
    call: ActiveCall | None
    decision: Decision | None = None
    served: ServedValue | None = None


def _begin_call(
    label: CallLabel, arguments: Sequence[object], keyword_arguments: Mapping[str, object]
) -> OpenLabeledCall:
    recording = SDK.recording
    if recording is None:
        return _begin_unrecorded_call(label)
    started = _record_start(recording, label, arguments, keyword_arguments)
    if recording.replay is None:
        return OpenLabeledCall(started.call if started is not None else None)
    return _begin_replayed_call(recording.replay, label, started)


def _begin_unrecorded_call(label: CallLabel) -> OpenLabeledCall:
    if not SDK.is_replay_worker():
        return OpenLabeledCall(None)
    SDK.warn_once_of_replay_worker()
    return OpenLabeledCall(None, served=answer_without_the_recording(label))


def _record_start(
    recording: Recording,
    label: CallLabel,
    arguments: Sequence[object],
    keyword_arguments: Mapping[str, object],
) -> StartedCall | None:
    try:
        is_root = recording.recorder.find_current_call() is None
        allowed_unpatched = (
            recording.replay.allowed_unpatched if recording.replay is not None else ()
        )
        payload = describe_start(
            label, arguments, keyword_arguments, recording.settings, is_root, allowed_unpatched
        )
        call = recording.recorder.begin_call(label.kind, label.name, payload)
        return StartedCall(call, payload.fields, is_root)
    except Exception:
        SDK.report_failure("record the start of a call")
        return None


def _begin_replayed_call(
    replay: Replay, label: CallLabel, started: StartedCall | None
) -> OpenLabeledCall:
    if started is None:
        return _open_answered(
            None, answer_undescribed_call(replay.decider, label, SDK.report_failure)
        )
    if started.is_root and label.kind == "workflow":
        replay.started_runs.append(started.call.run.trace_id)
        replay.running_workflow = started.call
        return OpenLabeledCall(started.call)
    try:
        answer = answer_function_call(replay.decider, label, started.fields)
    except Exception:
        SDK.report_failure("decide a call in a replay")
        answer = answer_undescribed_call(replay.decider, label, SDK.report_failure)
    return _open_answered(started.call, answer)


def _open_answered(call: ActiveCall | None, answer: FunctionAnswer) -> OpenLabeledCall:
    return OpenLabeledCall(call, answer.decision, answer.served)


def _end_served_call(opened: OpenLabeledCall, served: ServedValue) -> object:
    _end_call(opened, describe_output, served.value)
    return served.value


def _end_call(
    opened: OpenLabeledCall,
    describe_end: Callable[[Outcome, Decision | None], Payload],
    outcome: Outcome,
) -> None:
    recording = SDK.recording
    if opened.call is None or recording is None:
        return
    if recording.replay is not None and recording.replay.running_workflow is opened.call:
        recording.replay.running_workflow = None
    try:
        recording.recorder.end_call(opened.call, describe_end(outcome, opened.decision))
    except Exception:
        SDK.report_failure("record the end of a call")


def _import_path(function: Callable[..., Any]) -> str:
    return f"{function.__module__}:{function.__qualname__}"
