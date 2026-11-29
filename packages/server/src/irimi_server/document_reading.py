from typing import TypeVar

from irimi._wire import JsonValue

Optional = TypeVar("Optional", str, int, bool)


class ReaderDocumentError(ValueError):
    pass


def read_object(document: JsonValue, place: str) -> dict[str, JsonValue]:
    if not isinstance(document, dict):
        raise ReaderDocumentError(f"{place}: expected an object")
    return document


def read_string(document: dict[str, JsonValue], name: str, place: str) -> str:
    value = document.get(name)
    if not isinstance(value, str):
        raise ReaderDocumentError(f"{place}.{name}: expected a string")
    return value


def read_list(document: dict[str, JsonValue], name: str, place: str) -> list[JsonValue]:
    value = document.get(name)
    if not isinstance(value, list):
        raise ReaderDocumentError(f"{place}.{name}: expected a list")
    return value


def read_integer(document: dict[str, JsonValue], name: str, place: str) -> int:
    value = document.get(name)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ReaderDocumentError(f"{place}.{name}: expected a whole number")
    return value


def read_boolean(document: dict[str, JsonValue], name: str, place: str) -> bool:
    value = document.get(name)
    if not isinstance(value, bool):
        raise ReaderDocumentError(f"{place}.{name}: expected true or false")
    return value


def read_optional(
    document: dict[str, JsonValue], name: str, place: str, expected: type[Optional]
) -> Optional | None:
    value = document.get(name)
    if value is None:
        return None
    if isinstance(value, expected) and isinstance(value, bool) == (expected is bool):
        return value
    raise ReaderDocumentError(f"{place}.{name}: expected {expected.__name__} or null")


def read_time(document: dict[str, JsonValue], name: str, place: str) -> int | None:
    value = document.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or not (value.isascii() and value.isdigit()):
        raise ReaderDocumentError(f"{place}.{name}: expected a string of digits or null")
    return int(value)


def read_conditions(document: dict[str, JsonValue], name: str, place: str) -> tuple[str, ...]:
    return tuple(str(condition) for condition in read_list(document, name, place))
