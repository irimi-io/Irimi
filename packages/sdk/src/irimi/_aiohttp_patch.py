from __future__ import annotations

import asyncio
import functools
import inspect
import weakref
from collections.abc import Awaitable, Callable
from types import ModuleType
from typing import Any

from irimi._aiohttp_serving import (
    ParserSettings,
    ServedRequest,
    ServingParts,
    find_serving_parts,
    read_parser_settings,
    serve_response,
)
from irimi._interception import Interception, OpenCall
from irimi._outbound_calls import Headers, OutboundCall, OutboundResponse
from irimi._response_recording import ResponseRecording, end_without_response

SWITCHING_PROTOCOLS = 101
INHERITED_ITERATORS = frozenset({"iter_chunked", "iter_any", "iter_chunks"})
FORWARDED_METHODS = (
    "exception",
    "set_exception",
    "on_eof",
    "feed_eof",
    "feed_data",
    "is_eof",
    "at_eof",
    "wait_eof",
    "begin_http_chunk_receiving",
    "end_http_chunk_receiving",
    "get_read_buffer_limits",
    "set_read_chunk_size",
)
FORWARDED_PROPERTIES = ("total_bytes", "total_compressed_bytes", "total_raw_bytes")
READS_OF_BYTES = ("read", "readany", "readexactly", "readline", "readuntil")
OWN_SLOTS = ("inner_reader", "recording")

Middleware = Callable[[Any, Callable[[Any], Awaitable[Any]]], Awaitable[Any]]
ChoosesMiddleware = Callable[[Any, dict[str, Any]], Middleware]


class _BodyRecording:
    def __init__(self, inner_reader: Any, recording: ResponseRecording) -> None:
        self._inner_reader = inner_reader
        self._recording = recording
        self._position = 0
        self._copied_length = 0
        self._failed_read: BaseException | None = None

    def add_read(self, content: bytes) -> None:
        self._failed_read = None
        length_already_copied = self._copied_length - self._position
        self._recording.add(content[length_already_copied:])
        self._position += len(content)
        self._copied_length = max(self._copied_length, self._position)
        if self._inner_reader.at_eof():
            self._end(error=None)

    def add_failed_read(self, error: BaseException) -> None:
        if isinstance(error, asyncio.IncompleteReadError):
            self.add_read(error.partial)
            return
        self._failed_read = error
        if self._inner_reader.exception() is not None:
            self._end(error)

    def step_back(self, length: int) -> None:
        self._position -= length

    def end_at_close(self) -> None:
        self._end(self._failed_read)

    def _end(self, error: BaseException | None) -> None:
        reader = self._inner_reader
        was_read_to_end = reader.at_eof() and self._copied_length == reader.total_bytes
        self._recording.end(was_read_to_end=was_read_to_end, error=error)


def patch_aiohttp(library: ModuleType, interception: Interception) -> bool:
    send_request = library.ClientSession._request
    close_response = library.ClientResponse.close
    release_response = library.ClientResponse.release
    if "middlewares" not in inspect.signature(send_request).parameters:
        return False
    if not hasattr(library.BytesPayload, "as_bytes"):
        return False
    if not hasattr(library.StreamReader, "total_compressed_bytes"):
        return False
    reader_class = _build_recording_reader(library)
    if reader_class is None:
        return False
    choose_middleware = _build_middleware_chooser(library, interception, reader_class)
    if choose_middleware is None:
        return False
    library.ClientSession._request = _wrap_request(send_request, interception, choose_middleware)
    library.ClientResponse.close = _wrap_close(close_response, interception, reader_class)
    library.ClientResponse.release = _wrap_close(release_response, interception, reader_class)
    return True


def _build_middleware_chooser(
    library: ModuleType, interception: Interception, reader_class: type
) -> ChoosesMiddleware | None:
    record_call = _build_recording_middleware(library, interception, reader_class)
    if not interception.is_shadow:

        def choose_recording(session: Any, options: dict[str, Any]) -> Middleware:
            return record_call

        return choose_recording
    serving_parts = find_serving_parts(library)
    if serving_parts is None:
        return None
    build_serving = _build_serving_middleware(library, interception, reader_class, serving_parts)

    def choose_serving(session: Any, options: dict[str, Any]) -> Middleware:
        return build_serving(read_parser_settings(serving_parts, session, options))

    return choose_serving


