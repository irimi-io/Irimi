from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from irimi._wire import JsonValue
from irimi._wire.field_names import ENVIRONMENT, FLAGS, MODE, NEXT_CURSOR, STATUS

from irimi_server.document_reading import (
    ReaderDocumentError,
    read_conditions,
    read_list,
    read_object,
    read_optional,
    read_string,
    read_time,
)
from irimi_server.pages import Page

READER_API_VERSION = "v1"
RUNS_PATH = f"/api/{READER_API_VERSION}/runs"
RUN_PATH = f"{RUNS_PATH}/{{trace_id}}"
CALL_PATH = f"{RUN_PATH}/calls/{{span_id}}"
UNATTACHED_CALLS_PATH = f"/api/{READER_API_VERSION}/unattached-calls"

REFUSAL_REASON = "error"
RUNS = "runs"
RUN = "run"
CALL = "call"
ROOT = "root"
DETACHED = "detached"
PARENT_SPAN_ID = "parent_span_id"
SEQ = "seq"
CHILDREN = "children"
EVENTS = "events"
ID = "id"
SPAN_ID = "span_id"
KIND = "kind"
NAME = "name"
START_TIME = "start_time_unix_nano"
END_TIME = "end_time_unix_nano"
CONDITIONS = "conditions"
RUN_SUMMARY_KEYS = frozenset(
    {ID, SPAN_ID, KIND, NAME, START_TIME, END_TIME, STATUS, FLAGS, ENVIRONMENT, MODE, CONDITIONS}
)
NODE_KEYS = frozenset(
    {
        SPAN_ID,
        PARENT_SPAN_ID,
        KIND,
        NAME,
        SEQ,
        START_TIME,
        END_TIME,
        STATUS,
        FLAGS,
        CHILDREN,
        EVENTS,
    }
)


@dataclass(frozen=True)
class RunSummary:
    id: str
    span_id: str
    kind: str
    name: str
    start_time_unix_nano: int
    end_time_unix_nano: int | None
    status: JsonValue
    flags: tuple[JsonValue, ...]
    environment: JsonValue
    mode: JsonValue
    conditions: tuple[str, ...]
    fields: Mapping[str, JsonValue]


@dataclass(frozen=True)
class Node:
    span_id: str
    parent_span_id: str | None
    kind: str | None
    name: str | None
    seq: int | None
    start_time_unix_nano: int | None
    end_time_unix_nano: int | None
    status: JsonValue
    flags: tuple[JsonValue, ...]
    fields: Mapping[str, JsonValue]
    events: tuple[Mapping[str, JsonValue], ...]
    children: tuple[Node, ...]


@dataclass(frozen=True)
class RunTree:
    id: str
    conditions: tuple[str, ...]
    root: Node | None
    detached: tuple[Node, ...]


def write_refusal(reason: str) -> dict[str, JsonValue]:
    return {REFUSAL_REASON: reason}


def write_run(run: RunTree) -> dict[str, JsonValue]:
    detached: list[JsonValue] = [_write_node(node) for node in run.detached]
    return {
        RUN: {
            ID: run.id,
            CONDITIONS: list(run.conditions),
            ROOT: None if run.root is None else _write_node(run.root),
            DETACHED: detached,
        }
    }


def parse_run(document: JsonValue) -> RunTree:
    run = read_object(document.get(RUN) if isinstance(document, dict) else None, RUN)
    root = run.get(ROOT)
    return RunTree(
        id=read_string(run, ID, RUN),
        conditions=read_conditions(run, CONDITIONS, RUN),
        root=None if root is None else _parse_node(root, f"{RUN}.{ROOT}"),
        detached=_parse_nodes(run, DETACHED, RUN),
    )


def write_call(node: Node) -> dict[str, JsonValue]:
    events: list[JsonValue] = [dict(event) for event in node.events]
    return {CALL: _add_other_fields({**_write_core(node), EVENTS: events}, node.fields)}


def write_run_page(page: Page[RunSummary]) -> dict[str, JsonValue]:
    summaries: list[JsonValue] = [_write_run_summary(summary) for summary in page.items]
    return {RUNS: summaries, NEXT_CURSOR: page.next_cursor}


