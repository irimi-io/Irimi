from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from irimi._bodies import copy_body
from irimi._outbound_calls import (
    CallIdentity,
    CallOutcome,
    OutboundCall,
    OutboundResponse,
    describe_outcome,
    describe_request,
    find_address,
    identify_call,
)
from irimi._recorded_calls import GENERIC_FAKE_RESPONSE, RecordedResponse, classify_call, key_call
from irimi._recording import ActiveCall, Payload, Recorder
from irimi._replay_decisions import FAKED_UNDESCRIBED_CALL, CandidateCall, Decides, Decision
from irimi._wire import Flag

UNDESCRIBED_CALL_NAME = "undescribed call"


class TracksLiveCalls(Protocol):
    def open(self, host: str, port: int) -> None: ...
    def close(self, host: str, port: int) -> None: ...


@dataclass(frozen=True)
class OpenCall:
    call: ActiveCall | None
    is_attached: bool
    decision: Decision | None = None
    served_response: RecordedResponse | None = None
    live_address: tuple[str, int] | None = None


class Interception:
    def __init__(
        self,
        recorder: Recorder,
        report_failure: Callable[[str], None],
        decider: Decides | None = None,
        live_calls: TracksLiveCalls | None = None,
    ) -> None:
        self.recorder = recorder
        self.report_failure = report_failure
        self._decider = decider
        self._live_calls = live_calls

    @property
    def is_shadow(self) -> bool:
        return self._decider is not None

    def is_inside_workflow(self) -> bool:
        current_call = self.recorder.find_current_call()
        return current_call is not None and current_call.run.is_workflow

    def begin(self, call: OutboundCall, added_flags: tuple[Flag, ...] = ()) -> OpenCall | None:
        try:
            return self._begin(call, added_flags)
        except Exception:
            if self.is_shadow:
                return self.fake_undescribed_call()
            self.report_failure("record the start of an outbound call")
            return None

    def fake_undescribed_call(self) -> OpenCall:
        self.report_failure("describe an outbound call in a replay, so it was faked")
        try:
            call = self.recorder.begin_detached_call("http", UNDESCRIBED_CALL_NAME, Payload({}, 0))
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
        if open_call is None:
            return
        if self._live_calls is not None and open_call.live_address is not None:
            self._live_calls.close(*open_call.live_address)
        if open_call.call is None:
            return
        try:
            payload = describe_outcome(outcome, open_call.is_attached, open_call.decision)
            self.recorder.end_detached_call(open_call.call, payload)
        except Exception:
            self.report_failure("record the end of an outbound call")

    def _begin(self, call: OutboundCall, added_flags: tuple[Flag, ...]) -> OpenCall:
        is_attached = self.is_inside_workflow()
        payload = describe_request(call, is_attached, added_flags)
        identity = identify_call(call)
        decision = self._decide(identity, payload)
        served_response = _choose_served_response(decision) if decision is not None else None
        live_address = self._find_live_address(call, decision)
        active_call = self.recorder.begin_detached_call(identity.kind, identity.name, payload)
        if self._live_calls is not None and live_address is not None:
            self._live_calls.open(*live_address)
        return OpenCall(active_call, is_attached, decision, served_response, live_address)

    def _find_live_address(
        self, call: OutboundCall, decision: Decision | None
    ) -> tuple[str, int] | None:
        if self._live_calls is None or decision is None or decision.answer != "live":
            return None
        return find_address(call.url)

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
