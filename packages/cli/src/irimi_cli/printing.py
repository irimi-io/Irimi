import json
from collections.abc import Iterator
from datetime import datetime, timezone

from irimi_server.diff_documents import MARKS, CallReference, ChangeEntry, Diff, Pairing
from irimi_server.pages import Page
from irimi_server.reader_documents import Node, RunSummary, RunTree

MISSING = "-"
COLUMN_GAP = "  "
INDENT = "  "
NANOSECONDS_IN_A_SECOND = 1_000_000_000
NANOSECONDS_IN_A_MILLISECOND = 1_000_000
LONGEST_PRINTED_VALUE = 40
VERDICT_WORDS = {True: "same", False: "changed", None: "unknown"}
DETACHED = "detached:"
DETACHED_DEPTH = 1


def print_run_list(page: Page[RunSummary]) -> str:
    if not page.items:
        return "no runs"
    lines = [_print_run_summary(summary) for summary in page.items]
    if page.next_cursor is not None:
        lines.append(f"next page: --cursor {page.next_cursor}")
    return "\n".join(lines)


def print_run_tree(run: RunTree) -> str:
    lines = [_join_columns("run", run.id, _print_words(run.conditions))]
    if run.root is not None:
        lines.extend(_print_subtree(run.root, depth=0))
    if run.detached:
        lines.append(DETACHED)
    for node in run.detached:
        lines.extend(_print_subtree(node, depth=DETACHED_DEPTH))
    return "\n".join(lines)


def print_diff(diff: Diff) -> str:
    verdict = diff.verdict
    counts = ", ".join(f"{verdict.counts[mark]} {mark}" for mark in MARKS if mark in verdict.counts)
    lines = [
        _join_columns("diff", diff.base.run_id, diff.candidate.run_id),
        _join_columns("input", VERDICT_WORDS[verdict.is_same_input]),
        _join_columns("output", VERDICT_WORDS[verdict.is_same_output]),
        _join_columns("writes", VERDICT_WORDS[verdict.is_same_writes]),
        _join_columns("calls", counts),
        "",
        *_print_pairings(diff.pairings),
    ]
    return "\n".join(lines)


def _print_pairings(pairings: tuple[Pairing, ...]) -> Iterator[str]:
    base_depths: dict[str, int] = {}
    candidate_depths: dict[str, int] = {}
    is_detached_named = False
    for place, pairing in enumerate(pairings):
        parent_depth = _find_parent_depth(pairing, base_depths, candidate_depths)
        if place > 0 and parent_depth is None and not is_detached_named:
            is_detached_named = True
            yield DETACHED
        depth = _place_depth(place, parent_depth)
        _remember_depth(pairing.base, depth, base_depths)
        _remember_depth(pairing.candidate, depth, candidate_depths)
        yield from _print_pairing(pairing, depth)


def _find_parent_depth(
    pairing: Pairing, base_depths: dict[str, int], candidate_depths: dict[str, int]
) -> int | None:
    call, depths = (
        (pairing.candidate, candidate_depths)
        if pairing.candidate is not None
        else (pairing.base, base_depths)
    )
    if call is None or call.parent_span_id is None:
        return None
    return depths.get(call.parent_span_id)


def _place_depth(place: int, parent_depth: int | None) -> int:
    if place == 0:
        return 0
    if parent_depth is None:
        return DETACHED_DEPTH
    return parent_depth + 1


def _remember_depth(call: CallReference | None, depth: int, depths: dict[str, int]) -> None:
    if call is not None:
        depths[call.span_id] = depth


def _print_pairing(pairing: Pairing, depth: int) -> Iterator[str]:
    call = pairing.candidate if pairing.candidate is not None else pairing.base
    kind, name = (None, None) if call is None else (call.kind, call.name)
    yield INDENT * depth + _join_columns(f"{_print_value(kind)} {_print_value(name)}", pairing.mark)
    for change in pairing.changes:
        yield INDENT * (depth + 1) + _print_change(change)


def _print_change(change: ChangeEntry) -> str:
    path = change.candidate_path if change.candidate_path is not None else change.base_path
    printed_path = ".".join(str(step) for step in path or ())
    return _join_columns(printed_path, _print_change_values(change))


def _print_change_values(change: ChangeEntry) -> str:
    if change.kind != "replaced":
        return change.kind
    base, candidate = json.dumps(change.base), json.dumps(change.candidate)
    if max(len(base), len(candidate)) > LONGEST_PRINTED_VALUE:
        return "changed"
    return f"{base} -> {candidate}"


def _print_run_summary(summary: RunSummary) -> str:
    return _join_columns(
        summary.id,
        summary.name,
        _print_time(summary.start_time_unix_nano),
        _print_duration(summary.start_time_unix_nano, summary.end_time_unix_nano),
        _print_value(summary.status),
        _print_words(summary.conditions),
    )


def _print_subtree(node: Node, depth: int) -> Iterator[str]:
    yield INDENT * depth + _join_columns(
        f"{_print_value(node.kind)} {_print_value(node.name)}",
        _print_value(node.status),
        _print_duration(node.start_time_unix_nano, node.end_time_unix_nano),
        _print_words(node.flags),
    )
    for child in node.children:
        yield from _print_subtree(child, depth + 1)


def _join_columns(*columns: str) -> str:
    return COLUMN_GAP.join(columns)


def _print_value(value: object) -> str:
    return MISSING if value is None else str(value)


def _print_words(words: tuple[object, ...]) -> str:
    return ",".join(str(word) for word in words) if words else MISSING


def _print_time(time_unix_nano: int) -> str:
    moment = datetime.fromtimestamp(time_unix_nano // NANOSECONDS_IN_A_SECOND, tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _print_duration(start_time_unix_nano: int | None, end_time_unix_nano: int | None) -> str:
    if start_time_unix_nano is None or end_time_unix_nano is None:
        return MISSING
    nanoseconds = end_time_unix_nano - start_time_unix_nano
    if abs(nanoseconds) < NANOSECONDS_IN_A_SECOND:
        return f"{nanoseconds / NANOSECONDS_IN_A_MILLISECOND:.1f}ms"
    return f"{nanoseconds / NANOSECONDS_IN_A_SECOND:.2f}s"
