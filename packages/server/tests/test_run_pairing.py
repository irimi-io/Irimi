from dataclasses import replace

import pytest
from irimi_server.reader_documents import Node, RunTree
from irimi_server.run_pairing import CallPair, NoRootError, pair_calls

IN_ORDER = "same kind and name, in order"


def call(span_id: str, name: str | None, *children: Node, kind: str | None = "function") -> Node:
    return Node(
        span_id=span_id,
        parent_span_id=None,
        kind=kind,
        name=name,
        seq=None,
        start_time_unix_nano=None,
        end_time_unix_nano=None,
        status=None,
        flags=(),
        fields={},
        events=(),
        children=tuple(replace(child, parent_span_id=span_id) for child in children),
    )


def run(root: Node, *detached: Node) -> RunTree:
    return RunTree("t", (), root, detached)


def spans(pairs: tuple[CallPair, ...]) -> list[tuple[str | None, str | None, str | None]]:
    return [
        (
            None if pair.base is None else pair.base.span_id,
            None if pair.candidate is None else pair.candidate.span_id,
            pair.rule,
        )
        for pair in pairs
    ]


def test_calls_with_the_same_kind_and_name_pair_in_order() -> None:
    base = run(call("a0", "handle", call("a1", "load"), call("a2", "save")))
    candidate = run(call("b0", "handle", call("b1", "load"), call("b2", "save")))
    assert spans(pair_calls(base, candidate)) == [
        ("a0", "b0", "root"),
        ("a1", "b1", IN_ORDER),
        ("a2", "b2", IN_ORDER),
    ]


def test_the_roots_pair_whatever_they_are_called() -> None:
    assert spans(pair_calls(run(call("a0", "old")), run(call("b0", "new")))) == [
        ("a0", "b0", "root")
    ]


def test_an_added_call_is_new_and_does_not_unpair_the_calls_after_it() -> None:
    base = run(call("a0", "handle", call("a1", "load"), call("a2", "save")))
    candidate = run(
        call("b0", "handle", call("b1", "load"), call("b9", "audit"), call("b2", "save"))
    )
    assert spans(pair_calls(base, candidate)) == [
        ("a0", "b0", "root"),
        ("a1", "b1", IN_ORDER),
        (None, "b9", None),
        ("a2", "b2", IN_ORDER),
    ]


def test_a_call_that_was_not_made_is_missing_with_everything_inside_it() -> None:
    base = run(call("a0", "handle", call("a1", "check", call("a2", "lookup")), call("a3", "save")))
    candidate = run(call("b0", "handle", call("b3", "save")))
    assert spans(pair_calls(base, candidate)) == [
        ("a0", "b0", "root"),
        ("a1", None, None),
        ("a2", None, None),
        ("a3", "b3", IN_ORDER),
    ]


def test_the_same_name_with_a_different_kind_does_not_pair() -> None:
    base = run(call("a0", "handle", call("a1", "fetch", kind="http")))
    candidate = run(call("b0", "handle", call("b1", "fetch", kind="function")))
    assert spans(pair_calls(base, candidate)) == [
        ("a0", "b0", "root"),
        ("a1", None, None),
        (None, "b1", None),
    ]


def test_children_of_paired_calls_are_paired_in_turn() -> None:
    base = run(call("a0", "handle", call("a1", "check", call("a2", "lookup"))))
    candidate = run(
        call("b0", "handle", call("b1", "check", call("b2", "lookup"), call("b3", "log")))
    )
    assert spans(pair_calls(base, candidate)) == [
        ("a0", "b0", "root"),
        ("a1", "b1", IN_ORDER),
        ("a2", "b2", IN_ORDER),
        (None, "b3", None),
    ]


def test_detached_calls_are_paired_after_the_tree() -> None:
    base = run(call("a0", "handle"), call("a5", "stray"))
    candidate = run(call("b0", "handle"), call("b5", "stray"), call("b6", "other"))
    assert spans(pair_calls(base, candidate)) == [
        ("a0", "b0", "root"),
        ("a5", "b5", IN_ORDER),
        (None, "b6", None),
    ]


def test_calls_with_no_kind_or_name_still_pair() -> None:
    base = run(call("a0", "handle", call("a1", None, kind=None)))
    candidate = run(call("b0", "handle", call("b1", None, kind=None)))
    assert spans(pair_calls(base, candidate))[1] == ("a1", "b1", IN_ORDER)


@pytest.mark.parametrize("rootless", ["base", "candidate"])
def test_a_run_with_no_root_cannot_be_paired(rootless: str) -> None:
    whole, empty = run(call("a0", "handle")), RunTree("gone", ("no_root",), None, ())
    sides = (empty, whole) if rootless == "base" else (whole, empty)
    with pytest.raises(NoRootError, match="run gone has no root call"):
        pair_calls(*sides)
