from typing import Any

import pytest
from irimi_server.json_diff import Change, JsonTooDeepError, diff_json

MESSAGES: list[Any] = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
SYSTEM_MESSAGE: Any = {"role": "system", "content": "be brief"}


@pytest.mark.parametrize(
    "value",
    [None, True, 0, 1.5, "text", [], {}, [1, [2, {"a": None}]], {"a": {"b": [1, 2]}}],
)
def test_a_value_does_not_differ_from_itself(value: Any) -> None:
    assert diff_json(value, value) == ()


@pytest.mark.parametrize(
    ("base", "candidate"),
    [
        ({"a": 1, "b": 2}, {"b": 2, "a": 1}),
        (1, 1.0),
        ({"a": [1, 2.0]}, {"a": [1.0, 2]}),
    ],
)
def test_key_order_and_how_a_number_is_written_are_not_differences(
    base: Any, candidate: Any
) -> None:
    assert diff_json(base, candidate) == ()


@pytest.mark.parametrize(
    ("base", "candidate"),
    [
        (1, 2),
        ("a", "b"),
        (True, 1),
        (False, 0),
        (None, False),
        (None, 0),
        ("1", 1),
        ([], {}),
        ({"a": 1}, [1]),
        ({}, None),
    ],
)
def test_values_of_a_different_kind_or_content_are_replaced_whole(
    base: Any, candidate: Any
) -> None:
    assert diff_json(base, candidate) == (Change("replaced", (), (), base, candidate),)


def test_each_difference_in_an_object_is_found_at_its_own_path() -> None:
    base: Any = {"model": "opus", "temperature": 1, "options": {"stream": True, "seed": 7}}
    candidate: Any = {"model": "sonnet", "options": {"stream": True, "seed": 8}, "max_tokens": 5}

    assert diff_json(base, candidate) == (
        Change("replaced", ("model",), ("model",), "opus", "sonnet"),
        Change("removed", ("temperature",), None, 1, None),
        Change("replaced", ("options", "seed"), ("options", "seed"), 7, 8),
        Change("added", None, ("max_tokens",), None, 5),
    )


def test_a_key_holding_null_differs_from_a_missing_key() -> None:
    assert diff_json({"a": None}, {}) == (Change("removed", ("a",), None, None, None),)
    assert diff_json({}, {"a": None}) == (Change("added", None, ("a",), None, None),)


@pytest.mark.parametrize("place", [0, 1, 2])
def test_an_item_added_to_a_list_does_not_shift_the_items_around_it(place: int) -> None:
    candidate = [*MESSAGES[:place], SYSTEM_MESSAGE, *MESSAGES[place:]]

    assert diff_json(MESSAGES, candidate) == (
        Change("added", None, (place,), None, SYSTEM_MESSAGE),
    )
    assert diff_json(candidate, MESSAGES) == (
        Change("removed", (place,), None, SYSTEM_MESSAGE, None),
    )


def test_a_changed_item_after_an_added_one_is_found_at_its_place_in_each_list() -> None:
    longer_answer = {"role": "assistant", "content": "hello there"}
    candidate = [SYSTEM_MESSAGE, MESSAGES[0], longer_answer]

    assert diff_json({"messages": MESSAGES}, {"messages": candidate}) == (
        Change("added", None, ("messages", 0), None, SYSTEM_MESSAGE),
        Change(
            "replaced",
            ("messages", 1, "content"),
            ("messages", 2, "content"),
            "hello",
            "hello there",
        ),
    )


def test_lists_of_different_lengths_with_nothing_in_common_pair_items_in_order() -> None:
    assert diff_json([1, 2, 3], [4, 5]) == (
        Change("replaced", (0,), (0,), 1, 4),
        Change("replaced", (1,), (1,), 2, 5),
        Change("removed", (2,), None, 3, None),
    )
    assert diff_json([1], [4, 5]) == (
        Change("replaced", (0,), (0,), 1, 4),
        Change("added", None, (1,), None, 5),
    )


def test_repeated_items_are_each_paired_once() -> None:
    changes = diff_json(["a", "a", "b"], ["a", "b", "b"])

    assert [(change.kind, change.base, change.candidate) for change in changes] == [
        ("removed", "a", None),
        ("added", None, "b"),
    ]


def test_true_and_one_in_a_list_are_different_items() -> None:
    assert diff_json([True, "x"], [1, "x"]) == (Change("replaced", (0,), (0,), True, 1),)


def test_a_value_nested_too_deeply_to_compare_is_refused() -> None:
    deep: Any = []
    for _ in range(100_000):
        deep = [deep]

    with pytest.raises(JsonTooDeepError):
        diff_json(deep, [deep])
