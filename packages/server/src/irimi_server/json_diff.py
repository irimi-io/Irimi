from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Literal

from irimi._wire import JsonValue

JsonPath = tuple[str | int, ...]
ChangeKind = Literal["added", "removed", "replaced"]


class JsonTooDeepError(Exception):
    pass


@dataclass(frozen=True)
class Change:
    kind: ChangeKind
    base_path: JsonPath | None
    candidate_path: JsonPath | None
    base: JsonValue
    candidate: JsonValue


def diff_json(base: JsonValue, candidate: JsonValue) -> tuple[Change, ...]:
    try:
        return tuple(_diff_values(base, candidate, (), ()))
    except RecursionError:
        raise JsonTooDeepError("nested too deeply to compare") from None


def _diff_values(
    base: JsonValue, candidate: JsonValue, base_path: JsonPath, candidate_path: JsonPath
) -> Iterator[Change]:
    if isinstance(base, dict) and isinstance(candidate, dict):
        yield from _diff_objects(base, candidate, base_path, candidate_path)
    elif isinstance(base, list) and isinstance(candidate, list):
        yield from _diff_lists(base, candidate, base_path, candidate_path)
    elif not _is_same_scalar(base, candidate):
        yield Change("replaced", base_path, candidate_path, base, candidate)


def _diff_objects(
    base: dict[str, JsonValue],
    candidate: dict[str, JsonValue],
    base_path: JsonPath,
    candidate_path: JsonPath,
) -> Iterator[Change]:
    for name, value in base.items():
        if name in candidate:
            yield from _diff_values(
                value, candidate[name], (*base_path, name), (*candidate_path, name)
            )
        else:
            yield _removed(value, (*base_path, name))
    for name, value in candidate.items():
        if name not in base:
            yield _added(value, (*candidate_path, name))


def _diff_lists(
    base: list[JsonValue],
    candidate: list[JsonValue],
    base_path: JsonPath,
    candidate_path: JsonPath,
) -> Iterator[Change]:
    aligned = SequenceMatcher(
        None, _write_items(base), _write_items(candidate), autojunk=False
    ).get_opcodes()
    for alignment, base_start, base_end, candidate_start, candidate_end in aligned:
        if alignment == "equal":
            continue
        paired = min(base_end - base_start, candidate_end - candidate_start)
        for offset in range(paired):
            base_place, candidate_place = base_start + offset, candidate_start + offset
            yield from _diff_values(
                base[base_place],
                candidate[candidate_place],
                (*base_path, base_place),
                (*candidate_path, candidate_place),
            )
        for place in range(base_start + paired, base_end):
            yield _removed(base[place], (*base_path, place))
        for place in range(candidate_start + paired, candidate_end):
            yield _added(candidate[place], (*candidate_path, place))


def _write_items(items: list[JsonValue]) -> list[str]:
    return [json.dumps(item, sort_keys=True) for item in items]


def _is_same_scalar(base: JsonValue, candidate: JsonValue) -> bool:
    if isinstance(base, dict | list) or isinstance(candidate, dict | list):
        return False
    return isinstance(base, bool) == isinstance(candidate, bool) and base == candidate


def _removed(value: JsonValue, base_path: JsonPath) -> Change:
    return Change("removed", base_path, None, value, None)


def _added(value: JsonValue, candidate_path: JsonPath) -> Change:
    return Change("added", None, candidate_path, None, value)
