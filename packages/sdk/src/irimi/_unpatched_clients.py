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
    loaded = tuple(loaded_modules)
    allowed = replay.allowed_unpatched
    drivers = find_unallowed_clients(loaded, allowed, KNOWN_UNPATCHED_CLIENTS)
    libraries = find_unallowed_clients(loaded, allowed, replay.unpatched_libraries)
    if drivers or libraries:
        raise ReplayRefusal(_describe_refusal(drivers, libraries))
    sys.meta_path.insert(0, UnallowedClientImportTripwire(frozenset(allowed)))


class UnallowedClientImportTripwire(MetaPathFinder):
    def __init__(self, allowed: frozenset[str]) -> None:
        self._allowed = allowed

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: ModuleType | None = None,
    ) -> ModuleSpec | None:
        drivers = find_unallowed_clients((fullname,), self._allowed, KNOWN_UNPATCHED_CLIENTS)
        if drivers:
            raise ReplayRefusal(_describe_refusal(drivers, ()))
        return None


def find_unallowed_clients(
    loaded_modules: Iterable[str], allowed: Collection[str], clients: Iterable[str]
) -> tuple[str, ...]:
    loaded = {module.partition(".")[0] for module in loaded_modules}
    return tuple(sorted(name for name in loaded.intersection(clients) if name not in allowed))


def _describe_refusal(drivers: Sequence[str], libraries: Sequence[str]) -> str:
    sentences = [_describe_unlabeled_drivers(drivers)] if drivers else []
    sentences.extend(_describe_unpatchable_library(library) for library in libraries)
    return "\n".join(sentences)


def _describe_unlabeled_drivers(drivers: Sequence[str]) -> str:
    return (
        f"this replay would not see writes made through {', '.join(drivers)}; "
        "label them with @irimi.function(write=True), "
        "then allow the client with dangerously_allow_unpatched"
    )


def _describe_unpatchable_library(library: str) -> str:
    return (
        f"irimi cannot intercept this version of {library} in a replay; upgrade it, "
        "or allow it with dangerously_allow_unpatched if the app does not use it"
    )


def _read_allowed_clients(environment_variables: Mapping[str, str]) -> set[str]:
    listed = environment_variables.get(ALLOW_UNPATCHED_VARIABLE, "").split(",")
    return {name.strip() for name in listed if name.strip()}
