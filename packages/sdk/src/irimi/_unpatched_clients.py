from __future__ import annotations

import sys
from collections.abc import Collection, Iterable, Mapping, Sequence
from importlib.abc import MetaPathFinder
from importlib.machinery import ModuleSpec
from types import ModuleType

from irimi._replay_refusals import ReplayRefusal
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


def forget_libraries_only_irimi_loaded(
    replay: Replay, modules_loaded_before_patching: Collection[str]
) -> None:
    newly_loaded = [
        module
        for module in list(sys.modules)
        if module.partition(".")[0] in replay.unpatched_libraries
        and module.partition(".")[0] not in modules_loaded_before_patching
    ]
    for module in newly_loaded:
        del sys.modules[module]


def refuse_unallowed_clients(
    replay: Replay, environment_variables: Mapping[str, str], loaded_modules: Iterable[str]
) -> None:
    replay.allowed_unpatched.update(_read_allowed_clients(environment_variables))
    allowed = frozenset(replay.allowed_unpatched)
    _refuse_unallowed(tuple(loaded_modules), allowed, replay.unpatched_libraries)
    sys.meta_path.insert(0, UnallowedClientImportTripwire(allowed, replay.unpatched_libraries))


class UnallowedClientImportTripwire(MetaPathFinder):
    def __init__(self, allowed: frozenset[str], unpatched_libraries: tuple[str, ...]) -> None:
        self._allowed = allowed
        self._unpatched_libraries = unpatched_libraries

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: ModuleType | None = None,
    ) -> ModuleSpec | None:
        _refuse_unallowed((fullname,), self._allowed, self._unpatched_libraries)
        return None


def _refuse_unallowed(
    loaded_modules: Iterable[str], allowed: Collection[str], unpatched_libraries: Iterable[str]
) -> None:
    loaded = tuple(loaded_modules)
    drivers = find_unallowed_clients(loaded, allowed, KNOWN_UNPATCHED_CLIENTS)
    libraries = find_unallowed_clients(loaded, allowed, unpatched_libraries)
    if drivers or libraries:
        raise ReplayRefusal(_describe_refusal(drivers, libraries))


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
        "or allow it with dangerously_allow_unpatched if the workflow makes no calls through it"
    )


def _read_allowed_clients(environment_variables: Mapping[str, str]) -> set[str]:
    listed = environment_variables.get(ALLOW_UNPATCHED_VARIABLE, "").split(",")
    return {name.strip() for name in listed if name.strip()}
