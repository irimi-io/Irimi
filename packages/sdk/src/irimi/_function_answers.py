from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace

from irimi._labeled_calls import CallLabel
from irimi._rebuilding import RebuildError, rebuild
from irimi._recorded_calls import RecordedOutput, key_call
from irimi._replay_decisions import (
    CandidateCall,
    Decides,
    Decision,
    choose_undescribed_decision,
)
from irimi._wire import JsonValue, field_names
from irimi._wire.call_roles import CallRole, classify_call, is_write_role


@dataclass(frozen=True)
class ServedValue:
    value: object


@dataclass(frozen=True)
class FunctionAnswer:
    decision: Decision
    served: ServedValue | None


def answer_function_call(
    decider: Decides, label: CallLabel, start_fields: Mapping[str, JsonValue]
) -> FunctionAnswer:
    role = classify_call(label.kind, start_fields)
    decision = decider.decide(CandidateCall(role, label.name, key_call(role, start_fields)))
    return _serve(decision, label)


def answer_undescribed_call(
    decider: Decides, label: CallLabel, report_failure: Callable[[str], None]
) -> FunctionAnswer:
    role = _choose_undescribed_role(label)
    try:
        decision = decider.decide_undescribed_call(role)
    except Exception:
        report_failure("decide an undescribed call in a replay")
        decision = choose_undescribed_decision(role)
    return FunctionAnswer(decision, answer_without_the_recording(label))


def _choose_undescribed_role(label: CallLabel) -> CallRole:
    if label.is_write:
        return "write_function"
    return "read_function" if label.is_read else "plain"


def answer_without_the_recording(label: CallLabel) -> ServedValue | None:
    return ServedValue(_choose_fake(label)) if label.is_write else None


def _serve(decision: Decision, label: CallLabel) -> FunctionAnswer:
    if decision.answer == "live":
        return FunctionAnswer(decision, None)
    if decision.answer == "faked":
        return FunctionAnswer(decision, ServedValue(_choose_fake(label)))
    try:
        return FunctionAnswer(decision, ServedValue(rebuild(_read_recorded_value(decision))))
    except RebuildError:
        return _serve(_mark_unservable(decision), label)


def _read_recorded_value(decision: Decision) -> JsonValue:
    recorded = decision.matched.result if decision.matched is not None else None
    if not isinstance(recorded, RecordedOutput):
        raise TypeError("a call answered from the recording has no recorded output")
    return recorded.value


def _mark_unservable(decision: Decision) -> Decision:
    return replace(
        decision,
        answer="faked" if is_write_role(decision.role) else "live",
        flags=(*decision.flags, field_names.RECORDED_VALUE_UNSERVABLE),
    )


def _choose_fake(label: CallLabel) -> object:
    return None if label.fake is ... else label.fake
