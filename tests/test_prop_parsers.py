"""Property tests for the three parsers that read untrusted model or server text: planbase.extract_json,
interview._parse and bridge._mcp_parse. Contract under test: garbage raises only the parser's own error
(PlanError, InterviewError, ValueError), a success is well-formed, and a fenced or framed valid reply round-trips.
"""
import json

import pytest
from hypothesis import event, given, settings
from hypothesis import strategies as st

from flow_engine import bridge, interview
from flow_engine.planbase import PlanError, extract_json

PROP = {"max_examples": 200, "deadline": None, "database": None, "derandomize": True}
TEXT = st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=20)
LEAF = st.one_of(st.none(), st.booleans(), st.integers(-10**6, 10**6), st.floats(allow_nan=False, allow_infinity=False), TEXT)
VALUE = st.recursive(LEAF, lambda kids: st.one_of(st.lists(kids, max_size=4), st.dictionaries(TEXT, kids, max_size=4)), max_leaves=12)
OBJECT = st.dictionaries(TEXT, VALUE, max_size=4)
WS = st.text(alphabet=" \t\n\r", max_size=6)
# raw json.loads raises RecursionError from ~10k nesting on py3.12 (about 1k on py3.9); 20000 is above that on both
DEPTH = st.integers(20000, 50000)


def nested(n):
    return "[" * n + "]" * n


def _probe_json_recurses():
    # True where json.loads raises RecursionError on 50000-deep nesting (py3.9-3.12); False on py3.13+.
    try:
        json.loads(nested(50000))
    except RecursionError:
        return True
    return False


_JSON_RECURSES = _probe_json_recurses()


# --- planbase.extract_json ---

@settings(**PROP)
@given(text=st.one_of(TEXT, st.binary(max_size=60).map(lambda b: b.decode("utf-8", errors="replace"))))
def test_extract_json_returns_dict_or_plan_error(text):
    # kills: returning a non-dict, or letting a non-PlanError escape the fence/brace slicing
    try:
        out = extract_json(text)
    except PlanError:
        return
    assert isinstance(out, dict)


@settings(**PROP)
@given(obj=OBJECT, pre=WS, post=WS, tail=WS)
def test_extract_json_round_trips_fenced_object(obj, pre, post, tail):
    # kills: the brace slicing (t[i:j] off by one), a dropped fence strip, or fence whitespace not tolerated
    text = "```json\n" + pre + json.dumps(obj) + post + "\n```" + tail
    assert extract_json(text) == obj


@pytest.mark.parametrize("tail", ["", " ", "\n", "\n\n  \t", "s", "s\n"])
def test_extract_json_fence_tail_parses(tail):
    # regex planbase.py:20 reads "\n```s*$" (typo for \s*). Result: any tail after the closing fence still parses,
    # because the brace slicing ignores the fence. The typo is harmless here. Kills: a slicing change that keeps the tail.
    assert extract_json("```json\n{\"a\": 1}\n```" + tail) == {"a": 1}


def test_extract_json_accepts_raw_newline_inside_string():
    # strict=False at planbase.py:25 (models put raw newlines in strings). Kills: strict=True.
    assert extract_json('{"a": "x\ny"}') == {"a": "x\ny"}


@pytest.mark.xfail(condition=_JSON_RECURSES, strict=True, raises=RecursionError, reason="BUG: flow_engine/planbase.py:25 json.loads raises RecursionError on deep nesting, not PlanError")
@settings(**PROP)
@given(n=DEPTH)
def test_extract_json_deep_nesting_is_plan_error(n):
    # kills: a catch that only covers ValueError; RecursionError escapes the PlanError contract
    try:
        out = extract_json('{"a": ' + nested(n) + "}")
    except PlanError:
        return
    assert isinstance(out, dict)


# --- interview._parse ---

COVERAGE = st.dictionaries(st.sampled_from(interview.DIMS), st.sampled_from(["known", "assumed: because x", "unknown", "maybe", "", "KNOWN"]))
BRIEF = st.one_of(st.none(), st.fixed_dictionaries({"intent": TEXT, "success": TEXT, "why": TEXT, "impact": st.lists(TEXT, max_size=3)}))
REPLY = st.fixed_dictionaries({
    "confidence": st.one_of(st.integers(-500, 600), st.floats(allow_nan=True, allow_infinity=True), TEXT, st.none(), st.booleans()),
    "question": TEXT, "guess": TEXT, "hypothesis": TEXT, "coverage": COVERAGE, "brief": BRIEF,
})

