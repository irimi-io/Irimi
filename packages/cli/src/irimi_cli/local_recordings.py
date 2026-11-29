import json
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from irimi._wire import (
    EVENTS_PATH,
    LOCAL_DIRECTORY,
    LOCAL_EVENTS_DIRECTORY,
    LOCAL_EVENTS_SUFFIX,
    parse_refused_events,
)

from irimi_cli.server_client import ServerError, send_to_server

LOCAL_DATABASE_NAME = "store.db"
SECONDS_TO_WAIT_FOR_THE_SERVER_TO_STOP = 10


@dataclass(frozen=True)
class SkippedLines:
    count: int
    first_reason: str | None


def find_local_recordings(directory: Path) -> Path | None:
    events_directory = directory / LOCAL_EVENTS_DIRECTORY
    return events_directory if events_directory.is_dir() else None


@contextmanager
def serve_local_recordings(events_directory: Path) -> Iterator[str]:
    database = events_directory.parent / LOCAL_DATABASE_NAME
    server = subprocess.Popen(
        [sys.executable, "-m", "irimi_cli", "server", "--port", "0", "--database", database],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert server.stdout is not None
    try:
        server_url = server.stdout.readline().strip()
        if not server_url:
            raise ServerError(f"could not start a server for the runs in {LOCAL_DIRECTORY}")
        _report(_load_recordings(server_url, events_directory))
        yield server_url
    finally:
        server.terminate()
        server.wait(SECONDS_TO_WAIT_FOR_THE_SERVER_TO_STOP)
        server.stdout.close()


def _load_recordings(server_url: str, events_directory: Path) -> SkippedLines:
    skipped = SkippedLines(0, None)
    for events_file in sorted(events_directory.glob(f"*{LOCAL_EVENTS_SUFFIX}")):
        for line in events_file.read_bytes().splitlines():
            if line.strip():
                skipped = _combine(skipped, _load_line(server_url, line))
    return skipped


def _load_line(server_url: str, line: bytes) -> SkippedLines:
    try:
        answer = send_to_server(server_url, EVENTS_PATH, line)
        refused = parse_refused_events(json.loads(answer))
    except (ServerError, ValueError) as error:
        return SkippedLines(1, str(error))
    if refused:
        return SkippedLines(1, refused[0].reason)
    return SkippedLines(0, None)


def _combine(earlier: SkippedLines, later: SkippedLines) -> SkippedLines:
    return SkippedLines(earlier.count + later.count, earlier.first_reason or later.first_reason)


def _report(skipped: SkippedLines) -> None:
    if skipped.count:
        print(
            f"irimi skipped {skipped.count} recorded batches the server would not take in full, "
            f"the first because {skipped.first_reason}",
            file=sys.stderr,
        )
