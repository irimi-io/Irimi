from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from irimi._errors import describe_error
from irimi._recording import Payload
from irimi._replay_decisions import Decision
from irimi._replay_fields import describe_decision
from irimi._serialisation import serialise, serialise_arguments
from irimi._wire import Flag, JsonValue, field_names, write_flags


@dataclass(frozen=True)
class CallLabel:
    kind: Literal["workflow", "function"]
    name: str
    import_path: str
    key: str | None = None
    is_write: bool = False
    is_read: bool = False
    fake: object = ...


@dataclass(frozen=True)
class RunSettings:
    environment: str | None
    version: str | None
    commit: str | None
    replay_source_run: str | None = None


def describe_start(
    label: CallLabel,
    arguments: Sequence[object],
    keyword_arguments: Mapping[str, object],
    settings: RunSettings,
    is_root: bool,
    allowed_unpatched: Collection[str],
) -> Payload:
    call_input = serialise_arguments(arguments, keyword_arguments)
    fields: dict[str, JsonValue] = {field_names.INPUT: call_input.value}
    if label.is_write:
        fields[field_names.WRITE] = True
    if label.is_read:
        fields[field_names.READ] = True
    if is_root:
        fields.update(_describe_root(label, settings, call_input.is_complete, allowed_unpatched))
    return Payload(fields, call_input.approximate_size)


def describe_output(output: object, decision: Decision | None) -> Payload:
    serialised = serialise(output)
    fields: dict[str, JsonValue] = {field_names.STATUS: "ok", field_names.OUTPUT: serialised.value}
    flags: tuple[Flag, ...] = () if serialised.is_complete else (field_names.UNSERIALISABLE_OUTPUT,)
    return Payload(_add_answer(fields, flags, decision), serialised.approximate_size)


def describe_raised(error: BaseException, decision: Decision | None) -> Payload:
    described = describe_error(error)
    return Payload(_add_answer(dict(described.fields), (), decision), described.approximate_size)


def _add_answer(
    fields: dict[str, JsonValue], flags: tuple[Flag, ...], decision: Decision | None
) -> dict[str, JsonValue]:
    if decision is not None:
        fields = {**fields, **describe_decision(decision)}
        flags = (*flags, *decision.flags)
    if flags:
        fields[field_names.FLAGS] = write_flags(*flags)
    return fields


def _describe_root(
    label: CallLabel,
    settings: RunSettings,
    is_input_complete: bool,
    allowed_unpatched: Collection[str],
) -> dict[str, JsonValue]:
    if label.kind == "function":
        return {field_names.FLAGS: write_flags(field_names.UNATTACHED)}
    deployment: dict[str, JsonValue] = {
        name: value
        for name, value in (
            ("version", settings.version or settings.commit),
            ("commit", settings.commit),
        )
        if value is not None
    }
    fields: dict[str, JsonValue] = {
        field_names.MODE: "normal" if settings.replay_source_run is None else "shadow",
        field_names.STARTED_BY: {
            "kind": "decorated_function",
            field_names.IMPORT_PATH: label.import_path,
        },
        field_names.DEPLOYMENT: deployment,
    }
    if label.key is not None:
        fields[field_names.KEY] = label.key
    if settings.replay_source_run is not None:
        fields[field_names.REPLAY] = _describe_replay(settings.replay_source_run, allowed_unpatched)
    if settings.environment is not None:
        fields[field_names.ENVIRONMENT] = settings.environment
    if not is_input_complete:
        fields[field_names.FLAGS] = write_flags(field_names.NOT_REPLAYABLE)
    return fields


def _describe_replay(source_run: str, allowed_unpatched: Collection[str]) -> dict[str, JsonValue]:
    replay: dict[str, JsonValue] = {field_names.SOURCE_RUN: source_run}
    if allowed_unpatched:
        names: list[JsonValue] = [*sorted(allowed_unpatched)]
        replay[field_names.ALLOWED_UNPATCHED] = names
    return replay
