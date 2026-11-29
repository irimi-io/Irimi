from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from irimi._delivery import Delivery, Destination, LocalFiles, ServerClient
from irimi._divergence import DivergenceFlagging
from irimi._drops import DropTally
from irimi._exporter import Exporter
from irimi._git import find_commit
from irimi._interception import Interception, TracksLiveCalls
from irimi._labeled_calls import RunSettings
from irimi._patching import patch_installed_libraries
from irimi._recorded_calls import NotReplayableError, RecordedRun, read_recorded_run
from irimi._recording import ActiveCall, Recorder
from irimi._recording_loader import load_recorded_events
from irimi._replay_decisions import Decides, ReplayDecider
from irimi._replay_refusals import ReplayRefusal
from irimi._wire import LOCAL_EVENTS_DIRECTORY, Event

logger = logging.getLogger("irimi")

SERVER_URL_VARIABLE = "IRIMI_SERVER_URL"
REPLAY_RUN_VARIABLE = "IRIMI_REPLAY_RUN_ID"
REPLAY_RESULT_VARIABLE = "IRIMI_REPLAY_RESULT_PATH"
IGNORED_CLIENT_NAME_WARNING = (
    "irimi.init ignored a dangerously_allow_unpatched value that is not a client name"
)
REPLAY_FAILURE_CONSEQUENCE = (
    "the replay carries on, faking any call irimi could not decide, "
    "and its recording may be incomplete"
)
REPLAY_WORKER_WARNING = (
    "irimi is inside a worker process of a replay: labeled writes here are faked, "
    "and nothing here is recorded"
)


@dataclass(frozen=True)
class InitResult:
    """What `irimi.init` set up.

    `mode` is "normal" when runs are recorded and "shadow" inside a replay. `patched` names the
    client libraries irimi intercepts, and `unpatched` names the ones it saw and does not.
    """

    mode: Literal["normal", "shadow"]
    patched: tuple[str, ...]
    unpatched: tuple[str, ...]


@dataclass(frozen=True)
class InitArguments:
    server_url: str | None
    api_key: str | None
    version: str | None
    environment: str | None
    dangerously_allow_unpatched: tuple[str, ...]


class Replay:
    def __init__(self, source_run: str, decider: Decides, interception: Interception) -> None:
        self.source_run = source_run
        self.decider = decider
        self.interception = interception
        self.running_workflow: ActiveCall | None = None
        self.started_runs: list[str] = []
        self.allowed_unpatched: set[str] = set()
        self.unpatched_libraries: tuple[str, ...] = ()


@dataclass(frozen=True)
class Recording:
    recorder: Recorder
    settings: RunSettings
    replay: Replay | None = None


NORMAL_RUN = InitResult(mode="normal", patched=(), unpatched=())
REPLAY_WORKER = InitResult(mode="shadow", patched=(), unpatched=())


