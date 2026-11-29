from collections.abc import Sequence

from irimi._wire import JsonValue
from irimi._wire.call_roles import classify_call, is_write_role
from irimi._wire.field_names import (
    BODY,
    DATA,
    ENCODING,
    ERROR,
    HEADERS,
    INPUT,
    OUTPUT,
    REQUEST,
    RESPONSE,
    STATUS,
    TEXT,
)

from irimi_server.diff_documents import (
    MARKS,
    CallReference,
    ChangeEntry,
    Diff,
    Mark,
    Pairing,
    RunReference,
    Verdict,
)
from irimi_server.json_diff import Change, JsonPath, diff_json
from irimi_server.reader_documents import Node, RunTree
from irimi_server.run_pairing import PAIRING_VERSION, CallPair, pair_calls
from irimi_server.strict_json import load_strict_json

COMPARED_FIELDS = (INPUT, OUTPUT, ERROR, REQUEST, RESPONSE)
IGNORED_PATHS: tuple[JsonPath, ...] = ((REQUEST, HEADERS), (RESPONSE, HEADERS))
FIELDS_WITH_A_BODY = frozenset({REQUEST, RESPONSE})
OUTPUT_FIELDS = (OUTPUT, ERROR, STATUS)
SAME: Mark = "same"


def build_diff(base: RunTree, candidate: RunTree) -> Diff:
    pairs = pair_calls(base, candidate)
    pairings = tuple(_build_pairing(pair) for pair in pairs)
    return Diff(
        pairing_version=PAIRING_VERSION,
        base=_refer_to_run(base),
        candidate=_refer_to_run(candidate),
        verdict=_judge(pairs[0], pairings),
        pairings=pairings,
    )


def _refer_to_run(run: RunTree) -> RunReference:
    return RunReference(
        run_id=run.id,
        name=None if run.root is None else run.root.name,
        conditions=run.conditions,
    )


def _build_pairing(pair: CallPair) -> Pairing:
    changes = _compare_calls(pair.base, pair.candidate)
    return Pairing(
        mark=_mark(pair, changes),
        rule=pair.rule,
        is_write=_is_write(pair.base) or _is_write(pair.candidate),
        base=_refer_to_call(pair.base),
        candidate=_refer_to_call(pair.candidate),
        changes=tuple(_enter_change(change) for change in changes),
    )


def _enter_change(change: Change) -> ChangeEntry:
    return ChangeEntry(
        kind=change.kind,
        base_path=change.base_path,
        candidate_path=change.candidate_path,
        base=change.base,
        candidate=change.candidate,
    )


def _compare_calls(base: Node | None, candidate: Node | None) -> tuple[Change, ...]:
    if base is None or candidate is None:
        return ()
    changes = diff_json(_read_compared_values(base), _read_compared_values(candidate))
    return tuple(change for change in changes if not _is_ignored(change))


def _read_compared_values(node: Node) -> JsonValue:
    compared: dict[str, JsonValue] = {
        field: _parse_json_body(node.fields[field])
        if field in FIELDS_WITH_A_BODY
        else node.fields[field]
        for field in COMPARED_FIELDS
        if field in node.fields
    }
    return {**compared, STATUS: node.status}


def _parse_json_body(message: JsonValue) -> JsonValue:
    body = message.get(BODY) if isinstance(message, dict) else None
    if not isinstance(message, dict) or not isinstance(body, dict):
        return message
    data = body.get(DATA)
    if body.get(ENCODING) != TEXT or not isinstance(data, str):
        return message
    parsed = _parse_json_text(data)
    if parsed is None:
        return message
    return {**message, BODY: {**body, DATA: parsed}}


def _parse_json_text(text: str) -> dict[str, JsonValue] | list[JsonValue] | None:
    try:
        value = load_strict_json(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict | list) else None


def _is_ignored(change: Change) -> bool:
    return any(
        path is not None and path[: len(ignored)] == ignored
        for path in (change.base_path, change.candidate_path)
        for ignored in IGNORED_PATHS
    )


def _mark(pair: CallPair, changes: tuple[Change, ...]) -> Mark:
    if pair.candidate is None:
        return "missing"
    if pair.base is None:
        return "new"
    return "changed" if changes else SAME


def _is_write(node: Node | None) -> bool:
    if node is None or node.kind is None:
        return False
    return is_write_role(classify_call(node.kind, node.fields))


def _refer_to_call(node: Node | None) -> CallReference | None:
    if node is None:
        return None
    return CallReference(
        span_id=node.span_id,
        parent_span_id=node.parent_span_id,
        kind=node.kind,
        name=node.name,
    )


def _judge(root_pair: CallPair, pairings: Sequence[Pairing]) -> Verdict:
    root_changes = pairings[0].changes
    return Verdict(
        is_same_input=not _has_change_under(root_changes, (INPUT,)),
        is_same_output=(
            not _has_change_under(root_changes, OUTPUT_FIELDS) if _have_ended(root_pair) else None
        ),
        is_same_writes=all(pairing.mark == SAME for pairing in pairings if pairing.is_write),
        counts={mark: sum(pairing.mark == mark for pairing in pairings) for mark in MARKS},
    )


def _has_change_under(changes: Sequence[ChangeEntry], fields: Sequence[str]) -> bool:
    return any(
        path is not None and path[0] in fields
        for change in changes
        for path in (change.base_path, change.candidate_path)
    )


def _have_ended(pair: CallPair) -> bool:
    return (
        pair.base is not None
        and pair.candidate is not None
        and pair.base.end_time_unix_nano is not None
        and pair.candidate.end_time_unix_nano is not None
    )
