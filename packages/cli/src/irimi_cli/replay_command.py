import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from irimi._sdk import REPLAY_RESULT_VARIABLE, REPLAY_RUN_VARIABLE, SERVER_URL_VARIABLE
from irimi._unpatched_clients import ALLOW_UNPATCHED_VARIABLE

REPLAY_CHILD = "irimi._replay_child"
RESULT_FILE_NAME = "replay-run-id"


@dataclass(frozen=True)
class ReplayResult:
    exit_code: int
    replay_run_id: str | None


def replay_run(
    server_url: str,
    run_id: str,
    allowed_unpatched: Sequence[str],
    environment_variables: Mapping[str, str],
) -> ReplayResult:
    with tempfile.TemporaryDirectory() as result_directory:
        result_path = Path(result_directory) / RESULT_FILE_NAME
        child = subprocess.run(
            [sys.executable, "-m", REPLAY_CHILD],
            env={
                **environment_variables,
                SERVER_URL_VARIABLE: server_url,
                REPLAY_RUN_VARIABLE: run_id,
                ALLOW_UNPATCHED_VARIABLE: ",".join(allowed_unpatched),
                REPLAY_RESULT_VARIABLE: str(result_path),
            },
            check=False,
        )
        return ReplayResult(
            exit_code=0 if child.returncode == 0 else 1,
            replay_run_id=_read_replay_run_id(result_path),
        )


def _read_replay_run_id(result_path: Path) -> str | None:
    if not result_path.exists():
        return None
    return result_path.read_text() or None