def _wrap_request(
    send_request: Callable[..., Awaitable[Any]],
    interception: Interception,
    choose_middleware: ChoosesMiddleware,
) -> Callable[..., Awaitable[Any]]:
    @functools.wraps(send_request)
    async def _request(session: Any, *arguments: Any, **options: Any) -> Any:
        recorded_options = _add_middleware(session, options, choose_middleware, interception)
        return await send_request(session, *arguments, **recorded_options)

    return _request


def _add_middleware(
    session: Any,
    options: dict[str, Any],
    choose_middleware: ChoosesMiddleware,
    interception: Interception,
) -> dict[str, Any]:
    try:
        given_middlewares = options.get("middlewares")
        middlewares = session._middlewares if given_middlewares is None else given_middlewares
        record_call = choose_middleware(session, options)
        return {**options, "middlewares": (*middlewares, record_call)}
    except Exception:
        if interception.is_shadow:
            raise
        interception.report_failure("record a call made through aiohttp")
        return options


def _build_recording_middleware(
    library: ModuleType, interception: Interception, reader_class: type
) -> Middleware:
    async def record_call(request: Any, send_request: Callable[[Any], Awaitable[Any]]) -> Any:
        open_call = await _begin_call(interception, request, library)
        return await _send_and_record(interception, open_call, request, send_request, reader_class)

    return record_call


def _build_serving_middleware(
    library: ModuleType,
    interception: Interception,
    reader_class: type,
    serving_parts: ServingParts,
) -> Callable[[ParserSettings], Middleware]:
    def build_middleware(settings: ParserSettings) -> Middleware:
        async def serve_or_record_call(
            request: Any, send_request: Callable[[Any], Awaitable[Any]]
        ) -> Any:
            open_call = await _begin_call(interception, request, library)
            if open_call is not None and open_call.served_response is not None:
                return serve_response(
                    serving_parts,
                    interception,
                    open_call,
                    open_call.served_response,
                    ServedRequest(request, settings),
                )
            return await _send_and_record(
                interception, open_call, request, send_request, reader_class
            )

        return serve_or_record_call

    return build_middleware


async def _send_and_record(
    interception: Interception,
    open_call: OpenCall | None,
    request: Any,
    send_request: Callable[[Any], Awaitable[Any]],
    reader_class: type,
) -> Any:
    try:
        response = await send_request(request)
    except BaseException as error:
        end_without_response(interception, open_call, error)
        raise
    _record_response(interception, open_call, response, reader_class)
    return response


async def _begin_call(
    interception: Interception, request: Any, library: ModuleType
) -> OpenCall | None:
    try:
        call = await _translate_request(request, library)
    except Exception:
        if interception.is_shadow:
            return interception.fake_undescribed_call()
        interception.report_failure("read an outbound request")
        return None
    return interception.begin(call)


async def _translate_request(request: Any, library: ModuleType) -> OutboundCall:
    payload = request.body
    is_held_in_memory = isinstance(payload, library.BytesPayload) and not request.compress
    in_memory_body = bytes(await payload.as_bytes()) if is_held_in_memory else b""
    return OutboundCall(
        method=str(request.method),
        url=str(request.url),
        headers=tuple((str(name), str(value)) for name, value in request.headers.items()),
        body=in_memory_body or None,
        has_streamed_body=bool(payload) and not is_held_in_memory,
    )


def _record_response(
    interception: Interception, open_call: OpenCall | None, response: Any, reader_class: type
) -> None:
    if open_call is None:
        return
    try:
        content = response.content
        has_body_to_read = int(response.status) != SWITCHING_PROTOCOLS and not content.at_eof()
        translated = OutboundResponse(
            status=int(response.status),
            headers=_decode_headers(response.raw_headers),
            is_body_decoded=has_body_to_read and content.total_compressed_bytes is not None,
        )
        recording = ResponseRecording(interception, open_call, translated)
        if has_body_to_read:
            response.content = reader_class(content, _BodyRecording(content, recording))
            if interception.is_shadow:
                weakref.finalize(response, recording.end, was_read_to_end=False, error=None)
        else:
            recording.end(was_read_to_end=True, error=None)
    except Exception:
        interception.release_live_call(open_call)
        interception.report_failure("record an outbound response")


