import json
from typing import Any


def load_strict_json(text: str | bytes) -> Any:
    return json.loads(text, parse_constant=_refuse_number_that_is_not_json)


def _refuse_number_that_is_not_json(number: str) -> None:
    raise ValueError(f"{number} is not JSON")