class Sdk:
    def __init__(self, environment_variables: Mapping[str, str]) -> None:
        self.recording: Recording | None = None
        self._is_inside_replay = bool(environment_variables.get(REPLAY_RUN_VARIABLE))
        self._has_warned_of_replay_worker = False
        self._lock = threading.Lock()
        self._exporter: Exporter | None = None
        self._first_arguments: InitArguments | None = None
        self._first_result = NORMAL_RUN
        self._workflow_import_paths: dict[str, str] = {}
        self._registered_workflows: set[str] = set()
        self._drops = DropTally()

    def init(
        self,
        arguments: InitArguments,
        environment_variables: Mapping[str, str],
        working_directory: Path,
    ) -> InitResult:
        with self._lock:
            replay = self.recording.replay if self.recording is not None else None
            if replay is not None:
                replay.allowed_unpatched.update(arguments.dangerously_allow_unpatched)
                return self._first_result
            if not self._is_inside_replay:
                return self._init_once(arguments, environment_variables, working_directory)
        self.warn_once_of_replay_worker()
        return REPLAY_WORKER

    def is_replay_worker(self) -> bool:
        return self._is_inside_replay and not self._is_replaying

    def warn_once_of_replay_worker(self) -> None:
        with self._lock:
            is_first_warning = not self._has_warned_of_replay_worker
            self._has_warned_of_replay_worker = True
        if is_first_warning:
            logger.warning(REPLAY_WORKER_WARNING)

    def start_replay(
        self,
        environment_variables: Mapping[str, str],
        working_directory: Path,
        live_calls: TracksLiveCalls | None = None,
    ) -> tuple[RecordedRun, Replay]:
        with self._lock:
            if self._is_replaying or self._first_arguments is not None:
                raise ReplayRefusal("irimi was initialised before the replay started")
            destination = Destination(
                server_url=_require(environment_variables, SERVER_URL_VARIABLE),
                api_key=environment_variables.get("IRIMI_API_KEY"),
            )
            source_run = _require(environment_variables, REPLAY_RUN_VARIABLE)
            recorded_run = _read_replayable_run(destination, source_run)
            settings = RunSettings(
                environment=environment_variables.get("IRIMI_ENVIRONMENT"),
                version=environment_variables.get("IRIMI_VERSION"),
                commit=find_commit(working_directory),
                replay_source_run=source_run,
            )
            decider = DivergenceFlagging(ReplayDecider(recorded_run.calls), recorded_run.calls)
            recorder = self._start_exporting(ServerClient(destination).send_batch)
            interception = Interception(recorder, self.report_failure, decider, live_calls)
            replay = Replay(source_run, decider, interception)
            report = patch_installed_libraries(interception)
            self.recording = Recording(recorder, settings, replay)
            replay.unpatched_libraries = report.unpatched
            self._first_result = InitResult(
                mode="shadow", patched=report.patched, unpatched=report.unpatched
            )
            return recorded_run, replay

    def flush(self, timeout: float | None) -> bool:
        is_drained = self._exporter is None or self._exporter.flush(timeout)
        return is_drained and self._drops.take_new_count() == 0

    def register_workflow(self, workflow_id: str, import_path: str) -> None:
        with self._lock:
            self._registered_workflows.add(import_path)
            registered_path = self._workflow_import_paths.setdefault(workflow_id, import_path)
        if registered_path != import_path:
            logger.warning(
                "two irimi workflows share the id %r: %s and %s; set a different id= on each",
                workflow_id,
                registered_path,
                import_path,
            )

    def is_registered_workflow(self, import_path: str) -> bool:
        with self._lock:
            return import_path in self._registered_workflows

    def report_failure(self, action: str) -> None:
        consequence = REPLAY_FAILURE_CONSEQUENCE if self._is_replaying else "the app is unaffected"
        self._drops.record(1, f"irimi failed to {action}; {consequence}", True)

    def _init_once(
        self,
        arguments: InitArguments,
        environment_variables: Mapping[str, str],
        working_directory: Path,
    ) -> InitResult:
        if self._first_arguments is not None:
            if arguments != self._first_arguments:
                logger.warning("irimi.init was called again with different arguments; ignored")
            return self._first_result
        self._first_arguments = arguments
        self._first_result = self._start_recording(
            arguments, environment_variables, working_directory
        )
        return self._first_result

    def _start_recording(
        self,
        arguments: InitArguments,
        environment_variables: Mapping[str, str],
        working_directory: Path,
    ) -> InitResult:
        settings = RunSettings(
            environment=arguments.environment or environment_variables.get("IRIMI_ENVIRONMENT"),
            version=arguments.version or environment_variables.get("IRIMI_VERSION"),
            commit=find_commit(working_directory),
        )
        send_batch = _choose_where_to_send(arguments, environment_variables, working_directory)
        recorder = self._start_exporting(send_batch)
        report = patch_installed_libraries(Interception(recorder, self.report_failure))
        self.recording = Recording(recorder, settings)
        return InitResult(mode="normal", patched=report.patched, unpatched=report.unpatched)

    def _start_exporting(self, send_batch: Callable[[tuple[Event, ...]], Delivery]) -> Recorder:
        self._exporter = Exporter(send_batch, self._drops)
        return Recorder(self._exporter.enqueue, time.time_ns)

    @property
    def _is_replaying(self) -> bool:
        return self.recording is not None and self.recording.replay is not None


