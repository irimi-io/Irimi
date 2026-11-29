from collections.abc import Mapping
from dataclasses import dataclass
from typing import get_args

from irimi._wire import JsonValue

from irimi_server.json_diff import Change, ChangeKind, JsonPath
from irimi_server.reader_documents import (
    CONDITIONS,
    KIND,
    NAME,
    PARENT_SPAN_ID,
    READER_API_VERSION,
    SPAN_ID,
    ReaderDocumentError,
    read_list,
    read_string,
)

DIFFS_PATH = f"/api/{READER_API_VERSION}/diffs"
BASE = "base"
CANDIDATE = "candidate"
MARKS = ("same", "changed", "new", "missing")

DIFF = "diff"
PAIRING_VERSION_KEY = "pairing_version"
VERDICT = "verdict"
PAIRINGS = "pairings"
RUN_ID = "run_id"
IS_SAME_INPUT = "is_same_input"
IS_SAME_OUTPUT = "is_same_output"
IS_SAME_WRITES = "is_same_writes"
COUNTS = "counts"
MARK = "mark"
RULE = "rule"
IS_WRITE = "is_write"
CHANGES = "changes"
BASE_PATH = "base_path"
CANDIDATE_PATH = "candidate_path"
CHANGE_KINDS: tuple[ChangeKind, ...] = get_args(ChangeKind)


@dataclass(frozen=True)
class RunReference:
    run_id: str
    name: str | None
    conditions: tuple[str, ...]


@dataclass(frozen=True)
class CallReference:
    span_id: str
    parent_span_id: str | None
    kind: str | None
    name: str | None


@dataclass(frozen=True)
class Pairing:
    mark: str
    rule: str | None
    is_write: bool
    base: CallReference | None
    candidate: CallReference | None
    changes: tuple[Change, ...]


@dataclass(frozen=True)
class Verdict:
    is_same_input: bool | None
    is_same_output: bool | None
    is_same_writes: bool
    counts: Mapping[str, int]


@dataclass(frozen=True)
class Diff:
    pairing_version: int
    base: RunReference
    candidate: RunReference
    verdict: Verdict
    pairings: tuple[Pairing, ...]


def write_diff(diff: Diff) -> dict[str, JsonValue]:
    pairings: list[JsonValue] = [_write_pairing(pairing) for pairing in diff.pairings]
    return {
        DIFF: {
            PAIRING_VERSION_KEY: diff.pairing_version,
            BASE: _write_run_reference(diff.base),
            CANDIDATE: _write_run_reference(diff.candidate),
            VERDICT: _write_verdict(diff.verdict),
            PAIRINGS: pairings,
        }
    }


def parse_diff(document: JsonValue) -> Diff:
    diff = _read_object(document.get(DIFF) if isinstance(document, dict) else None, DIFF)
    pairings = read_list(diff, PAIRINGS, DIFF)
    return Diff(
        pairing_version=_read_integer(diff, PAIRING_VERSION_KEY, DIFF),
        base=_parse_run_reference(diff.get(BASE), f"{DIFF}.{BASE}"),
        candidate=_parse_run_reference(diff.get(CANDIDATE), f"{DIFF}.{CANDIDATE}"),
        verdict=_parse_verdict(diff.get(VERDICT), f"{DIFF}.{VERDICT}"),
        pairings=tuple(
            _parse_pairing(pairing, f"{DIFF}.{PAIRINGS}[{place}]")
            for place, pairing in enumerate(pairings)
        ),
    )


def _write_run_reference(run: RunReference) -> dict[str, JsonValue]:
    return {RUN_ID: run.run_id, NAME: run.name, CONDITIONS: list(run.conditions)}


def _write_verdict(verdict: Verdict) -> dict[str, JsonValue]:
    return {
        IS_SAME_INPUT: verdict.is_same_input,
        IS_SAME_OUTPUT: verdict.is_same_output,
        IS_SAME_WRITES: verdict.is_same_writes,
        COUNTS: dict(verdict.counts),
    }


def _write_pairing(pairing: Pairing) -> dict[str, JsonValue]:
    changes: list[JsonValue] = [_write_change(change) for change in pairing.changes]
    return {
        MARK: pairing.mark,
        RULE: pairing.rule,
        IS_WRITE: pairing.is_write,
        BASE: _write_call_reference(pairing.base),
        CANDIDATE: _write_call_reference(pairing.candidate),
        CHANGES: changes,
    }


def _write_call_reference(call: CallReference | None) -> JsonValue:
    if call is None:
        return None
    return {
        SPAN_ID: call.span_id,
        PARENT_SPAN_ID: call.parent_span_id,
        KIND: call.kind,
        NAME: call.name,
    }


def _write_change(change: Change) -> dict[str, JsonValue]:
    return {
        KIND: change.kind,
        BASE_PATH: _write_path(change.base_path),
        CANDIDATE_PATH: _write_path(change.candidate_path),
        BASE: change.base,
        CANDIDATE: change.candidate,
    }


