from __future__ import annotations

import dataclasses
import importlib
from typing import cast

from irimi._wire import JsonValue
from irimi._wire.markers import LITERAL, RESERVED_KEY


class RebuildError(Exception):
    pass


def rebuild(value: JsonValue) -> object:
    if isinstance(value, list):
        return [rebuild(item) for item in value]
    if not isinstance(value, dict):
        return value
    if RESERVED_KEY not in value:
        return _rebuild_items(value)
    marker = value[RESERVED_KEY]
    if marker == LITERAL and isinstance(value.get("value"), dict):
        return _rebuild_items(cast("dict[str, JsonValue]", value["value"]))
    if marker == "object":
        return _rebuild_object(value)
    if marker == "unserialisable":
        raise RebuildError(f"a value of type {value.get('type')} was not recorded")
    if marker == "redacted":
        raise RebuildError(f"a redacted value ({value.get('reason')}) cannot be rebuilt")
    raise RebuildError(f"unknown marker {marker!r}")


def _rebuild_items(items: dict[str, JsonValue]) -> dict[str, object]:
    return {name: rebuild(item) for name, item in items.items()}


def _rebuild_object(marker: dict[str, JsonValue]) -> object:
    type_name = marker.get("type")
    fields = marker.get("fields")
    if not isinstance(type_name, str) or not isinstance(fields, dict):
        raise RebuildError(f"malformed object marker {marker!r}")
    object_type = _import_type(type_name)
    model_validate = getattr(object_type, "model_validate", None)
    if not callable(model_validate) and not dataclasses.is_dataclass(object_type):
        raise RebuildError(f"{type_name} is neither a dataclass nor a Pydantic model")
    rebuilt_fields = _rebuild_items(fields)
    try:
        if callable(model_validate):
            return model_validate(rebuilt_fields)
        return _construct_dataclass(object_type, rebuilt_fields)
    except Exception as error:
        raise RebuildError(f"cannot rebuild {type_name}: {error}") from error


def _construct_dataclass(object_type: type, fields: dict[str, object]) -> object:
    init_names = {field.name for field in dataclasses.fields(object_type) if field.init}
    rebuilt = object_type(**{name: item for name, item in fields.items() if name in init_names})
    for name, item in fields.items():
        if name not in init_names:
            object.__setattr__(rebuilt, name, item)
    return rebuilt


def _import_type(type_name: str) -> type:
    parts = type_name.split(".")
    if not all(parts):
        raise RebuildError(f"{type_name} is not a valid type name")
    for split in range(len(parts) - 1, 0, -1):
        module_name = ".".join(parts[:split])
        try:
            found: object = importlib.import_module(module_name)
        except ModuleNotFoundError as error:
            if _is_missing_module_or_parent(error, module_name):
                continue
            raise RebuildError(f"cannot import {module_name} for {type_name}: {error}") from error
        except Exception as error:
            raise RebuildError(f"cannot import {module_name} for {type_name}: {error}") from error
        return _walk_to_type(found, parts[split:], type_name)
    raise RebuildError(f"cannot import the module of {type_name}")


def _is_missing_module_or_parent(error: ModuleNotFoundError, module_name: str) -> bool:
    return error.name is not None and (
        module_name == error.name or module_name.startswith(f"{error.name}.")
    )


def _walk_to_type(found: object, names: list[str], type_name: str) -> type:
    for name in names:
        try:
            found = getattr(found, name)
        except AttributeError:
            raise RebuildError(f"{type_name} does not exist") from None
    if not isinstance(found, type):
        raise RebuildError(f"{type_name} is not a class")
    return found