def _wrap_close(
    close_response: Callable[..., Any], interception: Interception, reader_class: type
) -> Callable[..., Any]:
    @functools.wraps(close_response)
    def close(response: Any, *arguments: Any, **options: Any) -> Any:
        _end_at_close(response, interception, reader_class)
        return close_response(response, *arguments, **options)

    return close


def _end_at_close(response: Any, interception: Interception, reader_class: type[Any]) -> None:
    try:
        content = response.content
        if isinstance(content, reader_class):
            content.recording.end_at_close()
    except Exception:
        interception.report_failure("record the end of an outbound response")


def _decode_headers(raw_headers: Any) -> Headers:
    return tuple((name.decode("latin-1"), value.decode("latin-1")) for name, value in raw_headers)


def _build_recording_reader(library: ModuleType) -> type | None:
    forwarded_methods = [name for name in FORWARDED_METHODS if hasattr(library.StreamReader, name)]
    members: dict[str, Any] = {
        "__slots__": OWN_SLOTS,
        "__init__": _hold_reader,
        "__repr__": _describe_reader,
        "__getattr__": _get_from_inner_reader,
        "__setattr__": _set_on_inner_reader,
        "unread_data": _unread_data,
        "readchunk": _read_http_chunk,
        "read_nowait": _read_without_waiting,
        **{name: _forward_method(name) for name in forwarded_methods},
        **{name: _forward_property(name) for name in FORWARDED_PROPERTIES},
        **{name: _copy_read(name) for name in READS_OF_BYTES},
    }
    public_names = {name for name in vars(library.StreamReader) if not name.startswith("_")}
    if not public_names <= members.keys() | INHERITED_ITERATORS:
        return None
    return type("RecordingStreamReader", (library.StreamReader,), members)


def _hold_reader(reader: Any, inner_reader: Any, recording: _BodyRecording) -> None:
    object.__setattr__(reader, "inner_reader", inner_reader)
    object.__setattr__(reader, "recording", recording)


def _describe_reader(reader: Any) -> str:
    return repr(reader.inner_reader)


def _get_from_inner_reader(reader: Any, name: str) -> Any:
    return getattr(object.__getattribute__(reader, "inner_reader"), name)


def _set_on_inner_reader(reader: Any, name: str, value: Any) -> None:
    if name in OWN_SLOTS:
        object.__setattr__(reader, name, value)
        return
    setattr(reader.inner_reader, name, value)


def _forward_method(name: str) -> Callable[..., Any]:
    def forward(reader: Any, *arguments: Any, **options: Any) -> Any:
        return getattr(reader.inner_reader, name)(*arguments, **options)

    return forward


def _forward_property(name: str) -> property:
    return property(lambda reader: getattr(reader.inner_reader, name))


def _unread_data(reader: Any, data: bytes) -> None:
    reader.inner_reader.unread_data(data)
    reader.recording.step_back(len(data))


def _copy_read(name: str) -> Callable[..., Awaitable[bytes]]:
    async def read(reader: Any, *arguments: Any, **options: Any) -> bytes:
        try:
            content: bytes = await getattr(reader.inner_reader, name)(*arguments, **options)
        except BaseException as error:
            reader.recording.add_failed_read(error)
            raise
        reader.recording.add_read(content)
        return content

    return read


async def _read_http_chunk(reader: Any) -> tuple[bytes, bool]:
    try:
        http_chunk: tuple[bytes, bool] = await reader.inner_reader.readchunk()
    except BaseException as error:
        reader.recording.add_failed_read(error)
        raise
    reader.recording.add_read(http_chunk[0])
    return http_chunk


def _read_without_waiting(reader: Any, *arguments: Any, **options: Any) -> bytes:
    try:
        content: bytes = reader.inner_reader.read_nowait(*arguments, **options)
    except BaseException as error:
        reader.recording.add_failed_read(error)
        raise
    reader.recording.add_read(content)
    return content