# A valid-shaped reply that is confident (>= interview.CONFIDENT). Half the examples cover all 7 dimensions
# as known/assumed; the other half draw each state at random, so most have at least one unknown.
STATE = st.sampled_from(["known", "assumed: because x", "unknown"])
COV_ALL_KNOWN = st.just({d: "known" for d in interview.DIMS})
COV_RANDOM = st.fixed_dictionaries({d: STATE for d in interview.DIMS})
WORDS = st.text(alphabet=st.characters(categories=("L",)), min_size=20, max_size=60)
CONF_REPLY = st.fixed_dictionaries({
    "confidence": st.integers(interview.CONFIDENT, 100),
    "question": st.just(""), "guess": TEXT, "hypothesis": TEXT,
    "coverage": st.one_of(COV_ALL_KNOWN, COV_RANDOM),
    "brief": st.fixed_dictionaries({
        "intent": WORDS,
        "success": st.text(alphabet=st.characters(categories=("L",)), min_size=10, max_size=40),
        "why": TEXT, "impact": st.lists(TEXT, max_size=3),
    }),
})


@settings(**PROP)
@given(reply=st.one_of(REPLY, CONF_REPLY), wrap=st.booleans())
def test_interview_parse_result_is_well_formed_or_interview_error(reply, wrap):
    # kills: confidence clamp removed; the >=95 + unknown-dimension guard removed; brief check dropped
    try:
        r = interview._parse(json.dumps(reply), wrap)
    except interview.InterviewError:
        return
    conf = r["confidence"]
    assert type(conf) is int and 0 <= conf <= 100
    if conf >= interview.CONFIDENT and not wrap:
        assert "unknown" not in r["coverage"].values()
    if conf >= interview.CONFIDENT or wrap:
        assert r["brief"] is not None and r["question"] == ""
    else:
        assert r["question"]


@settings(**PROP)
@given(reply=CONF_REPLY)
def test_interview_confident_reply_needs_every_dimension_known(reply):
    # kills: the guard at interview.py _parse (`conf >= CONFIDENT and unknown and not wrap` -> InterviewError) removed,
    # or narrowed to the first dimension only. Known and assumed both count as covered.
    unknown = [k for k, v in reply["coverage"].items() if v == "unknown"]
    text = json.dumps(reply)
    if unknown:
        event("confident with an unknown dimension: must raise")
        with pytest.raises(interview.InterviewError):
            interview._parse(text, False)
    else:
        event("confident with all 7 known or assumed: must accept")
        r = interview._parse(text, False)
        assert r["confidence"] == reply["confidence"] and r["brief"] is not None and r["question"] == ""


@settings(**PROP)
@given(text=TEXT)
def test_interview_parse_garbage_raises_only_interview_error(text):
    # kills: a parser path that lets a non-InterviewError (KeyError, TypeError, ValueError) escape the step
    try:
        r = interview._parse(text, False)
    except interview.InterviewError:
        return
    assert isinstance(r, dict)


@pytest.mark.xfail(condition=_JSON_RECURSES, strict=True, raises=RecursionError, reason="BUG: flow_engine/planbase.py:25 RecursionError passes interview.py:22 (catches PlanError only)")
@settings(**PROP)
@given(n=DEPTH)
def test_interview_parse_deep_nesting_is_interview_error(n):
    # kills: interview._parse exposing a RecursionError to run_cli / step
    try:
        r = interview._parse('{"confidence": 10, "question": "q?", "x": ' + nested(n) + "}", False)
    except interview.InterviewError:
        return
    assert r["confidence"] == 10 and r["question"] == "q?"


# --- bridge._mcp_parse ---

HEADERS = st.sampled_from([None, {}, {"Content-Type": "application/json"}, {"content-type": "text/event-stream"}, {"Content-Type": "text/event-stream; charset=utf-8"}])


