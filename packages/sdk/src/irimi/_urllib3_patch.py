from __future__ import annotations

import functools
import inspect
import io
import threading
import weakref
from collections.abc import Callable, Iterator, Mapping
from types import GeneratorType, ModuleType
from typing import Any

from irimi._bodies import BODY_LIMIT
from irimi._interception import Interception, OpenCall
from irimi._outbound_calls import CallOutcome, Headers, OutboundCall, OutboundResponse
from irimi._recorded_calls import RecordedResponse
from irimi._response_recording import ResponseRecording, end_without_response

FOLLOWED_RESPONSE_ATTRIBUTE = "_irimi_followed_response"
REQUEST_PARAMETERS = ("method", "url", "body", "headers", "preload_content", "decode_content")
RESPONSE_METHODS = ("_raw_read", "_handle_chunk", "read_chunked", "close")
DEFAULT_PORTS = {"http": 80, "https": 443}
LONGEST_BODY_TAKEN = BODY_LIMIT + 1


def patch_urllib3(library: ModuleType, interception: Interception) -> bool:
    pool_class: Any = getattr(library, "HTTPConnectionPool", None)
    connection_class: Any = getattr(pool_class, "ConnectionCls", None)
    response_class: Any = getattr(library, "HTTPResponse", None)
    if not _takes_parameters(
        getattr(pool_class, "_make_request", None), ("conn", *REQUEST_PARAMETERS)
    ):
        return False
    if not _takes_parameters(getattr(pool_class, "urlopen", None), REQUEST_PARAMETERS):
        return False
    if not callable(getattr(connection_class, "getresponse", None)):
        return False
    if not _reads_a_body_as_expected(response_class):
        return False
    following = _ResponseFollowing(interception)
    make_request = _wrap_make_request(library, interception, following)
    urlopen = _wrap_urlopen(library, interception, following)
    response_methods = {
        "_raw_read": _wrap_raw_read(response_class._raw_read, following),
        "_handle_chunk": _wrap_handle_chunk(response_class._handle_chunk, following),
        "read_chunked": _wrap_read_chunked(response_class.read_chunked, following),
        "close": _wrap_close(response_class.close, following),
    }
    pool_class._make_request = make_request
    pool_class.urlopen = urlopen
    connection_class.getresponse = _wrap_get_response(connection_class.getresponse, following)
    for name, method in response_methods.items():
        setattr(response_class, name, method)
    return True


def _takes_parameters(function: object, names: tuple[str, ...]) -> bool:
    if not callable(function):
        return False
    return set(inspect.signature(function).parameters) >= set(names)


def _reads_a_body_as_expected(response_class: object) -> bool:
    if not all(callable(getattr(response_class, name, None)) for name in RESPONSE_METHODS):
        return False
    return inspect.isgeneratorfunction(getattr(response_class, "read_chunked", None))


class _Attempt:
    def __init__(self, open_call: OpenCall, connection: Any) -> None:
        self.open_call = open_call
        self.connection = connection
        self.socket: Any = None
        self.recording: ResponseRecording | None = None


class _FollowedResponse:
    def __init__(self, recording: ResponseRecording) -> None:
        self.recording = recording
        self.has_unrecorded_content = False
        self.chunked_reader: GeneratorType[bytes, None, None] | None = None


