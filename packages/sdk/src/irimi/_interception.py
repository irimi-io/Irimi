from __future__ import annotations

import itertools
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
from irimi._recorded_calls import GENERIC_FAKE_RESPONSE, RecordedResponse, key_call
from irimi._recording import ActiveCall, Payload, Recorder
from irimi._replay_decisions import FAKED_UNDESCRIBED_CALL, CandidateCall, Decides, Decision
from irimi._wire import Flag
from irimi._wire.call_roles import classify_call

UNDESCRIBED_CALL_NAME = "undescribed call"


class TracksLiveCalls(Protocol):
    def open(self, host: str, port: int) -> None: ...
    def close(self, host: str, port: int) -> None: ...


class LiveHold:
    def __init__(self, live_calls: TracksLiveCalls, address: tuple[str, int]) -> None:
        self._live_calls = live_calls
        self._address = address
        self._releases_asked_for = itertools.count()
        live_calls.open(*address)

    def release(self) -> None:
        if next(self._releases_asked_for) == 0:
            self._live_calls.close(*self._address)


@dataclass(frozen=True)
class OpenCall:
    call: ActiveCall | None
    is_attached: bool
    decision: Decision | None = None
    served_response: RecordedResponse | None = None
    live_hold: LiveHold | None = None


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

    def begin_unreadable(self) -> OpenCall | None:
        if self.is_shadow:
            return self.fake_undescribed_call()
        self.report_failure("read an outbound request")
        return None

    def fake_undescribed_call(self) -> OpenCall:
        self.report_failure("describe an outbound call in a replay, so it was faked")
        decision = self._decide_undescribed_call()
        try:
            call = self.recorder.begin_detached_call("http", UNDESCRIBED_CALL_NAME, Payload({}, 0))
        except Exception:
            self.report_failure("record an undescribed outbound call")
            call = None
        return OpenCall(call, False, decision, GENERIC_FAKE_RESPONSE)

    def _decide_undescribed_call(self) -> Decision:
        if self._decider is None:
            return FAKED_UNDESCRIBED_CALL
        try:
            return self._decider.decide_undescribed_call(FAKED_UNDESCRIBED_CALL.role)
        except Exception:
            self.report_failure("decide an undescribed outbound call in a replay")
            return FAKED_UNDESCRIBED_CALL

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

    def release_live_call(self, open_call: OpenCall | None) -> None:
        if open_call is not None and open_call.live_hold is not None:
            open_call.live_hold.release()

    def end(self, open_call: OpenCall | None, outcome: CallOutcome) -> None:
        self.release_live_call(open_call)
        if open_call is None or open_call.call is None:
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
        live_hold = self._hold_live_address(live_address)
        return OpenCall(active_call, is_attached, decision, served_response, live_hold)

    def _find_live_address(
        self, call: OutboundCall, decision: Decision | None
    ) -> tuple[str, int] | None:
        if self._live_calls is None or decision is None or decision.answer != "live":
            return None
        return find_address(call.url)

    def _hold_live_address(self, address: tuple[str, int] | None) -> LiveHold | None:
        if self._live_calls is None or address is None:
            return None
        return LiveHold(self._live_calls, address)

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