def parse_run_page(document: JsonValue) -> Page[RunSummary]:
    page = read_object(document, "run page")
    runs = page.get(RUNS)
    next_cursor = page.get(NEXT_CURSOR)
    if not isinstance(runs, list):
        raise ReaderDocumentError(f"run page.{RUNS}: expected a list")
    if not isinstance(next_cursor, str | None):
        raise ReaderDocumentError(f"run page.{NEXT_CURSOR}: expected a string or null")
    return Page(
        items=tuple(_parse_run_summary(run, f"{RUNS}[{place}]") for place, run in enumerate(runs)),
        next_cursor=next_cursor,
    )


def write_time(time_unix_nano: int | None) -> str | None:
    return None if time_unix_nano is None else str(time_unix_nano)


def _write_run_summary(summary: RunSummary) -> dict[str, JsonValue]:
    core: dict[str, JsonValue] = {
        ID: summary.id,
        SPAN_ID: summary.span_id,
        KIND: summary.kind,
        NAME: summary.name,
        START_TIME: write_time(summary.start_time_unix_nano),
        END_TIME: write_time(summary.end_time_unix_nano),
        STATUS: summary.status,
        FLAGS: list(summary.flags),
        ENVIRONMENT: summary.environment,
        MODE: summary.mode,
        CONDITIONS: list(summary.conditions),
    }
    return _add_other_fields(core, summary.fields)


def _add_other_fields(
    core: dict[str, JsonValue], fields: Mapping[str, JsonValue]
) -> dict[str, JsonValue]:
    return {**core, **{name: value for name, value in fields.items() if name not in core}}


def _parse_run_summary(document: JsonValue, place: str) -> RunSummary:
    summary = read_object(document, place)
    start_time = read_time(summary, START_TIME, place)
    if start_time is None:
        raise ReaderDocumentError(f"{place}.{START_TIME}: expected a string of digits")
    return RunSummary(
        id=read_string(summary, ID, place),
        span_id=read_string(summary, SPAN_ID, place),
        kind=read_string(summary, KIND, place),
        name=read_string(summary, NAME, place),
        start_time_unix_nano=start_time,
        end_time_unix_nano=read_time(summary, END_TIME, place),
        status=summary.get(STATUS),
        flags=tuple(read_list(summary, FLAGS, place)),
        environment=summary.get(ENVIRONMENT),
        mode=summary.get(MODE),
        conditions=read_conditions(summary, CONDITIONS, place),
        fields={name: value for name, value in summary.items() if name not in RUN_SUMMARY_KEYS},
    )


def _write_node(node: Node) -> dict[str, JsonValue]:
    children: list[JsonValue] = [_write_node(child) for child in node.children]
    return _add_other_fields({**_write_core(node), CHILDREN: children}, node.fields)


def _write_core(node: Node) -> dict[str, JsonValue]:
    return {
        SPAN_ID: node.span_id,
        PARENT_SPAN_ID: node.parent_span_id,
        KIND: node.kind,
        NAME: node.name,
        SEQ: node.seq,
        START_TIME: write_time(node.start_time_unix_nano),
        END_TIME: write_time(node.end_time_unix_nano),
        STATUS: node.status,
        FLAGS: list(node.flags),
    }


def _parse_node(document: JsonValue, place: str) -> Node:
    node = read_object(document, place)
    return Node(
        span_id=read_string(node, SPAN_ID, place),
        parent_span_id=read_optional(node, PARENT_SPAN_ID, place, str),
        kind=read_optional(node, KIND, place, str),
        name=read_optional(node, NAME, place, str),
        seq=read_optional(node, SEQ, place, int),
        start_time_unix_nano=read_time(node, START_TIME, place),
        end_time_unix_nano=read_time(node, END_TIME, place),
        status=node.get(STATUS),
        flags=tuple(read_list(node, FLAGS, place)),
        fields={name: value for name, value in node.items() if name not in NODE_KEYS},
        events=(),
        children=_parse_nodes(node, CHILDREN, place),
    )


def _parse_nodes(document: dict[str, JsonValue], name: str, place: str) -> tuple[Node, ...]:
    nodes = read_list(document, name, place)
    return tuple(_parse_node(node, f"{place}.{name}[{index}]") for index, node in enumerate(nodes))
