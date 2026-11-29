from __future__ import annotations

from irimi._delivery import REQUEST_TIMEOUT_SECONDS, Destination
from irimi._replay_refusals import ReplayRefusal
from irimi._wire import RUN_EVENTS_PATH, Event, JsonValue, ParsedBatch, field_names, parse_batch


def load_recorded_events(destination: Destination, trace_id: str) -> tuple[Event, ...]:
    events: list[Event] = []
    cursor: str | None = None
    while True:
        page = _read_page(destination, trace_id, cursor)
        events.extend(page.batch.events)
        cursor = _read_next_cursor(
            page.batch.fields.get(field_names.NEXT_CURSOR), destination, trace_id
        )
        if cursor is None:
            return tuple(events)


def _read_page(destination: Destination, trace_id: str, cursor: str | None) -> ParsedBatch:
    import http.client
    import json
    import urllib.error
    import urllib.parse
    import urllib.request

    url = destination.server_url.rstrip("/") + RUN_EVENTS_PATH.format(
        trace_id=urllib.parse.quote(trace_id, safe="")
    )
    if cursor is not None:
        url += "?" + urllib.parse.urlencode({"cursor": cursor})
    headers = {"Authorization": f"Bearer {destination.api_key}"} if destination.api_key else {}
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as answer:
            return parse_batch(json.loads(answer.read()))
    except urllib.error.HTTPError as error:
        raise ReplayRefusal(_explain_answer(error.code, destination, trace_id)) from error
    except (ValueError, RecursionError) as error:
        raise ReplayRefusal(_explain_unreadable(destination, trace_id)) from error
    except (OSError, http.client.HTTPException) as error:
        raise ReplayRefusal(
            f"the server at {destination.server_url} could not be reached to read run {trace_id}"
        ) from error


def _read_next_cursor(value: JsonValue, destination: Destination, trace_id: str) -> str | None:
    if value is None or isinstance(value, str):
        return value
    raise ReplayRefusal(_explain_unreadable(destination, trace_id))


def _explain_answer(status: int, destination: Destination, trace_id: str) -> str:
    if status == 404:
        return f"the server at {destination.server_url} holds no run with id {trace_id}"
    return f"the server at {destination.server_url} answered {status} when asked for run {trace_id}"


def _explain_unreadable(destination: Destination, trace_id: str) -> str:
    return (
        f"the server at {destination.server_url} did not answer with the events of run {trace_id}"
    )
