from __future__ import annotations

import functools
import io
from collections.abc import Callable
from dataclasses import dataclass
from http import HTTPStatus
from types import ModuleType
from typing import Any, Protocol

from irimi._interception import Interception, OpenCall
from irimi._recorded_calls import RecordedResponse
from irimi._response_recording import end_without_response

DEFERRED_PROXY_ATTRIBUTE = "_irimi_deferred_proxy_preparation"


class ConnectionPool(Protocol):
    def _put_conn(self, conn: object) -> None: ...


@dataclass(frozen=True)
class ResponseOptions:
    pool: ConnectionPool
    method: str
    url: str
    retries: object
    response_connection: object | None
    preload_content: bool
    decode_content: bool


def wrap_prepare_proxy(
    prepare: Callable[..., Any], interception: Interception
) -> Callable[..., Any]:
    @functools.wraps(prepare)
    def _prepare_proxy(pool: Any, connection: Any) -> Any:
        if not interception.is_shadow:
            return prepare(pool, connection)
        vars(connection)[DEFERRED_PROXY_ATTRIBUTE] = prepare
        return None

    return _prepare_proxy


def prepare_deferred_proxy(pool: Any, connection: Any, ssl_error: type[BaseException]) -> None:
    prepare: Callable[..., Any] | None = vars(connection).pop(DEFERRED_PROXY_ATTRIBUTE, None)
    if prepare is None:
        return
    try:
        prepare(pool, connection)
    except (ssl_error, OSError) as error:
        pool._raise_timeout(err=error, url=pool.proxy.url, timeout_value=connection.timeout)
        raise


def serve_response(
    library: ModuleType,
    interception: Interception,
    open_call: OpenCall,
    served: RecordedResponse,
    options: ResponseOptions,
) -> Any:
    try:
        response = library.HTTPResponse(
            body=io.BytesIO(served.body),
            headers=served.headers,
            status=served.status,
            reason=_find_reason(served.status),
            preload_content=options.preload_content,
            decode_content=options.decode_content,
            pool=options.pool,
            retries=options.retries,
            request_method=options.method,
            request_url=options.url,
        )
    except BaseException as error:
        end_without_response(interception, open_call, error)
        raise
    if options.response_connection is not None:
        options.pool._put_conn(options.response_connection)
    interception.end_served(open_call)
    return response


def _find_reason(status: int) -> str | None:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return None
