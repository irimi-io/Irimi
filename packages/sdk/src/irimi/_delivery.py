from __future__ import annotations

import functools
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from irimi._wire import (
    EVENTS_PATH,
    LOCAL_EVENTS_SUFFIX,
    Batch,
    Event,
    JsonValue,
    RefusedEvent,
    parse_refused_events,
    write_batch,
)

REQUEST_TIMEOUT_SECONDS = 5.0
IGNORE_EVERYTHING = "*\n"


@dataclass(frozen=True)
class Delivery:
    status: Literal["delivered", "refused", "failed"]
    refused_events: tuple[RefusedEvent, ...] = ()


@dataclass(frozen=True)
class Destination:
    server_url: str
    api_key: str | None


class BatchEncoder:
    def encode(self, events: tuple[Event, ...]) -> bytes:
        import json

        batch = Batch(events=events, fields={"sdk": self._sdk_description})
        return json.dumps(write_batch(batch)).encode()

    @functools.cached_property
    def _sdk_description(self) -> dict[str, JsonValue]:
        from importlib import metadata

        try:
            version = metadata.version("irimi-sdk")
        except metadata.PackageNotFoundError:
            version = "unknown"
        return {"name": "irimi-python", "version": version}


class ServerClient:
    def __init__(self, destination: Destination) -> None:
        self._events_url = destination.server_url.rstrip("/") + EVENTS_PATH
        self._headers = {"Content-Type": "application/json"}
        if destination.api_key:
            self._headers["Authorization"] = f"Bearer {destination.api_key}"
        self._encoder = BatchEncoder()

    def send_batch(self, events: tuple[Event, ...]) -> Delivery:
        import http.client
        import json
        import urllib.error
        import urllib.request

        request = urllib.request.Request(
            self._events_url,
            data=self._encoder.encode(events),
            headers=self._headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as answer:
                return Delivery("delivered", parse_refused_events(json.loads(answer.read())))
        except urllib.error.HTTPError as error:
            return Delivery("refused" if 400 <= error.code < 500 else "failed")
        except ValueError:
            return Delivery("refused")
        except (OSError, http.client.HTTPException):
            return Delivery("failed")


class LocalFiles:
    def __init__(self, events_directory: Path) -> None:
        self._events_directory = events_directory
        self._encoder = BatchEncoder()
        self._file: Path | None = None
        self._file_owner = 0

    def send_batch(self, events: tuple[Event, ...]) -> Delivery:
        line = self._encoder.encode(events) + b"\n"
        try:
            with self._file_of_this_process().open("ab") as file:
                file.write(line)
        except OSError:
            self._file = None
            return Delivery("failed")
        return Delivery("delivered")

    def _file_of_this_process(self) -> Path:
        if self._file is None or self._file_owner != os.getpid():
            self._create_directory()
            self._file_owner = os.getpid()
            self._file = self._events_directory / (
                f"{self._file_owner}-{secrets.token_hex(8)}{LOCAL_EVENTS_SUFFIX}"
            )
        return self._file

    def _create_directory(self) -> None:
        self._events_directory.mkdir(parents=True, exist_ok=True)
        try:
            with (self._events_directory.parent / ".gitignore").open("x") as ignore_file:
                ignore_file.write(IGNORE_EVERYTHING)
        except FileExistsError:
            return
