from __future__ import annotations

from dataclasses import replace
from threading import Lock

from irimi._recorded_calls import RecordedCall
from irimi._replay_decisions import CandidateCall, Decides, Decision
from irimi._wire import field_names
from irimi._wire.call_roles import CallRole, is_write_role

READ_ROLES = frozenset({"http_read", "read_function"})


class DivergenceFlagging:
    def __init__(self, decider: Decides, calls: tuple[RecordedCall, ...]) -> None:
        self._decider = decider
        self._unmade_write_positions = {
            call.span_id: call.seq for call in calls if is_write_role(call.role)
        }
        self._has_diverged = False
        self._lock = Lock()

    def decide(self, call: CandidateCall) -> Decision:
        with self._lock:
            decision = self._decider.decide(call)
            self._watch(decision)
            if self._has_diverged and _is_served_read(decision):
                return replace(decision, flags=(*decision.flags, field_names.AFTER_DIVERGENCE))
            return decision

    def decide_undescribed_call(self, role: CallRole) -> Decision:
        with self._lock:
            self._has_diverged = True
            return self._decider.decide_undescribed_call(role)

    def _watch(self, decision: Decision) -> None:
        if decision.answer == "recorded" and decision.matched is not None:
            self._forget_inner_writes(decision.matched)
        if is_write_role(decision.role):
            self._watch_write(decision)
        elif _is_served_read(decision) and decision.matched is not None:
            self._watch_served_read(decision.matched)

    def _watch_write(self, decision: Decision) -> None:
        if decision.matched is None or decision.is_changed:
            self._has_diverged = True
        if decision.matched is not None:
            self._unmade_write_positions.pop(decision.matched.span_id, None)

    def _forget_inner_writes(self, answered: RecordedCall) -> None:
        for span_id in answered.descendant_span_ids:
            self._unmade_write_positions.pop(span_id, None)

    def _watch_served_read(self, read: RecordedCall) -> None:
        if any(seq < read.seq for seq in self._unmade_write_positions.values()):
            self._has_diverged = True


def _is_served_read(decision: Decision) -> bool:
    return decision.role in READ_ROLES and decision.answer == "recorded"
