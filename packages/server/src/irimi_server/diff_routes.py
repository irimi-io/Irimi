from irimi._wire import Event
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.routing import Route

from irimi_server.answers import JsonAnswer
from irimi_server.assembly import RunTooDeepError, assemble_whole_run
from irimi_server.diff_documents import BASE, CANDIDATE, DIFFS_PATH, write_diff
from irimi_server.json_diff import JsonTooDeepError
from irimi_server.page_requests import EVENT_PAGE_SIZE_LIMIT, LARGEST_EVENT_PAGE_LIMIT
from irimi_server.pages import Page
from irimi_server.reader_documents import RunTree, write_refusal
from irimi_server.run_diff import build_diff
from irimi_server.run_pairing import NoRootError
from irimi_server.storage import DEFAULT_PROJECT, NotHeldError, StorageEngine
from irimi_server.strict_json import load_strict_json

EXPECTED_REQUEST = f'expected {{"{BASE}": "<run id>", "{CANDIDATE}": "<run id>"}}'
TOO_DEEP_TO_COMPARE = "the runs hold a value nested too deeply to compare"


class InvalidDiffRequestError(ValueError):
    pass


def create_diff_routes(storage: StorageEngine) -> list[Route]:
    async def create_diff(request: Request) -> JsonAnswer:
        try:
            base_run_id, candidate_run_id = _read_run_ids(await request.body())
        except InvalidDiffRequestError:
            return JsonAnswer(write_refusal(EXPECTED_REQUEST), status_code=400)
        return await run_in_threadpool(_answer_diff, storage, base_run_id, candidate_run_id)

    return [Route(DIFFS_PATH, create_diff, methods=["POST"])]


def _read_run_ids(body: bytes) -> tuple[str, str]:
    try:
        document = load_strict_json(body)
    except (ValueError, RecursionError):
        raise InvalidDiffRequestError(EXPECTED_REQUEST) from None
    base = document.get(BASE) if isinstance(document, dict) else None
    candidate = document.get(CANDIDATE) if isinstance(document, dict) else None
    if not (isinstance(base, str) and isinstance(candidate, str) and base and candidate):
        raise InvalidDiffRequestError(EXPECTED_REQUEST)
    return base, candidate


def _answer_diff(storage: StorageEngine, base_run_id: str, candidate_run_id: str) -> JsonAnswer:
    runs: list[RunTree] = []
    for run_id in (base_run_id, candidate_run_id):
        try:
            runs.append(assemble_whole_run(run_id, _read_whole_run_events(storage, run_id)))
        except RunTooDeepError as error:
            return _refuse_as_unprocessable(f"run {run_id} is {error}")
    base, candidate = runs
    try:
        diff = build_diff(base, candidate)
    except NoRootError as error:
        return _refuse_as_unprocessable(str(error))
    except JsonTooDeepError:
        return _refuse_as_unprocessable(TOO_DEEP_TO_COMPARE)
    return JsonAnswer(write_diff(diff))


def _read_whole_run_events(storage: StorageEngine, run_id: str) -> list[Event]:
    page = _read_event_page(storage, run_id, None)
    events = list(page.items)
    while page.next_cursor is not None:
        page = _read_event_page(storage, run_id, page.next_cursor)
        events.extend(page.items)
    if not events:
        raise NotHeldError(f"no run with id {run_id}")
    return events


def _read_event_page(storage: StorageEngine, run_id: str, cursor: str | None) -> Page[Event]:
    return storage.read_run_events(
        DEFAULT_PROJECT, run_id, cursor, LARGEST_EVENT_PAGE_LIMIT, EVENT_PAGE_SIZE_LIMIT
    )


def _refuse_as_unprocessable(reason: str) -> JsonAnswer:
    return JsonAnswer(write_refusal(reason), status_code=422)