class _ResponseFollowing:
    def __init__(self, interception: Interception) -> None:
        self._interception = interception
        self._waiting = threading.local()

    def hold_unsent_call(self, open_call: OpenCall) -> None:
        self._waiting.unsent_call = open_call

    def has_unsent_call(self) -> bool:
        return getattr(self._waiting, "unsent_call", None) is not None

    def take_unsent_call(self) -> OpenCall | None:
        unsent_call: OpenCall | None = getattr(self._waiting, "unsent_call", None)
        self._waiting.unsent_call = None
        return unsent_call

    def swap_waiting_attempt(self, attempt: _Attempt | None) -> _Attempt | None:
        previous_attempt: _Attempt | None = getattr(self._waiting, "attempt", None)
        self._waiting.attempt = attempt
        return previous_attempt

    def find(self, response: Any) -> _FollowedResponse | None:
        followed: _FollowedResponse | None = vars(response).get(FOLLOWED_RESPONSE_ATTRIBUTE)
        if followed is not None:
            return followed
        attempt: _Attempt | None = getattr(self._waiting, "attempt", None)
        if attempt is None or not _reads_from_socket(response, attempt.socket):
            return None
        return self._claim(attempt, response)

    def remember_socket_awaiting_response(self, connection: Any) -> None:
        attempt: _Attempt | None = getattr(self._waiting, "attempt", None)
        if attempt is not None and attempt.connection is connection:
            attempt.socket = getattr(connection, "sock", None)

    def follow_returned_response(
        self, attempt: _Attempt, response: Any, response_class: type
    ) -> None:
        can_be_followed = isinstance(response, response_class)
        if not can_be_followed:
            self._end_without_a_body(attempt, response)
            return
        followed = vars(response).get(FOLLOWED_RESPONSE_ATTRIBUTE) or self._claim_after_reads(
            attempt, response
        )
        if followed is None:
            return
        try:
            if response.isclosed() or response.length_remaining == 0:
                _end_finished_response(followed)
        except Exception:
            self._interception.report_failure("record an outbound response")

    def end_failed_attempt(self, attempt: _Attempt, error: BaseException) -> None:
        if attempt.recording is not None:
            attempt.recording.end(was_read_to_end=False, error=error)
            return
        end_without_response(self._interception, attempt.open_call, error)

    def record_read(self, followed: _FollowedResponse, response: Any, content: bytes) -> None:
        try:
            if content:
                followed.recording.add(content)
            if response.isclosed():
                _end_finished_response(followed)
        except Exception:
            self._interception.report_failure("record an outbound response")

    def end_stopped_read(
        self, followed: _FollowedResponse, response: Any, error: BaseException | None
    ) -> None:
        try:
            if response.isclosed():
                followed.recording.end(was_read_to_end=False, error=error)
        except Exception:
            self._interception.report_failure("record an outbound response")

    def end_closed_response(self, response: Any) -> None:
        try:
            followed: _FollowedResponse | None = vars(response).get(FOLLOWED_RESPONSE_ATTRIBUTE)
            if followed is None or _is_reading_chunks(followed):
                return
            followed.recording.end(was_read_to_end=False, error=None)
        except Exception:
            self._interception.report_failure("record an outbound response")

    def _claim(self, attempt: _Attempt, response: Any) -> _FollowedResponse | None:
        if attempt.recording is not None:
            return None
        try:
            recording = ResponseRecording(
                self._interception, attempt.open_call, _translate_response(response)
            )
            followed = _FollowedResponse(recording)
            weakref.finalize(response, recording.end, was_read_to_end=False, error=None)
            vars(response)[FOLLOWED_RESPONSE_ATTRIBUTE] = followed
            attempt.recording = recording
        except Exception:
            self._interception.report_failure("record an outbound response")
            return None
        return followed

    def _claim_after_reads(self, attempt: _Attempt, response: Any) -> _FollowedResponse | None:
        followed = self._claim(attempt, response)
        if followed is None:
            return None
        try:
            followed.has_unrecorded_content = response.tell() > 0
        except Exception:
            followed.has_unrecorded_content = True
            self._interception.report_failure("record an outbound response")
        return followed

    def _end_without_a_body(self, attempt: _Attempt, response: Any) -> None:
        try:
            outcome = CallOutcome(
                response=_translate_response(response),
                body=None,
                was_read_to_end=False,
                error=None,
            )
        except Exception:
            self._interception.report_failure("record an outbound response")
            return
        self._interception.end(attempt.open_call, outcome)


def _is_reading_chunks(followed: _FollowedResponse) -> bool:
    return followed.chunked_reader is not None and followed.chunked_reader.gi_running


def _end_finished_response(followed: _FollowedResponse) -> None:
    followed.recording.end(was_read_to_end=not followed.has_unrecorded_content, error=None)


def _reads_from_socket(response: Any, socket: Any) -> bool:
    try:
        return bool(response.fileno() == socket.fileno())
    except Exception:
        return False


