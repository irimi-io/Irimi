from __future__ import annotations

import sys
from collections.abc import Collection, Iterable, Mapping, Sequence
from importlib.abc import MetaPathFinder
from importlib.machinery import ModuleSpec
from types import ModuleType

from irimi._recording_loader import ReplayRefusal
from irimi._sdk import Replay

ALLOW_UNPATCHED_VARIABLE = "IRIMI_REPLAY_ALLOW_UNPATCHED"
KNOWN_UNPATCHED_CLIENTS: tuple[str, ...] = (
    "psycopg",
    "psycopg2",
    "asyncpg",
    "pymysql",
    "MySQLdb",
    "sqlalchemy",
    "pymongo",
    "redis",
    "kafka",
    "pika",
    "grpc",
)


def refuse_unallowed_clients(
    replay: Replay, environment_variables: Mapping[str, str], loaded_modules: Iterable[str]
) -> None:
    replay.allowed_unpatched.update(_read_allowed_clients(environment_variables))
    unallowed = find_unallowed_clients(
        loaded_modules, replay.allowed_unpatched, replay.unpatched_libraries
    )
    if unallowed:
        raise ReplayRefusal(_describe_refusal(unallowed))
    sys.meta_path.insert(0, UnallowedClientImportTripwire(frozenset(replay.allowed_unpatched)))


class UnallowedClientImportTripwire(MetaPathFinder):
    def __init__(self, allowed: frozenset[str]) -> None:
        self._allowed = allowed

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: ModuleType | None = None,
    ) -> ModuleSpec | None:
        unallowed = find_unallowed_clients((fullname,), self._allowed, ())
        if unallowed:
            raise ReplayRefusal(_describe_refusal(unallowed))
        return None


def find_unallowed_clients(
    loaded_modules: Iterable[str], allowed: Collection[str], unpatched_libraries: Iterable[str]
) -> tuple[str, ...]:
    loaded = {module.partition(".")[0] for module in loaded_modules}
    unpatched_clients = {*KNOWN_UNPATCHED_CLIENTS, *unpatched_libraries}
    return tuple(sorted(name for name in unpatched_clients & loaded if name not in allowed))


def _describe_refusal(unallowed: Iterable[str]) -> str:
    return (
        f"this replay would not see writes made through {', '.join(unallowed)}; "
        "label them with @irimi.function(write=True), "
        "then allow the client with dangerously_allow_unpatched"
    )


def _read_allowed_clients(environment_variables: Mapping[str, str]) -> set[str]:
    listed = environment_variables.get(ALLOW_UNPATCHED_VARIABLE, "").split(",")
    return {name.strip() for name in listed if name.strip()}
