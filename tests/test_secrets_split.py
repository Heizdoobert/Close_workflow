"""A secret split by a tab or an invisible byte is still one secret for redact, redact_shapes and detect_secrets."""

import pytest

from flow_engine import secrets

GH = "ghp_" + "A" * 36


@pytest.mark.parametrize("text, leak", [
    ("key sk-AAAA\tBBBB1234567890 end", "BBBB1234567890"),
    ("key sk-AAAA​BBBB1234567890 end", "BBBB1234567890"),
    (f"tok {GH[:10]}\t{GH[10:]} end", GH[10:]),
    ("AKIAIOSFOD\tNN7EXAMPLE", "NN7EXAMPLE"),
    ("-----BEGIN\tRSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----", "MIIabc"),
])
def test_a_split_secret_is_redacted(text, leak):
    out = secrets.redact(text)
    assert leak not in out, out
    assert "[REDACTED]" in out


def test_redact_shapes_catches_a_tab_split_key_too():
    out = secrets.redact_shapes("key sk-AAAA\tBBBB1234567890 end")
    assert "BBBB1234567890" not in out and "[REDACTED]" in out


def test_detect_secrets_sees_a_tab_split_key():
    assert secrets.detect_secrets("sk-AAAA\tBBBB1234567890")


def test_tab_indented_code_is_unchanged():
    code = "def f():\n\tx = a\tb\n\t\treturn x\nname\tvalue\n"
    assert secrets.redact(code) == code
    assert secrets.redact_shapes(code) == code
    assert secrets.detect_secrets(code) == []