def _wrap_urlopen(
    library: ModuleType, interception: Interception, following: _ResponseFollowing
) -> Callable[..., Any]:
    open_and_send = library.HTTPConnectionPool.urlopen
    signature = inspect.signature(open_and_send)
    skipped_header_value = library.util.SKIP_HEADER

    @functools.wraps(open_and_send)
    def urlopen(pool: Any, *arguments: Any, **options: Any) -> Any:
        if not interception.is_shadow or following.has_unsent_call():
            return open_and_send(pool, *arguments, **options)
        request = _read_arguments(signature, pool, arguments, options)
        if request is None:
            return open_and_send(pool, *arguments, **options)
        open_call = _begin_call(interception, pool, request, skipped_header_value)
        if open_call is None:
            return open_and_send(pool, *arguments, **options)
        if open_call.served_response is not None:
            return _serve_response(
                library, interception, open_call, open_call.served_response, request
            )
        following.hold_unsent_call(open_call)
        try:
            return open_and_send(pool, *arguments, **options)
        except BaseException as error:
            _end_unsent_call(interception, following, error)
            raise
        finally:
            following.take_unsent_call()

    return urlopen


def _end_unsent_call(
    interception: Interception, following: _ResponseFollowing, error: BaseException
) -> None:
    unsent_call = following.take_unsent_call()
    if unsent_call is not None:
        end_without_response(interception, unsent_call, error)


def _wrap_make_request(
    library: ModuleType, interception: Interception, following: _ResponseFollowing
) -> Callable[..., Any]:
    send_request = library.HTTPConnectionPool._make_request
    signature = inspect.signature(send_request)
    response_class = library.HTTPResponse
    skipped_header_value = library.util.SKIP_HEADER

    @functools.wraps(send_request)
    def _make_request(pool: Any, *arguments: Any, **options: Any) -> Any:
        request = _read_arguments(signature, pool, arguments, options)
        if request is None:
            return send_request(pool, *arguments, **options)
        open_call = following.take_unsent_call()
        if open_call is None:
            open_call = _begin_call(interception, pool, request, skipped_header_value)
        if open_call is None:
            return send_request(pool, *arguments, **options)
        if open_call.served_response is not None:
            return _serve_response(
                library, interception, open_call, open_call.served_response, request
            )
        attempt = _Attempt(open_call, request["conn"])
        outer_attempt = following.swap_waiting_attempt(attempt)
        try:
            response = send_request(pool, *arguments, **options)
        except BaseException as error:
            following.end_failed_attempt(attempt, error)
            raise
        finally:
            following.swap_waiting_attempt(outer_attempt)
        following.follow_returned_response(attempt, response, response_class)
        return response

    return _make_request


def _read_arguments(
    signature: inspect.Signature, pool: Any, arguments: tuple[Any, ...], options: dict[str, Any]
) -> Mapping[str, Any] | None:
    try:
        bound = signature.bind(pool, *arguments, **options)
    except TypeError:
        return None
    bound.apply_defaults()
    return bound.arguments


def _serve_response(
    library: ModuleType,
    interception: Interception,
    open_call: OpenCall,
    served: RecordedResponse,
    request: Mapping[str, Any],
) -> Any:
    try:
        response = library.HTTPResponse(
            body=io.BytesIO(served.body),
            headers=served.headers,
            status=served.status,
            preload_content=request["preload_content"],
            decode_content=request["decode_content"],
            request_method=request["method"],
        )
    except BaseException as error:
        end_without_response(interception, open_call, error)
        raise
    interception.end_served(open_call)
    return response


def _wrap_get_response(
    get_response: Callable[..., Any], following: _ResponseFollowing
) -> Callable[..., Any]:
    @functools.wraps(get_response)
    def getresponse(connection: Any, *arguments: Any, **options: Any) -> Any:
        following.remember_socket_awaiting_response(connection)
        return get_response(connection, *arguments, **options)

    return getresponse


def _wrap_raw_read(read: Callable[..., Any], following: _ResponseFollowing) -> Callable[..., Any]:
    @functools.wraps(read)
    def _raw_read(response: Any, *arguments: Any, **options: Any) -> Any:
        followed = following.find(response)
        if followed is None:
            return read(response, *arguments, **options)
        try:
            content = read(response, *arguments, **options)
        except BaseException as error:
            following.end_stopped_read(followed, response, error)
            raise
        following.record_read(followed, response, content)
        return content

    return _raw_read


