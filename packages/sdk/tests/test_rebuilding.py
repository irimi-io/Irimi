from dataclasses import dataclass, field
from pathlib import Path

import pytest
from irimi._rebuilding import RebuildError, rebuild
from irimi._serialisation import serialise
from irimi._wire import JsonValue, mark_redacted, mark_unserialisable
from pydantic import BaseModel

MODULE = __name__


@dataclass
class Ticket:
    identifier: int
    title: str


@dataclass
class Queue:
    tickets: list[Ticket]


@dataclass
class Counted:
    name: str
    length: int = field(init=False, default=0)


class Customer(BaseModel):
    name: str
    tickets: list[Ticket]


class Plain:
    def __init__(self, **fields: object) -> None:
        self.fields = fields


@dataclass
class Strict:
    amount: int

    def __post_init__(self) -> None:
        if self.amount < 0:
            raise ValueError("negative")


@pytest.mark.parametrize(
    "value",
    [
        Ticket(1, "broken"),
        Queue([Ticket(1, "broken"), Ticket(2, "slow")]),
        Customer(name="Ada", tickets=[Ticket(3, "late")]),
        {"$irimi": "not a marker", "inner": [{"$irimi": 1}]},
        {"plain": [1, 2.5, None, True, "text"]},
    ],
)
def test_recorded_values_rebuild_equal(value: object) -> None:
    assert rebuild(serialise(value).value) == value


def test_fields_that_are_not_constructor_arguments_are_restored() -> None:
    recorded = Counted("a")
    recorded.length = 7

    rebuilt = rebuild(serialise(recorded).value)

    assert isinstance(rebuilt, Counted)
    assert rebuilt.length == 7


@pytest.mark.parametrize(
    ("value", "named"),
    [
        (
            {"$irimi": "object", "type": "no_such_module.NoSuchType", "fields": {}},
            "NoSuchType",
        ),
        (
            {"$irimi": "object", "type": f"{MODULE}.NoSuchType", "fields": {}},
            "NoSuchType does not exist",
        ),
        (
            {"$irimi": "object", "type": f"{MODULE}.Strict", "fields": {"amount": -1}},
            "Strict: negative",
        ),
        (
            {"$irimi": "object", "type": f"{MODULE}.Strict", "fields": {"wrong": 1}},
            "rebuild .*Strict",
        ),
        ({"$irimi": "object", "type": "json.loads", "fields": {}}, "json.loads"),
        ({"$irimi": "object", "type": f"{MODULE}.Plain", "fields": {"a": 1}}, "Plain is neither"),
        (
            {"$irimi": "object", "type": f"{MODULE}.f.<locals>.Local", "fields": {}},
            "Local does not",
        ),
        ({"$irimi": "object", "type": "test_rebuilding..Strict", "fields": {}}, "Strict"),
        (mark_unserialisable("app.Thing"), "app.Thing"),
        (mark_redacted("secret"), "redacted"),
        ({"$irimi": "mystery"}, "mystery"),
    ],
)
def test_values_that_cannot_be_rebuilt_raise(value: JsonValue, named: str) -> None:
    with pytest.raises(RebuildError, match=named):
        rebuild(value)


@pytest.mark.parametrize(
    ("module_name", "source", "cause"),
    [
        ("broken_at_import", "raise RuntimeError('exploded')\n", RuntimeError),
        ("needs_missing_dependency", "import dependency_nobody_has\n", ModuleNotFoundError),
    ],
)
def test_a_module_that_fails_to_import_is_reported_as_broken(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    module_name: str,
    source: str,
    cause: type[Exception],
) -> None:
    (tmp_path / f"{module_name}.py").write_text(source)
    monkeypatch.syspath_prepend(str(tmp_path))
    value: JsonValue = {"$irimi": "object", "type": f"{module_name}.Foo", "fields": {}}

    with pytest.raises(RebuildError, match=f"cannot import {module_name}") as raised:
        rebuild(value)

    assert isinstance(raised.value.__cause__, cause)
