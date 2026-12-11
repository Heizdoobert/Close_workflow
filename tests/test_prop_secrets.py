"""Property-based checks of flow_engine.secrets: redaction is idempotent, shape secrets never survive, and the scan never raises."""

import string

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from flow_engine import secrets

PROP = settings(max_examples=300, deadline=None, database=None, derandomize=True)

ALNUM = string.ascii_letters + string.digits
# any text without surrogates; control characters are kept on purpose
ANY_CHARS = st.characters(blacklist_categories=("Cs",))
TEXT = st.text(alphabet=ANY_CHARS, max_size=120)
SEP = st.sampled_from([" ", "\n", "\t"])

# Key shapes are assembled from parts so no key-shaped literal lives in this source (the secrets gate scans the repo).
PRIVATE_KINDS = ["RSA", "EC", "OPENSSH", "DSA"]


def _private_block(kind, body):
    return "".join(
        [
            "-----BEGIN ",
            kind,
            " PRIVATE KEY-----\n",
            body,
            "\n-----END ",
            kind,
            " PRIVATE KEY-----",
        ]
    )


SK_KEY = st.builds(
    lambda b: "sk-" + b, st.text(alphabet=ALNUM + "_-", min_size=12, max_size=40)
)
AKIA_KEY = st.builds(
    lambda b: "AKIA" + b,
    st.text(alphabet=string.ascii_uppercase + string.digits, min_size=16, max_size=16),
)
GH_KEY = st.builds(
    lambda p, b: p + b,
    st.sampled_from(["ghp_", "gho_", "ghu_", "ghs_", "ghr_"]),
    st.text(alphabet=ALNUM, min_size=20, max_size=40),
)
PRIVATE_KEY = st.builds(
    _private_block,
    st.sampled_from(PRIVATE_KINDS),
    st.text(alphabet=ALNUM + "+/=", min_size=8, max_size=200),
)
# (rule name, secret text) pairs; each secret matches exactly the rule it is named for
SHAPE_SECRET = st.one_of(
    SK_KEY.map(lambda s: ("sk-key", s)),
    AKIA_KEY.map(lambda s: ("aws-key", s)),
    GH_KEY.map(lambda s: ("github-token", s)),
    PRIVATE_KEY.map(lambda s: ("private-key", s)),
)


def _embed(before, pair, sep, after):
    # separators on both sides keep the \b anchors of the shape regexes satisfied
    rule, secret = pair
    return (before + sep + secret + sep + after, rule, secret)


# (doc, rule, secret): a text with one planted shape secret and the rule it must trip
EMBEDDED = st.builds(_embed, TEXT, SHAPE_SECRET, SEP, TEXT)
# plain text, or text with one planted shape secret
DOC = st.one_of(TEXT, EMBEDDED.map(lambda e: e[0]))
ANY_VALUE = st.one_of(st.none(), st.integers(), TEXT)
# keyword = value lines: random text almost never hits assigned-secret, so generate it on purpose
ASSIGN = st.builds(
    lambda kw, op, v: kw + op + v,
    st.sampled_from(
        ["token", "password", "passwd", "secret", "api_key", "access-key", "secret_key"]
    ),
    st.sampled_from(["=", ": ", '="', "='", " = "]),
    st.text(alphabet=ALNUM, min_size=6, max_size=20),
)
ASSIGN_DOC = st.builds(lambda a, x, b: a + " " + x + "\n" + b, TEXT, ASSIGN, TEXT)


@PROP
@given(DOC)
def test_redact_shapes_is_idempotent(text):
    once = secrets.redact_shapes(text)
    assert secrets.redact_shapes(once) == once


@PROP
@given(EMBEDDED)
def test_redact_shapes_removes_planted_shape_secret_and_its_rule(planted):
    doc, rule, secret = planted
    out = secrets.redact_shapes(doc)
    assert secret not in out
    assert rule not in secrets.detect_secrets(out)


@PROP
@given(DOC)
def test_redact_shapes_output_has_no_shape_rule_match(text):
    """redact_shapes targets exactly SHAPE_RULES: none of them may still match its output."""
    out = secrets.redact_shapes(text)
    shape_patterns = [
        (name, rx)
        for (rx, _), name in zip(secrets.SECRET_PATTERNS, secrets.RULE_NAMES)
        if name in secrets.SHAPE_RULES
    ]
    leftovers = [name for name, rx in shape_patterns if rx.search(out)]
    assert leftovers == []


@PROP
@given(DOC)
def test_redact_is_idempotent(text):
    once = secrets.redact(text)
    assert secrets.redact(once) == once


@PROP
@given(EMBEDDED)
def test_redact_removes_planted_shape_secret(planted):
    doc, _, secret = planted
    assert secret not in secrets.redact(doc)


@PROP
@given(DOC)
def test_redact_output_has_no_match_of_non_assignment_rules(text):
    """Every rule except assigned-secret: its output is free of those matches."""
    out = secrets.redact(text)
    leftovers = [
        name
        for (rx, _), name in zip(secrets.SECRET_PATTERNS, secrets.RULE_NAMES)
        if name != "assigned-secret" and rx.search(out)
    ]
    assert leftovers == []


@PROP
@given(
    st.tuples(
        st.sampled_from(
            ["token", "password", "passwd", "secret", "api_key", "access-key", "secret_key"]
        ),
        st.sampled_from(["=", ": ", '="', "='", " = "]),
        st.text(alphabet=ALNUM, min_size=6, max_size=20),
    )
)
def test_redact_removes_assigned_secret_value(parts):
    """assigned-secret rule (secrets.py:18): NAME=<secret> must not keep the secret value in redact() output."""
    kw, op, value = parts
    # the value must not occur in the keyword, the operator or the mask, or the check means nothing
    assume(value not in kw + op + "[REDACTED]")
    assert value not in secrets.redact(kw + op + value)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="BUG: flow_engine/secrets.py:18 assigned-secret rewrites the value to [REDACTED], which the same rule still matches, so redact output is not secret-free",
)
@PROP
@given(st.one_of(DOC, ASSIGN_DOC))
def test_redact_output_has_no_match_of_any_secret_pattern(text):
    out = secrets.redact(text)
    assert secrets.detect_secrets(out) == []


@PROP
@given(DOC)
def test_scan_line_never_raises_and_returns_rule_names(text):
    names = secrets.scan_line(text)
    assert isinstance(names, list)
    assert all(n in secrets.RULE_NAMES for n in names)


@PROP
@given(EMBEDDED)
def test_scan_line_flags_a_line_with_an_embedded_shape_secret(planted):
    doc, rule, secret = planted
    names = secrets.scan_line(doc)
    assert rule in names
    # findings are names only: the matched text itself never leaves the scanner
    assert all(secret not in n for n in names)


def test_rule_names_and_patterns_have_equal_length():
    # zip() in redact_shapes and detect_secrets would silently truncate on a mismatch
    assert len(secrets.RULE_NAMES) == len(secrets.SECRET_PATTERNS)


@PROP
@given(ANY_VALUE)
def test_fuzz_public_api_returns_documented_types(value):
    for fn in (secrets.redact, secrets.redact_shapes):
        out = fn(value)
        assert isinstance(out, str)
    if value is None:
        assert secrets.redact(None) == "" and secrets.redact_shapes(None) == ""
    names = secrets.detect_secrets(value)
    assert isinstance(names, list)
    assert len(set(names)) == len(names)
    assert names == [n for n in secrets.RULE_NAMES if n in names]
    flagged = secrets.has_secret(value)
    assert isinstance(flagged, bool)
    assert flagged == bool(names)
