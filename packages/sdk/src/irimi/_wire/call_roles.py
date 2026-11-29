from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from irimi._wire import field_names
from irimi._wire.json_value import JsonValue

CallRole = Literal["plain", "write_function", "read_function", "llm", "http_read", "http_write"]

READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
FUNCTION_KINDS = frozenset({"function", "workflow"})
WRITE_ROLES: frozenset[CallRole] = frozenset({"http_write", "write_function"})


def classify_call(kind: str, start_fields: Mapping[str, JsonValue]) -> CallRole:
    if kind == "llm":
        return "llm"
    if kind == "http":
        request = start_fields.get(field_names.REQUEST)
        method = request.get(field_names.METHOD) if isinstance(request, dict) else None
        return "http_read" if method in READ_METHODS else "http_write"
    if kind in FUNCTION_KINDS:
        if start_fields.get(field_names.WRITE) is True:
            return "write_function"
        if start_fields.get(field_names.READ) is True:
            return "read_function"
    return "plain"


def is_write_role(role: CallRole) -> bool:
    return role in WRITE_ROLES