def _write_path(path: JsonPath | None) -> JsonValue:
    return None if path is None else list(path)


def _parse_run_reference(document: JsonValue, place: str) -> RunReference:
    run = _read_object(document, place)
    return RunReference(
        run_id=read_string(run, RUN_ID, place),
        name=_read_optional_string(run, NAME, place),
        conditions=tuple(
            _read_list_string(condition, f"{place}.{CONDITIONS}[{index}]")
            for index, condition in enumerate(read_list(run, CONDITIONS, place))
        ),
    )


def _parse_verdict(document: JsonValue, place: str) -> Verdict:
    verdict = _read_object(document, place)
    return Verdict(
        is_same_input=_read_optional_boolean(verdict, IS_SAME_INPUT, place),
        is_same_output=_read_optional_boolean(verdict, IS_SAME_OUTPUT, place),
        is_same_writes=_read_boolean(verdict, IS_SAME_WRITES, place),
        counts=_parse_counts(verdict.get(COUNTS), f"{place}.{COUNTS}"),
    )


def _parse_counts(document: JsonValue, place: str) -> dict[str, int]:
    counts = _read_object(document, place)
    return {mark: _read_integer(counts, mark, place) for mark in counts}


def _parse_pairing(document: JsonValue, place: str) -> Pairing:
    pairing = _read_object(document, place)
    return Pairing(
        mark=read_string(pairing, MARK, place),
        rule=_read_optional_string(pairing, RULE, place),
        is_write=_read_boolean(pairing, IS_WRITE, place),
        base=_parse_call_reference(pairing.get(BASE), f"{place}.{BASE}"),
        candidate=_parse_call_reference(pairing.get(CANDIDATE), f"{place}.{CANDIDATE}"),
        changes=tuple(
            _parse_change(change, f"{place}.{CHANGES}[{index}]")
            for index, change in enumerate(read_list(pairing, CHANGES, place))
        ),
    )


def _parse_call_reference(document: JsonValue, place: str) -> CallReference | None:
    if document is None:
        return None
    call = _read_object(document, place)
    return CallReference(
        span_id=read_string(call, SPAN_ID, place),
        parent_span_id=_read_optional_string(call, PARENT_SPAN_ID, place),
        kind=_read_optional_string(call, KIND, place),
        name=_read_optional_string(call, NAME, place),
    )


def _parse_change(document: JsonValue, place: str) -> Change:
    change = _read_object(document, place)
    return Change(
        kind=_read_change_kind(change, place),
        base_path=_parse_path(change.get(BASE_PATH), f"{place}.{BASE_PATH}"),
        candidate_path=_parse_path(change.get(CANDIDATE_PATH), f"{place}.{CANDIDATE_PATH}"),
        base=change.get(BASE),
        candidate=change.get(CANDIDATE),
    )


def _read_change_kind(change: dict[str, JsonValue], place: str) -> ChangeKind:
    kind = change.get(KIND)
    for known in CHANGE_KINDS:
        if kind == known:
            return known
    raise ReaderDocumentError(f"{place}.{KIND}: expected one of {', '.join(CHANGE_KINDS)}")


def _parse_path(document: JsonValue, place: str) -> JsonPath | None:
    if document is None:
        return None
    if not isinstance(document, list):
        raise ReaderDocumentError(f"{place}: expected a list or null")
    return tuple(_parse_path_step(step, f"{place}[{index}]") for index, step in enumerate(document))


def _parse_path_step(step: JsonValue, place: str) -> str | int:
    if isinstance(step, str) or (isinstance(step, int) and not isinstance(step, bool)):
        return step
    raise ReaderDocumentError(f"{place}: expected a string or a whole number")


def _read_object(document: JsonValue, place: str) -> dict[str, JsonValue]:
    if not isinstance(document, dict):
        raise ReaderDocumentError(f"{place}: expected an object")
    return document


def _read_list_string(value: JsonValue, place: str) -> str:
    if not isinstance(value, str):
        raise ReaderDocumentError(f"{place}: expected a string")
    return value


def _read_integer(document: dict[str, JsonValue], name: str, place: str) -> int:
    value = document.get(name)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ReaderDocumentError(f"{place}.{name}: expected a whole number")
    return value


def _read_optional_string(document: dict[str, JsonValue], name: str, place: str) -> str | None:
    value = document.get(name)
    if value is None or isinstance(value, str):
        return value
    raise ReaderDocumentError(f"{place}.{name}: expected a string or null")


def _read_boolean(document: dict[str, JsonValue], name: str, place: str) -> bool:
    value = document.get(name)
    if isinstance(value, bool):
        return value
    raise ReaderDocumentError(f"{place}.{name}: expected true or false")


def _read_optional_boolean(document: dict[str, JsonValue], name: str, place: str) -> bool | None:
    value = document.get(name)
    if value is None or isinstance(value, bool):
        return value
    raise ReaderDocumentError(f"{place}.{name}: expected true, false or null")