@settings(**PROP)
@given(headers=HEADERS, body=st.binary(max_size=200), req_id=st.integers(0, 5))
def test_mcp_parse_bytes_is_valid_reply_or_value_error(headers, body, req_id):
    # kills: a reply that lacks jsonrpc 2.0 / matching id / exactly one of result|error (the check at bridge.py:36-38)
    try:
        r = bridge._mcp_parse(headers, body, req_id)
    except ValueError:
        return
    assert r["jsonrpc"] == "2.0" and r["id"] == req_id and "method" not in r and ("result" in r) != ("error" in r)


@settings(**PROP)
@given(resp_id=st.integers(-5, 5), req_id=st.integers(-5, 5), key=st.sampled_from(["result", "error"]))
def test_mcp_response_id_must_equal_request_id(resp_id, req_id, key):
    # kills: dropping the id comparison, so a reply to another request is accepted
    value = {} if key == "result" else {"code": -1, "message": "m"}
    body = json.dumps({"jsonrpc": "2.0", "id": resp_id, "result" if key == "result" else "error": value}).encode()
    if resp_id == req_id:
        assert bridge._mcp_parse({}, body, req_id)["id"] == req_id
    else:
        with pytest.raises(ValueError):
            bridge._mcp_parse({}, body, req_id)


@pytest.mark.parametrize("bad_id", [True, 1.0, "1", None])
def test_mcp_id_must_be_a_real_int(bad_id):
    # bool and float compare equal to 1 in Python; the `type(...) is int` check at bridge.py:37 rejects them. Kills: == or isinstance.
    with pytest.raises(ValueError):
        bridge._mcp_parse({}, json.dumps({"jsonrpc": "2.0", "id": bad_id, "result": {}}).encode(), 1)


@settings(**PROP)
@given(frames=st.lists(st.one_of(st.just("junk"), st.just(""), st.integers(0, 4).map(lambda i: json.dumps({"jsonrpc": "2.0", "id": i, "result": {"i": i}}))), max_size=6),
       req_id=st.integers(0, 4), sep=st.sampled_from(["\n\n", "\r\n\r\n", "\r\r"]))
def test_sse_returns_matching_frame_or_value_error(frames, req_id, sep):
    # kills: returning the wrong frame, skipping the id match, or accepting a stream with no matching reply (bridge.py:24-33)
    body = sep.join("data: " + f for f in frames).encode()
    valid = [json.loads(f) for f in frames if f.startswith("{")]
    matches = [f for f in valid if f["id"] == req_id]
    try:
        r = bridge._mcp_parse({"Content-Type": "text/event-stream"}, body, req_id)
    except ValueError:
        assert not matches
        return
    assert matches and r["result"]["i"] == req_id


@pytest.mark.xfail(condition=_JSON_RECURSES, strict=True, raises=RecursionError, reason="BUG: flow_engine/bridge.py:88 json.loads RecursionError on deep nesting, not ValueError")
@settings(**PROP)
@given(n=DEPTH)
def test_mcp_parse_deep_nesting_is_value_error(n):
    # kills: a parser that only catches ValueError; the caller (bridge.py:173) swallows it as _UNCONFIRMED
    try:
        r = bridge._mcp_parse({}, ('{"jsonrpc": "2.0", "id": 1, "result": ' + nested(n) + "}").encode(), 1)
    except ValueError:
        return
    assert r["jsonrpc"] == "2.0" and r["id"] == 1 and "result" in r


@pytest.mark.xfail(condition=_JSON_RECURSES, strict=True, raises=RecursionError, reason="BUG: flow_engine/bridge.py:27 json.loads RecursionError in SSE frame, not ValueError")
@settings(**PROP)
@given(n=DEPTH)
def test_sse_deep_nesting_is_value_error(n):
    # kills: the SSE branch's `except ValueError: continue` not covering deep nesting
    try:
        r = bridge._mcp_parse({"Content-Type": "text/event-stream"}, ("data: " + '{"jsonrpc": "2.0", "id": 1, "result": ' + nested(n) + "}").encode(), 1)
    except ValueError:
        return
    assert r["jsonrpc"] == "2.0" and r["id"] == 1 and "result" in r
