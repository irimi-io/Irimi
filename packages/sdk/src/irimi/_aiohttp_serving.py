from __future__ import annotations

import asyncio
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
PARSER_LIMITS = ("max_line_size", "max_field_size", "max_headers")
TRIAL_RESPONSE = RecordedResponse(200, (("content-length", "2"),), b"{}")
LINE_BREAKS = ("\r", "\n")


@dataclass(frozen=True)
class ServingParts:
    response_parser: Any
    stream_writer: Any
    protocol: Any
    methods_without_a_body: frozenset[str]
    limit_names: tuple[str, ...]


@dataclass(frozen=True)
class ParserSettings:
    is_decompressing: bool
    limits: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class ServedRequest:
    request: Any
    settings: ParserSettings


def find_serving_parts(library: ModuleType) -> ServingParts | None:
    try:
        parts = ServingParts(
            response_parser=library.http.HttpResponseParser,
            stream_writer=library.http.StreamWriter,
            protocol=library.base_protocol.BaseProtocol,
            methods_without_a_body=frozenset(library.helpers.EMPTY_BODY_METHODS),
            limit_names=_find_limit_names(library.ClientSession),
        )
    except (AttributeError, TypeError, ValueError):
        return None
    if not _builds_responses_as_expected(library.ClientResponse):
        return None
    if not isinstance(getattr(library.ClientSession, "auto_decompress", None), property):
        return None
    if not _parses_as_expected(parts, library.ClientSession):
        return None
    return parts


def read_parser_settings(
    parts: ServingParts, session: Any, options: dict[str, Any]
) -> ParserSettings:
    return ParserSettings(
        is_decompressing=bool(_given_or(options.get("auto_decompress"), session.auto_decompress)),
        limits=tuple(
            (name, int(_given_or(options.get(name), getattr(session, f"_{name}"))))
            for name in parts.limit_names
        ),
    )


def _given_or(given: Any, session_default: Any) -> Any:
    return session_default if given is None else given


def _find_limit_names(session_class: Any) -> tuple[str, ...]:
    request_options = inspect.signature(session_class._request).parameters
    session_attributes: frozenset[str] = getattr(session_class, "ATTRS", frozenset())
    return tuple(
        name
        for name in PARSER_LIMITS
        if name in request_options and f"_{name}" in session_attributes
    )


def _builds_responses_as_expected(response_class: Any) -> bool:
    if tuple(inspect.signature(response_class).parameters) != RESPONSE_PARAMETERS:
        return False
    return all(name in vars(response_class) for name in RESPONSE_ATTRIBUTES_SET_FROM_A_MESSAGE)


def _parses_as_expected(parts: ServingParts, session_class: Any) -> bool:
    loop = asyncio.new_event_loop()
    try:
        session_defaults = inspect.signature(session_class).parameters
        settings = ParserSettings(
            is_decompressing=True,
            limits=tuple((name, session_defaults[name].default) for name in parts.limit_names),
        )
        message, content = _parse_response(
            parts, parts.protocol(loop), loop, TRIAL_RESPONSE, has_body=True, settings=settings
        )
        return bool(
            message.code == TRIAL_RESPONSE.status
            and message.raw_headers
            and message.headers.get("content-length") == "2"
            and content.read_nowait() == TRIAL_RESPONSE.body
        )
    except Exception:
        return False
    finally:
        loop.close()


def serve_response(
    parts: ServingParts,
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
    parts: ServingParts, served: RecordedResponse, served_request: ServedRequest
) -> Any:
    request = served_request.request
    protocol = parts.protocol(request.loop)
    message, content = _parse_response(
        parts,
        protocol,
        request.loop,
        served,
        has_body=request.method not in parts.methods_without_a_body,
        settings=served_request.settings,
    )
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
    parts: ServingParts,
    protocol: Any,
    loop: Any,
    served: RecordedResponse,
    has_body: bool,
    settings: ParserSettings,
) -> tuple[Any, Any]:
    parser = parts.response_parser(
        protocol,
        loop,
        LARGEST_PARSER_BUFFER_LIMIT,
        response_with_body=has_body,
        auto_decompress=settings.is_decompressing,
        **dict(settings.limits),
    )
    messages, _, _ = parser.feed_data(_write_response(served, has_body))
    [(message, content)] = messages
    return message, content


def _write_response(served: RecordedResponse, has_body: bool) -> bytes:
    status_line = f"HTTP/1.1 {served.status} {find_reason(served.status) or ''}\r\n"
    header_lines = b"".join(
        _write_header_line(name, value)
        for name, value in served.headers
        if not _has_line_break(name) and not _has_line_break(value)
    )
    head = status_line.encode("ascii") + header_lines + b"\r\n"
    return head + served.body if has_body else head


def _has_line_break(text: str) -> bool:
    return any(line_break in text for line_break in LINE_BREAKS)


def _write_header_line(name: str, value: str) -> bytes:
    line = f"{name}: {value}\r\n"
    try:
        return line.encode("latin-1")
    except UnicodeEncodeError:
        return line.encode("utf-8", "surrogateescape")
