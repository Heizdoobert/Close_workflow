"""Property test of the API circuit breaker (flow_engine/api.py) against a reference model.

The machine drives the real run_api path (transient -> _breaker_failed, permanent -> _breaker_rearm,
ok -> _breaker_ok) and the _breaker_allows gate, with a fake clock on api.time.time.
Mutations it kills: LIMIT off-by-one (< vs <=), cool-down boundary (< vs <=), cool-down measured from
the grant instead of the failure (failed probe does not reopen), permanent probe answer not re-arming,
ok not resetting the count, providers sharing state, a second probe granted in the same instant.
Not killed by the machine: a thread-safety regression that the GIL hides (the threading test is probabilistic).
"""

import os
import threading
import time
import types
from unittest import mock

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from flow_engine import agents, api, apiclient

PROVIDERS = ("anthropic", "openai")
MODELS = {"anthropic": "anthropic/claude-haiku", "openai": "openai/gpt-4o"}
LIMIT, COOL = api.BREAKER_LIMIT, api.BREAKER_COOL
START = 1000.0


def _reset_breaker():
    api.breaker.clear()
    api.breaker_at.clear()


class BreakerMachine(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        _reset_breaker()
        self.now = START
        self.count = {p: 0 for p in PROVIDERS}  # reference model: consecutive failures
        self.at = {p: None for p in PROVIDERS}  # reference model: breaker_at
        self.answer = "ok"
        self.took = 0.0  # seconds the next send takes: a slow probe moves the clock before it fails
        self.sent = 0
        self.patches = [
            mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "k", "OPENAI_API_KEY": "k"}),
            mock.patch.object(api, "time", types.SimpleNamespace(time=lambda: self.now, monotonic=time.monotonic)),
            mock.patch.object(apiclient, "anthropic_call", self._send),
            mock.patch.object(apiclient, "openai_call", self._send),
        ]
        for p in self.patches:
            p.start()
        os.environ.pop("FLOW_API_CACHE", None)

    def teardown(self):
        for p in reversed(self.patches):
            p.stop()
        _reset_breaker()

    def _send(self, base, key, mid, system, user, max_tokens, timeout):
        self.sent += 1
        self.now += self.took
        if self.answer == "transient":
            raise apiclient.ApiError("HTTP 500", 500, transient=True)
        if self.answer == "permanent":
            raise apiclient.ApiError("HTTP 400", 400)
        return {"text": "answer", "truncated": False, "usage": {}}

    def model_allows(self, p):
        """Reference: closed below LIMIT; open until COOL after the last failure or grant; then one grant."""
        if self.count[p] < LIMIT:
            return True
        if self.now - self.at[p] < COOL:
            return False
        self.at[p] = self.now  # the grant itself starts the cool-down again (half-open probe)
        return True

    @rule(p=st.sampled_from(PROVIDERS))
    def query(self, p):
        # kills: a second probe in the same instant (the probe must refuse until it reports)
        want = self.model_allows(p)
        assert api._breaker_allows(p) == want
        if want and self.count[p] >= LIMIT:
            assert self.model_allows(p) is False
            assert api._breaker_allows(p) is False

    @rule(
        p=st.sampled_from(PROVIDERS),
        answer=st.sampled_from(["ok", "transient", "permanent"]),
        took=st.sampled_from([0.0, 1.0, COOL + 5]),  # kills: cool-down from grant time instead of failure time
    )
    def call(self, p, answer, took):
        want = self.model_allows(p)
        before = self.sent
        self.answer = answer
        self.took = took
        res = api.run_api(MODELS[p], "hi", agents.Opts(".", prompt_only=True))
        if not want:
            assert self.sent == before and res.error == "breaker open" and res.transient
            return
        assert self.sent == before + 1
        if answer == "ok":  # kills: ok not resetting count and breaker_at
            assert res.ok
            self.count[p], self.at[p] = 0, None
        elif answer == "transient":  # kills: failure time not recorded (cool-down from open/grant time)
            assert not res.ok and res.transient
            self.count[p] += 1
            self.at[p] = self.now
        else:  # kills: permanent probe answer not re-arming the cool-down
            assert not res.ok and not res.transient
            if self.count[p] >= LIMIT:
                self.at[p] = self.now

    @rule(
        dt=st.one_of(
            st.floats(min_value=0, max_value=3 * COOL, allow_nan=False, allow_infinity=False),
            st.sampled_from([0.0, COOL, COOL - 1e-6, COOL + 1e-6]),  # kills: < vs <= at the cool-down edge
        )
    )
    def advance(self, dt):
        self.now += dt

    @invariant()
    def state_matches_model(self):
        for p in PROVIDERS:  # kills: providers sharing state
            assert api.breaker.get(p, 0) == self.count[p]
            assert api.breaker_at.get(p) == self.at[p]


TestBreakerMachine = BreakerMachine.TestCase
TestBreakerMachine.settings = settings(
    max_examples=100, stateful_step_count=40, deadline=None, database=None, derandomize=True
)


@settings(max_examples=20, deadline=None, database=None, derandomize=True)
@given(n=st.integers(min_value=2, max_value=12))
def test_exactly_one_thread_gets_the_probe_for_any_thread_count(n):
    # Extends tests/test_api_breaker.py::test_only_one_thread_gets_the_probe over N. Lock is api._lock (present).
    _reset_breaker()
    try:
        with mock.patch.object(api, "time", types.SimpleNamespace(time=lambda: START, monotonic=time.monotonic)):
            api.breaker["anthropic"] = LIMIT
            api.breaker_at["anthropic"] = START - COOL - 1
            start = threading.Barrier(n)
            got = []

            def ask():
                start.wait()
                got.append(api._breaker_allows("anthropic"))

            threads = [threading.Thread(target=ask) for _ in range(n)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        assert len(got) == n and got.count(True) == 1
    finally:
        _reset_breaker()


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="BUG: flow_engine/api.py:78-80 probe grant expires after BREAKER_COOL (60s) but agents.Opts.timeout is 600s: a second probe is granted while the first is in flight",
)
def test_second_probe_waits_while_the_first_is_still_in_flight():
    _reset_breaker()
    now = [START]
    try:
        with mock.patch.object(api, "time", types.SimpleNamespace(time=lambda: now[0], monotonic=time.monotonic)):
            api.breaker["anthropic"] = LIMIT
            api.breaker_at["anthropic"] = START - COOL - 1
            assert api._breaker_allows("anthropic") is True  # probe 1 goes out
            now[0] += COOL + 1  # probe 1 has not reported yet
            assert api._breaker_allows("anthropic") is False
    finally:
        _reset_breaker()
