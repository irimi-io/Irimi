import http.client
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping

from irimi_server.reader_documents import REFUSAL_REASON

SECONDS_TO_WAIT_FOR_THE_SERVER = 30.0


class ServerError(Exception):
    pass


def read_from_server(server_url: str, path: str, query: Mapping[str, str]) -> bytes:
    address = server_url.rstrip("/") + path
    if query:
        address += "?" + urllib.parse.urlencode(query)
    try:
        with urllib.request.urlopen(address, timeout=SECONDS_TO_WAIT_FOR_THE_SERVER) as answer:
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
