from dataclasses import replace

import pytest
from irimi._divergence import DivergenceFlagging
from irimi._recorded_calls import RecordedCall, RecordedOutput, RecordedResponse
from irimi._replay_decisions import CandidateCall, Decides, Decision, ReplayDecider
from irimi._wire import JsonValue
from irimi._wire.call_roles import CallRole

SERVED_OUTPUT = RecordedOutput(1)
READ_AND_WRITE_ROLES = pytest.mark.parametrize(
    ("read_role", "write_role"),
    [("http_read", "http_write"), ("read_function", "write_function")],
)


def recorded(
    span_id: str,
    role: CallRole,
    key: JsonValue = "key",
    result: RecordedResponse | RecordedOutput | None = SERVED_OUTPUT,
    descendants: frozenset[str] = frozenset(),
) -> RecordedCall:
    return RecordedCall(span_id, role, int(span_id[1:]), role, key, result, descendants)


def candidate(role: CallRole, key: JsonValue = "key") -> CandidateCall:
    return CandidateCall(role, role, key)


def flagging(*calls: RecordedCall) -> DivergenceFlagging:
    return DivergenceFlagging(ReplayDecider(calls), calls)


def decide_in_turn(decider: Decides, *calls: CandidateCall) -> list[Decision]:
    return [decider.decide(call) for call in calls]


@READ_AND_WRITE_ROLES
def test_reads_are_not_flagged_while_the_candidate_follows_the_recording(
    read_role: CallRole, write_role: CallRole
) -> None:
    calls = (recorded("s1", read_role), recorded("s2", write_role), recorded("s3", read_role))

    decisions = decide_in_turn(
        flagging(*calls), candidate(read_role), candidate(write_role), candidate(read_role)
    )

    assert decisions == decide_in_turn(
        ReplayDecider(calls), candidate(read_role), candidate(write_role), candidate(read_role)
    )
    assert all(decision.flags == () for decision in decisions)


@READ_AND_WRITE_ROLES
def test_a_read_after_a_changed_write_is_served_and_flagged(
    read_role: CallRole, write_role: CallRole
) -> None:
    calls = (recorded("s1", write_role), recorded("s2", read_role), recorded("s3", read_role))

    _, first_read, second_read = decide_in_turn(
        flagging(*calls), candidate(write_role, "other"), candidate(read_role), candidate(read_role)
    )

    assert first_read.flags == second_read.flags == ("after_divergence",)
    assert replace(first_read, flags=()) == Decision(
        read_role, "recorded", calls[1], "same request", False, ()
    )
    assert second_read.matched == calls[2]


@READ_AND_WRITE_ROLES
def test_a_read_after_a_new_write_is_flagged(read_role: CallRole, write_role: CallRole) -> None:
    write, read = decide_in_turn(
        flagging(recorded("s1", read_role)), candidate(write_role), candidate(read_role)
    )

    assert write.flags == ("new_write",)
    assert read.answer == "recorded"
    assert read.flags == ("after_divergence",)


@READ_AND_WRITE_ROLES
def test_a_read_after_a_skipped_write_is_flagged(read_role: CallRole, write_role: CallRole) -> None:
    decider = flagging(recorded("s1", write_role), recorded("s2", read_role))

    read = decider.decide(candidate(read_role))

    assert read.answer == "recorded"
    assert read.flags == ("after_divergence",)


@READ_AND_WRITE_ROLES
def test_a_read_before_the_divergence_is_not_flagged(
    read_role: CallRole, write_role: CallRole
) -> None:
    decider = flagging(
        recorded("s1", read_role), recorded("s2", write_role), recorded("s3", read_role)
    )

    before, _, after = decide_in_turn(
        decider, candidate(read_role), candidate(write_role, "other"), candidate(read_role)
    )

    assert before.flags == ()
    assert after.flags == ("after_divergence",)


@READ_AND_WRITE_ROLES
def test_an_unservable_but_identical_write_is_not_a_divergence(
    read_role: CallRole, write_role: CallRole
) -> None:
    decider = flagging(recorded("s1", write_role, result=None), recorded("s2", read_role))

    write, read = decide_in_turn(decider, candidate(write_role), candidate(read_role))

    assert (write.answer, write.is_changed) == ("faked", False)
    assert write.flags == ("recorded_value_unservable",)
    assert read.flags == ()


def test_a_changed_llm_call_is_not_a_divergence() -> None:
    decider = flagging(recorded("s1", "llm"), recorded("s2", "http_read"))

    llm, read = decide_in_turn(decider, candidate("llm", "other"), candidate("http_read"))

    assert llm.answer == "live"
    assert read.flags == ()


@pytest.mark.parametrize(
    ("role", "key"),
    [
        ("llm", "key"),
        ("http_write", "key"),
        ("write_function", "key"),
        ("http_read", "other"),
        ("read_function", "other"),
    ],
)
def test_after_a_divergence_only_reads_served_from_the_recording_are_flagged(
    role: CallRole, key: str
) -> None:
    calls = (recorded("s1", "http_write"), recorded("s2", role))
    decider = flagging(*calls)
    decider.decide(candidate("http_write", "other"))

    decision = decider.decide(candidate(role, key))

    assert "after_divergence" not in decision.flags


def test_a_write_made_inside_a_served_read_is_not_a_skipped_write() -> None:
    decider = flagging(
        recorded("s1", "read_function", descendants=frozenset({"s2"})),
        recorded("s2", "http_write"),
        recorded("s3", "http_read"),
    )

    read_function, read = decide_in_turn(
        decider, candidate("read_function"), candidate("http_read")
    )

    assert (read_function.answer, read.answer) == ("recorded", "recorded")
    assert read.flags == ()


@pytest.mark.parametrize("role", ["http_write", "write_function", "read_function", "plain"])
def test_an_undescribed_call_is_a_divergence(role: CallRole) -> None:
    decider = flagging(recorded("s1", "http_read"))

    undescribed = decider.decide_undescribed_call(role)
    read = decider.decide(candidate("http_read"))

    assert undescribed == ReplayDecider(()).decide_undescribed_call(role)
    assert undescribed.flags == ("undescribed_call",)
    assert undescribed.answer == ("faked" if role in ("http_write", "write_function") else "live")
    assert read.flags == ("after_divergence",)
