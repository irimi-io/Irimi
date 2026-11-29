from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Literal

from irimi_server.reader_documents import Node, RunTree

PAIRING_VERSION = 1
PairingRule = Literal["root", "same kind and name, in order"]
ROOT_RULE: PairingRule = "root"
SIBLING_RULE: PairingRule = "same kind and name, in order"


class NoRootError(Exception):
    pass


@dataclass(frozen=True)
class CallPair:
    base: Node | None
    candidate: Node | None
    rule: PairingRule | None


def pair_calls(base: RunTree, candidate: RunTree) -> tuple[CallPair, ...]:
    base_root, candidate_root = _read_root(base), _read_root(candidate)
    return (
        CallPair(base_root, candidate_root, ROOT_RULE),
        *_pair_siblings(base_root.children, candidate_root.children),
        *_pair_siblings(base.detached, candidate.detached),
    )


def _read_root(run: RunTree) -> Node:
    if run.root is None:
        raise NoRootError(f"run {run.id} has no root call")
    return run.root


def _pair_siblings(base: Sequence[Node], candidate: Sequence[Node]) -> Iterator[CallPair]:
    aligned = SequenceMatcher(
        None,
        [_read_key(node) for node in base],
        [_read_key(node) for node in candidate],
        autojunk=False,
    ).get_opcodes()
    for alignment, base_start, base_end, candidate_start, candidate_end in aligned:
        base_block, candidate_block = (
            base[base_start:base_end],
            candidate[candidate_start:candidate_end],
        )
        if alignment == "equal":
            yield from _pair_aligned(base_block, candidate_block)
        else:
            yield from _list_unaligned(base_block, candidate_block)


def _read_key(node: Node) -> tuple[str | None, str | None]:
    return (node.kind, node.name)


def _pair_aligned(base: Sequence[Node], candidate: Sequence[Node]) -> Iterator[CallPair]:
    for base_node, candidate_node in zip(base, candidate, strict=True):
        yield CallPair(base_node, candidate_node, SIBLING_RULE)
        yield from _pair_siblings(base_node.children, candidate_node.children)


def _list_unaligned(base: Sequence[Node], candidate: Sequence[Node]) -> Iterator[CallPair]:
    for base_node in base:
        yield from _list_missing(base_node)
    for candidate_node in candidate:
        yield from _list_new(candidate_node)


def _list_missing(node: Node) -> Iterator[CallPair]:
    yield CallPair(node, None, None)
    for child in node.children:
        yield from _list_missing(child)


def _list_new(node: Node) -> Iterator[CallPair]:
    yield CallPair(None, node, None)
    for child in node.children:
        yield from _list_new(child)
