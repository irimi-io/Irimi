from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from irimi._bodies import copy_body
from irimi._outbound_calls import (
    CallIdentity,
    CallOutcome,
    OutboundCall,
    OutboundResponse,
    describe_outcome,
    describe_request,
    identify_call,
)
from irimi._recorded_calls import GENERIC_FAKE_RESPONSE, RecordedResponse, classify_call, key_call
from irimi._recording import ActiveCall, Payload, Recorder
from irimi._replay_decisions import FAKED_UNDESCRIBED_CALL, CandidateCall, Decides, Decision

UNDESCRIBED_CALL_NAME = "undescribed call"


@dataclass(frozen=True)
class OpenCall:
    call: ActiveCall | None
    is_attached: bool
    decision: Decision | None = None
    served_response: RecordedResponse | None = None


class Interception:
    def __init__(
        self,
        recorder: Recorder,
        report_failure: Callable[[str], None],
        decider: Decides | None = None,
    ) -> None:
        self._recorder = recorder
        self.report_failure = report_failure
        self._decider = decider

    @property
    def is_shadow(self) -> bool:
        return self._decider is not None

    def is_inside_workflow(self) -> bool:
        current_call = self._recorder.find_current_call()
        return current_call is not None and current_call.run.is_workflow

    def begin(self, call: OutboundCall) -> OpenCall | None:
        try:
            return self._begin(call)
        except Exception:
            if self.is_shadow:
                return self.fake_undescribed_call()
            self.report_failure("record the start of an outbound call")
            return None

    def fake_undescribed_call(self) -> OpenCall:
        self.report_failure("describe an outbound call in a replay, so it was faked")
        try:
            call = self._recorder.begin_detached_call("http", UNDESCRIBED_CALL_NAME, Payload({}, 0))
        except Exception:
            self.report_failure("record an undescribed outbound call")
            call = None
        return OpenCall(call, False, FAKED_UNDESCRIBED_CALL, GENERIC_FAKE_RESPONSE)

    def end_served(self, open_call: OpenCall) -> None:
        served = open_call.served_response
        if served is None:
            return
        outcome = CallOutcome(
            response=OutboundResponse(served.status, served.headers),
            body=copy_body(served.body),
            was_read_to_end=True,
            error=None,
        )
        self.end(open_call, outcome)

    def end(self, open_call: OpenCall | None, outcome: CallOutcome) -> None:
        if open_call is None or open_call.call is None:
            return
        try:
            payload = describe_outcome(outcome, open_call.is_attached, open_call.decision)
            self._recorder.end_detached_call(open_call.call, payload)
        except Exception:
            self.report_failure("record the end of an outbound call")

    def _begin(self, call: OutboundCall) -> OpenCall:
        is_attached = self.is_inside_workflow()
        payload = describe_request(call, is_attached)
        identity = identify_call(call)
        decision = self._decide(identity, payload)
        served_response = _choose_served_response(decision) if decision is not None else None
        active_call = self._recorder.begin_detached_call(identity.kind, identity.name, payload)
        return OpenCall(active_call, is_attached, decision, served_response)

    def _decide(self, identity: CallIdentity, payload: Payload) -> Decision | None:
        if self._decider is None:
            return None
        role = classify_call(identity.kind, payload.fields)
        candidate = CandidateCall(role, identity.name, key_call(role, payload.fields))
        return self._decider.decide(candidate)


def _choose_served_response(decision: Decision) -> RecordedResponse | None:
    if decision.answer == "live":
        return None
    if decision.answer == "faked":
        return GENERIC_FAKE_RESPONSE
    recorded = decision.matched.result if decision.matched is not None else None
    if not isinstance(recorded, RecordedResponse):
        raise TypeError("a call answered from the recording has no recorded response")
    return recorded
