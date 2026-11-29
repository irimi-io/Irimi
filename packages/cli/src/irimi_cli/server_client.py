import http.client
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping

from irimi._wire import JsonValue
from irimi_server.reader_documents import REFUSAL_REASON

SECONDS_TO_WAIT_FOR_THE_SERVER = 30.0
JSON_BODY_HEADERS = {"content-type": "application/json"}


class ServerError(Exception):
    pass


def read_from_server(server_url: str, path: str, query: Mapping[str, str]) -> bytes:
    address = server_url.rstrip("/") + path
    if query:
        address += "?" + urllib.parse.urlencode(query)
    return _send(server_url, address, None)


def ask_server(server_url: str, path: str, question: Mapping[str, JsonValue]) -> bytes:
    return send_to_server(server_url, path, json.dumps(question).encode())


def send_to_server(server_url: str, path: str, body: bytes) -> bytes:
    return _send(server_url, server_url.rstrip("/") + path, body)


def _send(server_url: str, address: str, body_to_send: bytes | None) -> bytes:
    try:
        headers = {} if body_to_send is None else JSON_BODY_HEADERS
        request = urllib.request.Request(address, data=body_to_send, headers=headers)
        with urllib.request.urlopen(request, timeout=SECONDS_TO_WAIT_FOR_THE_SERVER) as answer:
            body: bytes = answer.read()
    except urllib.error.HTTPError as error:
        raise ServerError(_read_refusal(error, server_url)) from error
    except (OSError, http.client.HTTPException, ValueError) as error:
        raise ServerError(f"could not reach the server at {server_url}: {error}") from error
    return body


def _read_refusal(error: urllib.error.HTTPError, server_url: str) -> str:
    try:
        document = json.loads(error.read())
    except ValueError:
        document = None
    reason = document.get(REFUSAL_REASON) if isinstance(document, dict) else None
    if isinstance(reason, str) and reason:
        return reason
    return f"the server at {server_url} answered {error.code}"