def _wrap_handle_chunk(
    read_chunk: Callable[..., Any], following: _ResponseFollowing
) -> Callable[..., Any]:
    @functools.wraps(read_chunk)
    def _handle_chunk(response: Any, *arguments: Any, **options: Any) -> Any:
        followed = following.find(response)
        chunk = read_chunk(response, *arguments, **options)
        if followed is not None and chunk:
            followed.recording.add(chunk)
        return chunk

    return _handle_chunk


def _wrap_read_chunked(
    read_chunks: Callable[..., GeneratorType[bytes, None, None]], following: _ResponseFollowing
) -> Callable[..., Iterator[bytes]]:
    @functools.wraps(read_chunks)
    def read_chunked(response: Any, *arguments: Any, **options: Any) -> Iterator[bytes]:
        followed = following.find(response)
        reader = read_chunks(response, *arguments, **options)
        if followed is None:
            yield from reader
            return
        followed.chunked_reader = reader
        try:
            yield from reader
        except GeneratorExit:
            following.end_stopped_read(followed, response, None)
            raise
        except BaseException as error:
            following.end_stopped_read(followed, response, error)
            raise
        following.record_read(followed, response, b"")

    return read_chunked


def _wrap_close(
    close_response: Callable[..., Any], following: _ResponseFollowing
) -> Callable[..., Any]:
    @functools.wraps(close_response)
    def close(response: Any, *arguments: Any, **options: Any) -> None:
        try:
            following.end_closed_response(response)
        finally:
            close_response(response, *arguments, **options)

    return close


def _begin_call(
    interception: Interception,
    pool: Any,
    request: Mapping[str, Any],
    skipped_header_value: object,
) -> OpenCall | None:
    try:
        call = _translate_request(interception, pool, request, skipped_header_value)
    except Exception:
        if interception.is_shadow:
            return interception.fake_undescribed_call()
        interception.report_failure("read an outbound request")
        return None
    return interception.begin(call)


def _translate_request(
    interception: Interception,
    pool: Any,
    request: Mapping[str, Any],
    skipped_header_value: object,
) -> OutboundCall:
    body = request["body"]
    in_memory_body = _find_in_memory_body(body) if interception.is_inside_workflow() else b""
    return OutboundCall(
        method=str(request["method"]),
        url=_build_url(str(pool.scheme), str(pool.host), pool.port, str(request["url"])),
        headers=_translate_request_headers(request["headers"], skipped_header_value),
        body=in_memory_body or None,
        has_streamed_body=in_memory_body is None,
    )


def _build_url(scheme: str, host: str, port: int | None, target: str) -> str:
    if not target.startswith("/"):
        return target
    bracketed_host = f"[{host}]" if ":" in host else host
    shown_port = "" if port is None or port == DEFAULT_PORTS.get(scheme) else f":{port}"
    return f"{scheme}://{bracketed_host}{shown_port}{target}"


def _find_in_memory_body(body: Any) -> bytes | None:
    if body is None:
        return b""
    if isinstance(body, bytes):
        return body
    if isinstance(body, str):
        return body[:LONGEST_BODY_TAKEN].encode()
    if hasattr(body, "read"):
        return None
    try:
        return bytes(memoryview(body).cast("B")[:LONGEST_BODY_TAKEN])
    except TypeError:
        return None


def _translate_request_headers(headers: Any, skipped_header_value: object) -> Headers:
    if headers is None:
        return ()
    return tuple(
        (_decode_header_part(name), _decode_header_part(value))
        for name, value in headers.items()
        if value != skipped_header_value
    )


def _translate_response(response: Any) -> OutboundResponse:
    return OutboundResponse(
        status=int(response.status),
        headers=tuple(
            (_decode_header_part(name), _decode_header_part(value))
            for name, value in response.headers.items()
        ),
    )


def _decode_header_part(part: Any) -> str:
    return part.decode("latin-1") if isinstance(part, bytes) else str(part)
