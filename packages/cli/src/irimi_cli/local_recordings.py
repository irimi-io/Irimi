import json
import os
import subprocess
import sys
import tempfile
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
LOAD_PROGRESS_NAME = "loaded.json"
SECONDS_TO_WAIT_FOR_THE_SERVER_TO_STOP = 10

LoadProgress = dict[str, int]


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
    progress_path = events_directory.parent / LOAD_PROGRESS_NAME
    progress = _read_progress(progress_path) if database.exists() else {}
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
        _report(_load_new_lines(server_url, events_directory, progress))
        _write_progress(progress_path, progress)
        yield server_url
    finally:
        _stop(server)
        server.stdout.close()


def _stop(server: "subprocess.Popen[str]") -> None:
    server.terminate()
    try:
        server.wait(SECONDS_TO_WAIT_FOR_THE_SERVER_TO_STOP)
    except subprocess.TimeoutExpired:
        server.kill()
        server.wait()


def _load_new_lines(
    server_url: str, events_directory: Path, progress: LoadProgress
) -> SkippedLines:
    skipped = SkippedLines(0, None)
    for events_file in _oldest_first(events_directory.glob(f"*{LOCAL_EVENTS_SUFFIX}")):
        loaded_up_to = progress.get(events_file.name, 0)
        with events_file.open("rb") as recorded:
            recorded.seek(loaded_up_to)
            unread = recorded.read()
        complete = unread[: unread.rfind(b"\n") + 1]
        for line in complete.splitlines():
            if line.strip():
                skipped = _combine(skipped, _load_line(server_url, line))
        progress[events_file.name] = loaded_up_to + len(complete)
    return skipped


def _oldest_first(events_files: Iterator[Path]) -> list[Path]:
    return sorted(events_files, key=_when_written)


def _when_written(events_file: Path) -> tuple[int, str]:
    return events_file.stat().st_mtime_ns, events_file.name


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


def _read_progress(progress_path: Path) -> LoadProgress:
    try:
        document = json.loads(progress_path.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(document, dict):
        return {}
    return {name: offset for name, offset in document.items() if isinstance(offset, int)}


def _write_progress(progress_path: Path, progress: LoadProgress) -> None:
    descriptor, temporary_name = tempfile.mkstemp(dir=progress_path.parent, suffix=".tmp")
    with os.fdopen(descriptor, "w") as temporary:
        json.dump(progress, temporary)
    Path(temporary_name).replace(progress_path)
