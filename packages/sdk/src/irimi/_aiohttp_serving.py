from __future__ import annotations

import inspect
from dataclasses import dataclass
from types import ModuleType
from typing import Any

from irimi._interception import Interception, OpenCall
from irimi._recorded_calls import RecordedResponse
from irimi._response_recording import end_without_response
from irimi._status_reasons import find_reason

LARGEST_PARSER_BUFFER_LIMIT = 2**31 - 1
RESPONSE_PARAMETERS = (
    "method",
    "url",
    "writer",
    "continue100",
    "timer",
    "request_info",
    "traces",
    "loop",
    "session",
    "stream_writer",
)
RESPONSE_ATTRIBUTES_SET_FROM_A_MESSAGE = ("_headers", "_raw_headers")


@dataclass(frozen=True)
class ServingParts:
    response_parser: Any
    stream_writer: Any
    protocol: Any
    methods_without_a_body: frozenset[str]


@dataclass(frozen=True)
class ServedRequest:
    request: Any
    is_decompressing: bool


def find_serving_parts(library: ModuleType) -> ServingParts | None:
    try:
        parts = ServingParts(
            response_parser=library.http.HttpResponseParser,
            stream_writer=library.http.StreamWriter,
            protocol=library.base_protocol.BaseProtocol,
            methods_without_a_body=frozenset(library.helpers.EMPTY_BODY_METHODS),
        )
    except (AttributeError, TypeError):
        return None
    if not _builds_responses_as_expected(library.ClientResponse):
        return None
    if not isinstance(getattr(library.ClientSession, "auto_decompress", None), property):
        return None
    return parts


def _builds_responses_as_expected(response_class: Any) -> bool:
    if tuple(inspect.signature(response_class).parameters) != RESPONSE_PARAMETERS:
        return False
    return all(name in vars(response_class) for name in RESPONSE_ATTRIBUTES_SET_FROM_A_MESSAGE)


def serve_response(
    parts: ServingParts | None,
    interception: Interception,
    open_call: OpenCall,
    served: RecordedResponse,
    served_request: ServedRequest,
) -> Any:
    try:
        response = _build_response(parts, served, served_request)
    except BaseException as error:
        end_without_response(interception, open_call, error)
        raise
    interception.end_served(open_call)
    return response


def _build_response(
    parts: ServingParts | None, served: RecordedResponse, served_request: ServedRequest
) -> Any:
    if parts is None:
        raise TypeError("this aiohttp cannot build a served response")
    request = served_request.request
    protocol = parts.protocol(request.loop)
    message, content = _parse_response(parts, protocol, served, served_request)
    response = request.response_class(
        request.method,
        request.original_url,
        writer=None,
        continue100=None,
        timer=None,
        request_info=request.request_info,
        traces=[],
        loop=request.loop,
        session=request.session,
        stream_writer=parts.stream_writer(protocol, request.loop),
    )
    response.version = message.version
    response.status = message.code
    response.reason = message.reason
    response._headers = message.headers
    response._raw_headers = message.raw_headers
    response.content = content
    return response


def _parse_response(
    parts: ServingParts, protocol: Any, served: RecordedResponse, served_request: ServedRequest
) -> tuple[Any, Any]:
    request = served_request.request
    has_body = request.method not in parts.methods_without_a_body
    parser = parts.response_parser(
        protocol,
        request.loop,
        LARGEST_PARSER_BUFFER_LIMIT,
        response_with_body=has_body,
        auto_decompress=served_request.is_decompressing,
    )
    messages, _, _ = parser.feed_data(_write_response(served, has_body))
    [(message, content)] = messages
    return message, content


def _write_response(served: RecordedResponse, has_body: bool) -> bytes:
    status_line = f"HTTP/1.1 {served.status} {find_reason(served.status) or ''}\r\n"
    header_lines = "".join(f"{name}: {value}\r\n" for name, value in served.headers)
    head = (status_line + header_lines + "\r\n").encode("latin-1")
    return head + served.body if has_body else head
