import json
from typing import cast

from irimi._wire import JsonValue


def load_strict_json(text: str | bytes) -> JsonValue:
    return cast(JsonValue, json.loads(text, parse_constant=_refuse_number_that_is_not_json))


def _refuse_number_that_is_not_json(number: str) -> None:
    raise ValueError(f"{number} is not JSON")
