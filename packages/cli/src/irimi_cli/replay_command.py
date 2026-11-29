import subprocess
import sys
from collections.abc import Mapping, Sequence

from irimi._sdk import REPLAY_RUN_VARIABLE, SERVER_URL_VARIABLE
from irimi._unpatched_clients import ALLOW_UNPATCHED_VARIABLE

REPLAY_CHILD = "irimi._replay_child"


def replay_run(
    server_url: str,
    run_id: str,
    allowed_unpatched: Sequence[str],
    environment_variables: Mapping[str, str],
) -> int:
    child = subprocess.run(
        [sys.executable, "-m", REPLAY_CHILD],
        env={
            **environment_variables,
            SERVER_URL_VARIABLE: server_url,
            REPLAY_RUN_VARIABLE: run_id,
            ALLOW_UNPATCHED_VARIABLE: ",".join(allowed_unpatched),
        },
        check=False,
    )
    return 0 if child.returncode == 0 else 1
