import argparse
import json
import os
import sys
import urllib.parse
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import Any, TypeVar

from irimi._sdk import SERVER_URL_VARIABLE
from irimi._wire import LOCAL_DIRECTORY
from irimi_server.diff_documents import DIFFS_PATH, DiffRequest, parse_diff, write_diff_request
from irimi_server.document_reading import ReaderDocumentError
from irimi_server.local_server import LocalServerError, serve_local_server
from irimi_server.reader_documents import RUN_PATH, RUNS_PATH, parse_run, parse_run_page

from irimi_cli.local_recordings import find_local_recordings, serve_local_recordings
from irimi_cli.printing import print_diff, print_run_list, print_run_tree
from irimi_cli.replay_command import replay_run
from irimi_cli.server_client import ServerError, ask_server, read_from_server

Answer = TypeVar("Answer")

DEFAULT_SERVER_PORT = 7717
DEFAULT_STORE_DATABASE = Path("irimi-store.db")
USAGE_ERROR = 2
SERVER_ERROR = 1


def main(arguments: Sequence[str] | None = None) -> int:
    options = _build_parser().parse_args(arguments)
    try:
        return _run_command(options)
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0
    except (ServerError, LocalServerError) as error:
        print(error, file=sys.stderr)
        return SERVER_ERROR


def _run_command(options: argparse.Namespace) -> int:
    if options.command == "server":
        serve_local_server(
            options.database, options.port, partial(_announce_server, options.database)
        )
        return 0
    server_url = options.server_url or os.environ.get(SERVER_URL_VARIABLE)
    if server_url:
        return _read_from(server_url, options)
    local_recordings = find_local_recordings(Path.cwd())
    if local_recordings is None:
        print(
            f"no server address: pass --server-url or set {SERVER_URL_VARIABLE}, "
            f"or run irimi where the app records to {LOCAL_DIRECTORY}",
            file=sys.stderr,
        )
        return USAGE_ERROR
    with serve_local_recordings(local_recordings) as local_server_url:
        return _read_from(local_server_url, options)


def _read_from(server_url: str, options: argparse.Namespace) -> int:
    if options.command == "replay":
        return _replay(server_url, options.run_id, options.allowed_unpatched, options.diff)
    if options.command == "diff":
        return _show_diff(server_url, options.base_run_id, options.candidate_run_id, options.json)
    if options.run_id is None:
        return _list_runs(server_url, options.limit, options.cursor, options.json)
    return _show_run(server_url, options.run_id, options.json)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="irimi")
    commands = parser.add_subparsers(dest="command", required=True)
    server_url_option = _build_server_url_option()
    runs = commands.add_parser(
        "runs", help="list recorded runs, or show one", parents=[server_url_option]
    )
    runs.add_argument("run_id", nargs="?", help="show this run as a tree")
    runs.add_argument("--json", action="store_true", help="print the server's own document")
    runs.add_argument("--limit", help="how many runs to list")
    runs.add_argument("--cursor", help="the next page, as a list's last line names it")
    replay = commands.add_parser(
        "replay",
        help="run a recorded run's workflow again, answered from its recording",
        parents=[server_url_option],
    )
    replay.add_argument("run_id", help="the run to replay")
    replay.add_argument(
        "--dangerously-allow-unpatched",
        action="append",
        default=[],
        dest="allowed_unpatched",
        metavar="NAME",
        help="run even with this client loaded, which irimi cannot intercept; repeatable",
    )
    replay.add_argument(
        "--diff",
        action="store_true",
        help="then print the diff of the recorded run and the replay",
    )
    diff = commands.add_parser(
        "diff", help="compare two runs call by call", parents=[server_url_option]
    )
    diff.add_argument("base_run_id", metavar="base", help="the run to compare against")
    diff.add_argument("candidate_run_id", metavar="candidate", help="the run to compare")
    diff.add_argument("--json", action="store_true", help="print the server's own document")
    server = commands.add_parser("server", help="start a local server")
    server.add_argument("--port", type=int, default=DEFAULT_SERVER_PORT)
    server.add_argument("--database", type=Path, default=DEFAULT_STORE_DATABASE)
    return parser


def _build_server_url_option() -> argparse.ArgumentParser:
    option = argparse.ArgumentParser(add_help=False)
    option.add_argument(
        "--server-url",
        help=f"the server's address, else {SERVER_URL_VARIABLE}, else runs in {LOCAL_DIRECTORY}",
    )
    return option


def _announce_server(database_path: Path, server_url: str) -> None:
    how_to_use_it = (
        f"set {SERVER_URL_VARIABLE}={server_url} to record to this server and read from it"
    )
    _write_text(f"{server_url}\n{how_to_use_it}\nkeeping runs in {database_path.resolve()}")


def _list_runs(server_url: str, limit: str | None, cursor: str | None, as_json: bool) -> int:
    asked = (("limit", limit), ("cursor", cursor))
    query = {name: value for name, value in asked if value is not None}
    document = read_from_server(server_url, RUNS_PATH, query)
    return _show_answer(server_url, document, as_json, parse_run_page, print_run_list)


def _show_run(server_url: str, run_id: str, as_json: bool) -> int:
    path = RUN_PATH.format(trace_id=urllib.parse.quote(run_id, safe=""))
    document = read_from_server(server_url, path, {})
    return _show_answer(server_url, document, as_json, parse_run, print_run_tree)


def _replay(
    server_url: str, run_id: str, allowed_unpatched: Sequence[str], is_diff_asked: bool
) -> int:
    result = replay_run(server_url, run_id, allowed_unpatched, os.environ)
    if not is_diff_asked or result.exit_code != 0 or result.replay_run_id is None:
        return result.exit_code
    _write_text("")
    return _show_diff(server_url, run_id, result.replay_run_id, as_json=False)


def _show_diff(server_url: str, base_run_id: str, candidate_run_id: str, as_json: bool) -> int:
    question = write_diff_request(DiffRequest(base_run_id, candidate_run_id))
    document = ask_server(server_url, DIFFS_PATH, question)
    return _show_answer(server_url, document, as_json, parse_diff, print_diff)


def _show_answer(
    server_url: str,
    document: bytes,
    as_json: bool,
    parse: Callable[[Any], Answer],
    print_answer: Callable[[Answer], str],
) -> int:
    if as_json:
        return _write_document(document)
    return _write_text(_print_answer(server_url, document, parse, print_answer))


def _print_answer(
    server_url: str,
    document: bytes,
    parse: Callable[[Any], Answer],
    print_answer: Callable[[Answer], str],
) -> str:
    try:
        return print_answer(parse(json.loads(document)))
    except (ReaderDocumentError, ValueError, OverflowError, OSError, RecursionError) as error:
        raise ServerError(f"{server_url} did not answer as a server does: {error}") from error


def _write_text(text: str) -> int:
    print(text)
    sys.stdout.flush()
    return 0


def _write_document(document: bytes) -> int:
    sys.stdout.buffer.write(document)
    sys.stdout.buffer.flush()
    return 0
