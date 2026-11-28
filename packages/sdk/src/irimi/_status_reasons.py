from __future__ import annotations

from http import HTTPStatus


def find_reason(status: int) -> str | None:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return None