def _choose_where_to_send(
    arguments: InitArguments, environment_variables: Mapping[str, str], working_directory: Path
) -> Callable[[tuple[Event, ...]], Delivery]:
    server_url = arguments.server_url or environment_variables.get(SERVER_URL_VARIABLE)
    if not server_url:
        return LocalFiles(working_directory / LOCAL_EVENTS_DIRECTORY).send_batch
    destination = Destination(
        server_url=server_url,
        api_key=arguments.api_key or environment_variables.get("IRIMI_API_KEY"),
    )
    return ServerClient(destination).send_batch


def _require(environment_variables: Mapping[str, str], name: str) -> str:
    value = environment_variables.get(name)
    if not value:
        raise ReplayRefusal(f"a replay needs {name} to be set")
    return value


def _read_replayable_run(destination: Destination, source_run: str) -> RecordedRun:
    events = load_recorded_events(destination, source_run)
    try:
        return read_recorded_run(events)
    except NotReplayableError as error:
        raise ReplayRefusal(f"run {source_run} cannot be replayed: {error}") from error


SDK = Sdk(os.environ)


def init(
    *,
    server_url: str | None = None,
    api_key: str | None = None,
    version: str | None = None,
    environment: str | None = None,
    dangerously_allow_unpatched: Sequence[str] = (),
) -> InitResult:
    """Start recording workflow runs, sending them to the irimi server or to local files.

    Call it once, at startup. Each argument falls back to an environment variable:
    `IRIMI_SERVER_URL`, `IRIMI_API_KEY`, `IRIMI_VERSION` and `IRIMI_ENVIRONMENT`. Without a server
    URL, runs are recorded to files in `.irimi` in the working directory, and the `irimi` command
    run from that directory reads them. `version` names the deployment and falls back to the git
    commit.

    A replay stops when it finds a client irimi cannot intercept, such as a database driver: once
    the workflow's module has been imported, and again whenever the workflow imports one later.
    A client irimi does not know by name is not caught. `dangerously_allow_unpatched` names the
    clients a replay may run with anyway, once every write through them is labeled
    `@irimi.function(write=True)`. It has no effect outside a replay.

    In a process a replay's workflow starts, such as a `multiprocessing` worker, it records
    nothing and returns mode "shadow".

    It never raises and never blocks: if the server cannot be reached or the files cannot be
    written, recording is dropped and the app carries on. A second call is ignored.
    """
    try:
        arguments = InitArguments(
            server_url=server_url,
            api_key=api_key,
            version=version,
            environment=environment,
            dangerously_allow_unpatched=_read_client_names(dangerously_allow_unpatched),
        )
        return SDK.init(arguments, os.environ, Path.cwd())
    except Exception:
        SDK.report_failure("initialise")
        return NORMAL_RUN


def _read_client_names(names: object) -> tuple[str, ...]:
    if isinstance(names, str):
        return (names,)
    try:
        listed = tuple(names) if isinstance(names, Iterable) else (names,)
    except Exception:
        listed = (names,)
    client_names = tuple(name for name in listed if isinstance(name, str))
    if len(client_names) < len(listed):
        logger.warning(IGNORED_CLIENT_NAME_WARNING)
    return client_names


def flush(timeout: float | None = None) -> bool:
    """Wait until everything recorded so far has been sent to the irimi server or local files.

    Returns whether everything was sent within `timeout` seconds; with no timeout it waits until
    sending finishes or fails. It never raises. Sending already happens in the background and
    at exit, so this is only needed where the process is frozen after a handler returns, as on
    serverless platforms.
    """
    try:
        return SDK.flush(timeout)
    except Exception:
        SDK.report_failure("flush")
        return False
